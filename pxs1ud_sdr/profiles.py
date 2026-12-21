# SPDX-License-Identifier: Apache-2.0 OR MIT
"""Native receiver profiles in firmware ID order. Rates are exact fractions."""
from dataclasses import dataclass
from fractions import Fraction

FREQ_MIN, FREQ_MAX = 32_050_000, 1_255_500_000
BAND3_START = 356_000_000
DCCM = 0xf68704
BACKUP = 0xe51000
LOAN_BACKUP = 0x58000
TX_BASE = BACKUP + 8192
STATE = 0xe6be00


@dataclass(frozen=True)
class BusClock:
    mhz: int
    post: int
    multiplier: int
    peripheral: int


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
    bus_clock: BusClock | None = None
    factors: tuple[int, ...] = (1,)
    scan_half_hz: int = 0
    isdbc: bool = False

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
    def bus_clock_mhz(self):
        return self.bus_clock.mhz if self.bus_clock else 193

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
DUAL_SLOTS = (107 * 512,) * 2
BUS_272 = BusClock(272, 3, 204, 255)
PROFILES = {
    "fir4": Profile(0, 8, 180_000_000, 4080, 3, BACKUP, (0x4100,) * 3, 2,
                    factors=(1, 2, 3, 4, 6), scan_half_hz=2_000_000),
    "raw12": Profile(1, 8, 180_000_000, 204, 10, DCCM, RAW_SLOTS, 1,
                     scan_half_hz=4_000_000, isdbc=True),
    "raw14": Profile(2, 11, 222_000_000, 156, 13, DCCM, RAW_SLOTS, 1,
                     scan_half_hz=5_000_000, isdbc=True),
    "full12": Profile(3, 8, 180_000_000, 340, 6, DCCM, RAW_SLOTS, 1, 3, isdbc=True),
    "raw16": Profile(4, 12, 244_000_000, 156, 13, DCCM, RAW_SLOTS, 1,
                     bus_clock=BusClock(212, 4, 212, 212), scan_half_hz=5_000_000, isdbc=True),
    "raw19": Profile(5, 12, 292_000_000, 120, 17, DCCM, DUAL_SLOTS, 1,
                     timer_floor=990_000, slot_base=BACKUP, bus_clock=BusClock(255, 4, 255, 255),
                     scan_half_hz=5_000_000, isdbc=True),
    "full2p4": Profile(6, 8, 36_000_000, 340, 6, DCCM, RAW_SLOTS, 1, 3,
                       pll2_word=0x20304802, factors=(1, 2, 3, 4, 5, 6, 8, 10)),
    "full1p05": Profile(7, 8, 15_750_000, 340, 6, DCCM, RAW_SLOTS, 1, 3,
                        pll2_word=0x20603f02, factors=(1, 2, 3, 4, 5, 6, 7, 8, 10)),
    "raw20": Profile(8, 12, 300_000_000, 120, 17, DCCM, DUAL_SLOTS, 1,
                     timer_floor=990_000, slot_base=BACKUP, bus_clock=BUS_272,
                     scan_half_hz=5_000_000, isdbc=True),
    "full13": Profile(9, 12, 204_000_000, 120, 17, DCCM, DUAL_SLOTS, 1, 3,
                      timer_floor=990_000, slot_base=BACKUP, bus_clock=BUS_272, isdbc=True),
}

SCAN_PROFILES = tuple(name for name, profile in PROFILES.items() if profile.scan_half_hz)
