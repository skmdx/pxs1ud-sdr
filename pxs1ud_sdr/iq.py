# SPDX-License-Identifier: Apache-2.0 OR MIT
"""ISDB overlay image builder, wire-format converters and capture archive decoder."""
import ctypes
from dataclasses import dataclass
from fractions import Fraction
import json
from functools import cache, reduce
from hashlib import sha256
from operator import xor
from pathlib import Path
import struct

from . import data_path, lib_path

DEFAULT_STOCK = Path("/lib/firmware/isdbt_rio.inp")
BASE = 0x40260
TAIL = 0x551a4
LABEL = 0x52d14
STOCK = b"SMS-ISDBT 07.03.09 RIO"
VERSION = b"ISDB-IQ21"
TUNED_RATE_VERSIONS = (
    b"ISDB-IQ11", b"ISDB-IQ12", b"ISDB-IQ13", b"ISDB-IQ14",
    b"ISDB-IQ15", b"ISDB-IQ16", b"ISDB-IQ17", b"ISDB-IQ18",
    b"ISDB-IQ19", b"ISDB-IQ20", VERSION,
)
OLD_STREAMS = tuple(b"ISDB-IQ1" + suffix for suffix in (b"", b"a", b"b", b"c", b"d")) + (
    b"ISDB-IQ2",
    b"ISDB-IQ3",
    b"ISDB-IQ4",
    b"ISDB-IQ5",
    b"ISDB-IQ6",
    b"ISDB-IQ7",
    b"ISDB-IQ8",
    b"ISDB-IQ9",
    b"ISDB-IQ10",
    b"ISDB-IQ11",
    b"ISDB-IQ12",
    b"ISDB-IQ13",
    b"ISDB-IQ14",
    b"ISDB-IQ15",
    b"ISDB-IQ16",
    b"ISDB-IQ17",
    b"ISDB-IQ18",
    b"ISDB-IQ19",
    b"ISDB-IQ20",
)


