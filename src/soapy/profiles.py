# SPDX-License-Identifier: Apache-2.0 OR MIT
"""Emit the native receiver capabilities for the C++ module."""
from pxs1ud_sdr.iq import FREQ_MIN, FREQ_MAX, PROFILES
from pxs1ud_sdr.wire import RATES, RATIONAL_SOURCES

print(f"constexpr int minHz = {FREQ_MIN}, maxHz = {FREQ_MAX};")
print("constexpr Profile profiles[] = {")
for name, profile in PROFILES.items():
    source = "raw12" if name == "full12" else name
    factors = [factor for p, factor in RATES.values() if p == source]
    for factor in factors:
        rate = profile.rate / factor
        priority = RATIONAL_SOURCES.index(name) + 1 if factor == 1 and name in RATIONAL_SOURCES else 0
        print(f'    {{"{name}", {factor}, {rate.numerator}.0 / {rate.denominator}, {profile.bit_depth}, {priority}}},')
print("};")
