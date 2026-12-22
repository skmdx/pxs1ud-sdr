# SPDX-License-Identifier: Apache-2.0 OR MIT
"""Offline tests for the ISDB overlay, its Siano frames and its ARC machine code."""
import argparse
import base64
from hashlib import sha256
import ctypes
import errno
from collections import deque
from collections.abc import Callable
from typing import Any
import io
import os
import json
import numpy as np
from functools import reduce
from operator import xor
from pathlib import Path
import re
import struct
import subprocess
import sys
import time
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from overlay.arc_overlay import assemble_overlay
from pxs1ud_sdr import data_path, demod, firmware as fw, iq, probe, rtl_tcp, rf as tuning, specan as analyzer, spectrum, wire
from pxs1ud_sdr.scan import artifacts, cli, entropy, models, sweep

DMA, MUX, TAP = 0x856000, 0x840280, 0x8403b0
SAMPLES = 0xe51000
PACKET, STACK, RETURN = 0x210000, 0x180000, 0x30000


def rotated_pairs(lanes):
    paired = lanes.reshape(-1,4)[:,[0,2,1,3]].copy().view("<u4").ravel()
    return ((paired << 4) | (paired >> 28)).tobytes()


def xor24(lanes):
    x = lanes.astype("<u4") & 4095
    words = (x[:,0] | x[:,1]<<16).reshape(-1,4)
    return (words[:,:3] ^ (words[:,3,None] << np.array([12,8,4],"u4"))).astype("<u4").tobytes()


def verify_source_tree():
    if (ROOT / ".git").exists():
        tracked = subprocess.check_output(["git", "-C", ROOT, "ls-files", "-z"]).split(b"\0")
        assert not any(re.search(rb"\.(?:inp|fw|bin|elf|o|so)(?:\.\d+)*$", p, re.I) for p in tracked)
    built = fw.overlay_bytes()
    assembled, _ = assemble_overlay(
        (ROOT / "overlay/isdbt_iq.S").read_text(),
        (ROOT / "overlay/isdbt_iq.ld").read_text(),
        fw.assembler_profiles(),
    )
    assert built == assembled and len(built) == 7482
    assert sha256(built).hexdigest() == "f2a36fbe20291eb7f86aa4a3b65f53ef4585c708a28abc960e9d20810022b4ee"


def verify_usb_spool(library):
    import socket
    import threading
    from types import SimpleNamespace

    lib = ctypes.CDLL(str(library))
    ptr = ctypes.c_void_p
    plan_ptr = ctypes.POINTER(probe.ForwardPlan)
    lib.fixture_start.restype = ptr
    lib.fixture_complete.argtypes = [ptr, ptr, ctypes.c_int]
    lib.fixture_posted.argtypes = lib.fixture_finish.argtypes = lib.usb_prepare_spool.argtypes = [ptr]
    lib.usb_forward.argtypes = [ptr, plan_ptr, ctypes.c_int, ctypes.c_char_p, ctypes.c_char_p, ptr, ctypes.c_int]
    lib.usb_flush.argtypes = lib.usb_forward.argtypes[:4]
    receiver = lib.fixture_start()
    assert receiver
    assert lib.usb_prepare_spool(receiver) == 0
    p = iq.PROFILES["raw19"]
    counts = [p.frame_banks(0)] * 28 + [3]
    banks = sum(counts)
    hz = 778000000

    tx, rx = socket.socketpair()
    try:
        tx.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        tx.setblocking(False)
        rx.setblocking(False)

        # Start with a full socket. One EAGAIN must not delay resubmission
        # of the rest of the batch or trigger a write per queued packet.
        while True:
            try:
                tx.send(bytes(8192))
            except BlockingIOError:
                break
        fmt = p.number | p.wire_format << 8
        count = p.frame_banks(0)
        plan = probe.ForwardPlan(7, hz, fmt, p.bank_bytes, count, 0)
        payload = bytes(count * p.bank_bytes)
        header = wire.line(dict(event="data", id=7, n=len(payload)))
        for j in range(24):
            body = probe.DATA.pack(probe.BLOCK, 7, 1+j*count, count, hz, fmt) + payload
            packet = probe.HEADER.pack(693, 11, 1, len(body)+8, 5) + bytes(504) + body
            assert lib.fixture_complete(receiver, packet, len(packet)) == 0
        control = ctypes.create_string_buffer(65536)
        writes = lib.fixture_writes()
        assert not lib.usb_forward(receiver, ctypes.byref(plan), tx.fileno(), header, header, control, 100)
        assert lib.fixture_writes() == writes + 1
        assert lib.fixture_posted(receiver) == lib.usb_queue_depth() and plan.frames == 24
        assert plan.spool_used == 24 * (len(header) + len(payload)) and not plan.record_rem
        plan.stopping = 1
        assert not lib.usb_flush(receiver, ctypes.byref(plan), tx.fileno(), header)
        assert not plan.spool_used and not plan.write_error
        while True:
            try:
                assert rx.recv(65536)
            except BlockingIOError:
                break
        for token, interrupt in enumerate((True, False), 1):
            observed = bytearray()
            expected = bytearray()
            terminal = wire.line(dict(event="terminal", id=token))
            sink = SimpleNamespace(fd=tx.fileno(), lock=threading.Lock(),
                                   header=lambda n: wire.line(dict(event="data", id=token, n=n)),
                                   abort=lambda: tx.shutdown(socket.SHUT_WR))
            meta = dict(id=token, profile="raw19", banks=banks, hz=hz, received=0,
                        rate_num=p.rate.numerator, rate_den=p.rate.denominator)

            def complete(packet):
                assert lib.fixture_complete(receiver, packet, len(packet)) == 0

            def start(kind, command):
                assert kind == 503
                stats = probe.TERMINAL.pack(0, 0, banks, banks, len(counts), len(counts),
                                            round(banks*p.words*1000000/p.adc_rate), 1, 0, 0, 0,
                                            p.ring_base, banks, p.sysclk, 146)
                body = command[:-len(stats)] + stats
                control = probe.HEADER.pack(504, 11, 0, 8 + len(body), 0) + body
                seq = 1
                for i, count in enumerate(counts):
                    payload = bytes([i + token]) * (count * p.bank_bytes)
                    body = probe.DATA.pack(probe.BLOCK, token, seq, count, hz, p.number | p.wire_format << 8) + payload
                    if not interrupt and i == len(counts) - 1:
                        complete(control)  # the terminal can overtake the last URB
                    complete(probe.HEADER.pack(693, 11, 1, len(body)+8, 5) + bytes(504) + body)
                    seq += count
                    if not interrupt or i == 0:
                        expected.extend(sink.header(len(payload)) + payload)
                if interrupt:
                    complete(control)

            def receive_available():
                while True:
                    try:
                        chunk = rx.recv(65536)
                    except BlockingIOError:
                        return
                    assert chunk
                    observed.extend(chunk)

            backpressured = flushed = False
            def forward(handle, plan, *args):
                nonlocal backpressured
                s = ctypes.cast(plan, plan_ptr).contents
                if not s.frames:
                    assert not (s.spool_used or s.record_rem or s.spool_head)
                    s.spool_head = 64 * 1024 * 1024 - 16  # exercise circular writes and reads
                size = lib.usb_forward(handle, plan, *args)
                if s.frames > 1 and not s.stopping:
                    payload_bytes = p.frame_banks(0) * p.bank_bytes
                    assert 0 < s.record_rem < len(sink.header(payload_bytes)) + payload_bytes
                    assert s.spool_used > s.record_rem
                    backpressured = True
                if s.stopping:
                    assert s.spool_used == s.record_rem > 0
                return size

            def flush(handle, plan, *args):
                nonlocal flushed
                assert lib.fixture_posted(receiver) == read.queue_depth
                flushed = True
                size = lib.usb_flush(handle, plan, *args)
                receive_available()  # withhold the reader until all URBs have been rearmed
                return size

            read = probe.UsbReader(SimpleNamespace(usb_queue_depth=lib.usb_queue_depth,
                                                   usb_forward=forward, usb_flush=flush), receiver)
            probe.collect(start, read, None, meta, stop=lambda: interrupt and backpressured, socket_output=sink)
            assert backpressured and flushed and meta["received"] == banks
            assert meta["seen_after_terminal"] == int(not interrupt)
            tx.sendall(terminal)
            receive_available()
            assert observed == expected + terminal
    finally:
        lib.fixture_finish(receiver)
        tx.close()
        rx.close()


