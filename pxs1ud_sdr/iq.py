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
VERSION = b"ISDB-IQ26"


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
LOAN_BACKUP = 0x58000
TX_BASE = BACKUP + 8192
STATE = 0xe6be00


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
    pll2_word: int = 0

    @property
    def bit_depth(self):
        return self.sample_bytes * 4

    @property
    def filename(self):
        return f"stream.iq{self.bit_depth}"

    @property
    def wire_format(self):
        if self.sample_bytes == 3:
            return XOR24_12BIT
        return OFFSET_PAIRED if self.decim == 2 else SIGNED_ROTATED

    @property
    def bank_samples(self):
        return self.words // self.decim

    @property
    def bank_bytes(self):
        return self.bank_samples * self.sample_bytes

    @property
    def adc_rate(self):
        return Fraction(self.sysclk, 15)

    @property
    def rate(self):
        return Fraction(self.sysclk, 15 * self.decim)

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

    def frame_banks(self, frame):
        return (self.slot_sizes[frame % len(self.slot_sizes)] - 28) // self.bank_bytes

    def validate(self, banks):
        if not 0 <= banks <= self.max_banks:
            raise ValueError("invalid physical bank count")


OFFSET_PAIRED, SIGNED_ROTATED, XOR24_12BIT = range(3)
MAX_FACTOR = 10
RAW_SLOTS = (0x8000,) * 3
PROFILES = {
    "fir4": Profile(0, 8, 180000000, 4080, 3, BACKUP, (0x4100,) * 3, 2),
    "raw12": Profile(1, 8, 180000000, 204, 10, DCCM, RAW_SLOTS, 1),
    "raw14": Profile(2, 11, 222000000, 156, 13, DCCM, RAW_SLOTS, 1),
    "full12": Profile(3, 8, 180000000, 340, 6, DCCM, RAW_SLOTS, 1, 3),
    "raw16": Profile(4, 12, 244000000, 156, 13, DCCM, RAW_SLOTS, 1),
    # Larger HIF frames reduce the completion interrupt rate on the 17-bank DMA ring.
    "raw19": Profile(5, 12, 292000000, 120, 17, DCCM, (107 * 512,) * 2, 1,
                     timer_floor=990000, slot_base=BACKUP),
    "full2p4": Profile(6, 8, 36000000, 340, 6, DCCM, RAW_SLOTS, 1, 3, pll2_word=0x20304802),
    "full1p05": Profile(7, 8, 15750000, 340, 6, DCCM, RAW_SLOTS, 1, 3, pll2_word=0x20603f02),
    "raw20": Profile(8, 12, 300000000, 120, 17, DCCM, (107 * 512,) * 2, 1,
                     timer_floor=990000, slot_base=BACKUP),
}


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


