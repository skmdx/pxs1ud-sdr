# SPDX-License-Identifier: Apache-2.0 OR MIT
"""Capture a continuous ISDB I/Q burst from a PX-S1UD."""
import argparse
import ctypes
import errno
from fractions import Fraction
import io
import math
from contextlib import contextmanager, nullcontext
import json
from pathlib import Path
import secrets
import signal
import queue
import threading
import struct
import tempfile
import time
import sys

from .firmware import DEFAULT_STOCK, STOCK, VERSION, build
from .iq import (
    BAND3_START,
    FREQ_MIN,
    FREQ_MAX,
    IQDecimator,
    PROFILES,
    XOR24_12BIT,
    _unpack_into,
    _wire_samples,
    decode,
    native,
    qam_offset,
    qualification_length,
    unpack_iq,
    validate_lna,
    validate_mixer,
    validate_lpf,
    validate_pga,
)

HEADER = struct.Struct("<HBBHH")
STREAM, CLOCK, BLOCK = (int.from_bytes(t, "little") for t in (b"BQS4", b"BQT1", b"IQB4"))
RESULT = ("ok", "dma_timeout", "overrun", "busy", "invalid_request", "usb_queue_full", "clock_error", "restore_error")
DATA = struct.Struct("<IIQIII")
RF_CLOCK = int.from_bytes(b"BQC1", "little")
PLL_PENDING = 0xffffffff
RETUNE = int.from_bytes(b"BQR1", "little")
FILTER = int.from_bytes(b"BQF1", "little")
TERMINAL = struct.Struct("<IIQQQQQIIIQIQII")
HARMONIC_ORDERS = (3, 5, 7, 9, 11)


def pack(*words):
    return struct.pack(f"<{len(words)}I", *words)


def frame(kind, body=b""):
    return HEADER.pack(kind, 0, 11, 8 + len(body), 0) + body


def response(packet, packet_size):
    if len(packet) < 8:
        raise ValueError("short USB header")
    kind, src, dst, size, flags = HEADER.unpack_from(packet)
    pos = packet_size + ((flags >> 8) & 3) if flags & 4 else 8
    if size < 8 or pos + size - 8 > len(packet):
        raise ValueError("invalid USB frame length")
    return kind, src, dst, flags, packet[pos:pos + size - 8]


class UsbReader:
    def __init__(self, lib, ptr):
        self.lib, self.ptr = lib, ptr
        self.buffer = ctypes.create_string_buffer(65536)
        self.view = memoryview(self.buffer).cast("B")
        self.queue_depth = lib.usb_queue_depth()

    def __call__(self, timeout_ms=250):
        size = self.lib.usb_read(self.ptr, self.buffer, timeout_ms)
        if size == -7:
            raise TimeoutError("USB IN timeout")
        if size < 0:
            raise OSError(f"USB IN failed (libusb {size})")
        # Data frames are borrowed until the next USB read. FrameWriter owns the queued copy.
        return response(self.view[:size], 512)


class ForwardPlan(ctypes.Structure):
    _fields_ = [(k, ctypes.c_uint32) for k in ("id", "hz", "format", "bank_bytes", "frame_banks", "banks", "terminal_bytes", "stopping")] + [
        ("received", ctypes.c_uint64), ("frames", ctypes.c_uint64), ("write_error", ctypes.c_int),
        ("spool_head", ctypes.c_uint32), ("spool_used", ctypes.c_uint32), ("record_rem", ctypes.c_uint32)]


@contextmanager
def receiver():
    lib = native("usb")
    ptr = ctypes.c_void_p()
    lib.usb_start.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
    lib.usb_finish.argtypes = lib.usb_prepare_spool.argtypes = [ctypes.c_void_p]
    lib.usb_read.argtypes = lib.usb_send.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int]
    rc = lib.usb_start(ctypes.byref(ptr))
    if rc < 0:
        raise OSError(f"cannot claim one PX-S1UD High-Speed interface (libusb {rc})")
    lib.usb_forward.argtypes = [ctypes.c_void_p, ctypes.POINTER(ForwardPlan), ctypes.c_int,
                                ctypes.c_char_p, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_int]
    lib.usb_flush.argtypes = lib.usb_forward.argtypes[:4]
    read = UsbReader(lib, ptr)
    try:
        def send(kind, body=b""):
            data = frame(kind, body)
            if lib.usb_send(ptr, data, len(data)) != len(data):
                raise OSError("USB write failed")

        def request(kind, body=b""):
            send(kind, body)
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                try:
                    tag, src, dst, _, payload = read()
                except TimeoutError:
                    continue
                if (tag, src, dst) == (kind + 1, 11, 0):
                    return bytes(payload)
            raise TimeoutError(f"no response to {kind}")

        yield request, send, read
    finally:
        lib.usb_finish(ptr)


