# SPDX-License-Identifier: Apache-2.0 OR MIT
"""Exercise the loaded Soapy module against controlled native I/Q sessions."""
from contextlib import contextmanager
import json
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
    if fmt == 4:
        words = [(i & 4095) | ((q & 4095) << 16) for i, q in zip(lanes[::2], lanes[1::2])]
        return b"".join(struct.pack("<3I", *[(words[i+k] ^ (words[i+3] << shift)) & 0xffffffff
                                            for k, shift in enumerate((12, 8, 4))])
                        for i in range(0, len(words), 4))
    raw = bytes(x % 256 for x in lanes)
    if fmt == 0:
        return raw
    paired = bytes(raw[i+k] for i in range(0, len(raw), 4) for k in (0, 2, 1, 3))
    if fmt == 1:
        paired = bytes(x ^ 128 for x in paired)
    if fmt == 3:
        paired = b"".join(struct.pack("<I", ((w << 4) | (w >> 28)) & 0xffffffff)
                          for w, in struct.iter_unpack("<I", paired))
    return paired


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


def session(listener, mode, endpoint, output="CF32", fmt=0, profile="auto", rate=12000000):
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
            assert "factor" not in request
            plan = wire.Plan.parse(request)
            assert plan.id > previous_id and plan.op == "stream"
            previous_id = plan.id
            for key, value in expected.items():
                assert getattr(plan, key) == value, (key, value, plan)
            header = plan.header(plan.start)
            if plan.profile == "full2p4":
                assert (header["format"], header["rate_num"], header["rate_den"]) == (4, 2400000, 1)
            elif mode in ("samples", "decimate", "batches"):
                header.update(format=fmt, effective_rate_num=35000000, effective_rate_den=3)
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
            start(profile="full2p4" if rate == 2400000 else profile, decim=1)
            lanes = (-2048, 2047, -1, 0, 271, -609, 17, -18) if fmt == 4 else (-128, 127, -1, 0, 17, -38, 1, -2)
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
            for _ in range(27):
                data(zeros)
            data(zeros[:-8])  # Leave the read head four samples before the ring end.
            data(bytes(range(1, 23)))
            stop()
        elif mode == "decimate":
            name = {4: "full12", 3: "raw12", 1: "fir4"}[fmt]
            lo = -2048 if fmt == 4 else -128
            hi = -lo - 1
            lanes = [0] * (2 * 900)
            lanes[600:602] = [hi, lo]  # Impulse at complex sample 300.
            raw = pack(lanes + [hi, lo] * 600 + [lo, hi] * 568, fmt)
            start(profile=name, start=100000000)
            data(raw)
            stop()
            start(profile=name, start=1090000000)
            # End frames one byte before and after a 1024-sample FIR block.
            boundary = 1024 * (3 if fmt == 4 else 2)
            data(raw[:boundary-1])
            data(raw[boundary-1:boundary+1])
            for i in range(boundary+1, len(raw), 127):
                data(raw[i:i+127])
            stop()
        elif mode == "controls":
            plan = start(profile="full12")
            updates = [dict(start=80100000), dict(ppm=-17), dict(lna=5), dict(mixer=7), dict(pga=27),
                       dict(pga=0), dict(pga=27), dict(pga=89)]
            updates += [dict(lpf=i) for i in (*range(1, 12), 0)]
            updates += [dict(fast_tune=True), dict(profile="raw14"), dict(profile="raw16"), dict(profile="raw19"),
                        dict(profile="fir4", decim=2), dict(profile="stride"), dict(decim=3), dict(decim=4),
                        dict(profile="full12", decim=1), {}]  # 2.4 -> 12 Msps changes only the client FIR.
            expected = {k: getattr(plan, k) for k in ("profile", "decim", "start", "ppm", "lna", "mixer",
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
                for _ in range(96):
                    data(bytes(65536))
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
        for fmt in range(5):
            listener, endpoint = (unix, "auto") if fmt % 2 else (tcp, addr)
            session(listener, "samples", endpoint, output, fmt, "full12" if fmt == 4 else "raw12")
        for profile in ("auto", "full2p4"):
            session(unix, "samples", path, output, 4, profile, 2400000)
        for profile in ("full12", "raw12"):
            session(unix, "decimate", path, output, 4 if profile == "full12" else 3, profile, 2400000)
        for rate, (name, factor) in wire.RATES.items():
            if name == "fir4" and factor > 1:
                session(unix, "decimate", path, output, 1, name, rate)
    for profile in ("auto", *wire.iq.PROFILES):
        name = "raw12" if profile == "full12" else profile
        expected = {rate for rate, (p, _) in wire.RATES.items() if profile == "auto" or p == name}
        if profile == "full2p4":
            expected = {2400000}
        if profile in ("stride", "auto"):
            expected.update((12000000, 6000000, 4000000, 3000000))
        listed = subprocess.check_output([sys.argv[1], "rates", path, profile, "0"], text=True)
        assert sorted(expected) == list(map(int, listed.split())), (profile, listed)
    os.environ["PXS1UD_IQ_ENDPOINT"] = addr
    session(tcp, "controls", "")
    for mode in ("ring", "preempted", "overrun", "error-overrun", "failed-retune"):
        session(unix, mode, path, "CS8")
