# SPDX-License-Identifier: Apache-2.0 OR MIT
"""Serve the local PX-S1UD spectrum analyzer with clean Dual-LO sweep and live audio demodulation."""

import argparse
import base64
from collections import deque
from contextlib import ExitStack, closing, contextmanager, suppress
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import cycle
import json
import math
import queue
import socket
import threading
import time

import numpy as np
from . import data_path, demod, iq, scan, wire


# Measured input-tap gain relative to the central passband, interpolated in dB.
IF_RESPONSE = {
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

_SESSIONS_LOCK = threading.Lock()
_SESSIONS = {}


class _DemodSession:
    def __init__(self, config):
        self._lock = threading.Lock()
        self._config = config
        self._version = 0

    def update(self, config):
        with self._lock:
            self._config = config
            self._version += 1

    def snapshot(self):
        with self._lock:
            return self._config, self._version


class Spectrum:
    def __init__(self, n, fs, profile, correct):
        self.n = n
        self.freq = np.fft.fftshift(np.fft.fftfreq(n, 1 / fs))
        self.window = np.hanning(n)
        self.scale = 1 / (fs * np.sum(self.window**2))
        if correct:
            f, db = IF_RESPONSE[iq.PROFILES[profile].selector]
            self.scale = self.scale * 10 ** (-np.interp(self.freq / 1e6, f, db) / 10)

    def power(self, z):
        blocks = z[: len(z) // self.n * self.n].reshape(-1, self.n)
        fft = np.fft.fft((blocks - blocks.mean(axis=1, keepdims=True)) * self.window)
        return np.fft.fftshift(np.mean(abs(fft) ** 2, axis=0)) * self.scale


class Stitch:
    def __init__(self, start, end, bins):
        self.edges = np.linspace(start, end, bins + 1)
        self.total = np.zeros(bins)
        self.weight = np.zeros(bins)

    def add(self, hz, offset, p, rate):
        keep = abs(offset) <= rate / 3
        freq = hz + offset[keep]
        self.total += np.histogram(freq, self.edges, weights=p[keep])[0]
        self.weight += np.histogram(freq, self.edges)[0]

    def levels(self):
        v = self.total / self.weight.clip(1)
        return [round(float(y), 2) if count else None for y, count in zip(dbfs(v), self.weight)]


class PeakBinGrid:
    """Project fine cleaned spectra onto display pixels using max-dB so narrow signals stay crisp."""

    def __init__(self, start, end, bins):
        self.edges = np.linspace(start, end, bins + 1)
        self.bins = bins
        self.lo = (self.edges[0] + self.edges[1]) / 2.0
        self.df = self.edges[1] - self.edges[0]
        self.values = np.full(bins, -np.inf, dtype=np.float64)

    def add_db(self, freqs, db_vals):
        valid = np.isfinite(db_vals) & (freqs >= self.edges[0]) & (freqs <= self.edges[-1])
        if not np.any(valid):
            return
        idx = np.searchsorted(self.edges, freqs[valid], side="right") - 1
        idx = np.clip(idx, 0, self.bins - 1)
        np.maximum.at(self.values, idx, db_vals[valid])

    def levels(self):
        return [round(float(v), 2) if math.isfinite(v) else None for v in self.values]


def dbfs(power):
    return 10 * np.log10(np.maximum(power, 1e-24))


def _clean_sweep(endpoint, options):
    pga = iq.validate_pga(options.get("pga", 0))
    lna = iq.validate_lna(options.get("lna", 0))
    mixer = iq.validate_mixer(options.get("mixer", 0))
    lpf = iq.validate_lpf(options.get("lpf", 0))
    fast_tune = wire.use_fast_tune("sweep", pga, options.get("fast_tune", False))
    start_hz = options.get("start_hz")
    stop_hz = options.get("stop_hz")
    if type(start_hz) is not int or type(stop_hz) is not int:
        raise ValueError("expected integer start_hz and stop_hz")
    if not (wire.FREQ_MIN <= start_hz < stop_hz <= wire.FREQ_MAX):
        raise ValueError("invalid clean sweep frequency range")
    profile = options.get("profile", "auto")
    if profile not in ("auto", *scan.PROFILE_PASSBAND_HZ):
        profile = "auto"
    raw_nfft = options.get("fft", 8192)
    nfft = raw_nfft if raw_nfft in (4096, 8192, 16384) else 8192
    threshold_db = float(options.get("threshold_db", 6.0))
    keep_cw = bool(options.get("keep_cw", False))
    dwell_s = float(options.get("dwell_s", 0.025))
    if not 0.005 <= dwell_s <= 2.0:
        raise ValueError("invalid dwell_s")

    segments = scan.split_profile_ranges(start_hz, stop_hz, profile)

    bins = min(2048, max(64, int((stop_hz - start_hz) // 1_500)))
    preview = Stitch(start_hz, stop_hz, bins)
    yield dict(event="gaps", ranges=[])

    seg_results = []
    all_dets = []
    all_rej = []
    req_id = 0
    for seg_lo, seg_hi, seg_prof in segments:
        p = iq.PROFILES[seg_prof]
        fs = float(p.rate)
        banks = max(
            math.ceil(nfft / p.bank_samples),
            math.ceil(dwell_s * fs / p.bank_samples),
        )
        pb = scan.PROFILE_PASSBAND_HZ[seg_prof]
        centers = scan.plan_centers(seg_lo, seg_hi, fs, nfft, pb, profile=seg_prof if profile == "auto" else None)
        offsets, win, scale = scan.if_scale(nfft, fs, seg_prof)
        dec = iq.IQDecimator(1)
        caps = []

        sock, reader = scan._open_receiver(endpoint)
        try:
            for hz in centers:
                req_id += 1
                for attempt in range(3):
                    req = dict(
                        op="sweep",
                        id=req_id * 10 + attempt,
                        profile=seg_prof,
                        pga=pga,
                        lna=lna,
                        mixer=mixer,
                        lpf=lpf,
                        fast_tune=fast_tune,
                        banks=banks,
                        start_hz=int(hz),
                        stop_hz=int(hz),
                        step_hz=1_000_000,
                    )
                    buf = bytearray()
                    fmt = p.wire_format
                    unlocked = False
                    transient = None
                    grid = None
                    try:
                        sock.sendall(wire.line(req))
                        for msg in iter(lambda: wire.record(reader), None):
                            ev = msg["event"]
                            if ev == "start":
                                fmt = msg["format"]
                                actual_fs = wire.sample_rate(msg)
                                grid = scan.sweep_fft_grid(nfft, seg_prof, fs, actual_fs, scale)
                                buf.clear()
                                yield dict(msg, span_hz=actual_fs, clean=True)
                            elif ev == "data":
                                if grid is None:
                                    raise ValueError("received I/Q before start")
                                buf.extend(dec.complex_float(msg["data"], fmt))
                            elif ev == "skip":
                                unlocked = True
                                yield msg
                            elif ev == "terminal":
                                yield msg
                            elif ev == "end":
                                break
                            elif ev == "error":
                                reason = str(msg.get("reason", msg))
                                if "overrun" in reason and attempt < 2:
                                    transient = reason
                                    break
                                raise RuntimeError(reason)
                    except EOFError as exc:
                        if attempt < 2:
                            transient = str(exc)
                        else:
                            raise
                    if transient is not None:
                        reader.close()
                        sock.close()
                        time.sleep(0.25)
                        sock, reader = scan._open_receiver(endpoint)
                        continue
                    if not unlocked and buf:
                        assert grid is not None
                        actual_scale, grid_bins = grid
                        z = np.frombuffer(bytes(buf), dtype=np.complex64)
                        if len(z) >= nfft:
                            psd, cv = scan.welch_stats(z, nfft, win, actual_scale)
                            psd, cv = psd[grid_bins], cv[grid_bins]
                            caps.append(scan.Capture(lo_hz=int(hz), psd=psd, t_cv=cv))
                            # Incremental preview while sweeping.
                            preview.add(hz, offsets, psd, fs)
                            yield dict(
                                event="spectrum",
                                lo=(preview.edges[0] + preview.edges[1]) / 2,
                                df=preview.edges[1] - preview.edges[0],
                                db=preview.levels(),
                                hz=hz,
                                provisional=True,
                            )
                    break
        finally:
            reader.close()
            sock.close()

        if caps:
            grid = scan.analyze_grid(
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
            seg_results.append(grid)
            all_dets.extend(grid.detections)
            all_rej.extend(grid.rejected)

    # Cross-segment true RF harmonic check across the full scanned span.
    all_dets, cross_harm = scan.filter_rf_harmonics(all_dets)
    all_rej.extend(cross_harm)

    final_grid = PeakBinGrid(start_hz, stop_hz, bins)
    for grid in seg_results:
        cleaned = (
            scan.suppress_rejected_bins(grid.freqs, grid.clean_dbfs, grid.floor_dbfs, cross_harm)
            if cross_harm
            else grid.clean_dbfs
        )
        final_grid.add_db(grid.freqs, cleaned)

    yield dict(
        event="spectrum",
        lo=final_grid.lo,
        df=final_grid.df,
        db=final_grid.levels(),
        clean=True,
    )
    rej_counts = {}
    for r in all_rej:
        rej_counts[r.reason] = rej_counts.get(r.reason, 0) + 1
    yield dict(
        event="detections",
        signals=[asdict(d) for d in sorted(all_dets, key=lambda d: d.freq_hz)],
        rejected_total=len(all_rej),
        rejected_counts=rej_counts,
    )
    yield dict(event="end", clean=True)


def _entropy_sweep(endpoint, options):
    pga = iq.validate_pga(options.get("pga", 0))
    lna = iq.validate_lna(options.get("lna", 0))
    mixer = iq.validate_mixer(options.get("mixer", 0))
    lpf = iq.validate_lpf(options.get("lpf", 0))
    start_hz = options.get("start_hz")
    stop_hz = options.get("stop_hz")
    if type(start_hz) is not int or type(stop_hz) is not int:
        raise ValueError("expected integer start_hz and stop_hz")
    if not (wire.FREQ_MIN <= start_hz < stop_hz <= wire.FREQ_MAX):
        raise ValueError("invalid entropy scan frequency range")
    profile = options.get("profile", "auto")
    if profile not in ("auto", *scan.PROFILE_PASSBAND_HZ):
        profile = "auto"
    eff_profile = "raw14" if profile == "auto" else profile
    raw_nfft = options.get("fft", 8192)
    nfft = raw_nfft if raw_nfft in (4096, 8192, 16384) else 8192
    dwell_s = float(options.get("dwell_s", 3.0))
    if not 0.1 <= dwell_s <= 15.0:
        raise ValueError("invalid dwell_s (expected 0.1..15.0)")
    z_threshold = float(options.get("z_threshold", 5.0))
    if not 2.0 <= z_threshold <= 50.0:
        raise ValueError("invalid z_threshold (expected 2.0..50.0)")
    include_single_lo = bool(options.get("include_single_lo", True))

    segments = scan.split_profile_ranges(start_hz, stop_hz, eff_profile)

    planned = []
    total_steps = 0
    for seg_lo, seg_hi, seg_prof in segments:
        p = iq.PROFILES[seg_prof]
        fs = float(p.rate)
        pb = scan.PROFILE_PASSBAND_HZ[seg_prof]
        centers = scan.plan_centers(seg_lo, seg_hi, fs, nfft, pb)
        planned.append((seg_lo, seg_hi, seg_prof, fs, pb, centers))
        total_steps += len(centers)

    sock = wire.connect(endpoint)
    reader = sock.makefile("rb")
    try:
        greeting = wire.record(reader)
        if greeting["event"] != "ready":
            raise ValueError("invalid receiver greeting")
    except BaseException:
        reader.close()
        sock.close()
        raise

    bins = min(2048, max(64, int((stop_hz - start_hz) // 1_500)))
    preview = PeakBinGrid(start_hz, stop_hz, bins)
    yield dict(event="gaps", ranges=[])

    seg_grids = []
    all_dets = []
    all_rej = []
    used_profiles = []
    done_steps = 0
    session = scan._ReceiverSession(endpoint, retries=40, sock=sock, reader=reader)
    try:
        for seg_lo, seg_hi, seg_prof, fs, pb, centers in planned:
            offsets, win, scale = scan.if_scale(nfft, fs, seg_prof)
            usable = (np.abs(offsets) >= scan.DC_MASK_HZ) & (np.abs(offsets) <= pb)
            caps = []
            for ev in scan.iter_entropy_centers(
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
                fast_tune=options.get("fast_tune", False),
                step_offset=done_steps,
                total_steps=total_steps,
                progress_interval_s=0.4,
            ):
                kind = ev[0]
                if kind == "step_start":
                    _, step_num, tot, hz, prof, step_fs, dw = ev
                    yield dict(
                        event="start",
                        hz=hz,
                        profile=prof,
                        span_hz=step_fs,
                        step=step_num,
                        steps=tot,
                        dwell_s=dw,
                        entropy=True,
                    )
                elif kind == "progress":
                    _, step_num, tot, hz, elapsed, dw = ev
                    yield dict(
                        event="progress",
                        hz=hz,
                        step=step_num,
                        steps=tot,
                        elapsed_s=round(elapsed, 1),
                        dwell_s=dw,
                        entropy=True,
                    )
                elif kind == "skip":
                    _, _, _, hz, reason = ev
                    yield dict(event="skip", hz=hz, reason=reason)
                elif kind == "capture":
                    _, step_num, tot, cap = ev
                    caps.append(cap)
                    preview.add_db(cap.lo_hz + offsets[usable], np.maximum(cap.z_t[usable], 0.0))
                    yield dict(event="terminal", hz=cap.lo_hz, step=step_num, steps=tot)
                    yield dict(
                        event="spectrum",
                        lo=preview.lo,
                        df=preview.df,
                        db=preview.levels(),
                        hz=cap.lo_hz,
                        provisional=True,
                        entropy=True,
                        unit="sigma",
                        z_threshold=z_threshold,
                    )
            done_steps += len(centers)
            if caps:
                grid = scan.analyze_entropy_grid(
                    caps,
                    seg_lo,
                    seg_hi,
                    fs,
                    nfft,
                    pb,
                    z_threshold=z_threshold,
                    include_single_lo=include_single_lo,
                )
                seg_grids.append(grid)
                all_dets.extend(grid.detections)
                all_rej.extend(grid.rejected)
            if seg_prof not in used_profiles:
                used_profiles.append(seg_prof)
    finally:
        session.close()

    sysclk_hzs = tuple(sorted({float(iq.PROFILES[p].sysclk) for p in used_profiles}))
    pll1_hz = 193_000_000.0 if "raw14" in used_profiles else 0.0
    all_dets, post_rej = scan.filter_entropy_artifacts(
        all_dets,
        sysclk_hzs=sysclk_hzs,
        pll1_hz=pll1_hz,
    )
    all_rej.extend(post_rej)

    final_grid = PeakBinGrid(start_hz, stop_hz, bins)
    for grid in seg_grids:
        cleaned_zt = (
            scan.suppress_entropy_rejected_bins(grid.freqs, grid.clean_zt, post_rej)
            if post_rej
            else grid.clean_zt
        )
        final_grid.add_db(grid.freqs, cleaned_zt)

    yield dict(
        event="spectrum",
        lo=final_grid.lo,
        df=final_grid.df,
        db=final_grid.levels(),
        clean=True,
        entropy=True,
        unit="sigma",
        z_threshold=z_threshold,
    )
    rej_counts = {}
    for r in all_rej:
        rej_counts[r.reason] = rej_counts.get(r.reason, 0) + 1
    yield dict(
        event="detections",
        entropy=True,
        z_threshold=z_threshold,
        dwell_s=dwell_s,
        signals=[asdict(d) for d in sorted(all_dets, key=lambda d: d.freq_hz)],
        rejected_total=len(all_rej),
        rejected_counts=rej_counts,
    )
    yield dict(event="end", clean=True, entropy=True)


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


def _if_gain_db(selector, offset_hz):
    table = IF_RESPONSE.get(selector)
    if table is None:
        return 0.0
    xs, ys = table
    return float(np.interp(offset_hz / 1e6, xs, ys))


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
        if uses_tuned_clock and (scan.in_sel8_shift(lo) or _sel8_harmonic_collision(lo)):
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


def _score_lo_capture(z, fs, lo_hz, target_hz, selector, mode="am"):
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
    input_ref_db = inband_db - _if_gain_db(selector, f_off)
    rms_db = float(10.0 * np.log10(float(np.mean(np.abs(z) ** 2)) + 1e-24))
    return input_ref_db, rms_db


def _probe_best_lo(sock, reader, base_wire_opts, plan, target_hz, span_hz, mode, hysteresis_db=2.5):
    """Run short fixed-gain BQR1 probes on the open socket and return (best_hz, preempted_msg)."""
    cands = _probe_lo_candidates(target_hz, plan.start, plan.profile, span_hz, mode=mode)
    if len(cands) < 2:
        return plan.start, None
    p = iq.PROFILES[plan.profile]
    samples_per_bank = p.bank_samples
    frame_banks = p.frame_banks(0)
    probe_banks = max(frame_banks, math.ceil(32_768 / samples_per_bank))
    probe_banks = min(p.max_banks, math.ceil(probe_banks / frame_banks) * frame_banks)
    probe_pga = plan.pga if plan.pga else 50
    results = []
    for i, cand_hz in enumerate(cands):
        cmd = dict(
            base_wire_opts,
            op="stream",
            hz=cand_hz,
            banks=probe_banks,
            pga=probe_pga,
            fast_tune=True,
            id=i + 1,
        )
        sock.sendall(wire.line(cmd))
        raw = bytearray()
        fs_c = float(p.rate)
        fmt_c = p.wire_format
        ok = True
        for msg in iter(lambda: wire.record(reader), None):
            ev = msg["event"]
            if ev == "start":
                fs_c = wire.sample_rate(msg)
                fmt_c = msg["format"]
            elif ev == "data":
                raw.extend(msg["data"])
            elif ev == "error":
                if msg.get("cause") == "preempted":
                    return plan.start, msg
                ok = False
                break
            elif ev == "end":
                break
        if not ok or not raw:
            continue
        z = np.frombuffer(iq.IQDecimator(1).complex_float(bytes(raw), fmt_c), np.complex64)
        inband_db, rms_db = _score_lo_capture(z, fs_c, cand_hz, target_hz, p.selector, mode=mode)
        coll_pen = 6.0 if (p.uses_tuned_clock and _sel8_harmonic_collision(cand_hz)) else 0.0
        results.append((cand_hz, inband_db, rms_db, coll_pen))
    if len(results) < 2:
        return plan.start, None
    min_rms = min(r[2] for r in results)
    scored = [(hz_c, ib + 0.35 * max(0.0, rms - min_rms) + pen) for hz_c, ib, rms, pen in results]
    init_score = next((sc for hz_c, sc in scored if hz_c == plan.start), None)
    best_hz, best_score = min(scored, key=lambda item: item[1])
    if init_score is not None and best_hz != plan.start and (init_score - best_score) < hysteresis_db:
        return plan.start, None
    return best_hz, None


def _auto_narrow_lpf(profile, fs, subspan):
    """Match hardware analog LPF to narrowband FIR display spans when LPF is automatic."""
    if not subspan and profile != "fir4" and not iq.PROFILES[profile].pll2_word:
        return 0
    if fs <= 1_500_000:
        return 1
    if fs <= 3_000_000:
        return 2
    if fs <= 6_000_000:
        return 4
    return 0


def _resolve_measure_plan(options):
    """Parse stream/sweep options, switching sel=8 profiles to raw14 in stock k*90 MHz clock-shift bands."""
    factor = 1
    subspan = options.get("subspan", 0)
    if subspan:
        if subspan not in wire.RATES or options.get("op") != "stream":
            raise ValueError("invalid live subspan")
        profile, factor = wire.RATES[subspan]
        if factor == 1:
            raise ValueError("choose a native profile for the full span")
        options = dict(options, profile=profile)
    plan = wire.Plan.parse(options)
    n = options.get("fft", 4096)
    avg = options.get("average", 4)
    if n not in (1024, 2048, 4096, 8192, 16384) or type(avg) is not int or not 1 <= avg <= 64:
        raise ValueError("invalid FFT size or averaging")

    # Stock sel=8 (180 MHz) spur-avoidance silently shifts SYSclk away from 180 MHz around every k*90 MHz
    # (204 MHz @ 90M, 192 MHz @ 180M, 188 MHz @ 270M, 186 MHz @ 360/450M, 184 MHz @ 540..990M, 182 MHz @ 1080/1170M),
    # causing raw12 DCCM overruns and frequency scale error. raw14 (sel=11) explicitly locks 222 MHz.
    tuned_lo = wire.corrected(plan.start, plan.ppm)
    tuned_hi = wire.corrected(plan.stop, plan.ppm)
    hits_shift = iq.PROFILES[plan.profile].uses_tuned_clock and scan.in_sel8_shift(tuned_lo, tuned_hi)
    if hits_shift:
        raw14 = iq.PROFILES["raw14"]
        patched: dict = {**options, "profile": "raw14"}
        if plan.op == "sweep":
            min_banks = math.ceil(n / raw14.words)
            patched["banks"] = max(plan.banks, min_banks)
        elif subspan:
            factor = min(iq.MAX_FACTOR, max(1, round(float(raw14.rate) / subspan)))
        else:
            factor = 1
        options = patched
        plan = wire.Plan.parse(options)
    if plan.lpf == 0:
        eff_fs = float(iq.PROFILES[plan.profile].rate) / factor
        auto_lpf = _auto_narrow_lpf(plan.profile, eff_fs, subspan)
        if auto_lpf:
            options = dict(options, lpf=auto_lpf)
            plan = wire.Plan.parse(options)
    return options, plan, factor, n, avg


@contextmanager
def _live_records(sock, reader):
    # 128 full12 frames absorb ~116 ms of DSP or HTTP latency without losing I/Q.
    records = queue.Queue(maxsize=128)
    stopped = threading.Event()

    def read():
        try:
            while not stopped.is_set():
                msg = wire.record(reader)
                records.put(msg)
                if msg["event"] in ("end", "error"):
                    return
        except Exception as exc:
            records.put(exc)

    def receive():
        while True:
            item = records.get()
            if isinstance(item, Exception):
                raise item
            yield item

    worker = threading.Thread(target=read)
    worker.start()
    try:
        yield receive()
    finally:
        stopped.set()
        # Release the single producer whether it is waiting in read() or put().
        with suppress(OSError):
            sock.shutdown(socket.SHUT_RD)
        with suppress(queue.Empty):
            records.get_nowait()
        worker.join()


def measure(endpoint, options):
    if options.get("op") == "entropy":
        yield from _entropy_sweep(endpoint, options)
        return
    if options.get("op") == "sweep" and options.get("clean"):
        yield from _clean_sweep(endpoint, options)
        return

    options, plan, factor, n, avg = _resolve_measure_plan(options)
    clean_live = bool(options.get("clean", False))
    p = iq.PROFILES[plan.profile]
    fs = float(p.rate) / factor
    sweep = plan.op == "sweep"
    if sweep and (
        plan.start == plan.stop or plan.banks > 512 or plan.banks * p.bank_samples < n
    ):
        raise ValueError("sweep needs a span and enough samples for one FFT (maximum 512 banks)")

    session_id = options.get("session")
    if session_id is not None and (not isinstance(session_id, str) or not 1 <= len(session_id) <= 64):
        raise ValueError("invalid session id")
    demod_cfg = (
        demod.DemodConfig.parse(options["demod"])
        if (not sweep and "demod" in options and options["demod"] is not None)
        else demod.DemodConfig(enabled=False)
    )
    demod_ctrl = _DemodSession(demod_cfg) if not sweep else None

    stitch = (
        Stitch(plan.start, plan.stop, min(2048, max(2, int((plan.stop - plan.start) * n / fs))))
        if sweep
        else None
    )

    if session_id and demod_ctrl is not None:
        with _SESSIONS_LOCK:
            _SESSIONS[session_id] = demod_ctrl

    try:
        # Send only the native wire fields so receiver protocol stays strict.
        wire_opts = {
            k: options[k]
            for k in ("op", "id", "profile", "banks", "ppm", "pga", "lna", "mixer", "lpf", "fast_tune", "hz", "start_hz", "stop_hz", "step_hz")
            if k in options
        }
        powers = deque(maxlen=avg)
        cv_ring = deque(maxlen=max(avg, 8))
        recoveries = 0
        consec_recoveries = 0
        max_consec_recoveries = 5
        healthy_reset_s = 10.0

        while True:
            buf = bytearray()
            pcm_buf = bytearray()
            last = 0.0
            converter = iq.IQDecimator(factor)
            hz, fmt = plan.start, p.wire_format
            demodder = None
            seen_ver = -1
            last_level = -120.0
            last_open = False
            stream_started_at = None
            saw_data = False
            retry_reason = None

            try:
                with wire.connect(endpoint) as sock, sock.makefile("rb") as reader, ExitStack() as stack:
                    greeting = wire.record(reader)
                    if greeting["event"] != "ready":
                        raise ValueError("invalid receiver greeting")
                    else:
                        if (
                            not sweep
                            and recoveries == 0
                            and bool(options.get("auto_lo", False))
                            and demod_cfg.freq_hz
                            and plan.lpf < 8
                        ):
                            best_hz, preempted = _probe_best_lo(
                                sock, reader, wire_opts, plan, demod_cfg.freq_hz, fs, demod_cfg.mode
                            )
                            if preempted is not None:
                                yield preempted
                                return
                            wire_opts["hz"] = best_hz
                            hz = best_hz
                        sock.sendall(wire.line(wire_opts))
                        periodogram = None
                        if sweep:
                            yield dict(event="gaps", ranges=[])
                            records = iter(lambda: wire.record(reader), None)
                        else:
                            records = stack.enter_context(_live_records(sock, reader))
                        for msg in records:
                            e = msg["event"]
                            if e == "start":
                                hz = msg["hz"]
                                fmt = msg["format"]
                                fs = wire.sample_rate(msg) / factor
                                periodogram = Spectrum(n, fs, plan.profile, options.get("if_correction", False) or clean_live)
                                powers.clear()
                                cv_ring.clear()
                                buf.clear()
                                pcm_buf.clear()
                                stream_started_at = time.monotonic()
                                if demod_ctrl is not None:
                                    cfg, seen_ver = demod_ctrl.snapshot()
                                    demodder = demod.Demodulator(fs, hz, cfg)
                                yield dict(msg, span_hz=fs)
                            elif e == "data":
                                if periodogram is None:
                                    raise ValueError("received I/Q before start")
                                saw_data = True
                                if (
                                    not sweep
                                    and consec_recoveries
                                    and stream_started_at is not None
                                    and time.monotonic() - stream_started_at >= healthy_reset_s
                                ):
                                    consec_recoveries = 0
                                audio_on = False
                                if demod_ctrl is not None and demodder is not None:
                                    cfg, ver = demod_ctrl.snapshot()
                                    if ver != seen_ver:
                                        demodder.reconfigure(cfg, lo_hz=hz)
                                        seen_ver = ver
                                        pcm_buf.clear()
                                    audio_on = cfg.enabled
                                # Keep the FIR delay line continuous when decimating or demodulating audio.
                                samples = (
                                    converter.complex_float(msg["data"], fmt)
                                    if (factor > 1 or audio_on)
                                    else None
                                )
                                if audio_on and demodder is not None and samples is not None:
                                    pcm, last_level, last_open = demodder.process(
                                        np.frombuffer(samples, np.complex64)
                                    )
                                    if pcm:
                                        pcm_buf.extend(pcm)
                                        if len(pcm_buf) >= 4096:
                                            yield dict(
                                                event="audio",
                                                rate=demod.AUDIO_RATE,
                                                pcm=base64.b64encode(bytes(pcm_buf)).decode("ascii"),
                                                level_db=last_level,
                                                open=last_open,
                                            )
                                            pcm_buf.clear()
                                if sweep or time.monotonic() - last >= 0.09:
                                    buf.extend(
                                        samples
                                        if samples is not None
                                        else converter.complex_float(msg["data"], fmt)
                                    )
                                if not sweep and len(buf) >= n * 8:
                                    pwr = periodogram.power(np.frombuffer(buf, np.complex64))
                                    powers.append(pwr)
                                    cv_ring.append(pwr)
                                    mean_p = np.mean(powers, axis=0)
                                    if clean_live:
                                        t_cv = (
                                            np.std(cv_ring, axis=0) / np.maximum(np.mean(cv_ring, axis=0), 1e-30)
                                            if len(cv_ring) >= 3
                                            else np.ones(n, dtype=np.float64)
                                        )
                                        db_out = scan.clean_live_psd(mean_p, t_cv, hz + periodogram.freq)
                                    else:
                                        db_out = dbfs(mean_p)
                                    yield dict(
                                        event="spectrum",
                                        lo=hz + periodogram.freq[0],
                                        df=fs / n,
                                        db=np.round(db_out, 2).tolist(),
                                    )
                                    buf.clear()
                                    last = time.monotonic()
                            elif e == "terminal" and stitch is not None:
                                if periodogram is None:
                                    raise ValueError("received terminal before start")
                                power = periodogram.power(np.frombuffer(buf, np.complex64))
                                stitch.add(hz, periodogram.freq, power, fs)
                                yield dict(
                                    event="spectrum",
                                    lo=(stitch.edges[0] + stitch.edges[1]) / 2,
                                    df=stitch.edges[1] - stitch.edges[0],
                                    db=stitch.levels(),
                                    hz=hz,
                                )
                                yield msg
                            elif e == "error":
                                reason = str(msg.get("reason", ""))
                                if (
                                    not sweep and msg.get("cause") != "preempted"
                                    and reason.startswith(("device stopped: overrun,", "device stopped: usb_queue_full,"))
                                    and consec_recoveries < max_consec_recoveries
                                ):
                                    retry_reason = reason
                                    break
                                yield msg
                                return
                            else:
                                yield msg
                                if e == "end":
                                    return
            except (EOFError, TimeoutError, ConnectionResetError, BrokenPipeError) as exc:
                if not sweep and (saw_data or recoveries > 0) and consec_recoveries < max_consec_recoveries:
                    retry_reason = str(exc) or type(exc).__name__
                else:
                    raise

            if retry_reason is None:
                return
            consec_recoveries += 1
            recoveries += 1
            yield dict(event="recover", reason=retry_reason, count=recoveries)
            time.sleep(0.25)
    finally:
        if session_id:
            with _SESSIONS_LOCK:
                if _SESSIONS.get(session_id) is demod_ctrl:
                    _SESSIONS.pop(session_id, None)


def handler(endpoint):
    root = data_path("web")
    fir_options = []
    for rate, (profile, factor) in sorted(wire.RATES.items()):
        if factor > 1:
            label = f"{rate / 1e6:g} Msps" if rate >= 1_000_000 else f"{rate / 1000:g} ksps"
            fir_options.append(f'<option value="{rate}" data-profile="{profile}">{label} FIR</option>')

    class Analyzer(BaseHTTPRequestHandler):
        def _read_json(self):
            if self.headers.get_content_type() != "application/json":
                raise ValueError("expected application/json")
            n = int(self.headers.get("Content-Length", 0))
            if not 0 < n <= wire.MAX_LINE:
                raise ValueError("invalid request length")
            obj = json.loads(self.rfile.read(n))
            if not isinstance(obj, dict):
                raise ValueError("expected object")
            return obj

        def do_GET(self):
            files = {
                "/": ("index.html", "text/html"),
                "/analyzer.js": ("analyzer.js", "text/javascript"),
            }
            if self.path not in files:
                self.send_error(404)
                return
            filename, kind = files[self.path]
            data = (root / filename).read_bytes()
            if filename == "index.html":
                data = data.replace(b"<!-- FIR options -->", "".join(fir_options).encode())
            self.send_response(200)
            self.send_header("Content-Type", kind + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            if self.path == "/demod":
                try:
                    body = self._read_json()
                    sid = body.get("session")
                    if not isinstance(sid, str) or not sid:
                        raise ValueError("missing session")
                    cfg = demod.DemodConfig.parse(body)
                except ValueError:
                    self.send_error(400)
                    return
                with _SESSIONS_LOCK:
                    ctrl = _SESSIONS.get(sid)
                if ctrl is None:
                    self.send_error(404)
                    return
                ctrl.update(cfg)
                payload = wire.line(dict(ok=True, mode=cfg.mode, freq_hz=cfg.freq_hz, enabled=cfg.enabled))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return

            if self.path != "/measure":
                self.send_error(400)
                return
            try:
                options = self._read_json()
            except ValueError:
                self.send_error(400)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            # A browser that stops reading must eventually release its receiver.
            self.connection.settimeout(10)
            try:
                with closing(measure(endpoint, options)) as messages:
                    for msg in messages:
                        self.wfile.write(wire.line(msg))
            except (BrokenPipeError, ConnectionResetError):
                pass
            except (ValueError, TypeError, OSError, EOFError, KeyError, RuntimeError) as error:
                try:
                    self.wfile.write(wire.line(dict(event="error", reason=str(error))))
                except OSError:
                    pass

    return Analyzer


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--host", action="append", help="bind address (repeatable; default 127.0.0.1)")
    p.add_argument("--port", type=int, default=8074)
    p.add_argument("--receiver", default="127.0.0.1:1235")
    a = p.parse_args()
    hosts = list(dict.fromkeys(a.host or ["127.0.0.1"]))
    app = handler(a.receiver)
    with ExitStack() as stack:
        servers = []
        for host in hosts:
            http = stack.enter_context(ThreadingHTTPServer((host, a.port), app))
            http.daemon_threads = True
            servers.append(http)
        for http in servers[1:]:
            threading.Thread(target=http.serve_forever, daemon=True).start()
        try:
            servers[0].serve_forever()
        except KeyboardInterrupt:
            for http in servers[1:]:
                http.shutdown()


if __name__ == "__main__":
    main()
