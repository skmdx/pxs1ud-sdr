# SPDX-License-Identifier: Apache-2.0 OR MIT
"""Emit the native receiver capabilities for the C++ module."""
from pxs1ud_sdr.iq import FREQ_MIN, FREQ_MAX, PROFILES
from pxs1ud_sdr.wire import RATES

print(f"constexpr int minHz = {FREQ_MIN}, maxHz = {FREQ_MAX};")
print("constexpr Profile profiles[] = {")
# Equal rates keep the first match. Prefer direct 2.4 Msps and leave stride last.
priority = {"full2p4": -1, "stride": 1}
for name in sorted(PROFILES, key=lambda name: priority.get(name, 0)):
    profile = PROFILES[name]
    source = "raw12" if name == "full12" else name
    factors = [factor for p, factor in RATES.values() if p == source] or [1]
    for decim in (profile.decim,) if profile.decim else range(1, 5):
        for factor in factors:
            rate = profile.rate(decim) / factor
            print(f'    {{"{name}", {decim}, {factor}, {rate.numerator}.0 / {rate.denominator}, {profile.bit_depth}}},')
print("};")