FREQ_MIN, FREQ_MAX = 32_050_000, 1_255_500_000
BAND3_START = 356_000_000
BAND3_LITERALS = (0x40e12, 0x41be6, 0x4b8d0, 0x50d20)
UHF_LNA_LITERALS = (0x4174c, 0x4176e, 0x41c4c, 0x41e62, 0x42034, 0x44506)
# PX-S1UD wires the RF connector only to SMS2270 Pin A10 (UHF LNA), leaving VHF-L/H pins
# A8/A9 unconnected. Patch band selector 0x44dd0 (Bands 0/1/2, < 356 MHz) so the VHF mixer
# receives RF from the UHF LNA (0x852000 bit 19, 0x852040 bit 6) instead of the disconnected
# VHF LNA (0x852040 bits 7, 8), and set 0x852040 bit 1 (0x44dbc) to improve odd-harmonic
# and internal-clock rejection (+2.4..3.8 dB across 3x/5x/360 MHz without C/N loss).
# Keep stock 0x852040[14:9]=0x3f at tune time so stock AGC settles against the full VHF
# signal; --lna 1..4 remains available to attenuate strong coax.
VHF_UHF_LNA_PATCHES = (
    # Band 0 (< 84 MHz)
    (0x44e10, 0xd801, 0xd800),  # 0x852040 bit 7 (VHF LNA load): 1 -> 0
    (0x44e1c, 0xd901, 0xd900),  # 0x852040 bit 8 (VHF LNA enable): 1 -> 0
    (0x44e28, 0xd900, 0xd901),  # 0x852000 bit 19 (UHF LNA enable): 0 -> 1
    (0x44e5a, 0xd800, 0xd801),  # 0x852040 bit 6 (UHF LNA path): 0 -> 1
    (0x44e64, 0xd800, 0xd801),  # 0x852040 bit 1 (VHF harmonic rejection): 0 -> 1
    # Band 1 (84..150 MHz)
    (0x44f14, 0xd801, 0xd800),
    (0x44f20, 0xd901, 0xd900),
    (0x44f2c, 0xd900, 0xd901),
    (0x44f5e, 0xd800, 0xd801),  # shared with Band 2
    (0x44f68, 0xd800, 0xd801),  # 0x852040 bit 1, shared with Band 2
    # Band 2 (150..356 MHz)
    (0x44ff8, 0xd801, 0xd800),
    (0x45004, 0xd901, 0xd900),
    (0x45010, 0xd900, 0xd901),
)
SEL11_ROWS = ((0x52bac, 0x0003006b), (0x52bd0, 0x0004006b))
SEL11_SYSCLK_LITERAL = 0x4dc48
STOCK_SHA256 = "054520642d5d09cb7ab7d08dbd6fd9ba9365de56adf2e7d7d06927f9845ff818"
HOOKS = ((0x40262, 8), (0x425c2, 6), (0x42692, 6), (0x487f2, 8),
         (0x4312c, 4), (0x49156, 4), (0x50250, 4), (0x4367a, 4),
         (0x50d4e, 6), (0x440c4, 4), (0x454ac, 4))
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
    timer_floor: int = 900000
    slot_base: int | None = None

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
    def uses_tuned_clock(self):
        return self.selector == 8 and self.sysclk == 180_000_000

    @property
    def max_banks(self):
        return 340 * self.sysclk // (15 * self.words)

    @property
    def slots(self):
        addr = TX_BASE if self.ring_base == DCCM else 0xe5d000
        if self.slot_base is not None:
            addr = self.slot_base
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
LEGACY_RAW12 = Profile(2, 8, 180000000, 680, 3, DCCM, RAW_SLOTS, 1)
LEGACY_RAW14 = Profile(3, 11, 214000000, 256, 8, DCCM, RAW_SLOTS, 1)
PROFILES = {
    "stride": Profile(0, 8, 180000000, 4080, 3, BACKUP, (0x4100,) * 3, 0),
    "fir4": Profile(1, 8, 180000000, 4080, 3, BACKUP, (0x4100,) * 3, 2),
    "raw12": Profile(2, 8, 180000000, 204, 10, DCCM, RAW_SLOTS, 1),
    "raw14": Profile(3, 11, 222000000, 156, 13, DCCM, RAW_SLOTS, 1),
    "full12": Profile(4, 8, 180000000, 340, 6, DCCM, RAW_SLOTS, 1, 3),
    "raw16": Profile(5, 12, 244000000, 156, 13, DCCM, RAW_SLOTS, 1),
    "raw19": Profile(6, 12, 292000000, 120, 17, DCCM, (69 * 512,) * 3, 1,
                     timer_floor=990000, slot_base=BACKUP),
    "full2p4": Profile(7, 8, 36000000, 340, 6, DCCM, RAW_SLOTS, 1, 3),
}


SIGNED_INTERLEAVED, OFFSET_PAIRED, SIGNED_PAIRED, SIGNED_ROTATED, XOR24_12BIT = range(5)


def validate_pga(code):
    if type(code) is not int or (code != 0 and not 6 <= code <= 89):
        raise ValueError("PGA code must be 0 (automatic) or 6..89")
    return code


def validate_lna(stage):
    if type(stage) is not int or not 0 <= stage <= 5:
        raise ValueError("LNA stage must be 0 (automatic) or 1..5")
    return stage


def validate_mixer(stage):
    if type(stage) is not int or not 0 <= stage <= 7:
        raise ValueError("Mixer stage must be 0 (automatic) or 1..7")
    return stage


def validate_lpf(stage):
    if type(stage) is not int or not 0 <= stage <= 11:
        raise ValueError("LPF code must be 0 (automatic), 1..7 (wideband), or 8..11 (narrowband)")
    return stage


