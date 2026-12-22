# SPDX-License-Identifier: Apache-2.0 OR MIT
"""End-to-end tests for specan's SoapySDR backend through libpxs1ud_soapy and libpxs1udSupport."""
from http.server import ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import socket
import struct
import tempfile
import threading
import urllib.request

from pxs1ud_sdr import soapy, soapy_rx, specan, wire


def pack_xor24(lanes):
    words = [(i & 4095) | ((q & 4095) << 16) for i, q in zip(lanes[::2], lanes[1::2])]
    return b"".join(
        struct.pack(
            "<3I",
            *[(words[i + k] ^ (words[i + 3] << shift)) & 0xFFFFFFFF for k, shift in enumerate((12, 8, 4))],
        )
        for i in range(0, len(words), 4)
    )


class MockNativeServer:
    """Minimal native I/Q TCP server emitting a fixed RF tone for SoapySDR tests."""

    def __init__(self, tone_rf_hz: int = 100_250_000):
        self.tone_rf_hz = tone_rf_hz
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.sock.settimeout(0.2)
        self.addr = f"127.0.0.1:{self.sock.getsockname()[1]}"
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        while not self.stop_event.is_set():
            try:
                conn, _ = self.sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket):
        conn.settimeout(0.5)
        try:
            with conn, conn.makefile("rb") as reader:
                conn.sendall(wire.line(dict(event="ready")))
                while not self.stop_event.is_set():
                    try:
                        line = reader.readline()
                    except TimeoutError:
                        continue
                    if not line:
                        return
                    req = json.loads(line)
                    if req.get("op") == "stop":
                        conn.sendall(wire.line(dict(event="end")))
                        continue
                    plan = wire.Plan.parse(req)
                    header = plan.header(plan.start)
                    fs = wire.sample_rate(header)
                    df = self.tone_rf_hz - plan.start
                    # Generate one repeatable 2048-sample frame (multiple of 4 for XOR24).
                    n_samps = 2048
                    lanes = []
                    phase_step = 2.0 * math.pi * df / fs
                    amp = 900.0 if abs(df) < 0.45 * fs else 0.0
                    for k in range(n_samps):
                        # Small deterministic dither + optional RF tone.
                        n_i = ((k * 37) % 11) - 5
                        n_q = ((k * 53) % 11) - 5
                        a = phase_step * k
                        lanes.append(round(amp * math.cos(a)) + n_i)
                        lanes.append(round(amp * math.sin(a)) + n_q)
                    if header["format"] == 2:
                        frame = pack_xor24(lanes)
                    else:
                        raw = bytes(((x // 16) % 256) for x in lanes)
                        frame = bytes(raw[i + k] for i in range(0, len(raw), 4) for k in (0, 2, 1, 3))
                    conn.sendall(wire.line(header))
                    conn.setblocking(False)
                    try:
                        while not self.stop_event.is_set():
                            # Check if client sent stop command.
                            try:
                                peek = conn.recv(64, socket.MSG_PEEK)
                                if not peek:
                                    return
                                if b'"op":"stop"' in peek:
                                    conn.setblocking(True)
                                    conn.settimeout(0.5)
                                    _ = reader.readline()
                                    conn.sendall(wire.line(dict(event="end", id=plan.id)))
                                    break
                            except BlockingIOError:
                                pass
                            conn.setblocking(True)
                            conn.settimeout(0.5)
                            conn.sendall(wire.line(dict(event="data", id=plan.id, n=len(frame))))
                            conn.sendall(frame)
                            conn.setblocking(False)
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        return
        except OSError:
            pass

    def close(self):
        self.stop_event.set()
        self.sock.close()
        self.thread.join(timeout=2)


def post_ndjson(url: str, body: dict, *, limit: int | None = None):
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    events = []
    with urllib.request.urlopen(req, timeout=15) as res:
        assert res.status == 200
        for raw in res:
            ev = json.loads(raw)
            events.append(ev)
            if limit is not None and len(events) >= limit:
                break
            if ev.get("event") in ("end", "error"):
                break
    return events


def main():
    assert soapy.available(), "libpxs1ud_soapy.so must be built"

    # 1. Verify SoapySpec parsing.
    spec = soapy_rx.SoapySpec.parse(
        "driver=soapyMiri,label=LDT-1S310U,transfer=BULK,format=336_S16,ppm=15.5,rate=8000000,freq_min=50000000,freq_max=1030000000"
    )
    assert spec.label == "LDT-1S310U"
    assert spec.ppm == 15.5
    assert spec.rate == 8_000_000.0
    assert spec.freq_min == 50_000_000 and spec.freq_max == 1_030_000_000
    assert "driver=soapyMiri" in spec.device_args
    assert "format=336_S16" in spec.device_args
    assert "transfer=BULK" in spec.stream_args and "transfer=BULK" in spec.device_args

    # 2. End-to-end HTTP specan with native + SoapySDR (driver=pxs1ud) receivers.
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["XDG_RUNTIME_DIR"] = tmp
        mock = MockNativeServer(tone_rf_hz=100_250_000)
        try:
            sr = soapy_rx.SoapyReceiver(
                "soapy:0",
                soapy_rx.SoapySpec.parse(
                    f"driver=pxs1ud,endpoint={mock.addr},label=MockSoapy,rate=2400000,profile=full2p4"
                ),
            )
            app = specan.handler(mock.addr, soapy_receivers=[sr])
            http = ThreadingHTTPServer(("127.0.0.1", 0), app)
            http.daemon_threads = True
            port = http.server_address[1]
            base = f"http://127.0.0.1:{port}"
            srv = threading.Thread(target=http.serve_forever, daemon=True)
            srv.start()
            try:
                # GET /receivers
                with urllib.request.urlopen(f"{base}/receivers", timeout=5) as res:
                    info = json.loads(res.read())
                assert info["default"] == "native"
                assert [r["id"] for r in info["receivers"]] == ["native", "soapy:0"]
                s_rx = info["receivers"][1]
                assert s_rx["kind"] == "soapy" and s_rx["available"] is True
                assert s_rx["label"] == "MockSoapy"
                assert 2_400_000.0 in s_rx["sample_rates"]
                assert any(g["name"] == "PGA" for g in s_rx["gains"])

                # Live stream + audio demod + /demod live update
                sid = "test-soapy-live"
                req = urllib.request.Request(
                    f"{base}/measure",
                    data=json.dumps(
                        dict(
                            receiver="soapy:0",
                            op="stream",
                            hz=100_000_000,
                            sample_rate=2_400_000,
                            bandwidth=0,
                            fft=2048,
                            average=1,
                            clean=False,
                            session=sid,
                            demod=dict(enabled=True, mode="am", freq_hz=100_250_000, bw_hz=6000, squelch_db=-120),
                        )
                    ).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                seen_start = None
                seen_spec = None
                seen_audio = False
                with urllib.request.urlopen(req, timeout=15) as res:
                    for raw in res:
                        ev = json.loads(raw)
                        if ev["event"] == "start":
                            seen_start = ev
                            # Verify /demod works on SoapySDR live session
                            dreq = urllib.request.Request(
                                f"{base}/demod",
                                data=json.dumps(
                                    dict(session=sid, enabled=True, mode="nfm", freq_hz=100_250_000, bw_hz=12000)
                                ).encode(),
                                headers={"Content-Type": "application/json"},
                                method="POST",
                            )
                            with urllib.request.urlopen(dreq, timeout=5) as dres:
                                assert dres.status == 200
                                assert json.loads(dres.read())["mode"] == "nfm"
                        elif ev["event"] == "spectrum":
                            seen_spec = ev
                        elif ev["event"] == "audio":
                            seen_audio = True
                        if seen_start and seen_spec and seen_audio:
                            break
                assert seen_start is not None and abs(seen_start["span_hz"] - 2_400_000.0) < 10.0
                assert seen_spec is not None and seen_audio
                db = seen_spec["db"]
                peak_idx = max(range(len(db)), key=lambda i: db[i])
                peak_hz = seen_spec["lo"] + peak_idx * seen_spec["df"]
                assert abs(peak_hz - 100_250_000) < 5_000, f"unexpected peak at {peak_hz} Hz"

                # Raw sweep over SoapySDR
                raw_ev = post_ndjson(
                    f"{base}/measure",
                    dict(
                        receiver="soapy:0",
                        op="sweep",
                        clean=False,
                        start_hz=99_000_000,
                        stop_hz=101_000_000,
                        step_hz=1_000_000,
                        sample_rate=2_400_000,
                        fft=1024,
                        dwell_s=0.01,
                    ),
                )
                assert any(e["event"] == "spectrum" for e in raw_ev)
                assert raw_ev[-1]["event"] == "end", raw_ev[-1]

                # Clean Dual-LO sweep over SoapySDR
                clean_ev = post_ndjson(
                    f"{base}/measure",
                    dict(
                        receiver="soapy:0",
                        op="sweep",
                        clean=True,
                        start_hz=99_500_000,
                        stop_hz=101_000_000,
                        sample_rate=2_400_000,
                        fft=4096,
                        dwell_s=0.015,
                        keep_cw=True,
                    ),
                )
                det_ev = next((e for e in clean_ev if e["event"] == "detections"), None)
                assert det_ev is not None, clean_ev
                assert any(abs(s["freq_hz"] - 100_250_000) < 15_000 for s in det_ev["signals"]), det_ev
                assert clean_ev[-1]["event"] == "end"

                # Entropy sweep over SoapySDR
                ent_ev = post_ndjson(
                    f"{base}/measure",
                    dict(
                        receiver="soapy:0",
                        op="entropy",
                        start_hz=99_500_000,
                        stop_hz=100_800_000,
                        sample_rate=2_400_000,
                        fft=4096,
                        dwell_s=0.15,
                    ),
                )
                assert any(e["event"] == "spectrum" and e.get("unit") == "sigma" for e in ent_ev)
                assert ent_ev[-1]["event"] == "end"

                # Preemption: second live stream cleanly preempts the first
                first_events = []
                first_started = threading.Event()

                def run_first():
                    req1 = urllib.request.Request(
                        f"{base}/measure",
                        data=json.dumps(
                            dict(receiver="soapy:0", op="stream", hz=100_000_000, sample_rate=2_400_000, fft=1024, average=1)
                        ).encode(),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req1, timeout=15) as res1:
                        for raw in res1:
                            ev = json.loads(raw)
                            first_events.append(ev)
                            if ev.get("event") == "start":
                                first_started.set()
                            if ev.get("event") in ("end", "error"):
                                break

                t1 = threading.Thread(target=run_first, daemon=True)
                t1.start()
                assert first_started.wait(timeout=5), "first stream did not start"
                second_ev = post_ndjson(
                    f"{base}/measure",
                    dict(receiver="soapy:0", op="stream", hz=100_000_000, sample_rate=2_400_000, fft=1024, average=1),
                    limit=2,
                )
                assert any(e["event"] == "spectrum" for e in second_ev), second_ev
                t1.join(timeout=5)
                assert not t1.is_alive(), "preempted stream did not terminate"
                assert any(e.get("cause") == "preempted" for e in first_events), first_events
            finally:
                http.shutdown()
                http.server_close()
        finally:
            mock.close()


if __name__ == "__main__":
    main()