_UNSET = object()


def probe_version(request):
    try:
        return request(503)
    except TimeoutError:
        return None


def reload_firmware(request, send, image, *, previous=_UNSET):
    if previous is _UNSET:
        previous = probe_version(request)
    if previous is None:
        base = struct.unpack_from("<I", image, 8)[0]
    else:
        if not isinstance(previous, bytes) or (previous != STOCK and not previous.startswith(b"ISDB-IQ")):
            raise ValueError(f"unsupported reload source: {previous!r}")
        if request(702) != b"":
            raise ValueError("reload start failed")
        base = 0xe00000
    payload = image[12:]
    wire = payload if previous is None else payload + bytes(12)
    for offset in range(0, len(wire), 240):
        if request(660, pack(base + offset) + wire[offset:offset + 240]) != bytes(4):
            raise ValueError(f"download rejected at byte {offset}")
    checksum = sum(w for w, in struct.iter_unpack("<I", payload)) & 0xffffffff
    if request(662, pack(base, len(payload), 0)) != pack(checksum):
        raise ValueError("reload checksum mismatch")
    if previous is None:
        if len(request(664, pack(base, 6, 0x200, 0, 4))) != 4:
            raise ValueError("cold start trigger failed")
    else:
        send(704)
    for _ in range(6):
        time.sleep(0.5)
        try:
            label = request(503)
        except TimeoutError:
            continue
        if label == VERSION:
            return
        if label != previous:
            raise ValueError(f"unexpected version after reload: {label!r}")
    raise TimeoutError(f"{VERSION.decode()} did not start")


class ClockError(ValueError):
    """The timer reference or the firmware that supplied it is no longer valid."""


def check_clock(request, minimum=900000):
    def sample():
        before = time.monotonic()
        body = request(503, pack(CLOCK, 0))
        if len(body) != 8 or body[:4] != pack(CLOCK):
            raise ClockError("invalid timer response")
        return before, int.from_bytes(body[4:], "little"), time.monotonic()

    sample()  # Drain first-query latency before establishing the timing reference.
    references = [sample()]
    lower, upper = 0.0, float("inf")
    # A low-latency reply can already prove the same bounds at 50 ms.
    # Retain the 0.5 and 2.5 s observations when USB jitter is larger.
    for delay in (0.05, 0.45, 2.0):
        time.sleep(delay)
        c, last, d = sample()
        # A delayed initial USB reply can leave its interval too wide even
        # after two seconds. Each pair of measurements bounds the same clock.
        for a, first, b in references:
            ticks = (first - last) & 0xffffffff
            lower = max(lower, ticks / (d - a))
            upper = min(upper, ticks / (c - b))
        if minimum <= lower <= upper <= 1100000:
            return lower, upper
        if lower > upper or upper < minimum or lower > 1100000:
            break
        references.append((c, last, d))
    raise ClockError(f"RIO timer could not be qualified: {lower:.0f}..{upper:.0f} Hz")


