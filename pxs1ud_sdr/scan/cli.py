# SPDX-License-Identifier: Apache-2.0 OR MIT
"""Detect real RF signals while mechanically rejecting noise, spurs, images and harmonics."""

import argparse
import json
from pathlib import Path
import re
import sys

from .. import iq, wire
from ..profiles import SCAN_PROFILES
from .entropy import scan_entropy_band
from .models import _signals_overlap
from .plan import ScanPlanError
from .sweep import scan_band

FREQ_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([kKmMgG]?)(?:[hH][zZ])?\s*$")
FREQ_UNITS = {"": 1, "k": 1_000, "m": 1_000_000, "g": 1_000_000_000}


def parse_freq(text):
    m = FREQ_RE.match(text)
    if not m:
        raise ValueError(f"invalid frequency: {text!r}")
    hz = round(float(m.group(1)) * FREQ_UNITS[m.group(2).lower()])
    if not wire.FREQ_MIN <= hz <= wire.FREQ_MAX:
        raise ValueError(
            f"frequency {hz / 1e6:.3f} MHz outside {wire.FREQ_MIN / 1e6:.2f}–{wire.FREQ_MAX / 1e6:.1f} MHz"
        )
    return hz


def _format_bw(bw_hz):
    if bw_hz >= 1_000_000:
        return f"{bw_hz / 1e6:6.2f} MHz"
    return f"{bw_hz / 1e3:6.1f} kHz"


_SCAN_COLS = f"{'Freq (MHz)':>11} {'SNR':>7} {'Avg':>7} {'dBFS':>7} {'BW (-10dB)':>11} {'t_CV':>6}  Kind"
_ENTROPY_COLS = (
    f"{'Freq (MHz)':>11} {'Z_t':>7} {'H_t':>7} {'MeanSNR':>8} {'PeakSNR':>8} "
    f"{'Duty':>6} {'BW':>10} {'LOs':>5}  Kind"
)


def _format_signal_row(s):
    return (
        f"{s['freq_hz'] / 1e6:11.4f} {s['snr_db']:+6.1f}d {s['avg_snr_db']:+6.1f}d "
        f"{s['dbfs']:7.1f} {_format_bw(s['bw_hz']):>11} {s['t_cv']:6.2f}  {s['kind']}"
    )


def _format_entropy_row(s):
    return (
        f"{s['freq_hz'] / 1e6:11.4f} {s['z_t']:6.1f}σ {s['h_t']:7.4f} "
        f"{s['mean_snr_db']:+7.1f}d {s['peak_snr_db']:+7.1f}d "
        f"{s['duty_pct']:5.1f}% {_format_bw(s['bw_hz']):>10} "
        f"{s['lo_hits']:>2}/{s['lo_cov']:<2} {s['kind']}"
    )


def _summarize_rejected(rej):
    counts = {}
    for r in rej:
        counts[r["reason"]] = counts.get(r["reason"], 0) + 1
    return ", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "none"


def _print_rejected(rej, reason_width):
    print("\nRejected artifacts:")
    print(f"{'Freq (MHz)':>11} {'SNR':>7} {'BW':>11}  {'Reason':<{reason_width}} Detail")
    for r in rej:
        print(
            f"{r['freq_hz'] / 1e6:11.4f} {r['snr_db']:+6.1f}d {_format_bw(r['bw_hz']):>11}  "
            f"{r['reason']:<{reason_width}} {r['detail']}"
        )


def _diff_signals(emitted, final):
    pairs = []
    for ei, e in enumerate(emitted):
        for fi, f in enumerate(final):
            if _signals_overlap(e["freq_hz"], e["bw_hz"], f["freq_hz"], f["bw_hz"], 10_000.0):
                pairs.append((abs(e["freq_hz"] - f["freq_hz"]), ei, fi))
    pairs.sort()
    matched_e = set()
    matched_f = set()
    for _, ei, fi in pairs:
        if ei not in matched_e and fi not in matched_f:
            matched_e.add(ei)
            matched_f.add(fi)
    added = [f for fi, f in enumerate(final) if fi not in matched_f]
    retracted = [e for ei, e in enumerate(emitted) if ei not in matched_e]
    return added, retracted


def _rejection_note(sig, rej):
    matches = [
        (abs(sig["freq_hz"] - r["freq_hz"]), r)
        for r in rej
        if _signals_overlap(sig["freq_hz"], sig["bw_hz"], r["freq_hz"], r["bw_hz"], 15_000.0)
    ]
    if not matches:
        return "below final threshold"
    r = min(matches, key=lambda item: item[0])[1]
    return f"{r['reason']}: {r['detail']}" if r.get("detail") else r["reason"]


