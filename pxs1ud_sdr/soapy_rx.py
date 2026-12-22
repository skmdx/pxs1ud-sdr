# SPDX-License-Identifier: Apache-2.0 OR MIT
"""SoapySDR receiver management and live/sweep/entropy acquisition for specan."""
import base64
from collections import deque
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from fractions import Fraction
import math
import threading
import time

import numpy as np

from . import demod, iq, rf, soapy
from .scan import artifacts, entropy, sweep as dual_lo
from .scan.models import Capture
from .spectrum import PeakBinGrid, Spectrum, Stitch, dbfs, if_scale, sweep_fft_grid, welch_stats

_SPEC_KEYS = frozenset({"label", "ppm", "rate", "bandwidth", "freq_min", "freq_max"})
_STREAM_ARG_KEYS = frozenset({"transfer", "bufflen", "buffers", "asyncBuffs"})
_DEFAULT_RATES = (1_000_000.0, 2_000_000.0, 2_400_000.0, 4_000_000.0, 5_000_000.0, 8_000_000.0, 10_000_000.0)


class _Preempted(Exception):
    """Raised internally when a newer session takes over the same SoapySDR receiver."""


def _parse_float(raw, key):
    val = float(raw)
    if not math.isfinite(val):
        raise ValueError(f"invalid {key}: {raw!r}")
    return val


@dataclass(frozen=True)
class SoapySpec:
    device_args: str
    stream_args: str = ""
    label: str | None = None
    ppm: float = 0.0
    rate: float | None = None
    bandwidth: float | None = None
    freq_min: int | None = None
    freq_max: int | None = None

    @classmethod
    def parse(cls, spec: str) -> "SoapySpec":
        kw = soapy.parse_kwargs(spec)
        label = kw.pop("label", None) or None
        ppm = _parse_float(kw.pop("ppm"), "ppm") if "ppm" in kw else 0.0
        if not -1000.0 <= ppm <= 1000.0:
            raise ValueError("ppm must be in [-1000, 1000]")
        rate = _parse_float(kw.pop("rate"), "rate") if "rate" in kw else None
        if rate is not None and rate <= 0:
            raise ValueError("rate must be positive")
        bandwidth = _parse_float(kw.pop("bandwidth"), "bandwidth") if "bandwidth" in kw else None
        if bandwidth is not None and bandwidth < 0:
            raise ValueError("bandwidth must be non-negative")
        freq_min = round(_parse_float(kw.pop("freq_min"), "freq_min")) if "freq_min" in kw else None
        freq_max = round(_parse_float(kw.pop("freq_max"), "freq_max")) if "freq_max" in kw else None
        if freq_min is not None and freq_min <= 0:
            raise ValueError("freq_min must be positive")
        if freq_max is not None and freq_max <= 0:
            raise ValueError("freq_max must be positive")
        if freq_min is not None and freq_max is not None and freq_min >= freq_max:
            raise ValueError("freq_min must be less than freq_max")

        stream_kw = {}
        dev_kw = {}
        for k, v in kw.items():
            if k in _STREAM_ARG_KEYS:
                stream_kw[k] = v
                if k == "transfer":
                    dev_kw[k] = v
            else:
                dev_kw[k] = v
        return cls(
            device_args=soapy.format_kwargs(dev_kw),
            stream_args=soapy.format_kwargs(stream_kw),
            label=label,
            ppm=ppm,
            rate=rate,
            bandwidth=bandwidth,
            freq_min=freq_min,
            freq_max=freq_max,
        )


def _audio_event(pcm, level, opened):
    event = dict(
        event="audio",
        rate=demod.AUDIO_RATE,
        pcm=base64.b64encode(pcm).decode("ascii"),
        level_db=level,
        open=opened,
    )
    pcm.clear()
    return event


def _freq_bounds(info: dict, spec: SoapySpec) -> tuple[int, int]:
    ranges = info.get("freq_ranges") or []
    mins = [r[0] for r in ranges if r and r[0] is not None and r[1] is not None and r[1] > r[0]]
    maxs = [r[1] for r in ranges if r and r[0] is not None and r[1] is not None and r[1] > r[0]]
    lo = max(100_000, round(min(mins))) if mins else 1_000_000
    hi = round(max(maxs)) if maxs else 6_000_000_000
    if spec.freq_min is not None:
        lo = max(lo, spec.freq_min)
    if spec.freq_max is not None:
        hi = min(hi, spec.freq_max)
    if lo >= hi:
        lo, hi = (spec.freq_min or 1_000_000), (spec.freq_max or 6_000_000_000)
    return int(lo), int(hi)


