# SPDX-License-Identifier: Apache-2.0 OR MIT
"""RF tuning constraints, LO planning and measured receiver response."""
from fractions import Fraction
from itertools import cycle
import math

import numpy as np

from . import iq, wire

DC_MASK_HZ = 60_000
# Hardware band edges on SMS2270 (Band 0 <84M, Band 1 84..150M, Band 2 150..356M, Band 3 >=356M).
HW_BAND_EDGES = (84_000_000, 150_000_000, iq.BAND3_START)
# Stock sel=8 (raw12/fir4) spur-avoidance silently shifts SYSclk away from 180 MHz around every k*90 MHz:
# 204 MHz @ 90M, 192 MHz @ 180M, 188 MHz @ 270M, 186 MHz @ 360/450M, 184 MHz @ 540..990M, 182 MHz @ 1080/1170M.
SEL8_SHIFT_RANGES = (
    (83_500_000, 96_500_000),
    *((k * 90_000_000 - 5_500_000, k * 90_000_000 + 5_500_000) for k in range(2, 14)),
)


def hw_band(hz):
    for idx, edge in enumerate(HW_BAND_EDGES):
        if hz < edge:
            return idx
    return len(HW_BAND_EDGES)


def _receiver_range(start_hz, stop_hz, freq_range=(wire.FREQ_MIN, wire.FREQ_MAX)):
    if start_hz > stop_hz:
        raise ValueError("start frequency must not exceed stop frequency")
    lo = max(start_hz, freq_range[0])
    hi = min(stop_hz, freq_range[1])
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


def _lo_allowed(hz, profile=None, freq_range=(wire.FREQ_MIN, wire.FREQ_MAX)):
    if not freq_range[0] <= hz <= freq_range[1]:
        return False
    if profile is not None and iq.PROFILES[profile].uses_tuned_clock and in_sel8_shift(hz):
        return False
    return True


def _prev_prime(n):
    k = max(2, int(n))
    while k > 2:
        if all(k % d for d in range(2, int(math.isqrt(k)) + 1)):
            return k
        k -= 1
    return 2


def plan_centers(start_hz, stop_hz, fs, nfft, passband_hz, dc_mask_hz=DC_MASK_HZ, profile=None,
                 freq_range=(wire.FREQ_MIN, wire.FREQ_MAX)):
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

    start_hz, stop_hz = _receiver_range(start_hz, stop_hz, freq_range)
    seg_lo, seg_hi = freq_range
    if profile is not None and iq.PROFILES[profile].uses_tuned_clock:
        for g_lo, g_hi in SEL8_SHIFT_RANGES:
            if stop_hz < g_lo:
                seg_hi = min(seg_hi, g_lo - 1)
            elif start_hz > g_hi:
                seg_lo = max(seg_lo, g_hi + 1)

    first = math.ceil(max(seg_lo, start_hz - step_hz) / quantum_hz) * quantum_hz
    last = math.floor(min(seg_hi, stop_hz + step_hz) / quantum_hz) * quantum_hz
    centers = {hz for hz in range(first, last + 1, step_hz) if _lo_allowed(hz, profile, freq_range)}
    if first <= last and _lo_allowed(last, profile, freq_range):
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
                and _lo_allowed(cand, profile, freq_range)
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


# Stock LPF response by clock selector. Frequencies are signed IF in MHz.
_STOCK_RESPONSE = {
    8: (
        np.r_[-5.875, np.arange(-5.5, 6, 0.5), 5.875],
        [
            -14.16,
            -12.26,
            -8.93,
            -5.90,
            -3.50,
            -1.80,
            -0.91,
            -0.47,
            -0.24,
            -0.09,
            -0.05,
            0.25,
            -0.18,
            0.10,
            0,
            -0.08,
            -0.23,
            -0.47,
            -1.21,
            -1.92,
            -3.56,
            -5.85,
            -9.21,
            -12.50,
            -14.68,
        ],
    ),
    11: (
        np.arange(-7, 7.5, 0.5),
        [
            -16.76,
            -15.20,
            -12.42,
            -9.46,
            -6.93,
            -4.63,
            -2.69,
            -1.37,
            -0.43,
            -0.20,
            -0.20,
            0.01,
            0.01,
            0.17,
            -0.17,
            0.08,
            0.08,
            0,
            -0.05,
            -0.29,
            -1.07,
            -1.66,
            -2.66,
            -4.73,
            -7.10,
            -9.95,
            -12.96,
            -15.75,
            -17.92,
        ],
    ),
    12: (
        np.arange(-8, 8.5, 0.5),
        [-20.13, -18.63, -16.19, -13.57, -11.08, -8.48, -6.11, -4.07,
         -2.47, -1.33, -0.72, -0.18, -0.08, 0.03, 0.01, 0.09, -0.10,
         0.00, 0.02, 0.05, -0.09, -0.09, -0.73, -1.22, -2.53,
         -4.12, -6.13, -8.42, -11.24, -13.82, -16.53, -19.01, -20.81],
    ),
}

