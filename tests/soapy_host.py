# SPDX-License-Identifier: Apache-2.0 OR MIT
"""Exercise the loaded Soapy module against controlled native I/Q sessions."""
from contextlib import contextmanager
import json
import math
import os
from pathlib import Path
import select
import socket
import struct
import subprocess
import sys
import tempfile

from pxs1ud_sdr import wire


def pack(lanes, fmt):
    if fmt == 2:
        words = [(i & 4095) | ((q & 4095) << 16) for i, q in zip(lanes[::2], lanes[1::2])]
        return b"".join(struct.pack("<3I", *[(words[i+k] ^ (words[i+3] << shift)) & 0xffffffff
                                            for k, shift in enumerate((12, 8, 4))])
                        for i in range(0, len(words), 4))
    assert fmt in (0, 1)
    raw = bytes(x % 256 for x in lanes)
    paired = bytes(raw[i+k] for i in range(0, len(raw), 4) for k in (0, 2, 1, 3))
    if fmt == 0:
        return bytes(x ^ 128 for x in paired)
    return b"".join(struct.pack("<I", ((w << 4) | (w >> 28)) & 0xffffffff)
                    for w, in struct.iter_unpack("<I", paired))


@contextmanager
def client(mode, endpoint, output, fmt, *args):
    with subprocess.Popen([sys.argv[1], mode, endpoint, output, str(fmt), *map(str, args)],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        assert proc.stdin is not None and proc.stdout is not None
        try:
            yield proc.stdin, proc.stdout
            assert proc.wait(timeout=10) == 0, (mode, output, fmt)
        finally:
            proc.kill()


def session(listener, mode, endpoint, output="CF32", fmt=1, profile="auto", rate=12000000):
    args = (profile, rate) if mode == "samples" else ()
    if mode == "decimate":
        args = (profile, rate, wire.RATES[rate][1])
    with (client(mode, endpoint, output, fmt, *args) as (ack, reply),
          listener.accept()[0] as sock, sock.makefile("rb") as src):
        sock.settimeout(5)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 32768)
        sock.sendall(wire.line(dict(event="ready")))
        previous_id = 0

        def start(**expected):
            nonlocal previous_id
            request = json.loads(src.readline())
            assert {"up", "down", "factor", "dc_remove", "iq_balance"}.isdisjoint(request)
            assert "spur_filter" not in request
            plan = wire.Plan.parse(request)
            assert plan.id > previous_id and plan.op == "stream"
            previous_id = plan.id
            for key, value in expected.items():
                assert getattr(plan, key) == value, (key, value, plan)
            header = plan.header(plan.start)
            if mode == "spur" and fmt == 1:
                del header["tuned_hz"]  # Legacy native header.
            if plan.profile == "full13":
                assert (header["format"], header["rate_num"], header["rate_den"]) == (2, 13_600_000, 1)
            elif wire.iq.PROFILES[plan.profile].pll2_word:
                assert (header["format"], header["rate_num"], header["rate_den"]) == (2, wire.iq.PROFILES[plan.profile].rate, 1)
            elif mode in ("samples", "decimate", "batches"):
                header.update(format=fmt, rate_num=35000000, rate_den=3)
            sock.sendall(wire.line(header))
            return plan

        def emit(event, **fields):
            sock.sendall(wire.line(dict(event=event, id=previous_id, **fields)))

        def data(raw):
            emit("data", n=len(raw))
            sock.sendall(raw)

        def stop():
            assert json.loads(src.readline())["op"] == "stop"
            emit("end")

        if mode == "samples":
            start(profile=wire.RATES[rate][0] if profile == "auto" else profile)
            lanes = (-2048, 2047, -1, 0, 271, -609, 17, -18) if fmt == 2 else (-128, 127, -1, 0, 17, -38, 1, -2)
            raw = pack(lanes * 2, fmt)
            data(raw[:1])
            data(raw[1:])
            stop()
        elif mode == "batches":
            start(profile="raw12")
            zeros = bytes(65536)
            for _ in range(4):
                data(zeros)
            # Hold the next frame until a capped, multi-frame read completes.
            assert select.select([reply], [], [], 3)[0] and reply.readline() == b"batch\n"
            for _ in range((16 * 1024 * 1024) // len(zeros) - 5):
                data(zeros)
            data(zeros[:-8])  # Leave the read head four samples before the ring end.
            data(pack(range(1, 25), fmt))
            stop()
        elif mode == "tone":
            for name in ("full1p05", "full2p4", "full1p05"):
                fs = int(wire.iq.PROFILES[name].rate)
                lanes = []
                for i in range(fs // 375):
                    angle = 2*math.pi*i*37500/fs
                    lanes.extend((round(1024*math.cos(angle)), round(1024*math.sin(angle))))
                raw = pack(lanes, 2)
                start(profile=name)
                for i in range(0, len(raw), 1543):
                    data(raw[i:i+1543])
                stop()
        elif mode == "decimate":
            lo = -2048 if fmt == 2 else -128
            hi = -lo - 1
            lanes = [0] * (2 * 900)
            factor = wire.RATES[rate][1]
            peak = 2 * (360 // factor * factor)
            lanes[peak:peak+2] = [hi, lo]
            raw = pack(lanes + [hi, lo] * 600 + [lo, hi] * 600, fmt)
            start(profile=wire.RATES[rate][0], start=100000000)
            data(raw)
            stop()
            start(profile=wire.RATES[rate][0], start=1090000000)
            # End frames one byte before and after a 1024-sample FIR block.
            boundary = 1024 * (3 if fmt == 2 else 2)
            data(raw[:boundary-1])
            data(raw[boundary-1:boundary+1])
            for i in range(boundary+1, len(raw), 127):
                data(raw[i:i+127])
            stop()
        elif mode == "spur":
            if fmt == 2:
                # Only the ppm-corrected LO puts the PLL2 harmonic here.
                lanes = []
                for j in range(1792):
                    angle = 2 * math.pi * 425 * j / 1792
                    lanes.extend((31 + round(768 * math.cos(angle)), -31 + round(768 * math.sin(angle))))
                frame = pack(lanes, fmt) * 10
                start(profile="full1p05", start=424900000, ppm=235)
                for _ in range(12):
                    data(frame)
                stop()
            else:
                raw = pack(([40, -9] * 78 + [-32, -9] * 78) * 3, fmt)
                for _ in range(3):
                    start(profile="raw14")
                    data(raw[:7])
                    data(raw[7:])
                    stop()
        elif mode == "balance":
            period = pack([1088, 32, 32, 960, -1088, -32, -32, -960], 2)
            for frames in (6, 0, 0):
                start(profile="full2p4")
                for _ in range(frames):
                    data(period * 5000)
                data(period)
                stop()
        elif mode == "dc":
            for level in (1024, -1024, 512):
                start(profile="full12")
                raw = pack([level, -level, level+6, -level-6] * 4, 2)
                data(raw[:13])
                data(raw[13:])
                stop()
        elif mode == "controls":
            plan = start(profile="full12")
            updates = [dict(start=80100000), dict(ppm=-17), dict(lna=5), dict(mixer=7), dict(pga=27),
                       dict(pga=0), dict(pga=27), dict(pga=89)]
            updates += [dict(lpf=i) for i in (*range(1, 12), 0)]
            updates += [dict(fast_tune=True), dict(profile="raw14"), dict(profile="raw16"), dict(profile="raw19"),
                        dict(profile="raw20"), dict(profile="full13"), dict(profile="fir4"),
                        dict(profile="full2p4"), dict(profile="full12")]
            expected = {k: getattr(plan, k) for k in ("profile", "start", "ppm", "lna", "mixer",
                                                      "pga", "lpf", "fast_tune")}
            for update in updates:
                data(bytes(12))
                stop()
                expected.update(update)
                start(**expected)
            # First full12 sample is (+1024, 0), all following lanes zero.
            data(struct.pack("<III", 1024, 0, 0))
            stop()
        elif mode == "failed-retune":
            start(profile="raw12")
            stop()
            request = wire.Plan.parse(json.loads(src.readline()))
            assert request.id > previous_id
            sock.sendall(wire.line(dict(event="error", id=request.id, reason="RF unlock")))
        else:
            start(profile="raw12")
            if mode == "ring":
                zeros = bytes(65536)
                for _ in range((16 * 1024 * 1024) // len(zeros) + 8):
                    data(zeros)
            elif mode == "preempted":
                emit("error", cause="preempted", reason="receiver taken over by a newer connection")
            elif mode == "overrun":
                emit("terminal", code=2, overrun=1)
            else:
                emit("error", reason="device stopped: overrun, sent=12, stage=0")
            ack.write(b"done\n")
            ack.flush()
            if mode == "ring":
                stop()
    assert not select.select([listener], [], [], 0)[0], "unexpected reconnection"


with tempfile.TemporaryDirectory() as tmp, socket.socket(socket.AF_UNIX) as unix, socket.socket() as tcp:
    os.environ["XDG_RUNTIME_DIR"] = tmp
    os.environ.pop("PXS1UD_IQ_ENDPOINT", None)
    path = str(Path(tmp) / "pxs1ud-iq.sock")
    unix.bind(path)
    tcp.bind(("localhost", 0))
    addr = f"localhost:{tcp.getsockname()[1]}"
    for listener in (unix, tcp):
        listener.listen()
        listener.settimeout(5)
    for endpoint in ("", path, addr, "auto"):
        with client("find", endpoint, "CF32", 0):
            pass
        assert not select.select([unix, tcp], [], [], 0)[0], "discovery/setup stole the receiver"
    for output in ("CS8", "CS16", "CF32"):
        session(unix, "batches", path, output)
        for fmt in range(3):
            listener, endpoint = (unix, "auto") if fmt % 2 else (tcp, addr)
            session(listener, "samples", endpoint, output, fmt, "full12" if fmt == 2 else "raw12")
        for rate in (1_050_000, 2_400_000, 13_600_000):
            for profile in ("auto", wire.RATES[rate][0]):
                session(unix, "samples", path, output, 2, profile, rate)
        for rate, (name, factor) in wire.RATES.items():
            if factor > 1:
                session(unix, "decimate", path, output, wire.iq.PROFILES[name].wire_format, name, rate)
    for profile in ("auto", *wire.iq.PROFILES):
        name = "raw12" if profile == "full12" else profile
        expected = {rate for rate, (p, _) in wire.RATES.items() if profile == "auto" or p == name}
        listed = subprocess.check_output([sys.argv[1], "rates", path, profile, "0"], text=True)
        assert sorted(expected) == list(map(int, listed.split())), (profile, listed)
    session(unix, "tone", path)
    for output in ("CS16", "CS8", "CF32"):
        session(unix, "balance", path, output, 2)
        for fmt in (1, 2):
            session(unix, "spur", path, output, fmt)
    for output in ("CS16", "CS8"):
        session(unix, "dc", path, output, 2)
    os.environ["PXS1UD_IQ_ENDPOINT"] = addr
    session(tcp, "controls", "")
    for mode in ("ring", "preempted", "overrun", "error-overrun", "failed-retune"):
        session(unix, mode, path, "CS8")
