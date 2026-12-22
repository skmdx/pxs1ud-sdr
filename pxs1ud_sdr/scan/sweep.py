# SPDX-License-Identifier: Apache-2.0 OR MIT
"""Dual-LO sweep acquisition and spectral signal detection."""
from collections import deque
from contextlib import closing
from dataclasses import asdict
import math
import time

import numpy as np

from .. import iq, wire
from ..receiver import ReceiverSession
from .plan import plan_segments
from ..rf import DC_MASK_HZ, HW_BAND_EDGES, _lo_allowed, grid_quantum, hw_band
from ..spectrum import dbfs, if_scale, sweep_fft_grid, welch_stats
from .artifacts import (
    _classify_bw, _coalesce_detections, _detect_tone_comb, _estimate_capture_floor,
    _is_clock_grid, _merge_runs, filter_rf_harmonics, filter_scan_artifacts, suppress_rejected_bins,
)
from .models import Capture, Detection, GridAnalysis, Rejected, _LiveWindow, _signals_overlap


def clean_live_psd(psd, t_cv, freqs, *, threshold_db=6.0):
    """Suppress center DC spike and unmodulated CW/clock spurs on a single live PSD frame."""
    n = len(psd)
    db = dbfs(psd).astype(np.float64, copy=True)
    # Remove baseband DC leak (+-2 bins around center) by bridging neighboring bins.
    mid = n // 2
    if 3 <= mid < n - 3:
        lo_v = float(np.median(db[mid - 5 : mid - 2]))
        hi_v = float(np.median(db[mid + 3 : mid + 6]))
        db[mid - 2 : mid + 3] = np.linspace(lo_v, hi_v, 5)

    df = float(freqs[1] - freqs[0]) if n > 1 else 1.0
    # Track local filter shape with a piecewise 20th-percentile baseline so analog
    # filter skirts do not pull a global floor down and merge the whole passband into one run.
    block = max(32, min(128, n // 32))
    if n >= 2 * block:
        edges = np.linspace(0, n, n // block + 1, dtype=int)
        centers = 0.5 * (edges[:-1] + edges[1:] - 1)
        vals = np.array([float(np.percentile(db[a:b], 20)) for a, b in zip(edges[:-1], edges[1:])], dtype=np.float64)
        floor = np.interp(np.arange(n, dtype=np.float64), centers, vals)
    else:
        q02 = float(np.percentile(db, 2))
        quiet = db[db <= q02 + 3.5]
        floor = float(np.median(quiet)) if len(quiet) >= 32 else q02 + 1.4
    snr = db - floor
    half_20k = max(4, int(round(20_000.0 / max(df, 1.0))))
    # All candidate windows use the same unmodified excess power.
    excess = np.where(snr >= 3.8, 10.0 ** (snr / 10.0) - 1.0, 0.0)
    for i0, i1 in _merge_runs(np.flatnonzero(snr >= threshold_db), max(1, int(round(8_000.0 / max(df, 1.0))))):
        seg = snr[i0 : i1 + 1]
        pk = i0 if i0 == i1 else i0 + int(seg.argmax())
        pk_snr = float(snr[pk])
        sp0, sp1 = i0, i1
        if len(seg) > 3:
            hi10 = np.flatnonzero(seg >= max(threshold_db, pk_snr - 10.0))
            if hi10[-1] - hi10[0] >= 3:
                continue
            sp0, sp1 = i0 + int(hi10[0]), i0 + int(hi10[-1])
        w0, w1 = max(0, pk - half_20k), min(n, pk + half_20k + 1)
        near = excess[max(0, pk-1):pk+2].sum()
        if near / max(float(excess[w0:w1].sum()), 1e-12) < .70:
            continue
        rho = 10.0 ** (pk_snr / 10.0)
        cv_cw = math.sqrt(2.0 * rho + 1.0) / (rho + 1.0)
        cv_pk = float(t_cv[pk])
        on_grid = _is_clock_grid(float(freqs[pk]))
        is_spur = cv_pk <= (max(0.55, 1.85 * cv_cw) if on_grid else max(0.35, 1.45 * cv_cw))
        if is_spur:
            s0, s1 = max(0, sp0 - 1), min(n, sp1 + 2)
            # Bridge cleanly across only the narrow suppressed spur using immediate neighbors.
            left_v = float(db[max(0, s0 - 1)])
            right_v = float(db[min(n - 1, s1)])
            db[s0:s1] = np.linspace(left_v, right_v, s1 - s0)
    return db


def analyze_grid(
    captures,
    start_hz,
    stop_hz,
    fs,
    nfft,
    passband_hz,
    *,
    dc_mask_hz=DC_MASK_HZ,
    threshold_db=6.0,
    merge_gap_hz=60_000.0,
    keep_cw=False,
    bank_rate_hz=0.0,
    band_ref=None,
):
    """Aggregate Dual-LO captures, returning both cleaned spectrum grid and detections."""
    if not captures:
        raise ValueError("no captures to analyze")
    quantum_hz, quantum_bins = grid_quantum(fs, nfft)
    df = fs / nfft
    offsets = np.fft.fftshift(np.fft.fftfreq(nfft, 1.0 / fs))
    valid_off = (np.abs(offsets) >= dc_mask_hz) & (np.abs(offsets) <= passband_hz)
    valid_idx = np.flatnonzero(valid_off)
    if len(valid_idx) == 0:
        raise ValueError("no valid FFT bins inside passband")

    origin_q = math.floor(start_hz / quantum_hz)
    origin_hz = origin_q * quantum_hz
    n_grid = math.ceil((stop_hz - origin_hz) / df) + 1
    freqs = origin_hz + np.arange(n_grid, dtype=np.float64) * df

    # Step 1: Per-capture AGC-safe thermal floor normalization using 2nd-percentile guard floor.
    q02_by_band = {}
    cap_db = []
    for cap in captures:
        db = dbfs(cap.psd)
        cap_db.append(db)
        q02_by_band.setdefault(hw_band(cap.lo_hz), []).append(float(np.percentile(db[valid_idx], 2)))

    # 75th percentile tracks the un-attenuated thermal floor: AGC pull-downs sit below it
    # (and use their own lower q02), while 100%-occupied >8 MHz LTE captures sit above it
    # and clamp back down to band_ref.
    resolved_ref = {b: float(np.percentile(vals, 75)) for b, vals in q02_by_band.items()}
    if band_ref:
        for b, val in band_ref.items():
            if b in resolved_ref:
                resolved_ref[b] = val

    count = np.zeros(n_grid, dtype=np.int32)
    snr_min = np.full(n_grid, np.inf, dtype=np.float64)
    snr_max = np.full(n_grid, -np.inf, dtype=np.float64)
    lo_at_max = np.zeros(n_grid, dtype=np.int64)
    cv_at_min = np.ones(n_grid, dtype=np.float64)
    dbfs_at_min = np.full(n_grid, -200.0, dtype=np.float64)

    half_nfft = nfft // 2
    for cap, db in zip(captures, cap_db):
        if (cap.lo_hz - origin_hz) % quantum_hz != 0:
            raise ValueError(f"LO {cap.lo_hz} Hz is not aligned to grid quantum {quantum_hz} Hz")
        floor_k = _estimate_capture_floor(db[valid_idx], resolved_ref[hw_band(cap.lo_hz)])
        rel = db - floor_k

        lo_bin = ((cap.lo_hz - origin_hz) // quantum_hz) * quantum_bins
        g_idx = lo_bin + (valid_idx - half_nfft)
        in_rng = (g_idx >= 0) & (g_idx < n_grid)
        gi = g_idx[in_rng]
        vi = valid_idx[in_rng]

        r = rel[vi]
        count[gi] += 1
        lt = r < snr_min[gi]
        if np.any(lt):
            gi_lt = gi[lt]
            vi_lt = vi[lt]
            snr_min[gi_lt] = r[lt]
            cv_at_min[gi_lt] = cap.t_cv[vi_lt]
            dbfs_at_min[gi_lt] = db[vi_lt]
        gt = r > snr_max[gi]
        if np.any(gt):
            gi_gt = gi[gt]
            snr_max[gi_gt] = r[gt]
            lo_at_max[gi_gt] = cap.lo_hz

    dual = (count >= 2) & (freqs >= start_hz) & (freqs <= stop_hz)
    for b in range(len(HW_BAND_EDGES) + 1):
        lo_e = 0 if b == 0 else HW_BAND_EDGES[b - 1]
        hi_e = HW_BAND_EDGES[b] if b < len(HW_BAND_EDGES) else math.inf
        m_b = dual & (freqs >= lo_e) & (freqs < hi_e)
        if np.any(m_b):
            vals = snr_min[m_b]
            cut = float(np.percentile(vals, 15))
            quiet_vals = vals[vals <= cut + 2.5]
            bias = float(np.median(quiet_vals)) if len(quiet_vals) >= 16 else 0.0
            if abs(bias) < 4.0:
                snr_min[m_b] -= bias
                snr_max[m_b] -= bias

    fine_gap_bins = max(1, int(round(15_000.0 / df)))
    rejected = []

    # Step 2: Detect LO-unstable artifacts (killed by Dual-LO min envelope).
    ghost_mask = dual & (snr_max >= threshold_db + 2.0) & (snr_min < threshold_db - 1.0)
    raw_ghosts = []
    for i0, i1 in _merge_runs(np.flatnonzero(ghost_mask), fine_gap_bins):
        seg = snr_max[i0 : i1 + 1]
        pk_rel = int(np.argmax(seg))
        pk = i0 + pk_rel
        bw = (i1 - i0 + 1) * df
        raw_ghosts.append((float(freqs[pk]), float(bw), float(seg[pk_rel]), int(lo_at_max[pk])))

    # Step 3: Extract fine Dual-LO-verified candidates; peel isolated narrow spikes off wideband runs
    # so a single clock/CW/transient spur cannot swallow an underlying TV or LTE channel.
    stable_mask = dual & (snr_min >= threshold_db)
    work_mask = stable_mask.copy()
    work_snr = snr_min.copy()
    candidates = []
    strong_clock_spurs = []
    half_20k = max(4, int(round(20_000.0 / df)))
    min_rem_bins = max(10, int(round(12_000.0 / df)))
    queue = deque((i0, i1, 0) for i0, i1 in _merge_runs(np.flatnonzero(stable_mask), fine_gap_bins))

    def _peel_spike(i0, i1, pk, bw_10, peels):
        if peels >= 8 or (i1 - i0 + 1) <= 10:
            return
        half_m = max(2, min(6, int(math.ceil(0.5 * bw_10 / df)) + 1))
        m0 = max(i0, pk - half_m)
        m1 = min(i1, pk + half_m)
        work_mask[m0 : m1 + 1] = False
        work_snr[m0 : m1 + 1] = -np.inf
        rem_idx = np.flatnonzero(work_mask[i0 : i1 + 1])
        if len(rem_idx) < min_rem_bins:
            return
        for s0, s1 in _merge_runs(i0 + rem_idx, fine_gap_bins):
            if int(np.count_nonzero(work_mask[s0 : s1 + 1])) >= min_rem_bins:
                queue.append((s0, s1, peels + 1))

    while queue:
        i0, i1, peels = queue.popleft()
        seg_snr = work_snr[i0 : i1 + 1]
        seg_valid = np.isfinite(seg_snr)
        if not np.any(seg_valid):
            continue
        pk_rel = int(np.argmax(seg_snr))
        pk = i0 + pk_rel
        pk_snr = float(seg_snr[pk_rel])
        if pk_snr < threshold_db:
            continue

        run_bw = float((i1 - i0 + 1) * df)
        active_bins = int(np.count_nonzero(work_mask[i0 : i1 + 1]))
        active_bw = float(active_bins * df)
        cut10 = max(threshold_db, pk_snr - 10.0)
        hi10 = np.flatnonzero(seg_snr >= cut10)
        bw_10 = float((hi10[-1] - hi10[0] + 1) * df) if len(hi10) else float(df)
        avg_snr = float(seg_snr[hi10].mean()) if len(hi10) else pk_snr

        # Measure pk's contiguous -10 dB lobe so 2+ distant spikes on a wideband channel
        # (e.g. 478.93 MHz + 480.00 MHz on a 5.6 MHz TV channel) still peel individually.
        spk_bw = bw_10
        spk_hi10 = hi10
        if run_bw >= 250_000.0 and active_bw >= 180_000.0 and 0 < len(hi10) <= min(28, int(0.05 * active_bins)):
            lo_p = pk_rel
            while lo_p > 0 and seg_snr[lo_p - 1] >= cut10:
                lo_p -= 1
            hi_p = pk_rel
            last_rel = len(seg_snr) - 1
            while hi_p < last_rel and seg_snr[hi_p + 1] >= cut10:
                hi_p += 1
            if (hi_p - lo_p + 1) <= 6:
                spk_bw = float((hi_p - lo_p + 1) * df)
                spk_hi10 = np.arange(lo_p, hi_p + 1)

        on_wide_pedestal = spk_bw <= 6.0 * df and run_bw >= 250_000.0 and active_bw >= 180_000.0
        if on_wide_pedestal:
            bw_10 = spk_bw
            avg_snr = float(seg_snr[spk_hi10].mean()) if len(spk_hi10) else pk_snr
        safe_snr = np.where(seg_valid, seg_snr, 0.0)
        ex_lin = np.where(seg_valid, np.maximum(10.0 ** (safe_snr / 10.0) - 1.0, 0.0), 0.0)
        f_seg = freqs[i0 : i1 + 1]
        if on_wide_pedestal and len(spk_hi10):
            s_ex = ex_lin[spk_hi10]
            s_tot = float(s_ex.sum())
            f_cent = float((f_seg[spk_hi10] * s_ex).sum() / s_tot) if s_tot > 0 else float(freqs[pk])
        else:
            tot_ex = float(ex_lin.sum())
            f_cent = float((f_seg * ex_lin).sum() / tot_ex) if tot_ex > 0 else float(freqs[pk])

        # 3-bin concentration over >3.8 dB pedestal bins within +-20 kHz (avoids AWGN contamination).
        w0 = max(0, pk - half_20k)
        w1 = min(n_grid, pk + half_20k + 1)
        win_snr = work_snr[w0:w1]
        win_valid = dual[w0:w1] & np.isfinite(win_snr) & (win_snr >= 3.8)
        win_safe = np.where(win_valid, win_snr, 0.0)
        win_ex = np.where(win_valid, np.maximum(10.0 ** (win_safe / 10.0) - 1.0, 0.0), 0.0)
        c0 = max(0, pk - 1 - w0)
        c1 = min(len(win_ex), pk + 2 - w0)
        conc3 = float(win_ex[c0:c1].sum() / max(float(win_ex.sum()), 1e-12))
        conc3_eff = conc3
        if on_wide_pedestal and int(np.count_nonzero(win_valid)) >= 12:
            ped_ex = float(np.median(win_ex[win_valid]))
            ex_above = np.maximum(win_ex - ped_ex, 0.0)
            tot_above = float(ex_above.sum())
            if tot_above > 0.0:
                conc3_eff = max(conc3, float(ex_above[c0:c1].sum() / tot_above))

        rho = 10.0 ** (pk_snr / 10.0)
        cv_cw = math.sqrt(2.0 * rho + 1.0) / (rho + 1.0)
        t_cv = float(cv_at_min[pk])

        # Keep 0.55 CV cap on exact 1 MHz clocks, but tighten non-1 MHz 0.25 MHz sub-grid
        # (.25/.50/.75 MHz) so AM/VOR carriers (e.g. 114.75 MHz) survive.
        on_1m_grid = _is_clock_grid(float(freqs[pk]), step_hz=1_000_000.0)
        on_clock_grid = on_1m_grid or _is_clock_grid(float(freqs[pk]))
        clock_cv_cap = 0.55 if on_1m_grid else 0.32
        is_clock_spur = (
            on_clock_grid
            and bw_10 <= 3.5 * df
            and conc3_eff >= 0.70
            and t_cv <= max(clock_cv_cap, 1.85 * cv_cw)
        )
        is_cw_spur = (
            (bw_10 <= 3.5 * df and conc3_eff >= 0.65 and t_cv <= max(0.35, 1.45 * cv_cw))
            or (bw_10 <= 2.2 * df and conc3_eff >= 0.85 and t_cv <= max(0.50, 1.75 * cv_cw))
            or (bw_10 <= 3.5 * df and conc3_eff >= 0.96 and t_cv <= max(0.65, 1.85 * cv_cw))
        )
        if is_clock_spur:
            if pk_snr >= 15.0:
                strong_clock_spurs.append((float(freqs[pk]), pk_snr))
            rejected.append(
                Rejected(
                    freq_hz=float(freqs[pk]),
                    bw_hz=bw_10,
                    snr_db=round(pk_snr, 1),
                    reason="clock_spur",
                    detail=f"conc3={conc3_eff:.2f}, cv={t_cv:.2f}",
                )
            )
            _peel_spike(i0, i1, pk, bw_10, peels)
            continue
        if is_cw_spur and not keep_cw:
            rejected.append(
                Rejected(
                    freq_hz=float(freqs[pk]),
                    bw_hz=bw_10,
                    snr_db=round(pk_snr, 1),
                    reason="cw_spur",
                    detail=f"conc3={conc3_eff:.2f}, cv={t_cv:.2f}",
                )
            )
            _peel_spike(i0, i1, pk, bw_10, peels)
            continue

        if on_wide_pedestal:
            _peel_spike(i0, i1, pk, bw_10, peels)
        elif active_bins >= 36:
            comb_in = seg_snr if np.all(seg_valid) else np.where(seg_valid, seg_snr, float(np.median(seg_snr[seg_valid])))
            comb_hit = _detect_tone_comb(comb_in, df)
            if comb_hit is not None:
                lag_hz, ac = comb_hit
                rejected.append(
                    Rejected(
                        freq_hz=f_cent,
                        bw_hz=bw_10,
                        snr_db=round(pk_snr, 1),
                        reason="tone_comb",
                        detail=f"lag={lag_hz / 1e3:.2f}kHz, ac={ac:.2f}",
                    )
                )
                continue

        candidates.append(
            Detection(
                freq_hz=f_cent,
                peak_hz=float(freqs[pk]),
                bw_hz=bw_10,
                snr_db=round(pk_snr, 1),
                avg_snr_db=round(avg_snr, 1),
                dbfs=round(float(dbfs_at_min[pk]), 1),
                t_cv=round(t_cv, 3),
                conc3=round(conc3, 3),
                kind="cw" if is_cw_spur else _classify_bw(bw_10),
            )
        )

    # Step 3b: Reject DMA-bank modulation sidebands of strong on-chip clock spurs (f_clk +- f_bank).
    if bank_rate_hz > 0.0 and strong_clock_spurs:
        after_sb = []
        for cand in candidates:
            sb_match = None
            if cand.bw_hz <= 12_000.0:
                for f_clk, snr_clk in strong_clock_spurs:
                    if snr_clk >= cand.snr_db + 8.0 and abs(abs(cand.freq_hz - f_clk) - bank_rate_hz) <= 5_000.0:
                        sb_match = f_clk
                        break
            if sb_match is not None:
                rejected.append(
                    Rejected(
                        freq_hz=cand.freq_hz,
                        bw_hz=cand.bw_hz,
                        snr_db=cand.snr_db,
                        reason="spur_sideband",
                        detail=f"DMA sideband of {sb_match / 1e6:.3f} MHz (+-{bank_rate_hz / 1e3:.1f} kHz)",
                    )
                )
            else:
                after_sb.append(cand)
        candidates = after_sb

    # Step 3c: Coalesce surviving modulated fragments belonging to the same wideband/OFDM channel.
    candidates = _coalesce_detections(candidates, merge_gap_hz)

    # Step 4: In-band true RF harmonic check (2x..5x of a stronger surviving real signal).
    kept, harm_rej = filter_rf_harmonics(candidates)
    rejected.extend(harm_rej)

    # Step 5: Diagnose LO-unstable ghosts against surviving signals.
    for f_g, bw_g, snr_g, lo_g in raw_ghosts:
        reason = "lo_ghost"
        detail = f"LO={lo_g / 1e6:.3f} MHz"
        mirror = 2 * lo_g - f_g
        harm3_inv = 4 * lo_g - f_g
        harm3_pos = f_g + 2 * lo_g
        harm5_inv = 6 * lo_g - f_g
        for s in kept:
            tol = max(30_000.0, 0.5 * (bw_g + s.bw_hz))
            if abs(mirror - s.freq_hz) <= tol:
                reason = "iq_image"
                detail = f"mirror of {s.freq_hz / 1e6:.3f} MHz @ LO={lo_g / 1e6:.3f}"
                break
            if abs(harm3_inv - s.freq_hz) <= tol or abs(harm3_pos - s.freq_hz) <= tol:
                reason = "lo_harmonic_3x"
                detail = f"3x LO alias of {s.freq_hz / 1e6:.3f} MHz @ LO={lo_g / 1e6:.3f}"
                break
            if abs(harm5_inv - s.freq_hz) <= tol:
                reason = "lo_harmonic_5x"
                detail = f"5x LO alias of {s.freq_hz / 1e6:.3f} MHz @ LO={lo_g / 1e6:.3f}"
                break
        else:
            if f_g < iq.BAND3_START and harm3_inv >= iq.BAND3_START:
                detail = f"LO={lo_g / 1e6:.3f} (3x->{harm3_inv / 1e6:.3f} MHz)"
        rejected.append(
            Rejected(
                freq_hz=f_g,
                bw_hz=bw_g,
                snr_db=round(snr_g, 1),
                reason=reason,
                detail=detail,
            )
        )

    rejected.sort(key=lambda r: r.freq_hz)

    # Build smooth AGC-leveled clean spectrum in dBFS/Hz with RF-fixed spurs/harmonics flattened.
    floor_dbfs = np.full(n_grid, np.nan, dtype=np.float64)
    for b in range(len(HW_BAND_EDGES) + 1):
        lo_e = 0 if b == 0 else HW_BAND_EDGES[b - 1]
        hi_e = HW_BAND_EDGES[b] if b < len(HW_BAND_EDGES) else math.inf
        m_b = dual & (freqs >= lo_e) & (freqs < hi_e)
        if np.any(m_b) and b in resolved_ref:
            floor_dbfs[m_b] = resolved_ref[b] + 1.4
    clean_dbfs = np.where(dual, floor_dbfs + snr_min, np.nan)
    clean_dbfs = suppress_rejected_bins(freqs, clean_dbfs, floor_dbfs, rejected)

    return GridAnalysis(
        freqs=freqs,
        clean_dbfs=clean_dbfs,
        floor_dbfs=floor_dbfs,
        dual=dual,
        detections=kept,
        rejected=rejected,
    )


def analyze_captures(
    captures,
    start_hz,
    stop_hz,
    fs,
    nfft,
    passband_hz,
    *,
    dc_mask_hz=DC_MASK_HZ,
    threshold_db=6.0,
    merge_gap_hz=60_000.0,
    keep_cw=False,
    bank_rate_hz=0.0,
    band_ref=None,
):
    """Aggregate Dual-LO captures and mechanically reject noise, LO ghosts, CW spurs and harmonics."""
    res = analyze_grid(
        captures,
        start_hz,
        stop_hz,
        fs,
        nfft,
        passband_hz,
        dc_mask_hz=dc_mask_hz,
        threshold_db=threshold_db,
        merge_gap_hz=merge_gap_hz,
        keep_cw=keep_cw,
        bank_rate_hz=bank_rate_hz,
        band_ref=band_ref,
    )
    return res.detections, res.rejected


def iter_centers(endpoint, centers, profile, banks, nfft, win, scale, pga, lna, mixer, lpf, fast_tune):
    """Forward receiver events and finish each LO with one capture (or None for a gap)."""
    fast_tune = wire.use_fast_tune("sweep", pga, fast_tune)
    p = iq.PROFILES[profile]
    dec = iq.IQDecimator(1)
    with closing(ReceiverSession(endpoint)) as session:
        for idx, hz in enumerate(centers, 1):
            buf = bytearray()
            grid = None
            fmt = p.wire_format
            for msg in session.sweep(idx, int(hz), profile=profile, banks=banks, pga=pga,
                                     lna=lna, mixer=mixer, lpf=lpf, fast_tune=fast_tune):
                ev = msg["event"]
                if ev == "start":
                    fmt = msg["format"]
                    grid = sweep_fft_grid(nfft, profile, float(p.rate), wire.sample_rate(msg), scale, lpf)
                    buf.clear()
                elif ev == "data":
                    if grid is None:
                        raise ValueError("received I/Q before start")
                    buf.extend(dec.complex_float(msg["data"], fmt))
                    continue
                elif ev == "skip":
                    grid = None
                yield msg
            cap = None
            if grid is not None and len(buf) >= nfft * 8:
                actual_scale, bins = grid
                psd, cv = welch_stats(np.frombuffer(buf, dtype=np.complex64), nfft, win, actual_scale)
                cap = Capture(lo_hz=int(hz), psd=psd[bins], t_cv=cv[bins])
            yield cap


def _capture_centers(
    endpoint, centers, profile, banks, nfft, win, scale, pga=0, lna=0, mixer=0, lpf=0, fast_tune=False, on_capture=None
):
    results = []
    skipped = []
    idx = 0
    steps = iter_centers(endpoint, centers, profile, banks, nfft, win, scale, pga, lna, mixer, lpf, fast_tune)
    with closing(steps):
        for item in steps:
            if isinstance(item, dict):
                if item["event"] == "skip":
                    skipped.append((item["hz"], item.get("reason", "skip")))
                continue
            if item is not None:
                results.append(item)
            if on_capture is not None:
                on_capture(idx, item)
            idx += 1
    return results, skipped


def _probe_subharmonics(endpoint, detections, covered_ranges, profile, dwell_s, banks_override, nfft, threshold_db, keep_cw, pga, lna, mixer, lpf, fast_tune):
    """Dual-LO verify f/2 and f/3 outside the scanned range to catch LNA/TX harmonics cleanly."""
    # Group needed out-of-band subharmonic intervals [f_sub - span, f_sub + span].
    probe_targets = []
    for idx, det in enumerate(detections):
        for mult in (2, 3):
            f_sub = det.freq_hz / mult
            if any(a <= f_sub <= b for a, b in covered_ranges):
                continue
            if not _lo_allowed(round(f_sub)):
                continue
            span = max(80_000.0, 0.75 * det.bw_hz / mult)
            probe_targets.append((idx, mult, f_sub, span))
    if not probe_targets:
        return detections, []

    # Merge nearby probe targets into compact sub-band dual-LO scans.
    probe_targets.sort(key=lambda t: t[2])
    windows = []
    for _, _, f_sub, span in probe_targets:
        lo_f = max(wire.FREQ_MIN, int(f_sub - span))
        hi_f = min(wire.FREQ_MAX, int(f_sub + span))
        if windows and lo_f <= windows[-1][1] + 2_000_000 and hw_band(lo_f) == hw_band(windows[-1][0]):
            windows[-1] = (windows[-1][0], max(windows[-1][1], hi_f))
        else:
            windows.append((lo_f, hi_f))

    # Run Dual-LO real-signal detection on each compact sub-harmonic window.
    probed_funds = []
    for w_lo, w_hi in windows:
        for segment in plan_segments(w_lo, w_hi, profile, nfft):
            seg_lo, seg_hi, seg_prof, fs, pb, centers = segment
            p = iq.PROFILES[seg_prof]
            banks = segment.bank_count(nfft, dwell_s, banks_override)
            _, win, scale = if_scale(nfft, fs, seg_prof, lpf)
            caps, _ = _capture_centers(endpoint, centers, seg_prof, banks, nfft, win, scale, pga, lna, mixer, lpf, fast_tune)
            if caps:
                sub_dets, _ = analyze_captures(
                    caps,
                    seg_lo,
                    seg_hi,
                    fs,
                    nfft,
                    pb,
                    threshold_db=threshold_db,
                    keep_cw=keep_cw,
                    bank_rate_hz=fs / p.bank_samples,
                )
                probed_funds.extend(sub_dets)

    if not probed_funds:
        return detections, []

    kept = []
    extra_rejected = []
    for det in detections:
        match = None
        for fund in probed_funds:
            if fund.snr_db < det.snr_db + 10.0:
                continue
            for mult in (2, 3):
                tol = max(25_000.0, 0.5 * det.bw_hz + mult * 0.25 * fund.bw_hz)
                if (
                    abs(det.freq_hz - mult * fund.freq_hz) <= tol
                    and det.bw_hz <= (mult + 2.0) * max(fund.bw_hz, 8_000.0)
                    and fund.bw_hz >= 0.2 * det.bw_hz / mult
                ):
                    match = (mult, fund)
                    break
            if match:
                break
        if match:
            mult, fund = match
            extra_rejected.append(
                Rejected(
                    freq_hz=det.freq_hz,
                    bw_hz=det.bw_hz,
                    snr_db=det.snr_db,
                    reason="rf_harmonic",
                    detail=f"{mult}x of {fund.freq_hz / 1e6:.3f} MHz (+{fund.snr_db:.1f} dB verified)",
                )
            )
        else:
            kept.append(det)
    return kept, extra_rejected


def scan_band(
    endpoint,
    start_hz,
    stop_hz,
    *,
    profile="auto",
    dwell_s=0.025,
    banks=None,
    nfft=16384,
    threshold_db=6.0,
    keep_cw=False,
    probe_subharmonics=True,
    pga=0,
    lna=0,
    mixer=0,
    lpf=0,
    fast_tune=False,
    on_start=None,
    on_signal=None,
):
    iq.validate_pga(pga)
    iq.validate_lna(lna)
    iq.validate_mixer(mixer)
    iq.validate_lpf(lpf)
    planned = plan_segments(start_hz, stop_hz, profile, nfft)
    counts = [segment.bank_count(nfft, dwell_s, banks) for segment in planned]
    total_steps = sum(len(segment.centers) for segment in planned)
    used_profiles = dict.fromkeys(segment.profile for segment in planned)

    if on_start is not None:
        on_start(
            {
                "start_hz": start_hz,
                "stop_hz": stop_hz,
                "profile": "+".join(used_profiles),
                "lo_steps": total_steps,
                "nfft": nfft,
                "dwell_s": dwell_s,
                "threshold_db": threshold_db,
            }
        )

    t0 = time.monotonic()
    all_dets = []
    all_rej = []
    all_skipped = []
    live_pool = []

    def emit_live(cands):
        if on_signal is None or not cands:
            return
        fresh = [
            d
            for d in cands
            if not any(_signals_overlap(d.freq_hz, d.bw_hz, e.freq_hz, e.bw_hz) for e in live_pool)
        ]
        if not fresh:
            return
        live_pool.extend(fresh)
        kept, _ = filter_rf_harmonics(live_pool)
        if len(kept) >= 3:
            kept, _ = filter_scan_artifacts(kept)
        kept_ids = {id(k) for k in kept}
        for d in fresh:
            if id(d) in kept_ids:
                on_signal(asdict(d))

    for segment, seg_banks in zip(planned, counts, strict=True):
        seg_lo, seg_hi, seg_prof, fs, pb, centers = segment
        p = iq.PROFILES[seg_prof]
        offsets, win, scale = if_scale(nfft, fs, seg_prof, lpf)
        on_capture = None
        lwin = None
        if on_signal is not None:
            valid_idx = np.flatnonzero((np.abs(offsets) >= DC_MASK_HZ) & (np.abs(offsets) <= pb))
            q02_by_band = {}
            lwin = _LiveWindow(seg_lo, seg_hi, centers, pb, hold_margin_hz=120_000, left_pad_hz=150_000)
            bank_rate_hz = fs / p.bank_samples

            def _on_capture(
                step_idx,
                cap,
                *,
                _lwin=lwin,
                _q02=q02_by_band,
                _vidx=valid_idx,
                _fs=fs,
                _pb=pb,
                _br=bank_rate_hz,
                _last=len(centers) - 1,
            ):
                if cap is not None:
                    db = dbfs(cap.psd)
                    _q02.setdefault(hw_band(cap.lo_hz), []).append(float(np.percentile(db[_vidx], 2)))
                if step_idx == _last:
                    return
                sl = _lwin.slice_for(step_idx, cap)
                if sl is None:
                    return
                win_caps, win_lo, settled_hi, emit_limit, _ = sl
                ref = {b: float(np.percentile(vals, 75)) for b, vals in _q02.items()}
                s_dets, _ = analyze_captures(
                    win_caps,
                    win_lo,
                    settled_hi,
                    _fs,
                    nfft,
                    _pb,
                    threshold_db=threshold_db,
                    keep_cw=keep_cw,
                    bank_rate_hz=_br,
                    band_ref=ref,
                )
                emit_live(_lwin.split_ready(s_dets, emit_limit, False))

            on_capture = _on_capture

        caps, skipped = _capture_centers(
            endpoint,
            centers,
            seg_prof,
            seg_banks,
            nfft,
            win,
            scale,
            pga,
            lna,
            mixer,
            lpf,
            fast_tune,
            on_capture=on_capture,
        )
        dets, rej = analyze_captures(
            caps,
            seg_lo,
            seg_hi,
            fs,
            nfft,
            pb,
            threshold_db=threshold_db,
            keep_cw=keep_cw,
            bank_rate_hz=fs / p.bank_samples,
        )
        if lwin is not None:
            emit_live([d for d in dets if d.freq_hz >= lwin.cursor])
        all_dets.extend(dets)
        all_rej.extend(rej)
        all_skipped.extend(skipped)

    # Cross-segment in-band RF harmonic check (e.g. FM 80.2 MHz vs 160.4 MHz across split segments).
    all_dets, cross_harm = filter_rf_harmonics(all_dets)
    all_rej.extend(cross_harm)
    lo_plans = [(segment.centers, segment.half_width) for segment in planned]
    all_dets, art_rej = filter_scan_artifacts(all_dets, lo_plans=lo_plans)
    all_rej.extend(art_rej)

    if probe_subharmonics and all_dets:
        covered = [(segment.start, segment.stop) for segment in planned]
        all_dets, extra = _probe_subharmonics(
            endpoint, all_dets, covered, profile, dwell_s, banks, nfft, threshold_db, keep_cw, pga, lna, mixer, lpf, fast_tune
        )
        all_rej.extend(extra)

    all_dets.sort(key=lambda d: d.freq_hz)
    all_rej.sort(key=lambda r: r.freq_hz)
    elapsed = round(time.monotonic() - t0, 2)
    return {
        "start_hz": start_hz,
        "stop_hz": stop_hz,
        "profile": "+".join(used_profiles),
        "nfft": nfft,
        "dwell_s": dwell_s,
        "threshold_db": threshold_db,
        "pga": pga,
        "lna": lna,
        "mixer": mixer,
        "lpf": lpf,
        "lo_steps": total_steps,
        "skipped": all_skipped,
        "elapsed_s": elapsed,
        "signals": [asdict(d) for d in all_dets],
        "rejected": [asdict(r) for r in all_rej],
    }
