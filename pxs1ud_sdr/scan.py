# SPDX-License-Identifier: Apache-2.0 OR MIT
"""Detect real RF signals while mechanically rejecting noise, spurs, images and harmonics."""

import argparse
from collections import deque
from dataclasses import asdict, dataclass
from fractions import Fraction
import json
import math
from pathlib import Path
import re
import statistics
import sys
import time

import numpy as np

from . import iq, specan, wire

# Usable clean half-passband per profile (well inside IF_RESPONSE flatness).
PROFILE_PASSBAND_HZ = {
    "raw12": 4_000_000,
    "fir4": 2_000_000,
    "raw14": 5_000_000,
    "raw16": 5_000_000,
    "raw19": 5_000_000,
    "raw20": 5_000_000,
}
DC_MASK_HZ = 60_000
# Hardware band edges on SMS2270 (Band 0 <84M, Band 1 84..150M, Band 2 150..356M, Band 3 >=356M).
HW_BAND_EDGES = (84_000_000, 150_000_000, iq.BAND3_START)
# Stock sel=8 (raw12/fir4) spur-avoidance silently shifts SYSclk away from 180 MHz around every k*90 MHz:
# 204 MHz @ 90M, 192 MHz @ 180M, 188 MHz @ 270M, 186 MHz @ 360/450M, 184 MHz @ 540..990M, 182 MHz @ 1080/1170M.
SEL8_SHIFT_RANGES = (
    (83_500_000, 96_500_000),
    *((k * 90_000_000 - 5_500_000, k * 90_000_000 + 5_500_000) for k in range(2, 14)),
)
SEL8_SHIFT_RANGE = SEL8_SHIFT_RANGES[0]
FREQ_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([kKmMgG]?)(?:[hH][zZ])?\s*$")
FREQ_UNITS = {"": 1, "k": 1_000, "m": 1_000_000, "g": 1_000_000_000}


@dataclass(frozen=True)
class Capture:
    lo_hz: int
    psd: np.ndarray
    t_cv: np.ndarray


@dataclass(frozen=True)
class Detection:
    freq_hz: float
    peak_hz: float
    bw_hz: float
    snr_db: float
    avg_snr_db: float
    dbfs: float
    t_cv: float
    conc3: float
    kind: str


@dataclass(frozen=True)
class Rejected:
    freq_hz: float
    bw_hz: float
    snr_db: float
    reason: str
    detail: str = ""


@dataclass(frozen=True)
class GridAnalysis:
    freqs: np.ndarray
    clean_dbfs: np.ndarray
    floor_dbfs: np.ndarray
    dual: np.ndarray
    detections: list[Detection]
    rejected: list[Rejected]


@dataclass(frozen=True)
class EntropyCapture:
    lo_hz: int
    slices: int
    dt_slice: float
    h_t: np.ndarray
    z_t: np.ndarray
    chan_z_t: np.ndarray
    mean_psd: np.ndarray
    mean_snr: np.ndarray
    peak_snr: np.ndarray
    duty: np.ndarray


@dataclass(frozen=True)
class EntropyDetection:
    freq_hz: float
    peak_hz: float
    bw_hz: float
    z_t: float
    z_t_max: float
    h_t: float
    chan_z_t: float
    mean_snr_db: float
    peak_snr_db: float
    duty_pct: float
    dbfs: float
    lo_hits: int
    lo_cov: int
    kind: str


@dataclass(frozen=True)
class EntropyGridAnalysis:
    freqs: np.ndarray
    clean_zt: np.ndarray
    detections: list[EntropyDetection]
    rejected: list[Rejected]


def parse_freq(text):
    m = FREQ_RE.match(text)
    if not m:
        raise ValueError(f"invalid frequency: {text!r}")
    hz = round(float(m.group(1)) * FREQ_UNITS[m.group(2).lower()])
    if not wire.FREQ_MIN <= hz <= wire.FREQ_MAX:
        raise ValueError(
            f"frequency {hz / 1e6:.3f} MHz outside {wire.FREQ_MIN / 1e6:.2f}–{wire.FREQ_MAX / 1e6:.1f} MHz"
        )
    return hz


def hw_band(hz):
    for idx, edge in enumerate(HW_BAND_EDGES):
        if hz < edge:
            return idx
    return len(HW_BAND_EDGES)


def _receiver_range(start_hz, stop_hz):
    if start_hz > stop_hz:
        raise ValueError("start frequency must not exceed stop frequency")
    lo = max(start_hz, wire.FREQ_MIN)
    hi = min(stop_hz, wire.FREQ_MAX)
    if lo > hi:
        raise ValueError("frequency range outside receiver limits")
    return lo, hi


def in_sel8_shift(lo_hz, hi_hz=None):
    """Return True if [lo_hz, hi_hz] overlaps any stock sel=8 spur-avoidance clock-shift zone."""
    end = lo_hz if hi_hz is None else hi_hz
    return any(lo_hz <= s_hi and end >= s_lo for s_lo, s_hi in SEL8_SHIFT_RANGES)


def split_profile_ranges(start_hz, stop_hz, profile):
    """Split [start_hz, stop_hz] into (sub_start, sub_stop, concrete_profile) segments."""
    cur, stop_hz = _receiver_range(start_hz, stop_hz)
    if profile != "auto":
        return [(cur, stop_hz, profile)]
    segments = []
    for s_lo, s_hi in SEL8_SHIFT_RANGES:
        if s_hi < cur:
            continue
        if s_lo > stop_hz:
            break
        if cur < s_lo:
            segments.append((cur, s_lo - 1, "raw12"))
        end = min(stop_hz, s_hi)
        segments.append((max(cur, s_lo), end, "raw14"))
        cur = end + 1
    if cur <= stop_hz:
        segments.append((cur, stop_hz, "raw12"))
    return segments


def grid_quantum(fs, nfft):
    """Return exact integer-Hz stride (quantum_hz, quantum_bins) matching the FFT bin grid."""
    # The DMA sample clock is SYSclk / 15. Keep its fractional Hz when
    # callers supply a float (244 MHz / 15 for raw16).
    df = Fraction(fs).limit_denominator(15) / nfft
    return df.numerator, df.denominator


def _lo_allowed(hz, profile=None):
    if not wire.FREQ_MIN <= hz <= wire.FREQ_MAX:
        return False
    if profile in ("raw12", "fir4") and in_sel8_shift(hz):
        return False
    return True


def _prev_prime(n):
    k = max(2, int(n))
    while k > 2:
        if all(k % d for d in range(2, int(math.isqrt(k)) + 1)):
            return k
        k -= 1
    return 2