def _sample_rates(info: dict, spec: SoapySpec) -> list[float]:
    rates = sorted({float(r) for r in (info.get("sample_rates") or []) if r and r > 0})
    if not rates:
        ranges = info.get("sample_rate_ranges") or []
        cand = set()
        for r in ranges:
            if len(r) >= 2 and r[0] and r[1] and r[1] >= r[0]:
                lo, hi = float(r[0]), float(r[1])
                cand.add(lo)
                cand.add(hi)
                for std in _DEFAULT_RATES:
                    if lo <= std <= hi:
                        cand.add(std)
        rates = sorted(cand) or [2_048_000.0]
    if spec.rate is not None and all(abs(r - spec.rate) > 1.0 for r in rates):
        rates = sorted([*rates, spec.rate])
    return rates


def _default_rate(rates: list[float], spec: SoapySpec) -> float:
    if spec.rate is not None:
        return spec.rate
    under = [r for r in rates if r <= 8_000_000.0]
    return under[-1] if under else rates[0]


def _pick_auto_bandwidth(fs: float, bandwidths: list[float]) -> float:
    if not bandwidths:
        return 0.0
    below = [b for b in bandwidths if b <= fs * 1.01]
    return max(below) if below else min(bandwidths)


def _bit_depth(native_format: str) -> int:
    if native_format in ("CS8", "CU8"):
        return 8
    if native_format in ("CS16", "CU16"):
        return 16
    if native_format == "CF32":
        return 32
    return 0