def host(work, isdbc_exe):
    verify_source_tree()
    verify_archives(work)
    verify_delayed_timer_reply()
    verify_host_retune()
    verify_harmonic_capture(work)
    basis = np.left_shift(np.uint64(1), np.arange(64, dtype=np.uint64))
    random = np.random.default_rng(73).bit_generator.random_raw(65536)
    inputs = np.concatenate((basis, random)).astype("<u8").view("<u4")
    first, second = inputs[::2] & 0x0ff00ff0, inputs[1::2] & 0x0ff00ff0
    wire_words = first | (second >> 24) | (second << 8)
    lanes = np.column_stack((inputs >> 4, inputs >> 20)).astype("u1")
    assert wire_words.tobytes() == rotated_pairs(lanes)
    assert iq.unpack_iq(wire_words.tobytes(), iq.SIGNED_ROTATED) == lanes.tobytes()
    tail_lanes = lanes[-32:]
    for size in range(4, 68, 4):
        expected = tail_lanes[:size//2]
        paired = expected.reshape(-1,4)[:,[0,2,1,3]] ^ 128
        assert iq.unpack_iq(paired.tobytes(), iq.OFFSET_PAIRED) == expected.tobytes()
        assert iq.unpack_iq(rotated_pairs(expected), iq.SIGNED_ROTATED) == expected.tobytes()
    basis32 = np.zeros((128,4), dtype="<u4")
    n = np.arange(128)
    basis32[n,n//32] = np.uint32(1) << (n%32).astype("u4")
    groups = np.vstack((basis32, np.random.default_rng(75).integers(0,2**32,(524288,4),dtype="<u4")))
    lanes12 = (groups.view("<i2")<<4>>4).reshape(-1,2)
    assert iq.unpack_iq(xor24(lanes12), iq.XOR24_12BIT) == lanes12.tobytes()
    with io.BytesIO() as sink:
        packet = memoryview(bytearray(17))
        with probe.FrameWriter(sink, 4096, 256) as writer:
            for i in range(256):
                packet[:] = bytes([i]) * len(packet)
                writer.write(packet)
        assert sink.getvalue() == b"".join(bytes([i])*17 for i in range(256))
    class FailedSink(io.BytesIO):
        def write(self,data):
            raise OSError("sink failure")
    try:
        with probe.FrameWriter(FailedSink(), 32, 1) as writer: writer.write(b"frame")
    except OSError as error:
        assert str(error) == "sink failure"
    else:
        raise AssertionError("lost asynchronous write failure")
    pack = probe.pack
    assert probe.frame(503).hex() == "f701000b08000000"
    payload = pack(0x12345678)
    for flags, pos in ((0, 8), (0x205, 514)):
        frame = probe.HEADER.pack(504, 11, 0, 12, flags) + bytes(pos - 8) + payload
        assert probe.response(frame, 512) == (504, 11, 0, flags, payload)
        try:
            probe.response(frame[:-1], 512)
        except ValueError:
            pass
        else:
            raise AssertionError("accepted truncated USB transfer")
    hz, token = 778000000, 7
    for name, wire, counts in (
            ("fir4", 0, [4,4,1]), ("raw12", 1, [80,80,80,2]), ("raw14", 1, [104,104,5]),
            ("raw16", 1, [104,104,5]), ("raw19", 1, [228,228,5]), ("full12", 2, [32,32,3]),
            ("raw20", 1, [228,228,5]),
            ("full13", 2, [152,152,5]),
            ("full2p4", 2, [32,32,3]), ("full1p05", 2, [32,32,3])):
        p = iq.PROFILES[name]
        banks = sum(counts)
        settings = pack(probe.STREAM, token, p.number, banks, hz, 0x0407051f)
        rate = p.rate
        meta = dict(id=token, profile=name, hz=hz, banks=banks,
                    lpf=4, mixer=7, lna=5, pga=31, received=0, rate_num=rate.numerator, rate_den=rate.denominator)
        packets = []
        seq = 1
        for count in counts:
            fmt = p.number | wire << 8
            body = probe.DATA.pack(probe.BLOCK, token, seq, count, hz, fmt)
            body += bytes([0,255,128,129]) * (count*p.bank_bytes//4)
            packets.append((693,11,1,5,body))
            seq += count

        def terminal(code=0, *, pending=1):
            ticks = round(banks*p.words*1000000/p.adc_rate)
            return (504,11,0,0,settings + probe.TERMINAL.pack(code,0,banks,banks,len(counts),
                    len(counts)-pending,ticks,17,10,20,12*banks,p.ring_base,banks,p.sysclk,
                    (p.pll2_word >> 8) & 1023 if p.pll2_word else p.sysclk//2_000_000))

        def collect(batch, stop=None, canonical=False):
            m = dict(meta)
            it = iter(batch)
            def send(kind, body):
                assert (kind,body) == (503,settings+bytes(probe.TERMINAL.size))
            def read(timeout):
                packet = next(it, None)
                if packet is None:
                    time.sleep(timeout/1000)
                    raise TimeoutError
                return (*packet[:4], memoryview(packet[4]))
            setattr(read, "queue_depth", 16)
            out = io.BytesIO()
            probe.collect(send, read, out, m, stop=stop, canonical=canonical)
            return m, out.getvalue()

        m, data = collect([*packets[:-1], terminal(), packets[-1]])
        assert m["received"] == m["submitted"] == banks and m["seen_after_terminal"] == 1
        refused = (504,11,0,0,settings + pack(3) + bytes(probe.TERMINAL.size-4))
        assert collect([refused, *packets, terminal()])[0]["busy_waits"] == 1
        assert len(data)==banks*p.bank_bytes and m["received_frames"]==len(counts)
        canonical = iq.unpack_iq(data, wire)
        if wire != iq.XOR24_12BIT:
            known = {0: bytes([128,0,127,1]), 1: bytes([240,24,15,8])}
            assert canonical == known[wire] * (len(data)//4)
        assert m["wire_format"] == wire
        assert collect([*packets, terminal()], canonical=True)[1] == canonical
        with TemporaryDirectory(dir=work) as temp:
            directory = Path(temp)
            for filename, fmt, expected_data in ((p.filename, None, data), ("stream", wire, canonical)):
                with (directory.joinpath(filename).open("wb") as sink,
                      probe.FrameWriter(sink, max(p.slot_sizes), len(packets), fmt) as writer):
                    for packet in packets:
                        writer.write(packet[-1][probe.DATA.size:])
                assert (directory / filename).read_bytes() == expected_data
            (directory/"capture.json").write_text(json.dumps(dict(m,status="ok",version=fw.VERSION.decode(),effective_sysclk_hz=p.sysclk)))
            iq.decode(directory,directory/"decoded.npz")
            with np.load(directory/"decoded.npz") as rec:
                assert rec["iq"].size == len(data)//p.sample_bytes and int(rec["rate_num"]) == rate.numerator
                assert rec["iq"].astype("<c8").view("<f4").astype("<i2" if wire == iq.XOR24_12BIT else "i1").tobytes() == canonical
        first = packets[0]
        bad_format = first[4][:25] + bytes([wire ^ 1]) + first[4][26:]
        for damaged in ([packets[1]], [first, first], [(*first[:4], first[4][:-1])], [(*first[:4],bad_format)],
                        [terminal(3), *packets], [terminal(5), *packets]):
            try:
                collect(damaged)
            except ValueError:
                pass
            else:
                raise AssertionError("accepted damaged or failed capture")
        assert collect([terminal(5), *packets], stop=lambda: True)[0]["interrupted"]
        assert collect([refused], stop=lambda: True)[0]["interrupted"]
        # The device reports all TX completions, but the final data URB
        # arrives after the overrun terminal. Drain it exactly once.
        batch = iter([*packets[:-1], terminal(2, pending=0), packets[-1], None])
        with np.testing.assert_raises_regex(ValueError, "device stopped: overrun"):
            collect(batch)
        assert next(batch) is None
    # If the initial stop_reading pause wakes before queue_full, collect pauses again rather than looping forever.
    from unittest.mock import patch
    with patch.object(probe.time, "sleep") as fake_sleep:
        p = iq.PROFILES["fir4"]
        fb = p.frame_banks(0)
        total_frames = 25
        total_banks = fb * total_frames
        meta = dict(id=77, hz=841_000_000, banks=0, profile="fir4",
                    rate_num=p.rate.numerator, rate_den=p.rate.denominator,
                    bank_words=p.words, received=0, status="incomplete")
        hdr_fmt = p.number | p.wire_format << 8
        settings = pack(probe.STREAM, 77, p.number, 0, 841_000_000, 0)
        payload_chunk = bytes(fb * p.bank_bytes)
        frames = [
            (693, 11, 1, 5, probe.DATA.pack(probe.BLOCK, 77, 1 + i * fb, fb, 841_000_000, hdr_fmt) + payload_chunk)
            for i in range(total_frames)
        ]
        term = (504, 11, 0, 0, settings + probe.TERMINAL.pack(
            5, 0, total_banks, total_banks, total_frames, total_frames - 1,
            1000, 17, 10, 20, 12 * total_banks, p.ring_base, total_banks, p.sysclk, p.sysclk//2_000_000))
        it = iter([*frames, term])
        def read_stop(timeout):
            return next(it)
        setattr(read_stop, "queue_depth", 16)
        probe.collect(lambda k, b: None, read_stop, io.BytesIO(), meta, stop=lambda: True)
        assert meta["interrupted"] and fake_sleep.call_count == 2, fake_sleep.call_count
    payload = bytes(range(240)) + pack(1)
    image = pack(0, len(payload), fw.BASE) + payload
    for initial in (fw.STOCK, b"ISDB-IQ0", b"ISDB-IQ21", fw.VERSION):
        staged = bytearray()
        executed = []

        def request(kind, body=b""):
            if kind == 503:
                return fw.VERSION if executed else initial
            if kind == 702:
                assert not body and not staged
                return b""
            if kind == 660:
                assert body[:4] == pack(0xe00000 + len(staged)) and 0 < len(body[4:]) <= 240
                staged.extend(body[4:])
                return bytes(4)
            assert kind == 662 and body == pack(0xe00000, len(payload), 0)
            assert staged == payload + bytes(12)
            return pack(sum(v for v, in struct.iter_unpack("<I", payload)) & 0xffffffff)

        probe.reload_firmware(request, executed.append, image)
        assert executed == [704]
    cold_staged = bytearray()
    cold_triggered = []

    def cold_request(kind, body=b""):
        if kind == 503:
            if cold_triggered:
                return fw.VERSION
            raise TimeoutError("cold ROM")
        if kind == 660:
            assert body[:4] == pack(fw.BASE + len(cold_staged)) and 0 < len(body[4:]) <= 240
            cold_staged.extend(body[4:])
            return bytes(4)
        if kind == 662:
            assert body == pack(fw.BASE, len(payload), 0) and cold_staged == payload
            return pack(sum(v for v, in struct.iter_unpack("<I", payload)) & 0xffffffff)
        assert kind == 664 and body == pack(fw.BASE, 6, 0x200, 0, 4)
        cold_triggered.append(kind)
        return pack(1)

    probe.reload_firmware(cold_request, lambda *_: (_ for _ in ()).throw(AssertionError("unexpected warm exec")), image)
    assert cold_triggered == [664]
    verify_rtl_dsp()
    verify_rtl_protocol()
    verify_takeover(work, isdbc_exe)
    verify_analyzer_ui()
    verify_spectrum_analyzer(work)
    verify_scanner()
    verify_dc_removal()
    verify_iq_balance()
    verify_spur_filter()
    verify_channelizer()
    verify_wfm_filters()
    verify_demodulator()
    verify_qam(work, isdbc_exe)
    print("host: I/Q formats, frame validation, warm reload and synthetic QAM to TS passed")


def verify_delayed_timer_reply():
    from unittest.mock import patch

    # The first reference spends 125 ms in USB. Only the interval between
    # the two subsequent replies can establish the 990 kHz minimum.
    times = [0, .001, 1, 1.125, 1.625, 1.626, 3.626, 3.627]
    ticks = iter((4000000, 3000000, 2500000, 499000))
    def request(kind, body):
        assert kind == 503 and body == probe.pack(probe.CLOCK, 0)
        return probe.pack(probe.CLOCK, next(ticks))

    with patch.object(probe.time, "monotonic", side_effect=times), patch.object(probe.time, "sleep"):
        lower, upper = probe.check_clock(request, 990000)
    assert 990000 <= lower <= 1000000 <= upper <= 1100000


def verify_host_retune():
    from unittest.mock import patch

    assert fw.VERSION == b"ISDB-IQ30"
    p = iq.PROFILES["full2p4"]
    assert p.number == 6 and p.bit_depth == 12 and p.wire_format == iq.XOR24_12BIT
    def shifted_clock(kind, body):
        assert (kind, body) == (503, probe.pack(probe.RF_CLOCK, 0))
        return probe.pack(probe.RF_CLOCK, 92)
    assert probe.tuned_rate(shifted_clock, p) == 2_400_000
    p = iq.PROFILES["full1p05"]
    assert p.number == 7 and p.wire_format == iq.XOR24_12BIT and p.pll2_word == 0x20603f02
    assert probe.tuned_rate(shifted_clock, p) == 1_050_000
    replies = iter((probe.PLL_PENDING, 92))
    def pending_clock(kind, body):
        assert (kind, body) == (503, probe.pack(probe.RF_CLOCK, 0))
        return probe.pack(probe.RF_CLOCK, next(replies))
    with patch.object(probe.time, "sleep") as sleep:
        assert probe.tuned_rate(pending_clock, iq.PROFILES["full12"]) == iq.Fraction(36_800_000, 3)
        sleep.assert_called_once()
    replies = iter((probe.PLL_PENDING,))
    with patch.object(probe.time, "monotonic", side_effect=[0, 3]), np.testing.assert_raises(probe.ClockError):
        probe.tuned_rate(pending_clock, iq.PROFILES["raw12"])
    for invalid in (0, 1024):
        replies = iter((invalid,))
        with np.testing.assert_raises(probe.ClockError):
            probe.tuned_rate(pending_clock, iq.PROFILES["fir4"])
    for bad_fmt in (-1, 3, 4):
        with np.testing.assert_raises(ValueError):
            iq.unpack_iq(bytes(4), bad_fmt)
    for bad_fw in (b"", b"FM -A-R,07.03.16 RIO"):
        with np.testing.assert_raises(ValueError):
            probe.reload_firmware(lambda *_: bad_fw, lambda *_: None, bytes(16), previous=bad_fw)
    assert "stride" not in iq.PROFILES
    hz = 435_000_000
    for enabled, status in ((False, None), (True, 0), (True, 1), (True, 2), (True, 3)):
        calls = []
        def request(kind, body=b""):
            if (kind, body) == (503, b""):
                return fw.VERSION
            calls.append((kind, body))
            if kind == 503 and body == probe.pack(probe.RETUNE, hz):
                return probe.pack(probe.RETUNE, status)
            if kind == 503 and body == probe.pack(probe.RF_CLOCK, 0):
                return probe.pack(probe.RF_CLOCK, 90)
            if kind == 776:
                assert body == probe.pack(hz, 8, 12_000_000, 0)
                return bytes(4)
            assert kind == 653 and not body
            stats = bytearray(288)
            struct.pack_into("<I", stats, 12, 1)
            struct.pack_into("<I", stats, 40, hz)
            return stats

        # Stop after tuning and sample-clock readback, before DMA admission.
        stop = iter((False, True)).__next__
        meta = probe.acquire((request, None, None), hz, 1, "raw12", 0, io.BytesIO(),
                             fast_tune=enabled, lpf=7, stop=stop)
        assert meta["status"] == "stopped" and meta["lpf"] == 7
        expected = ([503] if enabled else []) + ([] if status == 0 else [776, 653]) + [503]
        assert [kind for kind, _ in calls] == expected

    # Narrowband LPF (8..11): auto gain pre-applies BQF1, retries on busy, and restores BQF1(0)
    # on early stop; manual PGA skips BQF1 pre-apply completely.
    for lpf_code, pga_code, busy_once in ((11, 0, False), (8, 0, True), (11, 50, False)):
        fcalls = []
        busy_left = 1 if busy_once else 0
        def narrow_req(kind, body=b""):
            nonlocal busy_left
            if (kind, body) == (503, b""):
                return fw.VERSION
            fcalls.append((kind, body))
            if kind == 503 and body == probe.pack(probe.RF_CLOCK, 0):
                return probe.pack(probe.RF_CLOCK, 90)
            if kind == 503 and len(body) == 8 and struct.unpack("<I", body[:4])[0] == probe.FILTER:
                if busy_left:
                    busy_left -= 1
                    return probe.pack(probe.FILTER, 2)
                return probe.pack(probe.FILTER, 0)
            if kind == 776:
                return bytes(4)
            assert kind == 653 and not body
            stats = bytearray(288)
            struct.pack_into("<I", stats, 12, 1)
            struct.pack_into("<I", stats, 40, hz)
            return stats
        if pga_code == 0:
            # Let tune + timer + BQF1 run, then abort during the AGC settle loop.
            stop_seq = iter((False, False, True)).__next__
            with patch.object(probe.time, "sleep"):
                meta = probe.acquire((narrow_req, None, None), hz, 1, "raw12", 0, io.BytesIO(),
                                     pga=pga_code, lpf=lpf_code, timer=lambda _: (1_000_000, 1_000_000), stop=stop_seq)
            assert meta["status"] == "stopped" and meta["lpf"] == lpf_code
            bqf_args = [struct.unpack("<II", b)[1] for k, b in fcalls if k == 503 and len(b) == 8 and struct.unpack("<I", b[:4])[0] == probe.FILTER]
            assert bqf_args == ([lpf_code, lpf_code, 0] if busy_once else [lpf_code, 0]), bqf_args
        else:
            stop_seq = iter((False, True)).__next__
            meta = probe.acquire((narrow_req, None, None), hz, 1, "raw12", 0, io.BytesIO(),
                                 pga=pga_code, lpf=lpf_code, timer=lambda _: (1_000_000, 1_000_000), stop=stop_seq)
            assert meta["status"] == "stopped" and meta["lpf"] == lpf_code
            assert not any(k == 503 and len(b) == 8 and struct.unpack("<I", b[:4])[0] == probe.FILTER for k, b in fcalls)


def verify_harmonic_capture(work):
    from contextlib import nullcontext
    from fractions import Fraction
    from unittest.mock import patch

    profile = iq.PROFILES["fir4"]
    fs = int(profile.rate)
    if_hz = -750_000
    seconds = Fraction(512, fs)  # 256 output samples after decimation
    phase = 2 * np.pi * 375_000 * np.arange(profile.bank_samples) / fs
    lanes = np.rint(64 * np.column_stack((np.cos(phase), np.sin(phase)))).astype("i1")
    payload = (lanes.reshape(-1, 4)[:, [0, 2, 1, 3]].view("u1") ^ 128).tobytes()

    def acquire(conn, lo, banks, name, settle_ms, output, **kwargs):
        output.write(payload)
        return dict(rate_num=fs, rate_den=1, wire_format=profile.wire_format)

    with (TemporaryDirectory(dir=work) as temp,
          patch.object(probe, "receiver", return_value=nullcontext((None, None, None))),
          patch.object(probe, "check_clock", return_value=(1_000_000, 1_000_000)),
          patch.object(probe, "acquire", side_effect=acquire) as capture):
        for order, hz, expected_lo, band in (
            (3, 1_503_400_000, 501_383_333, "UHF"),
            (5, 1_503_400_000, 300_830_000, "VHF"),
            (7, 7 * iq.BAND3_START + if_hz, iq.BAND3_START, "UHF"),
            (9, 9 * iq.FREQ_MAX + if_hz, iq.FREQ_MAX, "UHF"),
            (11, 2_402_000_000, 218_431_818, "VHF"),
        ):
            directory = Path(temp) / str(order)
            argv = ["pxs1ud-iq", "harmonic", str(hz), str(directory), "--order", str(order),
                    "--if-hz", str(if_hz), "--seconds", str(seconds)]
            with patch.object(sys, "argv", argv):
                probe.main()
            assert capture.call_args.args[1] == expected_lo
            meta = json.loads((directory / "rf.sigmf-meta").read_text())
            assert meta["captures"][0]["core:frequency"] == hz
            assert meta["global"]["core:description"].startswith(f"{band} LO {expected_lo} Hz,")
            samples = np.fromfile(directory / "rf.sigmf-data", dtype="<c8")
            assert len(samples) == 256
            peak_hz = np.abs(np.fft.fft(samples)).argmax() * (fs // 2) / len(samples)
            assert peak_hz == (375_000 if order in (3, 7, 11) else 1_125_000)

        directory = Path(temp) / "invalid"
        for lo in (iq.FREQ_MIN - 1, iq.FREQ_MAX + 1):
            with np.testing.assert_raises_regex(ValueError, "lockable LO"):
                probe.harmonic_capture(3 * lo + if_hz, 3, if_hz, seconds, directory)
        for order in (0, 4, 13):
            with np.testing.assert_raises_regex(ValueError, "harmonic order"):
                probe.harmonic_capture(1_503_400_000, order, if_hz, seconds, directory)


def verify_archives(work):
    rng = np.random.default_rng(12)
    for name, p in iq.PROFILES.items():
        fmt = p.wire_format
        limit = 1 << (p.bit_depth - 1)
        lanes = rng.integers(-limit, limit, (p.bank_samples, 2), dtype="<i2" if fmt == iq.XOR24_12BIT else "i1")
        if fmt == iq.XOR24_12BIT:
            payload = xor24(lanes)
        elif fmt == iq.SIGNED_ROTATED:
            payload = rotated_pairs(lanes)
        else:
            payload = (lanes.reshape(-1, 4)[:, [0, 2, 1, 3]].view("u1") ^ 128).tobytes()
        with TemporaryDirectory(dir=work) as temp:
            directory = Path(temp)
            (directory/p.filename).write_bytes(payload)
            clock = 184_000_000 if name == "full12" else p.sysclk
            rate = iq.Fraction(clock, 15 * p.decim)
            meta = dict(version=fw.VERSION.decode(), status="ok", hz=0, profile=name, banks=1,
                        received=1, overrun=0, wire_format=fmt,
                        effective_sysclk_hz=clock, rate_num=rate.numerator, rate_den=rate.denominator)
            manifest = directory/"capture.json"
            for version in ("ISDB-IQ29", "ISDB-IQ28", "ISDB-IQ27", "ISDB-IQ26", "ISDB-IQ25", "ISDB-IQ24", "ISDB-IQ23"):
                if name == "full13":
                    continue
                if name == "raw20" and version not in ("ISDB-IQ26", "ISDB-IQ27", "ISDB-IQ28", "ISDB-IQ29"):
                    continue
                if name == "full1p05" and version == "ISDB-IQ23":
                    continue
                manifest.write_text(json.dumps(dict(meta, version=version)))
                assert iq.recording_metadata(directory)["profile"] == name
            manifest.write_text(json.dumps(meta))
            archive = directory/"decoded.npz"
            iq.decode(directory, archive)
            with np.load(archive) as rec:
                assert np.array_equal(rec["iq"].view("<f4").reshape(-1, 2), lanes)
                assert (rec["rate_num"], rec["rate_den"]) == (rate.numerator, rate.denominator)
                assert rec["nominal_sample_rate"] == float(p.rate)
            for bad in (dict(meta, wire_format=(fmt + 1) % 3), dict(meta, wire_format=3), dict(meta, version="ISDB-IQ22")):
                manifest.write_text(json.dumps(bad))
                with np.testing.assert_raises(ValueError):
                    iq.recording_metadata(directory)


def verify_fir_outputs(samples, down, taps, up=1, average_shift=0):
    from scipy.signal import upfirdn

    wide = samples.dtype.itemsize == 2
    full_scale = 2048 if wide else 128
    length = (len(samples)*up + down-1) // down
    acc = upfirdn(taps, samples, up, down, axis=0)[:length].astype("i4")
    shift = (11 if wide else 7) + average_shift
    rounded = (acc + (1 << (shift-1))) >> shift
    if up == 1 and 1 < down <= 10:
        assert rounded.min() < -32768 and rounded.max() > 32767
    s16 = rounded.clip(-32768, 32767).astype("i2")
    f32 = acc.astype("f4") * np.float32(1 / ((32768 << average_shift) * full_scale))
    if wide:
        u8 = ((s16.astype("i4") >> 8) + 128).astype("u1")
    else:
        biased = ((acc >> average_shift) + 16384) // 32768 + 128
        if up == 1 and 1 < down <= 10:
            assert biased.min() < 0 and biased.max() > 255
        u8 = biased.clip(0, 255).astype("u1")
    lib = iq.native("qam")
    lib.iq_to_cs16_decim.argtypes = lib.iq_to_float_decim.argtypes
    lib.iq_to_cs16_decim.restype = ctypes.c_size_t
    group = 4 if wide else 2
    cuts = [0, 1, 2, group, 2*group, 1023, 1024, 1024+group, 2052]
    for blocks in ([samples], np.split(samples, cuts)):
        cs, cf, uc = (iq.IQDecimator(down, up=up) for _ in range(3))
        seen = start = 0
        for block in blocks:
            seen += len(block)
            end = (seen*up + down-1) // down
            lanes = block.astype("<i2", copy=False).tobytes() if wide else block.tobytes()
            out = np.empty(((len(block)*up + down-1) // down, 2), dtype="i2")
            n = lib.iq_to_cs16_decim(cs.state, lanes, out.ctypes.data, len(block), wide)
            assert n == end - start and out[:n].tobytes() == s16[start:end].tobytes()
            if len(block) % group:
                floats = np.empty(out.shape, dtype="f4")
                size = lib.iq_to_float_decim(cf.state, lanes, floats.ctypes.data, len(block), wide)
                assert size == 8*n and floats[:n].tobytes() == f32[start:end].tobytes()
            else:
                payload, fmt = ((xor24(block), iq.XOR24_12BIT) if wide else
                                (rotated_pairs(block), iq.SIGNED_ROTATED))
                assert cf.complex_float(payload, fmt) == f32[start:end].tobytes()
            assert uc.convert(lanes, wide) == u8[start:end].tobytes()
            start = end


def verify_rational_fir(up, down, narrow, wide):
    # Isolate successive impulses far enough apart for the FIR to settle.
    # The period is coprime to down, so every prototype tap is observed once.
    period = ((64 + up-1) // up) * down + 1
    impulses = np.zeros((period * down, 2), dtype="i1")
    impulses[::period, 0] = -128
    out = np.empty((period * up, 2), dtype="f4")
    fir = iq.IQDecimator(down, up=up)
    size = fir.lib.iq_to_float_decim(fir.state, impulses.ctypes.data, out.ctypes.data, len(impulses), 0)
    assert size == out.nbytes and not out[:, 1].any()
    impulse = np.empty(len(out), dtype="f8")
    impulse[np.arange(len(out)) * down % len(out)] = -out[:, 0]
    average_shift = 3 if down > 12*up else 0
    taps = impulse * (32768 << average_shift)
    assert np.array_equal(taps, taps.astype("i4"))
    phases = up << average_shift
    for phase in range(phases):
        assert taps[phase::phases].sum() == 32768
    f = np.fft.rfftfreq(65536)
    response = abs(np.fft.rfft(impulse.reshape(-1, up), 65536, axis=0))
    pass_db = 20*np.log10(response[f <= .4*up/down])
    ripple = pass_db.max() - pass_db.min()
    rejection = -20*np.log10(response[f >= .5*up/down].max())
    assert ripple < .1 and rejection >= 58, (up, down, ripple, rejection)
    print(f"FIR {up}/{down}: ripple {ripple:.3f} dB, rejection {rejection:.1f} dB")
    for lanes in (narrow, wide):
        verify_fir_outputs(lanes, down, taps, up, average_shift)


def verify_rtl_dsp():
    from scipy.signal import freqz
    rtl = rtl_tcp

    rng = np.random.default_rng(78)
    wide = rng.integers(-2048, 2048, (16384, 2), dtype=np.int16)
    wide[:512] = [-2048, 2047]
    wide[512:1024] = [2047, -2048]
    samples = (wide >> 4).astype("i1")
    lib = iq.native("qam")
    state = ctypes.create_string_buffer(lib.iq_decimator_size())
    assert len(state) <= 65536
    for up, down in ((0, 1), (1, 0), (2, 1), (65, 128), (1, 129)):
        assert lib.iq_decimator_init_rational(state, up, down) != 0
    assert lib.iq_decimator_init_rational(state, 140, 320) == 0
    assert iq.resampling_ratio(140, 320) == (7, 16)
    for rate, up, down in ((210000, 7, 80), (420000, 7, 40), (840000, 7, 20),
                           (1050000, 7, 16), (2100000, 7, 8), (1024000, 32, 75), (2048000, 64, 75)):
        if rate not in (210000, 1050000):
            assert wire.resolve_rate(rate) == (rate, "full2p4", up, down)
        verify_rational_fir(up, down, samples, wide)
    for factor in range(1, iq.MAX_FACTOR + 1):
        if 1_050_000 % factor == 0:
            rate = 1_050_000 // factor
            assert wire.resolve_rate(rate) == (rate, "full1p05", 1, factor)
    verify_rational_fir(1, 128, samples, wide)
    verify_rational_fir(3, 127, samples, wide)
    assert wire.resolve_rate(2625000) == (2625000, "fir4", 7, 16)
    assert rtl.rates.tuned_ratio(1_000_000, iq.Fraction(6_800_000)) == iq.Fraction(5, 34)
    assert rtl.rates.tuned_ratio(1_234_567, iq.Fraction(6_800_000)) is None
    for factor in range(1, 11):
        if factor == 1:
            for lanes in (samples, wide):
                verify_fir_outputs(lanes, factor, np.array([32768], dtype="i4"))
            continue
        n = 56 * factor
        taps = np.sinc(.9 / factor * (np.arange(n+1) - n/2)) * np.blackman(n+1)
        taps = np.rint(32768 * taps / taps.sum()).astype("i4")
        taps[n//2] += 32768-taps.sum()
        l1 = np.abs(taps).sum()
        assert taps.sum() == 32768 and np.abs(taps).max() <= 32767
        assert max(2048 * l1 + 1024, 128 * l1 + (128 << 15) + 16384) <= np.iinfo(np.int32).max
        for lanes in (samples, wide):
            verify_fir_outputs(lanes, factor, taps)
        f, h = freqz(taps / 32768, worN=32768, fs=1)
        ripple = max(abs(20*np.log10(abs(h[f<=.4/factor]))))
        stop_db = -20*np.log10(max(abs(h[f>=.5/factor])))
        assert ripple < .1 and stop_db >= 45, (factor, ripple, stop_db)
        print(f"FIR /{factor}: Q15 L1 {l1}, passband ±{ripple:.3f} dB, rejection {stop_db:.1f} dB")
    assert {r for r, (p, _) in rtl.RATES.items() if p == "full2p4"} == {
        2_400_000, 1_200_000, 800_000, 600_000, 480_000, 400_000, 300_000, 240_000}
    for rate, (name, factor) in rtl.RATES.items():
        profile = iq.PROFILES[name]
        fmt = profile.wire_format
        is_wide = fmt == iq.XOR24_12BIT
        if is_wide:
            payload = xor24(wide)
            assert iq.unpack_iq(payload, fmt) == wide.astype("<i2").tobytes()
        elif fmt == iq.SIGNED_ROTATED:
            payload = rotated_pairs(samples)
            assert iq.unpack_iq(payload, fmt) == samples.tobytes()
        else:
            payload = (samples.reshape(-1,4)[:,[0,2,1,3]].view("u1") ^ 128).tobytes()
            assert iq.unpack_iq(payload, fmt) == samples.tobytes()
        frame_size = profile.frame_banks(0) * profile.bank_bytes
        frames = [memoryview(bytearray(payload[i:i+frame_size])) for i in range(0, len(payload), frame_size)]
        convert = iq.IQDecimator(factor).cu8_converter(profile)
        expected = iq.IQDecimator(factor).convert(iq.unpack_iq(payload, fmt), is_wide)
        assert b"".join(bytes(convert(frame)) for frame in frames) == expected
        start = time.perf_counter()
        for _ in range(96):
            for frame in frames:
                convert(frame)
        throughput = 96*len(samples)/(time.perf_counter()-start)
        print(f"u8 {rate} samples/s: {throughput/1e6:.1f} input Msps")
        assert throughput > rate*factor, (rate, throughput)


def verify_rtl_protocol():
    from contextlib import nullcontext
    from unittest.mock import patch
    import fcntl
    import queue
    import socket
    import termios
    import threading
    rtl = rtl_tcp
    argv = ["pxs1ud-rtl-tcp", "--lpf", "7", "--port", "0", "--iq-port", "0"]
    with (patch.object(sys, "argv", argv), patch.dict(os.environ, PXS1UD_SDR_RTL_PPM="6.66"),
          patch.object(rtl.signal, "signal"), patch.object(rtl, "serve") as serve,
          patch.object(probe, "receiver", return_value=nullcontext((lambda _: fw.VERSION, None, None)))):
        rtl.main()
        assert serve.call_args.kwargs["rtl_ppm"] == 6.66
        assert not serve.call_args.kwargs["rtl_spur_filter"]
        argv.extend(["--rtl-ppm", "-1.5", "--rtl-spur-filter"])
        rtl.main()
    assert serve.call_args.kwargs["rtl_spur_filter"]
    assert serve.call_args.kwargs["rtl_ppm"] == -1.5
    assert serve.call_args.kwargs["rtl_lpf"] == 7

    def shifted_frames(connection, hz, banks, name, timeout, output, **kwargs):
        assert hz == 93_300_000 and name == "fir4"
        kwargs["on_start"](iq.Fraction(6_800_000))
        output.write(bytes(2 * 8160))

    # At 6.8 Msps a single 8160-sample frame spans 1200 output samples.
    sender_sock, reader_sock = socket.socketpair()
    with (sender_sock, reader_sock, patch.object(probe, "receiver", return_value=nullcontext()),
          patch.object(rtl, "acquire", shifted_frames)):
        rtl.receive(rtl.Settings(frequency=93_300_000, rate=1_000_000), sender_sock, threading.Event())
        sender_sock.shutdown(socket.SHUT_WR)
        assert len(reader_sock.recv(16384, socket.MSG_WAITALL)) == 2 * 1200

    # A write may be the first indication of peer closure. Stop the producer
    # without turning a client disconnect into a USB capture failure.
    sender_sock, reader_sock = socket.socketpair()
    with (sender_sock, patch.object(probe, "receiver", return_value=nullcontext()),
          patch.object(rtl, "acquire", shifted_frames)):
        reader_sock.close()
        stop = threading.Event()
        tx = rtl.LiveSender(sender_sock, 1_000_000)
        rtl.receive(rtl.Settings(frequency=93_300_000, rate=1_000_000), sender_sock, stop, sender=tx)
        assert stop.is_set() and tx.peer_closed
        tx.reset(closing=True)
        assert (tx.sent_frames, tx.overflow_frames, tx.discarded_frames) == (0, 0, 1)

    events = queue.Queue()
    shutdown = threading.Event()
    def dc_frames(connection, hz, banks, name, timeout, output, **kwargs):
        assert name == "full1p05"
        kwargs["on_start"](iq.PROFILES[name].rate)
        frame = xor24(np.tile(np.array([1024, -1024], dtype="i2"), (400, 1)))
        output.write(frame[:300])
        output.write(frame[300:])
        bank = np.tile([512, -256], (340, 1))
        bank[:170, 0] += 320
        bank[170:, 0] -= 320
        output.write(xor24(np.tile(bank, (20, 1))))

    def capture(config, client, stop):
        assert (config.lna, config.mixer, config.lpf) == (2, 6, 1)
        assert config.spur_filter
        assert client.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY) == 1
        events.put(("tune", config.tuned, config.rate))
        if config.rate == 1_050_000:
            with (patch.object(probe, "receiver", return_value=nullcontext()),
                  patch.object(rtl, "acquire", dc_frames)):
                rtl.receive(config, client, stop)
        else:
            client.sendall(bytes((128,129)))
        stop.wait()
        events.put(("idle",))

    with socket.create_server(("127.0.0.1",0)) as listener:
        address = listener.getsockname()
        thread = threading.Thread(target=rtl.serve, args=(listener,shutdown,capture),
                                  kwargs={"rtl_lna": 2, "rtl_mixer": 6, "rtl_lpf": 1, "rtl_ppm": 6.66,
                                          "rtl_spur_filter": True})
        thread.start()
        try:
            with socket.create_connection(address,timeout=3) as c:
                assert c.recv(12,socket.MSG_WAITALL) == struct.pack(">4sII",b"RTL0",5,23)
                time.sleep(.20)  # A high-RTT first SET_FREQ must win over the 100 MHz default.
                burst = b"".join(rtl.COMMAND.pack(k,v) for k,v in
                                 [(2,2_390_000),(1,335_000_000),(5,0xfffffffe),(3,1),(4,12)])
                c.sendall(burst[:7]); c.sendall(burst[7:])
                assert events.get(timeout=3)==("tune",334_999_330,2_400_000)
                assert c.recv(2,socket.MSG_WAITALL)==bytes((128,129))
                c.sendall(rtl.COMMAND.pack(1,0) + rtl.COMMAND.pack(1,31_000_000))
                c.sendall(b"".join(rtl.COMMAND.pack(k,0) for k in (8,9,10,14)))
                time.sleep(.15)
                assert events.empty()
                c.sendall(rtl.COMMAND.pack(2, 1_050_000))
                assert events.get(timeout=3) == ("idle",)
                assert events.get(timeout=3) == ("tune", 334_999_330, 1_050_000)
                with c.makefile("rb") as reader:
                    received = reader.read(2*400)
                    filtered = reader.read(2*340*20)
                assert received == bytes((192, 64)) * 400
                assert filtered[:2] == bytes((180, 112))
                assert abs(np.frombuffer(filtered[-680:], "u1").astype(int).reshape(-1, 2) - [160, 112]).max() <= 3
                c.sendall(rtl.COMMAND.pack(1,788_000_000)+rtl.COMMAND.pack(2,14_800_000))
                assert events.get(timeout=3)==("idle",)
                assert events.get(timeout=3)==("tune",787_998_424,14_800_000)
                assert c.recv(2,socket.MSG_WAITALL)==bytes((128,129))
                c.sendall(rtl.COMMAND.pack(1,352_603_125) + rtl.COMMAND.pack(5,0))
                assert events.get(timeout=3) == ("idle",)
                assert events.get(timeout=3) == ("tune",352_605_473,14_800_000)
                assert c.recv(2,socket.MSG_WAITALL) == bytes((128,129))
                with socket.create_connection(address,timeout=3) as second:
                    second.settimeout(1)  # gr-osmosdr's read timeout
                    assert second.recv(12,socket.MSG_WAITALL) == rtl.HEADER
                    assert c.recv(1) == b""
                    assert events.get(timeout=3) == ("idle",)
                    assert second.recv(2, socket.MSG_WAITALL) == bytes((128,129))
                    assert events.get(timeout=1) == ("tune",100_000_666,2_400_000)
                assert events.get(timeout=1) == ("idle",)
        finally:
            shutdown.set()
            thread.join(4)
        assert not thread.is_alive() and events.empty()

    # Backpressure drops whole frames without failing and preserves 2-byte I/Q alignment across odd partial writes.
    class PartialSocket:
        def __init__(self, allowances):
            self.allowances = list(allowances)
            self.sent = bytearray()

        def send(self, data, flags=0):
            assert flags & socket.MSG_DONTWAIT
            if not self.allowances:
                raise BlockingIOError
            n = self.allowances.pop(0)
            if n == 0:
                raise BlockingIOError
            chunk = bytes(data[:n])
            self.sent.extend(chunk)
            return len(chunk)

    # The converter reuses one buffer. A stalled write must own its tail and
    # every queued frame until the socket accepts them, in order.
    fake = PartialSocket([1, 0, 0, 0])
    tx = rtl.LiveSender(fake, 4)
    buf = bytearray(4)
    def reuse(data):
        buf[:] = data
        return memoryview(buf)
    for chunk in (b"abcd", b"efgh", b"ijkl"):
        assert tx.send_frame(reuse, chunk)
    assert not tx.send_frame(reuse, b"mnop")
    fake.allowances.extend([3, 2, 2, 4, 4])
    assert tx.send_frame(reuse, b"qrst")
    assert bytes(fake.sent) == b"abcdefghijklqrst"
    assert (tx.sent_frames, tx.dropped_frames, tx.sent_bytes) == (4, 1, 16)

    fake = PartialSocket([3, 0, 0, 0, 1, 4])
    tx = rtl.LiveSender(fake, 1)
    calls = 0
    def payload(data):
        nonlocal calls
        calls += 1
        return data
    assert tx.send_frame(lambda: payload(b"\x01\x02\x03\x04\x05\x06")) is True
    assert bytes(fake.sent) == b"\x01\x02\x03" and calls == 1
    assert tx.send_frame(lambda: payload(b"\xaa\xbb"))
    assert not tx.send_frame(lambda: payload(b"\xcc\xdd"))  # full queue: skip conversion
    assert calls == 2
    tx.reset()  # retune discards stale tail except 1 byte needed to close the odd (I, Q) pair
    assert tx.send_frame(lambda: payload(b"\x10\x20\x30\x40")) is True
    assert bytes(fake.sent) == b"\x01\x02\x03\x04\x10\x20\x30\x40" and len(fake.sent) % 2 == 0
    assert (tx.sent_frames, tx.dropped_frames, tx.sent_bytes) == (1, 3, len(fake.sent))
    assert (tx.overflow_frames, tx.discarded_frames) == (1, 2)
    # A TCP peer with a closed receive window must leave only a bounded Send-Q.
    for rate, requested_buffer in ((1_050_000, 128 * 1024), (19_466_667, 1_946_666)):
        with socket.create_server(("127.0.0.1", 0)) as listener, socket.socket() as peer:
            peer.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8192)
            peer.connect(listener.getsockname())
            profile = iq.PROFILES[wire.RATES[rate][0]]
            frame = bytes(2 * profile.bank_samples * profile.frame_banks(0))
            def flood(settings, client, stop, sender):
                for _ in range(512):
                    sender.send_frame(lambda: frame)
                peer.shutdown(socket.SHUT_WR)
                stop.wait(1)

            with (listener.accept()[0] as sock, patch.object(rtl, "receive", flood),
                  patch.object(rtl.LOG, "warning") as warning):
                peer.sendall(rtl.COMMAND.pack(2, rate))
                rtl.session(sock, threading.Event(), flood)
                queued, = struct.unpack("i", fcntl.ioctl(sock, termios.TIOCOUTQ, bytes(4)))
                with socket.socket() as reference:
                    reference.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, requested_buffer)
                    capacity = reference.getsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF)
                assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF) == capacity
                assert 0 < queued <= capacity + len(frame), queued
                warning.assert_called_once()
                _, sent, dropped, written, overflow, discarded = warning.call_args.args
                assert 0 < sent < 512 and sent + dropped == 512
                assert overflow > 0 and discarded > 0 and dropped == overflow + discarded
                assert sent * len(frame) <= written < (sent + 1) * len(frame)
            assert peer.recv(len(rtl.HEADER), socket.MSG_WAITALL) == rtl.HEADER
            assert sum(map(len, iter(lambda: peer.recv(65536), b""))) == written
    print("rtl_tcp protocol, retune, exclusion and backpressure alignment passed")


def verify_takeover(work, isdbc_exe):
    from contextlib import ExitStack
    import queue
    import select
    import socket
    import threading

    events = queue.Queue()
    shutdown = threading.Event()
    allow_drain = threading.Event()

    def capture(settings, client, stop):
        events.put("rtl started")
        stop.wait()
        events.put("rtl stopping")
        assert allow_drain.wait(5)
        events.put("rtl drained")

    def native_capture(plan, emit, stop):
        emit(plan.header(plan.start))
        events.put(("native started", plan.lpf, plan.fast_tune, plan.pga))
        stop.wait()
        events.put("native drained")

    with (socket.create_server(("127.0.0.1", 0)) as rtl,
          socket.create_server(("127.0.0.1", 0)) as iq_port,
          TemporaryDirectory(dir=work) as directory, socket.socket(socket.AF_UNIX) as local):
        path = str(Path(directory).resolve() / "iq.sock")
        local.bind(path)
        local.listen()
        thread = threading.Thread(target=rtl_tcp.serve,
                                  args=(rtl, shutdown, capture, iq_port, native_capture, local))
        thread.start()
        try:
            with ExitStack() as clients:
                def launch(*args):
                    proc = clients.enter_context(subprocess.Popen(args, stdout=subprocess.DEVNULL,
                                                                  stderr=subprocess.PIPE))
                    clients.callback(proc.kill)
                    return proc

                first = clients.enter_context(socket.create_connection(rtl.getsockname(), timeout=3))
                assert first.recv(12, socket.MSG_WAITALL) == rtl_tcp.HEADER
                assert events.get(timeout=3) == "rtl started"
                second = clients.enter_context(wire.connect(path))
                reader = clients.enter_context(second.makefile("rb"))
                assert events.get(timeout=3) == "rtl stopping"
                assert not select.select([second], [], [], 0)[0]
                allow_drain.set()
                assert wire.record(reader)["event"] == "ready"
                assert events.get(timeout=3) == "rtl drained" and first.recv(1) == b""

                programs = [launch(sys.executable, "-m", "pxs1ud_sdr.scan", "--entropy", "--fast-tune", "--lpf", "2",
                                   "--receiver", path, "410M", "430M")]
                notice = json.loads(reader.readline())
                assert (notice["event"], notice["cause"], notice["id"]) == ("error", "preempted", 0)
                assert events.get(timeout=5) == ("native started", 2, True, 0)
                if isdbc_exe:
                    host, port = iq_port.getsockname()
                    programs.append(launch(isdbc_exe, "--channel", "435", "--endpoint", f"{host}:{port}"))
                    assert events.get(timeout=3) == "native drained"
                    assert events.get(timeout=3) == ("native started", 0, False, 0)
                last = clients.enter_context(socket.create_connection(rtl.getsockname(), timeout=3))
                assert last.recv(12, socket.MSG_WAITALL) == rtl_tcp.HEADER
                assert events.get(timeout=3) == "native drained"
                for proc in programs:
                    log = proc.communicate(timeout=3)[1]
                    assert proc.returncode == 1 and b"taken over by a newer connection" in log, log
                    assert b"Traceback" not in log, log
        finally:
            allow_drain.set()
            shutdown.set()
            thread.join(5)
        assert not thread.is_alive()


def verify_analyzer_ui():
    """Exercise the Web asset routes without acquiring a receiver."""
    from http.server import HTTPServer
    from threading import Thread
    from urllib.request import build_opener, ProxyHandler

    client = build_opener(ProxyHandler({}))
    with HTTPServer(("127.0.0.1", 0), analyzer.handler("unused")) as http:
        worker = Thread(target=http.serve_forever, kwargs={"poll_interval": 0.05})
        worker.start()
        try:
            def get(path, kind):
                with client.open(f"http://127.0.0.1:{http.server_port}/{path}", timeout=3) as response:
                    assert response.headers.get_content_type() == kind
                    return response.read().decode()

            html = get("", "text/html")
            for asset, mime in (("analyzer.js", "text/javascript"), ("analyzer.css", "text/css")):
                assert f'"/{asset}"' in html
                assert get(asset, mime) == data_path("web", asset).read_text()
        finally:
            http.shutdown()
            worker.join()
    ids = re.findall(r'\bid="([^"]+)"', html)
    assert len(ids) == len(set(ids))
    assert {"spurFilter", "spurFilterWrap"} <= set(ids) and "スプリアス除去" in html
    profiles = html.split('<select id="profile">')[1].split("</select>")[0]
    lossless = profiles.split('<optgroup label="12 bit 可逆 (XOR24)">')[1].split("</optgroup>")[0]
    assert set(re.findall(r'<option value="([^"]+)"', lossless)) == {"full12", "full13", "full1p05", "full2p4"}
    values = re.findall(r'<option value="([^"]+)"', profiles)
    spans = {str(rate) for rate, (_, factor) in wire.RATES.items() if factor > 1}
    assert len(values) == len(set(values)) and set(values) == set(iq.PROFILES) | spans
    assert re.findall(r'<option value="([^"]+)"[^>]* selected>', profiles) == ["raw12"]


def verify_spectrum_analyzer(work):
    from contextlib import ExitStack, nullcontext
    from unittest.mock import patch
    import socket
    import threading
    server = rtl_tcp

    rng = np.random.default_rng(79)

    n, fs = 4096, 12e6
    tone = 0.5 * np.exp(2j * np.pi * 1024 * np.arange(n) / n)
    plain = analyzer.Spectrum(n, fs, "raw12", False)
    corrected = analyzer.Spectrum(n, fs, "raw12", True)
    p = plain.power(tone)
    assert abs(p.sum() * fs / n - 0.25) < 1e-8 and plain.freq[p.argmax()] == fs / 4
    np.testing.assert_allclose(
        analyzer.dbfs(corrected.power(tone)[p.argmax()] / p.max()), 1.21, atol=0.02
    )
    offsets = [-5_500_000, 0, 5_500_000]
    np.testing.assert_allclose(tuning.if_gain_db("full13", offsets, 7), [-5.21, 0, -5.73])
    np.testing.assert_allclose(tuning.if_gain_db("full13", [-6.8e6, 6.8e6], 7), [-12.23, -11.62])
    for lpf, expected in [(7, [-3.85, 0, -2.97]), (5, [-8.43, 0, -7.43]), (6, [0, 0, 0])]:
        np.testing.assert_allclose(tuning.if_gain_db("raw20", offsets, lpf), expected)
        fixed = analyzer.Spectrum(n, 20e6, "raw20", True, lpf)
        grid, _, scale = spectrum.if_scale(n, 20e6, "raw20", lpf)
        np.testing.assert_array_equal(fixed.freq, grid)
        np.testing.assert_allclose(fixed.scale, scale)
        uncorrected = analyzer.Spectrum(n, 20e6, "raw20", False, lpf)
        np.testing.assert_allclose(analyzer.dbfs(scale / uncorrected.scale),
                                   -tuning.if_gain_db("raw20", grid, lpf), atol=1e-10)
    stitched = analyzer.Stitch(100, 300, 10)
    stitched.add(120, np.array([-10, 10]), np.array([0.01, 0.1]), 60)
    assert stitched.levels()[:3] == [-20, -10, None]

    calls = []

    with (patch.object(server, "_timer_bounds", None),
          patch.object(probe, "check_clock", side_effect=[(1, 2), (3, 4)]) as clock):
        assert server.qualified_clock(None) == server.qualified_clock(None) == (1, 2)
        with patch.object(probe, "acquire", side_effect=probe.ClockError("clock restore failed")):
            try:
                server.acquire()
            except probe.ClockError:
                pass
            else:
                raise AssertionError("clock error did not propagate")
        assert server.qualified_clock(None) == (3, 4) and clock.call_count == 2

    def acquire(conn, hz, banks, name, settle, out, *, stop, timer, socket_output, pga, lna, mixer, lpf, fast_tune, on_start):
        if hz == 435000000:
            assert (lna, mixer, pga, lpf, fast_tune) == (3, 5, 31, 4, False)
        if socket_output is not None:
            assert socket_output is out and json.loads(out.header(128))["n"] == 128
        calls.append((lna, mixer, pga, lpf, fast_tune))
        if hz == 166_000_000:
            raise probe.TuneUnlocked()
        profile = iq.PROFILES[name]
        on_start(profile.rate)
        if hz == 117_000_000:
            raise OSError(errno.ETIMEDOUT, "socket stream write failed")
        if not banks:
            if name == "raw14" and 120_000_000 <= hz <= 140_000_000:
                assert (lna, mixer, lpf, fast_tune) == (4, 2, 1, False)
                fs_ent = float(profile.rate)
                slice_n = max(4, round(0.011 * fs_ent / 4096)) * 4096
                noise_lanes = np.clip(np.rint(rng.standard_normal((slice_n, 2)) * 8.0), -127, 127).astype("i1")
                noise_wire = rotated_pairs(noise_lanes.view("u1"))
                f_off = 129_725_000.0 - hz
                ph = 2.0 * np.pi * f_off * np.arange(slice_n) / fs_ent
                burst_iq = noise_lanes.astype(np.float64) + np.column_stack((np.cos(ph), np.sin(ph))) * 24.0
                burst_wire = rotated_pairs(np.clip(np.rint(burst_iq), -127, 127).astype("i1").view("u1"))
                chunk_i = 0
                while not stop():
                    frame = burst_wire if chunk_i % 10 == 3 else noise_wire
                    for off in range(0, len(frame), 32768):
                        out.write(frame[off : off + 32768])
                    chunk_i += 1
                    time.sleep(0.008)
            else:
                stop_event.wait(0.01)
                while not stop():
                    time.sleep(0.005)
        else:
            sent = frame_index = 0
            while sent < banks:
                count = min(banks - sent, profile.frame_banks(frame_index))
                out.write(bytes(count * profile.bank_bytes))
                sent += count
                frame_index += 1
        return dict(
            received=banks,
            overrun=0,
            status_code=0 if banks else 5,
            version_after=fw.VERSION.decode(),
            timer_hz_bounds=[999999, 1000001],
        )

    stop_event = threading.Event()
    with (
        socket.create_server(("127.0.0.1", 0)) as rtl,
        socket.create_server(("127.0.0.1", 0)) as native,
        TemporaryDirectory(dir=work) as directory,
        socket.socket(socket.AF_UNIX) as local,
        patch.object(probe, "receiver", return_value=nullcontext(None)),
        patch.object(probe, "acquire", acquire),
    ):
        local_path = str(Path(directory) / "iq.sock")
        local.bind(local_path)
        local.listen()
        thread = threading.Thread(
            target=server.serve, args=(rtl, stop_event), kwargs={"native_listener": native, "unix_listener": local}
        )
        thread.start()
        address = native.getsockname()
        try:
            with (
                socket.create_connection(address, timeout=3) as client,
                client.makefile("rb") as reader,
            ):
                assert wire.record(reader)["event"] == "ready"

                def send(**args):
                    client.sendall(wire.line(args))

                def records():
                    result = []
                    while not result or result[-1]["event"] != "end":
                        result.append(wire.record(reader))
                    return result

                for name, profile in iq.PROFILES.items():
                    send(op="stream", profile=name, hz=435000000, banks=1, lna=3, mixer=5, pga=31, lpf=4)
                    start, data, terminal, _ = records()
                    assert start["format"] == profile.wire_format
                    assert (start["lna"], start["mixer"], start["pga"], start["lpf"]) == (3, 5, 31, 4)
                    assert len(data["data"]) == profile.bank_bytes and terminal["received"] == 1
                send(op="stream", profile="raw14", hz=411000000, id=1)
                assert wire.record(reader)["event"] == "start"
                send(op="sweep", start_hz=312000000, stop_hz=360000000, step_hz=2000000, banks=1, id=2)
                assert records()[0]["code"] == 5
                swept = records()
                assert not any(v["event"] == "skip" for v in swept)
                assert [v["hz"] for v in swept if v["event"] == "terminal"] == list(
                    range(312000000, 360000001, 2000000))
                send(op="sweep", start_hz=156000000, stop_hz=166000000, step_hz=2000000, banks=1)
                swept = records()
                assert [(v["hz"], v["reason"]) for v in swept if v["event"] == "skip"] == [
                    (166000000, "RF unlock")
                ]
                assert [v["hz"] for v in swept if v["event"] == "terminal"] == list(range(156000000,166000000,2000000))
            for _ in range(30):
                with wire.connect(local_path) as c, c.makefile("rb") as r:
                    if wire.record(r)["event"] == "ready":
                        break
                time.sleep(0.01)
            else:
                raise AssertionError("receiver did not become idle")
            events = list(analyzer.measure(local_path, dict(op="stream", profile="full12", hz=117_000_000)))
            assert [e["event"] for e in events] == ["start", "error"], events
            assert events[-1]["reason"] == str(OSError(errno.ETIMEDOUT, "socket stream write failed"))
            assert "cause" not in events[-1]
            for options in (dict(op="stream", hz=365_000_000, banks=32, iq_balance=True),
                            dict(op="sweep", clean=True, start_hz=365_000_000, stop_hz=366_000_000, dwell_s=0.005)):
                calls.clear()
                events = list(analyzer.measure(local_path, dict(options, profile="raw12", fft=4096,
                                                                lna=2, mixer=7, pga=30, lpf=7)))
                assert events[-1]["event"] == "end" and set(calls) == {(2, 7, 30, 7, options["op"] == "sweep")}
            _, win, scale = spectrum.if_scale(4096, 12e6, "raw12")
            for pga, explicit in ((0, False), (0, True), (31, False)):
                calls.clear()
                caps, skipped = sweep._capture_centers(local_path, [365_000_000], "raw12", 32,
                                                         4096, win, scale, pga=pga, lpf=2, fast_tune=explicit)
                assert caps and not skipped and calls == [(0, 0, pga, 2, explicit or pga != 0)]
            # End-to-end specan entropy mode over real native TCP protocol + persistent session stop handoff.
            ent_events = list(
                analyzer.measure(
                    f"{address[0]}:{address[1]}",
                    {
                        "op": "entropy",
                        "start_hz": 128_000_000,
                        "lna": 4,
                        "mixer": 2,
                        "lpf": 1,
                        "stop_hz": 132_000_000,
                        "fft": 4096,
                        "dwell_s": 0.15,
                        "z_threshold": 5.0,
                    },
                )
            )
            ev_names = [e["event"] for e in ent_events]
            assert ent_events[0] == {"event": "gaps", "ranges": []}
            assert ev_names[-1] == "end" and ent_events[-1].get("entropy"), ev_names
            assert any(e["event"] == "start" and e.get("entropy") and e["profile"] == "raw14" for e in ent_events)
            final_spec = [e for e in ent_events if e["event"] == "spectrum" and e.get("clean") and not e.get("provisional")]
            assert len(final_spec) == 1 and final_spec[0]["unit"] == "sigma", final_spec
            det_ev = [e for e in ent_events if e["event"] == "detections" and e.get("entropy")]
            assert len(det_ev) == 1 and any(abs(s["freq_hz"] - 129_725_000.0) < 10_000.0 for s in det_ev[0]["signals"]), det_ev
            peak_bin = round((129_725_000.0 - final_spec[0]["lo"]) / final_spec[0]["df"])
            near_peak = [v for v in final_spec[0]["db"][max(0, peak_bin - 3) : peak_bin + 4] if v is not None]
            assert near_peak and max(near_peak) >= 5.0, (peak_bin, near_peak)
        finally:
            stop_event.set()
            thread.join(3)
        assert not thread.is_alive()
    def run_recovery_case(scripts, opts):
        attempts = iter(scripts)
        with ExitStack() as stack:
            def connect(_endpoint):
                peer, client = socket.socketpair()
                stack.enter_context(peer)
                stack.enter_context(client)
                for item in next(attempts):
                    msg = dict(item)
                    payload = msg.pop("data", b"")
                    if payload:
                        msg["n"] = len(payload)
                    peer.sendall(wire.line(msg) + payload)
                peer.shutdown(socket.SHUT_WR)
                return client

            with (patch.object(wire, "connect", side_effect=connect) as connections,
                  patch.object(analyzer.time, "sleep")):
                return list(analyzer.measure("local", opts)), connections.call_count

    plan = wire.Plan.parse(dict(op="stream", profile="raw12", hz=119_100_000))
    assert plan.fast_tune is False
    start_header = plan.header(plan.start)
    for opts in [dict(op="stream", iq_balance=v) for v in (0, 1, "true", None)] + [
        dict(op="sweep", iq_balance=True), dict(op="entropy", iq_balance=True)
    ]:
        try:
            next(analyzer.measure("local", opts))
        except ValueError as exc:
            assert "iq_balance" in str(exc)
        else:
            raise AssertionError(f"accepted invalid I/Q balance setting {opts!r}")
    for opts in [dict(op="stream", spur_filter=v) for v in (0, 1, "true", None)] + [
        dict(op="sweep", spur_filter=True), dict(op="entropy", spur_filter=True)
    ]:
        try:
            next(analyzer.measure("local", opts))
        except ValueError as exc:
            assert "spur_filter" in str(exc)
        else:
            raise AssertionError(f"accepted invalid spur setting {opts!r}")

    # A tone at the raw12 bank rate must disappear in the live spectrum
    # even with audio off, and at the demodulator input with audio on.
    phase = np.arange(204) * (2j * np.pi / 204)
    bank = np.rint(60 * np.exp(phase).view("d")).astype("i1")
    frame = rotated_pairs(np.tile(bank, 64))
    script = [dict(event="ready"), start_header, dict(event="data", data=frame), dict(event="end")]
    peaks = []
    for enabled in (False, True):
        opts = dict(op="stream", profile="raw12", hz=plan.start, fft=1024, spur_filter=enabled)
        evs, _ = run_recovery_case([script], opts)
        peaks.append(max(next(e["db"] for e in evs if e["event"] == "spectrum")))
    assert peaks[0] - peaks[1] > 20, peaks
    # A finite live request may finish before the usual 4096-byte PCM
    # packet. Preserve that audio ahead of the native terminal.
    short = dict(op="stream", profile="raw20", hz=81_200_000, banks=228,
                 demod=dict(enabled=True, mode="wfm", freq_hz=80_200_000))
    header = wire.Plan.parse(short).header(short["hz"])
    payload = rotated_pairs(np.arange(54720, dtype=np.int32).astype(np.int8))
    events, _ = run_recovery_case([[dict(event="ready"), header, dict(event="data", data=payload),
                                    dict(event="terminal"), dict(event="end")]], short)
    assert [e["event"] for e in events] == ["start", "spectrum", "audio", "terminal", "end"]
    expected = demod.Demodulator(20e6, short["hz"], demod.DemodConfig.parse(short["demod"]))
    samples = iq.IQDecimator().complex_float_array(payload, header["format"])
    assert base64.b64decode(events[2]["pcm"]) == expected.process(samples)[0]
    lossless = dict(short, profile="full13", banks=152, iq_balance=True, spur_filter=True, lpf=7)
    header = wire.Plan.parse(lossless).header(lossless["hz"])
    lanes = np.arange(2 * 120 * 152).reshape(-1, 2) % 4096 - 2048
    payload = xor24(lanes)
    assert len(payload) == 54_720 and iq.unpack_iq(payload, header["format"]) == lanes.astype("<i2").tobytes()
    events, _ = run_recovery_case([[dict(event="ready"), header, dict(event="data", data=payload),
                                    dict(event="terminal"), dict(event="end")]], lossless)
    assert [e["event"] for e in events] == ["start", "spectrum", "audio", "terminal", "end"]
    assert (events[0]["span_hz"], events[0]["bit_depth"], events[0]["payload_bytes_per_second"]) == (
        13_600_000, 12, 40_800_000)
    assert base64.b64decode(events[2]["pcm"])
    audio = dict(enabled=True, mode="am", freq_hz=plan.start)
    with patch.object(demod.Demodulator, "process", return_value=(b"", 0, False)) as process:
        run_recovery_case([script], dict(opts, demod=audio))
        audio_iq = process.call_args.args[0]
        assert abs(audio_iq[0]) > .4 and not audio_iq[204:].any()
    for bad in (0, 1, "true", None):
        try:
            wire.Plan.parse(dict(op="stream", hz=119_100_000, fast_tune=bad))
        except ValueError:
            pass
        else:
            raise AssertionError(f"accepted non-boolean fast_tune {bad!r}")
    for field, maximum, validate in (("lna", 5, iq.validate_lna), ("mixer", 7, iq.validate_mixer), ("lpf", 11, iq.validate_lpf)):
        assert start_header[field] == 0
        for stage in range(maximum + 1):
            assert validate(stage) == stage
        for bad in (-1, maximum + 1, True, 1.0, "2", None):
            for parse in (validate, lambda v: wire.Plan.parse({"op": "stream", "hz": 119_100_000, field: v})):
                try:
                    parse(bad)
                except ValueError:
                    pass
                else:
                    raise AssertionError(f"accepted invalid {field} stage {bad!r}")
    overrun = {"event": "error", "reason": "device stopped: overrun, sent=2963328, stage=6"}
    queue_full = {"event": "error", "reason": "device stopped: usb_queue_full, sent=5713856, stage=0"}
    full_opts = dict(op="stream", profile="full12", hz=117_000_000, fft=4096, session="rec-test")
    full_plan = wire.Plan.parse(full_opts)
    full_stream = [{"event": "ready"}, full_plan.header(full_plan.start),
                   {"event": "data", "data": bytes(32640)}]
    for terminal, reason in (([queue_full], queue_full["reason"]), ([overrun], overrun["reason"]),
                             ([], "receiver disconnected")):
        evs, conns = run_recovery_case([full_stream + terminal, full_stream + [{"event": "end"}]], full_opts)
        assert conns == 2 and [(e["count"], e["reason"]) for e in evs if e["event"] == "recover"] == [(1, reason)]
        assert sum(e["event"] == "spectrum" for e in evs) == 2
        assert evs[-1]["event"] == "end" and not any(e["event"] == "error" for e in evs)
        assert "rec-test" not in analyzer._SESSIONS

    # Pause the consumer while sending more than the socket buffer. Preserve every
    # frame, then cancel with the producer blocked on either the socket or the FIFO.
    for fill in (False, True):
        client, peer = socket.socketpair()
        with client, peer, client.makefile("rb") as reader, analyzer._live_records(client, reader) as frames:
            peer.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
            peer.settimeout(3)
            header = wire.line(dict(event="data", n=32640))
            for i in range(32):
                peer.sendall(header + bytes([i]) * 32640)
            for i in range(32):
                assert next(frames)["data"] == bytes([i]) * 32640
            if fill:
                peer.sendall((header + bytes(32640)) * 129)
    evs_cap, conns_cap = run_recovery_case([full_stream + [overrun], full_stream + [queue_full]] * 3, full_opts)
    assert conns_cap == 6 and [e["count"] for e in evs_cap if e["event"] == "recover"] == [1, 2, 3, 4, 5]
    assert evs_cap[-1]["event"] == "error"

    sweep_opts = dict(op="sweep", profile="full12", start_hz=117_000_000, stop_hz=123_000_000,
                      step_hz=3_000_000, banks=32, fft=4096)
    for err in (overrun, queue_full):
        evs_sw, conns_sw = run_recovery_case([full_stream + [err]], sweep_opts)
        assert conns_sw == 1 and not any(e["event"] == "recover" for e in evs_sw) and evs_sw[-1] == err

    for status in ("busy", "invalid_request", "clock_error", "restore_error"):
        err = {"event": "error", "reason": f"device stopped: {status}, sent=0, stage=0"}
        events, conns = run_recovery_case([full_stream + [err]], full_opts)
        assert conns == 1 and events[-1] == err
    try:
        run_recovery_case([full_stream + [dict(queue_full, cause="preempted")]], full_opts)
    except wire.ReceiverPreempted:
        pass
    else:
        raise AssertionError("retried or ignored receiver preemption")

    # auto_lo runs short fixed-gain BQR1 probes on the open socket before continuous stream,
    # switches away from strong interference, keeps clean initial LO via hysteresis, and exits cleanly if preempted.
    rng_lo = np.random.default_rng(77)
    probe_n = 32_768
    t_pr = np.arange(probe_n, dtype=np.float64) / 12_000_000.0
    def make_probe_wire(lo_hz, target_hz, jam_amp=0.0):
        g_if = 10.0 ** (tuning.if_gain_db("raw12", float(target_hz - lo_hz)) / 20.0)
        sig = 0.015 * g_if * (rng_lo.standard_normal(probe_n) + 1j * rng_lo.standard_normal(probe_n))
        sig += 0.12 * g_if * np.exp(2j * np.pi * (target_hz - lo_hz) * t_pr)
        if jam_amp > 0.0:
            for df_j in (-8_000.0, -3_000.0, 2_700.0, 9_500.0):
                sig += jam_amp * g_if * np.exp(2j * np.pi * (target_hz - lo_hz + df_j) * t_pr)
        iq_i8 = np.clip(np.round(np.column_stack([sig.real, sig.imag]) * 127.0), -127, 127).astype("i1")
        return rotated_pairs(iq_i8)

    class ProbeSock:
        def __init__(self, target_hz, jammed_los, preempt_on=None):
            self.target_hz = target_hz
            self.jammed_los = set(jammed_los)
            self.preempt_on = preempt_on
            self.sent = []
            self.queue: deque[dict[str, Any]] = deque([{"event": "ready"}])
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def makefile(self, _mode):
            return self
        def shutdown(self, _how):
            pass
        def sendall(self, data):
            cmd = json.loads(data.decode())
            self.sent.append(cmd)
            if self.preempt_on is not None and len(self.sent) == self.preempt_on:
                self.queue.append({"event": "error", "cause": "preempted", "reason": "taken over"})
                return
            lo_hz = int(cmd["hz"])
            hdr = wire.Plan.parse(cmd).header(lo_hz)
            self.queue.append(hdr)
            if cmd.get("fast_tune"):
                jam = 0.25 if lo_hz in self.jammed_los else 0.0
                self.queue.append({"event": "data", "data": make_probe_wire(lo_hz, self.target_hz, jam)})
            else:
                self.queue.append({"event": "data", "data": bytes(4096 * 2)})
            self.queue.append({"event": "end"})

    def run_auto_lo(target_hz, init_lo, jammed_los, preempt_on=None):
        sock_obj = ProbeSock(target_hz, jammed_los, preempt_on=preempt_on)
        with (
            patch.object(wire, "connect", return_value=sock_obj),
            patch.object(wire, "record", side_effect=lambda r: r.queue.popleft() if r.queue else None),
        ):
            evs = list(analyzer.measure("dummy:1235", {
                "op": "stream", "profile": "raw12", "hz": init_lo, "fft": 4096,
                "auto_lo": True, "demod": {"enabled": True, "mode": "am", "freq_hz": target_hz},
            }))
        return evs, sock_obj.sent

    # Jammed collision initial LO (119.25 MHz) + jammed 117.0 MHz -> picks clean non-collision LO and streams with AGC.
    evs_sw_lo, sent_sw = run_auto_lo(118_100_000, 119_250_000, {119_250_000, 117_000_000})
    assert len(sent_sw) == 7 and all(c.get("fast_tune") is True and c.get("pga") == 50 for c in sent_sw[:-1]), sent_sw
    assert sent_sw[-1].get("fast_tune") is None and sent_sw[-1]["hz"] not in {119_250_000, 117_000_000}, sent_sw[-1]
    assert any(e["event"] == "start" and e["hz"] == sent_sw[-1]["hz"] for e in evs_sw_lo)
    # Clean initial LO (133.5 MHz for 128.6 MHz ATIS) -> hysteresis retains 133.5 MHz.
    _, sent_keep = run_auto_lo(128_600_000, 133_500_000, set())
    assert sent_keep[-1]["hz"] == 133_500_000, sent_keep
    # Preemption during BQR1 probe exits immediately without starting continuous stream.
    evs_pre, sent_pre = run_auto_lo(118_100_000, 119_250_000, set(), preempt_on=2)
    assert len(sent_pre) == 2 and evs_pre[-1].get("cause") == "preempted", (sent_pre, evs_pre)
    # WFM raw14 candidates for OBC 91.9 MHz include 91.50 (SD=0) and 92.25 MHz (half-step, SD=-4096).
    obc_cands = tuning._probe_lo_candidates(91_900_000, 90_750_000, "raw14", 14_800_000, mode="wfm")
    assert 91_500_000 in obc_cands and 92_250_000 in obc_cands, obc_cands
    # Narrowband analog LPF (8..11) skips wide-offset auto_lo probing so the station stays in passband.
    sock_narrow = ProbeSock(91_900_000, set())
    with (
        patch.object(wire, "connect", return_value=sock_narrow),
        patch.object(wire, "record", side_effect=lambda r: r.queue.popleft() if r.queue else None),
    ):
        evs_narrow = list(analyzer.measure("dummy:1235", {
            "op": "stream", "profile": "raw14", "hz": 91_800_000, "fft": 4096, "lpf": 11,
            "auto_lo": True, "demod": {"enabled": True, "mode": "wfm", "freq_hz": 91_900_000},
        }))
    assert len(sock_narrow.sent) == 1 and sock_narrow.sent[0]["hz"] == 91_800_000 and sock_narrow.sent[0]["lpf"] == 11
    assert any(e["event"] == "start" and e["hz"] == 91_800_000 for e in evs_narrow)

    print("native profiles, live switch, shared exclusion, sweep lock reporting, FIR, entropy UI, auto-recovery, auto-LO and spectral calibration passed")


def verify_scanner():
    nfft = 4096
    scale = np.ones(nfft)
    _, bins = spectrum.sweep_fft_grid(nfft, "raw12", 12000000, 13600000, scale)
    # A 1.7 MHz IF tone is 512 bins above DC at 13.6 Msps.
    assert isinstance(bins, np.ndarray)
    assert bins[nfft//2 + round(1700000*nfft/12000000)] == nfft//2 + 512
    assert cli.parse_freq("76M") == 76_000_000
    assert cli.parse_freq("131.81m") == 131_810_000
    assert cli.parse_freq("435000k") == 435_000_000
    assert cli.parse_freq("1.09G") == 1_090_000_000
    for bad in ("", "10M", "2000M", "abc", "100X"):
        try:
            cli.parse_freq(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"accepted invalid frequency {bad!r}")

    # Auto profile splitting uses raw14 for every k*90 MHz clock-shift zone.
    segs = tuning.split_profile_ranges(76_000_000, 380_000_000, "auto")
    assert [(a, b, p) for a, b, p in segs] == [
        (76_000_000, 83_499_999, "raw12"),
        (83_500_000, 96_500_000, "raw14"),
        (96_500_001, 174_499_999, "raw12"),
        (174_500_000, 185_500_000, "raw14"),
        (185_500_001, 264_499_999, "raw12"),
        (264_500_000, 275_500_000, "raw14"),
        (275_500_001, 354_499_999, "raw12"),
        (354_500_000, 365_500_000, "raw14"),
        (365_500_001, 380_000_000, "raw12"),
    ]

    # Dual-LO planning guarantees >=2 DC-free observations per frequency and exact grid alignment.
    fs, nfft, pb = 12_000_000.0, 8192, 4_000_000
    quantum_hz, _ = tuning.grid_quantum(fs, nfft)
    centers = tuning.plan_centers(128_000_000, 138_000_000, fs, nfft, pb, profile="raw12")
    assert len(centers) >= 4 and all(c % quantum_hz == 0 for c in centers)
    for f in range(128_000_000, 138_000_001, 100_000):
        cov = [lo for lo in centers if tuning.DC_MASK_HZ <= abs(f - lo) <= pb]
        assert len(cov) >= 2, (f, cov)

    # End-to-end synthetic Dual-LO capture test:
    # Real modulated narrowband (131.2M) & wideband (133.5M) must survive;
    # DC spike, IQ image, 3rd-harmonic LO alias (399.1M -> 4*LO-399.1), clock spurs,
    # off-grid CW spur, DMA sideband and AGC gain shift must all be rejected/handled cleanly.
    offsets = np.fft.fftshift(np.fft.fftfreq(nfft, 1.0 / fs))
    df = fs / nfft
    rng = np.random.default_rng(101)
    captures = []
    for idx, lo in enumerate(centers):
        agc_scale = 0.06 if idx % 2 else 1.0  # simulate -12 dB AGC pull-down on alternate LOs
        base_noise = 1e-8 * agc_scale
        psd = base_noise * (1.0 + 0.08 * rng.standard_normal(nfft)).clip(0.3)
        cv = np.full(nfft, 0.95, dtype=np.float64)
        f_bins = lo + offsets

        def add_signal(f0, bw_hz, snr_db, tone_cv):
            lin = base_noise * (10.0 ** (snr_db / 10.0))
            if bw_hz <= 2 * df:
                k = int(np.argmin(np.abs(f_bins - f0)))
                if abs(f_bins[k] - f0) <= df:
                    psd[max(0, k - 1) : min(nfft, k + 2)] += lin * np.array([0.25, 1.0, 0.25])[
                        max(0, 1 - k) : 3 - max(0, k + 2 - nfft)
                    ]
                    cv[k] = tone_cv
            else:
                m = np.abs(f_bins - f0) <= 0.5 * bw_hz
                psd[m] += lin
                cv[m] = tone_cv

        # Real signals (fixed RF across all LOs)
        add_signal(131_200_000.0, 18_000.0, 18.0, 0.85)
        add_signal(133_500_000.0, 180_000.0, 24.0, 1.05)
        # Unwanted artifacts:
        add_signal(float(lo), 1_500.0, 35.0, 0.05)  # DC spike
        add_signal(2.0 * lo - 133_500_000.0, 180_000.0, 17.0, 1.0)  # I/Q image of 133.5M
        add_signal(4.0 * lo - 399_095_000.0, 40_000.0, 20.0, 0.75)  # 3x LO harmonic of 399.095M
        add_signal(132_000_000.0, 1_500.0, 25.0, 0.09)  # strong clock spur
        add_signal(129_000_000.0, 1_500.0, 6.5, 0.72)  # weak jittery clock spur
        add_signal(134_123_000.0, 1_500.0, 22.0, 0.08)  # off-grid unmodulated CW spur
        add_signal(132_094_870.0, 4_000.0, 12.0, 0.80)  # DMA bank sideband of 132M clock spur
        captures.append(models.Capture(lo_hz=lo, psd=psd, t_cv=cv))

    dets, rej = sweep.analyze_captures(
        captures, 128_000_000, 138_000_000, fs, nfft, pb, bank_rate_hz=94_872.0
    )
    det_mhz = [round(d.freq_hz / 1e6, 2) for d in dets]
    assert det_mhz == [131.2, 133.5], (det_mhz, dets)
    reasons = {r.reason for r in rej}
    assert {"clock_spur", "cw_spur", "spur_sideband", "iq_image"} <= reasons, reasons
    # With --keep-cw, off-grid 134.123 MHz is kept while 129/132 MHz clock spurs stay rejected.
    dets_cw, _ = sweep.analyze_captures(
        captures, 128_000_000, 138_000_000, fs, nfft, pb, keep_cw=True, bank_rate_hz=94_872.0
    )
    assert [round(d.freq_hz / 1e6, 3) for d in dets_cw] == [131.2, 133.5, 134.123], dets_cw

    # In-band RF harmonic filtering rejects 2x harmonic of 80.2 MHz but never rejects a wide TV channel
    # because of an unrelated narrow signal at f/3.
    fm = models.Detection(80_200_000.0, 80_200_000.0, 120_000.0, 32.0, 25.0, -50.0, 1.2, 0.15, "fm/mid")
    h2 = models.Detection(160_400_000.0, 160_400_000.0, 200_000.0, 14.0, 11.0, -68.0, 1.1, 0.18, "fm/mid")
    nar = models.Detection(157_714_000.0, 157_714_000.0, 10_000.0, 30.0, 26.0, -52.0, 0.8, 0.30, "narrow")
    tv = models.Detection(473_143_000.0, 473_143_000.0, 5_600_000.0, 18.0, 15.0, -64.0, 0.9, 0.02, "wideband")
    kept, harm = artifacts.filter_rf_harmonics([fm, h2, nar, tv])
    assert [round(d.freq_hz / 1e6, 1) for d in kept] == [80.2, 157.7, 473.1]
    assert len(harm) == 1 and harm[0].reason == "rf_harmonic" and abs(harm[0].freq_hz - 160_400_000.0) < 1

    # Grid clean_dbfs flattens DC, LO ghosts and clock/CW spurs while preserving real signals.
    grid = sweep.analyze_grid(captures, 128_000_000, 138_000_000, fs, nfft, pb, bank_rate_hz=94_872.0)
    m_real = grid.dual & (np.abs(grid.freqs - 133_500_000.0) <= 50_000.0)
    m_spur = grid.dual & (np.abs(grid.freqs - 132_000_000.0) <= 2_000.0)
    m_bg = grid.dual & (np.abs(grid.freqs - 130_000_000.0) <= 100_000.0)
    bg_med = float(np.median(grid.clean_dbfs[m_bg]))
    assert float(np.max(grid.clean_dbfs[m_real]) - bg_med) > 20.0
    assert float(np.max(grid.clean_dbfs[m_spur]) - bg_med) < 2.0

    # Live PSD cleaner suppresses center DC spike and narrow CW spur while keeping modulated signal.
    n_live = 4096
    f_live = 132_000_000.0 + np.fft.fftshift(np.fft.fftfreq(n_live, 1.0 / fs))
    p_live = np.full(n_live, 1e-8, dtype=np.float64)
    cv_live = np.full(n_live, 0.95, dtype=np.float64)
    p_live[n_live // 2] = 1e-5  # DC spike (+30 dB)
    spur_k = int(np.argmin(np.abs(f_live - 133_000_000.0)))
    p_live[spur_k] = 3e-6  # +25 dB clock spur
    cv_live[spur_k] = 0.08
    m_mod = np.abs(f_live - 131_200_000.0) <= 25_000.0
    p_live[m_mod] = 1e-6  # +20 dB modulated signal
    cleaned_live = sweep.clean_live_psd(p_live, cv_live, f_live)
    assert cleaned_live[n_live // 2] < -78.0 and cleaned_live[spur_k] < -78.0
    assert float(cleaned_live[m_mod].max()) > -62.0

    # Steep analog filter skirts + narrow CW spur must not flatten the passband into a straight line.
    p_skirt = np.full(n_live, 1e-11, dtype=np.float64)
    p_skirt[:250] = 1e-14  # -30 dB analog filter skirt on both edges
    p_skirt[-250:] = 1e-14
    p_skirt[spur_k] = 1e-8  # +30 dB CW spur inside passband
    p_skirt[m_mod] = 1e-9  # +20 dB modulated signal inside passband
    cleaned_skirt = sweep.clean_live_psd(p_skirt, cv_live, f_live)
    assert cleaned_skirt[spur_k] < -105.0, cleaned_skirt[spur_k]
    assert float(cleaned_skirt[m_mod].max()) > -92.0, float(cleaned_skirt[m_mod].max())
    assert float(np.median(cleaned_skirt[400:-400])) > -115.0

    # Entropy scan mode: detects weak repeating bursts & 1-LO bursts while rejecting AGC jumps,
    # constant CW spurs, drifting SSC clocks, fixed-IF artifacts, and IQ images.
    rng = np.random.default_rng(7)
    nfft_e = 4096
    pb_e = iq.PROFILES["raw12"].scan_half_hz
    centers_e = tuning.plan_centers(126_000_000, 134_000_000, fs, nfft_e, pb_e, profile="raw12")
    offsets_e = np.fft.fftshift(np.fft.fftfreq(nfft_e, 1.0 / fs))
    k_slices = 180
    ent_caps = []
    b1_injected = False
    for lo in centers_e:
        # Gamma(16, 1) models 16-averaged Welch slices of complex AWGN.
        pwr = rng.gamma(16.0, 1.0 / 16.0, size=(k_slices, nfft_e)) * 1e-8
        rf = lo + offsets_e
        # Constant +20 dB PC clock spur at 128.0 MHz -> high H_t, must NOT trigger
        m_cw = np.abs(rf - 128_000_000.0) <= 2_000.0
        pwr[:, m_cw] += 100.0 * 1e-8
        # Drifting SSC clock at 127.0 MHz sweeping +-10 kHz with constant total channel power
        for t in range(k_slices):
            f_ssc = 127_000_000.0 + 10_000.0 * float(np.sin(2.0 * np.pi * t / 45.0))
            b_ssc = int(np.argmin(np.abs(rf - f_ssc)))
            if abs(rf[b_ssc] - f_ssc) < 3_000.0:
                pwr[t, b_ssc] += 40.0 * 1e-8
        # Fixed baseband IF internal artifact at +1.5 MHz across all LOs
        b_if = int(np.argmin(np.abs(offsets_e - 1_500_000.0)))
        pwr[10:25, b_if] += 50.0 * 1e-8
        # Real weak repeating burst at 129.725 MHz (8% duty, mean SNR ~ +1.5 dB!)
        m_real = np.abs(rf - 129_725_000.0) <= 4_500.0
        pwr[20:35, m_real] += 12.0 * 1e-8
        # Single-LO genuine burst at 131.450 MHz (active during one covering LO only) + IQ image of 129.725
        if not b1_injected and tuning.DC_MASK_HZ <= abs(131_450_000 - lo) <= pb_e:
            b1_injected = True
            m_b1 = np.abs(rf - 131_450_000.0) <= 6_000.0
            pwr[100:120, m_b1] += 25.0 * 1e-8
            m_img = np.abs(rf - (2 * lo - 129_725_000.0)) <= 4_500.0
            pwr[20:35, m_img] += 15.0 * 1e-8
            # High-duty (80%) modulated ghost appearing at 1 LO only -> rejected as lo_ghost_1lo
            m_gh1 = np.abs(rf - 132_350_000.0) <= 4_500.0
            pwr[:145, m_gh1] += (10.0 + 8.0 * np.sin(np.linspace(0, 20, 145))[:, None]) * 1e-8
        # Hardware RF LNA AGC jump (-10 dB across entire spectrum during slices 40..90)
        pwr[40:90, :] *= 0.1
        ent_caps.append(entropy.compute_entropy_capture(lo, pwr, fs, pb_e, 0.011))

    e_dets, e_rej = entropy.analyze_entropy_captures(ent_caps, 126_000_000, 134_000_000, fs, nfft_e, pb_e)
    assert len(e_dets) == 2, (e_dets, e_rej)
    assert abs(e_dets[0].freq_hz - 129_725_000.0) < 3_000.0 and e_dets[0].lo_hits >= 2
    assert abs(e_dets[1].freq_hz - 131_450_000.0) < 3_000.0 and e_dets[1].lo_hits == 1 and e_dets[1].kind == "burst_1lo"
    e_reasons = {r.reason for r in e_rej}
    assert {"clock_spur_drift", "iq_image", "lo_ghost_1lo"} <= e_reasons, e_rej
    e_strict, _ = entropy.analyze_entropy_captures(
        ent_caps, 126_000_000, 134_000_000, fs, nfft_e, pb_e, include_single_lo=False
    )
    assert len(e_strict) == 1 and abs(e_strict[0].freq_hz - 129_725_000.0) < 3_000.0, e_strict

    # High-occupancy (~92% packed 6 MHz TV OFDM with +-2 dB fading + AGC jump):
    # 3rd-percentile slice normalization keeps guard bands quiet (zero false notch hits)
    # while a genuine burst inside a guard band still triggers cleanly.
    tv_centers = tuning.plan_centers(472_000_000, 484_000_000, fs, nfft_e, pb_e, profile="raw12")
    tv_caps = []
    for lo in tv_centers:
        pwr = rng.gamma(16.0, 1.0 / 16.0, size=(k_slices, nfft_e)) * 1e-8
        rf = lo + offsets_e
        tv_fading = 100.0 * (10.0 ** (0.2 * np.sin(np.linspace(0, 6, k_slices))[:, None]))
        for ch_c in (467_143_000.0, 473_143_000.0, 479_143_000.0, 485_143_000.0, 491_143_000.0):
            m_tv = np.abs(rf - ch_c) <= 2_785_000.0
            if np.any(m_tv):
                pwr[:, m_tv] += tv_fading * rng.gamma(16.0, 1.0 / 16.0, size=(k_slices, int(m_tv.sum()))) * 1e-8
        # Genuine narrow burst in the 476.143 MHz guard band between ch13 and ch14
        m_gb_burst = np.abs(rf - 476_143_000.0) <= 5_000.0
        pwr[60:78, m_gb_burst] += 18.0 * 1e-8
        pwr[40:90, :] *= 0.1  # -10 dB AGC jump
        tv_caps.append(entropy.compute_entropy_capture(lo, pwr, fs, pb_e, 0.011))
    tv_dets, _ = entropy.analyze_entropy_captures(tv_caps, 472_000_000, 484_000_000, fs, nfft_e, pb_e)
    assert len(tv_dets) == 1 and abs(tv_dets[0].freq_hz - 476_143_000.0) < 5_000.0 and tv_dets[0].peak_snr_db > 8.0, tv_dets
    # Direct negative-SNR guard-band notch gate in Step 1:
    notch_caps = []
    for cap in tv_caps:
        z_mod = np.zeros_like(cap.z_t)
        pk_mod = np.full_like(cap.peak_snr, -3.0)
        rf = cap.lo_hz + offsets_e
        m_notch = np.abs(rf - 482_143_000.0) <= 3_000.0
        z_mod[m_notch] = 14.0
        notch_caps.append(
            models.EntropyCapture(
                lo_hz=cap.lo_hz, slices=cap.slices, dt_slice=cap.dt_slice,
                h_t=cap.h_t, z_t=z_mod, chan_z_t=z_mod, mean_psd=cap.mean_psd,
                mean_snr=pk_mod, peak_snr=pk_mod, duty=np.zeros_like(cap.duty),
            )
        )
    n_dets, n_rej = entropy.analyze_entropy_captures(notch_caps, 472_000_000, 484_000_000, fs, nfft_e, pb_e)
    assert not n_dets and any(r.reason == "guard_band_notch" for r in n_rej), (n_dets, n_rej)

    # Post-scan entropy artifact filter & wideband coalescing:
    def mk_ed(f_mhz, bw_khz, z=25.0, pk=11.0, hits=2, kind="narrow_mod"):
        return models.EntropyDetection(
            freq_hz=f_mhz * 1e6, peak_hz=f_mhz * 1e6, bw_hz=bw_khz * 1e3,
            z_t=z, z_t_max=z, h_t=0.95, chan_z_t=z * 0.6,
            mean_snr_db=pk - 4.0, peak_snr_db=pk, duty_pct=15.0,
            dbfs=-70.0, lo_hits=hits, lo_cov=max(2, hits), kind=kind,
        )

    art_in = [
        # Real FM + nearby 1-LO burst -> MUST stay separate and survive
        mk_ed(79.929, 5.4, z=90.0, hits=1, kind="burst_1lo"),
        mk_ed(80.202, 211.0, z=220.0, pk=20.0, kind="wide_mod"),
        # raw14 Band-1 PLL1/2 comb (96.5 + n*6.4076 MHz, +-128.2 / +-256.4 kHz) -> receiver_clock
        mk_ed(96.372, 5.4), mk_ed(96.501, 9.0), mk_ed(96.628, 5.4), mk_ed(96.756, 1.8),
        mk_ed(109.315, 5.4), mk_ed(115.723, 20.0), mk_ed(115.852, 19.0),
        # Real Airband / ACARS -> survive
        mk_ed(122.695, 3.6, z=95.0, hits=1, kind="burst_1lo"),
        mk_ed(131.451, 7.2, z=300.0, hits=1, kind="burst_1lo"),
        # On-chip 222 MHz SYSclk + symmetric/ripple sidebands (including 10x128 kHz) -> receiver_clock
        mk_ed(221.743, 40.0), mk_ed(221.878, 35.0), mk_ed(221.999, 30.0),
        mk_ed(222.123, 35.0), mk_ed(222.258, 40.0), mk_ed(222.639, 10.0), mk_ed(223.256, 1.8),
        # Distinct narrowband UHF channels (453 MHz) -> MUST stay separate, NOT coalesced
        mk_ed(453.446, 3.6), mk_ed(453.497, 7.2), mk_ed(453.647, 7.2), mk_ed(453.747, 5.4),
        # Unrelated signal 400 kHz below SSC comb -> survive
        mk_ed(497.500, 5.4, z=40.0),
        # Periodic 31.3 kHz PC SSC comb (499.5..499.94 MHz) + broadened 499.976 turnaround -> ssc_comb
        *(mk_ed(499.500 + i * 0.0313, 3.6) for i in range(15)),
        mk_ed(499.976, 27.0, z=105.0, pk=23.0, kind="modulated"),
        # Host PC 30 MHz crystal harmonics (+42 ppm) -> clock_harmonic
        mk_ed(570.024, 3.6), mk_ed(600.025, 3.6), mk_ed(630.027, 5.4), mk_ed(720.031, 5.4),
        # 4x222 = 888 MHz spurs ON TOP of real LTE Band 19 -> spurs rejected, LTE Band 19 coalesced!
        mk_ed(887.743, 1.8), mk_ed(888.009, 1.8), mk_ed(888.254, 15.0),
        mk_ed(888.342, 65.0, kind="wide_mod"), mk_ed(888.432, 60.0, kind="modulated"),
        mk_ed(888.534, 49.0, kind="modulated"), mk_ed(888.723, 22.0, kind="modulated"),
        # Real 920 MHz Wi-SUN -> survive
        mk_ed(926.918, 105.0, z=150.0, kind="wide_mod"),
        # LTE Band 8 45 kHz CRS pilot cluster (wider 5..14 kHz BW) -> NOT ssc_comb, coalesced to 1 wide_mod
        mk_ed(945.587, 5.4), mk_ed(945.633, 7.2), mk_ed(945.678, 3.6), mk_ed(945.718, 14.5, kind="modulated"),
        mk_ed(945.767, 9.0, kind="modulated"), mk_ed(945.813, 7.2), mk_ed(945.855, 7.2),
        mk_ed(945.901, 5.4), mk_ed(945.945, 10.8, kind="modulated"), mk_ed(945.991, 7.2),
        # LTE Band 8 fragments (~45..70 kHz irregular spacing, wider BW) -> NOT ssc_comb, coalesced to 1 wide_mod
        mk_ed(958.520, 14.0, kind="modulated"), mk_ed(958.565, 16.0, kind="modulated"),
        mk_ed(958.625, 18.0, kind="modulated"), mk_ed(958.695, 15.0, kind="modulated"),
        mk_ed(958.770, 62.0, kind="wide_mod"), mk_ed(958.880, 90.0, kind="wide_mod"),
        # Real ADS-B -> survive
        mk_ed(1090.009, 12.6, z=17.0, hits=1, kind="burst_1lo"),
    ]
    art_kept, art_rej = artifacts.filter_entropy_artifacts(art_in)
    art_reasons = {r.reason for r in art_rej}
    assert {"receiver_clock", "ssc_comb", "clock_harmonic"} <= art_reasons, art_reasons
    kept_mhz = [round(d.freq_hz / 1e6, 3) for d in art_kept]
    # All real signals preserved: 79.929, 80.202, 122.695, 131.451, 4x453M, 497.5, LTE B19 (~888.53), 926.918, LTE B8 (945.8, 958.7), 1090.009
    assert len(art_kept) == 14, (len(art_kept), kept_mhz)
    assert any(abs(d.freq_hz - 80.202e6) < 2e3 for d in art_kept), kept_mhz
    assert any(abs(d.freq_hz - 131.451e6) < 2e3 for d in art_kept), kept_mhz
    assert sum(1 for d in art_kept if 453.4e6 <= d.freq_hz <= 453.8e6) == 4, kept_mhz
    assert any(abs(d.freq_hz - 497.500e6) < 2e3 for d in art_kept), kept_mhz
    assert sum(1 for d in art_kept if 888.0e6 <= d.freq_hz <= 889.0e6 and d.kind == "wide_mod") == 1, kept_mhz
    assert any(abs(d.freq_hz - 926.918e6) < 2e3 for d in art_kept), kept_mhz
    assert sum(1 for d in art_kept if 945.5e6 <= d.freq_hz <= 946.1e6 and d.kind == "wide_mod") == 1, kept_mhz
    assert sum(1 for d in art_kept if 958.4e6 <= d.freq_hz <= 959.2e6 and d.kind == "wide_mod") == 1, kept_mhz
    assert any(abs(d.freq_hz - 1090.009e6) < 2e3 for d in art_kept), kept_mhz

    # Entropy SYSclk/2 odd half-harmonics (333/999/1221 MHz), SYSclk/5 (44.4 MHz +- n*123.7 kHz),
    # and wide-span non-channelized periodic combs (983.6 kHz) are rejected while LTE B19 (888 MHz),
    # LTE B8 45 kHz CRS (947-949 MHz), and DME (1055/1140 MHz) survive.
    ent_extra_in = [
        *(
            models.EntropyDetection(
                f * 1e6, f * 1e6, bw * 1e3, z, z, 0.95, z, pk - 4.0, pk, 100.0, -70.0, 2, 2, "wide_mod"
            )
            for f, bw, z, pk in (
                (333.024, 838.0, 36.0, 15.6),
                (998.874, 2475.0, 54.0, 16.6),
                (1220.875, 2480.0, 60.0, 18.1),
                (888.326, 1712.0, 22.0, 31.5),  # real LTE B19 on 4x222 -> keep
            )
        ),
        # k*44.4 MHz +- 123.7/247.5/371.2 kHz (3 orders: 22, 23, 26)
        *(
            mk_ed(k * 44.4 + off, 5.4, z=16.0, pk=8.0)
            for k in (22, 23, 26)
            for off in (-0.3711, -0.2474, 0.1237, 0.2474)
        ),
        # 60/61 MHz = 983.607 kHz wide-span comb (9 consecutive teeth)
        *(mk_ed(240.0 + k * (60.0 / 61.0), 10.8, z=40.0, pk=11.0) for k in range(1, 10)),
        # Real 45 kHz LTE B8 CRS cluster (must NOT be mis-grouped as 6x45=270 kHz comb)
        *(mk_ed(947.0 + k * 0.045, 7.2, z=8.0, pk=27.0) for k in range(18)),
        # Real DME 1055 & 1140 MHz -> survive
        mk_ed(1055.004, 446.0, z=31.0, pk=26.4, kind="wide_mod"),
        mk_ed(1139.921, 5.4, z=6.9, pk=5.5),
    ]
    ex_kept, ex_rej = artifacts.filter_entropy_artifacts(ent_extra_in)
    ex_reasons = {r.reason for r in ex_rej}
    assert {"receiver_clock", "periodic_comb"} <= ex_reasons, ex_reasons
    assert any(abs(d.freq_hz - 888.326e6) < 5e3 for d in ex_kept), ex_kept
    assert any(abs(d.freq_hz - 1055.004e6) < 5e3 for d in ex_kept), ex_kept
    assert any(abs(d.freq_hz - 1139.921e6) < 5e3 for d in ex_kept), ex_kept
    assert any(947.0e6 <= d.freq_hz <= 948.0e6 for d in ex_kept), ex_kept
    assert not any(abs(d.freq_hz - f * 1e6) < 200e3 for d in ex_kept for f in (333.0, 999.0, 1221.0)), ex_kept
    assert not any(abs(d.freq_hz - 976.8e6) < 500e3 for d in ex_kept), ex_kept
    assert not any(240.5e6 <= d.freq_hz <= 250.0e6 for d in ex_kept), ex_kept

    # Real-time streaming window: emits settled slices mid-scan before the final LO step,
    # holds boundary-straddling wideband signals without splitting, and diffs post-scan retractions.
    live_centers = tuning.plan_centers(120_000_000, 140_000_000, fs, nfft, pb, profile="raw12")
    assert len(live_centers) >= 6, live_centers
    off_l = np.fft.fftshift(np.fft.fftfreq(nfft, 1.0 / fs))
    live_caps = []
    for lo in live_centers:
        psd = np.full(nfft, 1e-8, dtype=np.float64)
        cv = np.full(nfft, 0.25, dtype=np.float64)
        for f_sig, bw_sig, amp in (
            (121_500_000.0, 25_000.0, 1e-5),
            (129_500_000.0, 3_000_000.0, 4e-6),
            (138_500_000.0, 25_000.0, 1e-5),
        ):
            m = np.abs((lo + off_l) - f_sig) <= 0.5 * bw_sig
            psd[m] += amp
        live_caps.append(models.Capture(lo_hz=lo, psd=psd, t_cv=cv))

    seen_steps = []
    starts = []
    orig_cap = sweep._capture_centers
    try:
        step_log = [0]

        def fake_capture(endpoint, ctrs, profile, banks, nfft_c, win, scale, *rest, on_capture=None):
            assert ctrs == live_centers
            for i, c in enumerate(live_caps):
                step_log[0] = i
                if on_capture is not None:
                    on_capture(i, c)
            step_log[0] = len(live_caps)
            return list(live_caps), []

        sweep._capture_centers = fake_capture
        live_res = sweep.scan_band(
            "unused", 120_000_000, 140_000_000, profile="raw12", nfft=nfft, probe_subharmonics=False,
            on_start=starts.append,
            on_signal=lambda s: seen_steps.append((step_log[0], s)),
        )
    finally:
        sweep._capture_centers = orig_cap

    assert len(starts) == 1 and starts[0]["lo_steps"] == len(live_centers), starts
    assert len(seen_steps) == 3, seen_steps
    assert seen_steps[0][0] < len(live_centers) - 1, seen_steps
    assert abs(seen_steps[0][1]["freq_hz"] - 121_500_000.0) < 5e3, seen_steps
    assert abs(seen_steps[1][1]["freq_hz"] - 129_500_000.0) < 20e3 and seen_steps[1][1]["bw_hz"] > 2_500_000.0, seen_steps
    assert abs(seen_steps[2][1]["freq_hz"] - 138_500_000.0) < 5e3, seen_steps
    assert cli._diff_signals([s for _, s in seen_steps], live_res["signals"]) == ([], [])

    # Entropy mode streaming emits early signal before final LO step without duplicating.
    ent_live_ctrs = tuning.plan_centers(120_000_000, 140_000_000, fs, nfft_e, pb_e, profile="raw12")
    off_el = np.fft.fftshift(np.fft.fftfreq(nfft_e, 1.0 / fs))
    rng_el = np.random.default_rng(7)
    ent_live_caps = []
    for lo in ent_live_ctrs:
        pwr = rng_el.exponential(1e-8, size=(120, nfft_e))
        for f_sig in (121_500_000.0, 138_500_000.0):
            m = np.abs((lo + off_el) - f_sig) <= 10_000.0
            if np.any(m):
                pwr[10:35, m] += 2e-6
        ent_live_caps.append(entropy.compute_entropy_capture(lo, pwr, fs, pb_e, 0.011))

    ent_seen = []
    orig_ent_cap = entropy._capture_entropy_centers
    orig_sess = entropy.ReceiverSession
    try:
        class DummySession:
            def __init__(self, *a, **kw):
                pass
            def close(self):
                pass

        ent_step = [0]

        def fake_ent_cap(endpoint, ctrs, *a, on_capture=None, **kw):
            for i, c in enumerate(ent_live_caps):
                ent_step[0] = i
                if on_capture is not None:
                    on_capture(i, c)
            ent_step[0] = len(ent_live_caps)
            return list(ent_live_caps), []

        entropy._capture_entropy_centers = fake_ent_cap
        entropy.ReceiverSession = DummySession
        ent_res = entropy.scan_entropy_band(
            "unused", 120_000_000, 140_000_000, profile="raw12", nfft=nfft_e,
            on_signal=lambda s: ent_seen.append((ent_step[0], s)),
        )
    finally:
        entropy._capture_entropy_centers = orig_ent_cap
        entropy.ReceiverSession = orig_sess

    assert len(ent_seen) == 2 and ent_seen[0][0] < len(ent_live_ctrs) - 1, ent_seen
    assert cli._diff_signals([s for _, s in ent_seen], ent_res["signals"]) == ([], [])

    # Post-scan diff tracks added & retracted signals 1-to-1 while preserving close narrowband neighbors.
    emitted_d = [
        {"freq_hz": 160_400_000.0, "bw_hz": 120_000.0},
        {"freq_hz": 453_400_000.0, "bw_hz": 6_000.0},
        {"freq_hz": 453_412_500.0, "bw_hz": 6_000.0},
    ]
    final_d = [
        {"freq_hz": 453_400_500.0, "bw_hz": 6_000.0},
        {"freq_hz": 453_412_500.0, "bw_hz": 6_000.0},
        {"freq_hz": 473_143_000.0, "bw_hz": 5_600_000.0},
    ]
    added_d, retr_d = cli._diff_signals(emitted_d, final_d)
    assert [s["freq_hz"] for s in added_d] == [473_143_000.0], added_d
    assert [s["freq_hz"] for s in retr_d] == [160_400_000.0], retr_d
    note = cli._rejection_note(
        retr_d[0],
        [{"freq_hz": 160_400_000.0, "bw_hz": 120_000.0, "reason": "rf_harmonic", "detail": "2x of 80.200 MHz"}],
    )
    assert note == "rf_harmonic: 2x of 80.200 MHz", note
    assert cli._rejection_note(retr_d[0], []) == "below final threshold"
    # Spike-under-wideband preservation: strong clock & narrow transient spikes on top of a 5.6 MHz channel
    # must not swallow the underlying TV/LTE channel.
    wb_ctrs = tuning.plan_centers(475_000_000, 484_000_000, fs, nfft, pb)
    wb_caps = []
    for lo in wb_ctrs:
        f_bins = lo + offsets
        psd = np.full(nfft, 1e-8, dtype=np.float64)
        cv = np.full(nfft, 0.95, dtype=np.float64)
        m_tv = np.abs(f_bins - 479_143_000.0) <= 2_800_000.0
        psd[m_tv] += 1e-8 * (10.0 ** 1.8)  # +18 dB TV channel
        k_clk = int(np.argmin(np.abs(f_bins - 480_000_000.0)))
        if abs(f_bins[k_clk] - 480_000_000.0) <= df:
            psd[max(0, k_clk - 1) : min(nfft, k_clk + 2)] += 1e-8 * (10.0 ** 3.6) * np.array([0.25, 1.0, 0.25])[: min(nfft, k_clk + 2) - max(0, k_clk - 1)]
            cv[k_clk] = 0.08
        k_spk = int(np.argmin(np.abs(f_bins - 478_930_000.0)))
        if abs(f_bins[k_spk] - 478_930_000.0) <= df:
            psd[max(0, k_spk - 2) : min(nfft, k_spk + 3)] += 1e-8 * (10.0 ** 3.6) * np.array([0.2, 0.5, 1.0, 0.5, 0.2])[: min(nfft, k_spk + 3) - max(0, k_spk - 2)]
            cv[k_spk] = 0.75
        wb_caps.append(models.Capture(lo_hz=lo, psd=psd, t_cv=cv))
    wb_dets, wb_rej = sweep.analyze_captures(wb_caps, 475_000_000, 484_000_000, fs, nfft, pb)
    assert any(abs(d.freq_hz - 479_143_000.0) < 250_000.0 and d.bw_hz >= 5_000_000.0 for d in wb_dets), wb_dets
    assert any(r.reason == "clock_spur" and abs(r.freq_hz - 480_000_000.0) < 2_000.0 for r in wb_rej), wb_rej

    # Non-1 MHz 0.25 MHz sub-grid AM/VOR carrier rescue vs integer-MHz clock, pure .25 MHz CW, and ultra-sharp CW.
    vor_ctrs = tuning.plan_centers(113_000_000, 117_000_000, fs, nfft, pb)
    vor_caps = []
    for lo in vor_ctrs:
        f_bins = lo + offsets
        psd = np.full(nfft, 1e-8, dtype=np.float64)
        cv = np.full(nfft, 0.95, dtype=np.float64)

        def add_tone(f0, snr_db, tcv, sb_snr_db=None):
            k = int(np.argmin(np.abs(f_bins - f0)))
            if abs(f_bins[k] - f0) <= df:
                w = np.array([0.25, 1.0, 0.25])
                lo_k, hi_k = max(0, k - 1), min(nfft, k + 2)
                psd[lo_k:hi_k] += 1e-8 * (10.0 ** (snr_db / 10.0) - 1.0) * w[lo_k - (k - 1) : 3 - ((k + 2) - hi_k)]
                cv[k] = tcv
                if sb_snr_db is not None:
                    sb_off = int(round(9_960.0 / df))
                    for sgn in (-1, 1):
                        ks = k + sgn * sb_off
                        if 0 <= ks < nfft:
                            psd[ks] += 1e-8 * (10.0 ** (sb_snr_db / 10.0) - 1.0)

        add_tone(114_750_000.0, 16.0, 0.53, sb_snr_db=5.0)  # real VOR (conc3 ~0.93, cv=0.53) -> keep
        add_tone(114_000_000.0, 16.0, 0.48, sb_snr_db=5.0)  # 1 MHz integer clock (cv=0.48 <= 0.55) -> reject
        add_tone(114_250_000.0, 16.0, 0.12)                 # pure .25 MHz clock -> reject
        add_tone(115_187_500.0, 16.0, 0.58)                 # off-grid conc3=1.00 razor CW -> reject unless keep_cw
        vor_caps.append(models.Capture(lo_hz=lo, psd=psd, t_cv=cv))
    vor_dets, _ = sweep.analyze_captures(vor_caps, 113_000_000, 117_000_000, fs, nfft, pb)
    assert [round(d.freq_hz / 1e6, 3) for d in vor_dets] == [114.75], vor_dets
    vor_dets_cw, _ = sweep.analyze_captures(vor_caps, 113_000_000, 117_000_000, fs, nfft, pb, keep_cw=True)
    assert len(vor_dets_cw) == 2 and abs(vor_dets_cw[0].freq_hz - 114_750_000.0) <= df and abs(vor_dets_cw[1].freq_hz - 115_187_500.0) <= df, vor_dets_cw

    # In-band periodic tone comb (4.042 kHz) is rejected while DME (33.3 kHz ripple) and 12.5 kHz T61 survive.
    f_tc = np.arange(140) * df
    s_comb = np.full(len(f_tc), 8.0)
    for k in range(int(f_tc[-1] / 4_042.2) + 1):
        s_comb += 9.0 * np.exp(-0.5 * ((f_tc - k * 4_042.2) / (0.65 * df)) ** 2)
    assert artifacts._detect_tone_comb(s_comb, df) is not None
    s_dme = 15.0 + 5.0 * np.cos(2.0 * np.pi * np.arange(200) * df / 33_333.0)
    assert artifacts._detect_tone_comb(s_dme, df) is None
    f_t61 = np.arange(90) * df
    s_t61 = np.full(len(f_t61), 8.0)
    for k in range(6):
        s_t61 += 12.0 * np.exp(-0.5 * ((f_t61 - k * 12_500.0) / (1.2 * df)) ** 2)
    assert artifacts._detect_tone_comb(s_t61, df) is None

    # Cross-band artifact filtering: crystal harmonics, SSC comb, wide-span periodic comb, broadband odd LO aliases.
    def mk_det(f_hz, bw_hz, snr_db=15.0, kind="narrow"):
        return models.Detection(f_hz, f_hz, bw_hz, snr_db, snr_db - 2.0, -65.0, 0.9, 0.3, kind)

    scan_art_in = [
        # 32 MHz (-5 ppm) and 12 MHz (+0 ppm) and 25 MHz (+12 ppm) crystal harmonic series
        mk_det(288_000_000.0 * (1 - 5e-6), 4_000.0),
        mk_det(320_000_000.0 * (1 - 5e-6), 4_000.0),
        mk_det(640_000_000.0 * (1 - 5e-6), 6_000.0),
        mk_det(84_000_000.0, 3_000.0),
        mk_det(240_000_000.0, 20_000.0),
        mk_det(264_000_000.0, 3_000.0),
        mk_det(350_000_000.0 * (1 + 12e-6), 8_000.0),
        mk_det(375_000_000.0 * (1 + 12e-6), 12_000.0),
        mk_det(550_000_000.0 * (1 + 12e-6), 10_000.0),
        # Wide-span 983.607 kHz comb (7 teeth with consecutive pairs) + half-step real signal + distant pair
        *[mk_det(105_000_000.0 + k * 983_607.0, 12_000.0, 14.0) for k in (0, 1, 2, 3, 5, 8, 12)],
        mk_det(105_000_000.0 + 4.5 * 983_607.0, 18_000.0, 16.0),
        mk_det(105_000_000.0 + 700 * 983_607.0, 20_000.0, 12.0),
        mk_det(105_000_000.0 + 701 * 983_607.0, 20_000.0, 12.0),
        # Narrowband 64.675 kHz video sideband comb (6 teeth) vs real 25 kHz-spaced 18 kHz MCA channels
        *[mk_det(380_000_000.0 + k * 64_675.0, 2_200.0, 13.0) for k in (0, 1, 2, 4, 5, 7)],
        *[mk_det(851_000_000.0 + k * 25_000.0, 18_000.0, 20.0) for k in range(6)],
        # Strong merged wideband TV/LTE bands causing 3x LO alias at 163.2 MHz, vs FM, strong wideband,
        # and a strong real 155.77 MHz TDMA cluster sitting under 5x LTE B28 (conversion-loss guard).
        mk_det(488_000_000.0, 36_000_000.0, 25.0, "wideband"),
        mk_det(780_000_000.0, 20_000_000.0, 32.6, "wideband"),
        mk_det(163_200_000.0, 1_400_000.0, 11.0, "wideband"),
        mk_det(163_500_000.0, 120_000.0, 11.0, "fm/mid"),
        mk_det(168_000_000.0, 1_400_000.0, 22.0, "wideband"),
        mk_det(155_770_000.0, 516_000.0, 23.7, "fm/mid"),
    ]
    art_plans = [(tuning.plan_centers(152_000_000, 172_000_000, fs, nfft, pb), pb)]
    sa_kept, sa_rej = artifacts.filter_scan_artifacts(scan_art_in, lo_plans=art_plans)
    sa_reasons = {r.reason for r in sa_rej}
    assert {"clock_harmonic", "periodic_comb", "ssc_comb", "lo_harmonic_3x"} <= sa_reasons, sa_reasons
    sa_kept_f = sorted(round(d.freq_hz / 1e6, 3) for d in sa_kept)
    expected_kept = sorted(
        [
            round((105_000_000.0 + 4.5 * 983_607.0) / 1e6, 3),
            round((105_000_000.0 + 700 * 983_607.0) / 1e6, 3),
            round((105_000_000.0 + 701 * 983_607.0) / 1e6, 3),
            *[round((851_000_000.0 + k * 25_000.0) / 1e6, 3) for k in range(6)],
            155.77,
            163.5,
            168.0,
            488.0,
            780.0,
        ]
    )
    assert sa_kept_f == expected_kept, (sa_kept_f, expected_kept)

    print("dual-LO scanner planning, spur/ghost/image/harmonic/entropy filtering passed")


def verify_spur_filter():
    rng = np.random.default_rng(451)

    def carrier(t, f):
        return np.exp((2j * np.pi * f) * t)

    def apply(p, hz, lanes, cuts=(), *, rate=None):
        spur = iq.SpurFilter(p, p.rate if rate is None else rate, hz)
        result = []
        for part in np.split(lanes, cuts):
            buf = ctypes.create_string_buffer(part.tobytes(), 4 * len(part))
            spur.apply(buf, len(part), p.bit_depth == 12)
            result.append(np.frombuffer(buf, "<i2"))
        return np.concatenate(result).astype("f").view("F")

    for p in iq.PROFILES.values():
        period = p.bank_samples
        dtype = "<i2" if p.bit_depth == 12 else "i1"
        scale = 1 if p.bit_depth == 12 else 16
        bank = np.tile(np.array([11, -7], dtype), (period, 1))
        bank[:period//2, 0] += 40
        bank[period//2:, 0] -= 40
        bias = (11-7j) * scale
        lanes = np.tile(bank, (7, 1))
        out = apply(p, 425e6, lanes, [1, period-1, period, 2*period+7])
        assert out[0] == bias + 40*scale and np.all(out[period:] == bias)
        assert np.array_equal(out, apply(p, 425e6, lanes))
        if scale == 16:
            # The third pass subtracts half a byte-LSB learned from two banks.
            lanes[:] = 0
            lanes[period:period+period//2, 0] = 1
            lanes[period+period//2:2*period, 0] = -1
            assert apply(p, 425e6, lanes)[2*period] == -8

    # Feed the same signed-byte data through a rational FIR with and without
    # native-rate cancellation. Its explicit wide-lane equivalent is the oracle.
    p = iq.PROFILES["raw14"]
    lanes = rng.integers(-70, 70, (156 * 90, 2), dtype="i1")
    data = rotated_pairs(lanes)
    filtered = apply(p, 425e6, lanes).view("f").reshape(-1, 2)
    wire12 = xor24(filtered.astype("<i2"))
    expected = iq.IQDecimator(16, up=7).complex_float(wire12, iq.XOR24_12BIT)
    dec = iq.IQDecimator(16, up=7)
    spur = iq.SpurFilter(p, p.rate, 425e6)
    assert b"".join(dec.complex_float(data[j:j+500], p.wire_format, spur=spur)
                    for j in range(0, len(data), 500)) == expected
    converter = iq.IQDecimator(16, up=7).cu8_converter(p, spur=iq.SpurFilter(p, p.rate, 425e6))
    assert np.max(abs(np.frombuffer(converter(data), "u1").astype(int)
                      - (128 + 128 * np.frombuffer(expected, "f")))) < .51

    # Frequencies are independent of the implementation's PLL arithmetic.
    # Exercise both signs, an asynchronous microframe clock, and all three
    # frame harmonics plus the two sidebands around the bank rate.
    for name, hz, clocks in (
        ("full12", 1_200_300_000, [-298828.125, 298828.125]),
        ("full13", 425_300_000, [96000 * .9999]),
        ("full1p05", 425_000_000, [249023.4375, -249023.4375]),
        ("full2p4", 425_300_000, [96000 * 1.0001, -96000 * .9999, 56000 * .9999]),
        ("raw14", 425_300_000, [96000 * .9999]),
    ):
        p = iq.PROFILES[name]
        fs = float(p.rate)
        bank = fs / p.bank_samples
        frame = bank / p.frame_banks(0)
        freqs = [bank, -2*bank, *clocks]
        if name in ("full12", "full13"):
            freqs += [frame, -2*frame, 3*frame, bank + frame, -bank + frame]
        if name == "full2p4":
            freqs += [frame]  # Straddles bins 1 and 2 in the presence of DC.
        t = np.arange(int(.18*fs)) / fs
        wanted = 123456.7
        bias = 40 - 64j
        z = bias + 160 * carrier(t, wanted)
        for f in freqs:
            z += 96 * carrier(t, f)
        z += rng.normal(size=(len(t), 2)).view("D").ravel() * 12
        scale = 1 if p.bit_depth == 12 else 16
        lanes = np.rint(z.view("d").reshape(-1, 2) / scale).astype("<i2" if scale == 1 else "i1")
        out = apply(p, hz, lanes)
        cuts = np.sort(rng.integers(len(t), size=173))
        assert np.array_equal(out, apply(p, hz, lanes, cuts)), name
        tail = slice(int(.14*fs), None)
        assert abs(out[tail].mean() - bias) < 1
        for f in [*freqs, wanted]:
            ref = carrier(t[tail], f).conj()
            db = 20*np.log10(abs(np.mean(out[tail]*ref) / np.mean(z[tail]*ref)))
            assert (abs(db) < .5 if f == wanted else db < -20), (name, f, db)

    p = iq.PROFILES["full2p4"]
    # Only the first of these 8 kHz multiples belongs to the USB grid.
    # None coincides with an internal clock or bank harmonic at this LO.
    t = np.arange(480000) / float(p.rate)
    offsets = (256000, 264000, 400000, 1000000)
    z = 200 * carrier(t, np.array(offsets)[:, None]).sum(axis=0)
    out = apply(p, 425300000, np.rint(z.view("d").reshape(-1, 2)).astype("<i2"))
    for f in offsets:
        ref = carrier(t[-120000:], -f)
        db = 20*np.log10(abs(np.mean(out[-120000:]*ref) / np.mean(z[-120000:]*ref)))
        assert (db < -20 if f == 256000 else abs(db) < .5), (f, db)

    # Resolve the 72 MHz crystal harmonic and 24 kHz USB line separately
    # with a synthetic rate (3.90625 Hz/bin). The two signs put the stronger
    # USB peak first and last in FFT order. Only it should get a pole.
    fs = 64000
    t = np.arange(131072) / fs
    clock = 23986.81640625  # 72 MHz minus the quantized Band 0 LO
    z = 200 * carrier(t, 24000) + 100 * carrier(t, clock)
    lanes = np.rint((z + z.conj()).view("d").reshape(-1, 2)).astype("<i2")
    out = apply(p, 71976013, np.pad(lanes, ((0, 12800), (0, 0))), rate=fs)
    assert np.isfinite(out).all() and abs(out).max() < 1300
    assert abs(out[-1000:]).max() < 10  # no sustained ringing after the signal stops
    tail = out[len(t)-20000:len(t)]
    for sign in (-1, 1):
        usb = abs(np.mean(tail * carrier(t[-20000:], -sign * 24000)))
        nearby = abs(np.mean(tail * carrier(t[-20000:], -sign * clock)))
        assert usb < 20 and 45 < nearby < 85, (sign, usb, nearby)

    # A phase-modulated candidate is not a CW line. A different candidate
    # silent during the fit must pass when it appears, until a fresh fit.
    t = np.arange(2_400_000) / float(p.rate)
    spread = carrier(t, 96000) * np.repeat(rng.choice([-1, 1], len(t)//120), 120)
    am = carrier(t, 160000) * (1 + .6 * np.sin(2*np.pi*40*t))
    late = carrier(t, -96000) * (t > .12)
    z = 300 * spread + 400 * late + 300 * am
    lanes = np.rint(z.view("d").reshape(-1, 2)).astype("<i2")
    out = apply(p, 425e6, lanes, [15, 200_001, 2_000_002])
    assert np.array_equal(out, apply(p, 425e6, lanes))
    for ref in (spread, am, late):
        sel = slice(400000, 1600000)
        ratio = abs(np.mean(out[sel]*ref[sel].conj()) / np.mean(z[sel]*ref[sel].conj()))
        assert abs(20*np.log10(ratio)) < .5
    assert abs(np.mean(out[-120000:]*late[-120000:].conj())) < 40

    # Seventeen verified lines. Exclude 120 kHz, already a bank harmonic.
    # The weakest (8 kHz) must pass, even though it is first in bin order.
    harmonics = [k for k in range(1, 19) if k != 15]
    tones = carrier(np.arange(300) / float(p.rate), 8000 * np.array(harmonics)[:, None])
    cycle = 20 * tones[0] + 80 * tones[1:].sum(axis=0)
    lanes = np.rint(cycle.view("d").reshape(-1, 2)).astype("<i2")
    stream = np.tile(lanes, (1600, 1))
    out = apply(p, 425e6, stream)
    # Split the stream with all four pole groups active, including one-sample chunks.
    assert np.array_equal(out, apply(p, 425e6, stream, [200001, 200002, 300007, len(stream)-1]))
    amplitudes = abs(tones.conj() @ out[-30000:].reshape(-1, 300).mean(axis=0) / 300)
    assert abs(amplitudes[0] - 20) < 1 and max(amplitudes[1:]) < 8, amplitudes


def verify_iq_balance():
    # Non-vector-sized windows and calls, including single samples at both
    # ends of a window. Every split must produce the same bits in place.
    rng = np.random.default_rng(7)
    splits = [0, 1, 4, 98, 100, 101, 103, 104, 203, 512, 1002]
    lanes = rng.integers(-32768, 32768, (1003, 2), dtype=np.int16)
    raw = (lanes.astype(np.float32) / 32768).view(np.complex64).ravel()
    rate = 2020
    expected = iq.IQBalancer(rate).complex_float(raw)
    assert not np.array_equal(raw, expected)
    corrected = raw.copy()
    bal = iq.IQBalancer(rate)
    for part in np.split(corrected, splits):
        assert bal.complex_float(part, inplace=True) is part
    assert corrected.tobytes() == expected.tobytes()
    raw.flags.writeable = False
    with np.testing.assert_raises(ValueError):
        bal.complex_float(raw, inplace=True)

    def cs16(parts):
        bal = iq.IQBalancer(rate)
        func = bal.lib.iq_balance_cs16
        func.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t]
        func.restype = None
        out = lanes.copy()
        for block in np.split(out, parts):
            func(bal.state, block.ctypes.data, len(block))
        return out
    assert np.array_equal(cs16([]), cs16(splits))

    # A known gain and phase error plus a constant offset. The first 50 ms
    # train the estimator, independently of frame boundaries and input rate.
    for fs in (240_000, 2_400_000):
        n = fs // 20
        tone = np.tile(np.array([1, 1j, -1, -1j], np.complex64), n // 2)
        bias = np.complex64(.25 - .375j)
        data = tone + np.complex64(.0625 + .03125j) * tone.conj() + bias
        data.flags.writeable = False
        block = iq.IQBalancer(fs)
        parts = np.split(data, [1, 707, n-1, n+3])
        result = np.concatenate([block.complex_float(x) for x in parts])
        assert np.array_equal(result, iq.IQBalancer(fs).complex_float(data))
        assert np.array_equal(result[:n], data[:n])
        assert np.array_equal(result[n:], tone[n:] + bias)
        for unsuitable in (tone.real, np.full(n, bias)):
            block.complex_float(unsuitable)
            assert np.array_equal(block.complex_float(data[:n]), data[:n])

    # Same error in XOR24, corrected before conversion to unsigned 8 bit.
    pattern = [[1088, 32], [32, 960], [-1088, -32], [-32, -960]]
    frame = xor24(np.tile(pattern, (1500, 1)))
    convert = iq.IQDecimator(1).cu8_converter(
        iq.PROFILES["full2p4"], balance=iq.IQBalancer(2_400_000))
    for _ in range(20):
        assert bytes(convert(frame)) == bytes([196,130,130,188,60,126,126,68]) * 1500
    assert bytes(convert(frame)) == bytes([192,128,128,192,64,128,128,64]) * 1500
    clipped = xor24(np.array([[0, 2047], [0, -2048]] * 2))
    assert bytes(convert(clipped))[1::2] == bytes([255,0,255,0])


def verify_dc_removal():
    for fs in (240_000, 2_400_000):
        n = int(.15 * fs)
        t = np.arange(n)/fs
        tone = (.25 * np.exp(2j*np.pi*800*t)).astype(np.complex64)
        data = tone + np.complex64(.3-.4j)
        data.flags.writeable = False
        expected = iq.DCBlocker(fs).complex_float(data)
        dc = iq.DCBlocker(fs)
        chunks = np.split(data, [1, 412, 6663, n//2])
        assert np.array_equal(expected, np.concatenate([dc.complex_float(x) for x in chunks]))
        assert np.max(abs(expected[n//2:] - tone[n//2:])) < .003
        # Sampling time, rather than packet count or sample count, sets the decay.
        step = np.zeros(n, np.complex64)
        step[n//2:] = 1-1j
        result = iq.DCBlocker(fs).complex_float(step)
        assert abs(result[n//2 + round(65536*fs/2400000)] - (1-1j)/np.e) < .001

    for wide, dtype, limit in [(False, 'i1', 128), (True, '<i2', 2048)]:
        lanes = np.tile([limit-1, -limit], (100,1)).astype(dtype)
        lanes[-1] = [-limit, limit-1]
        dc = iq.DCBlocker(2400000)
        dc.lib.iq_dc_remove(dc.state, lanes.ctypes.data, len(lanes), wide)
        assert not lanes[:-1].any() and tuple(lanes[-1]) == (-limit, limit-1)
    frame = bytes([200,200,30,30] * 32)
    rtl = iq.IQDecimator(1).cu8_converter(iq.PROFILES["fir4"], dc=iq.DCBlocker(6000000))
    assert bytes(rtl(frame)) == bytes([128])*len(frame)
    rtl = iq.IQDecimator(1).cu8_converter(iq.PROFILES["full2p4"], dc=iq.DCBlocker(2400000))
    # Both signs of a sub-half-LSB variation round to the centre code.
    small = np.tile([3,-3,-3,3], (128,1)).astype('<i2').reshape(-1,2)
    assert bytes(rtl(xor24(small))) == bytes([128])*small.size

    # A receiver spur must not capture AFC. Preserve a real, off-centre AM carrier.
    fs = 240000
    t = np.arange(fs//4)/fs
    z = (.6 + .15*np.exp(2j*np.pi*800*t)).astype(np.complex64)
    params = dict(enabled=True, mode="am", freq_hz=128_600_000)
    cfg = demod.DemodConfig.parse(params)
    d = demod.Demodulator(fs, cfg.freq_hz, cfg)
    for enabled in (True, False, True):
        d.reconfigure(demod.DemodConfig.parse(dict(params, dc_remove=enabled)))
        for x in np.array_split(z, 25):
            d.process(x)
        assert d._am_sync is not None and d._am_sync._afc_locked
        assert abs(d._am_sync._afc_hz - (800 if enabled else 0)) < 5
    print("streaming I/Q DC rejection, saturation and AM carrier tracking passed")


def verify_channelizer():
    rng = np.random.default_rng(32)
    for rate, d, offset in ((240000, 1, 42321), (480000, 2, -73000),
                             (2400000, 10, 0), (20000000, 83, -1000123)):
        # Span both cumulative and constant-step DC tracking. Include an
        # incomplete last group and split in both halves of the overlap.
        n = rate // 25 + 7
        z = (rng.normal(0, .1, n) + 1j*rng.normal(0, .1, n) + .35-.23j).astype(np.complex64)
        for dc in (False, True):
            x = iq.DCBlocker(rate).complex_float(z) if dc else z
            mixed = x * np.exp((-2j * np.pi * offset / rate) * np.arange(n))
            if d == 1:
                reference = mixed
            else:
                w = np.hanning(2*d)
                w /= w.sum()
                blocks = mixed[:n//d*d].reshape(-1, d)
                reference = blocks @ w[d:]
                reference[1:] += blocks[:-1] @ w[:d]
            whole = iq.Channelizer(rate, d, offset, dc).process(z)
            np.testing.assert_allclose(whole, reference, rtol=0, atol=5e-7)
            channel = iq.Channelizer(rate, d, offset, dc)
            chunks = np.split(z, [0, 1, d, d+1, 2*d, 277, n//2, n-3])
            split = np.concatenate([channel.process(x) for x in chunks])
            assert split.tobytes() == whole.tobytes()

    # A biased AM receiver should lose its own DC, retaining the carrier
    # translated to DC, even after the full DC observation interval.
    t = np.arange(800000) / 20e6
    am = (.4-.3j + (.2+.05*np.cos(2*np.pi*1000*t))*np.exp(2j*np.pi*1e6*t)).astype(np.complex64)
    carrier = iq.Channelizer(20e6, 83, 1e6, True).process(am)
    assert abs(carrier[-3000:].mean() - .2) < .002

    # A frequency-only retune continues the oscillator at its current phase.
    channel = iq.Channelizer(240000, 1, 13000, False)
    channel.process(np.ones(17, np.complex64))
    channel.tune(-7000, False, reset_dc=False)
    got = channel.process(np.ones(100, np.complex64))
    ref = np.exp(-2j*np.pi*(17*13000 - np.arange(100)*7000)/240000)
    np.testing.assert_allclose(got, ref, rtol=0, atol=1e-7)

    # The view is borrowed. The bytes interface must stay immutable.
    converter = iq.IQDecimator()
    payload = rotated_pairs(np.arange(128, dtype=np.int8))
    saved = converter.complex_float(payload, iq.SIGNED_ROTATED)
    view = converter.complex_float_array(payload, iq.SIGNED_ROTATED)
    assert isinstance(saved, bytes) and view.tobytes() == saved
    assert view.dtype == np.complex64 and view.flags.writeable
    again = converter.complex_float_array(bytes(len(payload)), iq.SIGNED_ROTATED)
    assert np.shares_memory(view, again) and not view.any() and any(saved)


def verify_wfm_filters():
    # Compare the transposed FIRs and discriminator with the original causal
    # convolution, including integer-group and fractional audio timing.
    for fs, decim in ((240000, 5), (20000000/83, 0)):
        step = fs / demod.AUDIO_RATE
        scale = fs / (2*np.pi*100000)
        t = np.arange(10003) / fs
        z = (.3*np.exp(1j*(2*np.pi*3000*t + 50*np.sin(2*np.pi*1000*t)))).astype(np.complex64)
        channel = demod._fir_lowpass(90000, fs, 49)
        audio = demod._fir_lowpass(15000, fs, 49)
        deemph = demod._deemph_fir(50)
        y = np.convolve(z, channel)[:len(z)]
        phase = np.angle(y*np.conj(np.r_[np.complex64(1), y[:-1]]))
        low = np.convolve(phase*scale, audio)[:len(z)]
        if decim:
            mono = low[:len(low)//decim*decim:decim]
        else:
            mono = demod._LinearResampler(fs, demod.AUDIO_RATE, np.float32).process(low)
        ref = np.convolve(mono, deemph)[:len(mono)]
        args = channel, audio, deemph, step, decim, scale
        result, power = iq.WFM(*args).process(z)
        np.testing.assert_allclose(result, ref, atol=2e-6, rtol=0)
        np.testing.assert_allclose(power, np.mean(abs(y)**2), rtol=1e-6)
        block = iq.WFM(*args)
        chunks = np.split(z, [0, 1, 4, 6, 57, 309, 2461, 10000])
        assert np.concatenate([block.process(chunk)[0] for chunk in chunks]).tobytes() == result.tobytes()


def verify_demodulator():
    def tone_snr_db(pcm_bytes, target_hz, fs_au=demod.AUDIO_RATE):
        x = np.frombuffer(pcm_bytes, dtype="<i2").astype(np.float64) / 32768.0
        x = x[len(x) // 4 :]  # skip initial filter transient
        win = np.hanning(len(x))
        sp = np.abs(np.fft.rfft((x - x.mean()) * win)) ** 2
        fr = np.fft.rfftfreq(len(x), 1.0 / fs_au)
        pk = float(sp[(fr >= target_hz - 80) & (fr <= target_hz + 80)].max())
        bg = float(np.median(sp[(fr >= 400) & (fr <= 4000) & (np.abs(fr - target_hz) > 250)]))
        return 10.0 * np.log10(max(pk, 1e-24) / max(bg, 1e-24))

    # 1. WFM at both integer-decim 12.0 Msps and fractional-resamp 14.8 Msps.
    for fs_in in (12_000_000.0, 14_800_000.0):
        n = int(0.08 * fs_in)
        t = np.arange(n, dtype=np.float64) / fs_in
        f_off = -1_000_000.0
        # 1 kHz audio tone with +-50 kHz FM deviation
        phi = 2.0 * np.pi * f_off * t + (50_000.0 / 1_000.0) * np.sin(2.0 * np.pi * 1_000.0 * t)
        z = (0.3 * np.exp(1j * phi)).astype(np.complex64)
        cfg = demod.DemodConfig.parse(dict(enabled=True, mode="wfm", freq_hz=80_200_000))
        d = demod.Demodulator(fs_in, 81_200_000, cfg)
        pcm = b"".join(d.process(chunk)[0] for chunk in np.array_split(z, 6))
        snr = tone_snr_db(pcm, 1_000.0)
        assert snr > 35.0, (fs_in, snr)

    # 2. NFM (1 kHz tone, +-3 kHz dev @ 6 Msps).
    fs_in = 6_000_000.0
    n = int(0.10 * fs_in)
    t = np.arange(n, dtype=np.float64) / fs_in
    phi = 2.0 * np.pi * 400_000.0 * t + (3_000.0 / 1_000.0) * np.sin(2.0 * np.pi * 1_000.0 * t)
    z = (0.2 * np.exp(1j * phi)).astype(np.complex64)
    cfg = demod.DemodConfig.parse(dict(enabled=True, mode="nfm", freq_hz=433_400_000))
    d = demod.Demodulator(fs_in, 433_000_000, cfg)
    pcm, lvl, opened = d.process(z)
    assert opened and lvl > -30.0 and tone_snr_db(pcm, 1_000.0) > 30.0

    # 3. AM (synchronous carrier-tracking, default 6 kHz BW, 1 kHz tone @ 2.4 Msps) + squelch gate check.
    fs_in = 2_400_000.0
    n = int(0.12 * fs_in)
    t = np.arange(n, dtype=np.float64) / fs_in
    env = 0.1 * (1.0 + 0.7 * np.sin(2.0 * np.pi * 1_000.0 * t))
    z = (env * np.exp(2j * np.pi * (-500_000.0) * t)).astype(np.complex64)
    cfg = demod.DemodConfig.parse(dict(enabled=True, mode="am", freq_hz=128_500_000, squelch_db=-80.0))
    assert cfg.bw_hz == 6_000, cfg
    d = demod.Demodulator(fs_in, 129_000_000, cfg)
    pcm, lvl, opened = d.process(z)
    assert opened and tone_snr_db(pcm, 1_000.0) > 30.0
    # Raise squelch above carrier -> must mute cleanly.
    d.reconfigure(demod.DemodConfig.parse(dict(enabled=True, mode="am", freq_hz=128_500_000, squelch_db=lvl + 10.0)))
    pcm_muted, _, opened2 = d.process(z)
    assert not opened2 and np.max(np.abs(np.frombuffer(pcm_muted, "<i2")[1024:])) == 0

    # 3b. Synchronous AM AFC tracks +-2.5 kHz crystal offsets across streaming chunks,
    # rejects strong out-of-band adjacent carriers, beats envelope AM in weak AWGN, and resets on retune.
    n_am = int(0.25 * fs_in)
    t_am = np.arange(n_am, dtype=np.float64) / fs_in
    for f_err in (800.0, -1_500.0):
        env_off = 0.1 * (1.0 + 0.6 * np.sin(2.0 * np.pi * 1_000.0 * t_am))
        z_off = (
            env_off * np.exp(2j * np.pi * (-500_000.0 + f_err) * t_am)
            + 0.4 * np.exp(2j * np.pi * (-500_000.0 + 4_500.0) * t_am)
        ).astype(np.complex64)
        d_off = demod.Demodulator(fs_in, 129_000_000, demod.DemodConfig.parse(dict(enabled=True, mode="am", freq_hz=128_500_000)))
        pcm_off = b"".join(d_off.process(chunk)[0] for chunk in np.array_split(z_off, 25))
        assert d_off._am_sync is not None
        assert abs(d_off._am_sync._afc_hz - f_err) < 8.0, (f_err, d_off._am_sync._afc_hz)
        assert tone_snr_db(pcm_off, 1_000.0) > 35.0, (f_err, tone_snr_db(pcm_off, 1_000.0))
    # Retuning freq_hz resets AFC state cleanly.
    d_off.reconfigure(demod.DemodConfig.parse(dict(enabled=True, mode="am", freq_hz=128_600_000)))
    assert d_off._am_sync is not None
    assert d_off._am_sync._afc_hz == 0.0 and not d_off._am_sync._afc_locked
    # Weak AWGN at +800 Hz carrier offset (2.5 kHz voice consonant tone, C/N0 = 36 dB-Hz):
    # carrier-centered Sync AM must beat uncentered 6 kHz envelope AM cleanly and stay finite on pure noise.
    rng_am = np.random.default_rng(12345)
    t48 = np.arange(int(0.5 * demod.AUDIO_RATE), dtype=np.float64) / demod.AUDIO_RATE
    sigma_w = float(np.sqrt((10.0 ** (-36.0 / 10.0)) * demod.AUDIO_RATE / 2.0))
    sig_w = (1.0 + 0.5 * np.sin(2.0 * np.pi * 2_500.0 * t48)) * np.exp(2j * np.pi * 800.0 * t48)
    z48_w = (sig_w + sigma_w * (rng_am.standard_normal(len(t48)) + 1j * rng_am.standard_normal(len(t48)))).astype(np.complex64)
    sync_w = demod._SyncAM(6_000.0)
    au_sync, _ = sync_w.process(z48_w)
    bb_env = demod._FIRState(demod._fir_lowpass(3_000.0, demod.AUDIO_RATE, 129), np.complex64)
    vf_env = demod._FIRState(demod._fir_bandpass(300.0, 3_000.0, demod.AUDIO_RATE, 129), np.float32)
    au_env = vf_env.apply(np.abs(bb_env.apply(z48_w)).astype(np.float32))
    def _wb_snr(au, ft):
        x = au[len(au) // 3 :].astype(np.float64)
        sp = np.abs(np.fft.rfft((x - x.mean()) * np.hanning(len(x)))) ** 2
        fr = np.fft.rfftfreq(len(x), 1.0 / demod.AUDIO_RATE)
        ps = float(sp[(fr >= ft - 30) & (fr <= ft + 30)].sum())
        pn = float(sp[(fr >= 100) & (fr <= 5000) & (np.abs(fr - ft) > 50)].sum())
        return 10.0 * np.log10(max(ps, 1e-24) / max(pn, 1e-24))
    snr_sync_w, snr_env_w = _wb_snr(au_sync, 2_500.0), _wb_snr(au_env, 2_500.0)
    assert abs(sync_w._afc_hz - 800.0) < 10.0 and snr_sync_w > snr_env_w + 2.0, (snr_sync_w, snr_env_w, sync_w._afc_hz)
    # Pure noise must not false-lock or emit non-finite samples.
    z48_n = (0.1 * (rng_am.standard_normal(demod.AUDIO_RATE // 2) + 1j * rng_am.standard_normal(demod.AUDIO_RATE // 2))).astype(np.complex64)
    sync_n = demod._SyncAM(6_000.0)
    au_n, _ = sync_n.process(z48_n)
    assert not sync_n._afc_locked and np.all(np.isfinite(au_n))

    # 3c. Adaptive asymmetric sideband Sync-AM suppresses USB-only, LSB-only, and split-band interference
    # cleanly (>4.5 dB over symmetric DSB) without degrading clean DSB AM (<0.5 dB difference).
    t48_sb = np.arange(int(0.8 * demod.AUDIO_RATE), dtype=np.float64) / demod.AUDIO_RATE
    speech_sb = 0.35 * np.sin(2.0 * np.pi * 1_000.0 * t48_sb) + 0.35 * np.sin(2.0 * np.pi * 2_200.0 * t48_sb)
    am_sb = (1.0 + speech_sb).astype(np.complex128)
    w_awgn = 0.02 * (rng_am.standard_normal(len(t48_sb)) + 1j * rng_am.standard_normal(len(t48_sb)))
    def _sb_snr(au):
        x = au[len(au) // 2 :].astype(np.float64)
        sp = np.abs(np.fft.rfft((x - x.mean()) * np.hanning(len(x)))) ** 2
        fr = np.fft.rfftfreq(len(x), 1.0 / demod.AUDIO_RATE)
        ms = ((np.abs(fr - 1_000.0) <= 35.0) | (np.abs(fr - 2_200.0) <= 35.0))
        mn = (fr >= 500.0) & (fr <= 2_700.0) & (~ms)
        return 10.0 * np.log10(max(float(sp[ms].sum()), 1e-24) / max(float(sp[mn].sum()), 1e-24))
    def _run_sync_vs_dsb(z_in):
        s_ad = demod._SyncAM(6_000.0)
        au_ad = np.concatenate([s_ad.process(ch)[0] for ch in np.array_split(z_in.astype(np.complex64), 16)])
        vf_dsb = demod._FIRState(demod._fir_bandpass(300.0, 3_000.0, demod.AUDIO_RATE, 129), np.float32)
        au_dsb = vf_dsb.apply(z_in.real.astype(np.float32))
        return _sb_snr(au_ad), _sb_snr(au_dsb)
    # Clean DSB AM parity check.
    snr_clean_ad, snr_clean_dsb = _run_sync_vs_dsb(am_sb + w_awgn)
    assert snr_clean_ad > snr_clean_dsb - 0.5, (snr_clean_ad, snr_clean_dsb)
    # USB-only, LSB-only, and split-band interference (1 kHz LSB + 2.2 kHz USB).
    j_usb = sum(0.25 * np.exp(2j * np.pi * f * t48_sb) for f in (950.0, 1_450.0, 2_150.0, 2_600.0))
    j_lsb = sum(0.25 * np.exp(-2j * np.pi * f * t48_sb) for f in (950.0, 1_450.0, 2_150.0, 2_600.0))
    j_split = 0.30 * np.exp(-2j * np.pi * 900.0 * t48_sb) + 0.30 * np.exp(2j * np.pi * 2_450.0 * t48_sb)
    for label, jam in (("usb", j_usb), ("lsb", j_lsb), ("split", j_split)):
        snr_ad, snr_dsb = _run_sync_vs_dsb(am_sb + w_awgn + jam)
        assert snr_ad > snr_dsb + 4.5, (label, snr_ad, snr_dsb)

    # 3d. True Integer-N (SD=0) grid vs coarse PLL candidate grid and IF-compensated capture scoring.
    for hz_lo, int_step, cand_step, is_int in (
        (79_500_000, 750_000, 375_000, True),
        (79_125_000, 750_000, 375_000, False),
        (81_000_000, 750_000, 375_000, True),
        (81_375_000, 750_000, 375_000, False),
        (91_500_000, 1_500_000, 750_000, True),
        (92_250_000, 1_500_000, 750_000, False),
        (93_000_000, 1_500_000, 750_000, True),
        (133_500_000, 1_500_000, 750_000, True),
        (150_000_000, 1_500_000, 1_500_000, True),
        (150_750_000, 1_500_000, 1_500_000, False),
        (480_000_000, 24_000_000, 3_000_000, True),
        (483_000_000, 24_000_000, 3_000_000, False),
        (1_176_000_000, 24_000_000, 3_000_000, True),
    ):
        assert tuning._integer_n_grid_hz(hz_lo) == int_step, hz_lo
        assert tuning._lo_candidate_grid_hz(hz_lo) == cand_step, hz_lo
        assert tuning._is_integer_n_lo(hz_lo) is is_int, hz_lo
    cands_twr = tuning._probe_lo_candidates(118_100_000, 119_250_000, "raw12", 12_000_000.0, mode="am")
    assert cands_twr[0] == 119_250_000 and len(cands_twr) == 6, cands_twr
    assert all(not tuning._sel8_harmonic_collision(c) and tuning._bqr1_zone(c) == 1 for c in cands_twr[1:]), cands_twr
    assert 117_000_000 in cands_twr and 122_250_000 in cands_twr, cands_twr
    cands_60 = tuning._probe_lo_candidates(60_000_000, 60_000_000, "raw12", 12_000_000.0, mode="am")
    assert all(not tuning._sel8_harmonic_collision(c) and tuning._bqr1_zone(c) == 0 for c in cands_60[1:]), cands_60
    fm = 80_200_000
    fm_cands = tuning._probe_lo_candidates(fm, 79_875_000, "fir4", 6_000_000, mode="wfm")
    assert {81_000_000, 81_750_000} <= set(fm_cands)
    for side in (-1, 1):
        offsets = [side * (lo - fm) for lo in fm_cands[1:] if tuning._is_integer_n_lo(lo)]
        assert any(350_000 <= d <= 1_000_000 for d in offsets), fm_cands
        assert any(0.28 * 6_000_000 <= d <= 0.42 * 6_000_000 for d in offsets), fm_cands
    for edge in (84_000_000, 150_000_000, 313_000_000, 356_000_000):
        for initial in (edge - 1, edge):
            candidates = tuning._probe_lo_candidates(edge, initial, "raw14", 14_800_000)
            assert candidates[0] == initial and len(set(candidates)) == len(candidates) > 1
            assert all((lo < edge) == (initial < edge) for lo in candidates)
    # IF-rolloff compensation: flat noise attenuated by measured IF_RESPONSE at 4.9 MHz must score same as at 1.1 MHz.
    n_sc = 32_768
    z_flat = (0.02 * (rng_am.standard_normal(n_sc) + 1j * rng_am.standard_normal(n_sc))).astype(np.complex64)
    g_edge = 10.0 ** (tuning.if_gain_db("raw12", 4_900_000.0) / 20.0)
    g_mid = 10.0 ** (tuning.if_gain_db("raw12", 1_100_000.0) / 20.0)
    sc_mid, _ = tuning._score_lo_capture(z_flat * g_mid, 12_000_000.0, 117_000_000, 118_100_000, "raw12", mode="am")
    sc_edge, _ = tuning._score_lo_capture(z_flat * g_edge, 12_000_000.0, 113_200_000, 118_100_000, "raw12", mode="am")
    assert abs(sc_mid - sc_edge) < 1.5, (sc_mid, sc_edge)
    # Real carrier inside +-1.8 kHz must not inflate the score, while +-3 kHz / +-8 kHz spurs must.
    t_sc = np.arange(n_sc, dtype=np.float64) / 12_000_000.0
    z_car = (z_flat + 0.30 * np.exp(2j * np.pi * 1_100_000.0 * t_sc)).astype(np.complex64)
    z_jam = (z_flat + 0.15 * np.exp(2j * np.pi * 1_103_000.0 * t_sc) + 0.15 * np.exp(2j * np.pi * 1_108_000.0 * t_sc)).astype(np.complex64)
    sc_base, _ = tuning._score_lo_capture(z_flat, 12_000_000.0, 117_000_000, 118_100_000, "raw12", mode="am")
    sc_car, _ = tuning._score_lo_capture(z_car, 12_000_000.0, 117_000_000, 118_100_000, "raw12", mode="am")
    sc_jam, _ = tuning._score_lo_capture(z_jam, 12_000_000.0, 117_000_000, 118_100_000, "raw12", mode="am")
    assert abs(sc_car - sc_base) < 1.5 and sc_jam > sc_base + 12.0, (sc_base, sc_car, sc_jam)

    # 4. USB vs LSB sideband selectivity (+1.2 kHz vs -1.2 kHz).
    z_usb = (0.1 * np.exp(2j * np.pi * 1_200.0 * t)).astype(np.complex64)
    z_lsb = (0.1 * np.exp(-2j * np.pi * 1_200.0 * t)).astype(np.complex64)
    d_usb = demod.Demodulator(fs_in, 145_000_000, demod.DemodConfig.parse(dict(enabled=True, mode="usb", freq_hz=145_000_000)))
    pcm_pass = d_usb.process(z_usb)[0]
    d_usb2 = demod.Demodulator(fs_in, 145_000_000, demod.DemodConfig.parse(dict(enabled=True, mode="usb", freq_hz=145_000_000)))
    pcm_rej = d_usb2.process(z_lsb)[0]
    p_pass = float(np.mean(np.frombuffer(pcm_pass, "<i2")[1024:].astype(np.float64) ** 2))
    p_rej = float(np.mean(np.frombuffer(pcm_rej, "<i2")[1024:].astype(np.float64) ** 2))
    assert 10.0 * np.log10(max(p_pass, 1e-12) / max(p_rej, 1e-12)) > 25.0

    # specan automatically upgrades sel=8 profiles to raw14 in every stock k*90 MHz clock-shift zone.
    for hz_shift in (89_100_000, 178_640_625, 270_000_000, 360_000_000, 450_000_000, 720_000_000, 1_080_000_000):
        _, pl_s, fac_s, _, _ = analyzer._resolve_measure_plan(dict(op="stream", profile="raw12", hz=hz_shift))
        assert pl_s.profile == "raw14" and fac_s == 1, (hz_shift, pl_s)
        opts_d, direct, factor, _, _ = analyzer._resolve_measure_plan(dict(op="stream", profile="full2p4", hz=hz_shift))
        assert direct.profile == "full2p4" and factor == 1 and direct.lpf == 2 and opts_d["lpf"] == 2
    opts_sub, plan_sub, fac_sub, _, _ = analyzer._resolve_measure_plan(dict(op="stream", profile="raw12", subspan=3_000_000, hz=89_100_000))
    assert plan_sub.profile == "raw14" and fac_sub == iq.Fraction(15, 74) and plan_sub.lpf == 2 and opts_sub["lpf"] == 2
    _, shifted, factor, _, _ = analyzer._resolve_measure_plan(dict(op="stream", subspan=1_000_000, hz=89_100_000))
    assert shifted.profile == "raw14" and factor == iq.Fraction(5, 74)
    for rate, (name, factor) in wire.RATES.items():
        if factor == 1:
            continue
        opts, plan, fac, _, _ = analyzer._resolve_measure_plan(dict(op="stream", subspan=rate, hz=89_100_000))
        assert iq.PROFILES[plan.profile].rate * fac == rate
        if name == "full2p4":
            assert (plan.profile, fac, plan.lpf, opts["lpf"]) == (name, iq.Fraction(1, factor), 1, 1)
    opts_fir, plan_fir, _, _, _ = analyzer._resolve_measure_plan(dict(op="stream", profile="fir4", hz=81_200_000))
    assert plan_fir.profile == "fir4" and plan_fir.lpf == 4 and opts_fir["lpf"] == 4
    opts_ov, plan_ov, _, _, _ = analyzer._resolve_measure_plan(dict(op="stream", profile="raw12", subspan=1_200_000, hz=81_200_000, lpf=5))
    assert plan_ov.lpf == 5 and opts_ov["lpf"] == 5
    _, plan_ok, fac_ok, _, _ = analyzer._resolve_measure_plan(dict(op="stream", profile="raw12", hz=81_200_000))
    assert plan_ok.profile == "raw12" and fac_ok == 1 and plan_ok.lpf == 0
    _, plan_sw, _, _, _ = analyzer._resolve_measure_plan(dict(op="sweep", profile="raw12", start_hz=76_000_000, stop_hz=108_000_000, step_hz=4_000_000, banks=32, fft=4096))
    assert plan_sw.profile == "raw14" and plan_sw.banks >= 27
    # Full-band auto split never schedules any raw12 LO inside any stock sel=8 clock-shift zone.
    with np.testing.assert_raises_regex(ValueError, "too small for nfft"):
        sweep.scan_band("unused", 88_000_000, 94_000_000, dwell_s=0.00001, nfft=16384)

    full_segs = tuning.split_profile_ranges(wire.FREQ_MIN, wire.FREQ_MAX, "auto")
    assert len(full_segs) > 20
    for seg_lo, seg_hi, seg_prof in full_segs:
        p_seg = iq.PROFILES[seg_prof]
        cs = tuning.plan_centers(seg_lo, seg_hi, float(p_seg.rate), 8192, iq.PROFILES[seg_prof].scan_half_hz, profile=seg_prof)
        if seg_prof == "raw12":
            assert all(not tuning.in_sel8_shift(lo) for lo in cs), (seg_lo, seg_hi, cs)
    print("audio demodulator (WFM/NFM/AM/USB/LSB, squelch, fractional resample) passed")


def verify_standalone_samples(exe, work, name, samples, expected, multiplex, carrier=True):
    import socket

    profile = iq.PROFILES[name]
    banks = len(samples) // profile.words
    samples = samples[:banks * profile.words]
    lanes = np.column_stack((samples.real, samples.imag))
    if profile.wire_format == iq.XOR24_12BIT:
        data = xor24(np.rint(lanes * 400).clip(-2048, 2047).astype("<i2"))
    else:
        data = rotated_pairs(np.rint(lanes * 24).clip(-128, 127).astype("i1"))
    seconds = (banks - .5) * profile.words / float(profile.adc_rate)
    ts = work / "standalone.ts"
    with socket.create_server(("127.0.0.1", 0)) as listener, ts.open("wb") as out:
        listener.settimeout(10)
        endpoint = "%s:%d" % listener.getsockname()
        with subprocess.Popen([exe, "--endpoint", endpoint, "--channel", "435:0x1234" if multiplex else "435",
                               "--profile", name, "--seconds", str(seconds), "--stats"], stdout=out,
                              stderr=subprocess.PIPE) as proc:
            with listener.accept()[0] as client, client.makefile("rb") as reader:
                client.settimeout(10)
                client.sendall(wire.line(dict(event="ready")))
                for attempt in range(1 if carrier else 3):
                    plan = wire.Plan.parse(json.loads(reader.readline()))
                    assert plan.banks == banks and plan.id == 1 + attempt
                    client.sendall(wire.line(plan.header(plan.start)))
                    try:
                        for pos in range(0, len(data), 16001):
                            part = data[pos:pos + 16001]
                            client.sendall(wire.line(dict(event="data", id=plan.id, n=len(part))) + part)
                        client.sendall(wire.line(dict(event="terminal", id=plan.id, hz=plan.start,
                                                      code=0, overrun=0, received=banks)))
                        client.sendall(wire.line(dict(event="end", id=plan.id)))
                    except (BrokenPipeError, ConnectionResetError):
                        if carrier:
                            raise
            log = proc.communicate(timeout=10)[1]
            if not carrier:
                assert proc.returncode and not ts.stat().st_size and b"carrier lock failed" in log, log
                return
            assert proc.returncode == 0, log
    stats = json.loads(log.splitlines()[-1])
    output = ts.read_bytes()
    start = expected.find(output)
    assert stats["cal_retries"] == stats["rs_failed"] == stats["ring_overflows"] == 0, stats
    assert len(output) == 188 * stats["emitted_pkts"] and len(output) > (200 if multiplex else 340) * 188
    assert bool(stats["tsmf_frames"]) == multiplex and stats["tsmf_crc_err"] == 0
    assert stats["rs_clean"] and stats["rs_corrected"] and stats["rs_corrected_bytes"] > stats["rs_corrected"]
    assert start >= 0 and start % 188 == 0
    print(f"C demodulator {name} mux={multiplex}: {len(output)//188} byte-exact packets", flush=True)


def tsmf_packets(packets):
    """Alternate two transport streams, with an MPEG-2 CRC-protected map every 53 slots."""
    wanted = []
    for start in range(0, len(packets), 53):
        hdr = packets[start]
        hdr[:] = 0
        hdr[:9] = [0x47, 0, 0x2f, 0x10, 0x1a, 0x86, 0, 0xc0, 0]
        hdr[9:11], hdr[13:15] = [0x56, 0x78], [0x12, 0x34]
        hdr[73:99] = 0x12
        crc = 0xffffffff
        for byte in hdr[4:-4]:
            crc ^= int(byte) << 24
            for _ in range(8):
                crc = ((crc << 1) ^ (0x04c11db7 if crc >> 31 else 0)) & 0xffffffff
        hdr[-4:] = list(crc.to_bytes(4, "big"))
        wanted.append(packets[start+2:start+53:2].tobytes())
    return b"".join(wanted)


def verify_qam(work, isdbc_exe):
    with TemporaryDirectory(dir=work) as temp:
        scratch = Path(temp)
        for multiplex in (False, True):
            transmit_qam(isdbc_exe, scratch, multiplex)


def transmit_qam(exe, work, multiplex):
    """Independent transmit path, including ISDB-C energy dispersal and outer coding."""
    from scipy.signal import resample, lfilter

    rng = np.random.default_rng(83)
    packets = rng.integers(0,256,(600,188),dtype=np.uint8)
    packets[:, :4] = [0x47,0x1f,0xff,0x10]
    expected = tsmf_packets(packets) if multiplex else packets.tobytes()
    data = packets.copy()
    for group in data.reshape(-1,8*188):
        reg = 0xa9
        group[0] ^= 255
        for i in range(1,len(group)):
            mask = 0
            for _ in range(8):
                bit = ((reg>>13)^(reg>>14))&1
                reg = ((reg<<1)|bit)&32767
                mask = (mask<<1)|bit
            if i%188: group[i] ^= mask
    exp = [1]
    for _ in range(254):
        v = exp[-1]*2
        exp.append(v^0x11d if v>=256 else v)
    log = {v:i for i,v in enumerate(exp)}
    mul = np.array([[exp[(log[i]+log[j])%255] if i and j else 0 for j in range(256)]
                    for i in range(256)],dtype=np.uint8)
    gen = np.ones(1,dtype=np.uint8)
    for root in exp[:16]:
        gen = np.r_[gen,np.uint8(0)] ^ np.r_[np.uint8(0),mul[root,gen]]
    coded = np.pad(data,((0,0),(0,16)))
    for i in range(188):
        coded[:,i:i+17] ^= mul[coded[:,i,None],gen]
    coded[:,:188] = data
    # Exercise clean words and each correctable RS error weight on known packets.
    for weight in range(1, 9):
        coded[weight::9, 70:70 + weight] ^= np.uint8(0xa5)
    wire = np.zeros(coded.size,dtype=np.uint8)
    for branch in range(12):
        src = coded.ravel()[branch::12]
        delay=17*branch
        wire[branch::12][delay:] = src[:len(src)-delay]
    bits = np.unpackbits(wire).reshape(-1,6)
    first,second = bits[:,5]+2*bits[:,3],bits[:,4]+2*bits[:,2]
    first ^= first>>1
    second ^= second>>1
    quadrant = 0
    points = []
    transitions = ((0,1,2,3),(1,3,0,2),(2,0,3,1),(3,2,1,0))
    for a,b,diff in zip(first,second,2*bits[:,0]+bits[:,1],strict=True):
        quadrant=transitions[quadrant][diff]
        x,y=int(a)*2+1,int(b)*2+1
        if quadrant in (1,2): x,y=y,x
        points.append(complex(-x if quadrant&2 else x,-y if quadrant&1 else y))
    training = rng.choice(np.arange(-7,8,2),65536)+1j*rng.choice(np.arange(-7,8,2),65536)
    values = np.r_[training,points]/np.sqrt(42)
    up = np.zeros(len(values)*4,dtype=np.complex64)
    up[::4]=values
    t = np.arange(-80, 81) / 4
    alpha = .13
    pulse = np.empty_like(t)
    other = t != 0
    u = t[other]
    pulse[other] = (np.sin(np.pi*u*(1-alpha)) + 4*alpha*u*np.cos(np.pi*u*(1+alpha))) / (
        np.pi*u*(1-(4*alpha*u)**2))
    pulse[~other] = 1+alpha*(4/np.pi-1)
    for fs_nom, names in ((12000000, ("raw12", "full12")), (13600000, ("full13",)), (14800000, ("raw14",)),
                          (48800000 / 3, ("raw16",)), (58400000 / 3, ("raw19",)),
                          (20000000, ("raw20",))):
        length = round(len(values)*fs_nom/5274000)
        up[::4] = values
        center = np.asarray(resample(lfilter(pulse, [1.], up), length))
        t = np.arange(length)/fs_nom
        seq = rng.choice(np.arange(-7,8,2),len(values)) + 1j*rng.choice(np.arange(-7,8,2),len(values))
        up[::4] = seq/np.sqrt(42)
        adjacent = np.asarray(resample(lfilter(pulse, [1.], up), length)) * np.exp(2j*np.pi*6000000*t)
        cfo = -17000 if multiplex else 24000
        useful = center*np.exp(2j*np.pi*cfo*t)
        # A +40 ppm symbol-clock offset exercises the steady-state timing handoff.
        samples = resample(useful + .45*adjacent, round(length*1.000040))
        for name in names:
            wide = iq.PROFILES[name].wire_format == iq.XOR24_12BIT
            for wave, present in ((useful + 1.5*adjacent, True), (adjacent, False)):
                lanes = np.column_stack((np.real(wave), np.imag(wave)))
                data = np.rint(lanes*(400 if wide else 24)).astype("<i2" if wide else "i1").tobytes()
                offset = iq.qam_offset(data, iq.PROFILES[name].rate, 2 if wide else 1)
                assert abs(offset-cfo)<160 if present else np.isnan(offset), (name, offset)
            if exe is not None:
                verify_standalone_samples(exe, work, name, samples, expected, multiplex)
                if not multiplex:
                    verify_standalone_samples(exe, work, name, adjacent, b"", False, carrier=False)


def assemble(work, prefix):
    source = ROOT / "overlay"
    obj, elf, blob = (work / name for name in ("iq.o", "iq.elf", "iq.bin"))
    (work / "profiles.inc").write_text(fw.assembler_profiles())
    subprocess.run([prefix + "as", "-I", work, "-mcpu=arc700", "-o", obj, source / "isdbt_iq.S"], check=True)
    subprocess.run([prefix + "ld", "-T", source / "isdbt_iq.ld", "-o", elf, obj], check=True)
    subprocess.run([prefix + "objcopy", "-O", "binary", elf, blob], check=True)
    overlay, symbols = assemble_overlay(
        (source / "isdbt_iq.S").read_text(),
        (source / "isdbt_iq.ld").read_text(),
        fw.assembler_profiles(),
    )
    assert blob.read_bytes() == overlay == fw.overlay_bytes()
    rows = subprocess.check_output([prefix + "nm", "-n", elf], text=True).splitlines()
    gnu_symbols = {name: int(addr, 16) for addr, _, name in (r.split() for r in rows)}
    assert all(gnu_symbols[name] == addr for name, addr in symbols.items())
    return symbols


def disassemble(fd, image, symbols):
    path = f"/proc/self/fd/{fd}"

    def instructions(pc, size):
        listing = subprocess.check_output(["unidasm", str(path), "-arch", "arcompact",
            "-basepc", hex(pc), "-skip", str(pc - fw.BASE), "-count", str(size), "-norawbytes"],
            text=True, pass_fds=(fd,))
        return {int(a, 16): s for a, s in re.findall(r"(?m)^([0-9a-fA-F]+): (.+)$", listing)}

    tail = instructions(fw.TAIL, len(image) - 12 - (fw.TAIL - fw.BASE))
    for literal in fw.UHF_LNA_LITERALS:
        pc = literal - 2
        assert instructions(pc, 6)[pc].endswith(f"0x{356_000_000:08x}")
    assert instructions(0x426aa,8)[0x426aa] == "MOV r5, 0x00042c04"
    assert instructions(0x4f0c2, 2)[0x4f0c2] == "B_S 0x0004f0ce"
    assert not any(re.search(r"0x00f8[0-9a-f]{4}",op) for pc,op in tail.items() if pc < symbols["code_end"])
    assert instructions(0x466ea, 8)[0x466ea] == "JL 0x00009260"
    hooks = (("JL", "start"), ("B.", "ts_geometry"), ("MOV_S r0", "tx_done"),
             ("JL", "diag_gate"), ("B.", "fixed_ts_size"), ("B.", "demod_guard"),
             ("BEQ.", "select_503"), ("B.", "demod_tick"),
             ("B.", "select_vco_table"), ("B.", "trim_vco_table"), ("B.", "guard_gain_write"),
             ("JL", "tune_pll"))
    for (pc, size), (name, target) in zip(fw.HOOKS, hooks, strict=True):
        op = instructions(pc, size)[pc]
        assert op.startswith(name) and int(op.split("0x")[-1], 16) == symbols[target], (hex(pc), op)
    for start, end in LOOPS:
        op = tail[symbols[start]]
        assert op == f"LP (start {symbols[start] + 4:08x}, end {symbols[end]:08x})", op
    full_range = [op for pc, op in tail.items() if symbols["pack_full_range"] < pc < symbols["full_range_last"]]
    assert (len(full_range), sum(op.startswith("LD") for op in full_range),
            sum(op.startswith("ST") for op in full_range)) == (14, 4, 2), full_range
    xor_ops = [op.split()[0] for pc,op in tail.items() if symbols["pack_xor24"] < pc < symbols["xor24_last"]]
    assert len(xor_ops)==17 and xor_ops.count("LD.AB.DI")==4 and xor_ops.count("ST.AB")==3, xor_ops
    externals = set()
    for pc, op in tail.items():
        if pc >= symbols["code_end"]: break
        if re.match(r"(?:B\w*\.(?:ND|D) |B\w*_S |BL |JL )", op) and (target := re.search(r"0x([0-9a-f]{8})$", op)):
            dest = int(target[1], 16)
            if dest not in tail:
                externals.add(dest)
    assert externals == {0x445f0, 0x425c8, 0x505e4, 0x509c6, 0xb64, 0xb94, 0x10d0, 0x9260, 0x4f4c0, 0x46068, 0x4c564, 0x4dbf8, 0x47194, 0x4915a, 0x491b6, 0x4367e, 0x50d62, 0x50d54, 0x50da0, 0x440c8, 0x40dac, 0x451d4, 0x451a8, 0x453c8, 0x454ac, 0x454b0, 0x49390}, externals


LOOPS = (("pack_full_range", "full_range_last"),
         ("pack_xor24","xor24_last"), ("fir_loop", "fir_end"), ("copy_loop","copy_end"))


class Rio:
    """Execute the image, intercept ROM services and model only the DMA peripheral."""

    def __init__(self, language, image, symbols):
        import jpype

        self.lang = language
        self.space = language.getDefaultSpace()
        self.array = jpype.JClass("byte[]")
        self.inspect = jpype.JClass("ghidra.pcode.exec.PcodeExecutorStatePiece$Reason").INSPECT
        state = jpype.JClass("ghidra.pcode.exec.PcodeStateCallbacks")
        callbacks = jpype.JClass("ghidra.pcode.emu.PcodeEmulationCallbacks")
        illegal = jpype.JClass("java.lang.IllegalStateException")
        defaults = callbacks.none()
        self.hooks: dict[int, Callable[[], object]] = {}
        # The standalone p-code executor does not propagate SLEIGH globalset
        # context to LP_END. Execute the ARC loop boundary before its instruction.
        self.loop_ends = {symbols[end]: symbols[start] + 4 for start, end in LOOPS}
        self.scatter: Callable[[int], object] | None = None
        self.locked = False
        self.dma_control = []
        self.capture_writes: list[int] | None = None
        self.forbidden = (self.space.getAddress(0xf80000), self.space.getAddress(0xf8ffff))

        def written(piece, address, length, value):
            a = address.getOffset()
            if a < 0xf90000 and a+length > 0xf80000:
                raise illegal("write to excluded address range")
            if self.capture_writes is not None and (0x800000 <= a <= 0x90001c or 0xe50000 <= a < 0xf80000):
                self.capture_writes.append(a)
            if length and a < fw.LOAN_BACKUP and a + length > fw.BASE:
                raise illegal(f"write to RIO application at {a:#x}")
            if a == DMA + 0x44 and length == 4:
                self.word(DMA + 0x3c, self.word(DMA + 0x3c) & ~int.from_bytes(bytes(value), "little"))
            if a == DMA and length == 4:
                self.dma_control.append(int.from_bytes(bytes(value), "little"))

        def missing(piece, ranges, reason):
            if ranges.intersects(*self.forbidden):
                raise illegal("read from excluded address range")
            return state.NONE.readUninitialized(piece, ranges, reason)

        shared = jpype.JProxy(state, dict(dataWritten=written,
                              readUninitialized=missing))

        class Callbacks:
            def wrapFor(self, thread):
                return shared if thread is None else state.NONE

            def __getattr__(self, name):
                return getattr(defaults, name)

        self.machine = jpype.JClass("ghidra.pcode.emu.PcodeEmulator")(
            language, jpype.JProxy(callbacks, inst=Callbacks()))
        self.memory = self.machine.getSharedState()
        self.thread = self.machine.newThread()
        self.interrupt = self.machine.newThread()
        data = self.array(image[12:])
        self.memory.setVarInternal(self.space, self.array(probe.pack(fw.BASE)), len(data), data)

    def write(self, addr, data):
        self.memory.setVar(self.space.getAddress(addr), len(data), False, self.array(data))

    def read(self, addr, size):
        return bytes(self.memory.getVar(self.space.getAddress(addr), size, False, self.inspect))

    def word(self, addr, value=None):
        if value is not None:
            self.write(addr, probe.pack(value))
        return int.from_bytes(self.read(addr, 4), "little")

    def reg(self, name, value=None):
        state, reg = self.thread.getState(), self.lang.getRegister(name)
        if value is not None:
            state.setVar(reg, self.array(value.to_bytes(reg.getMinimumByteSize(), "little")))
        return int.from_bytes(bytes(state.getVar(reg, self.inspect)), "little")

    def jump(self, pc):
        self.thread.overrideCounter(self.space.getAddress(pc))

    def enter(self, pc):
        self.reg("sp", STACK)
        self.reg("blink", RETURN)
        self.jump(pc)

    def until(self, *stops, limit=210000):
        for _ in range(limit):
            pc = self.thread.getCounter().getOffset()
            if pc in self.loop_ends and self.reg("is_in_loop"):
                remaining = self.reg("lp_count") - 1
                self.reg("lp_count", remaining)
                if remaining:
                    self.jump(self.loop_ends[pc])
                    continue
                self.reg("is_in_loop", 0)
            if pc in stops:
                return pc
            self.thread.stepInstruction()
        raise AssertionError(f"CPU instruction budget exhausted at {self.thread.getCounter().getOffset():#x}")

    def callback(self, pc, descriptor=0, *, r0=0, r2=0):
        main = self.thread
        self.thread = self.interrupt
        try:
            self.enter(pc)
            self.reg("sp", STACK + 0x8000)
            self.reg("r0", r0)
            self.reg("r1", descriptor)
            self.reg("r2", r2)
            self.until(RETURN)
        finally:
            self.thread = main

    def request(self, kind, body=b""):
        packet = probe.frame(kind, body)
        self.write(PACKET - 4, b"head" + packet + b"tail")
        self.enter(0x50212)  # after stock ROM register-save prologue
        self.reg("r0", PACKET)
        while True:
            service = self.until(0x9260, 0xb64, 0xb94, 0x38c4, 0x42970,
                                 0x49dc, 0x4a08, 0xfdac, 0x444, 0x24a0, 0x265c, 0x48e4, 0x1f44,
                                 0x32c, 0x330, 0x394, 0x39c, 0x3a4, *self.hooks)
            if service in self.hooks:
                self.hooks[service]()
                self.thread.stepInstruction()
                continue
            pointer = self.reg("r0")
            if service == 0x9260:
                assert not self.locked and self.read(PACKET - 4, 4) == b"head"
                if self.read(pointer, 2) == struct.pack("<H", 693):
                    assert self.scatter
                    self.scatter(pointer)
                    self.reg("r0", 0)  # ROM callers ignore the return register.
                    self.jump(self.reg("blink"))
                    continue
                # Stock 702 sets a status word beyond its eight-byte wire header.
                if kind != 702:
                    assert self.read(PACKET + len(packet), 4) == b"tail"
                size = int.from_bytes(self.read(pointer + 4, 2), "little")
                tag, src, dst, flags, data = probe.response(self.read(pointer, size), 512)
                assert (tag, src, dst, flags) == (kind + 1, 11, 0, 0)
                return data
            if service == 0xb64:
                assert not self.locked
                self.locked = True
                self.reg("r0", 0x1234)
            elif service == 0xb94:
                assert self.locked and pointer == 0x1234
                self.locked = False
            elif service == 0x48e4:
                quotient, remainder = divmod(pointer, self.reg("r1"))
                self.reg("r0", quotient)
                self.reg("r1", remainder)
            elif service in (0x32c, 0x330):
                saved = range(13, 16 if service == 0x32c else 15)
                sp = self.reg("sp") - 4 * len(saved)
                self.write(sp, probe.pack(*(self.reg(f"r{i}") for i in saved)))
                self.reg("sp", sp)
            elif service in (0x394, 0x39c, 0x3a4):
                sp = self.reg("sp")
                for i in range({0x394: 3, 0x39c: 2, 0x3a4: 1}[service]):
                    self.reg(f"r{13+i}", self.word(sp))
                    sp += 4
                self.reg("blink", self.word(sp))
                self.reg("sp", sp + 4)
            elif service == 0x1f44:
                assert pointer in (10, 1000)  # Stock RF PLL latch delays (microseconds).
            elif service == 0x38c4:
                assert kind == 776 and self.reg("r1") != 0
            elif service == 0x42970:
                assert kind == 702
            elif service == 0x24a0:
                assert kind == 660 and pointer == int.from_bytes(body[:4],"little") + 0x20000
                assert self.reg("r1") == PACKET + 12 and self.reg("r2") == len(body) - 4
                self.write(pointer, self.read(self.reg("r1"), self.reg("r2")))
            elif service == 0x265c:
                assert kind == 662 and pointer == 0xe20000 and self.reg("r2") == 0
                data = self.read(pointer, self.reg("r1"))
                self.reg("r0", sum(w for w, in struct.iter_unpack("<I", data)) & 0xffffffff)
            else:
                assert kind == 503 and not body
                if service == 0x4a08:
                    assert pointer == PACKET
                elif service == 0x49dc:
                    assert pointer == 258
                    self.reg("r0", 0x220000)
                elif service == 0xfdac:
                    assert self.reg("r1") == fw.LABEL and self.reg("r2") == 250
                    self.write(pointer, self.read(fw.LABEL, 250).split(b"\0")[0].ljust(250, b"\0"))
                elif service == 0x444:
                    self.reg("r0", len(self.read(pointer, 250).split(b"\0")[0]))
            self.jump(self.reg("blink"))


def firmware(language, image, syms):
    m = Rio(language, image, syms)
    pack = probe.pack
    state, desc = syms["state"], syms["descs"]
    m.word(state, 13)
    m.word(state + syms["gain_mask"], 0xffffffff)
    m.word(state + syms["rf40_mask"], 0xffffffff)
    m.word(state + syms["rf04_mask"], 0xffffffff)
    m.word(state + syms["saved_pll2"], 0xffffffff)
    m.word(state + syms["clock_generation"], 0xffffffff)
    policy = syms["full_vco_table"]
    m.word(policy, 1)
    m.write(desc, b"\xaa" * 128)
    m.enter(0x40262)
    m.until(0x445f0)
    assert m.word(state) == 0 and all(m.word(desc + i * 32 + 28) == 0 for i in range(3))
    assert m.request(503) == fw.VERSION
    assert m.word(policy) == 0
    assert m.word(state + syms["saved_pll2"]) == 0
    assert m.word(state + syms["clock_generation"]) == 0
    assert all(m.word(state + syms[mask]) == 0 for mask in ("gain_mask", "rf40_mask", "rf04_mask"))
    # Exercise both outcomes of the stock AFC mode comparison before DMA.
    # Its digital path must still run, even for modes that used to retune RF.
    for mode in (1, 0, 13):
        m.enter(0x4f0bc)
        m.reg("r1", mode)
        m.reg("r13", 0xf6d038)
        m.reg("r15", 300_000)
        m.reg("r16", 0x135)
        m.word(0xf6d0c0, 0)
        m.word(0x840118, 0)
        m.word(0x84011c, 0)
        assert m.until(0x4f1a0, 0x4f0e4) == 0x4f1a0
        assert m.word(0xf6d0c0) == 0
        assert (m.word(0x840118), m.word(0x84011c)) == (0x35, 1)
    for hz, cached, target, keep in (
        (312999999, 0, 0x50d54, 0), (313000000, 1, 0x50d62, 1),
        (335000000, 1, 0x50da0, 1), (355999999, 0, 0x50d54, 1),
        (356000000, 1, 0x50d62, 0), (399000000, 1, 0x50da0, 0),
    ):
        m.word(0x85202c, 0xaa553c21)
        m.enter(0x50d4e)
        m.reg("r0", cached)
        m.reg("r14", 0x851fa8)
        m.reg("r16", hz)
        assert m.until(0x50d54, 0x50d62, 0x50da0) == target
        assert m.word(policy) == keep
        assert m.word(0x85202c) == 0xaa553c21  # untouched outside Band 1
        m.enter(0x440c4)
        assert m.until(0x440c8, RETURN) == (RETURN if keep else 0x440c8)
    # Band 1 RF-stage harmonic filter (0x85202c[27:20]) selects 0x90 in 94.2..97.2 MHz and 0x00 elsewhere.
    for hz, expected_notch in (
        (83_999_999, 0xa5),
        (84_000_000, 0x00),
        (94_199_999, 0x00),
        (94_200_000, 0x90),
        (96_000_000, 0x90),
        (97_200_000, 0x90),
        (97_200_001, 0x00),
        (149_999_999, 0x00),
        (150_000_000, 0xa5),
    ):
        m.word(0x85202c, 0x5a503c21)
        m.enter(0x50d4e)
        m.reg("r0", 1)
        m.reg("r14", 0x851fa8)
        m.reg("r16", hz)
        assert m.until(0x50d54, 0x50d62, 0x50da0) == 0x50da0
        assert m.word(0x85202c) == ((0x5a503c21 & ~0x0ff00000) | (expected_notch << 20)), (hz, hex(m.word(0x85202c)))
    # Main tune, offset adjustment and WBO correction must agree with RF routing.
    for hz, band, ref in ((79500000, 0, 750000), (91500000, 1, 1500000),
                          (150000000, 2, 1500000), (355999999, 2, 1500000),
                          (356000000, 3, 24000000), (359000000, 3, 24000000)):
        for entry in (0x40db6, 0x41bbe, 0x4b86e):
            m.enter(entry)
            m.word(0x40240, 12000000)
            m.word(0xf6d0bc, hz)
            m.reg("r0", hz)
            m.reg("r1", 0)
            m.until(0x48e4)
            assert (m.reg("r0"), m.reg("r1")) == (hz, ref)
        m.enter(0x50d00)
        m.reg("r16", hz)
        m.until(0x44dd0)
        assert m.reg("r0") == band
    # Verify patched 0x44dd0 routes VHF bands (0/1/2) through the UHF LNA (Pin A10) keeping stock cap=0x3f,
    # while leaving Band 3 (UHF) on its stock front-end path.
    m.word(0xf6b1e8 + 0x4c, 1)
    m.word(0xf6b1e8 + 0x50, 1)
    for band in (0, 1, 2, 3):
        for reg in (0x852000, 0x852004, 0x852008, 0x85202c, 0x852034, 0x852040):
            m.word(reg, 0)
        m.enter(0x44dd0)
        m.reg("r0", band)
        m.until(0x03a4)
        r00, r04, r40 = m.word(0x852000), m.word(0x852004), m.word(0x852040)
        assert (r00 >> 19) & 1 == 1, (band, hex(r00))
        assert (r40 >> 8) & 1 == 0 and (r40 >> 7) & 1 == 0 and (r40 >> 6) & 1 == 1, (band, hex(r40))
        if band < 3:
            assert (r40 >> 9) & 0x3f == 0x3f, (band, hex(r40))
            assert r40 & 1 == 1 and (r40 >> 1) & 1 == 1 and (r04 >> 7) & 1 == 0, (band, hex(r40), hex(r04))
        else:
            assert (r40 >> 9) & 0x3f == 0x17, (band, hex(r40))
            assert r40 & 1 == 0 and (r40 >> 1) & 1 == 0 and (r04 >> 7) & 1 == 1, (band, hex(r40), hex(r04))
    for active in (0,1,2):
        for stock in (0,1,2):
            m.word(state,active)
            m.word(0xf68700,stock)
            m.enter(0x4367a)
            m.reg("r1",0xf68700)
            m.until(0x4367e)
            assert m.reg("r0") == (2 if active and stock==0 else stock)
            assert m.word(0xf68700)==stock
    # Execute the stock call site, including admission, rejection and return.
    for owner,diagnostic in ((0,0),(1,0),(0,1),(7,0)):
        m.word(state,owner)
        m.word(state+4,diagnostic)
        m.enter(0x487f2)
        for i in range(4): m.reg(f"r{i}",i+10)
        entered = False
        while (pc := m.until(0xb64,0xb94,0x4f4c0,0x487fa)) != 0x487fa:
            if pc==0x4f4c0:
                assert m.word(state+4)==1 and not m.locked
                assert [m.reg(f"r{i}") for i in range(4)]==list(range(10,14))
                entered=True
                m.reg("r0",1)
            elif pc==0xb64:
                assert not m.locked
                m.locked=True
                m.reg("r0",0x1234)
            else:
                assert m.locked and m.reg("r0")==0x1234
                m.locked=False
            m.jump(m.reg("blink"))
        assert entered == (owner==diagnostic==0)
        assert m.reg("r0")==int(entered) and m.word(state+4)==diagnostic
    m.word(state+4,0)
    m.word(state, 1)
    m.enter(0x49156)
    m.until(0x491b6)
    m.word(state, 0)
    m.reg("r14", 0xf6cc7c)
    m.write(0xf6cc7c, struct.pack("<H", 99))
    m.enter(0x49156)
    m.until(0x49166)
    m.write(0xf6cc7c, bytes(2))
    timer = syms["timer"]
    m.word(timer, 0x12345678)
    assert m.request(503, pack(probe.CLOCK, 0)) == pack(probe.CLOCK, 0x12345678)
    m.word(0x900004, 0x200c5c02)
    m.word(0xf6ccb8, 0x1234005a)
    assert m.request(503, pack(probe.RF_CLOCK, 0)) == pack(probe.RF_CLOCK, 92)
    # Run the actual 0x40dac PLL programming and latch sequence. Supply the
    # hardware lock bit and check the reply through the stock USB dispatcher.
    def retune(cur, target, status, *, owner=0, diagnostic=0, lock=True):
        m.word(state, owner)
        m.word(state+4, diagnostic)
        m.word(0xf6b258, cur)
        m.word(0xf6cd1c, cur)
        m.word(0xf6cb8c, cur)
        m.word(0xf6d0c0, 1)
        m.word(0x852014, int(lock) << 30)
        visits = []
        def entered():
            assert not m.locked and m.word(state+4) == 1
            visits.append(m.reg("r0"))
        m.hooks = {0x40dac: entered}
        m.capture_writes = []
        assert m.request(503, pack(probe.RETUNE, target)) == pack(probe.RETUNE, status)
        writes = m.capture_writes
        m.capture_writes = None
        m.hooks = {}
        assert visits == ([target] if status in (0, 3) else [])
        assert (0x852008 in writes) == bool(visits)
        if status in (1, 2):
            assert not writes
        for addr in (0xf6b258, 0xf6cd1c, 0xf6cb8c):
            assert m.word(addr) == (target if status == 0 else cur)
            assert writes.count(addr) == int(status == 0)
        assert m.word(0xf6d0c0) == (0 if status == 0 else 1)
        assert writes.count(0xf6d0c0) == int(status == 0)
        assert (m.word(state), m.word(state+4)) == (owner, diagnostic)

    m.word(0x40240, 16_000_000)
    limits = (iq.FREQ_MIN, 84_000_000, 150_000_000, 313_000_000, iq.BAND3_START, iq.FREQ_MAX + 1)
    for low, end in zip(limits, limits[1:]):
        retune(low, end-1, 0)
        retune(end-1, low, 0)
    for edge in limits:
        retune(edge-1, edge, 1)
        retune(edge, edge-1, 1)
    retune(0, 435_000_000, 1)
    retune(425_000_000, 435_000_000, 3, lock=False)
    retune(425_000_000, 435_000_000, 2, owner=1)
    retune(425_000_000, 435_000_000, 2, diagnostic=1)
    # Fast retune (BQR1) updates Band 1 0x85202c[27:20] on lock, and leaves it untouched on failure.
    m.word(0x85202c, 0x50003c21)
    retune(88_500_000, 96_000_000, 0)
    assert m.word(0x85202c) == 0x59003c21, hex(m.word(0x85202c))
    retune(96_000_000, 92_250_000, 0)
    assert m.word(0x85202c) == 0x50003c21, hex(m.word(0x85202c))
    retune(92_250_000, 96_000_000, 3, lock=False)
    assert m.word(0x85202c) == 0x50003c21, hex(m.word(0x85202c))
    # Verify BQR1 / stock 0x40dac SD and 0x85200c[18:14] fractional-mode bits (12 MHz XTAL).
    m.word(0x40240, 12_000_000)
    for hz, exp_sd, exp_mode in (
        (79_500_000, 0, 0x00),
        (79_125_000, -4096, 0x11),
        (91_500_000, 0, 0x00),
        (92_250_000, -4096, 0x11),
        (150_000_000, 0, 0x00),
        (480_000_000, 0, 0x00),
        (483_000_000, 1024, 0x11),
    ):
        m.word(0x852008, 0)
        m.word(0x85200c, 0)
        retune(hz, hz, 0)
        sd = (m.word(0x852008) >> 18) & 0x3fff
        if sd >= 0x2000:
            sd -= 0x4000
        mode = (m.word(0x85200c) >> 14) & 0x1f
        assert (sd, mode) == (exp_sd, exp_mode), (hz, sd, hex(mode))
    m.word(0x40240, 16_000_000)
    # BQF1 pre-applies ultra-narrow analog LPF (8..11) and restores wideband (0) while idle.
    m.word(state, 0)
    m.word(state + 4, 0)
    m.word(0xf6cddc, 5)
    m.word(0x852004, 0x9700b62c)
    m.word(0x852040, 0xc0c15a86)
    for code, rf04_code in ((8, 1), (9, 5), (10, 6), (11, 7)):
        assert m.request(503, pack(probe.FILTER, code)) == pack(probe.FILTER, 0)
        assert m.word(0x852004) == ((0x9700b62c & ~0x38) | (rf04_code << 3))
        assert m.word(0x852040) == (0xc0c15a86 & ~0x40000000)
    assert m.request(503, pack(probe.FILTER, 0)) == pack(probe.FILTER, 0)
    assert m.word(0x852004) == ((0x9700b62c & ~0x38) | (5 << 3))
    assert m.word(0x852040) == (0xc0c15a86 | 0x40000000)
    for bad_code in (1, 7, 12, 0xff):
        m.capture_writes = []
        assert m.request(503, pack(probe.FILTER, bad_code)) == pack(probe.FILTER, 1)
        assert not m.capture_writes
        m.capture_writes = None
    for owner, diag in ((1, 0), (0, 1), (7, 0)):
        m.word(state, owner)
        m.word(state + 4, diag)
        m.capture_writes = []
        assert m.request(503, pack(probe.FILTER, 11)) == pack(probe.FILTER, 2)
        assert not m.capture_writes
        m.capture_writes = None
    m.word(state, 0)
    m.word(state + 4, 0)
    m.enter(0x425c2)
    for size in (12, 16):
        m.until(0xf9ec)
        assert m.reg("r2") == size
        m.write(m.reg("r0"), m.read(m.reg("r1"), size))
        m.jump(m.reg("blink"))
    m.until(0x42698)
    tx_done = m.reg("r0")
    assert tx_done == syms["tx_done"]
    m.enter(0x4430a)  # commit of the callback after ROM transport setup
    m.reg("r13", tx_done)
    m.until(0x039c)
    assert m.word(0xf6ac74) == tx_done
    m.enter(0x426aa)
    m.until(0x206c)
    irq = m.reg("r5")
    assert irq == 0x42c04 and m.reg("r0") == 9
    m.enter(0x426c4)
    m.until(0x42710)
    assert (m.word(DMA + 4), m.word(DMA + 8)) == (0xe50000, 0xe50000 + 3760)
    for size in (1880, 4096):
        m.enter(0x4312c)
        m.reg("r0", size)
        m.until(RETURN)
        assert m.reg("r0") == (0 if size == 1880 else 0xffffffff)
    m.word(0xf68524, 6)
    m.write(0xf6791c, struct.pack("<H", 0x2270))
    # Run stock 776, including consecutive shifts and an identical frequency.
    # Model 0x49390 returning with a stale row as on the 0x49704 early exit.
    tunes = ((758000000, 90), (770000000, 102), (629142857, 92), (539142857, 92),
             (539142857, 92), (786500000, 90), (803000000, 90))
    for generation, (hz, active) in enumerate(tunes, 1):
        assert m.request(776, pack(hz, 8, 12000000, 0)) == bytes(4)
        assert m.word(0xf6b258) == hz
        assert m.word(0xf6b25c) == generation
        assert m.request(503, pack(probe.RF_CLOCK, 0)) == pack(probe.RF_CLOCK, probe.PLL_PENDING)
        m.word(0xf6cd1c, hz)
        m.enter(0x4da9c)
        m.reg("r0", hz)
        m.until(0x49390)
        assert m.reg("r0") == hz
        pll = 0x200c0002 | active << 8
        m.word(0x900004, pll)
        m.word(0xf6ccb8, 0x1234005a)
        m.jump(m.reg("blink"))
        m.until(0x4daa4)
        assert m.reg("sp") == STACK and m.word(state + syms["clock_generation"]) == generation
        assert m.word(0xf6ccb8) == 0x12340000 | active
        assert m.word(0x900004) == pll
        assert m.request(503, pack(probe.RF_CLOCK, 0)) == pack(probe.RF_CLOCK, active)
    saved = {DMA: 0x116, DMA + 0x14: 0xf68704, DMA + 0x18: 0xf69704,
             DMA + 0x30: 1024, DMA + 0x34: 24, DMA + 0x40: 4, TAP: 17, MUX: 0}
    for addr, value in saved.items():
        m.word(addr, value)
    m.word(0xf6cc50,8)
    m.word(0x40240,16000000)
    original = np.random.default_rng(17).bytes(8192)
    m.write(iq.DCCM-4,b"left"+original+b"rght")
    # The adjacent low word is the stock periodic worker state; run it separately above.
    pending = {}

    def merge(word, mask, value):
        return (word & ~mask) | (value & mask)

    def burst(name, banks, fault="", pga=0, lna=0, mixer=0, lpf=0, stock_update=False, preapplied_narrow=False,
              original_pll2=0x200c5a02):
        p = iq.PROFILES[name]
        m.write(iq.DCCM, original)
        prefix = pack(probe.STREAM,27,p.number,banks,hz,pga | lna << 8 | mixer << 16 | lpf << 24)
        original_rf04 = 0x9700b62c
        m.word(0xf6cddc, 5)
        original_gain, original_rf40 = 0xa5a01234, 0xc0c15a86
        start_rf04, start_rf40 = original_rf04, original_rf40
        if preapplied_narrow:
            # Simulate BQF1 having already cleared bit 30 and changed rf04[5:3] for AGC settle.
            narrow_rf04 = (1, 5, 6, 7)[lpf - 8]
            start_rf04 = merge(original_rf04, 0x38, narrow_rf04 << 3)
            start_rf40 = original_rf40 & ~0x40000000
        m.word(0x852004, start_rf04)
        m.word(0x852000, original_gain)
        m.word(0x852040, start_rf40)
        during_gain, during_rf40, during_rf04 = original_gain, start_rf40, start_rf04
        owned_gain = owned_rf40 = owned_rf04 = 0
        restored_rf04_bits = original_rf04
        restored_rf40_bits = original_rf40
        if lpf >= 8:
            narrow_rf04 = (1, 5, 6, 7)[lpf - 8]
            owned_rf04 = 0x38
            during_rf04 = merge(during_rf04, 0x38, narrow_rf04 << 3)
            restored_rf04_bits = merge(original_rf04, 0x38, 5 << 3)
            owned_rf40 |= 0x40000000
            during_rf40 = merge(during_rf40, 0x40000000, 0)
            restored_rf40_bits = original_rf40 | 0x40000000
        elif lpf:
            owned_rf04 = 0x38
            during_rf04 = merge(during_rf04, 0x38, lpf << 3)
        if pga:
            coarse, fine = divmod(pga - 6, 12)
            owned_gain |= 0x7fc00
            during_gain = merge(during_gain, 0x7fc00, coarse << 10 | fine << 15)
        if mixer:
            owned_gain |= 0x3c0
            during_gain = merge(during_gain, 0x3c0, (mixer + 2) << 6)
        if lna:
            if hz >= 356_000_000:
                owned_gain |= 63
                during_gain = merge(during_gain, 63, m.word(syms["stock_lna_table"] + 4*(lna-1)))
            else:
                owned_rf40 |= 0x7e00
                code = (0, 0x20, 0x38, 0x3e, 0x3f)[lna-1]
                during_rf40 = merge(during_rf40, 0x7e00, code << 9)
        updated = False

        def check_restored():
            assert m.word(0x852000) == merge(during_gain, owned_gain, original_gain)
            assert m.word(0x852040) == merge(during_rf40, owned_rf40, restored_rf40_bits)
            assert m.word(0x852004) == merge(during_rf04, owned_rf04, restored_rf04_bits)
            assert m.word(0xf6cddc) == 5
            assert all(m.word(state + syms[mask]) == 0 for mask in ("gain_mask", "rf40_mask", "rf04_mask"))
        history = np.zeros((2,2),dtype=np.int32)
        seen = 0
        sent = 0
        expected = bytearray()
        slot_sequence = []
        selectors = []
        frontend = []
        settled_at = None
        wait_polls = 0
        pll2_writes = []
        gate = 0x23 if fault == "gate_off" else 0x33
        stock_m = (original_pll2 >> 8) & 0x3ff
        if p.uses_tuned_clock:
            m.word(0x900004, original_pll2)
        if p.pll2_word:
            m.word(0x40240, 16_000_000 if fault == "xtal" else 12_000_000)
            m.word(0x900004, original_pll2)
            m.word(0x900008, 0x2010c103)
            m.word(0x90001c, gate)
            m.word(0xf6cc58, 180_000_000)
            m.word(0xf6ccb8, stock_m)
        m.dma_control.clear()
        base, size = p.ring_base, 4*p.words
        period = round(1000000*p.words/p.adc_rate)
        # Cross the ring boundary with a still-unambiguous cursor delta.
        # At 1 MHz raw12 and raw14 hit the independent lap timeout first.
        near_lap = round(925000 * (p.ring_banks - 1) * p.words / p.adc_rate)
        # Deterministic hardware peripheral model. The stock frequency readback
        # executes from the image. Only the PLL service itself is intercepted.
        def pll_set():
            assert p.pll2_word and m.locked and m.reg("r0") == 1
            assert not pending and m.word(DMA) & 8 == 0 and not m.word(MUX)
            r1, r, mult, post, en = (m.reg(f"r{i}") for i in range(1, 6))
            word = r | mult << 8 | post << 18 | (r1 >> 1) << 27 | en << 29
            if pll2_writes:
                assert settled_at is not None and (settled_at-m.word(timer)) & 0xffffffff >= 2000
            else:
                assert word == p.pll2_word
            pll2_writes.append(word)
            m.word(0x90001c, gate & ~16)
            mismatch = (len(pll2_writes), fault) in ((1, "pll_apply"), (2, "pll_restore"))
            m.word(0x900004, word ^ int(mismatch))
            if (len(pll2_writes), fault) != (1, "apply_gate"):
                m.word(0x90001c, gate)
            m.jump(m.reg("blink"))

        def apply():
            sel = m.reg("r0")
            if sel == 8:
                assert not pending and settled_at is not None
                assert (settled_at-m.word(timer)) & 0xffffffff >= 2000
            if sel == 12:
                table, bus, multiplier, pll1, aux = {
                    "raw16": (0, 212, 122, 0x400d4, 212),
                    "raw19": (1, 255, 146, 0x400ff, 255),
                    "raw20": (2, 272, 150, 0x300cc, 255),
                    "full13": (3, 272, 102, 0x300cc, 255),
                }[name]
                assert (m.reg("r1"),m.reg("r2")) == (syms["raw16_clocks"] + 72 * table, 2)
                for i, xtal in enumerate((1200, 1600)):
                    row = struct.unpack("<9I", m.read(m.reg("r1") + i * 36, 36))
                    assert row[0] & 0xffffff == (12 << 16 | xtal)
                    assert (row[1], row[2], row[3] & 0xffff, row[4], row[6]) == (
                        pll1, 0x2000000 | aux, multiplier,
                        50 * bus << 16 | 2 * multiplier, 0x1000101 | aux << 16)
                if name in ("raw20", "full13"):
                    crystal12 = m.word(0x40240) == 12000000
                    m.word(0x900008, (0x200ccc03 if crystal12 else 0x200ccc04) ^ int(fault == "bus_pll"))
                    pll2 = (0x200c0002 if crystal12 else 0x20100002) | multiplier << 8
                    m.word(0x900004, pll2 ^ (0x100 if fault == "sample_pll" else 0))
                    m.word(0x90001c, gate)
                m.word(0xf67890, multiplier)
                m.word(0xf6ac6c, bus * 1000000)
            else:
                assert (m.reg("r1"),m.reg("r2")) == (0x52990,21)
            selectors.append(sel)
            reject = (fault=="apply" and sel==11) or (fault=="restore" and sel==8)
            if not reject and (sel != 12 or name == "raw16"):
                m.word(0x900004, 0x200c0002 | {8: 90, 11: 111, 12: 122}[sel] << 8)
            m.reg("r0", int(not reject))
            m.jump(m.reg("blink"))

        def frontend_return():
            # The native path selects the frontend and pulses its latch.
            # Only the common ROM epilogue is outside the application image.
            sp = m.reg("sp")
            assert not m.word(DMA)&8 and not m.word(MUX)
            assert m.word(0x840258)==1
            frontend.append((selectors[-1],m.word(0x8400e0)))
            if (fault,selectors[-1]) in (("divider",11),("restore_divider",8)):
                m.word(0x8400e0,m.word(0x8400e0)^1)
            m.reg("r13",m.word(sp))
            m.reg("sp",sp+8)
            m.jump(m.word(sp+4))

        def produce_bank():
            nonlocal seen, history
            values = np.random.default_rng(seen).integers(-2048,2048,(p.words,2),dtype=np.int32)
            words = ((values[:,0]&4095) | ((values[:,1]&4095)<<16) | 0x70007000).astype("<u4")
            m.write(base+(seen%p.ring_banks)*size,words.tobytes())
            if name=="fir4":
                x = np.vstack((history,values))+2048
                y = np.add.reduce([c*x[i:i+p.words:2] for i,c in enumerate((3,5,5,3))])
                expected.extend((y>>8).astype("u1").reshape(-1,2,2).transpose(0,2,1).tobytes())
                history = values[-2:]
            elif p.bit_depth == 12:
                expected.extend(xor24(values))
            else:
                lanes = (values>>4).clip(-128,127).astype("i1")
                expected.extend(rotated_pairs(lanes))
            seen += 1

        backlog_pending = 0
        deferred_submit = False
        boundary_held = queued_wait = False
        irq_release = None
        frame_banks = p.frame_banks(0)

        def produce_ahead(count):
            for _ in range(count):
                produce_bank()
            m.word(DMA+0x24, base+(seen%p.ring_banks)*size)

        def open_slot():
            nonlocal boundary_held
            if queued_wait:
                # Slot wait must run unlocked, then re-evaluate the backlog
                # before packing into the descriptor that just became free.
                assert m.reg("r22") == 8 * size and m.locked
            elif fault == "irq_boundary" and m.word(PACKET + syms["packed_count"]) == frame_banks:
                assert pending and m.reg("r25") == 0 and m.reg("r22") >= 5 * size
                assert m.locked and m.word(state + syms["hold_banks"])
                boundary_held = True

        def advance():
            nonlocal backlog_pending, updated, during_gain, during_rf40, during_rf04
            assert m.word(0x852004) == during_rf04 and m.word(0xf6cddc) == 5
            assert m.word(state + syms["rf04_mask"]) == owned_rf04
            assert (m.word(0x852000), m.word(0x852040)) == (during_gain, during_rf40)
            if stock_update and not updated:
                # Deliver queued stock writes after checking the initial manual values.
                m.callback(0x451bc, 6, r0=32)
                during_gain = merge(during_gain, 0x3ff & ~owned_gain, 6 << 6 | 32)
                assert m.word(0x852000) == during_gain
                m.callback(0x454ac, 0x7ffff, r0=0x852000, r2=0x25158)
                during_gain = merge(during_gain, 0x7ffff & ~owned_gain, 0x25158)
                m.callback(0x454ac, 0x40007e40, r0=0x852040, r2=0x40002a40)
                m.callback(0x454ac, 0x78, r0=0x852004, r2=0x60)
                during_rf04 = merge(during_rf04, 0x78 & ~owned_rf04, 0x60)
                assert m.word(0x852004) == during_rf04
                during_rf40 = merge(during_rf40, 0x40007e40 & ~owned_rf40, 0x40002a40)
                assert (m.word(0x852000), m.word(0x852040)) == (during_gain, during_rf40)
                updated = True
            assert m.word(DMA+0x40)&0x400 == 0
            assert (m.word(DMA+0x14),m.word(DMA+0x18),m.word(DMA+0x30)) == (base,base+size*p.ring_banks,p.words)
            assert m.word(MUX)==1 and m.word(TAP)==0
            if fault=="stall":
                m.word(DMA+0x24,base)
                return
            if fault == "irq_boundary" and boundary_held and pending and not m.locked:
                # The deferred completion consumes eleven bank periods.
                ptr = next(iter(pending))
                m.callback(tx_done, ptr)
                pending.pop(ptr)
                produce_ahead(11)
                m.word(timer, (m.word(timer) - 11 * period) & 0xffffffff)
                backlog_pending += 11
            if fault == "queued_slot" and seen >= len(p.slots) * frame_banks + 8 and not slot_sequence:
                return
            if fault in ("queued_slot", "irq_boundary", "irq_drain") and seen >= banks:
                return
            if backlog_pending:
                backlog_pending -= 1
                return
            produce_bank()
            m.word(DMA+0x24,base+(seen%p.ring_banks)*size+(1 if fault=="align" else 0))
            tick = period*p.ring_banks if fault=="lap" else period-2
            m.word(timer,(m.word(timer)-tick)&0xffffffff)

        def after_pack():
            nonlocal backlog_pending, irq_release
            tick = 2
            if fault == "irq_drain" and pending:
                # Replay raw20: 12 unread after the first pack, then four
                # arrivals per five packs. At offset 7, 11 remain and an
                # IRQ costing seven bank periods would lap the ring.
                offset = m.reg("r21")
                if offset == 0:
                    arrivals = 12
                elif m.locked:
                    arrivals = int(offset % 5 != 0)
                else:
                    irq_release = (offset, m.reg("r22"))
                    ptr = next(iter(pending))
                    m.callback(tx_done, ptr)
                    pending.pop(ptr)
                    arrivals = 7
                produce_ahead(arrivals)
                backlog_pending += arrivals
                tick = max(2, arrivals * period)
            if fault=="post":
                m.word(DMA+0x24,base)
                tick = near_lap
            if fault=="pre" and seen==p.frame_banks(0):
                m.word(DMA+0x24,base+((seen+1)%p.ring_banks)*size)
                tick=period
            if fault=="submit_backlog" and seen==p.frame_banks(0):
                for _ in range(3):
                    produce_bank()
                backlog_pending = 3
                m.word(DMA+0x24,base+(seen%p.ring_banks)*size)
                tick = 3 * period
            if fault == "queued_slot" and seen == frame_banks:
                # Sustain nine unread banks until every TX slot is queued.
                produce_ahead(9)
                tick = 9 * period
            if fault=="back":
                m.word(DMA+0x24,base)
            m.word(timer,(m.word(timer)-tick)&0xffffffff)

        def on_submit_after_kick():
            nonlocal deferred_submit
            if not deferred_submit:
                assert not slot_sequence, "submit_frame did not defer try_kick_hif under backlog"
                deferred_submit = True

        def boundary_submit():
            nonlocal backlog_pending
            if seen == frame_banks:
                # The first descriptor is in HIF. Its submission consumes eight
                # bank periods just before the second (free) slot is opened.
                assert pending
                produce_ahead(8)
                backlog_pending = 8
                m.word(timer, (m.word(timer) - 8 * period) & 0xffffffff)

        def scatter(ptr):
            nonlocal sent
            slot = len(slot_sequence)%len(p.slots)
            assert ptr==desc+32*slot and ptr not in pending and m.word(ptr+28)==1
            addr,zero,offset,length = struct.unpack("<4I",m.read(m.word(ptr+8),16))
            count = min(p.frame_banks(len(slot_sequence)),banks-sent)
            fmt = p.number | p.wire_format << 8
            assert (addr,zero,offset,length)==(p.slots[slot],0,0,28+count*p.bank_bytes)
            assert probe.HEADER.unpack(m.read(ptr,8))==(693,11,1,length+8,5)
            body = m.read(addr,length)
            assert body[:28]==probe.DATA.pack(probe.BLOCK,27,sent+1,count,hz,fmt)
            chunk = expected[:length - 28]
            assert body[28:]==chunk, (name,seen)
            del expected[:length - 28]
            sent += count
            slot_sequence.append(count)
            pending[ptr] = (addr,body)
            if fault == "queued_slot":
                assert queued_wait
            if fault in ("irq_boundary", "irq_drain") and len(slot_sequence) == 1:
                return
            if fault=="pre":
                m.word(DMA+0x24,base+(seen%p.ring_banks)*size)
                m.word(timer,(m.word(timer)-near_lap)&0xffffffff)
            if fault not in ("queue", "delayed_tx", "stuck_tx", "late_slot"):
                m.callback(tx_done,ptr)
                pending.pop(ptr)
        def wait_for_slot():
            nonlocal queued_wait
            assert not m.locked
            if fault == "queued_slot" and not queued_wait:
                assert all(m.word(desc + i*32 + 28) == 2 for i in range(len(p.slots)))
                assert not pending and m.reg("r23") == len(p.slots)
                assert 3 * size < m.reg("r22") <= 8 * size
                queued_wait = True
            m.word(timer,(m.word(timer)-4)&0xffffffff)
            if fault == "late_slot":
                ptr = next(iter(pending))
                m.callback(tx_done,ptr)
                pending.pop(ptr)

        def drain_tx():
            nonlocal wait_polls
            assert not m.locked
            wait_polls += 1
            m.word(timer,(m.word(timer)-50000)&0xffffffff)
            if wait_polls >= 3 and pending and fault != "stuck_tx":
                ptr = next(iter(pending))
                m.callback(tx_done,ptr)
                pending.pop(ptr)

        def settle_tx():
            nonlocal settled_at
            assert not pending
            if settled_at is None:
                settled_at = m.word(timer)
            m.word(timer,(m.word(timer)-500)&0xffffffff)

        m.scatter = scatter
        if fault=="old_tx": m.word(desc+92,1)
        if fault=="diagnostic": m.word(state+4,1)
        if fault=="readback": m.word(0x40240,19200000)
        m.word(timer,60)
        m.hooks = {syms["next_bank"]:advance,syms["packed"]:after_pack,0x46068:apply,
                   syms["flush_or_drop_tx"]:check_restored,
                   syms["wait_tx"]:drain_tx, syms["settle_tx"]:settle_tx,
                   syms["wait_dual_slot"]:wait_for_slot}
        m.word(0xf6b2a4,13)
        m.word(0x8400e0,11)
        m.hooks[0x3a4] = frontend_return
        if fault=="stop":
            # Inject a stale enable readback throughout the bounded wait.
            m.hooks[syms["wait_dma_stop"]] = lambda: m.word(DMA,8)
        if fault=="stall":
            m.hooks[syms["poll"]] = lambda: m.word(timer,(m.word(timer)-3)&0xffffffff)
        if fault=="submit_backlog":
            m.hooks[syms["submit_after_kick"]] = on_submit_after_kick
        if fault in ("irq_boundary", "queued_slot"):
            m.hooks[syms["slot_ready"]] = open_slot
        if fault == "irq_boundary":
            m.hooks[syms["submit_after_kick"]] = boundary_submit
        denied = fault in ("old_tx", "diagnostic", "locked")
        if p.pll2_word:
            m.hooks[0x10d0] = pll_set
        trace_rf = p.pll2_word or (banks == 1 and not stock_update and fault in ("", "auto"))
        m.capture_writes = [] if denied or trace_rf else None
        reply = m.request(503,prefix+bytes(probe.TERMINAL.size))
        if m.capture_writes is not None:
            if denied:
                assert not m.capture_writes, m.capture_writes
            else:
                assert (0x852000 in m.capture_writes) == bool(owned_gain)
                assert (0x852040 in m.capture_writes) == bool(owned_rf40)
                assert (0x852004 in m.capture_writes) == bool(owned_rf04)
                assert 0xf6cddc not in m.capture_writes
                if p.pll2_word:
                    assert not {0x900008, 0xf6cc58, 0xf6ccb8}.intersection(m.capture_writes)
        m.capture_writes = None
        m.hooks = {}
        assert reply.startswith(prefix)
        check_restored()
        code,stage,packed,submitted,frames,done,ticks,first,low,high,total,cursor,prod,clk,multiplier = probe.TERMINAL.unpack(reply[len(prefix):])
        assert submitted==sent and frames==len(slot_sequence) and done==frames-len(pending)
        assert m.read(iq.DCCM-4,8200)==b"left"+original+b"rght"
        if fault == "irq_boundary":
            assert boundary_held
        if fault == "irq_drain":
            assert irq_release == (16, 9 * size), (code, stage, packed - submitted, irq_release)
        if fault == "queued_slot":
            assert queued_wait
        if code==0 and p.selector!=8:
            assert frontend==[(p.selector,1),(8,11)] and m.word(0x8400e0)==11
        assert all(m.word(reg)==value for reg,value in saved.items())
        if p.pll2_word:
            assert not selectors and not frontend
            assert m.word(0x900008) == 0x2010c103 and m.word(0x90001c) == gate
            assert m.word(0xf6cc58) == 180_000_000 and m.word(0xf6ccb8) == stock_m
            assert not m.word(state + syms["saved_pll2"])
            assert m.word(0x900004) == (original_pll2 ^ int(fault == "pll_restore"))
            if fault in ("xtal", "gate_off", "zero_r"):
                assert not pll2_writes and not m.dma_control and settled_at is None
            else:
                assert pll2_writes == [p.pll2_word, original_pll2]
                if fault in ("pll_apply", "apply_gate"):
                    assert not m.dma_control
                else:
                    assert (clk, multiplier) == (p.sysclk, (p.pll2_word >> 8) & 1023)
        if code==0:
            assert packed==sent==banks and prod==max(banks,seen) and clk==p.sysclk and 0 < first <= ticks
            if not p.pll2_word:
                assert multiplier == (stock_m if p.uses_tuned_clock else p.sysclk // 2_000_000)
            if name in ("raw19", "raw20", "full13"):
                assert not expected and (low,high,total)==(0,0,0) and multiplier==p.sysclk//2000000
            elif fault=="submit_backlog":
                assert deferred_submit and (low,high)==(2,3*period)
            else:
                assert not expected and (low,high,total)==(2,2,2*banks)
        if fault=="stuck_tx":
            assert selectors==[11] and m.word(0xf6cc50)==11 and settled_at is None and pending
        elif selectors:
            assert selectors==[p.selector,8] and m.word(0xf6cc50)==(p.selector if fault=="restore" else 8)
        elif p.selector!=8 and code not in (3,7) and fault != "nonuniform":
            raise AssertionError("missing profile switch")
        assert m.word(state)==(7 if code==7 else 0)
        assert m.request(503)==fw.VERSION
        for ptr,(addr,body) in pending.items():
            assert m.read(addr,len(body))==body
            m.callback(tx_done,ptr)
        pending.clear()
        if fault=="old_tx": m.word(desc+92,0)
        if fault=="diagnostic": m.word(state+4,0)
        m.word(0x40240,16000000)
        return code,stage
    for word in (0x200c5a02, 0x200c5c02):
        assert burst("full2p4", 1, "delayed_tx", original_pll2=word) == (0, 0)
        assert burst("full1p05", 33, "delayed_tx", original_pll2=word) == (0, 0)
    for fault, banks, result in (("xtal", 1, (6,8)), ("gate_off", 1, (6,8)),
                                 ("pll_apply", 1, (6,8)), ("apply_gate", 1, (6,8)),
                                 ("lap", 3, (2,2)), ("queue", 97, (5,0)),
                                 ("stop", 1, (7,7)), ("pll_restore", 1, (7,9))):
        assert burst("full2p4", banks, fault, original_pll2=0x200c5c02) == result
        if result[0] == 7:
            m.word(state, 0)
    assert burst("full2p4", 1, "zero_r", original_pll2=0x200c5c00) == (6, 8)
    assert burst("full12", 1,"auto")== (0,0)
    assert burst("full12", 1,pga=31,stock_update=True)==(0,0)
    assert burst("full12", 3,"stall",pga=89)==(1,1)
    for hz, codes in ((355_999_999, [5,24,25,28,31]), (356_000_000, [15,32,50,58,62])):
        m.word(0xf6b258,hz)
        m.word(0xf6cd1c,hz)
        m.enter(0x41c40)  # Stock tune-time table selection and initialization.
        m.reg("r13",hz)
        m.until(0x41cea)
        assert m.read(syms["stock_lna_table"],20) == pack(*codes)
        for stage in range(1,6):
            assert burst("full12", 1,lna=stage,stock_update=True) == (0,0)
        assert burst("full12", 1,lna=1) == (0,0)
        for stage in range(1,8):
            assert burst("full12", 1,mixer=stage,stock_update=True) == (0,0)
        assert burst("full12", 1,mixer=7) == (0,0)
        assert burst("full12", 1,pga=31,lna=3,mixer=5,lpf=7,stock_update=True) == (0,0)
        if hz < 356_000_000:
            assert burst("full12", 3,"stall",lna=5,mixer=6,pga=31,lpf=2,stock_update=True) == (1,1)
            assert burst("full12", 97,"queue",lna=2,mixer=1,pga=89,lpf=7) == (5,0)
            assert burst("full12", 1,lna=3,mixer=5,pga=31,lpf=8,stock_update=True,preapplied_narrow=True) == (0,0)
            assert burst("full12", 3,"stall",lna=4,lpf=11,stock_update=True,preapplied_narrow=True) == (1,1)
            assert burst("raw14", 1,"stop",lna=4,lpf=10) == (7,7)
            m.word(state,0)
    m.enter(0x4452a)  # Stock AGC's alternate first-stage code.
    m.reg("r0",0xf6ce4c)
    m.until(0x4452e)
    assert m.word(syms["stock_lna_table"]) == 1
    assert burst("full12", 3,"stall",pga=31,lna=1,stock_update=True) == (1,1)
    m.callback(0x451a8, r0=62)
    assert m.word(0x852000) & 63 == 62  # Pure stock writes resume after cleanup.
    assert burst("raw12", 241,"queue",lna=5) == (5,0)
    assert burst("full12", 1,stock_update=True) == (0,0)
    assert burst("raw14", 1,"readback",lna=2) == (6,8)
    # Even with a stale target row the DMA report must reflect hardware.
    m.word(0xf6ccb8, 0x1234005a)
    assert burst("full12", 1, original_pll2=0x200c5c02) == (0, 0)
    m.word(0xf6ccb8, 0x12340066)
    assert burst("raw12", 1, original_pll2=0x200c6602) == (0, 0)
    assert m.word(0xf6ccb8) == 0x12340066
    assert m.request(503, pack(probe.RF_CLOCK, 0)) == pack(probe.RF_CLOCK, 102)
    assert burst("raw14", 1) == (0, 0)
    assert m.word(0xf6ccb8) == 0x1234005a
    assert m.request(503, pack(probe.RF_CLOCK, 0)) == pack(probe.RF_CLOCK, 90)
    for code in range(1,12):
        assert burst("full12", 1,lpf=code,stock_update=True) == (0,0)
    assert burst("full12", 1,lpf=11,preapplied_narrow=True,stock_update=True) == (0,0)
    assert burst("full12", 1,lpf=1) == (0,0)
    assert burst("full12", 3,"stall",lpf=6,stock_update=True) == (1,1)
    assert burst("full12", 3,"stall",lpf=8,preapplied_narrow=True,stock_update=True) == (1,1)
    assert burst("full12", 97,"queue",lpf=4) == (5,0)
    assert burst("full12", 97,"queue",lpf=11,preapplied_narrow=True) == (5,0)
    for invalid in (1, 5, 6 << 8, 8 << 16, 12 << 24, 0x80000000, 7 << 16 | 5 << 8 | 90):
        body = pack(probe.STREAM,27,iq.PROFILES["full12"].number,1,hz,invalid)
        m.capture_writes = []
        reply = m.request(503,body+bytes(probe.TERMINAL.size))
        assert reply == body + pack(4) + bytes(probe.TERMINAL.size-4)
        assert not m.capture_writes
        m.capture_writes = None
    for name, banks in (("fir4",5),("raw12",241),("raw14",106),
                        ("raw16",106),("raw19",153),("raw20",457),("full12",98),("full13",305)):
        assert burst(name,banks)==(0,0)
    assert burst("raw20", 1, "bus_pll") == (6,8)
    for fault in ("bus_pll", "sample_pll"):
        assert burst("full13", 1, fault) == (6,8)
    frame = iq.PROFILES["full13"].frame_banks(0)
    assert burst("full13", frame + 32, "irq_boundary", lna=3, mixer=5, pga=31, lpf=7) == (0,0)
    assert burst("full13", 2 * frame + 2, "late_slot") == (0,0)
    assert burst("full13", 2 * frame + 2, "queue") == (5,0)
    assert burst("raw19", 1)== (0,0)
    raw19 = iq.PROFILES["raw19"]
    frame = raw19.frame_banks(0)
    capacity = len(raw19.slots) * frame
    assert burst("raw19", frame + 32, "irq_boundary") == (0,0)
    assert burst("raw20", frame + 48, "irq_drain") == (0,0)
    assert burst("raw19", capacity + 17, "queued_slot") == (0,0)
    for fault, result in (("queue",(5,0)), ("late_slot",(0,0))):
        assert burst("raw19", capacity + 2,fault)==result
    for fault,expected_status in (("old_tx",(3,0)),("diagnostic",(3,0)),("stall",(1,1)),
                                 ("lap",(2,2)),("align",(2,3)),("back",(2,5))):
        for name in ("raw14","full12"):
            assert burst(name, 3,fault)==expected_status, (name,fault)
    assert burst("raw12", 241,"queue")== (5,0)
    assert burst("raw14", 313,"queue")== (5,0)
    assert burst("raw16", 313,"queue")== (5,0)
    assert burst("full12", 97,"queue")== (5,0)
    assert burst("raw14", 209,"delayed_tx")== (0,0)
    for name in ("raw12","raw14"):
        fb = iq.PROFILES[name].frame_banks(0)
        assert burst(name, fb+4,"submit_backlog")== (0,0)
        assert burst(name, fb,"submit_backlog")== (0,0)
    for name in ("raw12","raw14","full12"):
        assert burst(name, 3,"post")== (2,6)
        assert burst(name, iq.PROFILES[name].frame_banks(0)+1,"pre")== (2,4)
    for fault,code,stage in (("apply",6,8),("divider",6,8),("readback",6,8),("restore",7,9),("locked",7,9)):
        assert burst("raw14", 1,fault)==(code,stage)
    m.word(state,0)
    m.word(0xf6cc50,8)
    assert burst("raw14", 1,"restore_divider")== (7,9)
    assert burst("raw14", 1,"locked")== (7,9)
    m.word(state,0)
    assert burst("raw14", 1,"stop",pga=89,lna=5,mixer=3,lpf=1)== (7,7)
    m.word(state,0)
    assert burst("raw14", 1,"stuck_tx",lpf=6)== (7,9)
    assert burst("raw14", 1,"locked")== (7,9)
    m.enter(0x455ec)
    m.until(0x0394)
    assert m.request(702) == b""
    chunk = image[12:252]
    assert m.request(660, pack(0xe00000) + chunk) == bytes(4)
    assert m.read(0xe20000, len(chunk)) == chunk
    checksum = sum(w for w, in struct.iter_unpack("<I", chunk)) & 0xffffffff
    assert m.request(662, pack(0xe00000, len(chunk), 0)) == pack(checksum)
    m.write(PACKET, probe.frame(704))
    m.enter(0x50212)
    m.reg("r0", PACKET)
    m.until(0x40278)
    print("firmware: version, tunes, TS bounds, scatter aggregation and slot reuse, clipping, recovery and reload passed")


def verify_reload(language, sources, image, symbols):
    """Run each source image's HIF code; model the reset at the stock loader entry."""
    for source in sources:
        device = Rio(language,source,symbols)
        label = device.request(503)
        assert label == source[12+fw.LABEL-fw.BASE:][:len(fw.STOCK)].split(b"\0")[0]
        def request(kind, body=b""):
            return device.request(kind,body)
        def boot(kind):
            nonlocal device
            assert kind==704
            device.write(PACKET,probe.frame(kind))
            device.enter(0x50212)
            device.reg("r0",PACKET)
            device.until(0x40278)
            staged = device.read(0xe20000,len(image))
            assert staged==image[12:]+bytes(12)
            device = Rio(language,image[:12]+staged[:-12],symbols)
            device.enter(0x40262)
            device.until(0x445f0)
        probe.reload_firmware(request,boot,image)
        assert device.request(503)==fw.VERSION
        print("warm reload:",label.decode(),"->",fw.VERSION.decode(),flush=True)


def main():
    if not __debug__:
        raise SystemExit("run without -O")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=("all", "host", "firmware"), default="all")
    parser.add_argument("--stock", type=Path, help="original .09 image (firmware/all)")
    parser.add_argument("--reload-source", type=Path, action="append", default=[], help="additional archived source image")
    parser.add_argument("--processor", type=Path)
    parser.add_argument("--work", type=Path, help="existing parent directory for temporary disassembly")
    parser.add_argument("--isdbc", type=Path, help="built pxs1ud-isdbc executable")
    parser.add_argument("--usb-fixture", type=Path, help="local USB completion fixture")
    parser.add_argument("--tool-prefix", default="arc-linux-gnu-")
    args = parser.parse_args()
    if args.suite != "host" and args.stock is None:
        parser.error("--stock is required for firmware verification")
    if args.suite != "firmware":
        if args.usb_fixture:
            verify_usb_spool(args.usb_fixture.resolve())
        host(args.work or Path.cwd(), args.isdbc.resolve() if args.isdbc else None)
    if args.suite == "host":
        return
    import jpype
    from pyghidra.launcher import HeadlessPyGhidraLauncher

    original = args.stock.read_bytes()
    image = fw.build(original)
    assert reduce(xor, image) == 0 and struct.unpack_from("<II", image, 4) == (len(image) - 12, fw.BASE)
    with TemporaryDirectory(dir=args.work or Path.cwd()) as work:
        syms = assemble(Path(work), args.tool_prefix)
        with os.fdopen(os.memfd_create("overlay", os.MFD_CLOEXEC), "wb") as application:
            application.write(image[12:])
            application.flush()
            disassemble(application.fileno(), image, syms)
    launcher = HeadlessPyGhidraLauncher()
    if args.processor:
        launcher.add_vmargs("-Dghidra.external.modules=" + str(args.processor.resolve()))
    launcher.start()
    lang_id = jpype.JClass("ghidra.program.model.lang.LanguageID")("ARCompact:LE:32:default")
    service = jpype.JClass("ghidra.program.util.DefaultLanguageService").getLanguageService()
    language = service.getLanguage(lang_id)
    firmware(language, image, syms)
    verify_reload(language, [original, *(p.read_bytes() for p in args.reload_source), image], image, syms)


if __name__ == "__main__":
    main()