def profile_for_version(name, version=VERSION):
    if name == "full2p4" and version != b"ISDB-IQ21":
        raise ValueError("full2p4 requires ISDB-IQ21")
    if name == "raw19" and version not in TUNED_RATE_VERSIONS[2:]:
        raise ValueError("raw19 requires ISDB-IQ13")
    if name == "raw16" and version not in TUNED_RATE_VERSIONS[1:]:
        raise ValueError("raw16 requires ISDB-IQ12")
    if name == "raw14" and version not in (b"ISDB-IQ7", b"ISDB-IQ8", b"ISDB-IQ9", b"ISDB-IQ10", *TUNED_RATE_VERSIONS):
        return LEGACY_RAW14
    if name == "raw12" and version not in (b"ISDB-IQ9", b"ISDB-IQ10", *TUNED_RATE_VERSIONS):
        return LEGACY_RAW12
    return PROFILES[name]


def wire_format(profile, shift, version=VERSION):
    if profile in ("full12", "full2p4"):
        profile_for_version(profile, version)
        if version not in (b"ISDB-IQ5", b"ISDB-IQ6", b"ISDB-IQ7", b"ISDB-IQ8", b"ISDB-IQ9", b"ISDB-IQ10", *TUNED_RATE_VERSIONS) or shift != 4:
            raise ValueError(f"unsupported {profile} version or shift (requires shift=4)")
        return XOR24_12BIT
    if profile == "fir4":
        return OFFSET_PAIRED
    if version in (b"ISDB-IQ4", b"ISDB-IQ5", b"ISDB-IQ6", b"ISDB-IQ7", b"ISDB-IQ8", b"ISDB-IQ9", b"ISDB-IQ10", *TUNED_RATE_VERSIONS) and shift == 4:
        return SIGNED_ROTATED
    if version == b"ISDB-IQ3" and shift == 4:
        return SIGNED_PAIRED
    return SIGNED_INTERLEAVED


def assembler_profiles():
    """Emit the fixed-width records consumed by the ARC polling loop."""
    lines = [f".equ dccm, {DCCM}", f".equ backup, {BACKUP}", ".global state",
             f".equ state, {STATE}", f".equ band3_start, {BAND3_START}",
             f".equ freq_min, {FREQ_MIN}", f".equ freq_max, {FREQ_MAX}"]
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
        # 64 bytes. The host qualifies the same timer floor before acquisition.
        lap_ticks = p.timer_floor * 15 * p.words * p.ring_banks // p.sysclk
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