# 3*LO = m*SYSclk (180 MHz) collision bands on sel=8 profiles where stock FreqDevSYS (k*90 MHz)
# does not shift PLL2, causing both 3rd-harmonic clock spurs and tune-time AGC desensitization.
_SEL8_HARMONIC_COLLISIONS = ((58_200_000, 61_800_000), (117_800_000, 122_200_000))
_BQR1_EDGES = (84_000_000, 150_000_000, 313_000_000, iq.BAND3_START)


def _bqr1_zone(hz):
    for i, edge in enumerate(_BQR1_EDGES):
        if hz < edge:
            return i
    return len(_BQR1_EDGES)


def _integer_n_grid_hz(hz):
    """True SMS2270 Integer-N (SD=0, 0x85200c[18:14]=0) step for a 12 MHz XTAL."""
    if hz < 84_000_000:
        return 750_000  # Band 0: f_ref / 16
    if hz < iq.BAND3_START:
        return 1_500_000  # Band 1 & 2: f_ref / 8
    return 24_000_000  # Band 3: f_ref * 2


def _is_integer_n_lo(hz):
    """Return True when hz lands exactly on the SD=0 Integer-N PLL grid (12 MHz XTAL)."""
    return hz % _integer_n_grid_hz(hz) == 0


def _lo_candidate_grid_hz(hz):
    """Coarse LO probe grid including clean half-integer (Band 0/1) and 1/8-integer (Band 3) steps."""
    if hz < 84_000_000:
        return 375_000  # Band 0: half-steps (odd multiples are SD=-4096)
    if hz < 150_000_000:
        return 750_000  # Band 1: half-steps (odd multiples are SD=-4096)
    if hz < iq.BAND3_START:
        return 1_500_000  # Band 2: SD=0 steps
    return 3_000_000  # Band 3: 24 MHz / 8 (SD multiples of 1024)


def _sel8_harmonic_collision(hz):
    return any(lo <= hz <= hi for lo, hi in _SEL8_HARMONIC_COLLISIONS)


# Fixed LPF responses measured by stepping the LO across FM stations.
# Anchor the central passband at 0 dB. Only interpolate between observed
# points; hold the last correction at either edge instead of extrapolating.
_FIXED_RESPONSE = {
    ("raw12", 7): (
        [-5.5, -4.5, -3, 0, 3, 4.5, 5.5],
        [-9.08, -4.12, -0.98, 0, -0.59, -3.34, -8.12],
    ),
    # Median 93.3 MHz channel power over three sweeps, referenced to ±375 kHz.
    ("full13", 7): (
        [-6.55, -5.5, -4.5, -3, -1.5, 0, 1.5, 3, 4.5, 5.5, 6.55],
        [-12.23, -5.21, -1.93, -0.23, -0.06, 0, -0.02, -0.28, -2.13, -5.73, -11.62],
    ),
    ("raw14", 7): (
        [-6.5, -5.5, -4.5, -3, 0, 3, 4.5, 5.5, 6.5],
        [-10.78, -5.52, -2.68, -0.74, 0, -0.26, -1.86, -4.66, -9.60],
    ),
    ("raw16", 7): (
        [-7.75, -6.5, -5.5, -4.5, -3, 0, 3, 4.5, 5.5, 6.5, 7.75],
        [-16.64, -9.01, -4.84, -2.18, -0.59, 0, -0.16, -1.49, -3.84, -7.81, -15.36],
    ),
    ("raw19", 7): (
        [-9.35, -7.75, -6.5, -4.5, -3, 0, 3, 4.5, 5.5, 6.5, 7.75, 9.35],
        [-21.99, -12.90, -7.18, -1.80, -0.42, 0, -0.02, -0.97, -2.95, -6.07, -11.67, -20.57],
    ),
    ("raw20", 7): (
        [-9.35, -7.75, -6.5, -5.5, -4.5, -3.5, -3, 0, 3, 3.5, 4.5, 5.5, 6.5, 7.75, 9.35],
        [-21.14, -12.55, -7.14, -3.85, -1.85, -0.86, -0.54, 0, -0.07, -0.26, -0.99, -2.97, -5.91, -11.13, -19.66],
    ),
    ("raw20", 5): (
        [-5.5, -3.5, 0, 3.5, 5.5],
        [-8.43, -1.43, 0, -0.87, -7.43],
    ),
}


