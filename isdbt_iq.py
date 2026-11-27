# SPDX-License-Identifier: Apache-2.0 OR MIT
"""Build the ISDB overlay or decode a verified continuous signed-byte I/Q recording."""
import argparse
import ctypes
from dataclasses import dataclass
from fractions import Fraction
import os
import platform
import shlex
import subprocess
import sys
import tempfile
import json
from functools import reduce
from functools import cache
from hashlib import sha256
from operator import xor
from pathlib import Path
import struct

from arc_overlay import assemble_overlay

DEFAULT_STOCK = Path("/lib/firmware/isdbt_rio.inp")
BASE = 0x40260
TAIL = 0x551a4
LABEL = 0x52d14
STOCK = b"SMS-ISDBT 07.03.09 RIO"
VERSION = b"ISDB-IQ6"
OLD_STREAMS = tuple(b"ISDB-IQ1" + suffix for suffix in (b"", b"a", b"b", b"c", b"d")) + (b"ISDB-IQ2", b"ISDB-IQ3", b"ISDB-IQ4", b"ISDB-IQ5")
FREQ_MIN, FREQ_MAX = 32_050_000, 1_255_500_000
BAND3_START = 356_000_000
BAND3_LITERALS = (0x40e12, 0x41be6, 0x4b8d0, 0x50d20)
STOCK_SHA256 = "054520642d5d09cb7ab7d08dbd6fd9ba9365de56adf2e7d7d06927f9845ff818"
HOOKS = ((0x40262, 8), (0x425c2, 6), (0x42692, 6), (0x487f2, 8),
         (0x4312c, 4), (0x49156, 4), (0x50250, 4), (0x4367a, 4))
DCCM = 0xf68704
BACKUP = 0xe51000
TX_BASE = BACKUP + 8192
STATE = 0xe6b000


@dataclass(frozen=True)
class Profile:
    number: int
    selector: int
    sysclk: int
    words: int
    ring_banks: int
    ring_base: int
    slot_sizes: tuple[int, ...]
    decim: int
    sample_bytes: int = 2

    @property
    def bit_depth(self):
        return self.sample_bytes * 4

    @property
    def filename(self):
        return f"stream.iq{self.bit_depth}"

    def bank_bytes(self, decim):
        return self.words // decim * self.sample_bytes

    def rate(self, decim):
        return Fraction(self.sysclk, 15 * decim)

    @property
    def max_banks(self):
        return 340 * self.sysclk // (15 * self.words)

    @property
    def slots(self):
        addr = TX_BASE if self.ring_base == DCCM else 0xe5d000
        result = []
        for size in self.slot_sizes:
            result.append(addr)
            addr += size
        return result

    def frame_banks(self, frame, decim):
        if self.ring_base != DCCM:
            return 2 * decim
        return (self.slot_sizes[frame % len(self.slot_sizes)] - 28) // self.bank_bytes(decim)

    def validate(self, banks, decim, shift):
        if not 0 <= banks <= self.max_banks or not 0 <= shift <= 4 or decim not in range(1, 5):
            raise ValueError("invalid physical bank count, decimation or shift")
        if self.decim and (decim != self.decim or shift != 4):
            raise ValueError("profile requires its fixed decimation and shift=4")


RAW_SLOTS = (0x8000,) * 3
PROFILES = {
    "stride": Profile(0, 8, 180000000, 4080, 3, BACKUP, (0x4100,) * 3, 0),
    "fir4": Profile(1, 8, 180000000, 4080, 3, BACKUP, (0x4100,) * 3, 2),
    "raw12": Profile(2, 8, 180000000, 680, 3, DCCM, RAW_SLOTS, 1),
    "raw14": Profile(3, 11, 214000000, 256, 8, DCCM, RAW_SLOTS, 1),
    "full12": Profile(4, 8, 180000000, 340, 6, DCCM, RAW_SLOTS, 1, 3),
}


SIGNED_INTERLEAVED, OFFSET_PAIRED, SIGNED_PAIRED, SIGNED_ROTATED, XOR24_12BIT = range(5)


