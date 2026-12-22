# SPDX-License-Identifier: Apache-2.0 OR MIT
"""Frequency grids and power spectral density for live and swept I/Q."""
import math

import numpy as np

from .rf import if_gain_db


class Spectrum:
    def __init__(self, n, fs, profile, correct, lpf=0):
        self.n = n
        self.freq, self.window, self.scale = if_scale(n, fs, profile, lpf, correct=correct)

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


def if_scale(nfft, fs, profile=None, lpf=0, *, correct=True):
    freq = np.fft.fftshift(np.fft.fftfreq(nfft, 1.0 / fs))
    win = np.hanning(nfft).astype(np.float32)
    base = 1.0 / (fs * float(np.sum(win.astype(np.float64) ** 2)))
    scale = base * 10.0 ** (-if_gain_db(profile, freq, lpf) / 10.0) if (correct and profile is not None) else base
    return freq, win, scale


def sweep_fft_grid(nfft, profile, nominal_fs, actual_fs, nominal_scale, lpf=0):
    """Select the closest measured FFT bin at each planned sweep offset."""
    if actual_fs == nominal_fs:
        return nominal_scale, slice(None)
    _, _, scale = if_scale(nfft, actual_fs, profile, lpf, correct=profile is not None)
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
    pwr = np.fft.fftshift(pwr, axes=1) * scale
    mean = pwr.mean(axis=0)
    if n_frames > 1:
        cv = pwr.std(axis=0) / np.maximum(mean, 1e-30)
    else:
        cv = np.ones_like(mean)
    return mean, cv