def plan_centers(start_hz, stop_hz, fs, nfft, passband_hz, dc_mask_hz=DC_MASK_HZ, profile=None):
    """Plan LO centers snapped to exact FFT-grid quanta so every target frequency gets >=2 LOs."""
    quantum_hz, _ = grid_quantum(fs, nfft)
    max_step = passband_hz - dc_mask_hz - quantum_hz
    if max_step <= quantum_hz:
        raise ValueError("passband too narrow for dual-LO overlap")
    # Prime multiple of quantum_hz avoids commensurability with 0.25/1/5/6 MHz grids.
    step_q = _prev_prime(int(max_step * 0.94) // quantum_hz)
    step_hz = step_q * quantum_hz
    half_q = _prev_prime(max(2, step_q // 2))
    half_hz = half_q * quantum_hz

    start_hz, stop_hz = _receiver_range(start_hz, stop_hz)
    seg_lo, seg_hi = wire.FREQ_MIN, wire.FREQ_MAX
    if profile in ("raw12", "fir4"):
        for g_lo, g_hi in SEL8_SHIFT_RANGES:
            if stop_hz < g_lo:
                seg_hi = min(seg_hi, g_lo - 1)
            elif start_hz > g_hi:
                seg_lo = max(seg_lo, g_hi + 1)

    first = math.ceil(max(seg_lo, start_hz - step_hz) / quantum_hz) * quantum_hz
    last = math.floor(min(seg_hi, stop_hz + step_hz) / quantum_hz) * quantum_hz
    centers = {hz for hz in range(first, last + 1, step_hz) if _lo_allowed(hz, profile)}
    if first <= last and _lo_allowed(last, profile):
        centers.add(last)

    # Guarantee >=2 DC-free LO observations at every sample point including tight edges.
    probes = sorted({start_hz, stop_hz, (start_hz + stop_hz) // 2,
                     *range(start_hz, stop_hz + 1, max(quantum_hz, half_hz // 2))})
    for f in probes:
        cov = [lo for lo in centers if dc_mask_hz <= abs(f - lo) <= passband_hz]
        if len(cov) >= 2:
            continue
        for delta in (half_hz, -half_hz, step_hz - half_hz, half_hz - step_hz, 2 * quantum_hz, -2 * quantum_hz):
            cand = round((f + delta) / quantum_hz) * quantum_hz
            if (
                seg_lo <= cand <= seg_hi
                and _lo_allowed(cand, profile)
                and dc_mask_hz <= abs(f - cand) <= passband_hz
                and all(abs(cand - lo) >= 250_000 for lo in cov)
            ):
                centers.add(cand)
                cov.append(cand)
                if len(cov) >= 2:
                    break

    ordered = sorted(centers)
    if len(ordered) < 2:
        raise ValueError("unable to schedule at least two distinct LO centers")
    return ordered


def if_scale(nfft, fs, profile):
    freq = np.fft.fftshift(np.fft.fftfreq(nfft, 1.0 / fs))
    win = np.hanning(nfft).astype(np.float32)
    base = 1.0 / (fs * float(np.sum(win.astype(np.float64) ** 2)))
    f_ref, db_ref = specan.IF_RESPONSE[iq.PROFILES[profile].selector]
    scale = base * (10.0 ** (-np.interp(freq / 1e6, f_ref, db_ref) / 10.0))
    return freq, win, scale.astype(np.float64)


def sweep_fft_grid(nfft, profile, nominal_fs, actual_fs, nominal_scale):
    """Select the closest measured FFT bin at each planned sweep offset."""
    if actual_fs == nominal_fs:
        return nominal_scale, slice(None)
    _, _, scale = if_scale(nfft, actual_fs, profile)
    mid = nfft // 2
    bins = mid + np.rint((np.arange(nfft) - mid) * nominal_fs / actual_fs).astype(int)
    return scale, np.clip(bins, 0, nfft - 1)


def welch_stats(z, nfft, win, scale):
    """50%-overlapping Welch PSD and per-bin temporal power CV (std/mean)."""
    n = len(z)
    if n < nfft:
        raise ValueError(f"capture too short ({n} < {nfft} samples)")
    step = nfft // 2
    n_frames = (n - nfft) // step + 1
    item = z.strides[0]
    frames = np.lib.stride_tricks.as_strided(z, shape=(n_frames, nfft), strides=(step * item, item))
    centered = (frames - frames.mean(axis=1, keepdims=True)) * win[None, :]
    pwr = np.abs(np.fft.fft(centered, axis=1)) ** 2
    pwr = np.fft.fftshift(pwr, axes=1) * scale[None, :]
    mean = pwr.mean(axis=0)
    if n_frames > 1:
        cv = pwr.std(axis=0) / np.maximum(mean, 1e-30)
    else:
        cv = np.ones_like(mean)
    return mean, cv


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


def clean_live_psd(psd, t_cv, freqs, *, threshold_db=6.0):
    """Suppress center DC spike and unmodulated CW/clock spurs on a single live PSD frame."""
    n = len(psd)
    db = specan.dbfs(psd).astype(np.float64, copy=True)
    # Remove baseband DC leak (+-2 bins around center) by bridging neighboring bins.
    mid = n // 2
    if 3 <= mid < n - 3:
        lo_v = float(np.median(db[mid - 5 : mid - 2]))
        hi_v = float(np.median(db[mid + 3 : mid + 6]))
        db[mid - 2 : mid + 3] = np.linspace(lo_v, hi_v, 5)

    df = float(freqs[1] - freqs[0]) if n > 1 else 1.0
    q02 = float(np.percentile(db, 2))
    quiet = db[db <= q02 + 3.5]
    floor = float(np.median(quiet)) if len(quiet) >= 32 else q02 + 1.4
    snr = db - floor
    half_20k = max(4, int(round(20_000.0 / max(df, 1.0))))
    for i0, i1 in _merge_runs(np.flatnonzero(snr >= threshold_db), max(1, int(round(8_000.0 / max(df, 1.0))))):
        seg = snr[i0 : i1 + 1]
        pk = i0 + int(np.argmax(seg))
        pk_snr = float(snr[pk])
        cut10 = max(threshold_db, pk_snr - 10.0)
        hi10 = np.flatnonzero(seg >= cut10)
        bw_10 = float((hi10[-1] - hi10[0] + 1) * df) if len(hi10) else df
        if bw_10 > 3.5 * df:
            continue
        w0, w1 = max(0, pk - half_20k), min(n, pk + half_20k + 1)
        ws = snr[w0:w1]
        wex = np.where(ws >= 3.8, np.maximum(10.0 ** (ws / 10.0) - 1.0, 0.0), 0.0)
        c0, c1 = max(0, pk - 1 - w0), min(len(wex), pk + 2 - w0)
        conc3 = float(wex[c0:c1].sum() / max(float(wex.sum()), 1e-12))
        rho = 10.0 ** (pk_snr / 10.0)
        cv_cw = math.sqrt(2.0 * rho + 1.0) / (rho + 1.0)
        cv_pk = float(t_cv[pk])
        on_grid = _is_clock_grid(float(freqs[pk]))
        is_spur = (
            (on_grid and conc3 >= 0.70 and cv_pk <= max(0.55, 1.85 * cv_cw))
            or (conc3 >= 0.70 and cv_pk <= max(0.35, 1.45 * cv_cw))
        )
        if is_spur:
            s0, s1 = max(0, i0 - 1), min(n, i1 + 2)
            # Bridge cleanly across the suppressed spur using immediate neighbors.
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
        db = specan.dbfs(cap.psd)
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
        hi_e = HW_BAND_EDGES[b] if b < len(HW_BAND_EDGES) else wire.FREQ_MAX + 1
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
        hi_e = HW_BAND_EDGES[b] if b < len(HW_BAND_EDGES) else wire.FREQ_MAX + 1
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


def _open_receiver(endpoint):
    sock = wire.connect(endpoint)
    reader = sock.makefile("rb")
    try:
        greeting = wire.record(reader)
        if greeting["event"] != "ready":
            raise RuntimeError(f"receiver not ready: {greeting}")
        return sock, reader
    except BaseException:
        reader.close()
        sock.close()
        raise


def _capture_centers(
    endpoint, centers, profile, banks, nfft, win, scale, pga=0, lna=0, mixer=0, lpf=0, fast_tune=False, on_capture=None
):
    fast_tune = wire.use_fast_tune("sweep", pga, fast_tune)
    p = iq.PROFILES[profile]
    dec = iq.IQDecimator(1)
    results = []
    skipped = []
    sock, reader = _open_receiver(endpoint)
    try:
        for idx, hz in enumerate(centers, 1):
            for attempt in range(3):
                # Use op="sweep" so rtl_tcp natively converts TuneUnlocked into an
                # inline "skip" event instead of aborting the session on edge VCO locks.
                req = dict(
                    op="sweep",
                    id=idx * 10 + attempt,
                    profile=profile,
                    banks=banks,
                    pga=pga,
                    lna=lna,
                    mixer=mixer,
                    lpf=lpf,
                    fast_tune=fast_tune,
                    start_hz=int(hz),
                    stop_hz=int(hz),
                    step_hz=1_000_000,
                )
                buf = bytearray()
                fmt = p.wire_format
                grid = None
                unlocked = False
                transient_error = None
                try:
                    sock.sendall(wire.line(req))
                    for msg in iter(lambda: wire.record(reader), None):
                        ev = msg["event"]
                        if ev == "start":
                            fmt = msg["format"]
                            grid = sweep_fft_grid(nfft, profile, float(p.rate), wire.sample_rate(msg), scale)
                            buf.clear()
                        elif ev == "data":
                            if grid is None:
                                raise ValueError("received I/Q before start")
                            buf.extend(dec.complex_float(msg["data"], fmt))
                        elif ev == "skip":
                            unlocked = True
                            skipped.append((hz, msg.get("reason", "skip")))
                        elif ev == "terminal":
                            pass
                        elif ev == "end":
                            break
                        elif ev == "error":
                            reason = str(msg.get("reason", msg))
                            if "overrun" in reason and attempt < 2:
                                transient_error = reason
                                break
                            raise RuntimeError(f"receiver error at {hz / 1e6:.3f} MHz: {reason}")
                except EOFError as exc:
                    if attempt < 2:
                        transient_error = str(exc)
                    else:
                        raise
                if transient_error is not None:
                    reader.close()
                    sock.close()
                    time.sleep(0.25)
                    sock, reader = _open_receiver(endpoint)
                    continue
                cap = None
                if not unlocked and buf:
                    assert grid is not None
                    actual_scale, bins = grid
                    z = np.frombuffer(bytes(buf), dtype=np.complex64)
                    if len(z) >= nfft:
                        psd, cv = welch_stats(z, nfft, win, actual_scale)
                        cap = Capture(lo_hz=int(hz), psd=psd[bins], t_cv=cv[bins])
                        results.append(cap)
                if on_capture is not None:
                    on_capture(idx - 1, cap)
                break
    finally:
        reader.close()
        sock.close()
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
        for seg_lo, seg_hi, seg_prof in split_profile_ranges(w_lo, w_hi, profile):
            p = iq.PROFILES[seg_prof]
            fs = float(p.rate)
            banks = banks_override if banks_override is not None else max(1, math.ceil(dwell_s * fs / p.bank_samples))
            pb = PROFILE_PASSBAND_HZ[seg_prof]
            centers = plan_centers(seg_lo, seg_hi, fs, nfft, pb, profile=seg_prof if profile == "auto" else None)
            _, win, scale = if_scale(nfft, fs, seg_prof)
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


def _signals_overlap(a_freq, a_bw, b_freq, b_bw, min_tol_hz=4_000.0):
    return abs(a_freq - b_freq) <= max(min_tol_hz, 0.5 * (a_bw + b_bw))


class _LiveWindow:
    """Tracks the ascending Dual-LO-settled slice across a segment's sorted LO centers."""

    def __init__(self, seg_lo, seg_hi, centers, passband_hz, *, hold_margin_hz, left_pad_hz):
        self.seg_lo = seg_lo
        self.seg_hi = seg_hi
        self.centers = centers
        self.pb = passband_hz
        self.hold_margin = hold_margin_hz
        self.left_pad = left_pad_hz
        self.cursor = seg_lo
        self.caps = []

    def slice_for(self, step_idx, cap):
        if cap is not None:
            self.caps.append(cap)
        is_last = step_idx == len(self.centers) - 1
        settled_hi = self.seg_hi if is_last else min(self.seg_hi, self.centers[step_idx + 1] - self.pb - 1)
        if settled_hi < self.cursor:
            return None
        emit_limit = self.seg_hi if is_last else settled_hi - self.hold_margin
        if not is_last and emit_limit < self.cursor:
            return None
        win_lo = max(self.seg_lo, self.cursor - self.left_pad)
        win_caps = [c for c in self.caps if c.lo_hz + self.pb >= win_lo and c.lo_hz - self.pb <= settled_hi]
        if not win_caps:
            self.cursor = self.seg_hi + 1 if is_last else max(self.cursor, emit_limit + 1)
            return None
        return win_caps, win_lo, settled_hi, emit_limit, is_last

    def split_ready(self, dets, emit_limit, is_last, *, group_dets=None):
        """Return finalized detections and hold back boundary signals for the next step."""
        if is_last:
            self.cursor = self.seg_hi + 1
            return list(dets)
        groups = dets if group_dets is None else group_dets
        held = [g for g in groups if g.freq_hz + g.bw_hz > emit_limit]
        if held:
            # Positive-weight centroid guarantees [freq - bw, freq + bw] bounds the full run.
            hold_from = min(g.freq_hz - g.bw_hz for g in held)
            ready = [d for d in dets if d.freq_hz + d.bw_hz <= emit_limit and d.freq_hz + 0.5 * d.bw_hz < hold_from]
            self.cursor = max(self.cursor, min(emit_limit, math.floor(hold_from) - 10_000))
        else:
            ready = list(dets)
            self.cursor = max(self.cursor, emit_limit + 1)
        return ready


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
    if profile != "auto" and profile not in PROFILE_PASSBAND_HZ:
        raise ValueError(f"unsupported profile: {profile}")
    segments = split_profile_ranges(start_hz, stop_hz, profile)

    planned = []
    total_steps = 0
    used_profiles = []
    for seg_lo, seg_hi, seg_prof in segments:
        p = iq.PROFILES[seg_prof]
        fs = float(p.rate)
        seg_banks = banks if banks is not None else max(1, math.ceil(dwell_s * fs / p.bank_samples))
        p.validate(seg_banks)
        min_banks = math.ceil(nfft / p.bank_samples)
        if seg_banks < min_banks:
            raise ValueError(f"banks={seg_banks} too small for nfft={nfft} (minimum {min_banks})")
        pb = PROFILE_PASSBAND_HZ[seg_prof]
        centers = plan_centers(seg_lo, seg_hi, fs, nfft, pb, profile=seg_prof if profile == "auto" else None)
        planned.append((seg_lo, seg_hi, seg_prof, p, fs, seg_banks, pb, centers))
        total_steps += len(centers)
        if seg_prof not in used_profiles:
            used_profiles.append(seg_prof)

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

    for seg_lo, seg_hi, seg_prof, p, fs, seg_banks, pb, centers in planned:
        offsets, win, scale = if_scale(nfft, fs, seg_prof)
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
                    db = specan.dbfs(cap.psd)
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
    lo_plans = [(centers, pb) for _, _, _, _, _, _, pb, centers in planned]
    all_dets, art_rej = filter_scan_artifacts(all_dets, lo_plans=lo_plans)
    all_rej.extend(art_rej)

    if probe_subharmonics and all_dets:
        covered = [(a, b) for a, b, _ in segments]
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


def compute_entropy_capture(lo_hz, slices_pwr, fs, passband_hz, dt_slice, *, dc_mask_hz=DC_MASK_HZ):
    """Compute AGC-normalized temporal entropy and channel-power entropy from a (K, nfft) STFT matrix."""
    pwr = np.asarray(slices_pwr, dtype=np.float64)
    if pwr.ndim != 2 or pwr.shape[0] < 8:
        raise ValueError(f"entropy capture needs at least 8 time slices (got shape {pwr.shape})")
    n_slices, nfft = pwr.shape
    offsets = np.fft.fftshift(np.fft.fftfreq(nfft, 1.0 / fs))
    usable = (np.abs(offsets) >= dc_mask_hz) & (np.abs(offsets) <= passband_hz)
    if not np.any(usable):
        raise ValueError("no usable bins inside passband")

    # Normalize each time slice by its 2nd-percentile power so hardware AGC jumps cancel out
    # even when packed 6 MHz broadcast/LTE channels leave only ~3–7% unmasked guard band.
    frame_q02 = np.percentile(pwr[:, usable], 2, axis=1, keepdims=True)
    gain = frame_q02 / max(float(np.median(frame_q02)), 1e-30)
    pwr_agc = pwr / np.maximum(gain, 1e-30)

    mean_psd = pwr.mean(axis=0)
    mean_agc = pwr_agc.mean(axis=0)
    q02 = float(np.percentile(mean_agc[usable], 2))
    quiet = mean_agc[usable][mean_agc[usable] <= q02 * 1.8]
    floor_lin = float(np.median(quiet)) if len(quiet) >= 32 else q02
    pn = pwr_agc / max(floor_lin, 1e-30)

    log_k = math.log(n_slices)
    pt = pn / np.maximum(pn.sum(axis=0, keepdims=True), 1e-30)
    h_t = -(pt * np.log(np.maximum(pt, 1e-30))).sum(axis=0) / log_k
    ht_med = float(np.median(h_t[usable]))
    ht_mad = float(np.median(np.abs(h_t[usable] - ht_med))) * 1.4826
    z_t = (ht_med - h_t) / max(ht_mad, 1e-6)

    # Channel-summed (~30 kHz) temporal entropy distinguishes real bursts/modulation from drifting SSC clocks.
    df = fs / nfft
    ch_w = max(3, int(round(30_000.0 / df)) | 1)
    pad = ch_w // 2
    padded = np.pad(pn, ((0, 0), (pad, pad)), mode="edge")
    cs = np.concatenate((np.zeros((n_slices, 1), dtype=np.float64), np.cumsum(padded, axis=1)), axis=1)
    p_ch = cs[:, ch_w:] - cs[:, :-ch_w]
    pc = p_ch / np.maximum(p_ch.sum(axis=0, keepdims=True), 1e-30)
    hc = -(pc * np.log(np.maximum(pc, 1e-30))).sum(axis=0) / log_k
    hc_med = float(np.median(hc[usable]))
    hc_mad = float(np.median(np.abs(hc[usable] - hc_med))) * 1.4826
    chan_z_t = (hc_med - hc) / max(hc_mad, 1e-6)

    mean_snr = 10.0 * np.log10(np.maximum(mean_agc / max(floor_lin, 1e-30), 1e-12))
    peak_snr = 10.0 * np.log10(np.maximum(pn.max(axis=0), 1e-12))
    duty = (pn > 10.0 ** (4.5 / 10.0)).mean(axis=0)
    return EntropyCapture(
        lo_hz=int(lo_hz),
        slices=n_slices,
        dt_slice=float(dt_slice),
        h_t=h_t,
        z_t=z_t,
        chan_z_t=chan_z_t,
        mean_psd=mean_psd,
        mean_snr=mean_snr,
        peak_snr=peak_snr,
        duty=duty,
    )


def analyze_entropy_grid(
    captures,
    start_hz,
    stop_hz,
    fs,
    nfft,
    passband_hz,
    *,
    dc_mask_hz=DC_MASK_HZ,
    z_threshold=5.0,
    merge_gap_hz=25_000.0,
    include_single_lo=True,
    bad_if=None,
):
    """Fuse multi-LO temporal-entropy captures onto an exact FFT grid, returning clean Z_t spectrum and detections."""
    if not captures:
        raise ValueError("no entropy captures to analyze")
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
    in_band = (freqs >= start_hz) & (freqs <= stop_hz)

    # Mask baseband IF offsets that repeatedly trigger across >=45% of LOs (internal receiver artifacts).
    if bad_if is None and len(captures) >= 4:
        if_hits = np.zeros(nfft, dtype=np.int32)
        for cap in captures:
            if_hits += (cap.z_t >= z_threshold).astype(np.int32)
        bad_if = if_hits >= max(3, math.ceil(0.45 * len(captures)))
    if bad_if is not None:
        valid_idx = valid_idx[~bad_if[valid_idx]]
        if len(valid_idx) == 0:
            return EntropyGridAnalysis(
                freqs=freqs,
                clean_zt=np.full(n_grid, np.nan, dtype=np.float64),
                detections=[],
                rejected=[],
            )

    cov_count = np.zeros(n_grid, dtype=np.int32)
    hit_count = np.zeros(n_grid, dtype=np.int32)
    zt_1st = np.full(n_grid, -np.inf, dtype=np.float64)
    zt_2nd = np.full(n_grid, -np.inf, dtype=np.float64)
    chan_1st = np.full(n_grid, -np.inf, dtype=np.float64)
    chan_2nd = np.full(n_grid, -np.inf, dtype=np.float64)
    snr_1st = np.full(n_grid, -np.inf, dtype=np.float64)
    snr_2nd = np.full(n_grid, -np.inf, dtype=np.float64)
    pk_1st = np.full(n_grid, -np.inf, dtype=np.float64)
    duty_1st = np.zeros(n_grid, dtype=np.float64)
    lo_1st = np.zeros(n_grid, dtype=np.int64)
    ht_min = np.full(n_grid, 1.0, dtype=np.float64)
    pk_max = np.full(n_grid, -np.inf, dtype=np.float64)
    duty_max = np.zeros(n_grid, dtype=np.float64)
    dbfs_max = np.full(n_grid, -200.0, dtype=np.float64)

    half_nfft = nfft // 2
    for cap in captures:
        if (cap.lo_hz - origin_hz) % quantum_hz != 0:
            raise ValueError(f"LO {cap.lo_hz} Hz is not aligned to grid quantum {quantum_hz} Hz")
        lo_bin = ((cap.lo_hz - origin_hz) // quantum_hz) * quantum_bins
        g_idx = lo_bin + (valid_idx - half_nfft)
        in_rng = (g_idx >= 0) & (g_idx < n_grid)
        gi = g_idx[in_rng]
        vi = valid_idx[in_rng]

        zt = cap.z_t[vi]
        cz = cap.chan_z_t[vi]
        ms = cap.mean_snr[vi]
        ps = cap.peak_snr[vi]
        du = cap.duty[vi]
        ht = cap.h_t[vi]
        db = specan.dbfs(cap.mean_psd[vi])

        cov_count[gi] += 1
        hit_count[gi] += (zt >= z_threshold).astype(np.int32)
        ht_min[gi] = np.minimum(ht_min[gi], ht)
        pk_max[gi] = np.maximum(pk_max[gi], ps)
        duty_max[gi] = np.maximum(duty_max[gi], du)
        dbfs_max[gi] = np.maximum(dbfs_max[gi], db)

        # Maintain top-2 distinct-LO observations per RF bin.
        gt1 = zt > zt_1st[gi]
        if np.any(gt1):
            g1 = gi[gt1]
            zt_2nd[g1] = zt_1st[g1]
            chan_2nd[g1] = chan_1st[g1]
            snr_2nd[g1] = snr_1st[g1]
            zt_1st[g1] = zt[gt1]
            chan_1st[g1] = cz[gt1]
            snr_1st[g1] = ms[gt1]
            pk_1st[g1] = ps[gt1]
            duty_1st[g1] = du[gt1]
            lo_1st[g1] = cap.lo_hz
        gt2 = (~gt1) & (zt > zt_2nd[gi])
        if np.any(gt2):
            g2 = gi[gt2]
            zt_2nd[g2] = zt[gt2]
            chan_2nd[g2] = cz[gt2]
            snr_2nd[g2] = ms[gt2]

    gap_bins = max(1, int(round(merge_gap_hz / df)))
    detections = []
    rejected = []
    confirmed_mask = np.zeros(n_grid, dtype=bool)
    clean_zt = np.where(in_band & (cov_count >= 2) & np.isfinite(zt_2nd), np.maximum(zt_2nd, 0.0), np.nan)

    # Step 1: Multi-LO confirmed low-temporal-entropy signals (>=2 distinct IF offsets).
    dual_hit = in_band & (cov_count >= 2) & (zt_2nd >= z_threshold)
    for i0, i1 in _merge_runs(np.flatnonzero(dual_hit), gap_bins):
        seg_zt = zt_2nd[i0 : i1 + 1]
        pk = i0 + int(np.argmax(seg_zt))
        bw = float((i1 - i0 + 1) * df)
        weights = np.maximum(seg_zt, 0.0)
        f_cent = float((freqs[i0 : i1 + 1] * weights).sum() / max(float(weights.sum()), 1e-12))
        zt2 = float(zt_2nd[pk])
        zt1 = float(zt_1st[pk])
        cz2 = float(chan_2nd[pk]) if math.isfinite(chan_2nd[pk]) else float(chan_1st[pk])
        ms2 = float(snr_2nd[pk]) if math.isfinite(snr_2nd[pk]) else float(snr_1st[pk])
        pk_val = float(pk_max[pk])

        if pk_val < 3.0:
            pad_m = max(1, int(round(40_000.0 / df)))
            confirmed_mask[max(0, i0 - pad_m) : min(n_grid, i1 + pad_m + 1)] = True
            clean_zt[i0 : i1 + 1] = 0.0
            rejected.append(
                Rejected(
                    freq_hz=float(freqs[pk]),
                    bw_hz=bw,
                    snr_db=round(pk_val, 1),
                    reason="guard_band_notch",
                    detail=f"Z_t={zt2:.1f}, peak={pk_val:+.1f}d",
                )
            )
            continue

        if _is_clock_grid(float(freqs[pk])) and bw <= 25_000.0 and cz2 < 2.0:
            pad_m = max(1, int(round(40_000.0 / df)))
            confirmed_mask[max(0, i0 - pad_m) : min(n_grid, i1 + pad_m + 1)] = True
            clean_zt[i0 : i1 + 1] = 0.0
            rejected.append(
                Rejected(
                    freq_hz=float(freqs[pk]),
                    bw_hz=bw,
                    snr_db=round(ms2, 1),
                    reason="clock_spur_drift",
                    detail=f"Z_t={zt2:.1f}, chan_Z={cz2:.1f}",
                )
            )
            continue

        pad_m = max(1, int(round(40_000.0 / df)))
        confirmed_mask[max(0, i0 - pad_m) : min(n_grid, i1 + pad_m + 1)] = True
        kind = "wide_mod" if bw >= 60_000.0 else ("modulated" if bw >= 8_000.0 else "narrow_mod")
        detections.append(
            EntropyDetection(
                freq_hz=f_cent,
                peak_hz=float(freqs[pk]),
                bw_hz=bw,
                z_t=round(zt2, 1),
                z_t_max=round(zt1, 1),
                h_t=round(float(ht_min[pk]), 5),
                chan_z_t=round(cz2, 1),
                mean_snr_db=round(ms2, 1),
                peak_snr_db=round(float(pk_max[pk]), 1),
                duty_pct=round(float(duty_max[pk]) * 100.0, 1),
                dbfs=round(float(dbfs_max[pk]), 1),
                lo_hits=int(max(2, hit_count[pk])),
                lo_cov=int(cov_count[pk]),
                kind=kind,
            )
        )

    # Step 2: High-confidence single-LO intermittent bursts (strictly gated on channel power + non-ghost).
    single_thresh = max(12.0, 2.2 * z_threshold)
    single_hit = in_band & (~confirmed_mask) & (cov_count >= 1) & (zt_1st >= single_thresh)
    for i0, i1 in _merge_runs(np.flatnonzero(single_hit), gap_bins):
        seg_zt = zt_1st[i0 : i1 + 1]
        pk = i0 + int(np.argmax(seg_zt))
        bw = float((i1 - i0 + 1) * df)
        zt1 = float(zt_1st[pk])
        cz1 = float(chan_1st[pk])
        ms1 = float(snr_1st[pk])
        ps1 = float(pk_1st[pk])
        du1 = float(duty_1st[pk])
        lo1 = int(lo_1st[pk])
        f_pk = float(freqs[pk])

        # Check whether this 1-LO peak is a mirror/3x-LO alias of a confirmed real signal.
        alias_reason = None
        alias_detail = ""
        if lo1 > 0:
            mirror = 2 * lo1 - f_pk
            harm3_inv = 4 * lo1 - f_pk
            harm3_pos = f_pk + 2 * lo1
            for s in detections:
                tol = max(35_000.0, 0.5 * (bw + s.bw_hz))
                if abs(mirror - s.freq_hz) <= tol:
                    alias_reason = "iq_image"
                    alias_detail = f"mirror of {s.freq_hz / 1e6:.3f} MHz @ LO={lo1 / 1e6:.3f}"
                    break
                if abs(harm3_inv - s.freq_hz) <= tol or abs(harm3_pos - s.freq_hz) <= tol:
                    alias_reason = "lo_harmonic_3x"
                    alias_detail = f"3x LO alias of {s.freq_hz / 1e6:.3f} MHz @ LO={lo1 / 1e6:.3f}"
                    break
        if alias_reason is not None:
            rejected.append(
                Rejected(freq_hz=f_pk, bw_hz=bw, snr_db=round(ps1, 1), reason=alias_reason, detail=alias_detail)
            )
            continue

        # A genuine 1-LO intermittent burst must actually be intermittent (low duty, high peak-to-mean),
        # have real channel-power variation (rejecting drifting SSC clocks), and not be a high-duty LO ghost.
        is_lo_ghost_1lo = du1 > 0.55 or (ps1 - ms1) < 4.5
        if (
            cz1 < 4.5
            or ps1 < 4.5
            or is_lo_ghost_1lo
            or (_is_clock_grid(f_pk) and cz1 < 10.0)
            or not include_single_lo
        ):
            reason = (
                "drifting_spur"
                if cz1 < 4.5
                else (
                    "lo_ghost_1lo"
                    if is_lo_ghost_1lo
                    else ("clock_spur_drift" if _is_clock_grid(f_pk) else "single_lo_burst")
                )
            )
            rejected.append(
                Rejected(
                    freq_hz=f_pk,
                    bw_hz=bw,
                    snr_db=round(ps1, 1),
                    reason=reason,
                    detail=f"Z_t={zt1:.1f}, chan_Z={cz1:.1f}, duty={du1 * 100:.0f}%, LO={lo1 / 1e6:.3f}",
                )
            )
            continue

        weights = np.maximum(seg_zt, 0.0)
        f_cent = float((freqs[i0 : i1 + 1] * weights).sum() / max(float(weights.sum()), 1e-12))
        clean_zt[i0 : i1 + 1] = np.maximum(np.nan_to_num(clean_zt[i0 : i1 + 1], nan=0.0), weights)
        detections.append(
            EntropyDetection(
                freq_hz=f_cent,
                peak_hz=f_pk,
                bw_hz=bw,
                z_t=round(zt1, 1),
                z_t_max=round(zt1, 1),
                h_t=round(float(ht_min[pk]), 5),
                chan_z_t=round(cz1, 1),
                mean_snr_db=round(ms1, 1),
                peak_snr_db=round(ps1, 1),
                duty_pct=round(du1 * 100.0, 1),
                dbfs=round(float(dbfs_max[pk]), 1),
                lo_hits=1,
                lo_cov=int(cov_count[pk]),
                kind="burst_1lo",
            )
        )

    detections.sort(key=lambda d: d.freq_hz)
    rejected.sort(key=lambda r: r.freq_hz)
    return EntropyGridAnalysis(freqs=freqs, clean_zt=clean_zt, detections=detections, rejected=rejected)


def analyze_entropy_captures(
    captures,
    start_hz,
    stop_hz,
    fs,
    nfft,
    passband_hz,
    *,
    dc_mask_hz=DC_MASK_HZ,
    z_threshold=5.0,
    merge_gap_hz=25_000.0,
    include_single_lo=True,
    bad_if=None,
):
    """Fuse multi-LO temporal-entropy captures onto an exact FFT grid and reject fixed-IF/drifting spurs."""
    grid = analyze_entropy_grid(
        captures,
        start_hz,
        stop_hz,
        fs,
        nfft,
        passband_hz,
        dc_mask_hz=dc_mask_hz,
        z_threshold=z_threshold,
        merge_gap_hz=merge_gap_hz,
        include_single_lo=include_single_lo,
        bad_if=bad_if,
    )
    return grid.detections, grid.rejected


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


class _ReceiverSession:
    """Single persistent native I/Q connection kept alive across LO steps and band segments."""

    def __init__(self, endpoint, retries=40, *, sock=None, reader=None):
        self.endpoint = endpoint
        self.retries = retries
        if sock is not None and reader is not None:
            self.sock, self.reader = sock, reader
        else:
            self.sock, self.reader = _open_receiver(endpoint)

    def reopen(self):
        self.close()
        time.sleep(0.25)
        self.sock, self.reader = _open_receiver(self.endpoint)

    def close(self):
        self.reader.close()
        self.sock.close()


def iter_entropy_centers(
    endpoint,
    centers,
    profile,
    dwell_s,
    nfft,
    win,
    scale,
    passband_hz,
    *,
    session=None,
    step_offset=0,
    total_steps=0,
    progress_interval_s=0.4,
    pga=0,
    lna=0,
    mixer=0,
    lpf=0,
    fast_tune=False,
):
    """Stream multi-second STFT entropy captures across LO centers, yielding step/progress/capture/skip events."""
    fast_tune = wire.use_fast_tune("sweep", pga, fast_tune)
    p = iq.PROFILES[profile]
    fs = float(p.rate)
    dec = iq.IQDecimator(1)
    tot = total_steps or len(centers)

    owned = session is None
    if session is None:
        session = _ReceiverSession(endpoint, retries=40)

    try:
        for idx, hz in enumerate(centers, 1):
            step_num = step_offset + idx
            for attempt in range(3):
                req_id = step_num * 10 + attempt
                slices = []
                n_total_slices = 0
                buf = np.empty(0, dtype=np.complex64)
                fmt = p.wire_format
                grid = None
                dt_slice = 0.0
                t_start = None
                last_prog = 0.0
                stopped = False
                unlocked = False
                skip_reason = ""
                transient = None
                reconnect = False
                try:
                    req = dict(
                        op="stream",
                        id=req_id,
                        profile=profile,
                        pga=pga,
                        lna=lna,
                        mixer=mixer,
                        lpf=lpf,
                        fast_tune=fast_tune,
                        hz=int(hz),
                    )
                    session.sock.sendall(wire.line(req))
                    for msg in iter(lambda: wire.record(session.reader), None):
                        ev = msg["event"]
                        if msg.get("id") != req_id:
                            continue
                        if ev == "start":
                            fmt = msg["format"]
                            actual_fs = wire.sample_rate(msg)
                            avg_m = max(4, round(0.011 * actual_fs / nfft))
                            slice_n = avg_m * nfft
                            dt_slice = slice_n / actual_fs
                            grid = (sweep_fft_grid(nfft, profile, fs, actual_fs, scale), avg_m, slice_n)
                            t_start = time.monotonic()
                            last_prog = t_start
                            yield ("step_start", step_num, tot, int(hz), profile, actual_fs, float(dwell_s))
                        elif ev == "data":
                            if stopped:
                                continue
                            if grid is None:
                                raise ValueError("received I/Q before start")
                            (actual_scale, bins), avg_m, slice_n = grid
                            chunk = np.frombuffer(dec.complex_float(msg["data"], fmt), dtype=np.complex64)
                            if len(buf):
                                chunk = np.concatenate((buf, chunk))
                            n_sl = len(chunk) // slice_n
                            if n_sl:
                                mat = chunk[: n_sl * slice_n].reshape(n_sl, avg_m, nfft)
                                spec = np.fft.fftshift(np.fft.fft(mat * win, axis=-1), axes=-1)
                                pwr = (spec.real * spec.real + spec.imag * spec.imag).mean(axis=1) * actual_scale
                                slices.append(pwr[:, bins].astype(np.float32))
                                n_total_slices += n_sl
                                buf = chunk[n_sl * slice_n :]
                            else:
                                buf = chunk
                            if t_start is not None:
                                now = time.monotonic()
                                elapsed = now - t_start
                                if elapsed >= dwell_s and n_total_slices >= 8:
                                    # Cleanly stop on the same persistent session so no other client can grab the lock.
                                    session.sock.sendall(wire.line(dict(op="stop")))
                                    stopped = True
                                elif progress_interval_s > 0.0 and (now - last_prog) >= progress_interval_s:
                                    last_prog = now
                                    yield ("progress", step_num, tot, int(hz), elapsed, float(dwell_s))
                        elif ev == "skip":
                            unlocked = True
                            skip_reason = str(msg.get("reason", "skip"))
                            break
                        elif ev == "error":
                            reason = str(msg.get("reason", msg))
                            low = reason.lower()
                            if any(k in low for k in ("rf lock", "unlock", "frequency mismatch", "out of range")):
                                unlocked = True
                                skip_reason = reason
                                break
                            if "overrun" in low and attempt < 2:
                                transient = reason
                                break
                            raise RuntimeError(f"receiver error at {hz / 1e6:.3f} MHz: {reason}")
                        elif ev == "end":
                            break
                    else:
                        raise EOFError("receiver closed connection mid-stream")
                except (EOFError, OSError) as exc:
                    if attempt < 2:
                        transient = str(exc)
                        reconnect = True
                    else:
                        raise

                if transient is not None:
                    if reconnect:
                        session.reopen()
                    else:
                        time.sleep(0.25)
                    continue
                if unlocked:
                    yield ("skip", step_num, tot, int(hz), skip_reason)
                elif slices:
                    pwr_mat = np.vstack(slices)
                    if pwr_mat.shape[0] >= 8:
                        yield ("capture", step_num, tot, compute_entropy_capture(hz, pwr_mat, fs, passband_hz, dt_slice))
                break
    finally:
        if owned:
            session.close()


def _capture_entropy_centers(
    endpoint,
    centers,
    profile,
    dwell_s,
    nfft,
    win,
    scale,
    passband_hz,
    *,
    session=None,
    progress=False,
    step_offset=0,
    total_steps=0,
    pga=0,
    lna=0,
    mixer=0,
    lpf=0,
    fast_tune=False,
    on_capture=None,
):
    results = []
    skipped = []
    step_idx = -1
    for event in iter_entropy_centers(
        endpoint,
        centers,
        profile,
        dwell_s,
        nfft,
        win,
        scale,
        passband_hz,
        session=session,
        step_offset=step_offset,
        total_steps=total_steps,
        progress_interval_s=0.0,
        pga=pga,
        lna=lna,
        mixer=mixer,
        lpf=lpf,
        fast_tune=fast_tune,
    ):
        kind = event[0]
        if kind == "step_start":
            step_idx += 1
            if progress:
                _, step_num, tot, hz, prof, _, dw = event
                print(f"[{step_num}/{tot}] {hz / 1e6:.3f} MHz ({prof}, {dw:.1f}s)...", file=sys.stderr, flush=True)
        elif kind == "skip":
            _, _, _, hz, reason = event
            skipped.append((hz, reason))
            if on_capture is not None:
                on_capture(step_idx, None)
        elif kind == "capture":
            _, _, _, cap = event
            results.append(cap)
            if on_capture is not None:
                on_capture(step_idx, cap)
    return results, skipped


def scan_entropy_band(
    endpoint,
    start_hz,
    stop_hz,
    *,
    profile="auto",
    dwell_s=3.0,
    nfft=8192,
    z_threshold=5.0,
    include_single_lo=True,
    progress=False,
    pga=0,
    lna=0,
    mixer=0,
    lpf=0,
    fast_tune=False,
    on_start=None,
    on_signal=None,
):
    """Multi-second STFT temporal-entropy scan across overlapping LO/IF offsets."""
    iq.validate_pga(pga)
    iq.validate_lna(lna)
    iq.validate_mixer(mixer)
    iq.validate_lpf(lpf)
    if profile != "auto" and profile not in PROFILE_PASSBAND_HZ:
        raise ValueError(f"unsupported profile: {profile}")
    # Continuous multi-second streaming defaults to raw14: explicit 222 MHz clock (immune to all
    # sel=8 k*90 MHz clock shifts), 13-bank DCCM ring (no continuous overruns), and 25% wider passband.
    eff_profile = "raw14" if profile == "auto" else profile
    segments = split_profile_ranges(start_hz, stop_hz, eff_profile)

    planned = []
    total_steps = 0
    used_profiles = []
    for seg_lo, seg_hi, seg_prof in segments:
        p = iq.PROFILES[seg_prof]
        fs = float(p.rate)
        pb = PROFILE_PASSBAND_HZ[seg_prof]
        centers = plan_centers(seg_lo, seg_hi, fs, nfft, pb)
        planned.append((seg_lo, seg_hi, seg_prof, fs, pb, centers))
        total_steps += len(centers)
        if seg_prof not in used_profiles:
            used_profiles.append(seg_prof)

    sysclk_hzs = tuple(sorted({float(iq.PROFILES[p].sysclk) for p in used_profiles}))
    pll1_hz = 193_000_000.0 if "raw14" in used_profiles else 0.0

    if on_start is not None:
        on_start(
            {
                "start_hz": start_hz,
                "stop_hz": stop_hz,
                "profile": "+".join(used_profiles),
                "lo_steps": total_steps,
                "nfft": nfft,
                "dwell_s": dwell_s,
                "z_threshold": z_threshold,
            }
        )

    t0 = time.monotonic()
    all_dets = []
    all_rej = []
    all_skipped = []
    live_emitted = []

    def emit_live_entropy(raw_pool, emit_limit, *, min_freq_hz=0.0, is_last=False):
        if on_signal is None or not raw_pool:
            return
        kept, _ = filter_entropy_artifacts(raw_pool, sysclk_hzs=sysclk_hzs, pll1_hz=pll1_hz)
        for d in kept:
            if d.freq_hz < min_freq_hz:
                continue
            if not is_last and d.freq_hz + d.bw_hz > emit_limit:
                continue
            if any(_signals_overlap(d.freq_hz, d.bw_hz, e.freq_hz, e.bw_hz) for e in live_emitted):
                continue
            live_emitted.append(d)
            on_signal(asdict(d))

    done_steps = 0
    # Hold one persistent session across all segments so background clients cannot preempt mid-scan.
    session = _ReceiverSession(endpoint, retries=40)
    try:
        for seg_lo, seg_hi, seg_prof, fs, pb, centers in planned:
            _, win, scale = if_scale(nfft, fs, seg_prof)
            on_capture = None
            lwin = None
            if on_signal is not None:
                seg_raw = []
                if_hits = np.zeros(nfft, dtype=np.int32)
                if_count = [0]
                lwin = _LiveWindow(seg_lo, seg_hi, centers, pb, hold_margin_hz=300_000, left_pad_hz=300_000)

                def _on_capture(
                    step_idx,
                    cap,
                    *,
                    _lwin=lwin,
                    _hits=if_hits,
                    _cnt=if_count,
                    _sraw=seg_raw,
                    _fs=fs,
                    _pb=pb,
                    _last=len(centers) - 1,
                ):
                    if cap is not None:
                        _hits += (cap.z_t >= z_threshold).astype(np.int32)
                        _cnt[0] += 1
                    if step_idx == _last:
                        return
                    sl = _lwin.slice_for(step_idx, cap)
                    if sl is None:
                        return
                    win_caps, win_lo, settled_hi, emit_limit, _ = sl
                    bad_if = (_hits >= max(3, math.ceil(0.45 * _cnt[0]))) if _cnt[0] >= 4 else None
                    s_dets, _ = analyze_entropy_captures(
                        win_caps,
                        win_lo,
                        settled_hi,
                        _fs,
                        nfft,
                        _pb,
                        z_threshold=z_threshold,
                        include_single_lo=include_single_lo,
                        bad_if=bad_if,
                    )
                    groups = _coalesce_entropy_detections(s_dets)
                    ready = _lwin.split_ready(s_dets, emit_limit, False, group_dets=groups)
                    for d in ready:
                        if not any(_signals_overlap(d.freq_hz, d.bw_hz, r.freq_hz, r.bw_hz) for r in _sraw):
                            _sraw.append(d)
                    if ready:
                        emit_live_entropy([*all_dets, *_sraw], emit_limit)

                on_capture = _on_capture

            caps, skipped = _capture_entropy_centers(
                endpoint,
                centers,
                seg_prof,
                dwell_s,
                nfft,
                win,
                scale,
                pb,
                session=session,
                pga=pga,
                lna=lna,
                mixer=mixer,
                lpf=lpf,
                fast_tune=fast_tune,
                progress=progress,
                step_offset=done_steps,
                total_steps=total_steps,
                on_capture=on_capture,
            )
            done_steps += len(centers)
            if caps:
                dets, rej = analyze_entropy_captures(
                    caps,
                    seg_lo,
                    seg_hi,
                    fs,
                    nfft,
                    pb,
                    z_threshold=z_threshold,
                    include_single_lo=include_single_lo,
                )
                all_dets.extend(dets)
                all_rej.extend(rej)
                if lwin is not None:
                    emit_live_entropy(all_dets, seg_hi, min_freq_hz=lwin.cursor, is_last=True)
            all_skipped.extend(skipped)
    finally:
        session.close()
    all_dets, post_rej = filter_entropy_artifacts(
        all_dets,
        sysclk_hzs=sysclk_hzs,
        pll1_hz=pll1_hz,
    )
    all_rej.extend(post_rej)
    all_dets.sort(key=lambda d: d.freq_hz)
    all_rej.sort(key=lambda r: r.freq_hz)
    elapsed = round(time.monotonic() - t0, 2)
    return {
        "mode": "entropy",
        "start_hz": start_hz,
        "stop_hz": stop_hz,
        "profile": "+".join(used_profiles),
        "nfft": nfft,
        "dwell_s": dwell_s,
        "z_threshold": z_threshold,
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


def _format_bw(bw_hz):
    if bw_hz >= 1_000_000:
        return f"{bw_hz / 1e6:6.2f} MHz"
    return f"{bw_hz / 1e3:6.1f} kHz"


_SCAN_COLS = f"{'Freq (MHz)':>11} {'SNR':>7} {'Avg':>7} {'dBFS':>7} {'BW (-10dB)':>11} {'t_CV':>6}  Kind"
_ENTROPY_COLS = (
    f"{'Freq (MHz)':>11} {'Z_t':>7} {'H_t':>7} {'MeanSNR':>8} {'PeakSNR':>8} "
    f"{'Duty':>6} {'BW':>10} {'LOs':>5}  Kind"
)


def _format_signal_row(s):
    return (
        f"{s['freq_hz'] / 1e6:11.4f} {s['snr_db']:+6.1f}d {s['avg_snr_db']:+6.1f}d "
        f"{s['dbfs']:7.1f} {_format_bw(s['bw_hz']):>11} {s['t_cv']:6.2f}  {s['kind']}"
    )


def _format_entropy_row(s):
    return (
        f"{s['freq_hz'] / 1e6:11.4f} {s['z_t']:6.1f}σ {s['h_t']:7.4f} "
        f"{s['mean_snr_db']:+7.1f}d {s['peak_snr_db']:+7.1f}d "
        f"{s['duty_pct']:5.1f}% {_format_bw(s['bw_hz']):>10} "
        f"{s['lo_hits']:>2}/{s['lo_cov']:<2} {s['kind']}"
    )


def _summarize_rejected(rej):
    counts = {}
    for r in rej:
        counts[r["reason"]] = counts.get(r["reason"], 0) + 1
    return ", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "none"


def _print_rejected(rej, reason_width):
    print("\nRejected artifacts:")
    print(f"{'Freq (MHz)':>11} {'SNR':>7} {'BW':>11}  {'Reason':<{reason_width}} Detail")
    for r in rej:
        print(
            f"{r['freq_hz'] / 1e6:11.4f} {r['snr_db']:+6.1f}d {_format_bw(r['bw_hz']):>11}  "
            f"{r['reason']:<{reason_width}} {r['detail']}"
        )


def _diff_signals(emitted, final):
    pairs = []
    for ei, e in enumerate(emitted):
        for fi, f in enumerate(final):
            if _signals_overlap(e["freq_hz"], e["bw_hz"], f["freq_hz"], f["bw_hz"], 10_000.0):
                pairs.append((abs(e["freq_hz"] - f["freq_hz"]), ei, fi))
    pairs.sort()
    matched_e = set()
    matched_f = set()
    for _, ei, fi in pairs:
        if ei not in matched_e and fi not in matched_f:
            matched_e.add(ei)
            matched_f.add(fi)
    added = [f for fi, f in enumerate(final) if fi not in matched_f]
    retracted = [e for ei, e in enumerate(emitted) if ei not in matched_e]
    return added, retracted


def _rejection_note(sig, rej):
    matches = [
        (abs(sig["freq_hz"] - r["freq_hz"]), r)
        for r in rej
        if _signals_overlap(sig["freq_hz"], sig["bw_hz"], r["freq_hz"], r["bw_hz"], 15_000.0)
    ]
    if not matches:
        return "below final threshold"
    r = min(matches, key=lambda item: item[0])[1]
    return f"{r['reason']}: {r['detail']}" if r.get("detail") else r["reason"]


class _LivePrinter:
    """Stream detected rows as Dual-LO slices settle, then print any post-scan diff and summary."""

    def __init__(self, *, entropy=False, show_rejected=False):
        self.entropy = entropy
        self.show_rejected = show_rejected
        self.emitted = []

    def start(self, meta):
        if self.entropy:
            print(
                f"Entropy scan {meta['start_hz'] / 1e6:.3f}–{meta['stop_hz'] / 1e6:.3f} MHz "
                f"({meta['profile']}, {meta['lo_steps']} dual-LO steps × {meta['dwell_s']:.1f}s, "
                f"FFT={meta['nfft']}, Z>={meta['z_threshold']:.1f}σ)",
                flush=True,
            )
            print(_ENTROPY_COLS, flush=True)
        else:
            print(
                f"Scan {meta['start_hz'] / 1e6:.3f}–{meta['stop_hz'] / 1e6:.3f} MHz "
                f"({meta['profile']}, {meta['lo_steps']} dual-LO steps)",
                flush=True,
            )
            print(_SCAN_COLS, flush=True)

    def emit(self, sig):
        self.emitted.append(sig)
        fmt = _format_entropy_row if self.entropy else _format_signal_row
        print(fmt(sig), flush=True)

    def finish(self, result):
        sigs = result["signals"]
        rej = result["rejected"]
        fmt = _format_entropy_row if self.entropy else _format_signal_row
        if not self.emitted and not sigs:
            msg = (
                "  (no low-entropy signals detected above threshold)"
                if self.entropy
                else "  (no real signals detected above threshold)"
            )
            print(msg, flush=True)
        else:
            added, retracted = _diff_signals(self.emitted, sigs)
            if added or retracted:
                print("Post-scan adjustments:", flush=True)
                for s in added:
                    print(f"  + {fmt(s)}", flush=True)
                for s in retracted:
                    print(f"  - {s['freq_hz'] / 1e6:11.4f} MHz ({_rejection_note(s, rej)})", flush=True)
        elapsed = f"{result['elapsed_s']:.1f}s" if self.entropy else f"{result['elapsed_s']:.2f}s"
        skip_note = f" | Skipped LOs: {len(result['skipped'])}" if result.get("skipped") else ""
        print(
            f"Detected: {len(sigs)} real | Filtered: {len(rej)} ({_summarize_rejected(rej)}){skip_note} | {elapsed}",
            flush=True,
        )
        if self.show_rejected and rej:
            _print_rejected(rej, 18 if self.entropy else 16)


def print_report(result, show_rejected=False):
    sigs = result["signals"]
    rej = result["rejected"]
    print(
        f"Scan {result['start_hz'] / 1e6:.3f}–{result['stop_hz'] / 1e6:.3f} MHz "
        f"({result['profile']}, {result['lo_steps']} dual-LO steps, {result['elapsed_s']:.2f}s)"
    )
    if sigs:
        print(_SCAN_COLS)
        for s in sigs:
            print(_format_signal_row(s))
    else:
        print("  (no real signals detected above threshold)")

    print(f"Detected: {len(sigs)} real | Filtered: {len(rej)} ({_summarize_rejected(rej)})")

    if show_rejected and rej:
        _print_rejected(rej, 16)


def print_entropy_report(result, show_rejected=False):
    sigs = result["signals"]
    rej = result["rejected"]
    print(
        f"Entropy scan {result['start_hz'] / 1e6:.3f}–{result['stop_hz'] / 1e6:.3f} MHz "
        f"({result['profile']}, {result['lo_steps']} dual-LO steps × {result['dwell_s']:.1f}s, "
        f"FFT={result['nfft']}, Z>={result['z_threshold']:.1f}σ, {result['elapsed_s']:.1f}s)"
    )
    if sigs:
        print(_ENTROPY_COLS)
        for s in sigs:
            print(_format_entropy_row(s))
    else:
        print("  (no low-entropy signals detected above threshold)")

    skip_note = f" | Skipped LOs: {len(result['skipped'])}" if result.get("skipped") else ""
    print(f"Detected: {len(sigs)} real | Filtered: {len(rej)} ({_summarize_rejected(rej)}){skip_note}")

    if show_rejected and rej:
        _print_rejected(rej, 18)


def main(argv=None):
    try:
        return _scan_cli(argv)
    except wire.ReceiverPreempted as exc:
        print(f"pxs1ud-scan: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\npxs1ud-scan: interrupted", file=sys.stderr)
        return 130


def _scan_cli(argv):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("start", help="start frequency (e.g. 76M, 128M, 435000000)")
    ap.add_argument("stop", help="stop frequency (e.g. 108M, 138M, 960M)")
    ap.add_argument("--receiver", default="127.0.0.1:1235", help="native I/Q host:port or unix socket")
    ap.add_argument("--profile", choices=("auto", *PROFILE_PASSBAND_HZ), default="auto")
    ap.add_argument("--pga", type=int, default=0, help="analog baseband PGA code, 6..89 (0: stock AGC)")
    ap.add_argument("--lna", type=int, choices=range(6), default=0, help="RF LNA stage, 1..5 (0: stock AGC)")
    ap.add_argument("--mixer", type=int, choices=range(8), default=0, help="RF mixer stage, 1..7 (0: stock AGC)")
    ap.add_argument("--lpf", type=int, choices=range(12), default=0,
                    help="Analog baseband LPF code, 1..7 wideband or 8..11 narrowband (0: automatic)")
    ap.add_argument("--fast-tune", action="store_true", help="Also try RF-only retunes with automatic PGA")
    ap.add_argument("--entropy", action="store_true", help="multi-second STFT temporal-entropy scan mode")
    ap.add_argument("--banks", type=int, default=None, help="DMA banks per LO step (overrides --dwell)")
    ap.add_argument(
        "--dwell",
        type=float,
        default=None,
        help="capture duration per LO step in seconds (default: 0.025, or 3.0 with --entropy)",
    )
    ap.add_argument(
        "--fft",
        type=int,
        choices=(4096, 8192, 16384, 32768),
        default=None,
        help="FFT size (default: 16384, or 8192 with --entropy)",
    )
    ap.add_argument("--threshold", type=float, default=6.0, help="detection SNR threshold in dB")
    ap.add_argument(
        "--z-threshold",
        type=float,
        default=5.0,
        help="temporal-entropy drop threshold in sigma (for --entropy, default: 5.0)",
    )
    ap.add_argument(
        "--no-single-lo-bursts",
        action="store_true",
        help="require >=2 LO/IF hits in --entropy mode (ignore 1-LO intermittent bursts)",
    )
    ap.add_argument("--keep-cw", action="store_true", help="keep unmodulated non-clock-grid CW signals")
    ap.add_argument("--no-subharmonic-probe", action="store_true", help="skip out-of-band f/2, f/3 harmonic check")
    ap.add_argument("--show-rejected", action="store_true", help="print filtered ghosts, spurs and harmonics")
    ap.add_argument("--quiet", action="store_true", help="suppress stderr progress output in --entropy mode")
    ap.add_argument("--json", dest="json_path", help="write JSON report to file ('-' for stdout)")
    args = ap.parse_args(argv)
    try:
        iq.validate_pga(args.pga)
    except ValueError as exc:
        ap.error(str(exc))

    start_hz = parse_freq(args.start)
    stop_hz = parse_freq(args.stop)
    if args.banks is not None and args.dwell is not None:
        ap.error("specify either --banks or --dwell, not both")
    if args.entropy and args.banks is not None:
        ap.error("--banks cannot be combined with --entropy (use --dwell)")

    printer = None if args.json_path == "-" else _LivePrinter(entropy=args.entropy, show_rejected=args.show_rejected)
    if args.entropy:
        dwell_s = 3.0 if args.dwell is None else args.dwell
        if dwell_s < 0.2:
            ap.error("--dwell with --entropy must be at least 0.2s")
        nfft = 8192 if args.fft is None else args.fft
        result = scan_entropy_band(
            args.receiver,
            start_hz,
            stop_hz,
            profile=args.profile,
            dwell_s=dwell_s,
            nfft=nfft,
            z_threshold=args.z_threshold,
            pga=args.pga,
            lna=args.lna,
            mixer=args.mixer,
            lpf=args.lpf,
            fast_tune=args.fast_tune,
            include_single_lo=not args.no_single_lo_bursts,
            progress=(not args.quiet) and args.json_path != "-",
            on_start=printer.start if printer is not None else None,
            on_signal=printer.emit if printer is not None else None,
        )
    else:
        dwell_s = 0.025 if args.dwell is None else args.dwell
        if dwell_s <= 0:
            ap.error("--dwell must be positive")
        nfft = 16384 if args.fft is None else args.fft
        result = scan_band(
            args.receiver,
            start_hz,
            stop_hz,
            profile=args.profile,
            dwell_s=dwell_s,
            banks=args.banks,
            nfft=nfft,
            threshold_db=args.threshold,
            pga=args.pga,
            lna=args.lna,
            mixer=args.mixer,
            lpf=args.lpf,
            fast_tune=args.fast_tune,
            keep_cw=args.keep_cw,
            probe_subharmonics=not args.no_subharmonic_probe,
            on_start=printer.start if printer is not None else None,
            on_signal=printer.emit if printer is not None else None,
        )

    if args.json_path == "-":
        print(json.dumps(result, indent=2))
    else:
        assert printer is not None
        printer.finish(result)
        if args.json_path:
            Path(args.json_path).write_text(json.dumps(result, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