class _LivePrinter:
    """Stream detected rows as Dual-LO slices settle, then print any post-scan diff and summary."""

    def __init__(self, *, entropy=False, show_rejected=False):
        self.entropy = entropy
        self.show_rejected = show_rejected
        self.emitted = []

    def start(self, meta):
        if self.entropy:
            print(
                f"Entropy scan {meta['start_hz'] / 1e6:.3f}–{meta['stop_hz'] / 1e6:.3f} MHz "
                f"({meta['profile']}, {meta['lo_steps']} dual-LO steps × {meta['dwell_s']:.1f}s, "
                f"FFT={meta['nfft']}, Z>={meta['z_threshold']:.1f}σ)",
                flush=True,
            )
            print(_ENTROPY_COLS, flush=True)
        else:
            print(
                f"Scan {meta['start_hz'] / 1e6:.3f}–{meta['stop_hz'] / 1e6:.3f} MHz "
                f"({meta['profile']}, {meta['lo_steps']} dual-LO steps)",
                flush=True,
            )
            print(_SCAN_COLS, flush=True)

    def emit(self, sig):
        self.emitted.append(sig)
        fmt = _format_entropy_row if self.entropy else _format_signal_row
        print(fmt(sig), flush=True)

    def finish(self, result):
        sigs = result["signals"]
        rej = result["rejected"]
        fmt = _format_entropy_row if self.entropy else _format_signal_row
        if not self.emitted and not sigs:
            msg = (
                "  (no low-entropy signals detected above threshold)"
                if self.entropy
                else "  (no real signals detected above threshold)"
            )
            print(msg, flush=True)
        else:
            added, retracted = _diff_signals(self.emitted, sigs)
            if added or retracted:
                print("Post-scan adjustments:", flush=True)
                for s in added:
                    print(f"  + {fmt(s)}", flush=True)
                for s in retracted:
                    print(f"  - {s['freq_hz'] / 1e6:11.4f} MHz ({_rejection_note(s, rej)})", flush=True)
        elapsed = f"{result['elapsed_s']:.1f}s" if self.entropy else f"{result['elapsed_s']:.2f}s"
        skip_note = f" | Skipped LOs: {len(result['skipped'])}" if result.get("skipped") else ""
        print(
            f"Detected: {len(sigs)} real | Filtered: {len(rej)} ({_summarize_rejected(rej)}){skip_note} | {elapsed}",
            flush=True,
        )
        if self.show_rejected and rej:
            _print_rejected(rej, 18 if self.entropy else 16)


def print_report(result, show_rejected=False):
    sigs = result["signals"]
    rej = result["rejected"]
    print(
        f"Scan {result['start_hz'] / 1e6:.3f}–{result['stop_hz'] / 1e6:.3f} MHz "
        f"({result['profile']}, {result['lo_steps']} dual-LO steps, {result['elapsed_s']:.2f}s)"
    )
    if sigs:
        print(_SCAN_COLS)
        for s in sigs:
            print(_format_signal_row(s))
    else:
        print("  (no real signals detected above threshold)")

    print(f"Detected: {len(sigs)} real | Filtered: {len(rej)} ({_summarize_rejected(rej)})")

    if show_rejected and rej:
        _print_rejected(rej, 16)


def print_entropy_report(result, show_rejected=False):
    sigs = result["signals"]
    rej = result["rejected"]
    print(
        f"Entropy scan {result['start_hz'] / 1e6:.3f}–{result['stop_hz'] / 1e6:.3f} MHz "
        f"({result['profile']}, {result['lo_steps']} dual-LO steps × {result['dwell_s']:.1f}s, "
        f"FFT={result['nfft']}, Z>={result['z_threshold']:.1f}σ, {result['elapsed_s']:.1f}s)"
    )
    if sigs:
        print(_ENTROPY_COLS)
        for s in sigs:
            print(_format_entropy_row(s))
    else:
        print("  (no low-entropy signals detected above threshold)")

    skip_note = f" | Skipped LOs: {len(result['skipped'])}" if result.get("skipped") else ""
    print(f"Detected: {len(sigs)} real | Filtered: {len(rej)} ({_summarize_rejected(rej)}){skip_note}")

    if show_rejected and rej:
        _print_rejected(rej, 18)


def main(argv=None):
    try:
        return _scan_cli(argv)
    except ScanPlanError as exc:
        print(f"pxs1ud-scan: {exc}", file=sys.stderr)
        return 2
    except wire.ReceiverPreempted as exc:
        print(f"pxs1ud-scan: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\npxs1ud-scan: interrupted", file=sys.stderr)
        return 130