def wire_format(profile, shift, version=VERSION):
    if profile == "full12":
        if version not in (b"ISDB-IQ5", VERSION) or shift != 4:
            raise ValueError("full12 requires IQ5 or newer with shift=4")
        return XOR24_12BIT
    if profile == "fir4":
        return OFFSET_PAIRED
    if version in (b"ISDB-IQ4", b"ISDB-IQ5", VERSION) and shift == 4:
        return SIGNED_ROTATED
    if version == b"ISDB-IQ3" and shift == 4:
        return SIGNED_PAIRED
    return SIGNED_INTERLEAVED


def assembler_profiles():
    """Emit the fixed-width records consumed by the ARC polling loop."""
    lines = [f".equ dccm, {DCCM}", f".equ backup, {BACKUP}", ".global state",
             f".equ state, {STATE}"]
    for name, p in PROFILES.items():
        end = p.ring_base + 4 * p.words * p.ring_banks
        limit = DCCM + 8192 if p.ring_base == DCCM else p.slots[0]
        assert end <= limit and p.slots[-1] + p.slot_sizes[-1] <= STATE
        prefix = f"profile_{name}"
        lines.append(f".equ {prefix}, {p.number}")
        for key,value in (("words",p.words),("ring_end",end),
                          ("slots_start",p.slots[0]),("slots_end",p.slots[-1]+p.slot_sizes[-1])):
            lines.extend([f".global {prefix}_{key}",f".equ {prefix}_{key}, {value}"])
    lines.append("profiles:")
    for p in PROFILES.values():
        # 64 bytes. Timer qualification allows 0.9..1.1 MHz.
        lap_ticks = 900000 * 15 * p.words * p.ring_banks // p.sysclk
        starts = p.slots + [0] * (3-len(p.slots))
        caps = [p.frame_banks(i, 1) for i in range(len(p.slots))] + [0] * (3-len(p.slots))
        values = (p.words, p.ring_banks, p.ring_base, p.ring_base+4*p.words*p.ring_banks,
                  p.selector, p.sysclk, lap_ticks-2, p.max_banks, p.decim, len(p.slots), *starts, *caps)
        lines.append(".long " + ", ".join(map(str, values)))
    lines.append("full_range_formats:")
    for index, (name, p) in enumerate(PROFILES.items()):
        assert p.number == index and all(p.words % (4*d) == 0 for d in ((p.decim,) if p.decim else range(1,5)))
        lines.append(f".byte {wire_format(name, 4)}")
    return "\n".join(lines) + "\n.balign 4\n"


def overlay():
    directory = Path(__file__).resolve().parent
    return assemble_overlay((directory / "isdbt_iq.S").read_text(),
                            (directory / "isdbt_iq.ld").read_text(), assembler_profiles())


def assemble(work, prefix):
    source = Path(__file__).resolve().parent
    obj, elf, blob = (work / name for name in ("iq.o", "iq.elf", "iq.bin"))
    (work / "profiles.inc").write_text(assembler_profiles())
    subprocess.run([prefix+"as", "-I", work, "-mcpu=arc700", "-o", obj, source/"isdbt_iq.S"], check=True)
    subprocess.run([prefix+"ld", "-T", source/"isdbt_iq.ld", "-o", elf, obj], check=True)
    subprocess.run([prefix+"objcopy", "-O", "binary", elf, blob], check=True)
    return elf, blob


