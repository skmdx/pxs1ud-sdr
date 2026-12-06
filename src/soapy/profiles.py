# SPDX-License-Identifier: Apache-2.0 OR MIT
"""Emit the native receiver capabilities for the C++ module."""
from pxs1ud_sdr.iq import FREQ_MIN, FREQ_MAX, PROFILES

print(f"constexpr int minHz = {FREQ_MIN}, maxHz = {FREQ_MAX};")
print("constexpr Profile profiles[] = {")
for name, profile in PROFILES.items():
    for decim in (profile.decim,) if profile.decim else range(1, 5):
        rate = profile.rate(decim)
        print(f'    {{"{name}", {decim}, {rate.numerator}.0 / {rate.denominator}, {profile.bit_depth}}},')
print("};")
