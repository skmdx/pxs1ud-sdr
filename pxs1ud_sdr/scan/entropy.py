# SPDX-License-Identifier: Apache-2.0 OR MIT
"""Time-entropy detection and long-dwell sweep acquisition."""
from dataclasses import asdict
import math
import sys
import time

import numpy as np

from .. import iq, wire
from .plan import plan_segments
from ..receiver import MAX_RETRIES, ReceiverSession
from ..rf import DC_MASK_HZ, grid_quantum
from ..spectrum import dbfs, if_scale, sweep_fft_grid
from .artifacts import (
    _coalesce_entropy_detections, _is_clock_grid, _merge_runs, filter_entropy_artifacts,
)
from .models import EntropyCapture, EntropyDetection, EntropyGridAnalysis, Rejected, _LiveWindow, _signals_overlap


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
        db = dbfs(cap.mean_psd[vi])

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
        session = ReceiverSession(endpoint)

    try:
        for idx, hz in enumerate(centers, 1):
            step_num = step_offset + idx
            for attempt in range(MAX_RETRIES + 1):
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
                            grid = (sweep_fft_grid(nfft, profile, fs, actual_fs, scale, lpf), avg_m, slice_n)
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
                            if "overrun" in low and attempt < MAX_RETRIES:
                                transient = reason
                                break
                            raise RuntimeError(f"receiver error at {hz / 1e6:.3f} MHz: {reason}")
                        elif ev == "end":
                            break
                    else:
                        raise EOFError("receiver closed connection mid-stream")
                except (EOFError, OSError) as exc:
                    if attempt < MAX_RETRIES:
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
    planned = plan_segments(start_hz, stop_hz, profile, nfft, entropy=True)
    total_steps = sum(len(segment.centers) for segment in planned)
    used_profiles = dict.fromkeys(segment.profile for segment in planned)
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
    session = ReceiverSession(endpoint)
    try:
        for seg_lo, seg_hi, seg_prof, fs, pb, centers in planned:
            _, win, scale = if_scale(nfft, fs, seg_prof, lpf)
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