def unpack_iq(data, fmt):
    """Convert wire bytes to interleaved signed lanes (s8 or little-endian s16)."""
    if fmt == XOR24_12BIT:
        if len(data) % 12:
            raise ValueError("incomplete XOR24 quartet")
        output = ctypes.create_string_buffer(len(data) // 3 * 4)
        native("qam").unpack_xor24(data, output, len(data))
        return output.raw
    if fmt == SIGNED_INTERLEAVED:
        return data
    if fmt not in (OFFSET_PAIRED, SIGNED_PAIRED, SIGNED_ROTATED) or len(data) % 4:
        raise ValueError("invalid paired I/Q payload")
    output = ctypes.create_string_buffer(len(data))
    native("qam").unpack_paired(data, output, len(data), fmt)
    return output.raw


@cache
def native(component):
    """Compile once per source/ABI, publishing only complete shared objects."""
    if component not in ("usb", "qam"):
        raise ValueError(component)
    source = Path(__file__).with_name("isdbc_native.c")
    abi = component, sys.platform, platform.machine(), ctypes.sizeof(ctypes.c_void_p)
    identity = b"".join(source.with_name(name).read_bytes() for name in
                        ("isdbc_native.c", "isdbc_fft.h", "isdbc_xor24.h")) + repr(abi).encode()
    directory = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "pxs1ud-sdr"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / (component + "-" + sha256(identity).hexdigest()[:20] + ".so")
    if not path.exists():
        flags = (["-DBUILD_USB", *shlex.split(subprocess.check_output(
            ["pkg-config", "--cflags", "--libs", "libusb-1.0"], text=True))] if component == "usb" else [])
        with tempfile.TemporaryDirectory(dir=directory) as scratch:
            obj = Path(scratch) / path.name
            subprocess.run([*shlex.split(os.environ.get("CC", "cc")), "-O3", "-std=c11",
                            "-Wall", "-Wextra", "-fPIC", "-shared", str(source), *flags, "-lm", "-o", str(obj)], check=True)
            os.replace(obj, path)
    lib = ctypes.CDLL(str(path))
    if component == "qam":
        ptr, size = ctypes.c_void_p, ctypes.c_size_t
        lib.unpack_xor24.argtypes = [ptr, ptr, size]
        lib.unpack_paired.argtypes = [ptr, ptr, size, ctypes.c_int]
        lib.unpack_xor24.restype = lib.unpack_paired.restype = None
        lib.iq_decimator_size.argtypes = []
        lib.iq_decimator_size.restype = size
        lib.iq_decimator_init.argtypes = [ptr, ctypes.c_uint]
        lib.iq_decimator_init.restype = None
        lib.iq_to_u8_decim.argtypes = [ptr, ptr, ptr, size]
        lib.iq_to_u8_decim.restype = size
        lib.iq_to_float_decim.argtypes = [ptr, ptr, ptr, size, ctypes.c_int]
        lib.iq_to_float_decim.restype = size
    return lib


class IQDecimator:
    """One stream of signed I/Q, with shared FIR history and output phase."""

    def __init__(self, factor):
        if factor not in range(1, 7):
            raise ValueError("decimation must be 1..6")
        self.factor = factor
        self.lib = native("qam")
        self.state = ctypes.create_string_buffer(self.lib.iq_decimator_size())
        self.lib.iq_decimator_init(self.state, factor)

    def convert(self, lanes) -> bytes:
        if len(lanes) % 2:
            raise ValueError("incomplete I/Q sample")
        samples = len(lanes) // 2
        out = ctypes.create_string_buffer(2 * ((samples+self.factor-1)//self.factor))
        length = self.lib.iq_to_u8_decim(self.state, lanes, out, samples)
        return memoryview(out).cast("B")[:length].tobytes()

    def complex_float(self, wire, fmt) -> bytes:
        lanes = unpack_iq(wire,fmt)
        wide = fmt == XOR24_12BIT
        samples = len(lanes) // (4 if wide else 2)
        out = ctypes.create_string_buffer(8 * ((samples+self.factor-1)//self.factor))
        n = self.lib.iq_to_float_decim(self.state,lanes,out,samples,wide)
        return memoryview(out).cast("B")[:n].tobytes()


def qualification_length(rate):
    from math import ceil
    return ceil(3 * 16384 * rate / 5274000) + 99


def qam_offset(data, rate, lane_bytes=1):
    lib = native("usb")
    lib.usb_qam_offset.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_int]
    lib.usb_qam_offset.restype = ctypes.c_double
    return lib.usb_qam_offset(data, len(data)//(2*lane_bytes), rate.numerator, rate.denominator, lane_bytes)


def build(stock):
    if sha256(stock).hexdigest() != STOCK_SHA256:
        raise ValueError("expected SMS-ISDBT 07.03.09 RIO")
    patch, _ = overlay()
    image = bytearray(stock)
    # ARC long immediates store the high halfword first; each halfword is little-endian.
    for address in BAND3_LITERALS:
        offset = 12 + address - BASE
        high, low = struct.unpack_from("<HH", stock, offset)
        if (high << 16 | low) != 360_000_000:
            raise ValueError(f"unexpected stock Band 3 threshold at {address:#x}")
        struct.pack_into("<HH", image, offset, BAND3_START >> 16, BAND3_START & 0xffff)
    pos = 0
    for address, size in HOOKS:
        start = 12 + address - BASE
        image[start:start + size] = patch[pos:pos + size]
        pos += size
    tail = patch[pos:]
    if not tail or len(tail) % 4 or TAIL + len(tail) > 0x5a000:
        raise ValueError("invalid overlay extent")
    image.extend(tail)
    start = 12 + LABEL - BASE
    image[start:start + len(STOCK)] = VERSION.ljust(len(STOCK), b"\0")
    struct.pack_into("<I", image, 4, len(image) - 12)
    image[0] = reduce(xor, image[4:])
    return bytes(image)


def recording_metadata(directory):
    meta = json.loads((directory / "capture.json").read_text())
    legacy = meta["version"] == "ISDB-IQ1"
    words = 4096 if legacy else PROFILES["stride"].words
    ratios = (1, 2) if legacy else (1, 2, 3, 4)
    if (meta["version"].encode() not in (*OLD_STREAMS, VERSION) or meta["status"] != "ok" or
            meta["banks"] != meta["received"] or meta["overrun"] or meta["decim"] not in ratios):
        raise ValueError("incomplete I/Q recording")
    version = meta["version"].encode()
    if version in (b"ISDB-IQ3", b"ISDB-IQ4", b"ISDB-IQ5", VERSION):
        profile = PROFILES[meta["profile"]]
        profile.validate(meta["banks"], meta["decim"], meta["shift"])
        rate = profile.rate(meta["decim"])
        if (meta["rate_num"], meta["rate_den"]) != (rate.numerator, rate.denominator):
            raise ValueError("recording rate disagrees with profile")
        words = profile.words
        if meta["wire_format"] != wire_format(meta["profile"], meta["shift"], version):
            raise ValueError("recording wire format disagrees with profile and shift")
    else:
        meta["profile"] = meta.get("filter", "stride")
        meta["wire_format"] = wire_format(meta["profile"], meta.get("shift"), version)
    profile = PROFILES[meta["profile"]]
    if (directory / profile.filename).stat().st_size != profile.sample_bytes * meta["banks"] * words // meta["decim"]:
        raise ValueError("sample file length does not match verified capture")
    return meta


def decode(directory, output):
    import numpy as np

    meta = recording_metadata(directory)
    profile = meta["profile"]
    rate = PROFILES[profile].rate(meta["decim"])
    p = PROFILES[profile]
    data = unpack_iq((directory / p.filename).read_bytes(), meta["wire_format"])
    raw = np.frombuffer(data, dtype="<i2" if p.bit_depth == 12 else "i1")
    lanes = raw.reshape(-1, 2).astype(np.float32)
    with output.open("xb") as out:
        np.savez(out, iq=lanes[:, 0] + 1j * lanes[:, 1], hz=meta["hz"],
                 nominal_sample_rate=float(rate), rate_num=rate.numerator, rate_den=rate.denominator, profile=profile,
                 decim=meta["decim"], shift=meta["shift"], bit_depth=p.bit_depth)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    decoder = commands.add_parser("decode")
    decoder.add_argument("directory", type=Path)
    decoder.add_argument("output", type=Path)
    args = parser.parse_args()
    decode(args.directory, args.output)


if __name__ == "__main__":
    main()
