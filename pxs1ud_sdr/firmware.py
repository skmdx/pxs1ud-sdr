# SPDX-License-Identifier: Apache-2.0 OR MIT
"""Build the RAM overlay and the clock tables used by the ARC receiver."""
from functools import cache, reduce
from hashlib import sha256
from operator import xor
from pathlib import Path
import struct

from . import data_path
from .profiles import BACKUP, BAND3_START, BUS_272, DCCM, FREQ_MAX, FREQ_MIN, LOAN_BACKUP, PROFILES, STATE

DEFAULT_STOCK = Path("/lib/firmware/isdbt_rio.inp")
BASE = 0x40260
TAIL = 0x551a4
LABEL = 0x52d14
STOCK = b"SMS-ISDBT 07.03.09 RIO"
VERSION = b"ISDB-IQ30"
BAND3_LITERALS = (0x40e12, 0x41be6, 0x4b8d0, 0x50d20)
UHF_LNA_LITERALS = (0x4174c, 0x4176e, 0x41c4c, 0x41e62, 0x42034, 0x44506)
# PX-S1UD wires the RF connector only to SMS2270 Pin A10 (UHF LNA), leaving VHF-L/H pins
# A8/A9 unconnected. Patch band selector 0x44dd0 (Bands 0/1/2, < 356 MHz) so the VHF mixer
# receives RF from the UHF LNA (0x852000 bit 19, 0x852040 bit 6) instead of the disconnected
# VHF LNA (0x852040 bits 7, 8), and set 0x852040 bit 1 (0x44dbc) to improve odd-harmonic
# and internal-clock rejection (+2.4..3.8 dB across 3x/5x/360 MHz without C/N loss).
# Keep stock 0x852040[14:9]=0x3f at tune time so stock AGC settles against the full VHF
# signal; --lna 1..4 remains available to attenuate strong coax.
RF_INSTRUCTION_PATCHES = (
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
    # ISDB-T acquisition can run between tuning and DMA admission. Always
    # take its digital correction path (BEQ_S -> B_S to 0x4f0ce). Otherwise
    # a false AFC estimate sets the override at 0xf6d0c0 and 0x4b864 retunes
    # the RF PLL while the reported frequency and lock flag stay unchanged.
    (0x4f0c2, 0xf207, 0xf007),
)
SEL11_ROWS = ((0x52bac, 0x0003006b), (0x52bd0, 0x0004006b))
SEL11_SYSCLK_LITERAL = 0x4dc48
STOCK_SHA256 = "054520642d5d09cb7ab7d08dbd6fd9ba9365de56adf2e7d7d06927f9845ff818"
HOOKS = ((0x40262, 8), (0x425c2, 6), (0x42692, 6), (0x487f2, 8),
         (0x4312c, 4), (0x49156, 4), (0x50250, 4), (0x4367a, 4),
         (0x50d4e, 6), (0x440c4, 4), (0x454ac, 4), (0x4da9c, 8))


def _transfer_macros():
    """Derive the shared dual-slot fast path and private clock row offsets."""
    dual = [p for p in PROFILES.values() if len(p.slot_sizes) == 2]
    assert dual and all(p.words == dual[0].words and p.ring_base == DCCM and
                        p.slot_base == BACKUP and p.ring_banks == 17 and p.decim == 1 for p in dual)
    assert all(p.bus_clock == BUS_272 for p in dual if p != PROFILES["raw19"])

    # Each selector-12 profile contributes a 9-word row for each crystal.
    yield ".macro select_bus_clock base"
    yield "mov r1,\\base"
    offset = 0
    for p in PROFILES.values():
        assert (p.selector == 12) == (p.bus_clock is not None)
        if p.bus_clock is not None:
            assert p.sysclk % 2_000_000 == 0 and not p.pll2_word
            if offset:
                yield f"cmp r16,profiles+64*{p.number}"
                yield f"mov.eq r1,\\base+{offset}"
            offset += 2 * 9 * 4
    yield ".endm"
    yield ".macro emit_profiles label"
    yield f".equ dual_slot_words, {dual[0].words}"


def assembler_profiles():
    """Emit the fixed-width records consumed by the ARC polling loop."""
    lines = [*_transfer_macros(), f".equ dccm, {DCCM}", f".equ backup, {BACKUP}", ".global state",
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
    lines.extend([f".equ profile_count, {len(PROFILES)}", r"\label:"])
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
    lines.append("profile_multipliers:")
    for p in PROFILES.values():
        lines.append(f".byte {p.sysclk // 2_000_000 if p.bus_clock else 0}")
    lines.extend([".balign 4", "profile_pll2:"])
    for p in PROFILES.values():
        if p.pll2_word:
            r, m, post = p.pll2_word & 255, (p.pll2_word >> 8) & 1023, (p.pll2_word >> 18) & 255
            assert r and post and p.sysclk * r * post == 12_000_000 * m
        lines.append(f".long {p.pll2_word}")
    lines.append(".endm")
    return "\n".join(lines) + "\n"


@cache
def overlay_bytes() -> bytes:
    return data_path("isdbt_iq.bin").read_bytes()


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
    for address, expected, patched in RF_INSTRUCTION_PATCHES:
        offset = 12 + address - BASE
        if struct.unpack_from("<H", stock, offset)[0] != expected:
            raise ValueError(f"unexpected stock RF instruction at {address:#x}")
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
    for profile in PROFILES.values():
        clk = profile.bus_clock
        if clk is None:
            continue
        sample_mhz = profile.sysclk // 1_000_000
        for address in (0x52c18, 0x52c3c):  # 12/16 MHz crystal
            row = list(struct.unpack_from("<9I", stock, 12 + address - BASE))
            row[1] = clk.post << 16 | clk.multiplier
            row[2] = 0x02000000 | clk.peripheral
            row[3] = (row[3] & 0xffff0000) | (sample_mhz // 2)
            row[4] = (50 * clk.mhz << 16) | sample_mhz
            row[6] = 0x01000101 | (clk.peripheral << 16)
            tail.extend(struct.pack("<9I", *row))
    if not tail or len(tail) % 4 or TAIL + len(tail) > LOAN_BACKUP:
        raise ValueError("invalid overlay extent")
    image.extend(tail)
    start = 12 + LABEL - BASE
    image[start:start + len(STOCK)] = VERSION.ljust(len(STOCK), b"\0")
    struct.pack_into("<I", image, 4, len(image) - 12)
    image[0] = reduce(xor, image[4:])
    return bytes(image)
