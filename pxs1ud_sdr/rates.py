# SPDX-License-Identifier: Apache-2.0 OR MIT
"""Resolve output rates independently of the native I/Q transport."""
from fractions import Fraction

from . import iq
from .profiles import PROFILES

RATIONAL_SOURCES = ("full2p4", "fir4")
# Tie-breaking order for integer rtl_tcp requests. The two 12 MS/s
# formats share one rate; rtl_tcp always emits unsigned 8-bit samples.
RTL_SOURCES = ("full2p4", "full1p05", "fir4", "full13", *(
    name for name, p in PROFILES.items() if p.wire_format == iq.SIGNED_ROTATED
))
RATES = {
    round(PROFILES[name].rate / factor): (name, factor)
    for name in RTL_SOURCES
    for factor in PROFILES[name].factors
}


def tuned_ratio(rate, native):
    """Test an exact output rate against the actual input clock and FIR limits."""
    ratio = iq.resampling_ratio(rate * native.denominator, native.numerator)
    return Fraction(*ratio) if ratio is not None else None


def resampling_source(rate, sources):
    """First source that can deliver the requested output exactly."""
    for name in sources:
        native = PROFILES[name].rate
        if 0 < rate <= native:
            ratio = tuned_ratio(rate, native)
            if ratio is not None:
                return name, ratio
    return None


def resolve_rate(rate):
    """Resolve an rtl_tcp rate to (effective Hz, profile, up, down)."""
    if rate not in RATES:
        source = resampling_source(rate, RATIONAL_SOURCES)
        if source is not None:
            name, ratio = source
            return rate, name, ratio.numerator, ratio.denominator
        rate = min(RATES, key=lambda r: abs(r - rate))
    name, down = RATES[rate]
    return rate, name, 1, down
