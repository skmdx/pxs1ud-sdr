# SPDX-License-Identifier: Apache-2.0 OR MIT
"""Serve the local PX-S1UD spectrum analyzer using NumPy and the native receiver."""

import argparse
from collections import deque
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
import time

import numpy as np
import isdbt_iq as iq
import pxs1ud_wire as wire


# Measured input-tap gain relative to the central passband, interpolated in dB.
IF_RESPONSE = {
    8: (
        np.r_[-5.875, np.arange(-5.5, 6, 0.5), 5.875],
        [
            -14.16,
            -12.26,
            -8.93,
            -5.90,
            -3.50,
            -1.80,
            -0.91,
            -0.47,
            -0.24,
            -0.09,
            -0.05,
            0.25,
            -0.18,
            0.10,
            0,
            -0.08,
            -0.23,
            -0.47,
            -1.21,
            -1.92,
            -3.56,
            -5.85,
            -9.21,
            -12.50,
            -14.68,
        ],
    ),
    11: (
        np.arange(-7, 7.5, 0.5),
        [
            -16.76,
            -15.20,
            -12.42,
            -9.46,
            -6.93,
            -4.63,
            -2.69,
            -1.37,
            -0.43,
            -0.20,
            -0.20,
            0.01,
            0.01,
            0.17,
            -0.17,
            0.08,
            0.08,
            0,
            -0.05,
            -0.29,
            -1.07,
            -1.66,
            -2.66,
            -4.73,
            -7.10,
            -9.95,
            -12.96,
            -15.75,
            -17.92,
        ],
    ),
}


class Spectrum:
    def __init__(self, n, fs, profile, correct):
        self.n = n
        self.freq = np.fft.fftshift(np.fft.fftfreq(n, 1 / fs))
        self.window = np.hanning(n)
        self.scale = 1 / (fs * np.sum(self.window**2))
        if correct:
            f, db = IF_RESPONSE[iq.PROFILES[profile].selector]
            self.scale = self.scale * 10 ** (-np.interp(self.freq / 1e6, f, db) / 10)

    def power(self, z):
        blocks = z[: len(z) // self.n * self.n].reshape(-1, self.n)
        fft = np.fft.fft((blocks - blocks.mean(axis=1, keepdims=True)) * self.window)
        return np.fft.fftshift(np.mean(abs(fft) ** 2, axis=0)) * self.scale


class Stitch:
    def __init__(self, start, end, bins):
        self.edges = np.linspace(start, end, bins + 1)
        self.total = np.zeros(bins)
        self.weight = np.zeros(bins)

    def add(self, hz, offset, p, rate):
        keep = abs(offset) <= rate / 3
        freq = hz + offset[keep]
        self.total += np.histogram(freq, self.edges, weights=p[keep])[0]
        self.weight += np.histogram(freq, self.edges)[0]

    def levels(self):
        v = self.total / self.weight.clip(1)
        return [round(float(y), 2) if count else None for y, count in zip(dbfs(v), self.weight)]


def dbfs(power):
    return 10 * np.log10(np.maximum(power, 1e-24))


def measure(endpoint, options):
    factor = 1
    subspan = options.get("subspan", 0)
    if subspan:
        if subspan not in wire.RATES or options.get("op") != "stream":
            raise ValueError("invalid live subspan")
        profile, factor = wire.RATES[subspan]
        if factor == 1:
            raise ValueError("choose a native profile for the full span")
        options = dict(options, profile=profile, decim=iq.PROFILES[profile].decim, shift=4)
    plan = wire.Plan.parse(options)
    n = options.get("fft", 4096)
    avg = options.get("average", 4)
    if n not in (1024, 2048, 4096, 8192) or type(avg) is not int or not 1 <= avg <= 64:
        raise ValueError("invalid FFT size or averaging")
    p = iq.PROFILES[plan.profile]
    fs = float(p.rate(plan.decim)) / factor
    sweep = plan.op == "sweep"
    if sweep and (
        plan.start == plan.stop or plan.banks > 512 or plan.banks * p.words // plan.decim < n
    ):
        raise ValueError("sweep needs a span and enough samples for one FFT (maximum 512 banks)")
    stitch = (
        Stitch(plan.start, plan.stop, min(2048, max(2, int((plan.stop - plan.start) * n / fs))))
        if sweep
        else None
    )
    periodogram = Spectrum(n, fs, plan.profile, options.get("if_correction", False))
    with wire.connect(endpoint) as sock, sock.makefile("rb") as reader:
        greeting = wire.record(reader)
        if greeting["event"] == "busy":
            yield greeting
            return
        if greeting["event"] != "ready":
            raise ValueError("invalid receiver greeting")
        sock.sendall(wire.line(options))
        if sweep:
            yield dict(event="gaps", ranges=wire.GAPS)
        buf = bytearray()
        last = 0.0
        powers = deque(maxlen=avg)
        converter = iq.IQDecimator(factor)
        hz, fmt = plan.start, iq.wire_format(plan.profile, plan.shift)
        for msg in iter(lambda: wire.record(reader), None):
            e = msg["event"]
            if e == "start":
                hz = msg["hz"]
                fmt = msg["format"]
                buf.clear()
                yield dict(msg, span_hz=fs)
            elif e == "data":
                # Keep the FIR delay line continuous between displayed FFTs.
                samples = converter.complex_float(msg["data"], fmt) if factor > 1 else None
                if sweep or time.monotonic() - last >= 0.09:
                    buf.extend(
                        samples if samples is not None else converter.complex_float(msg["data"], fmt)
                    )
                if not sweep and len(buf) >= n * 8:
                    powers.append(periodogram.power(np.frombuffer(buf, np.complex64)))
                    yield dict(
                        event="spectrum",
                        lo=hz + periodogram.freq[0],
                        df=fs / n,
                        db=dbfs(np.mean(powers, axis=0)).round(2).tolist(),
                    )
                    buf.clear()
                    last = time.monotonic()
            elif e == "terminal" and stitch is not None:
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
            else:
                yield msg
                if e in ("busy", "end", "error"):
                    return


def handler(endpoint):
    root = Path(__file__).with_name("specan")

    class Analyzer(BaseHTTPRequestHandler):
        def do_GET(self):
            files = {
                "/": ("index.html", "text/html"),
                "/analyzer.js": ("analyzer.js", "text/javascript"),
            }
            if self.path not in files:
                self.send_error(404)
                return
            filename, kind = files[self.path]
            data = (root / filename).read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", kind + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            if self.path != "/measure" or self.headers.get_content_type() != "application/json":
                self.send_error(400)
                return
            try:
                n = int(self.headers.get("Content-Length", 0))
                if not 0 < n <= wire.MAX_LINE:
                    raise ValueError("invalid request length")
                options = json.loads(self.rfile.read(n))
                if not isinstance(options, dict):
                    raise ValueError("expected object")
            except ValueError:
                self.send_error(400)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                for msg in measure(endpoint, options):
                    self.wfile.write(wire.line(msg))
            except (BrokenPipeError, ConnectionResetError):
                pass
            except (ValueError, TypeError, OSError, EOFError, KeyError) as error:
                try:
                    self.wfile.write(wire.line(dict(event="error", reason=str(error))))
                except OSError:
                    pass

    return Analyzer


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--host", action="append", help="bind address (repeatable; default 127.0.0.1)")
    p.add_argument("--port", type=int, default=8074)
    p.add_argument("--receiver", default="127.0.0.1:1235")
    a = p.parse_args()
    hosts = list(dict.fromkeys(a.host or ["127.0.0.1"]))
    app = handler(a.receiver)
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