class FrameWriter:
    """Own a fixed pool of USB payload buffers until the sink consumes them."""

    def __init__(self, output, capacity, depth, fmt=None):
        self.output = output
        self.fmt = fmt
        if fmt is not None:
            self.lane_bytes = 4 if fmt == XOR24_12BIT else 2
            self.unpacked = ctypes.create_string_buffer(capacity // (3 if fmt == XOR24_12BIT else 2) * self.lane_bytes)
            self.view = memoryview(self.unpacked).cast("B")
        self.free = queue.SimpleQueue()
        for _ in range(depth):
            self.free.put(memoryview(bytearray(capacity)))
        self.ready = queue.Queue(depth + 1)
        self.error = None
        self.ended = False
        self.thread = threading.Thread(target=self._write_frames)

    def _write_frames(self):
        try:
            while (entry := self.ready.get()) is not None:
                buf, length = entry
                data = buf[:length]
                if self.fmt is not None:
                    samples = _wire_samples(length, self.fmt)
                    _unpack_into(data, self.fmt, self.unpacked)
                    data = self.view[:samples * self.lane_bytes]
                if self.output.write(data) != len(data):
                    raise OSError("short output write")
                self.free.put(buf)
            self.output.flush()
            if self.fmt is not None:
                self.output.close()
        except Exception as error:
            self.error = error

    def write(self, data):
        if self.error is not None:
            raise self.error
        try:
            buf = self.free.get_nowait()
        except queue.Empty:
            raise OSError("output backlog exceeded USB buffer pool") from None
        buf[:len(data)] = data
        self.ready.put_nowait((buf, len(data)))

    def close(self):
        if not self.ended:
            self.ready.put_nowait(None)
            self.ended = True

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.close()
        self.thread.join()
        if exc[0] is None and self.error is not None:
            raise self.error


class SocketForwarder:
    """Own the socket write lock while any data record is partially sent."""

    def __init__(self, sink, read, plan, full, last):
        self.sink, self.read, self.plan = sink, read, plan
        self.full, self.last = full, last
        self.locked = False

    def call(self, function, *args):
        if not self.locked:
            self.sink.lock.acquire()
            self.locked = True
        result = function(self.read.ptr, ctypes.byref(self.plan), self.sink.fd, self.full, *args)
        if not self.plan.record_rem:
            self.sink.lock.release()
            self.locked = False
        if result < 0:
            raise OSError(f"invalid stream or USB error (libusb {result})")
        return result

    def flush(self, stop):
        deadline = time.monotonic() + 2
        while self.plan.spool_used and not self.plan.write_error:
            before = self.plan.spool_used
            if stop and stop():
                self.plan.stopping = 1
            self.call(self.read.lib.usb_flush)
            if self.plan.spool_used < before:
                deadline = time.monotonic() + 2
            elif time.monotonic() >= deadline:
                self.plan.write_error = errno.ETIMEDOUT

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        if self.locked:
            try:
                # A failed partial record cannot be followed by a JSON error.
                self.sink.abort()
            finally:
                self.sink.lock.release()


def collect(send, read, output, meta, stop=None, canonical=False, end_of_data=None, socket_output=None):
    banks = meta["banks"]
    profile = PROFILES[meta["profile"]]
    profile.validate(banks)
    fmt = meta["wire_format"] = profile.wire_format
    header_format = profile.number | fmt << 8
    meta["received_frames"] = 0
    gains = meta.get("pga", 0) | meta.get("lna", 0) << 8 | meta.get("mixer", 0) << 16 | meta.get("lpf", 0) << 24
    settings = (meta["id"], profile.number, banks, meta["hz"], gains)
    prefix = pack(STREAM, *settings)
    frame_banks = profile.frame_banks(0)
    bank_seconds = Fraction(profile.bank_samples * meta["rate_den"], meta["rate_num"])
    forward = None
    if socket_output is not None:
        sizes = profile.bank_bytes
        transfer = ForwardPlan(meta["id"], meta["hz"], header_format, sizes, frame_banks, banks,
                               len(prefix) + TERMINAL.size)
        full, last = (socket_output.header(n * sizes) for n in (frame_banks, banks % frame_banks))
        forward = SocketForwarder(socket_output, read, transfer, full, last)
    with forward or nullcontext():
        _receive_stream(send, read, output, meta, stop, canonical, end_of_data, forward, prefix, bank_seconds)


def _receive_stream(send, read, output, meta, stop, canonical, end_of_data, forward, prefix, bank_seconds):
    profile = PROFILES[meta["profile"]]
    banks, fmt = meta["banks"], profile.wire_format
    frame_period = float(profile.frame_banks(0) * bank_seconds)
    command = prefix + bytes(TERMINAL.size)
    send(503, command)
    admission_deadline = time.monotonic() + .5
    terminal = False
    terminal_error = None
    meta["seen_after_terminal"] = 0
    deadline = time.monotonic() + 3
    stopping = False
    stopping_frames = 0
    stop_attempts = 0
    stop_limit = read.queue_depth + len(profile.slot_sizes) + 4
    write_error = None
    def stop_reading():
        nonlocal stopping_frames, stop_attempts
        # Leave the posted URBs in place. Allow the device to fill them, all TX
        # slots, and any startup/in-flight frames before resuming the terminal drain.
        stop_attempts += 1
        stopping_frames = 0
        extra = read.queue_depth * (stop_attempts - 1)
        time.sleep((stop_limit + extra) * frame_period + .020)

    while terminal_error or not terminal or meta["received"] < meta.get("submitted", banks):
        # An overrun can leave submitted data behind the terminal. Once
        # all its completions and payloads agree there is nothing to drain.
        if (terminal_error and meta["overrun"] and meta["received"] == meta["submitted"]
                and meta["received_frames"] == meta["submitted_frames"] == meta["done_count"]):
            raise terminal_error
        if stop and stop() and not stopping:
            # Leave the queued IN requests intact. When they fill, the device
            # takes its bounded queue-full exit and restores the DMA registers.
            stopping = True
            stop_reading()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            if terminal_error:
                raise terminal_error
            raise TimeoutError(f"stream stopped after {meta['received']} banks")
        ms = max(1, min(250, int(remaining * 1000)))
        if forward is not None:
            transfer = forward.plan
            transfer.stopping = int(stopping)
            size = forward.call(read.lib.usb_forward, forward.last, read.buffer, ms)
            new_frames = transfer.frames - meta["received_frames"]
            meta["received"], meta["received_frames"] = transfer.received, transfer.frames
            if terminal:
                meta["seen_after_terminal"] += new_frames
            if new_frames and not terminal_error:
                deadline = time.monotonic() + 3
            if transfer.write_error and write_error is None:
                write_error = OSError(transfer.write_error, "socket stream write failed")
                stopping = True
                transfer.stopping = 1
                # A full spool still has a writable socket. Preserve the
                # original error while finishing any started record on stop.
                if transfer.write_error == errno.ENOBUFS:
                    transfer.write_error = 0
                stop_reading()
            elif stopping and not terminal and new_frames:
                stopping_frames += new_frames
                if stopping_frames > stop_limit:
                    stop_reading()
            if not size:
                continue
            tag, src, dst, flags, body = response(read.buffer[:size], 512)
        else:
            try:
                tag, src, dst, flags, body = read(ms)
            except TimeoutError:
                continue
        if (tag, src, dst) == (504, 11, 0) and body[:4] == pack(STREAM):
            if terminal or len(body) != len(prefix) + TERMINAL.size or body[:len(prefix)] != prefix or flags:
                raise ValueError("invalid terminal response")
            (code, stage, packed, sent, frames, done, ticks, first, minimum, maximum, total,
             cursor, producer, sysclk, multiplier) = TERMINAL.unpack_from(body, len(prefix))
            # RF lock can precede the stock tuner's handoff of the DMA engine.
            # Only the all-zero work record proves that this request never ran.
            if (code == 3 and not stopping and not meta["received_frames"] and
                    not any(body[len(prefix) + 4:]) and time.monotonic() < admission_deadline):
                time.sleep(.01)
                send(503, command)
                meta["busy_waits"] = meta.get("busy_waits", 0) + 1
                continue
            if code >= len(RESULT) or sent > packed or done > frames or frames > sent or (banks and packed > banks):
                raise ValueError("inconsistent terminal counters")
            meta.update(device_status=RESULT[code], status_code=code, submitted=sent, packed=packed,
                        overrun=int(code == 2), elapsed_ticks=ticks, fail_stage=stage,
                        first_ready_ticks=first, pack_min=minimum, pack_max=maximum, pack_sum=total,
                        dma_cursor=cursor, producer_banks=producer, sysclk_hz=sysclk, pll2_m=multiplier,
                        done_count=done, submitted_frames=frames)
            if packed and profile.uses_tuned_clock and 2_000_000 * multiplier * meta["rate_den"] != meta["rate_num"] * profile.decim * 15:
                terminal_error = ClockError(f"PLL2 changed before DMA start (M={multiplier})")
            elif stopping and not stage and (
                (code == 5 and sent >= meta["received"])
                or (code == 3 and not sent and not packed and not meta["received_frames"])
            ):
                meta["interrupted"] = True
            elif code or not banks or sent != banks or stage or sysclk != profile.sysclk or producer < packed:
                error_type = ClockError if code in (6, 7) or (not code and sysclk != profile.sysclk) else ValueError
                terminal_error = error_type(f"device stopped: {RESULT[code]}, sent={sent}, stage={stage}")
            else:
                if not (banks * bank_seconds * 900000 - 2 <= ticks <=
                        (banks + profile.ring_banks) * bank_seconds * 1100000 + 2):
                    terminal_error = ClockError(f"implausible capture duration: {ticks} ticks for {banks} banks")
            if terminal_error:
                deadline = time.monotonic() + 0.200
            terminal = True
        elif (tag, src, dst) == (693, 11, 1):
            seq = meta["received"] + 1
            banks_per_frame = profile.frame_banks(meta["received_frames"])
            count = min(banks_per_frame, banks - seq + 1) if banks else banks_per_frame
            expected = DATA.pack(BLOCK, meta["id"], seq, count, meta["hz"], profile.number | fmt << 8) if count > 0 else b""
            if ((flags & ~0x300) != 5 or not expected or len(body) != DATA.size + count * profile.bank_bytes
                    or body[:DATA.size] != expected):
                raise ValueError(f"invalid block, expected sequence {seq}")
            if write_error is None:
                try:
                    output.write(unpack_iq(body[28:], fmt) if canonical else body[28:])
                except OSError as error:
                    write_error = error
                    stopping = True
                    stop_reading()
            if not terminal_error:
                deadline = time.monotonic() + 3
            meta["received"] += count
            meta["received_frames"] += 1
            if end_of_data is not None and banks and meta["received"] == banks:
                end_of_data()  # deliver EOF before the terminal control/version round trips
            if terminal:
                meta["seen_after_terminal"] += 1
            elif stopping:
                stopping_frames += 1
                if stopping_frames > stop_limit:
                    stop_reading()

    if meta["received"] != meta["submitted"] or meta["received_frames"] != meta["submitted_frames"]:
        raise ValueError("terminal and data frame counts disagree")
    if forward is not None:
        forward.flush(stop)
        if forward.plan.write_error and write_error is None:
            write_error = OSError(forward.plan.write_error, "socket stream flush failed")
    if write_error is not None:
        peer_closed = write_error.errno in (errno.EPIPE, errno.ECONNRESET)
        if banks or not (forward and peer_closed and meta.get("interrupted")):
            raise write_error


class TuneUnlocked(TimeoutError):
    """The statistics interface responds but RF lock was not obtained."""


def tune(request, hz, settle_ms):
    if request(776, pack(hz, 8, int(PROFILES["raw12"].rate), 0)) != bytes(4):
        raise ValueError("tune rejected")
    time.sleep(min(settle_ms, 12) / 1000)
    deadline = time.monotonic() + 2
    while True:
        stats = request(653)
        if len(stats) == 288 and struct.unpack_from("<I", stats, 40)[0] == hz and struct.unpack_from("<I", stats, 12)[0]:
            time.sleep(min(settle_ms, 8) / 1000)
            return
        if time.monotonic() >= deadline:
            raise TuneUnlocked("RF lock or applied frequency mismatch")
        time.sleep(.01)


def fast_retune(request, hz):
    tag, status = struct.unpack("<II", request(503, pack(RETUNE, hz)))
    if tag != RETUNE:
        raise ValueError("invalid RF retune reply")
    return status == 0


def set_narrow_lpf(request, lpf):
    for attempt in range(10):
        tag, status = struct.unpack("<II", request(503, pack(FILTER, lpf)))
        if tag != FILTER:
            raise ValueError("invalid narrow LPF reply")
        if status == 0:
            return
        if status != 2 or attempt == 9:
            raise ValueError(f"narrow LPF request rejected (status {status})")
        time.sleep(0.005)


def tuned_rate(request, profile):
    if not profile.uses_tuned_clock:
        return profile.rate
    deadline = time.monotonic() + 2
    while True:
        tag, multiplier = struct.unpack("<II", request(503, pack(RF_CLOCK, 0)))
        if tag != RF_CLOCK:
            raise ClockError("invalid tuner PLL2 reply")
        if 0 < multiplier <= 0x3ff:
            return Fraction(2_000_000 * multiplier, 15 * profile.decim)
        if multiplier != PLL_PENDING:
            raise ClockError("invalid tuner PLL2 readback")
        if time.monotonic() >= deadline:
            raise ClockError("tuner PLL2 update timed out")
        time.sleep(.01)


def acquire(connection, hz, banks, filtering, settle_ms, output, *, streaming=False, stop=None, metadata=None,
            timer=check_clock, socket_output=None, pga=0, lna=0, mixer=0, lpf=0, fast_tune=False,
            seconds=None, extra_samples=0, on_start=None):
    request, send, read = connection
    profile = PROFILES[filtering]
    profile.validate(banks)
    rate = profile.rate
    meta: dict = dict(version=VERSION.decode(), hz=hz, banks=banks, profile=filtering,
                rate_num=rate.numerator, rate_den=rate.denominator, bank_words=profile.words,
                pga=validate_pga(pga), lna=validate_lna(lna), mixer=validate_mixer(mixer), lpf=validate_lpf(lpf),
                settle_ms=settle_ms, id=secrets.randbelow(0xffffffff)+1,
                received=0, status="incomplete")
    if request(503) != VERSION:
        raise ClockError(f"expected {VERSION.decode()}")
    if socket_output is not None and read.lib.usb_prepare_spool(read.ptr) < 0:
        raise OSError("cannot allocate USB socket spool")
    narrow_preapplied = False
    try:
        if stop and stop():
            meta["interrupted"] = True
            meta["status"] = "stopped"
            return meta
        if not (fast_tune and fast_retune(request, hz)):
            tune(request, hz, settle_ms)
        rate = tuned_rate(request, profile)
        if seconds is not None:
            banks = math.ceil((seconds * rate + extra_samples) / profile.bank_samples)
            profile.validate(banks)
            meta["banks"] = banks
        meta.update(rate_num=rate.numerator, rate_den=rate.denominator,
                    effective_sysclk_hz=int(rate * profile.decim * 15))
        if stop and stop():
            meta["interrupted"] = True
            meta["status"] = "stopped"
            return meta
        meta["timer_hz_bounds"] = (check_clock(request, profile.timer_floor)
                                   if profile.timer_floor > 900000 else timer(request))
        if meta["lpf"] >= 8 and meta["pga"] == 0:
            set_narrow_lpf(request, meta["lpf"])
            narrow_preapplied = True
            deadline = time.monotonic() + 0.18
            while time.monotonic() < deadline:
                if stop and stop():
                    meta["interrupted"] = True
                    meta["status"] = "stopped"
                    return meta
                time.sleep(min(0.02, max(0.0, deadline - time.monotonic())))
        if on_start is not None:
            on_start(rate)
        if streaming:
            trial_banks = math.ceil(qualification_length(rate) / profile.bank_samples)
            offsets = []
            for attempt in range(12):
                if stop and stop():
                    meta["interrupted"] = True
                    return meta
                trial = dict(meta, banks=trial_banks, id=secrets.randbelow(0xffffffff)+1)
                sample = io.BytesIO()
                collect(send, read, sample, trial, canonical=True)
                data = sample.getvalue()
                offset = qam_offset(data, rate, 2 if profile.bit_depth == 12 else 1)
                offsets.append(round(offset) if math.isfinite(offset) else None)
                if abs(offset) <= 75000:
                    break
                if attempt < 11:
                    tune(request, hz, settle_ms)
                    if tuned_rate(request, profile) != rate:
                        raise ClockError("sample clock changed during channel qualification")
            else:
                raise ValueError(f"QAM band centre outside acquisition range: {offsets} Hz")
            meta["qualification_offsets_hz"] = offsets
        fmt = profile.wire_format if streaming else None
        buffer_banks = math.ceil(2 * rate / profile.bank_samples)
        frame_banks = min(profile.frame_banks(i) for i in range(len(profile.slot_sizes)))
        depth = math.ceil(min(banks or buffer_banks, buffer_banks) / frame_banks)
        if socket_output is not None:
            collect(send, read, output, meta, stop=stop, socket_output=socket_output)
        else:
            with FrameWriter(output, max(profile.slot_sizes), depth, fmt) as writer:
                collect(send, read, writer, meta, stop=stop, end_of_data=writer.close if streaming else None)
        meta["status"] = "stopped" if meta.get("interrupted") else "ok"
        return meta
    finally:
        try:
            if narrow_preapplied and meta.get("status_code") not in (0, 1, 2, 5, 7):
                try:
                    set_narrow_lpf(request, 0)
                except (OSError, TimeoutError, ValueError):
                    pass
            meta["version_after"] = request(503).decode()
        finally:
            if metadata is not None:
                metadata.write_text(json.dumps(meta, indent=2) + "\n")
            print(json.dumps(meta), file=sys.stderr, flush=True)
        if meta["version_after"] != VERSION.decode():
            raise ClockError("receiver did not return to the control loop")


def harmonic_capture(hz, order, if_hz, seconds, directory, pga=0, lna=0, mixer=0, lpf=0):
    """Record RF mixed by an odd VHF or UHF LO harmonic, with increasing RF on the I/Q axis."""
    import numpy as np

    profile = PROFILES["fir4"]
    fs = int(profile.rate)
    if order not in HARMONIC_ORDERS:
        raise ValueError(f"harmonic order must be one of {HARMONIC_ORDERS}")
    if abs(if_hz) + 1_200_000 >= fs // 2:
        raise ValueError("IF offset places part of the 2.4 MHz passband outside the input Nyquist interval")
    lo = round(Fraction(hz - if_hz, order))
    if not FREQ_MIN <= lo <= FREQ_MAX:
        raise ValueError("requested RF needs a lockable LO")
    if seconds <= 0:
        raise ValueError("duration must be positive")
    # Keep the 1.35 MHz filter cutoff at the same RF offset across clock shifts.
    t = np.arange(-64, 65)
    shift = hz - order * lo
    converter = IQDecimator(1)
    if directory.exists():
        raise FileExistsError(directory)
    with tempfile.TemporaryDirectory(dir=directory.parent) as work:
        recording = Path(work) / "recording"
        recording.mkdir()
        data = recording / "rf.sigmf-data"
        metadata = recording / "rf.sigmf-meta"
        with tempfile.TemporaryFile(dir=work) as raw:
            with receiver() as conn:
                # Qualify the timer before tuning. A long wait after RF lock lets the
                # stock demodulator search for a different channel before DMA starts.
                bounds = check_clock(conn[0])
                meta = acquire(conn, lo, 0, "fir4", 30, raw,
                               seconds=seconds, extra_samples=len(t), pga=pga, lna=lna, mixer=mixer, lpf=lpf,
                               timer=lambda request: bounds)
            fs = meta["rate_num"] / meta["rate_den"]
            taps = np.sinc((2 * 1_350_000 / fs) * t) * np.blackman(len(t))
            taps = (taps / taps.sum()).astype(np.float32)
            out_rate = fs / 2
            count = math.ceil(seconds * Fraction(meta["rate_num"], 2 * meta["rate_den"]))
            raw.seek(0)
            tail = np.empty(0, dtype=np.complex64)
            start = written = 0
            with data.open("xb") as output:
                while written < count:
                    block = raw.read(1 << 19)
                    if not block:
                        raise ValueError("incomplete harmonic capture")
                    z = np.frombuffer(converter.complex_float(block, meta["wire_format"]), dtype=np.complex64)
                    if order % 4 == 3:
                        z = z.conj()
                    phase = ((start * shift) % fs + np.arange(len(z)) * shift) % fs
                    mixed = z * np.exp((-2j * np.pi / fs) * phase).astype(np.complex64)
                    start += len(z)
                    joined = np.concatenate((tail, mixed))
                    if len(joined) < len(taps):
                        tail = joined
                        continue
                    samples = np.convolve(joined, taps, mode="valid")[::2]
                    tail = joined[2 * len(samples):].copy()
                    samples = samples[:count - written]
                    output.write(samples.astype("<c8", copy=False).tobytes())
                    written += len(samples)
        band = "UHF" if lo >= BAND3_START else "VHF"
        info = {"global": {"core:datatype": "cf32_le", "core:sample_rate": out_rate,
                           "core:version": "1.2.6", "core:hw": "PX-S1UD",
                           "core:description": f"{band} LO {lo} Hz, harmonic {order}, PGA code {pga}, LNA stage {lna}, mixer stage {mixer}, LPF code {lpf} (0 = automatic), RF-normalized complex I/Q. Other mixer responses may overlap."},
                "captures": [{"core:sample_start": 0, "core:frequency": hz}], "annotations": []}
        metadata.write_text(json.dumps(info, indent=2) + "\n")
        directory.mkdir()
        recording.replace(directory)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    loader = commands.add_parser("load")
    loader.add_argument("--stock", type=Path, default=DEFAULT_STOCK)
    cap = commands.add_parser("capture")
    stream = commands.add_parser("stream", help="write interleaved signed I/Q (12-bit profiles use little-endian int16)")
    for command in (cap, stream):
        command.add_argument("hz", type=int)
        command.add_argument("--settle-ms", type=int, default=150)
    cap.add_argument("outdir", type=Path)
    for command in (cap, stream):
        command.add_argument("--profile", choices=PROFILES, default="raw12")
        length = command.add_mutually_exclusive_group()
        length.add_argument("--banks", type=int, help="physical DMA banks")
        length.add_argument("--seconds", type=Fraction)
    decoder = commands.add_parser("decode", help="decode a verified capture directory to complex64 NPZ")
    decoder.add_argument("directory", type=Path)
    decoder.add_argument("output", type=Path)
    harmonic = commands.add_parser("harmonic", help="record odd VHF or UHF LO harmonics as RF-centered SigMF I/Q (NumPy)")
    harmonic.add_argument("hz", type=int, help="RF frequency in Hz")
    harmonic.add_argument("outdir", type=Path)
    harmonic.add_argument("--order", type=int, choices=HARMONIC_ORDERS, default=3)
    harmonic.add_argument("--if-hz", type=int, default=-750000, help="signed RF minus harmonic LO, in Hz")
    harmonic.add_argument("--seconds", type=Fraction, default=Fraction(1))
    for command in (cap, stream, harmonic):
        command.add_argument("--pga", type=int, default=0, help="analog baseband PGA code, 6..89 (0: stock AGC)")
        command.add_argument("--lna", type=int, choices=range(6), default=0, help="RF LNA stage, 1..5 (0: stock AGC)")
        command.add_argument("--mixer", type=int, choices=range(8), default=0, help="RF mixer stage, 1..7 (0: stock AGC)")
        command.add_argument("--lpf", type=int, choices=range(12), default=0,
                             help="Analog baseband LPF code, 1..7 wideband (1.8..11.4 MHz) or 8..11 narrowband (280..490 kHz; 0: automatic)")
    args = parser.parse_args()
    if hasattr(args, "pga"):
        try:
            validate_pga(args.pga)
        except ValueError as exc:
            parser.error(str(exc))
    if args.command == "harmonic":
        harmonic_capture(args.hz, args.order, args.if_hz, args.seconds, args.outdir, args.pga, args.lna, args.mixer, args.lpf)
        return
    if args.command == "decode":
        decode(args.directory, args.output)
        return
    if args.command == "load":
        image = build(args.stock.read_bytes())
        with receiver() as (request, send, _):
            reload_firmware(request, send, image)
        return
    if not FREQ_MIN <= args.hz <= FREQ_MAX or not 0 <= args.settle_ms <= 5000:
        parser.error("expected 32.05–1255.5 MHz in Hz and 0–5000 ms settling")
    profile = PROFILES[args.profile]
    banks = args.banks if args.banks is not None else (0 if args.command == "stream" else 120)
    if args.seconds is not None:
        if args.seconds < 0:
            parser.error("negative duration")
        banks = math.ceil(args.seconds * profile.adc_rate / profile.words)
    try:
        profile.validate(banks)
    except ValueError as exc:
        parser.error(str(exc))
    if args.command == "stream":
        interrupted = False
        def interrupt(signum, frame):
            nonlocal interrupted
            interrupted = True
        signal.signal(signal.SIGINT, interrupt)
        signal.signal(signal.SIGTERM, interrupt)
        with receiver() as conn:
            acquire(conn, args.hz, banks, args.profile, args.settle_ms, sys.stdout.buffer,
                    streaming=True, stop=lambda: interrupted, pga=args.pga, lna=args.lna, mixer=args.mixer, lpf=args.lpf, seconds=args.seconds)
        return
    if not banks:
        parser.error("capture requires a positive length")
    args.outdir.mkdir()
    partial = args.outdir / "stream.partial"
    with receiver() as conn, partial.open("xb", buffering=1 << 20) as output:
        acquire(conn, args.hz, banks, args.profile, args.settle_ms, output,
                metadata=args.outdir / "capture.json", pga=args.pga, lna=args.lna, mixer=args.mixer, lpf=args.lpf, seconds=args.seconds)
    partial.rename(args.outdir / profile.filename)


if __name__ == "__main__":
    main()