@cache
def overlay_bytes() -> bytes:
    return data_path("isdbt_iq.bin").read_bytes()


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
    """Load the Meson-built native shared library for the requested subsystem."""
    if component not in ("usb", "qam"):
        raise ValueError(component)
    lib = ctypes.CDLL(str(lib_path(component)))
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
        lib.qam_offset.argtypes = [ptr, ctypes.c_int, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_int]
        lib.qam_offset.restype = ctypes.c_double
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
    return native("qam").qam_offset(data, len(data)//(2*lane_bytes), rate.numerator, rate.denominator, lane_bytes)


def build(stock):
    if sha256(stock).hexdigest() != STOCK_SHA256:
        raise ValueError("expected SMS-ISDBT 07.03.09 RIO")
    patch = overlay_bytes()
    image = bytearray(stock)
    # ARC long immediates store the high halfword first; each halfword is little-endian.
    for expected, addresses in ((360_000_000, BAND3_LITERALS), (400_000_000, UHF_LNA_LITERALS)):
        for address in addresses:
            offset = 12 + address - BASE
            high, low = struct.unpack_from("<HH", stock, offset)
            if (high << 16 | low) != expected:
                raise ValueError(f"unexpected stock RF threshold at {address:#x}")
            struct.pack_into("<HH", image, offset, BAND3_START >> 16, BAND3_START & 0xffff)
    for address, expected, patched in VHF_UHF_LNA_PATCHES:
        offset = 12 + address - BASE
        if struct.unpack_from("<H", stock, offset)[0] != expected:
            raise ValueError(f"unexpected stock VHF band instruction at {address:#x}")
        struct.pack_into("<H", image, offset, patched)
    # Keep PLL1 at stock 193 MHz on selector 11 so CDC stays glitch-free at 222 MHz (14.8 Msps).
    sysclk_11 = PROFILES["raw14"].sysclk
    for row_addr, exp_r2m2 in SEL11_ROWS:
        offset = 12 + row_addr - BASE
        words = list(struct.unpack_from("<9I", stock, offset))
        if (words[1], words[2], words[3], words[4], words[6]) != (0x000400c0, 0x020000c0, exp_r2m2, 0x258000d6, 0x01c00101):
            raise ValueError(f"unexpected stock selector 11 row at {row_addr:#x}")
        words[1], words[2] = 0x000400c1, 0x020000c1
        words[3] = (exp_r2m2 & 0xffff0000) | (sysclk_11 // 2_000_000)
        words[4] = 0x25b20000 | (sysclk_11 // 1_000_000)
        words[6] = 0x01c10101
        struct.pack_into("<9I", image, offset, *words)
    clk_offset = 12 + SEL11_SYSCLK_LITERAL - BASE
    high, low = struct.unpack_from("<HH", stock, clk_offset)
    if (high << 16 | low) != 214_000_000:
        raise ValueError("unexpected stock selector 11 readback frequency")
    struct.pack_into("<HH", image, clk_offset, sysclk_11 >> 16, sysclk_11 & 0xffff)
    pos = 0
    for address, size in HOOKS:
        start = 12 + address - BASE
        image[start:start + size] = patch[pos:pos + size]
        pos += size
    # Private selector-12 tables follow the overlay, two crystal rows per profile.
    tail = bytearray(patch[pos:])
    for name, bus_mhz in (("raw16", 212), ("raw19", 255)):
        sample_mhz = PROFILES[name].sysclk // 1000000
        for address in (0x52c18, 0x52c3c):  # 12/16 MHz crystal
            row = list(struct.unpack_from("<9I", stock, 12 + address - BASE))
            row[1] = 0x00040000 | bus_mhz
            row[2] = 0x02000000 | bus_mhz
            row[3] = (row[3] & 0xffff0000) | (sample_mhz // 2)
            row[4] = (50 * bus_mhz << 16) | sample_mhz
            row[6] = 0x01000101 | (bus_mhz << 16)
            tail.extend(struct.pack("<9I", *row))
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
    if version in (b"ISDB-IQ3", b"ISDB-IQ4", b"ISDB-IQ5", b"ISDB-IQ6", b"ISDB-IQ7", b"ISDB-IQ8", b"ISDB-IQ9", b"ISDB-IQ10", *TUNED_RATE_VERSIONS):
        profile = profile_for_version(meta["profile"], version)
        profile.validate(meta["banks"], meta["decim"], meta["shift"])
        clock = meta["effective_sysclk_hz"] if version in TUNED_RATE_VERSIONS else profile.sysclk
        rate = Fraction(clock, 15 * meta["decim"])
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
    p = profile_for_version(profile, meta["version"].encode())
    nominal = p.rate(meta["decim"])
    rate = Fraction(meta["rate_num"], meta["rate_den"]) if meta["version"].encode() in TUNED_RATE_VERSIONS else nominal
    data = unpack_iq((directory / p.filename).read_bytes(), meta["wire_format"])
    raw = np.frombuffer(data, dtype="<i2" if p.bit_depth == 12 else "i1")
    lanes = raw.reshape(-1, 2).astype(np.float32)
    with output.open("xb") as out:
        np.savez(out, iq=lanes[:, 0] + 1j * lanes[:, 1], hz=meta["hz"],
                 nominal_sample_rate=float(nominal), rate_num=rate.numerator, rate_den=rate.denominator, profile=profile,
                 decim=meta["decim"], shift=meta["shift"], bit_depth=p.bit_depth)
