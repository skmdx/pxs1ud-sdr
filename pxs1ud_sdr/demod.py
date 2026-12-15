# SPDX-License-Identifier: Apache-2.0 OR MIT
"""Real-time audio demodulator (WFM, NFM, AM, USB, LSB) at 48 kHz mono PCM."""

from dataclasses import dataclass
import math

import numpy as np

from . import iq, wire

AUDIO_RATE = 48_000
MODES = ("wfm", "nfm", "am", "usb", "lsb")
DEFAULT_BW_HZ = {
    "wfm": 180_000,
    "nfm": 12_000,
    "am": 6_000,
    "usb": 2_700,
    "lsb": 2_700,
}
BW_LIMITS_HZ = {
    "wfm": (60_000, 240_000),
    "nfm": (4_000, 30_000),
    "am": (3_000, 24_000),
    "usb": (800, 6_000),
    "lsb": (800, 6_000),
}


@dataclass(frozen=True)
class DemodConfig:
    enabled: bool = False
    mode: str = "wfm"
    freq_hz: int = 80_200_000
    bw_hz: int = 180_000
    squelch_db: float = -120.0
    deemph_us: float = 50.0
    dc_remove: bool = True

    @classmethod
    def parse(cls, obj):
        if not isinstance(obj, dict):
            raise ValueError("expected demod object")
        enabled = bool(obj.get("enabled", False))
        mode = str(obj.get("mode", "wfm")).lower()
        if mode not in MODES:
            raise ValueError(f"unsupported demod mode: {mode!r}")
        freq = obj.get("freq_hz", 80_200_000)
        if not isinstance(freq, (int, float)) or isinstance(freq, bool):
            raise ValueError("invalid demod freq_hz")
        freq_hz = round(float(freq))
        if not wire.FREQ_MIN <= freq_hz <= wire.FREQ_MAX:
            raise ValueError("demod freq_hz outside receiver range")
        lo_bw, hi_bw = BW_LIMITS_HZ[mode]
        raw_bw = obj.get("bw_hz")
        if raw_bw is None:
            bw_hz = DEFAULT_BW_HZ[mode]
        else:
            if not isinstance(raw_bw, (int, float)) or isinstance(raw_bw, bool):
                raise ValueError("invalid demod bw_hz")
            bw_hz = max(lo_bw, min(hi_bw, round(float(raw_bw))))
        raw_sq = obj.get("squelch_db", -120.0)
        if not isinstance(raw_sq, (int, float)) or isinstance(raw_sq, bool):
            raise ValueError("invalid squelch_db")
        squelch_db = max(-140.0, min(0.0, float(raw_sq)))
        raw_de = obj.get("deemph_us", 50.0 if mode == "wfm" else 0.0)
        if not isinstance(raw_de, (int, float)) or isinstance(raw_de, bool):
            raise ValueError("invalid deemph_us")
        deemph_us = max(0.0, min(100.0, float(raw_de)))
        dc_remove = obj.get("dc_remove", True)
        if type(dc_remove) is not bool:
            raise ValueError("dc_remove must be a boolean")
        return cls(enabled, mode, freq_hz, bw_hz, squelch_db, deemph_us, dc_remove)


def _fir_lowpass(cutoff_hz, fs, taps):
    fc = max(1e-4, min(0.49, cutoff_hz / fs))
    k = np.arange(taps, dtype=np.float64) - (taps - 1) / 2.0
    h = np.sinc(2.0 * fc * k) * np.blackman(taps)
    return (h / h.sum()).astype(np.float32)


def _fir_bandpass(lo_hz, hi_hz, fs, taps):
    h_hi = _fir_lowpass(hi_hz, fs, taps).astype(np.float64)
    h_lo = _fir_lowpass(lo_hz, fs, taps).astype(np.float64)
    return (h_hi - h_lo).astype(np.float32)