def _grid_rate(actual_fs: float, nfft: int, passband_hz: int) -> float:
    """Choose a planning sample rate whose exact FFT bin quantum fits comfortably inside passband_hz."""
    q_hz, _ = rf.grid_quantum(actual_fs, nfft)
    if q_hz <= max(1, passband_hz // 4):
        return actual_fs
    return float(max(1, round(actual_fs / nfft)) * nfft)


class SoapyReceiver:
    """Exclusive-lease SoapySDR receiver supporting live, sweep, clean sweep, and entropy modes."""

    def __init__(self, receiver_id: str, spec: SoapySpec):
        self.id = receiver_id
        self.spec = spec
        self._lock = threading.Lock()
        self._ctl_lock = threading.Lock()
        self._cancel: threading.Event | None = None
        self._cached_info: dict | None = None
        self._last_error: str | None = None

    def _display_label(self, info: dict | None) -> str:
        if self.spec.label:
            return self.spec.label
        if info:
            hw = info.get("hardware_key") or info.get("driver_key")
            if hw:
                return str(hw)
        kw = soapy.parse_kwargs(self.spec.device_args) if self.spec.device_args else {}
        return kw.get("driver") or "SoapySDR"

    def _build_descriptor(self, info: dict | None, *, available: bool, error: str | None = None) -> dict:
        if info is None:
            return dict(
                id=self.id,
                kind="soapy",
                label=self._display_label(None),
                available=available,
                error=error,
                freq_min_hz=self.spec.freq_min or 1_000_000,
                freq_max_hz=self.spec.freq_max or 2_000_000_000,
                sample_rates=[self.spec.rate] if self.spec.rate else [2_048_000.0],
                default_rate=self.spec.rate or 2_048_000.0,
                bandwidths=[],
                default_bandwidth=self.spec.bandwidth or 0.0,
                has_gain_mode=False,
                gain_mode=False,
                gain_range=[0.0, 0.0, 0.0],
                gains=[],
                default_ppm=self.spec.ppm,
                has_dc_offset_mode=False,
                has_iq_balance_mode=False,
                has_freq_correction=False,
                native_format="",
                settings=[],
            )
        lo_hz, hi_hz = _freq_bounds(info, self.spec)
        rates = _sample_rates(info, self.spec)
        bws = sorted({float(b) for b in (info.get("bandwidths") or []) if b and b > 0})
        return dict(
            id=self.id,
            kind="soapy",
            label=self._display_label(info),
            available=available,
            error=error,
            driver=info.get("driver_key", ""),
            hardware=info.get("hardware_key", ""),
            freq_min_hz=lo_hz,
            freq_max_hz=hi_hz,
            sample_rates=rates,
            default_rate=_default_rate(rates, self.spec),
            bandwidths=bws,
            default_bandwidth=self.spec.bandwidth or 0.0,
            has_gain_mode=bool(info.get("has_gain_mode", False)),
            gain_mode=bool(info.get("gain_mode", False)),
            gain_range=info.get("gain_range", [0.0, 0.0, 0.0]),
            gains=info.get("gains", []),
            default_ppm=self.spec.ppm,
            has_dc_offset_mode=bool(info.get("has_dc_offset_mode", False)),
            has_iq_balance_mode=bool(info.get("has_iq_balance_mode", False)),
            has_freq_correction=bool(info.get("has_freq_correction", False)),
            native_format=info.get("native_format", ""),
            settings=info.get("settings", []),
        )

    def describe(self, *, refresh: bool = False) -> dict:
        if not soapy.available():
            return self._build_descriptor(None, available=False, error="SoapySDR bridge not built")
        if self._cached_info is not None and not refresh:
            return self._build_descriptor(self._cached_info, available=True)
        acquired = self._lock.acquire(blocking=False)
        if not acquired:
            return self._build_descriptor(self._cached_info, available=self._cached_info is not None)
        try:
            with soapy.SoapyDevice(self.spec.device_args) as dev:
                info = dev.info()
            self._cached_info = info
            self._last_error = None
            return self._build_descriptor(info, available=True)
        except Exception as exc:
            self._last_error = str(exc)
            return self._build_descriptor(self._cached_info, available=False, error=str(exc))
        finally:
            self._lock.release()

    @contextmanager
    def _lease(self):
        my_cancel = threading.Event()
        with self._ctl_lock:
            if self._cancel is not None:
                self._cancel.set()
            self._cancel = my_cancel
        self._lock.acquire()
        try:
            if my_cancel.is_set():
                raise _Preempted()
            yield my_cancel
        finally:
            with self._ctl_lock:
                if self._cancel is my_cancel:
                    self._cancel = None
            self._lock.release()

    def _apply_config(self, dev: soapy.SoapyDevice, info: dict, options: dict):
        # 1. Optional device settings (flavour, format, transfer, biastee, etc.)
        known_settings = {s["key"] for s in (info.get("settings") or [])}
        raw_settings = options.get("settings")
        if isinstance(raw_settings, dict):
            for key, value in raw_settings.items():
                if key in known_settings and value is not None:
                    dev.write_setting(str(key), str(value))

        # 2. Sample rate
        rates = _sample_rates(info, self.spec)
        req_rate = options.get("sample_rate")
        rate = float(req_rate) if req_rate is not None else _default_rate(rates, self.spec)
        if not math.isfinite(rate) or rate <= 0:
            raise ValueError("invalid sample_rate")
        dev.set_sample_rate(rate)
        actual_fs = dev.get_sample_rate() or rate

        # 3. Analog bandwidth (0 = auto match to sample rate)
        bws = sorted({float(b) for b in (info.get("bandwidths") or []) if b and b > 0})
        req_bw = options.get("bandwidth")
        bw = float(req_bw) if req_bw is not None else (self.spec.bandwidth or 0.0)
        if not math.isfinite(bw) or bw < 0:
            raise ValueError("invalid bandwidth")
        if bw == 0.0 and bws:
            bw = _pick_auto_bandwidth(actual_fs, bws)
        if bw > 0.0 and bws:
            dev.set_bandwidth(bw)
            actual_bw = dev.get_bandwidth() or bw
        else:
            actual_bw = bw

        # 4. Gain mode and per-stage / overall gain
        has_gm = bool(info.get("has_gain_mode", False))
        gain_mode = bool(options.get("gain_mode", info.get("gain_mode", False))) if has_gm else False
        if has_gm:
            dev.set_gain_mode(gain_mode)
        if not gain_mode:
            raw_gains = options.get("gains")
            known_gains = {g["name"] for g in (info.get("gains") or [])}
            if isinstance(raw_gains, dict) and raw_gains:
                for name, val in raw_gains.items():
                    if name in known_gains and val is not None:
                        dev.set_gain(float(val), name)
            elif options.get("gain") is not None:
                dev.set_gain(float(options["gain"]))

        # 5. PPM correction (hardware if supported, else LO offset)
        ppm = float(options.get("ppm", self.spec.ppm))
        if not math.isfinite(ppm) or not -1000.0 <= ppm <= 1000.0:
            raise ValueError("invalid ppm")
        if info.get("has_freq_correction"):
            dev.set_freq_correction(ppm)
            tune = lambda hz: float(hz)
        else:
            tune = lambda hz: float(round(hz * (1.0 + ppm / 1_000_000.0)))

        return actual_fs, actual_bw, tune

    def _read_chunk(self, dev: soapy.SoapyDevice, buf: np.ndarray, cancel: threading.Event) -> np.ndarray:
        idle_since = None
        while True:
            if cancel.is_set():
                raise _Preempted()
            n, overflow = dev.read_cf32(buf, timeout_us=50_000)
            if n > 0:
                return buf[:n]
            if overflow:
                continue
            now = time.monotonic()
            if idle_since is None:
                idle_since = now
            elif now - idle_since > 5.0:
                raise TimeoutError("SoapySDR stream timed out waiting for samples")

    def _collect(self, dev: soapy.SoapyDevice, count: int, buf: np.ndarray, cancel: threading.Event) -> np.ndarray:
        out = np.empty(count, dtype=np.complex64)
        filled = 0
        while filled < count:
            chunk = self._read_chunk(dev, buf, cancel)
            take = min(len(chunk), count - filled)
            out[filled : filled + take] = chunk[:take]
            filled += take
        return out

    def _discard(self, dev: soapy.SoapyDevice, count: int, buf: np.ndarray, cancel: threading.Event):
        dropped = 0
        while dropped < count:
            chunk = self._read_chunk(dev, buf, cancel)
            dropped += len(chunk)

    def measure(self, options: dict, *, sessions: dict, sessions_lock: threading.Lock, demod_session_cls):
        if not soapy.available():
            raise RuntimeError("SoapySDR client library is not available")
        op = options.get("op")
        if op not in ("stream", "sweep", "entropy"):
            raise ValueError(f"unsupported op: {op!r}")
        for key in ("iq_balance", "spur_filter"):
            enabled = options.get(key, False)
            if type(enabled) is not bool or (enabled and op != "stream"):
                raise ValueError(f"{key} must be a boolean enabled only for live streaming")

        try:
            with self._lease() as cancel, soapy.SoapyDevice(self.spec.device_args) as dev:
                info = dev.info()
                self._cached_info = info
                self._last_error = None
                freq_range = _freq_bounds(info, self.spec)
                if op == "stream":
                    yield from self._stream_live(
                        dev, info, freq_range, options, cancel,
                        sessions=sessions, sessions_lock=sessions_lock, demod_session_cls=demod_session_cls,
                    )
                elif op == "entropy":
                    yield from self._entropy_sweep(dev, info, freq_range, options, cancel)
                elif options.get("clean"):
                    yield from self._clean_sweep(dev, info, freq_range, options, cancel)
                else:
                    yield from self._raw_sweep(dev, info, freq_range, options, cancel)
        except _Preempted:
            yield dict(event="error", cause="preempted", reason="receiver taken over by a newer connection")

    def _stream_live(self, dev, info, freq_range, options, cancel, *, sessions, sessions_lock, demod_session_cls):
        hz = options.get("hz")
        if type(hz) is not int or not freq_range[0] <= hz <= freq_range[1]:
            raise ValueError(f"frequency outside {freq_range[0]/1e6:.3f}–{freq_range[1]/1e6:.3f} MHz")
        n = options.get("fft", 4096)
        avg = options.get("average", 4)
        if n not in (1024, 2048, 4096, 8192, 16384) or type(avg) is not int or not 1 <= avg <= 64:
            raise ValueError("invalid FFT size or averaging")

        session_id = options.get("session")
        if session_id is not None and (not isinstance(session_id, str) or not 1 <= len(session_id) <= 64):
            raise ValueError("invalid session id")
        demod_cfg = (
            demod.DemodConfig.parse(options["demod"], freq_range=freq_range)
            if ("demod" in options and options["demod"] is not None)
            else demod.DemodConfig(enabled=False)
        )
        demod_ctrl = demod_session_cls(demod_cfg)
        if session_id:
            with sessions_lock:
                sessions[session_id] = (demod_ctrl, freq_range)

        clean_live = bool(options.get("clean", False))
        try:
            fs, bw, tune = self._apply_config(dev, info, options)
            tuned_hz = round(tune(hz))
            dev.set_frequency(tuned_hz)
            dev.start_stream(self.spec.stream_args)
            try:
                periodogram = Spectrum(n, fs, None, False)
                balance = iq.IQBalancer(fs) if options.get("iq_balance") else None
                cfg, seen_ver = demod_ctrl.snapshot()
                demodder = demod.Demodulator(fs, hz, cfg)
                powers = deque(maxlen=avg)
                cv_ring = deque(maxlen=max(avg, 8))
                buf_iq = bytearray()
                pcm_buf = bytearray()
                last = 0.0
                last_level = -120.0
                last_open = False

                chunk_elems = max(4096, min(32768, max(dev.mtu(), int(fs * 0.02))))
                read_buf = np.empty(chunk_elems, dtype=np.complex64)
                native_fmt = info.get("native_format", "")
                bits = _bit_depth(native_fmt)
                yield dict(
                    event="start",
                    receiver=self.id,
                    hz=hz,
                    tuned_hz=tuned_hz,
                    profile=self._display_label(info),
                    span_hz=fs,
                    bandwidth_hz=bw,
                    rate_num=int(round(fs)),
                    rate_den=1,
                    bit_depth=bits,
                    native_format=native_fmt,
                    up=1,
                    down=1,
                )

                while True:
                    samples = self._read_chunk(dev, read_buf, cancel)
                    cfg, ver = demod_ctrl.snapshot()
                    if ver != seen_ver:
                        demodder.reconfigure(cfg, lo_hz=hz)
                        seen_ver = ver
                        pcm_buf.clear()
                    audio_demod = demodder if cfg.enabled else None
                    spectrum_due = time.monotonic() - last >= 0.09
                    if not (spectrum_due or audio_demod or balance):
                        continue
                    if balance is not None:
                        balance.complex_float(samples, inplace=True)
                    if audio_demod is not None:
                        pcm, last_level, last_open = audio_demod.process(samples)
                        pcm_buf.extend(pcm)
                        if len(pcm_buf) >= 4096:
                            yield _audio_event(pcm_buf, last_level, last_open)
                    if not spectrum_due:
                        continue
                    if buf_iq or len(samples) < n:
                        buf_iq.extend(memoryview(samples).cast("B"))
                        if len(buf_iq) < n * 8:
                            continue
                        pwr = periodogram.power(np.frombuffer(buf_iq, np.complex64))
                        buf_iq.clear()
                    else:
                        pwr = periodogram.power(samples)
                    powers.append(pwr)
                    cv_ring.append(pwr)
                    mean_p = np.mean(powers, axis=0)
                    if clean_live:
                        t_cv = (
                            np.std(cv_ring, axis=0) / np.maximum(np.mean(cv_ring, axis=0), 1e-30)
                            if len(cv_ring) >= 3
                            else np.ones(n, dtype=np.float64)
                        )
                        db_out = dual_lo.clean_live_psd(mean_p, t_cv, hz + periodogram.freq)
                    else:
                        db_out = dbfs(mean_p)
                    yield dict(
                        event="spectrum",
                        lo=hz + periodogram.freq[0],
                        df=fs / n,
                        db=np.round(db_out, 2).tolist(),
                    )
                    last = time.monotonic()
            finally:
                dev.stop_stream()
        finally:
            if session_id:
                with sessions_lock:
                    entry = sessions.get(session_id)
                    if entry is not None and entry[0] is demod_ctrl:
                        sessions.pop(session_id, None)

    def _raw_sweep(self, dev, info, freq_range, options, cancel):
        start_hz = options.get("start_hz")
        stop_hz = options.get("stop_hz")
        step_hz = options.get("step_hz")
        if type(start_hz) is not int or type(stop_hz) is not int or type(step_hz) is not int:
            raise ValueError("expected integer start_hz, stop_hz, and step_hz")
        if not (freq_range[0] <= start_hz < stop_hz <= freq_range[1]) or step_hz <= 0 or (stop_hz - start_hz) // step_hz > 16384:
            raise ValueError("invalid sweep range or step")
        n = options.get("fft", 4096)
        if n not in (1024, 2048, 4096, 8192, 16384):
            raise ValueError("invalid FFT size")
        dwell_s = float(options.get("dwell_s", 0.02))
        if not 0.002 <= dwell_s <= 2.0:
            raise ValueError("invalid dwell_s")

        fs, bw, tune = self._apply_config(dev, info, options)
        centers = list(range(start_hz, stop_hz + 1, step_hz))
        if (stop_hz - start_hz) % step_hz:
            centers.append(stop_hz)

        stitch = Stitch(start_hz, stop_hz, min(2048, max(2, int((stop_hz - start_hz) * n / fs))))
        periodogram = Spectrum(n, fs, None, False)
        dwell_samples = max(n, int(fs * dwell_s))

        dev.set_frequency(round(tune(centers[0])))
        dev.start_stream(self.spec.stream_args)
        try:
            chunk_elems = max(4096, min(32768, dev.mtu()))
            read_buf = np.empty(chunk_elems, dtype=np.complex64)
            settle_samples = max(chunk_elems * 2, int(fs * 0.025))
            yield dict(event="gaps", ranges=[])
            label = self._display_label(info)
            for hz in centers:
                dev.set_frequency(round(tune(hz)))
                yield dict(event="start", receiver=self.id, hz=hz, profile=label, span_hz=fs, bandwidth_hz=bw)
                self._discard(dev, settle_samples, read_buf, cancel)
                z = self._collect(dev, dwell_samples, read_buf, cancel)
                power = periodogram.power(z)
                stitch.add(hz, periodogram.freq, power, fs)
                yield dict(
                    event="spectrum",
                    lo=(stitch.edges[0] + stitch.edges[1]) / 2,
                    df=stitch.edges[1] - stitch.edges[0],
                    db=stitch.levels(),
                    hz=hz,
                )
                yield dict(event="terminal", hz=hz)
            yield dict(event="end")
        finally:
            dev.stop_stream()

    def _clean_sweep(self, dev, info, freq_range, options, cancel):
        start_hz = options.get("start_hz")
        stop_hz = options.get("stop_hz")
        if type(start_hz) is not int or type(stop_hz) is not int:
            raise ValueError("expected integer start_hz and stop_hz")
        if not (freq_range[0] <= start_hz < stop_hz <= freq_range[1]):
            raise ValueError("invalid clean sweep frequency range")
        raw_nfft = options.get("fft", 8192)
        nfft = raw_nfft if raw_nfft in (4096, 8192, 16384) else 8192
        threshold_db = float(options.get("threshold_db", 6.0))
        keep_cw = bool(options.get("keep_cw", False))
        dwell_s = float(options.get("dwell_s", 0.025))
        if not 0.005 <= dwell_s <= 2.0:
            raise ValueError("invalid dwell_s")

        fs, bw, tune = self._apply_config(dev, info, options)
        pb = int(min(0.40 * fs, 0.45 * bw) if bw > 0 else 0.38 * fs)
        grid_fs = _grid_rate(fs, nfft, pb)
        centers = rf.plan_centers(start_hz, stop_hz, grid_fs, nfft, pb, freq_range=freq_range)
        offsets, win, nom_scale = if_scale(nfft, grid_fs, None, correct=False)
        actual_scale, bin_map = sweep_fft_grid(nfft, None, grid_fs, fs, nom_scale)
        dwell_samples = max(2 * nfft, int(fs * dwell_s))

        bins = min(2048, max(64, int((stop_hz - start_hz) // 1_500)))
        preview = Stitch(start_hz, stop_hz, bins)
        yield dict(event="gaps", ranges=[])

        caps = []
        dev.set_frequency(round(tune(centers[0])))
        dev.start_stream(self.spec.stream_args)
        try:
            chunk_elems = max(4096, min(32768, dev.mtu()))
            read_buf = np.empty(chunk_elems, dtype=np.complex64)
            settle_samples = max(chunk_elems * 2, int(fs * 0.025))
            label = self._display_label(info)
            for hz in centers:
                dev.set_frequency(round(tune(hz)))
                yield dict(event="start", receiver=self.id, hz=hz, profile=label, span_hz=fs, clean=True)
                self._discard(dev, settle_samples, read_buf, cancel)
                z = self._collect(dev, dwell_samples, read_buf, cancel)
                psd, t_cv = welch_stats(z, nfft, win, actual_scale)
                psd, t_cv = psd[bin_map], t_cv[bin_map]
                cap = Capture(lo_hz=hz, psd=psd, t_cv=t_cv)
                caps.append(cap)
                preview.add(hz, offsets, psd, grid_fs)
                yield dict(
                    event="spectrum",
                    lo=(preview.edges[0] + preview.edges[1]) / 2,
                    df=preview.edges[1] - preview.edges[0],
                    db=preview.levels(),
                    hz=hz,
                    provisional=True,
                )
                yield dict(event="terminal", hz=hz)
        finally:
            dev.stop_stream()

        all_dets = []
        all_rej = []
        final_grid = PeakBinGrid(start_hz, stop_hz, bins)
        if caps:
            grid = dual_lo.analyze_grid(
                caps,
                start_hz,
                stop_hz,
                grid_fs,
                nfft,
                pb,
                threshold_db=threshold_db,
                keep_cw=keep_cw,
                bank_rate_hz=0.0,
            )
            all_dets, cross_harm = artifacts.filter_rf_harmonics(grid.detections)
            all_rej = [*grid.rejected, *cross_harm]
            cleaned = (
                artifacts.suppress_rejected_bins(grid.freqs, grid.clean_dbfs, grid.floor_dbfs, cross_harm)
                if cross_harm
                else grid.clean_dbfs
            )
            final_grid.add_db(grid.freqs, cleaned)

        yield dict(event="spectrum", lo=final_grid.lo, df=final_grid.df, db=final_grid.levels(), clean=True)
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

    def _entropy_sweep(self, dev, info, freq_range, options, cancel):
        start_hz = options.get("start_hz")
        stop_hz = options.get("stop_hz")
        if type(start_hz) is not int or type(stop_hz) is not int:
            raise ValueError("expected integer start_hz and stop_hz")
        if not (freq_range[0] <= start_hz < stop_hz <= freq_range[1]):
            raise ValueError("invalid entropy scan frequency range")
        raw_nfft = options.get("fft", 8192)
        nfft = raw_nfft if raw_nfft in (4096, 8192, 16384) else 8192
        dwell_s = float(options.get("dwell_s", 3.0))
        if not 0.1 <= dwell_s <= 15.0:
            raise ValueError("invalid dwell_s (expected 0.1..15.0)")
        z_threshold = float(options.get("z_threshold", 5.0))
        if not 2.0 <= z_threshold <= 50.0:
            raise ValueError("invalid z_threshold (expected 2.0..50.0)")
        include_single_lo = bool(options.get("include_single_lo", True))

        fs, bw, tune = self._apply_config(dev, info, options)
        pb = int(min(0.40 * fs, 0.45 * bw) if bw > 0 else 0.38 * fs)
        grid_fs = _grid_rate(fs, nfft, pb)
        centers = rf.plan_centers(start_hz, stop_hz, grid_fs, nfft, pb, freq_range=freq_range)
        offsets, win, nom_scale = if_scale(nfft, grid_fs, None, correct=False)
        actual_scale, bin_map = sweep_fft_grid(nfft, None, grid_fs, fs, nom_scale)
        usable = (np.abs(offsets) >= rf.DC_MASK_HZ) & (np.abs(offsets) <= pb)

        bins = min(2048, max(64, int((stop_hz - start_hz) // 1_500)))
        preview = PeakBinGrid(start_hz, stop_hz, bins)
        yield dict(event="gaps", ranges=[])

        total_steps = len(centers)
        caps = []
        target_slices = max(16, min(200, int(round(dwell_s / 0.03))))
        slice_samples = max(nfft, int(fs * dwell_s / target_slices))
        slice_samples = (slice_samples // nfft) * nfft

        dev.set_frequency(round(tune(centers[0])))
        dev.start_stream(self.spec.stream_args)
        try:
            chunk_elems = max(4096, min(32768, dev.mtu()))
            read_buf = np.empty(chunk_elems, dtype=np.complex64)
            settle_samples = max(chunk_elems * 2, int(fs * 0.025))
            label = self._display_label(info)
            for idx, hz in enumerate(centers, 1):
                dev.set_frequency(round(tune(hz)))
                yield dict(
                    event="start",
                    receiver=self.id,
                    hz=hz,
                    profile=label,
                    span_hz=fs,
                    step=idx,
                    steps=total_steps,
                    dwell_s=dwell_s,
                    entropy=True,
                )
                self._discard(dev, settle_samples, read_buf, cancel)
                slices_pwr = []
                t0 = time.monotonic()
                last_prog = t0
                while len(slices_pwr) < target_slices:
                    z = self._collect(dev, slice_samples, read_buf, cancel)
                    blocks = z.reshape(-1, nfft)
                    centered = (blocks - blocks.mean(axis=1, keepdims=True)) * win[None, :]
                    pwr = np.fft.fftshift(np.mean(np.abs(np.fft.fft(centered, axis=1)) ** 2, axis=0)) * actual_scale
                    slices_pwr.append(pwr[bin_map])
                    now = time.monotonic()
                    if now - last_prog >= 0.4:
                        yield dict(
                            event="progress",
                            hz=hz,
                            step=idx,
                            steps=total_steps,
                            elapsed_s=round(now - t0, 1),
                            dwell_s=dwell_s,
                            entropy=True,
                        )
                        last_prog = now
                dt_slice = slice_samples / fs
                cap = entropy.compute_entropy_capture(hz, np.asarray(slices_pwr), grid_fs, pb, dt_slice)
                caps.append(cap)
                preview.add_db(cap.lo_hz + offsets[usable], np.maximum(cap.z_t[usable], 0.0))
                yield dict(event="terminal", hz=hz, step=idx, steps=total_steps)
                yield dict(
                    event="spectrum",
                    lo=preview.lo,
                    df=preview.df,
                    db=preview.levels(),
                    hz=hz,
                    provisional=True,
                    entropy=True,
                    unit="sigma",
                    z_threshold=z_threshold,
                )
        finally:
            dev.stop_stream()

        all_dets = []
        all_rej = []
        final_grid = PeakBinGrid(start_hz, stop_hz, bins)
        if caps:
            grid = entropy.analyze_entropy_grid(
                caps,
                start_hz,
                stop_hz,
                grid_fs,
                nfft,
                pb,
                z_threshold=z_threshold,
                include_single_lo=include_single_lo,
            )
            all_dets, post_rej = artifacts.filter_entropy_artifacts(grid.detections, sysclk_hzs=(), pll1_hz=0.0)
            all_rej = [*grid.rejected, *post_rej]
            cleaned_zt = (
                artifacts.suppress_entropy_rejected_bins(grid.freqs, grid.clean_zt, post_rej)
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


def build_soapy_receivers(specs: list[str], *, skip_pxs1ud_in_auto: bool = False) -> list[SoapyReceiver]:
    """Expand --soapy specs (including 'auto') into SoapyReceiver instances."""
    receivers: list[SoapyReceiver] = []
    idx = 0
    for raw in specs:
        s = raw.strip()
        if s.lower() == "auto":
            if not soapy.available():
                continue
            for dev_kw in soapy.enumerate_devices():
                if skip_pxs1ud_in_auto and dev_kw.get("driver") == "pxs1ud":
                    continue
                label = dev_kw.get("label") or dev_kw.get("driver") or f"SoapySDR {idx}"
                keep = {k: v for k, v in dev_kw.items() if k in ("driver", "index", "serial", "endpoint")}
                spec = SoapySpec(device_args=soapy.format_kwargs(keep), label=label)
                receivers.append(SoapyReceiver(f"soapy:{idx}", spec))
                idx += 1
        else:
            spec = SoapySpec.parse(s)
            receivers.append(SoapyReceiver(f"soapy:{idx}", spec))
            idx += 1
    return receivers
