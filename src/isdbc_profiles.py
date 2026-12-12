# SPDX-License-Identifier: Apache-2.0 OR MIT
"""Emit the ISDB-C CLI's supported subset of native capture profiles."""
from pxs1ud_sdr.profiles import PROFILES, SIGNED_ROTATED, XOR24_12BIT

formats = {SIGNED_ROTATED: "WIRE_SIGNED_ROTATED", XOR24_12BIT: "WIRE_XOR24_12BIT"}
supported = {name: p for name, p in PROFILES.items() if p.isdbc}
print('#define ISDBC_PROFILE_NAMES "' + "|".join(supported) + '"')
print("static const capture_profile capture_profiles[] = {")
for name, p in supported.items():
    print(f'    {{"{name}", {p.words}, {p.rate.numerator}, {p.rate.denominator}, {formats[p.wire_format]}}},')
print("};")
