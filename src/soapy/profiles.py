# SPDX-License-Identifier: Apache-2.0 OR MIT
"""Emit the native receiver capabilities for the C++ module."""
from pxs1ud_sdr.profiles import FREQ_MIN, FREQ_MAX, PROFILES
from pxs1ud_sdr.rates import RATIONAL_SOURCES

print(f"constexpr int minHz = {FREQ_MIN}, maxHz = {FREQ_MAX};")
print("constexpr Profile profiles[] = {")
for name, profile in PROFILES.items():
    timing = (f"{{{profile.bank_samples}, {profile.frame_banks(0)}, "
              f"{profile.decim}, {profile.bus_clock_mhz}}}")
    for factor in profile.factors:
        rate = profile.rate / factor
        priority = RATIONAL_SOURCES.index(name) + 1 if factor == 1 and name in RATIONAL_SOURCES else 0
        print(f'    {{"{name}", {factor}, {rate.numerator}.0 / {rate.denominator}, '
              f'{profile.bit_depth}, {priority}, {timing}}},')
print("};")
