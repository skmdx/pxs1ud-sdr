# SPDX-License-Identifier: Apache-2.0 OR MIT
"""Serve the local PX-S1UD spectrum analyzer with clean Dual-LO sweep and live audio demodulation."""

import argparse
import base64
from collections import deque
from contextlib import ExitStack, closing, contextmanager, suppress
from dataclasses import asdict
from fractions import Fraction
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import queue
import socket
import threading
import time

import numpy as np
from . import data_path, demod, iq, rates, rf, soapy_rx, wire
from .profiles import SCAN_PROFILES
from .receiver import ReceiverSession
from .scan import artifacts, entropy, sweep as dual_lo
from .scan.plan import plan_segments
from .spectrum import PeakBinGrid, Spectrum, Stitch, dbfs, if_scale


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
    if profile not in ("auto", *SCAN_PROFILES):
        profile = "auto"
    raw_nfft = options.get("fft", 8192)
    nfft = raw_nfft if raw_nfft in (4096, 8192, 16384) else 8192
    threshold_db = float(options.get("threshold_db", 6.0))
    keep_cw = bool(options.get("keep_cw", False))
    dwell_s = float(options.get("dwell_s", 0.025))
    if not 0.005 <= dwell_s <= 2.0:
        raise ValueError("invalid dwell_s")

    segments = plan_segments(start_hz, stop_hz, profile, nfft)

    bins = min(2048, max(64, int((stop_hz - start_hz) // 1_500)))
    preview = Stitch(start_hz, stop_hz, bins)
    yield dict(event="gaps", ranges=[])

    seg_results = []
    all_dets = []
    all_rej = []
    for segment in segments:
        seg_lo, seg_hi, seg_prof, fs, pb, centers = segment
        p = iq.PROFILES[seg_prof]
        banks = segment.bank_count(nfft, dwell_s)
        offsets, win, scale = if_scale(nfft, fs, seg_prof, lpf)
        caps = []
        steps = dual_lo.iter_centers(endpoint, centers, seg_prof, banks, nfft, win, scale,
                                     pga, lna, mixer, lpf, fast_tune)
        with closing(steps):
            for item in steps:
                if isinstance(item, dict):
                    if item["event"] == "start":
                        yield dict(item, span_hz=wire.sample_rate(item), clean=True)
                    else:
                        yield item
                elif item is not None:
                    caps.append(item)
                    preview.add(item.lo_hz, offsets, item.psd, fs)
                    yield dict(event="spectrum", lo=(preview.edges[0] + preview.edges[1]) / 2,
                               df=preview.edges[1] - preview.edges[0], db=preview.levels(),
                               hz=item.lo_hz, provisional=True)

        if caps:
            grid = dual_lo.analyze_grid(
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
    all_dets, cross_harm = artifacts.filter_rf_harmonics(all_dets)
    all_rej.extend(cross_harm)

    final_grid = PeakBinGrid(start_hz, stop_hz, bins)
    for grid in seg_results:
        cleaned = (
            artifacts.suppress_rejected_bins(grid.freqs, grid.clean_dbfs, grid.floor_dbfs, cross_harm)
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
    if profile not in ("auto", *SCAN_PROFILES):
        profile = "auto"
    raw_nfft = options.get("fft", 8192)
    nfft = raw_nfft if raw_nfft in (4096, 8192, 16384) else 8192
    dwell_s = float(options.get("dwell_s", 3.0))
    if not 0.1 <= dwell_s <= 15.0:
        raise ValueError("invalid dwell_s (expected 0.1..15.0)")
    z_threshold = float(options.get("z_threshold", 5.0))
    if not 2.0 <= z_threshold <= 50.0:
        raise ValueError("invalid z_threshold (expected 2.0..50.0)")
    include_single_lo = bool(options.get("include_single_lo", True))

    planned = plan_segments(start_hz, stop_hz, profile, nfft, entropy=True)
    total_steps = sum(len(segment.centers) for segment in planned)

    bins = min(2048, max(64, int((stop_hz - start_hz) // 1_500)))
    preview = PeakBinGrid(start_hz, stop_hz, bins)
    yield dict(event="gaps", ranges=[])

    seg_grids = []
    all_dets = []
    all_rej = []
    used_profiles = []
    done_steps = 0
    session = ReceiverSession(endpoint)
    try:
        for seg_lo, seg_hi, seg_prof, fs, pb, centers in planned:
            offsets, win, scale = if_scale(nfft, fs, seg_prof, lpf)
            usable = (np.abs(offsets) >= rf.DC_MASK_HZ) & (np.abs(offsets) <= pb)
            caps = []
            for ev in entropy.iter_entropy_centers(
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
                grid = entropy.analyze_entropy_grid(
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
    all_dets, post_rej = artifacts.filter_entropy_artifacts(
        all_dets,
        sysclk_hzs=sysclk_hzs,
        pll1_hz=pll1_hz,
    )
    all_rej.extend(post_rej)

    final_grid = PeakBinGrid(start_hz, stop_hz, bins)
    for grid in seg_grids:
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


def _probe_best_lo(sock, reader, base_wire_opts, plan, target_hz, span_hz, mode, hysteresis_db=2.5):
    """Run short fixed-gain BQR1 probes on the open socket and return (best_hz, preempted_msg)."""
    cands = rf._probe_lo_candidates(target_hz, plan.start, plan.profile, span_hz, mode=mode)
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
        inband_db, rms_db = rf._score_lo_capture(z, fs_c, cand_hz, target_hz, plan.profile, mode, plan.lpf)
        coll_pen = 6.0 if (p.uses_tuned_clock and rf._sel8_harmonic_collision(cand_hz)) else 0.0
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


def _resolve_measure_plan(options: dict):
    """Parse stream/sweep options, switching sel=8 profiles to raw14 in stock k*90 MHz clock-shift bands."""
    ratio = Fraction(1)
    subspan = options.get("subspan", 0)
    if subspan:
        if type(subspan) is not int or subspan not in rates.RATES or options.get("op") != "stream":
            raise ValueError("invalid live subspan")
        profile, factor = rates.RATES[subspan]
        if factor == 1:
            raise ValueError("choose a native profile for the full span")
        ratio = Fraction(1, factor)
        options = dict(options, profile=profile)
    plan = wire.Plan.parse(options)
    n = options.get("fft", 4096)
    avg = options.get("average", 4)
    if n not in (1024, 2048, 4096, 8192, 16384) or type(avg) is not int or not 1 <= avg <= 64:
        raise ValueError("invalid FFT size or averaging")

    # Avoid the stock clock shift without changing an explicitly selected FIR span.
    tuned_lo = wire.corrected(plan.start, plan.ppm)
    tuned_hi = wire.corrected(plan.stop, plan.ppm)
    hits_shift = iq.PROFILES[plan.profile].uses_tuned_clock and rf.in_sel8_shift(tuned_lo, tuned_hi)
    if hits_shift:
        if subspan:
            source = rates.resampling_source(subspan, ("raw14", "full2p4"))
            if source is None:
                raise ValueError("cannot produce the selected span in a clock-shift band")
            profile, ratio = source
        else:
            profile = "raw14"
        options = dict(options, profile=profile)
        if plan.op == "sweep":
            min_banks = math.ceil(n / iq.PROFILES[profile].bank_samples)
            options["banks"] = max(plan.banks, min_banks)
        plan = wire.Plan.parse(options)
    if plan.lpf == 0:
        eff_fs = float(iq.PROFILES[plan.profile].rate * ratio)
        auto_lpf = _auto_narrow_lpf(plan.profile, eff_fs, subspan)
        if auto_lpf:
            options = dict(options, lpf=auto_lpf)
            plan = wire.Plan.parse(options)
    return options, plan, ratio, n, avg


@contextmanager
def _live_records(sock, reader):
    # 128 full12 frames absorb ~116 ms of DSP or HTTP latency without losing I/Q.
    # One producer, one consumer. A slot is returned on each get, so the
    # fast SimpleQueue path stays bounded even if the HTTP client blocks.
    slots = queue.SimpleQueue()
    records = queue.SimpleQueue()
    for _ in range(128):
        slots.put(None)
    stopped = threading.Event()

    def read():
        try:
            while not stopped.is_set():
                msg = wire.record(reader)
                slots.get()
                records.put(msg)
                if msg["event"] in ("end", "error"):
                    return
        except Exception as exc:
            records.put(exc)

    def receive():
        while True:
            item = records.get()
            slots.put(None)
            if isinstance(item, Exception):
                raise item
            yield item

    worker = threading.Thread(target=read)
    worker.start()
    try:
        yield receive()
    finally:
        stopped.set()
        # Release the producer whether it is waiting for input or a slot.
        with suppress(OSError):
            sock.shutdown(socket.SHUT_RD)
        slots.put(None)
        worker.join()


def _audio_event(pcm, level, opened):
    event = dict(event="audio", rate=demod.AUDIO_RATE, pcm=base64.b64encode(pcm).decode("ascii"),
                 level_db=level, open=opened)
    pcm.clear()
    return event


def measure(endpoint, options):
    for key in ("iq_balance", "spur_filter"):
        enabled = options.get(key, False)
        if type(enabled) is not bool or (enabled and options.get("op") != "stream"):
            raise ValueError(f"{key} must be a boolean enabled only for live streaming")
    if options.get("op") == "entropy":
        yield from _entropy_sweep(endpoint, options)
        return
    if options.get("op") == "sweep" and options.get("clean"):
        yield from _clean_sweep(endpoint, options)
        return

    original = options
    options, plan, ratio, n, avg = _resolve_measure_plan(original)
    span = original.get("subspan")
    requested = rates.RATES[span][0] if span else original.get("profile", "raw12")
    clean_live = bool(options.get("clean", False))
    p = iq.PROFILES[plan.profile]
    fs = float(p.rate * ratio)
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
            _SESSIONS[session_id] = (demod_ctrl, (wire.FREQ_MIN, wire.FREQ_MAX))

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
            converter = iq.IQDecimator(ratio.denominator, up=ratio.numerator)
            balance = spur = None
            hz, fmt = plan.start, p.wire_format
            demodder = None
            seen_ver = -1
            last_level = -120.0
            last_open = False
            stream_started_at = None
            saw_data = False
            retry_reason = None
            device_stopped = False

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
                            if e == "terminal" and pcm_buf:
                                yield _audio_event(pcm_buf, last_level, last_open)
                            if e == "start":
                                hz = msg["hz"]
                                fmt = msg["format"]
                                native = wire.sample_rate(msg)
                                fs = native * float(ratio)
                                if options.get("spur_filter"):
                                    spur = iq.SpurFilter(p, native, msg.get("tuned_hz", hz))
                                if options.get("iq_balance"):
                                    balance = iq.IQBalancer(fs)
                                periodogram = Spectrum(n, fs, plan.profile, options.get("if_correction", False) or clean_live, plan.lpf)
                                powers.clear()
                                cv_ring.clear()
                                buf.clear()
                                pcm_buf.clear()
                                stream_started_at = time.monotonic()
                                if demod_ctrl is not None:
                                    cfg, seen_ver = demod_ctrl.snapshot()
                                    demodder = demod.Demodulator(fs, hz, cfg)
                                yield dict(msg, span_hz=fs, requested_profile=requested,
                                           payload_bytes_per_second=wire.payload_rate(msg),
                                           bit_depth=p.bit_depth, up=ratio.numerator, down=ratio.denominator)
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
                                audio_demod = None
                                if demod_ctrl is not None and demodder is not None:
                                    cfg, ver = demod_ctrl.snapshot()
                                    if ver != seen_ver:
                                        demodder.reconfigure(cfg, lo_hz=hz)
                                        seen_ver = ver
                                        pcm_buf.clear()
                                    if cfg.enabled:
                                        audio_demod = demodder
                                # Adapt on every sample, even between spectrum updates with audio off.
                                spectrum_due = sweep or time.monotonic() - last >= 0.09
                                if not (spectrum_due or audio_demod or balance or spur or ratio != 1):
                                    continue
                                samples = converter.complex_float_array(msg["data"], fmt, spur=spur)
                                if balance is not None:
                                    balance.complex_float(samples, inplace=True)
                                if audio_demod is not None:
                                    pcm, last_level, last_open = audio_demod.process(samples)
                                    pcm_buf.extend(pcm)
                                    if len(pcm_buf) >= 4096:
                                        yield _audio_event(pcm_buf, last_level, last_open)
                                if not spectrum_due:
                                    continue
                                if sweep or buf or len(samples) < n:
                                    buf.extend(memoryview(samples).cast("B"))
                                    if sweep or len(buf) < n * 8:
                                        continue
                                    pwr = periodogram.power(np.frombuffer(buf, np.complex64))
                                    buf.clear()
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
                                    device_stopped = True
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
            # The server has already restored the receiver on a device stop.
            # Back off on connection failures and repeated device stops.
            if not device_stopped or consec_recoveries > 1:
                time.sleep(0.25)
    finally:
        if session_id:
            with _SESSIONS_LOCK:
                entry = _SESSIONS.get(session_id)
                if entry is not None and entry[0] is demod_ctrl:
                    _SESSIONS.pop(session_id, None)


def handler(endpoint=None, *, soapy_receivers=()):
    root = data_path("web")
    receivers = {}
    if endpoint:
        receivers["native"] = ("native", endpoint)
    for sr in soapy_receivers:
        receivers[sr.id] = ("soapy", sr)
    if not receivers:
        raise ValueError("at least one receiver must be configured")
    default_receiver = next(iter(receivers))

    native_options = []
    lossless_options = []
    clock_options = []
    for name, p in iq.PROFILES.items():
        label = f"{name} · {float(p.rate)/1e6:.4g}M · {p.bit_depth}bit"
        default = " selected" if name == "raw12" else ""
        option = (f'<option value="{name}" data-rate="{float(p.rate)}"'
                  f' data-tuned="{int(p.uses_tuned_clock)}" data-scan="{int(bool(p.scan_half_hz))}"'
                  f' data-narrow="{int(bool(p.decim > 1 or p.pll2_word))}"{default}>{label}</option>')
        if p.wire_format == iq.XOR24_12BIT:
            lossless_options.append(option)
        else:
            (clock_options if name in ("raw16", "raw19") else native_options).append(option)
    fir_options = []
    for rate, (profile, factor) in sorted(rates.RATES.items()):
        if factor > 1:
            label = f"{rate / 1e6:g} Msps" if rate >= 1_000_000 else f"{rate / 1000:g} ksps"
            fir_options.append(f'<option value="{rate}" data-tuned="{int(iq.PROFILES[profile].uses_tuned_clock)}">{label} FIR</option>')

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
            path, _, query = self.path.partition("?")
            if path == "/receivers":
                refresh = "refresh=1" in query.split("&")
                items = []
                for rx_id, (kind, target) in receivers.items():
                    if kind == "native":
                        items.append(dict(
                            id=rx_id,
                            kind="native",
                            label="PX-S1UD",
                            available=True,
                            freq_min_hz=wire.FREQ_MIN,
                            freq_max_hz=wire.FREQ_MAX,
                        ))
                    else:
                        items.append(target.describe(refresh=refresh))
                payload = wire.line(dict(default=default_receiver, receivers=items))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            files = {
                "/": ("index.html", "text/html"),
                "/analyzer.js": ("analyzer.js", "text/javascript"),
                "/analyzer.css": ("analyzer.css", "text/css"),
            }
            if path not in files:
                self.send_error(404)
                return
            filename, kind = files[path]
            data = (root / filename).read_bytes()
            if filename == "index.html":
                data = data.replace(b"<!-- native options -->", "".join(native_options).encode())
                data = data.replace(b"<!-- lossless options -->", "".join(lossless_options).encode())
                data = data.replace(b"<!-- clock options -->", "".join(clock_options).encode())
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
                    with _SESSIONS_LOCK:
                        entry = _SESSIONS.get(sid)
                    freq_range = entry[1] if entry is not None else (wire.FREQ_MIN, wire.FREQ_MAX)
                    cfg = demod.DemodConfig.parse(body, freq_range=freq_range)
                except ValueError:
                    self.send_error(400)
                    return
                if entry is None:
                    self.send_error(404)
                    return
                entry[0].update(cfg)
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
            rx_id = options.get("receiver") or default_receiver
            if not isinstance(rx_id, str) or rx_id not in receivers:
                self.send_error(400)
                return
            rx_kind, rx_target = receivers[rx_id]
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            # A browser that stops reading must eventually release its receiver.
            self.connection.settimeout(10)
            try:
                stream = (
                    measure(rx_target, options)
                    if rx_kind == "native"
                    else rx_target.measure(
                        options,
                        sessions=_SESSIONS,
                        sessions_lock=_SESSIONS_LOCK,
                        demod_session_cls=_DemodSession,
                    )
                )
                with closing(stream) as messages:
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
    p.add_argument("--receiver", default=None, help="native PX-S1UD I/Q endpoint (default 127.0.0.1:1235 when --soapy is omitted)")
    p.add_argument("--soapy", action="append", default=[], help="SoapySDR receiver args (repeatable, e.g. 'driver=soapyMiri,label=LDT-1S310U,transfer=BULK' or 'auto')")
    a = p.parse_args()
    receiver = a.receiver
    if receiver is None and not a.soapy:
        receiver = "127.0.0.1:1235"
    soapy_receivers = soapy_rx.build_soapy_receivers(a.soapy, skip_pxs1ud_in_auto=bool(receiver))
    if not receiver and not soapy_receivers:
        p.error("no receivers configured or discovered")
    hosts = list(dict.fromkeys(a.host or ["127.0.0.1"]))
    app = handler(receiver, soapy_receivers=soapy_receivers)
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
