# SPDX-License-Identifier: Apache-2.0 OR MIT
"""Emit the native receiver capabilities for the C++ module."""
from pxs1ud_sdr.iq import FREQ_MIN, FREQ_MAX, PROFILES
from pxs1ud_sdr.wire import RATES

print(f"constexpr int minHz = {FREQ_MIN}, maxHz = {FREQ_MAX};")
print("constexpr Profile profiles[] = {")
# Equal rates keep the first match. Prefer direct 2.4 Msps over 12->2.4 FIR.
for name in sorted(PROFILES, key=lambda name: name != "full2p4"):
    profile = PROFILES[name]
    source = "raw12" if name == "full12" else name
    factors = [factor for p, factor in RATES.values() if p == source] or [1]
    for factor in factors:
        rate = profile.rate(profile.decim) / factor
        print(f'    {{"{name}", {profile.decim}, {factor}, {rate.numerator}.0 / {rate.denominator}, {profile.bit_depth}}},')
print("};")
