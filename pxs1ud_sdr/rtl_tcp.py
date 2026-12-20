# SPDX-License-Identifier: Apache-2.0 OR MIT
"""Share one ISDB I/Q receiver between rtl_tcp and native wire-I/Q clients."""
import argparse
from collections import deque
from contextlib import ExitStack
from dataclasses import dataclass, replace
import logging
import json
import os
from pathlib import Path
import selectors
import signal
import socket
import struct
import threading
import time

from . import iq, probe, rates, wire


# The greeting advertises R820T compatibility. Its index table is defined by
# librtlsdr; advertise the prefix within the receiver's 41.5 dB PGA range.
RTL_GAIN_TENTHS = (0, 9, 14, 27, 37, 77, 87, 125, 144, 157, 166, 197, 207,
                   229, 254, 280, 297, 328, 338, 364, 372, 386, 402)
HEADER = struct.pack(">4sII", b"RTL0", 5, len(RTL_GAIN_TENTHS))
COMMAND = struct.Struct(">BI")
RATES = wire.RATES
FREQ_MIN, FREQ_MAX = wire.FREQ_MIN, wire.FREQ_MAX
LOG = logging.getLogger("rtl_tcp")


@dataclass(frozen=True)
class Settings:
    frequency: int = 100_000_000
    rate: int = 2_400_000
    ppm: float = 0
    manual_gain: bool = False
    gain_code: int = 6
    lna: int = 0
    mixer: int = 0
    lpf: int = 0
    dc_remove: bool = False
    iq_balance: bool = False
    spur_filter: bool = False

    @property
    def tuned(self):
        return int(wire.corrected(self.frequency, self.ppm))

    def command(self, cmd, value, *, default_ppm=0):
        if cmd == 1:
            updated = replace(self, frequency=value)
        elif cmd == 2:
            rate = wire.resolve_rate(value)[0]
            if rate != value:
                LOG.info("requested %d samples/s, using %d", value, rate)
            return replace(self, rate=rate)
        elif cmd == 5:
            ppm = value if value < 1 << 31 else value - (1 << 32)
            # Many clients always send SET_FREQ_CORRECTION(0) during startup.
            updated = replace(self, ppm=ppm or default_ppm)
        elif cmd == 3:
            return replace(self, manual_gain=bool(value))
        elif cmd in (4, 0x0d):
            if cmd == 0x0d:
                if value >= len(RTL_GAIN_TENTHS):
                    return self
                tenths_db = RTL_GAIN_TENTHS[value]
            else:
                tenths_db = value if value < 1 << 31 else value - (1 << 32)
            return replace(self, gain_code=min(89, max(6, 6 + (tenths_db + 2) // 5)))
        else:
            return self
        if FREQ_MIN <= updated.frequency <= FREQ_MAX and FREQ_MIN <= updated.tuned <= FREQ_MAX:
            return updated
        LOG.warning("ignored unsupported tune (%d Hz, %g ppm)", updated.frequency, updated.ppm)
        return self


# Sessions are serialized by serve(). The reference survives interface release.
_timer_bounds = None


def qualified_clock(request):
    global _timer_bounds
    if _timer_bounds is None:
        _timer_bounds = probe.check_clock(request)
    return _timer_bounds


def acquire(*args, **kwargs):
    global _timer_bounds
    try:
        return probe.acquire(*args, timer=qualified_clock, **kwargs)
    except probe.ClockError:
        _timer_bounds = None
        raise


class LiveSender:
    """Non-blocking CU8 output. Own stalled frames before the converter reuses its buffer."""

    def __init__(self, client, rate):
        self.client = client
        self.pending = memoryview(b"")
        self._pending_frame = False
        self._backlog = deque()
        self._queued = 0
        self.set_rate(rate)
        self.peer_closed = False
        self.last_send = time.monotonic()
        self.sent_frames = self.sent_bytes = 0
        self.overflow_frames = self.discarded_frames = 0

    @property
    def dropped_frames(self):
        return self.overflow_frames + self.discarded_frames

    def set_rate(self, rate):
        # Up to one second behind the in-flight frame, capped for wideband streams.
        self._limit = min(2 * rate, 2 * 1024 * 1024)

    def _flush(self):
        while self.pending or self._backlog:
            if not self.pending:
                self.pending = memoryview(self._backlog.popleft())
                self._queued -= len(self.pending)
                self._pending_frame = True
            try:
                sent = self.client.send(self.pending, socket.MSG_DONTWAIT)
            except BlockingIOError:
                return False
            if not sent:
                raise BrokenPipeError("rtl_tcp peer closed")
            self.pending = self.pending[sent:]
            self.sent_bytes += sent
            self.last_send = time.monotonic()
            if not self.pending and self._pending_frame:
                self.sent_frames += 1
                self._pending_frame = False
        return True

    def send_frame(self, make_payload, *args):
        if not self._flush():
            if self._queued >= self._limit:
                self.overflow_frames += 1
                return False
            frame = make_payload(*args)
            if self._queued + len(frame) > self._limit:
                self.overflow_frames += 1
                return False
            self._backlog.append(bytes(frame))
            self._queued += len(frame)
            return True
        self.pending = memoryview(make_payload(*args))
        self._pending_frame = True
        if not self._flush():
            self.pending = memoryview(bytes(self.pending))
        return True

    def reset(self, *, closing=False):
        self.discarded_frames += len(self._backlog)
        self._backlog.clear()
        self._queued = 0
        # On retune, keep the Q byte if the peer already has its I byte.
        keep = 0 if closing else len(self.pending) % 2
        if len(self.pending) > keep:
            self.discarded_frames += int(self._pending_frame)
            self._pending_frame = False
            self.pending = self.pending[:keep]


def enable_keepalive(client):
    try:
        client.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        for name, value in (("TCP_KEEPIDLE", 15), ("TCP_KEEPINTVL", 5), ("TCP_KEEPCNT", 3)):
            if hasattr(socket, name):
                client.setsockopt(socket.IPPROTO_TCP, getattr(socket, name), value)
    except OSError:
        pass


def receive(settings, client, stop, sender=None):
    rate, name, up, down = rates.resolve_rate(settings.rate)
    profile = iq.PROFILES[name]
    tx = sender if sender is not None else LiveSender(client, rate)

    class Output:
        def start(self, native):
            # rtl_tcp cannot signal the actual clock in its byte stream.
            u, d = up, down
            if native != profile.rate:
                ratio = rates.tuned_ratio(rate, native)
                if ratio is None:
                    LOG.warning("FIR cannot compensate tuned clock: requested %d samples/s, using %.3f",
                                rate, float(native * up / down))
                else:
                    u, d = ratio.numerator, ratio.denominator
            dc = iq.DCBlocker(native) if settings.dc_remove else None
            balance = iq.IQBalancer(native * u / d) if settings.iq_balance else None
            spur = iq.SpurFilter(profile, native, settings.tuned) if settings.spur_filter else None
            self.convert = iq.IQDecimator(d, up=u).cu8_converter(profile, dc=dc, balance=balance, spur=spur)

        def write(self, data):
            if not stop.is_set():
                try:
                    tx.send_frame(self.convert, data)
                except (BrokenPipeError, ConnectionResetError):
                    # The writer can observe a disconnect before the command
                    # reader. Use the same request-stop and USB drain path.
                    tx.peer_closed = True
                    stop.set()
            return len(data)

        def flush(self):
            pass

    try:
        with probe.receiver() as connection:
            output = Output()
            acquire(connection, settings.tuned, 0, name, 100, output, on_start=output.start,
                    stop=stop.is_set, pga=settings.gain_code if settings.manual_gain else 0,
                    lna=settings.lna, mixer=settings.mixer, lpf=settings.lpf)
    except probe.TuneUnlocked as error:
        LOG.warning("tune unlocked at %d Hz: %s", settings.tuned, error)
        silence = b"\x80\x80" * max(512, settings.rate // 50)
        while not stop.wait(0.02):
            tx.send_frame(lambda: silence)


def session(client, shutdown, capture, lna=0, mixer=0, lpf=0, default_ppm=0,
            dc_remove=False, iq_balance=False, spur_filter=False):
    desired = Settings(lna=lna, mixer=mixer, lpf=lpf, ppm=default_ppm,
                       dc_remove=dc_remove, iq_balance=iq_balance, spur_filter=spur_filter)
    partial = bytearray()
    awaiting_command = True
    deadline = time.monotonic() + 0.28
    worker = None
    stopping = threading.Event()
    failures = []
    sender = LiveSender(client, desired.rate) if capture is receive else None

    def run(settings, stop):
        try:
            if sender is not None:
                capture(settings, client, stop, sender=sender)
            else:
                capture(settings, client, stop)
            if not stop.is_set():
                raise OSError("continuous capture ended unexpectedly")
        except Exception as error:
            failures.append(error)

    client.settimeout(0.75)  # Keep the handshake bounded; streaming uses non-blocking sends + keepalive.
    enable_keepalive(client)
    try:
        client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass
    client.sendall(HEADER)
    if sender is not None:
        client.setblocking(False)
    try:
        with selectors.DefaultSelector() as sel:
            sel.register(client, selectors.EVENT_READ)
            while not shutdown.is_set():
                if worker and not worker.is_alive():
                    worker.join()
                    worker = None
                    if failures:
                        raise failures[0]
                    if sender is not None:
                        if sender.peer_closed:
                            return
                        sender.reset()
                if worker is None and time.monotonic() >= deadline:
                    if sender is not None:
                        sender.set_rate(desired.rate)
                    client.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF,
                                      max(128 * 1024, min(2 * 1024 * 1024, desired.rate // 10)))
                    stopping = threading.Event()
                    worker = threading.Thread(target=run, args=(desired, stopping))
                    worker.start()
                elif worker is None and sender is not None and time.monotonic() - sender.last_send >= 0.35:
                    # Keep gr-osmosdr's 1 s SO_RCVTIMEO from firing during continuous retuning.
                    sender.send_frame(lambda: b"\x80\x80" * 512)
                for key, _ in sel.select(.025):
                    try:
                        data = client.recv(4096)
                    except BlockingIOError:
                        continue
                    if not data:
                        return
                    partial.extend(data)
                    new = desired
                    length = len(partial) // COMMAND.size * COMMAND.size
                    for cmd, value in COMMAND.iter_unpack(partial[:length]):
                        new = new.command(cmd, value, default_ppm=default_ppm)
                    del partial[:length]
                    if new != desired or (length and awaiting_command and worker is None):
                        desired = new
                        deadline = time.monotonic() + 0.10
                        stopping.set()
                    if length:
                        awaiting_command = False
    finally:
        stopping.set()
        if worker:
            worker.join()
        if sender is not None:
            sender.reset(closing=True)
            log = LOG.warning if sender.overflow_frames else LOG.info
            log("sent_frames=%d dropped_frames=%d sent_bytes=%d overflow_frames=%d discarded_frames=%d",
                sender.sent_frames, sender.dropped_frames, sender.sent_bytes,
                sender.overflow_frames, sender.discarded_frames)
        if failures:
            LOG.warning("stream ended: %s", failures[0])


def native_capture(plan, emit, stop):
    class Output:
        fd = emit.client.fileno()
        lock = emit.lock

        def header(self, n):
            return wire.line(dict(event="data", id=plan.id, n=n))

        def abort(self):
            emit.client.shutdown(socket.SHUT_WR)

        def write(self, data):
            if not stop.is_set():
                emit(dict(event="data", id=plan.id, n=len(data)), data)
            return len(data)

        def flush(self):
            pass

    output = Output()
    with probe.receiver() as conn:
        for hz in plan.centers():
            if stop.is_set():
                break
            header = plan.header(hz)
            def started(rate):
                emit(plan.header(hz, rate))
            try:
                m = acquire(
                    conn,
                    header["tuned_hz"],
                    plan.banks,
                    plan.profile,
                    80,
                    output,
                    stop=stop.is_set,
                    socket_output=output if plan.op == "stream" else None,
                    pga=plan.pga,
                    lna=plan.lna,
                    mixer=plan.mixer,
                    lpf=plan.lpf,
                    fast_tune=plan.fast_tune,
                    on_start=started,
                )
            except probe.TuneUnlocked:
                emit(header)
                if plan.op != "sweep":
                    raise
                emit(dict(event="skip", id=plan.id, hz=hz, reason="RF unlock"))
                continue
            if m.get("interrupted") and "status_code" not in m:
                break
            emit(
                dict(
                    event="terminal",
                    id=plan.id,
                    hz=hz,
                    received=m["received"],
                    overrun=m["overrun"],
                    code=m["status_code"],
                    version=m["version_after"],
                )
            )


class NativeSender:
    def __init__(self, client, stopping):
        self.client = client
        self.stopping = stopping
        self.lock = threading.Lock()

    def __call__(self, msg, data=None):
        with self.lock:
            if self.stopping.is_set():
                return
            self.client.sendall(wire.line(msg))
            if data is not None:
                self.client.sendall(data)


def native_session(client, shutdown, capture):
    client.settimeout(1)
    if client.family == socket.AF_UNIX:
        # Unix sockets have no TCP receive window. Buffer the incoming I/Q
        # while the client calibrates and replays its first 131072 samples.
        client.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4 * 1024 * 1024)
    else:
        client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    emit = NativeSender(client, shutdown)
    stopping = threading.Event()

    def run(plan, stop):
        try:
            capture(plan, emit, stop)
            emit(dict(event="end", id=plan.id))
        except (ValueError, OSError) as e:
            LOG.warning("native capture: %s", e)
            try:
                emit(dict(event="error", id=plan.id, reason=str(e)))
            except OSError:
                pass

    emit({"event": "ready"})
    buf = bytearray()
    pending = worker = None
    last_id = 0
    try:
        with selectors.DefaultSelector() as sel:
            sel.register(client, selectors.EVENT_READ)
            while not shutdown.is_set():
                if worker is not None and not worker.is_alive():
                    worker.join()
                    worker = None
                if pending is not None and worker is None:
                    stopping = threading.Event()
                    worker = threading.Thread(target=run, args=(pending, stopping))
                    worker.start()
                    pending = None
                if not sel.select(0.025):
                    continue
                data = client.recv(4096)
                if not data:
                    return
                buf.extend(data)
                while b"\n" in buf:
                    raw, _, buf = buf.partition(b"\n")
                    if len(raw) > wire.MAX_LINE:
                        raise ValueError("command too long")
                    obj = json.loads(raw)
                    if not isinstance(obj, dict):
                        raise ValueError("expected a JSON object")
                    try:
                        pending = None if obj.get("op") == "stop" else wire.Plan.parse(obj)
                        if pending is not None:
                            last_id = pending.id
                    except (TypeError, ValueError) as e:
                        emit(dict(event="error", id=obj.get("id"), reason=str(e)))
                        continue
                    stopping.set()
                if len(buf) > wire.MAX_LINE:
                    raise ValueError("command too long")
    finally:
        stopping.set()
        if worker is not None:
            worker.join()
    return last_id


def serve(listener, shutdown, capture=receive, native_listener=None, native=native_capture, unix_listener=None,
          rtl_lna=0, rtl_mixer=0, rtl_lpf=0, rtl_ppm=0, rtl_dc_remove=False, rtl_iq_balance=False,
          rtl_spur_filter=False):
    """Hand the receiver to the latest accepted connection after the old capture drains."""

    def handle(client, is_native, stop):
        with client:
            try:
                if is_native:
                    last_id = native_session(client, stop, native)
                    if last_id is not None and not shutdown.is_set():
                        client.sendall(wire.line(dict(event="error", id=last_id, cause="preempted",
                                                      reason="receiver taken over by a newer connection")))
                else:
                    session(client, stop, capture, rtl_lna, rtl_mixer, rtl_lpf, rtl_ppm,
                            rtl_dc_remove, rtl_iq_balance, rtl_spur_filter)
            except (OSError, ValueError) as exc:
                LOG.info("client closed: %s", exc)
        LOG.info("idle")

    owner = None
    stop = threading.Event()
    with selectors.DefaultSelector() as sel:
        sel.register(listener, selectors.EVENT_READ, (listener, False))
        if native_listener:
            sel.register(native_listener, selectors.EVENT_READ, (native_listener, True))
        if unix_listener:
            sel.register(unix_listener, selectors.EVENT_READ, (unix_listener, True))
        try:
            while not shutdown.is_set():
                for key, _ in sel.select(0.1):
                    port, is_native = key.data
                    client, _ = port.accept()
                    if owner:
                        stop.set()
                        owner.join()
                    if shutdown.is_set():
                        client.close()
                        return
                    stop = threading.Event()
                    owner = threading.Thread(target=handle, args=(client, is_native, stop))
                    owner.start()
        finally:
            if owner:
                stop.set()
                owner.join()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--rtl-tcp-port", "--port", type=int, default=1234)
    parser.add_argument("--rtl-dc-remove", action="store_true", help="remove DC before RTL-TCP resampling")
    parser.add_argument("--rtl-iq-balance", action="store_true", help="correct I/Q imbalance after RTL-TCP resampling")
    parser.add_argument("--rtl-spur-filter", action="store_true", help="suppress clock and USB spurs before RTL-TCP resampling")
    parser.add_argument("--rtl-ppm", type=float, default=os.environ.get("PXS1UD_SDR_RTL_PPM", "0"),
                        help="RTL-TCP tuning correction when client ppm is zero or absent "
                             "(default: PXS1UD_SDR_RTL_PPM or 0)")
    parser.add_argument("--iq-port", type=int, default=1235)
    parser.add_argument("--lna", type=int, choices=range(6), default=0, help="RF LNA stage for rtl_tcp clients (0: stock AGC)")
    parser.add_argument("--mixer", type=int, choices=range(8), default=0, help="RF mixer stage for rtl_tcp clients (0: stock AGC)")
    parser.add_argument("--lpf", type=int, choices=range(12), default=0,
                        help="Analog LPF code for rtl_tcp clients, 1..7 wideband or 8..11 narrowband (0: automatic)")
    parser.add_argument("--iq-unix", type=Path, help="also listen on this native Unix socket")
    parser.add_argument("--stock", type=Path, default=iq.DEFAULT_STOCK, help="load the current I/Q overlay if required")
    args = parser.parse_args()
    if not -1000 <= args.rtl_ppm <= 1000:
        parser.error("--rtl-ppm must be in [-1000, 1000]")
    logging.basicConfig(level=logging.INFO, format="%(name)s: %(message)s")
    shutdown = threading.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: shutdown.set())
    with ExitStack() as stack:
        listener = stack.enter_context(socket.create_server((args.host, args.rtl_tcp_port)))
        iq_listener = stack.enter_context(socket.create_server((args.host, args.iq_port)))
        unix_listener = None
        if args.iq_unix:
            args.iq_unix.unlink(missing_ok=True)
            unix_listener = stack.enter_context(socket.socket(socket.AF_UNIX))
            unix_listener.bind(str(args.iq_unix))
            stack.callback(args.iq_unix.unlink, missing_ok=True)
            args.iq_unix.chmod(0o660)
            unix_listener.listen()
        with probe.receiver() as (request, send, _):
            current = probe.probe_version(request)
            if current != iq.VERSION:
                probe.reload_firmware(request, send, iq.build(args.stock.read_bytes()), previous=current)
        serve(listener, shutdown, native_listener=iq_listener, unix_listener=unix_listener,
              rtl_lna=args.lna, rtl_mixer=args.mixer, rtl_lpf=args.lpf, rtl_ppm=args.rtl_ppm,
              rtl_dc_remove=args.rtl_dc_remove, rtl_iq_balance=args.rtl_iq_balance,
              rtl_spur_filter=args.rtl_spur_filter)


if __name__ == "__main__":
    main()