def _deemph_fir(tau_us, fs=AUDIO_RATE):
    if tau_us <= 0.0:
        return np.array([1.0], dtype=np.float32)
    dt = 1.0 / fs
    a = dt / (tau_us * 1e-6 + dt)
    # 25 taps captures >99.99% (-90 dB) of the 50/75 us 1-pole impulse response.
    n = max(16, min(48, int(math.ceil(10.0 * tau_us * 1e-6 * fs))))
    h = a * ((1.0 - a) ** np.arange(n, dtype=np.float64))
    return (h / h.sum()).astype(np.float32)


class _FIRState:
    def __init__(self, taps, dtype):
        self.taps = taps.astype(np.float32, copy=False)
        self.tail = np.zeros(max(0, len(taps) - 1), dtype=dtype)

    def reset(self, taps, dtype):
        self.taps = taps.astype(np.float32, copy=False)
        self.tail = np.zeros(max(0, len(taps) - 1), dtype=dtype)

    def apply(self, x):
        if len(x) == 0:
            return x
        if len(self.taps) <= 1:
            return x * self.taps[0] if len(self.taps) == 1 else x
        ext = np.concatenate((self.tail, x))
        self.tail = ext[-(len(self.taps) - 1) :].copy()
        return np.convolve(ext, self.taps, mode="valid")


class _LinearResampler:
    """Phase-continuous linear resampler for non-integer fs1 -> 48 kHz ratios."""

    def __init__(self, fs_in, fs_out, dtype):
        self.step = float(fs_in) / float(fs_out)
        self.pos = 0.0
        self.prev = np.zeros(1, dtype=dtype)
        self.dtype = dtype

    def process(self, x):
        if len(x) == 0:
            return x
        ext = np.concatenate((self.prev, x))
        # Valid interpolation indices lie in [0, len(x) - 1] inside ext[1:] (i.e. [1, len(x)]).
        # Maintain self.pos in [0, 1) relative to ext[0]..ext[len(x)].
        n_avail = len(ext) - 1
        if self.pos >= n_avail:
            self.pos -= len(x)
            self.prev = ext[-1:].copy()
            return np.empty(0, dtype=self.dtype)
        n_out = int(math.floor((n_avail - self.pos) / self.step)) + 1
        idx = self.pos + np.arange(n_out, dtype=np.float64) * self.step
        i0 = np.floor(idx).astype(np.int64)
        frac = (idx - i0).astype(np.float32)
        valid = i0 < n_avail
        i0 = i0[valid]
        frac = frac[valid]
        out = ext[i0] * (1.0 - frac) + ext[i0 + 1] * frac
        self.pos = float(idx[len(i0) - 1] + self.step - len(x)) if len(i0) else self.pos - len(x)
        self.prev = ext[-1:].copy()
        return out.astype(self.dtype, copy=False)


