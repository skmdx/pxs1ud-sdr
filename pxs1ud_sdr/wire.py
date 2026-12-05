# SPDX-License-Identifier: Apache-2.0 OR MIT
"""Native I/Q protocol: newline JSON records, data records followed by exactly n bytes."""

from dataclasses import dataclass
import json
import socket

from . import iq

FREQ_MIN, FREQ_MAX = iq.FREQ_MIN, iq.FREQ_MAX
MAX_LINE = 4096
RATES = {
    round(iq.PROFILES[name].rate(iq.PROFILES[name].decim) / factor): (name, factor)
    for name, factors in (("raw12", (1, 5)), ("fir4", (1, 2, 3, 4, 5, 6)), ("raw14", (1,)), ("raw16", (1,)), ("raw19", (1,)))
    for factor in factors
}


def line(obj):
    return json.dumps(obj, separators=(",", ":"), allow_nan=False).encode() + b"\n"


def corrected(hz, ppm):
    return (hz * (1_000_000 + ppm) + 500_000) // 1_000_000


def use_fast_tune(op, pga, requested=False):
    if type(requested) is not bool:
        raise ValueError("expected boolean fast_tune")
    return requested or (op == "sweep" and pga != 0)


@dataclass(frozen=True)
class Plan:
    op: str
    id: int
    profile: str
    decim: int
    shift: int
    banks: int
    ppm: int
    start: int
    stop: int
    step: int
    pga: int = 0
    lna: int = 0
    mixer: int = 0
    lpf: int = 0
    fast_tune: bool = False

    @classmethod
    def parse(cls, obj):
        def integer(key, default=None):
            v = obj.get(key, default)
            if type(v) is not int:
                raise ValueError(f"expected integer {key}")
            return v

        name = obj.get("profile", "raw12")
        if name not in iq.PROFILES:
            raise ValueError("unknown profile")
        p = iq.PROFILES[name]
        op = obj.get("op")
        if op not in ("stream", "sweep"):
            raise ValueError("expected stream or sweep")
        sweep = op == "sweep"
        start = integer("start_hz" if sweep else "hz")
        end = integer("stop_hz") if sweep else start
        step = integer("step_hz") if sweep else 1
        ppm = integer("ppm", 0)
        if not all(
            FREQ_MIN <= f <= FREQ_MAX for f in (start, end, corrected(start, ppm), corrected(end, ppm))
        ):
            raise ValueError("frequency outside 32.05–1255.5 MHz")
        if end < start or step <= 0 or (end - start) // step > 16384:
            raise ValueError("invalid sweep range or step")
        decim, shift, banks = (
            integer("decim", p.decim or 2),
            integer("shift", 4),
            integer("banks", 32 if sweep else 0),
        )
        p.validate(banks, decim, shift)
        if sweep and not banks:
            raise ValueError("sweep requires finite banks")
        pga = iq.validate_pga(integer("pga", 0))
        return cls(op, integer("id", 0), name, decim, shift, banks, ppm, start, end, step,
                   pga, iq.validate_lna(integer("lna", 0)), iq.validate_mixer(integer("mixer", 0)),
                   iq.validate_lpf(integer("lpf", 0)), use_fast_tune(op, pga, obj.get("fast_tune", False)))

    def centers(self):
        yield from range(self.start, self.stop + 1, self.step)
        if (self.stop - self.start) % self.step:
            yield self.stop

    def header(self, hz):
        rate = iq.PROFILES[self.profile].rate(self.decim)
        return dict(
            event="start",
            id=self.id,
            hz=hz,
            tuned_hz=corrected(hz, self.ppm),
            profile=self.profile,
            decim=self.decim,
            shift=self.shift,
            pga=self.pga,
            lna=self.lna,
            mixer=self.mixer,
            lpf=self.lpf,
            format=iq.wire_format(self.profile, self.shift),
            rate_num=rate.numerator,
            rate_den=rate.denominator,
            banks=self.banks,
        )


def sample_rate(header):
    if "effective_rate_num" in header:
        return header["effective_rate_num"] / header["effective_rate_den"]
    return header["rate_num"] / header["rate_den"]


def connect(endpoint):
    if endpoint.startswith("/"):
        sock = socket.socket(socket.AF_UNIX)
        try:
            sock.settimeout(5)
            sock.connect(endpoint)
        except BaseException:
            sock.close()
            raise
    else:
        host, port = endpoint.rsplit(":", 1)
        sock = socket.create_connection((host.strip("[]"), int(port)), timeout=5)
    sock.settimeout(10)
    return sock


def record(reader):
    head = reader.readline(MAX_LINE + 1)
    if not head:
        raise EOFError("receiver disconnected")
    if len(head) > MAX_LINE or not head.endswith(b"\n"):
        raise ValueError("invalid native header")
    msg = json.loads(head)
    if msg["event"] == "error" and msg.get("cause") == "preempted":
        raise ReceiverPreempted(msg["reason"])
    if msg["event"] == "data":
        n = msg["n"]
        if not 0 < n <= 65536:
            raise ValueError("invalid native payload length")
        msg["data"] = reader.read(n)
        if len(msg["data"]) != n:
            raise EOFError("truncated native data")
    return msg


class ReceiverPreempted(RuntimeError):
    """A newer session owns the device. Retrying would interrupt it."""