def assembler_profiles():
    """Emit the fixed-width records consumed by the ARC polling loop."""
    lines = [f".equ dccm, {DCCM}", f".equ backup, {BACKUP}", ".global state",
             f".equ state, {STATE}", ".global loan_backup", f".equ loan_backup, {LOAN_BACKUP}",
             f".equ band3_start, {BAND3_START}",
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
    lines.extend([f".equ profile_count, {len(PROFILES)}", "profiles:"])
    for p in PROFILES.values():
        # 64 bytes. The host qualifies the same timer floor before acquisition.
        lap_ticks = p.timer_floor * 15 * p.words * p.ring_banks // p.sysclk
        starts = p.slots + [0] * (3-len(p.slots))
        caps = [p.frame_banks(i) for i in range(len(p.slots))] + [0] * (3-len(p.slots))
        values = (p.words, p.ring_banks, p.ring_base, p.ring_base+4*p.words*p.ring_banks,
                  p.selector, p.sysclk, lap_ticks-2, p.max_banks, p.decim, len(p.slots), *starts, *caps)
        lines.append(".long " + ", ".join(map(str, values)))
    lines.append("profile_formats:")
    for index, p in enumerate(PROFILES.values()):
        assert p.number == index and p.decim > 0 and p.words % (4 * p.decim) == 0
        lines.append(f".byte {p.wire_format}")
    lines.extend([".balign 4", "profile_pll2:"])
    for p in PROFILES.values():
        if p.pll2_word:
            r, m, post = p.pll2_word & 255, (p.pll2_word >> 8) & 1023, (p.pll2_word >> 18) & 255
            assert r and post and p.sysclk * r * post == 12_000_000 * m
        lines.append(f".long {p.pll2_word}")
    return "\n".join(lines) + "\n"


@cache
def overlay_bytes() -> bytes:
    return data_path("isdbt_iq.bin").read_bytes()


def _wire_samples(size, fmt):
    if fmt == XOR24_12BIT:
        if size % 12:
            raise ValueError("incomplete XOR24 quartet")
        return size // 3
    if fmt not in (OFFSET_PAIRED, SIGNED_ROTATED) or size % 4:
        raise ValueError("invalid paired I/Q payload")
    return size // 2


def _unpack_into(data, fmt, output):
    if not len(data):
        return
    src = data
    if isinstance(data, memoryview):
        src = bytes(data) if data.readonly else ctypes.addressof(ctypes.c_char.from_buffer(data))
    if fmt == XOR24_12BIT:
        native("qam").unpack_xor24(src, output, len(data))
    else:
        native("qam").unpack_paired(src, output, len(data), fmt)


def unpack_iq(data, fmt):
    """Convert wire bytes to interleaved signed lanes (s8 or little-endian s16)."""
    samples = _wire_samples(len(data), fmt)
    output = ctypes.create_string_buffer(samples * (4 if fmt == XOR24_12BIT else 2))
    _unpack_into(data, fmt, output)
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
        lib.iq_decimator_ratio.argtypes = [ctypes.POINTER(ctypes.c_uint)] * 2
        lib.iq_decimator_ratio.restype = ctypes.c_int
        lib.iq_decimator_init_rational.argtypes = [ptr, ctypes.c_uint, ctypes.c_uint]
        lib.iq_decimator_init_rational.restype = ctypes.c_int
        lib.iq_to_u8_decim.argtypes = [ptr, ptr, ptr, size, ctypes.c_int]
        lib.iq_to_u8_decim.restype = size
        lib.iq_to_float_decim.argtypes = [ptr, ptr, ptr, size, ctypes.c_int]
        lib.iq_to_float_decim.restype = size
        lib.qam_offset.argtypes = [ptr, ctypes.c_int, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_int]
        lib.qam_offset.restype = ctypes.c_double
    return lib


def resampling_ratio(up, down):
    """Return a reduced ratio supported by the native FIR, or None."""
    if not 1 <= up <= down <= ctypes.c_uint(-1).value:
        return None
    u, d = ctypes.c_uint(up), ctypes.c_uint(down)
    if native("qam").iq_decimator_ratio(ctypes.byref(u), ctypes.byref(d)):
        return None
    return u.value, d.value


class IQDecimator:
    """One stream of signed I/Q, with shared FIR history and output phase."""

    def __init__(self, factor=1, *, up=1):
        self.lib = native("qam")
        self.state = ctypes.create_string_buffer(self.lib.iq_decimator_size())
        if (not 1 <= up <= factor <= ctypes.c_uint(-1).value
                or self.lib.iq_decimator_init_rational(self.state, up, factor)):
            raise ValueError(f"unsupported resampling ratio {up}/{factor}")
        self.up, self.factor = up, factor

    def _capacity(self, samples):
        return (samples * self.up + self.factor - 1) // self.factor

    def cu8_converter(self, profile):
        """Convert one wire frame. The returned view is valid until the next conversion."""
        fmt = profile.wire_format
        wide = fmt == XOR24_12BIT
        capacity = max(profile.slot_sizes) // profile.sample_bytes
        lanes = ctypes.create_string_buffer(capacity * (4 if wide else 2))
        out = ctypes.create_string_buffer(2 * self._capacity(capacity))
        view = memoryview(out).cast("B")

        def convert(data):
            samples = _wire_samples(len(data), fmt)
            if samples > capacity:
                raise ValueError("wire frame exceeds profile slot size")
            _unpack_into(data, fmt, lanes)
            n = self.lib.iq_to_u8_decim(self.state, lanes, out, samples, wide)
            return view[:n]

        return convert

    def convert(self, lanes, wide=False) -> bytes:
        width = 4 if wide else 2
        if len(lanes) % width:
            raise ValueError("incomplete I/Q sample")
        samples = len(lanes) // width
        out = ctypes.create_string_buffer(2 * self._capacity(samples))
        length = self.lib.iq_to_u8_decim(self.state, lanes, out, samples, int(wide))
        return memoryview(out).cast("B")[:length].tobytes()

    def complex_float(self, wire, fmt) -> bytes:
        lanes = unpack_iq(wire,fmt)
        wide = fmt == XOR24_12BIT
        samples = len(lanes) // (4 if wide else 2)
        out = ctypes.create_string_buffer(8 * self._capacity(samples))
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
    # PLL1 post-divider and multiplier are independent of the byte-wide peripheral dividers.
    for name, bus_mhz, post, mult, aux in (("raw16", 212, 4, 212, 212),
                                           ("raw19", 255, 4, 255, 255),
                                           ("raw20", 272, 3, 204, 255)):
        sample_mhz = PROFILES[name].sysclk // 1000000
        for address in (0x52c18, 0x52c3c):  # 12/16 MHz crystal
            row = list(struct.unpack_from("<9I", stock, 12 + address - BASE))
            row[1] = post << 16 | mult
            row[2] = 0x02000000 | aux
            row[3] = (row[3] & 0xffff0000) | (sample_mhz // 2)
            row[4] = (50 * bus_mhz << 16) | sample_mhz
            row[6] = 0x01000101 | (aux << 16)
            tail.extend(struct.pack("<9I", *row))
    if not tail or len(tail) % 4 or TAIL + len(tail) > LOAN_BACKUP:
        raise ValueError("invalid overlay extent")
    image.extend(tail)
    start = 12 + LABEL - BASE
    image[start:start + len(STOCK)] = VERSION.ljust(len(STOCK), b"\0")
    struct.pack_into("<I", image, 4, len(image) - 12)
    image[0] = reduce(xor, image[4:])
    return bytes(image)


def recording_metadata(directory):
    meta = json.loads((directory / "capture.json").read_text())
    if (meta["version"] not in ("ISDB-IQ23", "ISDB-IQ24", "ISDB-IQ25", VERSION.decode()) or meta["status"] != "ok" or
            meta["banks"] != meta["received"] or meta["overrun"] or
            meta["profile"] not in PROFILES):
        raise ValueError("unsupported or incomplete I/Q recording")
    profile = PROFILES[meta["profile"]]
    profile.validate(meta["banks"])
    rate = Fraction(meta["effective_sysclk_hz"], 15 * profile.decim)
    if (meta["rate_num"], meta["rate_den"]) != (rate.numerator, rate.denominator):
        raise ValueError("recording rate disagrees with profile")
    if meta["wire_format"] != profile.wire_format:
        raise ValueError("recording wire format disagrees with profile")
    if (directory / profile.filename).stat().st_size != meta["banks"] * profile.bank_bytes:
        raise ValueError("sample file length does not match verified capture")
    return meta


def decode(directory, output):
    import numpy as np

    meta = recording_metadata(directory)
    profile = meta["profile"]
    p = PROFILES[profile]
    rate = Fraction(meta["rate_num"], meta["rate_den"])
    data = unpack_iq((directory / p.filename).read_bytes(), meta["wire_format"])
    raw = np.frombuffer(data, dtype="<i2" if p.bit_depth == 12 else "i1")
    lanes = raw.reshape(-1, 2).astype(np.float32)
    with output.open("xb") as out:
        np.savez(out, iq=lanes[:, 0] + 1j * lanes[:, 1], hz=meta["hz"],
                 nominal_sample_rate=float(p.rate), rate_num=rate.numerator, rate_den=rate.denominator,
                 profile=profile, bit_depth=p.bit_depth)