def _scan_cli(argv):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("start", help="start frequency (e.g. 76M, 128M, 435000000)")
    ap.add_argument("stop", help="stop frequency (e.g. 108M, 138M, 960M)")
    ap.add_argument("--receiver", default="127.0.0.1:1235", help="native I/Q host:port or unix socket")
    ap.add_argument("--profile", choices=("auto", *SCAN_PROFILES), default="auto")
    ap.add_argument("--pga", type=int, default=0, help="analog baseband PGA code, 6..89 (0: stock AGC)")
    ap.add_argument("--lna", type=int, choices=range(6), default=0, help="RF LNA stage, 1..5 (0: stock AGC)")
    ap.add_argument("--mixer", type=int, choices=range(8), default=0, help="RF mixer stage, 1..7 (0: stock AGC)")
    ap.add_argument("--lpf", type=int, choices=range(12), default=0,
                    help="Analog baseband LPF code, 1..7 wideband or 8..11 narrowband (0: automatic)")
    ap.add_argument("--fast-tune", action="store_true", help="Also try RF-only retunes with automatic PGA")
    ap.add_argument("--entropy", action="store_true", help="multi-second STFT temporal-entropy scan mode")
    ap.add_argument("--banks", type=int, default=None, help="DMA banks per LO step (overrides --dwell)")
    ap.add_argument(
        "--dwell",
        type=float,
        default=None,
        help="capture duration per LO step in seconds (default: 0.025, or 3.0 with --entropy)",
    )
    ap.add_argument(
        "--fft",
        type=int,
        choices=(4096, 8192, 16384, 32768),
        default=None,
        help="FFT size (default: 16384, or 8192 with --entropy)",
    )
    ap.add_argument("--threshold", type=float, default=6.0, help="detection SNR threshold in dB")
    ap.add_argument(
        "--z-threshold",
        type=float,
        default=5.0,
        help="temporal-entropy drop threshold in sigma (for --entropy, default: 5.0)",
    )
    ap.add_argument(
        "--no-single-lo-bursts",
        action="store_true",
        help="require >=2 LO/IF hits in --entropy mode (ignore 1-LO intermittent bursts)",
    )
    ap.add_argument("--keep-cw", action="store_true", help="keep unmodulated non-clock-grid CW signals")
    ap.add_argument("--no-subharmonic-probe", action="store_true", help="skip out-of-band f/2, f/3 harmonic check")
    ap.add_argument("--show-rejected", action="store_true", help="print filtered ghosts, spurs and harmonics")
    ap.add_argument("--quiet", action="store_true", help="suppress stderr progress output in --entropy mode")
    ap.add_argument("--json", dest="json_path", help="write JSON report to file ('-' for stdout)")
    args = ap.parse_args(argv)
    try:
        iq.validate_pga(args.pga)
        start_hz = parse_freq(args.start)
        stop_hz = parse_freq(args.stop)
    except ValueError as exc:
        ap.error(str(exc))
    if start_hz > stop_hz:
        ap.error("start frequency must not exceed stop frequency")
    if args.banks is not None and args.dwell is not None:
        ap.error("specify either --banks or --dwell, not both")
    if args.entropy and args.banks is not None:
        ap.error("--banks cannot be combined with --entropy (use --dwell)")

    printer = None if args.json_path == "-" else _LivePrinter(entropy=args.entropy, show_rejected=args.show_rejected)
    if args.entropy:
        dwell_s = 3.0 if args.dwell is None else args.dwell
        if dwell_s < 0.2:
            ap.error("--dwell with --entropy must be at least 0.2s")
        nfft = 8192 if args.fft is None else args.fft
        result = scan_entropy_band(
            args.receiver,
            start_hz,
            stop_hz,
            profile=args.profile,
            dwell_s=dwell_s,
            nfft=nfft,
            z_threshold=args.z_threshold,
            pga=args.pga,
            lna=args.lna,
            mixer=args.mixer,
            lpf=args.lpf,
            fast_tune=args.fast_tune,
            include_single_lo=not args.no_single_lo_bursts,
            progress=(not args.quiet) and args.json_path != "-",
            on_start=printer.start if printer is not None else None,
            on_signal=printer.emit if printer is not None else None,
        )
    else:
        dwell_s = 0.025 if args.dwell is None else args.dwell
        if dwell_s <= 0:
            ap.error("--dwell must be positive")
        nfft = 16384 if args.fft is None else args.fft
        result = scan_band(
            args.receiver,
            start_hz,
            stop_hz,
            profile=args.profile,
            dwell_s=dwell_s,
            banks=args.banks,
            nfft=nfft,
            threshold_db=args.threshold,
            pga=args.pga,
            lna=args.lna,
            mixer=args.mixer,
            lpf=args.lpf,
            fast_tune=args.fast_tune,
            keep_cw=args.keep_cw,
            probe_subharmonics=not args.no_subharmonic_probe,
            on_start=printer.start if printer is not None else None,
            on_signal=printer.emit if printer is not None else None,
        )

    if args.json_path == "-":
        print(json.dumps(result, indent=2))
    else:
        assert printer is not None
        printer.finish(result)
        if args.json_path:
            Path(args.json_path).write_text(json.dumps(result, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
