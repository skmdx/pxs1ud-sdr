# SPDX-License-Identifier: Apache-2.0 OR MIT
"""Sweep observations, detections and incremental reporting windows."""
from dataclasses import dataclass
import math

import numpy as np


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