def if_gain_db(profile, offset_hz, lpf=0):
    """Relative voltage gain in dB at a scalar or vector of signed offsets."""
    if lpf == 0:
        curve = _STOCK_RESPONSE[iq.PROFILES[profile].selector]
    else:
        curve = _FIXED_RESPONSE.get((profile, lpf))
        if curve is None:
            return np.zeros_like(offset_hz, dtype=float)
    offsets, gains = curve
    return np.interp(np.asarray(offset_hz) / 1e6, offsets, gains)


def _probe_lo_candidates(target_hz, initial_lo_hz, profile, span_hz, mode="am", max_candidates=6):
    """Build up to max_candidates same-band PLL grid LO candidates around target_hz."""
    cands = [int(initial_lo_hz)]
    zone = _bqr1_zone(initial_lo_hz)
    grid = _lo_candidate_grid_hz(initial_lo_hz)
    uses_tuned_clock = iq.PROFILES[profile].uses_tuned_clock
    min_off = 350_000 if mode == "wfm" else max(250_000, int(0.05 * span_hz))
    max_off = int(0.42 * span_hz)
    if max_off <= min_off:
        return cands
    k_lo = math.ceil((target_hz - max_off) / grid)
    k_hi = math.floor((target_hz + max_off) / grid)
    below, above = [], []
    for k in range(k_lo, k_hi + 1):
        lo = k * grid
        if lo == initial_lo_hz:
            continue
        if not wire.FREQ_MIN <= lo <= wire.FREQ_MAX:
            continue
        if _bqr1_zone(lo) != zone or _lo_candidate_grid_hz(lo) != grid:
            continue
        d = abs(lo - target_hz)
        if not min_off <= d <= max_off:
            continue
        if uses_tuned_clock and (in_sel8_shift(lo) or _sel8_harmonic_collision(lo)):
            continue
        (below if lo < target_hz else above).append(lo)
    sides = (above, below) if initial_lo_hz < target_hz else (below, above)
    near = 900_000 if mode == "wfm" else min(0.28 * span_hz, max(1_100_000, 1.5 * grid))
    for offset in cycle((near, 0.34 * span_hz)):
        if not any(sides) or len(cands) >= max_candidates:
            break

        def rank(lo):
            # Allow one grid step of displacement for an SD=0 LO.
            fractional = not _is_integer_n_lo(lo)
            distance = abs(abs(lo - target_hz) - offset)
            return abs(lo - initial_lo_hz) < grid, distance + fractional * grid, fractional

        for side in sides:
            if side and len(cands) < max_candidates:
                lo = min(side, key=rank)
                side.remove(lo)
                cands.append(lo)
    return cands


def _score_lo_capture(z, fs, lo_hz, target_hz, profile, mode="am", lpf=0):
    """Return (input_referred_interference_db, broadband_rms_db) for a fixed-gain probe capture."""
    n = len(z)
    nfft = 1 << min(14, max(8, n.bit_length() - 1))
    if n < nfft:
        return 0.0, 0.0
    win = np.blackman(nfft).astype(np.float32)
    scale = 1.0 / (fs * float(np.sum(win * win)))
    step = nfft // 2
    starts = range(0, n - nfft + 1, step)
    psd = np.mean(
        [np.abs(np.fft.fftshift(np.fft.fft(z[s : s + nfft] * win))) ** 2 for s in starts],
        axis=0,
    ) * scale
    db = 10.0 * np.log10(psd + 1e-24)
    off = np.fft.fftshift(np.fft.fftfreq(nfft, 1.0 / fs))
    f_off = float(target_hz - lo_hz)
    df = np.abs(off - f_off)
    if mode == "wfm":
        m_guard = (df >= 120_000.0) & (df <= 260_000.0)
        inband_db = float(np.median(db[m_guard])) if np.any(m_guard) else float(np.median(db))
    else:
        # Exclude +-2.2 kHz carrier center (Blackman mainlobe) so strong real carriers are not penalized.
        m_skirt = (df >= 2_200.0) & (df <= 5_000.0)
        m_guard = (df >= 5_500.0) & (df <= 18_000.0)
        skirt_db = float(np.mean(db[m_skirt])) if np.any(m_skirt) else float(np.median(db))
        guard_db = float(np.median(db[m_guard])) if np.any(m_guard) else skirt_db
        inband_db = 0.5 * skirt_db + 0.5 * guard_db
    # Compensate measured analog IF response so edge rolloff is never mistaken for lower noise.
    input_ref_db = inband_db - float(if_gain_db(profile, f_off, lpf))
    rms_db = float(10.0 * np.log10(float(np.mean(np.abs(z) ** 2)) + 1e-24))
    return input_ref_db, rms_db
