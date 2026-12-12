# SPDX-License-Identifier: Apache-2.0 OR MIT
"""LO schedules shared by the scanner CLI and the spectrum analyzer."""
import math
from typing import NamedTuple

from ..profiles import PROFILES, SCAN_PROFILES
from ..rf import plan_centers, split_profile_ranges


class ScanPlanError(ValueError):
    """A scan request exceeds receiver limits or cannot fill one FFT."""


class Segment(NamedTuple):
    start: int
    stop: int
    profile: str
    fs: float
    half_width: int
    centers: list[int]

    def bank_count(self, nfft, dwell_s, banks=None):
        p = PROFILES[self.profile]
        minimum = math.ceil(nfft / p.bank_samples)
        if banks is None:
            banks = max(1, math.ceil(dwell_s * self.fs / p.bank_samples))
        try:
            p.validate(banks)
        except ValueError as exc:
            raise ScanPlanError(f"banks={banks} out of range for {self.profile} (maximum {p.max_banks})") from exc
        if banks < minimum:
            raise ScanPlanError(f"banks={banks} too small for nfft={nfft} (minimum {minimum})")
        return banks


def plan_segments(start_hz, stop_hz, profile, nfft, *, entropy=False):
    if profile != "auto" and profile not in SCAN_PROFILES:
        raise ValueError(f"unsupported profile: {profile}")
    # Continuous captures need the fixed 222 MHz clock even outside the shift bands.
    if entropy and profile == "auto":
        profile = "raw14"
    segments = []
    for lo, hi, name in split_profile_ranges(start_hz, stop_hz, profile):
        p = PROFILES[name]
        fs = float(p.rate)
        centers = plan_centers(lo, hi, fs, nfft, p.scan_half_hz, profile=name if profile == "auto" else None)
        segments.append(Segment(lo, hi, name, fs, p.scan_half_hz, centers))
    return segments