class _SyncAM:
    """Carrier-tracking synchronous AM demodulator with adaptive USB/LSB combining at 48 kHz.

    Estimates carrier frequency offset (up to +-2.5 kHz) via a decimated 12 kHz
    sliding FFT, shifts the carrier onto DC before the +-bw/2 channel filter,
    tracks carrier phase (~18 Hz), and combines USB and conjugated LSB per audio
    frequency bin via causal minimum-variance weighting in a 50%-overlap sqrt-Hann
    WOLA bank spanning 300..min(max(bw/2, 1500), 4500) Hz.
    """

    AFC_DECIM = 4  # 48 kHz -> 12 kHz (aliases stay outside +-2.5 kHz)
    AFC_FS = AUDIO_RATE / AFC_DECIM
    AFC_FFT = 1024  # 85.3 ms window, 11.7 Hz bins
    AFC_MAX_HZ = 2_500.0
    CAR_DECIM = 16  # 48 kHz -> 3 kHz carrier phase LPF
    CAR_FC_HZ = 18.0
    SB_NFFT = 1024  # 21.33 ms WOLA frame (46.875 Hz/bin)
    SB_HOP = 512  # 10.67 ms hop (50% sqrt-Hann exact COLA)
    SB_EMA_ALPHA = 0.15

    def __init__(self, bw_hz):
        self.bw_hz = float(bw_hz)
        self._bb_fir = _FIRState(_fir_lowpass(min(0.5 * self.bw_hz, 18_000.0), AUDIO_RATE, 129), np.complex64)
        self._freqs = np.fft.fftfreq(self.AFC_FFT, 1.0 / self.AFC_FS)
        self._valid = np.abs(self._freqs) <= self.AFC_MAX_HZ
        self._win = np.hanning(self.AFC_FFT).astype(np.float32)
        self._car_alpha = float(1.0 - math.exp(-2.0 * math.pi * self.CAR_FC_HZ / (AUDIO_RATE / self.CAR_DECIM)))
        k = np.arange(self.SB_NFFT, dtype=np.float64)
        self._sb_win = np.sqrt(0.5 * (1.0 - np.cos(2.0 * math.pi * k / self.SB_NFFT))).astype(np.float32)
        hi_voice = min(max(0.5 * self.bw_hz, 1_500.0), 4_500.0)
        lo_voice = 300.0
        sb_freqs = np.fft.rfftfreq(self.SB_NFFT, 1.0 / AUDIO_RATE)
        mask = np.zeros(len(sb_freqs), dtype=np.float32)
        for i, f in enumerate(sb_freqs):
            if lo_voice <= f <= hi_voice:
                mask[i] = 1.0
            elif lo_voice - 100.0 < f < lo_voice:
                mask[i] = 0.5 * (1.0 - math.cos(math.pi * (f - (lo_voice - 100.0)) / 100.0))
            elif hi_voice < f < hi_voice + 150.0:
                mask[i] = 0.5 * (1.0 + math.cos(math.pi * (f - hi_voice) / 150.0))
        self._sb_active = np.where(mask > 0.0)[0]
        self._sb_neg_active = self.SB_NFFT - self._sb_active
        self._sb_mask = mask[self._sb_active]
        self._sb_spec = np.zeros(self.SB_NFFT // 2 + 1, dtype=np.complex64)
        self.reset()

    def reset(self):
        self._bb_fir.tail.fill(0)
        self._afc_rem = np.empty(0, dtype=np.complex64)
        self._afc_ring = np.zeros(self.AFC_FFT, dtype=np.complex64)
        self._afc_filled = 0
        self._afc_since = 0
        self._afc_hz = 0.0
        self._afc_locked = False
        self._nco_phase = 0.0
        self._car = 0.0j
        self._ola_prev = np.zeros(self.SB_HOP, dtype=np.complex64)
        self._ola_rem = np.empty(0, dtype=np.complex64)
        self._ola_tail = np.zeros(self.SB_HOP, dtype=np.float32)
        n_act = len(self._sb_active)
        self._sb_pu = np.zeros(n_act, dtype=np.float32)
        self._sb_pl = np.zeros(n_act, dtype=np.float32)
        self._sb_cul = np.zeros(n_act, dtype=np.float32)
        self._sb_init = False

    def _update_afc(self, y48_sub):
        x = np.concatenate((self._afc_rem, y48_sub)) if len(self._afc_rem) else y48_sub
        n12 = len(x) // self.AFC_DECIM
        self._afc_rem = x[n12 * self.AFC_DECIM :].copy()
        if n12 == 0:
            return
        z12 = x[: n12 * self.AFC_DECIM].reshape(n12, self.AFC_DECIM).mean(axis=1)
        if n12 >= self.AFC_FFT:
            self._afc_ring[:] = z12[-self.AFC_FFT :]
            self._afc_filled = self.AFC_FFT
        else:
            self._afc_ring[:-n12] = self._afc_ring[n12:]
            self._afc_ring[-n12:] = z12
            self._afc_filled = min(self.AFC_FFT, self._afc_filled + n12)
        self._afc_since += n12
        if self._afc_filled < 64 or (self._afc_since < 96 and (self._afc_locked or self._afc_filled > 128)):
            return
        self._afc_since = 0
        n_use = self._afc_filled
        if n_use < self.AFC_FFT:
            buf = np.zeros(self.AFC_FFT, dtype=np.complex64)
            buf[:n_use] = self._afc_ring[-n_use:] * np.hanning(n_use).astype(np.float32)
        else:
            buf = self._afc_ring * self._win
        spec = np.abs(np.fft.fft(buf)) ** 2
        sv = np.where(self._valid, spec, 0.0)
        pk_i = int(np.argmax(sv))
        pk = float(sv[pk_i])
        med = float(np.median(spec[self._valid])) + 1e-24
        if pk / med < 28.0:
            return
        im1 = (pk_i - 1) % self.AFC_FFT
        ip1 = (pk_i + 1) % self.AFC_FFT
        y0 = math.log(float(spec[im1]) + 1e-24)
        y1 = math.log(pk + 1e-24)
        y2 = math.log(float(spec[ip1]) + 1e-24)
        denom = y0 - 2.0 * y1 + y2
        delta = max(-0.5, min(0.5, 0.5 * (y0 - y2) / denom)) if abs(denom) > 1e-12 else 0.0
        f_est = max(-self.AFC_MAX_HZ, min(self.AFC_MAX_HZ, float(self._freqs[pk_i]) + delta * (self.AFC_FS / self.AFC_FFT)))
        if not self._afc_locked or abs(f_est - self._afc_hz) > 50.0:
            self._afc_hz = f_est
            self._afc_locked = True
            self._car = 0.0j
            self._sb_init = False
        else:
            self._afc_hz += 0.25 * (f_est - self._afc_hz)

    def _phase_align(self, yf):
        n = len(yf)
        if n == 0:
            return np.empty(0, dtype=np.complex64)
        d = self.CAR_DECIM
        a = self._car_alpha
        c = self._car
        n_full = n // d
        tail = n % d
        n_blk = n_full + (1 if tail else 0)
        means = np.empty(n_blk, dtype=np.complex64)
        if n_full:
            means[:n_full] = yf[: n_full * d].reshape(n_full, d).mean(axis=1)
        if tail:
            means[n_full] = yf[n_full * d :].mean()
        c_arr = np.empty(n_blk + 1, dtype=np.complex64)
        if c == 0.0j:
            c = complex(means[0])
        c_arr[0] = c
        om = 1.0 - a
        for b in range(n_full):
            c = om * c + a * complex(means[b])
            c_arr[b + 1] = c
        if tail:
            rem_a = 1.0 - (1.0 - a) ** (tail / d)
            c = (1.0 - rem_a) * c + rem_a * complex(means[n_full])
            c_arr[n_full + 1] = c
        self._car = c
        idx = np.arange(n, dtype=np.float32) / d
        i0 = np.minimum(idx.astype(np.int64), n_blk - 1)
        frac = (idx - i0).astype(np.float32)
        c_full = c_arr[i0] * (1.0 - frac) + c_arr[i0 + 1] * frac
        mag = np.abs(c_full)
        unit = np.where(mag > 1e-12, c_full / np.maximum(mag, 1e-12), np.complex64(1.0 + 0j))
        return (yf * np.conj(unit)).astype(np.complex64, copy=False)

    def _combine_sidebands(self, z_lock):
        if len(z_lock) == 0:
            return np.empty(0, dtype=np.float32)
        x = np.concatenate((self._ola_rem, z_lock)) if len(self._ola_rem) else z_lock
        n_hops = len(x) // self.SB_HOP
        self._ola_rem = x[n_hops * self.SB_HOP :].copy()
        if n_hops == 0:
            return np.empty(0, dtype=np.float32)
        outs = []
        act = self._sb_active
        neg_act = self._sb_neg_active
        vm = self._sb_mask
        a = self.SB_EMA_ALPHA
        out_spec = self._sb_spec
        for h in range(n_hops):
            cur = x[h * self.SB_HOP : (h + 1) * self.SB_HOP]
            frame = np.concatenate((self._ola_prev, cur))
            self._ola_prev = cur.copy()
            Z = np.fft.fft(frame * self._sb_win)
            U = Z[act]
            L = np.conj(Z[neg_act])
            if self._afc_locked:
                ur, ui = np.real(U), np.imag(U)
                lr, li = np.real(L), np.imag(L)
                pu = (ur * ur + ui * ui).astype(np.float32)
                pl = (lr * lr + li * li).astype(np.float32)
                cul = (ur * lr + ui * li).astype(np.float32)
                if not self._sb_init:
                    self._sb_pu[:] = pu
                    self._sb_pl[:] = pl
                    self._sb_cul[:] = cul
                    self._sb_init = True
                else:
                    self._sb_pu += a * (pu - self._sb_pu)
                    self._sb_pl += a * (pl - self._sb_pl)
                    self._sb_cul += a * (cul - self._sb_cul)
                # Common AM modulation produces positive USB/LSB cross-power; excess power
                # on either sideband estimates asymmetric interference for inverse-variance weighting.
                s_hat = np.maximum(0.0, self._sb_cul)
                eps = 1e-18 + 1e-6 * np.maximum(self._sb_pu, self._sb_pl)
                nu = np.maximum(eps, self._sb_pu - s_hat)
                nl = np.maximum(eps, self._sb_pl - s_hat)
                Y = ((nl * U + nu * L) / (nu + nl)) * vm
            else:
                self._sb_init = False
                Y = (0.5 * (U + L)) * vm
            out_spec.fill(0)
            out_spec[act] = Y
            y_frame = np.fft.irfft(out_spec, n=self.SB_NFFT).astype(np.float32) * self._sb_win
            outs.append(self._ola_tail + y_frame[: self.SB_HOP])
            self._ola_tail = y_frame[self.SB_HOP :].copy()
        return outs[0] if len(outs) == 1 else np.concatenate(outs)

    def process(self, y48):
        if len(y48) == 0:
            return np.empty(0, dtype=np.float32), -120.0
        outs = []
        pwr_sum = 0.0
        pwr_n = 0
        pos = 0
        while pos < len(y48):
            seg = y48[pos : pos + 512]
            pos += len(seg)
            self._update_afc(seg)
            w = -2.0 * math.pi * self._afc_hz / AUDIO_RATE
            t = np.arange(len(seg), dtype=np.float64)
            nco = np.exp(1j * (self._nco_phase + w * t)).astype(np.complex64)
            self._nco_phase = (self._nco_phase + w * len(seg)) % (2.0 * math.pi)
            yf = self._bb_fir.apply(seg * nco)
            pwr_sum += float(np.sum(np.abs(yf) ** 2))
            pwr_n += len(yf)
            au_seg = self._combine_sidebands(self._phase_align(yf))
            if len(au_seg):
                outs.append(au_seg)
        au = np.empty(0, dtype=np.float32) if not outs else (outs[0] if len(outs) == 1 else np.concatenate(outs))
        return au, float(10.0 * np.log10(pwr_sum / max(pwr_n, 1) + 1e-24))


class Demodulator:
    """Two-stage continuous-state I/Q demodulator emitting 48 kHz mono int16 PCM."""

    def __init__(self, fs, lo_hz, config):
        self.fs = float(fs)
        self.lo_hz = int(lo_hz)
        self.config = config
        self.d1 = max(1, int(self.fs // 240_000))
        self.fs1 = self.fs / self.d1
        self.int_decim2 = round(self.fs1 / AUDIO_RATE) if abs(self.fs1 % AUDIO_RATE) < 1e-3 else 0
        self.block_max = self.d1 * 512

        # Stage-1 Hann-windowed 2*D1 decimation weights.
        if self.d1 > 1:
            w = np.hanning(2 * self.d1).astype(np.float32)
            w /= w.sum()
            self._w0 = w[: self.d1]
            self._w1 = w[self.d1 :]
        else:
            self._w0 = None
            self._w1 = None

        self._iq_rem = np.empty(0, dtype=np.complex64)
        self._dc = iq.DCBlocker(self.fs) if config.dc_remove else None
        self._prev_blk = np.zeros(self.d1, dtype=np.complex64)
        self._cur_phasor = np.complex64(1.0 + 0j)
        self._prev_fm = np.complex64(1.0 + 0j)
        self._ssb_phase = 0.0
        self._am_sync = None
        self._agc_env = 0.05
        self._agc_gain = 1.0
        self._sq_open = False
        self._sq_gain = 0.0
        self._decim2_rem = np.empty(0, dtype=np.float32)
        self._decim2_crem = np.empty(0, dtype=np.complex64)
        self._build_nco()
        self._build_filters()

    def _build_nco(self):
        self.f_off = float(self.config.freq_hz - self.lo_hz)
        self.in_range = abs(self.f_off) <= 0.48 * self.fs
        self._omega = -2.0 * math.pi * self.f_off / self.fs
        self._nco_base = np.exp(
            1j * self._omega * np.arange(self.block_max, dtype=np.float64)
        ).astype(np.complex64)

    def _build_filters(self):
        mode = self.config.mode
        bw = float(self.config.bw_hz)
        self._am_sync = None
        if mode == "wfm":
            self._ch_fir = _FIRState(_fir_lowpass(min(0.5 * bw, 0.45 * self.fs1), self.fs1, 49), np.complex64)
            self._au_fir = _FIRState(_fir_lowpass(15_000.0, self.fs1, 49), np.float32)
            self._deemph = _FIRState(_deemph_fir(self.config.deemph_us, AUDIO_RATE), np.float32)
            self._resamp_f = None if self.int_decim2 else _LinearResampler(self.fs1, AUDIO_RATE, np.float32)
            self._resamp_c = None
        else:
            pre_pad = 3_000.0 if mode == "am" else 1_500.0
            pre_min = 6_000.0 if mode == "am" else 4_500.0
            pre_cut = min(max(0.5 * bw + pre_pad, pre_min), 20_000.0)
            self._ch_fir = _FIRState(_fir_lowpass(pre_cut, self.fs1, 65), np.complex64)
            self._resamp_c = None if self.int_decim2 else _LinearResampler(self.fs1, AUDIO_RATE, np.complex64)
            self._resamp_f = None
            if mode == "nfm":
                self._bb_fir = _FIRState(_fir_lowpass(min(0.5 * bw, 18_000.0), AUDIO_RATE, 65), np.complex64)
                self._voice_fir = _FIRState(_fir_bandpass(300.0, 3_400.0, AUDIO_RATE, 97), np.float32)
            elif mode == "am":
                self._am_sync = _SyncAM(bw)
            else:
                # USB/LSB: shift sideband center to 0 Hz, low-pass by bw/2, shift back.
                self._ssb_shift = 0.5 * bw + 200.0 if mode == "usb" else -(0.5 * bw + 200.0)
                self._bb_fir = _FIRState(_fir_lowpass(0.5 * bw, AUDIO_RATE, 129), np.complex64)
                self._voice_fir = _FIRState(np.array([1.0], dtype=np.float32), np.float32)

    def reconfigure(self, config, lo_hz=None):
        if (config.dc_remove != self.config.dc_remove or config.enabled != self.config.enabled
                or (lo_hz is not None and lo_hz != self.lo_hz)):
            self._dc = iq.DCBlocker(self.fs) if config.dc_remove else None
        need_nco = (config.freq_hz != self.config.freq_hz) or (lo_hz is not None and lo_hz != self.lo_hz)
        need_filt = (
            config.mode != self.config.mode
            or config.bw_hz != self.config.bw_hz
            or config.deemph_us != self.config.deemph_us
            or config.dc_remove != self.config.dc_remove
        )
        if lo_hz is not None:
            self.lo_hz = int(lo_hz)
        self.config = config
        if need_nco:
            self._build_nco()
        if need_filt:
            self._prev_fm = np.complex64(1.0 + 0j)
            self._decim2_rem = np.empty(0, dtype=np.float32)
            self._decim2_crem = np.empty(0, dtype=np.complex64)
            self._build_filters()
        elif need_nco and self._am_sync is not None:
            self._am_sync.reset()

    def _stage1(self, iq_samples):
        if len(self._iq_rem):
            iq_samples = np.concatenate((self._iq_rem, iq_samples))
        n_full = (len(iq_samples) // self.d1) * self.d1
        self._iq_rem = iq_samples[n_full:].copy()
        if n_full == 0:
            return np.empty(0, dtype=np.complex64)

        outs = []
        pos = 0
        while pos < n_full:
            n = min(self.block_max, n_full - pos)
            seg = iq_samples[pos : pos + n]
            pos += n
            mixed = seg * (self._nco_base[:n] * self._cur_phasor)
            self._cur_phasor = np.complex64(self._cur_phasor * np.exp(1j * self._omega * n))
            mag = abs(self._cur_phasor)
            if mag > 0:
                self._cur_phasor = np.complex64(self._cur_phasor / mag)
            if self._w0 is None or self._w1 is None:
                outs.append(mixed)
            else:
                blk = mixed.reshape(-1, self.d1)
                prev = np.vstack((self._prev_blk[None, :], blk[:-1]))
                self._prev_blk = blk[-1].copy()
                outs.append((prev * self._w0[None, :]).sum(axis=1) + (blk * self._w1[None, :]).sum(axis=1))
        return outs[0] if len(outs) == 1 else np.concatenate(outs)

    def _decim2_float(self, x):
        if self.int_decim2:
            if len(self._decim2_rem):
                x = np.concatenate((self._decim2_rem, x))
            n = (len(x) // self.int_decim2) * self.int_decim2
            self._decim2_rem = x[n:].copy()
            return x[:n : self.int_decim2] if n else np.empty(0, dtype=np.float32)
        assert self._resamp_f is not None
        return self._resamp_f.process(x)

    def _decim2_complex(self, x):
        if self.int_decim2:
            if len(self._decim2_crem):
                x = np.concatenate((self._decim2_crem, x))
            n = (len(x) // self.int_decim2) * self.int_decim2
            self._decim2_crem = x[n:].copy()
            return x[:n : self.int_decim2] if n else np.empty(0, dtype=np.complex64)
        assert self._resamp_c is not None
        return self._resamp_c.process(x)

    def _apply_agc(self, audio):
        if len(audio) == 0:
            return audio
        rms = float(np.sqrt(np.mean(audio * audio) + 1e-12))
        alpha = 0.4 if rms > self._agc_env else 0.06
        self._agc_env = (1.0 - alpha) * self._agc_env + alpha * rms
        target_gain = min(80.0, 0.28 / max(self._agc_env, 1e-4))
        ramp = np.linspace(self._agc_gain, target_gain, len(audio), dtype=np.float32)
        self._agc_gain = target_gain
        return audio * ramp

    def _apply_squelch(self, audio, level_db):
        if self.config.squelch_db <= -119.5:
            self._sq_open = True
        elif self._sq_open:
            if level_db < self.config.squelch_db - 2.0:
                self._sq_open = False
        elif level_db >= self.config.squelch_db:
            self._sq_open = True
        target = 1.0 if self._sq_open else 0.0
        if target != self._sq_gain and len(audio):
            n_ramp = min(len(audio), 512)
            ramp = np.linspace(self._sq_gain, target, n_ramp, dtype=np.float32)
            out = audio.copy()
            out[:n_ramp] *= ramp
            if n_ramp < len(audio):
                out[n_ramp:] *= target
            self._sq_gain = target
            return out
        self._sq_gain = target
        return audio if target else np.zeros_like(audio)

    def process(self, iq_samples):
        """Demodulate complex64 I/Q block -> (pcm_int16_bytes, level_dbfs, squelch_open)."""
        if not self.config.enabled or len(iq_samples) == 0:
            return b"", -120.0, False
        if not self.in_range:
            n_au = max(0, int(round(len(iq_samples) * AUDIO_RATE / self.fs)))
            return bytes(n_au * 2), -120.0, False

        # Correct only receiver DC. After mixing, DC can be the wanted AM carrier.
        if self._dc is not None:
            iq_samples = self._dc.complex_float(iq_samples)
        y1 = self._stage1(iq_samples)
        if len(y1) == 0:
            return b"", -120.0, self._sq_open
        y_ch = self._ch_fir.apply(y1)
        if len(y_ch) == 0:
            return b"", -120.0, self._sq_open

        mode = self.config.mode
        if mode == "wfm":
            level_db = float(10.0 * np.log10(float(np.mean(np.abs(y_ch) ** 2)) + 1e-24))
            y_prev = np.concatenate(([self._prev_fm], y_ch[:-1]))
            self._prev_fm = y_ch[-1]
            # Normalize +-75 kHz deviation to ~+-0.75 audio amplitude.
            scale = float(self.fs1 / (2.0 * math.pi * 100_000.0))
            mpx = (np.angle(y_ch * np.conj(y_prev)) * scale).astype(np.float32)
            au_hi = self._au_fir.apply(mpx)
            audio = self._decim2_float(au_hi)
            audio = self._deemph.apply(audio)
        else:
            y48 = self._decim2_complex(y_ch)
            if len(y48) == 0:
                return b"", -120.0, self._sq_open
            if mode == "nfm":
                yf = self._bb_fir.apply(y48)
                level_db = float(10.0 * np.log10(float(np.mean(np.abs(yf) ** 2)) + 1e-24))
                y_prev = np.concatenate(([self._prev_fm], yf[:-1]))
                self._prev_fm = yf[-1]
                scale = float(AUDIO_RATE / (2.0 * math.pi * 6_500.0))
                raw = (np.angle(yf * np.conj(y_prev)) * scale).astype(np.float32)
                audio = self._voice_fir.apply(raw)
            elif mode == "am":
                assert self._am_sync is not None
                raw, level_db = self._am_sync.process(y48)
                audio = self._apply_agc(raw)
            else:
                # USB / LSB complex shift-LPF-shiftback.
                n = len(y48)
                t = np.arange(n, dtype=np.float64)
                w = 2.0 * math.pi * self._ssb_shift / AUDIO_RATE
                lo_dn = np.exp(-1j * (self._ssb_phase + w * t)).astype(np.complex64)
                lo_up = np.conj(lo_dn)
                self._ssb_phase = (self._ssb_phase + w * n) % (2.0 * math.pi)
                yf = self._bb_fir.apply(y48 * lo_dn)
                level_db = float(10.0 * np.log10(float(np.mean(np.abs(yf) ** 2)) + 1e-24))
                audio = self._apply_agc(np.real(yf * lo_up).astype(np.float32))

        if len(audio) == 0:
            return b"", round(level_db, 1), self._sq_open
        audio = self._apply_squelch(audio, level_db)
        pcm = np.rint(np.tanh(audio * 0.9) * 32767.0).clip(-32768, 32767).astype("<i2")
        return pcm.tobytes(), round(level_db, 1), self._sq_open
