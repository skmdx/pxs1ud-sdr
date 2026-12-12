# SPDX-License-Identifier: Apache-2.0 OR MIT
"""Spurious signal, harmonic and image rejection for both detection modes."""
import math
import statistics

import numpy as np

from ..rf import DC_MASK_HZ
from .models import Detection, EntropyDetection, Rejected


def _merge_runs(indices, max_gap):
    if len(indices) == 0:
        return []
    splits = np.flatnonzero(np.diff(indices) > max_gap) + 1
    return [(int(g[0]), int(g[-1])) for g in np.split(indices, splits)]


def _classify_bw(bw_hz):
    if bw_hz >= 4_000_000:
        return "wideband"
    if bw_hz >= 80_000:
        return "fm/mid"
    return "narrow"


def _is_clock_grid(freq_hz, tol_hz=3_000.0, step_hz=250_000.0):
    # Digital clock/bus birdies sit on exact 0.25 MHz / 1 MHz / 12 MHz crystal multiples.
    nearest = round(freq_hz / step_hz) * step_hz
    return abs(freq_hz - nearest) <= tol_hz


def _detect_tone_comb(seg_snr, df):
    """Return (lag_hz, ac) if seg_snr contains a stationary periodic in-band tone comb (3.2..9.5 kHz)."""
    n = len(seg_snr)
    run_bw = n * df
    if run_bw < 29_000.0 or run_bw > 1_500_000.0 or n < 40:
        return None
    lag_lo = max(3, int(math.ceil(3_200.0 / df)))
    lag_hi = min(n // 3, int(math.floor(9_500.0 / df)))
    if lag_hi < lag_lo:
        return None
    kw = max(9, int(round(11_000.0 / df)) | 1)
    if n < kw + lag_lo:
        return None
    kernel = np.full(kw, 1.0 / kw, dtype=np.float64)
    ma = np.convolve(np.pad(seg_snr, kw // 2, mode="edge"), kernel, mode="valid")
    hp = seg_snr - ma
    hp_std = float(np.std(hp))
    if hp_std < 1.0:
        return None
    pks = np.flatnonzero((hp[1:-1] > hp[:-2]) & (hp[1:-1] >= hp[2:]) & (hp[1:-1] >= max(1.2, 0.8 * hp_std))) + 1
    if len(pks) < 5:
        return None
    pv = hp[pks]
    if float(np.std(pv) / max(float(np.mean(pv)), 1e-6)) > 0.80:
        return None
    z = hp - float(np.mean(hp))
    denom = float(np.dot(z, z))
    if denom <= 1e-12:
        return None
    acs = [0.0] * (lag_hi + 1)
    best_ac = -1.0
    best_lag = 0
    for lag in range(2, lag_hi + 1):
        ac = float(np.dot(z[:-lag], z[lag:]) / denom)
        acs[lag] = ac
        if lag >= lag_lo and ac > best_ac:
            best_ac, best_lag = ac, lag
    min_ac = max(0.45, 0.25 + 2.5 / math.sqrt(n))
    if best_ac < min_ac:
        return None
    trough = min(acs[2:best_lag])
    if best_ac - trough < 0.55:
        return None
    if 2 * best_lag < n - 6:
        ac2 = float(np.dot(z[: -2 * best_lag], z[2 * best_lag :]) / denom)
        if ac2 < 0.22:
            return None
    return best_lag * df, best_ac


def _fit_comb_line(ks, freqs_hz):
    """Ordinary least-squares fit freqs_hz ~= f0 + k * step."""
    m = len(ks)
    mk = sum(ks) / m
    mf = sum(freqs_hz) / m
    var_k = sum((k - mk) ** 2 for k in ks)
    if var_k <= 0.0:
        return None
    step = sum((k - mk) * (f - mf) for k, f in zip(ks, freqs_hz)) / var_k
    f0 = mf - step * mk
    return f0, step


def _filter_crystal_harmonics(
    detections,
    *,
    grids,
    max_bw_hz,
    max_ppm,
    tol_ppm=12.0,
    min_orders=3,
    snr_fn=lambda d: d.snr_db,
):
    """Reject narrowband harmonic series of standard crystal oscillators sharing a single ppm offset."""
    clk_ids = set()
    rejected = []
    for grid_hz in grids:
        cands = []
        for i, d in enumerate(detections):
            if i in clk_ids or d.bw_hz > max_bw_hz:
                continue
            k = round(d.freq_hz / grid_hz)
            if k < 2:
                continue
            ppm = (d.freq_hz - k * grid_hz) / (k * grid_hz) * 1e6
            if abs(ppm) <= max_ppm:
                cands.append((i, k, ppm))
        best_grp = []
        for _, _, ref_ppm in cands:
            grp = [c for c in cands if abs(c[2] - ref_ppm) <= tol_ppm]
            if len({c[1] for c in grp}) >= min_orders and len(grp) > len(best_grp):
                best_grp = grp
        if best_grp:
            med_ppm = float(statistics.median(c[2] for c in best_grp))
            for i, k, _ in best_grp:
                clk_ids.add(i)
                d = detections[i]
                rejected.append(
                    Rejected(
                        freq_hz=d.freq_hz,
                        bw_hz=d.bw_hz,
                        snr_db=snr_fn(d),
                        reason="clock_harmonic",
                        detail=f"{k}x{grid_hz / 1e6:.0f}MHz ({med_ppm:+.0f}ppm)",
                    )
                )
    kept = [d for i, d in enumerate(detections) if i not in clk_ids]
    return kept, rejected


def _linked_orders(ks, max_gap, min_comp=3):
    """Return sorted distinct integer orders belonging to connected components of size >= min_comp."""
    uniq = sorted(set(ks))
    if len(uniq) < min_comp:
        return []
    out = []
    comp = [uniq[0]]
    for k in uniq[1:]:
        if k - comp[-1] <= max_gap:
            comp.append(k)
        else:
            if len(comp) >= min_comp:
                out.extend(comp)
            comp = [k]
    if len(comp) >= min_comp:
        out.extend(comp)
    return out


def _filter_periodic_combs(
    detections,
    *,
    snr_fn=lambda d: d.snr_db,
    max_bw_hz=150_000.0,
    min_seed_snr=10.0,
    tol_hz=5_000.0,
    min_teeth=6,
    min_adj1=3,
):
    """Reject wide-span non-channelized periodic EMI combs (250 kHz..2.5 MHz, off 25/45 kHz rasters)."""
    rem = sorted(detections, key=lambda d: d.freq_hz)
    rejected = []
    while True:
        pool_idx = [i for i, d in enumerate(rem) if d.bw_hz <= max_bw_hz]
        if len(pool_idx) < min_teeth:
            break
        f_pool = np.array([rem[i].freq_hz for i in pool_idx], dtype=np.float64)
        # Precompute nearest-neighbor spacing inside the sorted pool so dense <=60 kHz grids
        # (e.g. 45 kHz LTE CRS pilots) are never mistaken for 6x/10x wide-span combs.
        nn_gap = np.full(len(f_pool), np.inf, dtype=np.float64)
        if len(f_pool) >= 2:
            df_adj = np.diff(f_pool)
            nn_gap[:-1] = np.minimum(nn_gap[:-1], df_adj)
            nn_gap[1:] = np.minimum(nn_gap[1:], df_adj)
        strong = sorted((rem[i] for i in pool_idx if snr_fn(rem[i]) >= min_seed_snr), key=lambda d: -snr_fn(d))[:100]
        seeds = sorted(d.freq_hz for d in strong)
        if len(seeds) < 3:
            break
        # Prefer steps corroborated by >=2 seed pairs (modulo 1 kHz step bucket) to keep runtime tiny.
        step_buckets = {}
        for a in range(len(seeds)):
            fa = seeds[a]
            for b in range(a + 1, len(seeds)):
                df = seeds[b] - fa
                if df > 10_000_000.0:
                    break
                if df < 250_000.0:
                    continue
                for m in (1, 2, 3, 4):
                    s = df / m
                    if not (250_000.0 <= s <= 2_500_000.0):
                        continue
                    if (
                        abs(s - round(s / 25_000.0) * 25_000.0) <= 600.0
                        or abs(s - round(s / 45_000.0) * 45_000.0) <= 1_000.0
                    ):
                        continue
                    sb = round(s / 1_000.0)
                    bucket = step_buckets.setdefault(sb, [])
                    if len(bucket) < 12:
                        bucket.append((fa, s))
        cands = []
        seen_seed = set()
        for sb, items in step_buckets.items():
            # Include neighbor bucket count so boundary steps are never missed.
            cnt = len(items) + len(step_buckets.get(sb - 1, ())) + len(step_buckets.get(sb + 1, ()))
            if cnt < 2:
                continue
            for fa, s in items:
                key = (round((fa % s) / 8_000.0), round(s / 300.0))
                if key not in seen_seed:
                    seen_seed.add(key)
                    cands.append((fa, s))

        best = None  # (score, step, teeth_idx)
        seen_fit = set()
        for f0_init, s_init in cands:
            dk = np.rint((f_pool - f0_init) / s_init)
            tol = np.minimum(60_000.0, np.maximum(4_000.0, 0.00025 * np.abs(dk) * s_init))
            mask = np.abs(f_pool - (f0_init + dk * s_init)) <= tol
            if int(np.count_nonzero(mask)) < 6:
                continue
            ks = dk[mask].astype(np.int64)
            fit = _fit_comb_line(ks.tolist(), f_pool[mask].tolist())
            if fit is None:
                continue
            f0, s = fit
            hits_mask = None
            hits_k = None
            for _ in range(2):
                if not (250_000.0 <= s <= 2_500_000.0):
                    fit = None
                    break
                dk = np.rint((f_pool - f0) / s)
                mask = np.abs(f_pool - (f0 + dk * s)) <= tol_hz
                if int(np.count_nonzero(mask)) < 6:
                    fit = None
                    break
                hits_mask = mask
                hits_k = dk[mask].astype(np.int64)
                fit = _fit_comb_line(hits_k.tolist(), f_pool[mask].tolist())
                if fit is None:
                    break
                f0, s = fit
            if fit is None or hits_mask is None or hits_k is None or not (250_000.0 <= s <= 2_500_000.0):
                continue
            if (
                abs(s - round(s / 25_000.0) * 25_000.0) <= 600.0
                or abs(s - round(s / 45_000.0) * 45_000.0) <= 1_000.0
            ):
                continue
            fkey = (round((f0 % s) / 500.0), round(s / 10.0))
            if fkey in seen_fit:
                continue
            seen_fit.add(fkey)
            # Keep only connected components of >=3 teeth (gap <=20 steps) so a distant coincidental pair
            # is never pulled in; require consecutive (dk==1) pairs to reject halved sub-harmonics.
            l_sorted = _linked_orders(hits_k.tolist(), max_gap=20, min_comp=3)
            if len(l_sorted) < min_teeth:
                continue
            adj1 = sum(1 for p in range(len(l_sorted) - 1) if l_sorted[p + 1] - l_sorted[p] == 1)
            if adj1 < min_adj1:
                continue
            linked = set(l_sorted)
            pos = np.flatnonzero(hits_mask)
            teeth_pos = [int(p) for p, k in zip(pos, hits_k.tolist()) if k in linked]
            if sum(1 for p_i in teeth_pos if nn_gap[p_i] <= 60_000.0) >= 0.5 * len(teeth_pos):
                continue
            teeth = [pool_idx[p_i] for p_i in teeth_pos]
            score = (adj1, len(linked), len(teeth))
            if best is None or score > best[0]:
                best = (score, s, teeth)
        if best is None:
            break
        _, step_hz, teeth = best
        rej_ids = set(teeth)
        n_teeth = len(rej_ids)
        for i in sorted(rej_ids):
            d = rem[i]
            rejected.append(
                Rejected(
                    freq_hz=d.freq_hz,
                    bw_hz=d.bw_hz,
                    snr_db=snr_fn(d),
                    reason="periodic_comb",
                    detail=f"step={step_hz / 1e3:.3f}kHz (n={n_teeth})",
                )
            )
        rem = [d for i, d in enumerate(rem) if i not in rej_ids]
    return rem, rejected


def _filter_ssc_combs(detections):
    """Reject localized narrowband periodic sideband / SSC / video-line combs (18..160 kHz)."""
    rem = sorted(detections, key=lambda d: d.freq_hz)
    narrow_idx = [i for i, d in enumerate(rem) if d.bw_hz <= 20_000.0]
    if len(narrow_idx) < 5:
        return rem, []
    clusters = []
    cur = [narrow_idx[0]]
    for idx in narrow_idx[1:]:
        if rem[idx].freq_hz - rem[cur[-1]].freq_hz <= 2_500_000.0:
            cur.append(idx)
        else:
            clusters.append(cur)
            cur = [idx]
    clusters.append(cur)

    rej_ids = set()
    rejected = []
    for cl in clusters:
        active = list(cl)
        while len(active) >= 5:
            med_bw = float(statistics.median(rem[i].bw_hz for i in active))
            if med_bw > 6_000.0:
                break
            f_arr = np.array([rem[i].freq_hz for i in active], dtype=np.float64)
            cands = {}
            for a in range(len(active)):
                fa = float(f_arr[a])
                for b in range(a + 1, len(active)):
                    df = float(f_arr[b]) - fa
                    if df > 960_000.0:
                        break
                    if df < 18_000.0:
                        continue
                    for m in (1, 2, 3, 4):
                        s = df / m
                        if not (18_000.0 <= s <= 160_000.0):
                            continue
                        if med_bw > 4_000.0 and abs(s - round(s / 6_250.0) * 6_250.0) <= 150.0:
                            continue
                        key = (round((fa % s) / 1_500.0), round(s / 150.0))
                        if key not in cands:
                            cands[key] = (fa, s)
            best = None
            for fa, s_init in cands.values():
                dk = np.rint((f_arr - fa) / s_init)
                mask = np.abs(f_arr - (fa + dk * s_init)) <= 1_800.0
                if int(np.count_nonzero(mask)) < 5:
                    continue
                fit = _fit_comb_line(dk[mask].astype(np.int64).tolist(), f_arr[mask].tolist())
                if fit is None:
                    continue
                f0, s = fit
                if not (18_000.0 <= s <= 160_000.0):
                    continue
                if med_bw > 4_000.0 and abs(s - round(s / 6_250.0) * 6_250.0) <= 150.0:
                    continue
                dk2 = np.rint((f_arr - f0) / s)
                mask2 = np.abs(f_arr - (f0 + dk2 * s)) <= 1_800.0
                if int(np.count_nonzero(mask2)) < 5:
                    continue
                ks2 = dk2[mask2].astype(np.int64).tolist()
                l_sorted = _linked_orders(ks2, max_gap=12, min_comp=3)
                if len(l_sorted) < 5:
                    continue
                adj1 = sum(1 for p in range(len(l_sorted) - 1) if l_sorted[p + 1] - l_sorted[p] == 1)
                adj2 = sum(1 for p in range(len(l_sorted) - 1) if l_sorted[p + 1] - l_sorted[p] <= 2)
                if adj1 < 2 and adj2 < 3:
                    continue
                linked = set(l_sorted)
                pos = np.flatnonzero(mask2)
                teeth = [active[int(p)] for p, k in zip(pos, ks2) if k in linked]
                score = (adj1, len(linked), len(teeth))
                if best is None or score > best[0]:
                    best = (score, s, teeth)
            if best is None:
                break
            _, step_hz, teeth = best
            tset = set(teeth)
            rej_ids.update(tset)
            for i in teeth:
                d = rem[i]
                rejected.append(
                    Rejected(
                        freq_hz=d.freq_hz,
                        bw_hz=d.bw_hz,
                        snr_db=d.snr_db,
                        reason="ssc_comb",
                        detail=f"step={step_hz / 1e3:.2f}kHz (n={len(tset)})",
                    )
                )
            active = [i for i in active if i not in tset]
    kept = [d for i, d in enumerate(rem) if i not in rej_ids]
    return kept, rejected


def _filter_broadband_lo_harmonics(detections, lo_plans):
    """Reject Dual-LO-surviving broadband odd LO-harmonic aliases of wider strong bands."""
    if not lo_plans:
        return list(detections), []
    wb = sorted((d for d in detections if d.bw_hz >= 700_000.0 and d.snr_db >= 10.0), key=lambda d: d.freq_hz)
    bands = []
    for d in wb:
        lo = d.freq_hz - 0.5 * d.bw_hz
        hi = d.freq_hz + 0.5 * d.bw_hz
        if bands and lo - bands[-1][1] <= 3_500_000.0:
            bands[-1][1] = max(bands[-1][1], hi)
            bands[-1][2] = max(bands[-1][2], d.snr_db)
        else:
            bands.append([lo, hi, d.snr_db])
    strong = [(a, b, pk) for a, b, pk in bands if b - a >= 3_000_000.0 and pk >= 18.0]
    if not strong:
        return list(detections), []

    kept = []
    rejected = []
    for d in detections:
        min_bw = 700_000.0 if d.snr_db >= 15.0 else 300_000.0
        if d.bw_hz < min_bw:
            kept.append(d)
            continue
        f = d.freq_hz
        half = 0.5 * d.bw_hz
        los = [lo for centers, pb in lo_plans for lo in centers if DC_MASK_HZ <= abs(f - lo) <= pb]
        if len(los) < 2:
            kept.append(d)
            continue
        match = None
        for k in (3, 5, 7, 9, 11):
            # Switching-mixer conversion loss is >= 20*log10(k) dB (allow inter-band gain tilt).
            min_margin = 5.0 if k == 3 else 14.0
            src_band = None
            all_hit = True
            for lo in los:
                f_pos = f + (k - 1) * lo
                f_inv = (k + 1) * lo - f
                hit = next(
                    (
                        b
                        for b in strong
                        if b[0] >= 2.2 * f
                        and b[2] >= d.snr_db + min_margin
                        and (b[0] - half <= f_pos <= b[1] + half or b[0] - half <= f_inv <= b[1] + half)
                    ),
                    None,
                )
                if hit is None:
                    all_hit = False
                    break
                if src_band is None:
                    src_band = hit
            if all_hit and src_band is not None:
                match = (k, src_band)
                break
        if match is not None:
            k, (b_lo, b_hi, _) = match
            rejected.append(
                Rejected(
                    freq_hz=d.freq_hz,
                    bw_hz=d.bw_hz,
                    snr_db=d.snr_db,
                    reason=f"lo_harmonic_{k}x",
                    detail=f"{k}x LO alias of {b_lo / 1e6:.1f}-{b_hi / 1e6:.1f} MHz band",
                )
            )
        else:
            kept.append(d)
    return kept, rejected


def filter_scan_artifacts(detections, *, lo_plans=None):
    """Reject cross-band crystal harmonic series, periodic/SSC combs, and broadband odd LO aliases."""
    if not detections:
        return [], []
    rejected = []
    rem, r_clk = _filter_crystal_harmonics(
        sorted(detections, key=lambda d: d.freq_hz),
        grids=(32_000_000.0, 12_000_000.0, 25_000_000.0, 30_000_000.0, 125_000_000.0),
        max_bw_hz=120_000.0,
        max_ppm=60.0,
    )
    rejected.extend(r_clk)
    # Remove localized 18..160 kHz sideband/SSC combs before wide-span comb matching so their harmonics
    # (e.g. 4x/5x f_H) are not mis-grouped across distant bands.
    rem, r_ssc = _filter_ssc_combs(rem)
    rejected.extend(r_ssc)
    rem, r_comb = _filter_periodic_combs(rem)
    rejected.extend(r_comb)
    rem, r_lo = _filter_broadband_lo_harmonics(rem, lo_plans)
    rejected.extend(r_lo)
    rem.sort(key=lambda d: d.freq_hz)
    rejected.sort(key=lambda r: r.freq_hz)
    return rem, rejected


def _estimate_capture_floor(db_valid, band_ref):
    # 2nd percentile lands inside 430 kHz (5.4%) guard bands even between packed 6 MHz TV channels.
    q02 = float(np.percentile(db_valid, 2))
    ref = min(q02, band_ref)
    quiet = db_valid[db_valid <= ref + 3.5]
    return float(np.median(quiet)) if len(quiet) >= 32 else ref + 1.4


def filter_rf_harmonics(detections):
    """Reject in-band 2x..5x RF harmonics of stronger surviving detections."""
    by_snr = sorted(detections, key=lambda d: -d.snr_db)
    kept = []
    rejected = []
    for cand in by_snr:
        harm_match = None
        for fund in kept:
            if fund.snr_db < cand.snr_db + 8.0:
                continue
            for mult in (2, 3, 4, 5):
                tol = max(25_000.0, 0.5 * cand.bw_hz + mult * 0.25 * fund.bw_hz)
                if (
                    abs(cand.freq_hz - mult * fund.freq_hz) <= tol
                    and cand.bw_hz <= (mult + 2.0) * max(fund.bw_hz, 8_000.0)
                    and fund.bw_hz >= 0.2 * cand.bw_hz / mult
                ):
                    harm_match = (mult, fund.freq_hz)
                    break
            if harm_match:
                break
        if harm_match:
            mult, f_fund = harm_match
            rejected.append(
                Rejected(
                    freq_hz=cand.freq_hz,
                    bw_hz=cand.bw_hz,
                    snr_db=cand.snr_db,
                    reason="rf_harmonic",
                    detail=f"{mult}x of {f_fund / 1e6:.3f} MHz",
                )
            )
        else:
            kept.append(cand)
    kept.sort(key=lambda d: d.freq_hz)
    return kept, rejected


def _coalesce_detections(detections, max_gap_hz):
    """Merge fragmented modulated detections (e.g. LTE 45 kHz CRS / OFDM fades) into channels."""
    if len(detections) <= 1 or max_gap_hz <= 0:
        return detections
    ordered = sorted(detections, key=lambda d: d.freq_hz)
    merged = [ordered[0]]
    for cur in ordered[1:]:
        prev = merged[-1]
        prev_hi = prev.freq_hz + 0.5 * prev.bw_hz
        cur_lo = cur.freq_hz - 0.5 * cur.bw_hz
        # Allow slightly wider fade bridging (150 kHz) only between already-wideband (>=150 kHz) blocks.
        gap_limit = max(max_gap_hz, 150_000.0) if (prev.bw_hz >= 150_000.0 or cur.bw_hz >= 150_000.0) else max_gap_hz
        if cur_lo - prev_hi <= gap_limit and prev.kind != "cw" and cur.kind != "cw":
            lo = min(prev.freq_hz - 0.5 * prev.bw_hz, cur_lo)
            hi = max(prev_hi, cur.freq_hz + 0.5 * cur.bw_hz)
            bw = hi - lo
            w_p = max(10.0 ** (prev.snr_db / 10.0) - 1.0, 1e-6) * max(prev.bw_hz, 1.0)
            w_c = max(10.0 ** (cur.snr_db / 10.0) - 1.0, 1e-6) * max(cur.bw_hz, 1.0)
            strong = prev if prev.snr_db >= cur.snr_db else cur
            merged[-1] = Detection(
                freq_hz=(prev.freq_hz * w_p + cur.freq_hz * w_c) / (w_p + w_c),
                peak_hz=strong.peak_hz,
                bw_hz=bw,
                snr_db=max(prev.snr_db, cur.snr_db),
                avg_snr_db=round((prev.avg_snr_db * prev.bw_hz + cur.avg_snr_db * cur.bw_hz) / max(prev.bw_hz + cur.bw_hz, 1.0), 1),
                dbfs=max(prev.dbfs, cur.dbfs),
                t_cv=strong.t_cv,
                conc3=min(prev.conc3, cur.conc3),
                kind=_classify_bw(bw),
            )
        else:
            merged.append(cur)
    return merged


def suppress_rejected_bins(freqs, clean_dbfs, floor_dbfs, rejected, pad_hz=2_500.0):
    """Replace bins belonging to rejected RF-fixed artifacts with the local noise floor."""
    out = clean_dbfs.copy()
    for rej in rejected:
        if rej.reason not in ("clock_spur", "cw_spur", "spur_sideband", "rf_harmonic", "tone_comb", "clock_harmonic", "periodic_comb", "ssc_comb"):
            continue
        half = 0.5 * rej.bw_hz + pad_hz
        m = np.abs(freqs - rej.freq_hz) <= half
        if np.any(m):
            out[m] = floor_dbfs[m]
    return out


def _infer_sideband_step(sym_offsets, all_offsets):
    """Estimate fundamental switching-ripple sideband spacing (60..300 kHz) around k*SYSclk."""
    src = sym_offsets if len(sym_offsets) >= 4 else (all_offsets if len(all_offsets) <= 8 else sym_offsets)
    if not src:
        return 0.0
    cands = [x / m for x in src for m in range(1, 11) if 60_000.0 <= x / m <= 300_000.0]
    best_score = (0, 0.0)
    best_ratios = []
    for s in cands:
        ratios = []
        for x in src:
            m = round(x / s)
            if 1 <= m <= 12 and abs(x - m * s) <= 8_000.0:
                ratios.append(x / m)
        score = (len(ratios), s)
        if len(ratios) >= 3 and score > best_score:
            best_score, best_ratios = score, ratios
    return float(statistics.median(best_ratios)) if best_ratios else 0.0


def _coalesce_entropy_detections(detections, *, max_edge_gap_hz=250_000.0):
    """Coalesce fragmented wideband/cellular sub-bands into single wide_mod entries."""
    if len(detections) < 2:
        return list(detections)
    ordered = sorted(detections, key=lambda d: d.freq_hz)
    groups = [[ordered[0]]]
    for det in ordered[1:]:
        prev = groups[-1][-1]
        edge_gap = (det.freq_hz - 0.5 * det.bw_hz) - (prev.freq_hz + 0.5 * prev.bw_hz)
        if edge_gap <= max_edge_gap_hz:
            groups[-1].append(det)
        else:
            groups.append([det])

    merged = []
    for grp in groups:
        max_bw = max(d.bw_hz for d in grp)
        min_bw = min(d.bw_hz for d in grp)
        sum_bw = sum(d.bw_hz for d in grp)
        if (len(grp) >= 3 and (max_bw >= 50_000.0 or sum_bw >= 65_000.0)) or (
            len(grp) >= 2 and min_bw >= 80_000.0
        ):
            lo_f = min(d.freq_hz - 0.5 * d.bw_hz for d in grp)
            hi_f = max(d.freq_hz + 0.5 * d.bw_hz for d in grp)
            best = max(grp, key=lambda d: (d.lo_hits >= 2, d.z_t))
            merged.append(
                EntropyDetection(
                    freq_hz=0.5 * (lo_f + hi_f),
                    peak_hz=best.peak_hz,
                    bw_hz=hi_f - lo_f,
                    z_t=best.z_t,
                    z_t_max=max(d.z_t_max for d in grp),
                    h_t=min(d.h_t for d in grp),
                    chan_z_t=max(d.chan_z_t for d in grp),
                    mean_snr_db=max(d.mean_snr_db for d in grp),
                    peak_snr_db=max(d.peak_snr_db for d in grp),
                    duty_pct=max(d.duty_pct for d in grp),
                    dbfs=max(d.dbfs for d in grp),
                    lo_hits=max(d.lo_hits for d in grp),
                    lo_cov=max(d.lo_cov for d in grp),
                    kind="wide_mod",
                )
            )
        else:
            merged.extend(grp)
    return merged


def filter_entropy_artifacts(
    detections,
    *,
    sysclk_hzs=(222_000_000.0,),
    pll1_hz=193_000_000.0,
):
    """Filter on-chip clocks, periodic SSC combs and host crystal harmonics, then coalesce wideband fragments."""
    if not detections:
        return [], []
    rem = sorted(detections, key=lambda d: d.freq_hz)
    rejected = []

    # 1a. On-chip k*SYSclk harmonics and symmetric/ripple switching sidebands (without masking adjacent wideband RF).
    rej_ids = set()
    for sysclk in sysclk_hzs:
        buckets = {}
        for idx, d in enumerate(rem):
            if idx in rej_ids or d.bw_hz > 150_000.0:
                continue
            k = round(d.freq_hz / sysclk)
            if k < 1:
                continue
            df = d.freq_hz - k * sysclk
            if abs(df) <= 1_500_000.0:
                buckets.setdefault(k, []).append((idx, df, d))
        sym_abs = []
        all_abs = []
        for items in buckets.values():
            for i, (_, df, _) in enumerate(items):
                if abs(df) <= 40_000.0:
                    continue
                all_abs.append(abs(df))
                if any(abs(df + other) <= 18_000.0 for j, (_, other, _) in enumerate(items) if j != i):
                    sym_abs.append(abs(df))
        ripple_hz = _infer_sideband_step(sym_abs, all_abs)
        for k, items in buckets.items():
            for i, (idx, df, d) in enumerate(items):
                direct = abs(df) <= 40_000.0
                mirror = any(abs(df + other) <= 18_000.0 for j, (_, other, _) in enumerate(items) if j != i)
                shared = any(abs(abs(df) - s) <= 18_000.0 for s in sym_abs)
                m_rip = round(abs(df) / ripple_hz) if ripple_hz >= 60_000.0 else 0
                mult = (
                    1 <= m_rip <= 12
                    and abs(abs(df) - m_rip * ripple_hz) <= max(15_000.0, 2_500.0 * m_rip)
                )
                if direct or mirror or shared or mult:
                    rej_ids.add(idx)
                    rejected.append(
                        Rejected(
                            freq_hz=d.freq_hz,
                            bw_hz=d.bw_hz,
                            snr_db=d.peak_snr_db,
                            reason="receiver_clock",
                            detail=f"{k}x{sysclk / 1e6:.0f}MHz ({df / 1e3:+.0f}kHz)",
                        )
                    )

    # 1b. raw14 Band-1 comb anchored at PLL1/2 (96.5 MHz) + n*~6.408 MHz with +-step/50 (~128 kHz) sidebands.
    if pll1_hz > 0.0:
        anchor = 0.5 * pll1_hz
        b1 = [
            (idx, d)
            for idx, d in enumerate(rem)
            if idx not in rej_ids and d.bw_hz <= 50_000.0 and anchor - 500_000.0 <= d.freq_hz <= 155_000_000.0
        ]
        cand_steps = [6_407_600.0]
        for i in range(len(b1)):
            for j in range(i + 1, len(b1)):
                df = b1[j][1].freq_hz - b1[i][1].freq_hz
                for dn in range(1, 10):
                    s = df / dn
                    if 6_200_000.0 <= s <= 6_600_000.0:
                        cand_steps.append(s)
        best_matches = []
        best_step = 6_407_600.0
        for s in cand_steps:
            sb = s / 50.0
            hits = []
            orders = set()
            for idx, d in b1:
                n = round((d.freq_hz - anchor) / s)
                if 0 <= n <= 9:
                    off = d.freq_hz - (anchor + n * s)
                    if (
                        abs(off) <= 18_000.0
                        or abs(abs(off) - sb) <= 18_000.0
                        or abs(abs(off) - 2.0 * sb) <= 22_000.0
                    ):
                        hits.append((idx, d, n, off))
                        orders.add(n)
            has_sb_pair = any(
                abs((hits[a][1].freq_hz - hits[b][1].freq_hz) - sb) <= 18_000.0
                for a in range(len(hits))
                for b in range(len(hits))
                if a != b
            )
            if ((len(orders) >= 2 and len(hits) >= 2) or (len(hits) >= 2 and has_sb_pair)) and len(hits) > len(
                best_matches
            ):
                best_matches = hits
                best_step = s
        for idx, d, n, off in best_matches:
            rej_ids.add(idx)
            rejected.append(
                Rejected(
                    freq_hz=d.freq_hz,
                    bw_hz=d.bw_hz,
                    snr_db=d.peak_snr_db,
                    reason="receiver_clock",
                    detail=f"{anchor / 1e6:.1f}+{n}x{best_step / 1e6:.3f}MHz ({off / 1e3:+.0f}kHz)",
                )
            )
    # 1c. Odd half-harmonics of SYSclk (e.g. 3/2, 5/2, 9/2, 11/2 of 222 MHz = 333/555/999/1221 MHz).
    for sysclk in sysclk_hzs:
        half_clk = 0.5 * sysclk
        half_hits = []
        for idx, d in enumerate(rem):
            if idx in rej_ids or d.bw_hz < 60_000.0 or d.z_t < 30.0 or d.duty_pct < 95.0:
                continue
            k = round(d.freq_hz / half_clk)
            if k < 3 or k % 2 == 0:
                continue
            df = d.freq_hz - k * half_clk
            if abs(df) <= 250_000.0:
                half_hits.append((idx, k, df, d))
        if len({k for _, k, _, _ in half_hits}) >= 2:
            for idx, k, df, d in half_hits:
                rej_ids.add(idx)
                rejected.append(
                    Rejected(
                        freq_hz=d.freq_hz,
                        bw_hz=d.bw_hz,
                        snr_db=d.peak_snr_db,
                        reason="receiver_clock",
                        detail=f"{k}x{half_clk / 1e6:.0f}MHz ({df / 1e3:+.0f}kHz)",
                    )
                )

    # 1d. Sub-harmonic SYSclk/5 (e.g. 44.4 MHz = 222/5 MHz) harmonics with periodic DMA/ripple sidebands.
    for sysclk in sysclk_hzs:
        sub5 = sysclk / 5.0
        b5 = {}
        for idx, d in enumerate(rem):
            if idx in rej_ids or d.bw_hz > 50_000.0:
                continue
            k = round(d.freq_hz / sub5)
            if k < 3 or k % 5 == 0:
                continue
            df = d.freq_hz - k * sub5
            if abs(df) <= 600_000.0:
                b5.setdefault(k, []).append((idx, df, d))
        sym5, all5 = [], []
        for items in b5.values():
            for i, (_, df, _) in enumerate(items):
                if abs(df) <= 35_000.0:
                    continue
                all5.append(abs(df))
                if any(abs(df + other) <= 15_000.0 for j, (_, other, _) in enumerate(items) if j != i):
                    sym5.append(abs(df))
        rip5 = _infer_sideband_step(sym5, all5)
        if rip5 >= 180_000.0:
            half_r = 0.5 * rip5
            odd_hits = sum(
                1
                for v in all5
                if round(v / half_r) % 2 == 1 and abs(v - round(v / half_r) * half_r) <= 15_000.0
            )
            if odd_hits >= 6:
                rip5 = half_r
        if rip5 >= 60_000.0:
            order_hits = {}
            for k, items in b5.items():
                matched = []
                for idx, df, d in items:
                    m_rip = round(abs(df) / rip5)
                    if 1 <= m_rip <= 5 and abs(abs(df) - m_rip * rip5) <= max(12_000.0, 2_000.0 * m_rip):
                        matched.append((idx, df, d))
                if matched:
                    order_hits[k] = matched
            if len(order_hits) >= 3:
                for k, matched in order_hits.items():
                    for idx, df, d in matched:
                        rej_ids.add(idx)
                        rejected.append(
                            Rejected(
                                freq_hz=d.freq_hz,
                                bw_hz=d.bw_hz,
                                snr_db=d.peak_snr_db,
                                reason="receiver_clock",
                                detail=f"{k}x{sub5 / 1e6:.1f}MHz ({df / 1e3:+.0f}kHz)",
                            )
                        )
    rem = [d for idx, d in enumerate(rem) if idx not in rej_ids]

    # 2. Periodic narrowband SSC / SMPS modulation combs (e.g. 31.3 kHz PCIe/Ethernet down-SSC at 250/500 MHz).
    narrow_idx = [i for i, d in enumerate(rem) if d.bw_hz <= 35_000.0]
    clusters = []
    if narrow_idx:
        cur = [narrow_idx[0]]
        for idx in narrow_idx[1:]:
            if rem[idx].freq_hz - rem[cur[-1]].freq_hz <= 1_000_000.0:
                cur.append(idx)
            else:
                clusters.append(cur)
                cur = [idx]
        clusters.append(cur)
    ssc_ids = set()
    for cl in clusters:
        if len(cl) < 5:
            continue
        bws = [rem[i].bw_hz for i in cl]
        if statistics.median(bws) > 4_500.0 or sum(1 for b in bws if b <= 5_500.0) < 0.80 * len(cl):
            continue
        fs_cl = [rem[i].freq_hz for i in cl]
        diffs = [fs_cl[k + 1] - fs_cl[k] for k in range(len(fs_cl) - 1)]
        cands = [diff / m for diff in diffs for m in (1, 2, 3, 4) if 18_000.0 <= diff / m <= 160_000.0]
        best_hits = 0
        best_s = 0.0
        for s in cands:
            hits = sum(
                1 for diff in diffs if 1 <= round(diff / s) <= 6 and abs(diff - round(diff / s) * s) <= 1_000.0
            )
            if hits > best_hits:
                best_hits, best_s = hits, s
        if best_hits >= max(4, int(0.75 * len(diffs))):
            teeth = set()
            for pos, diff in enumerate(diffs):
                m = round(diff / best_s)
                if 1 <= m <= 6 and abs(diff - m * best_s) <= 1_500.0:
                    teeth.add(pos)
                    teeth.add(pos + 1)
            tooth_fs = [fs_cl[p] for p in teeth]
            for pos, i in enumerate(cl):
                if pos in teeth or min(abs(fs_cl[pos] - tf) for tf in tooth_fs) <= 2.0 * best_s:
                    ssc_ids.add(i)
                    d = rem[i]
                    rejected.append(
                        Rejected(
                            freq_hz=d.freq_hz,
                            bw_hz=d.bw_hz,
                            snr_db=d.peak_snr_db,
                            reason="ssc_comb",
                            detail=f"step={best_s / 1e3:.1f}kHz (n={len(cl)})",
                        )
                    )
    rem = [d for i, d in enumerate(rem) if i not in ssc_ids]

    # 2b. Wide-span non-channelized periodic EMI combs (e.g. 60/61 MHz, 30/31 MHz, 240 MHz +- 972 kHz).
    rem, comb_rej = _filter_periodic_combs(
        rem,
        snr_fn=lambda d: d.peak_snr_db,
        max_bw_hz=550_000.0,
        min_seed_snr=6.0,
        tol_hz=4_500.0,
        min_teeth=8,
        min_adj1=4,
    )
    rejected.extend(comb_rej)

    # 3. Host PC crystal clock harmonic series sharing a single proportional ppm offset.
    rem, clk_rej = _filter_crystal_harmonics(
        rem,
        grids=(32_000_000.0, 12_000_000.0, 25_000_000.0, 30_000_000.0, 125_000_000.0),
        max_bw_hz=20_000.0,
        max_ppm=50.0,
        snr_fn=lambda d: d.peak_snr_db,
    )
    rejected.extend(clk_rej)

    # 4. Coalesce fragmented wideband/cellular detections.
    kept = _coalesce_entropy_detections(rem)
    kept.sort(key=lambda d: d.freq_hz)
    rejected.sort(key=lambda r: r.freq_hz)
    return kept, rejected


def suppress_entropy_rejected_bins(freqs, clean_zt, rejected, pad_hz=4_000.0):
    """Flatten clean Z_t spectrum bins belonging to post-scan rejected clock/comb artifacts."""
    out = clean_zt.copy()
    for rej in rejected:
        if rej.reason not in ("receiver_clock", "ssc_comb", "periodic_comb", "clock_harmonic", "guard_band_notch", "clock_spur_drift"):
            continue
        half = 0.5 * rej.bw_hz + pad_hz
        m = np.isfinite(out) & (np.abs(freqs - rej.freq_hz) <= half)
        if np.any(m):
            out[m] = 0.0
    return out
