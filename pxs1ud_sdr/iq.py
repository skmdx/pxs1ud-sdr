# SPDX-License-Identifier: Apache-2.0 OR MIT
"""I/Q converters, receiver settings and capture archive decoder."""
import ctypes
from fractions import Fraction
from functools import cache
import json
import math

from . import lib_path
from .firmware import BASE, DEFAULT_STOCK, VERSION, assembler_profiles, build, overlay_bytes
from .profiles import (
    BAND3_START, DCCM, FREQ_MAX, FREQ_MIN, MAX_FACTOR, OFFSET_PAIRED,
    PROFILES, SIGNED_ROTATED, STATE, XOR24_12BIT,
)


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
        lib.iq_spur_size.argtypes = []
        lib.iq_spur_size.restype = size
        lib.iq_spur_init.argtypes = [ptr, ctypes.c_double, ctypes.c_double, ctypes.c_uint,
                                    ctypes.c_uint, ctypes.c_uint, ctypes.c_double]
        lib.iq_spur_init.restype = ctypes.c_int
        lib.iq_spur_apply.argtypes = [ptr, ptr, size, ctypes.c_int]
        lib.iq_spur_apply.restype = None
        lib.iq_dc_size.argtypes = []
        lib.iq_dc_size.restype = size
        lib.iq_dc_init.argtypes = [ptr, ctypes.c_double]
        lib.iq_dc_remove.argtypes = [ptr, ptr, size, ctypes.c_int]
        lib.iq_dc_float.argtypes = [ptr, ptr, ptr, size]
        lib.iq_dc_init.restype = lib.iq_dc_remove.restype = lib.iq_dc_float.restype = None
        lib.iq_channel_size.argtypes = []
        lib.iq_channel_size.restype = size
        lib.iq_channel_init.argtypes = [ptr, ctypes.c_uint]
        lib.iq_channel_tune.argtypes = [ptr, ctypes.c_double, ctypes.c_double, ctypes.c_int]
        lib.iq_channel_tune.restype = None
        lib.iq_channel_process.argtypes = [ptr, ptr, ptr, size]
        lib.iq_channel_process.restype = size
        lib.iq_wfm_size.argtypes = []
        lib.iq_wfm_size.restype = size
        lib.iq_wfm_init.argtypes = [ptr, ptr, ptr, ptr, size, ctypes.c_double, ctypes.c_uint, ctypes.c_float]
        lib.iq_wfm_init.restype = None
        lib.iq_wfm_process.argtypes = [ptr, ptr, ptr, size, ctypes.POINTER(ctypes.c_double)]
        lib.iq_wfm_process.restype = size
        lib.iq_balance_size.argtypes = []
        lib.iq_balance_size.restype = size
        lib.iq_balance_init.argtypes = [ptr, ctypes.c_double]
        lib.iq_balance_float.argtypes = [ptr, ptr, ptr, size]
        lib.iq_balance_init.restype = lib.iq_balance_float.restype = None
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
        lib.iq_correct_to_u8_decim.argtypes = [ptr, ptr, ptr, ptr, ptr, ptr, size, ctypes.c_int]
        lib.iq_correct_to_u8_decim.restype = size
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


class SpurFilter:
    """Suppress bank and verified clock tones on one continuous native stream."""

    def __init__(self, profile, rate, tuned_hz):
        self.lib = native("qam")
        self.state = ctypes.create_string_buffer(self.lib.iq_spur_size())
        if self.lib.iq_spur_init(self.state, float(rate), tuned_hz, profile.bank_samples,
                                 profile.frame_banks(0), profile.decim, profile.bus_clock_mhz * 1e6):
            raise ValueError("invalid native spur filter parameters")

    def apply(self, lanes, samples, wide):
        """Filter unpacked lanes in place. Reserve four bytes per sample even for s8."""
        if ctypes.sizeof(lanes) < samples * 4 or samples < 0:
            raise ValueError("invalid spur filter buffer size")
        self.lib.iq_spur_apply(self.state, lanes, samples, wide)


class DCBlocker:
    """Track the receiver offset across frames of one uninterrupted stream."""

    def __init__(self, rate):
        self.lib = native("qam")
        self.state = ctypes.create_string_buffer(self.lib.iq_dc_size())
        self.lib.iq_dc_init(self.state, float(rate))

    def complex_float(self, samples):
        import numpy as np
        src = np.ascontiguousarray(samples, dtype=np.complex64)
        out = np.empty_like(src)
        self.lib.iq_dc_float(self.state, src.ctypes.data, out.ctypes.data, src.size)
        return out


class Channelizer:
    """Track receiver DC before mixing, and decimate across input boundaries."""

    def __init__(self, rate, factor, offset, dc_remove):
        self.lib = native("qam")
        self.state = ctypes.create_string_buffer(self.lib.iq_channel_size())
        if not 1 <= factor <= ctypes.c_uint(-1).value or self.lib.iq_channel_init(self.state, factor):
            raise ValueError(f"unsupported channel factor {factor}")
        self.rate, self.factor = rate, factor
        self.tune(offset, dc_remove, reset_dc=True)

    def tune(self, offset, dc_remove, *, reset_dc):
        self.lib.iq_channel_tune(self.state, -math.tau * offset / self.rate,
                                 self.rate if dc_remove else 0, reset_dc)

    def process(self, samples):
        import numpy as np
        src = np.ascontiguousarray(samples, dtype=np.complex64)
        out = np.empty((src.size + self.factor - 1) // self.factor, np.complex64)
        n = self.lib.iq_channel_process(self.state, src.ctypes.data, out.ctypes.data, src.size)
        return out[:n]


class WFM:
    """Mono WFM discriminator and audio filters at the channelizer rate."""

    def __init__(self, channel, audio, deemph, step, decim, scale):
        import numpy as np
        self.lib = native("qam")
        self.state = ctypes.create_string_buffer(self.lib.iq_wfm_size())
        self.step = decim or step
        taps = [np.ascontiguousarray(h, dtype=np.float32) for h in (channel, audio, deemph)]
        if not (taps[0].size == taps[1].size == 49 and 1 <= taps[2].size <= 49 and step > 0):
            raise ValueError("invalid WFM filters or rate")
        self.lib.iq_wfm_init(self.state, *(h.ctypes.data for h in taps), taps[2].size, step, decim, scale)

    def process(self, samples):
        import numpy as np
        src = np.ascontiguousarray(samples, dtype=np.complex64)
        out = np.empty(math.ceil(src.size / self.step) + 1, np.float32)
        power = ctypes.c_double()
        n = self.lib.iq_wfm_process(self.state, src.ctypes.data, out.ctypes.data, src.size, ctypes.byref(power))
        return out[:n], power.value


class IQBalancer:
    """Adapt the image correction to one stream at its post-FIR sample rate."""

    def __init__(self, rate):
        self.lib = native("qam")
        self.state = ctypes.create_string_buffer(self.lib.iq_balance_size())
        self.lib.iq_balance_init(self.state, float(rate))

    def complex_float(self, samples, *, inplace=False):
        import numpy as np
        src = np.ascontiguousarray(samples, dtype=np.complex64)
        if inplace and (src is not samples or not src.flags.writeable):
            raise ValueError("in-place balance needs a writable contiguous complex64 array")
        out = src if inplace else np.empty_like(src)
        self.lib.iq_balance_float(self.state, src.ctypes.data, out.ctypes.data, src.size)
        return out


class IQDecimator:
    """One stream of signed I/Q, with shared FIR history and output phase."""

    def __init__(self, factor=1, *, up=1):
        self.lib = native("qam")
        self.state = ctypes.create_string_buffer(self.lib.iq_decimator_size())
        if (not 1 <= up <= factor <= ctypes.c_uint(-1).value
                or self.lib.iq_decimator_init_rational(self.state, up, factor)):
            raise ValueError(f"unsupported resampling ratio {up}/{factor}")
        self.up, self.factor = up, factor
        self._lanes = self._floats = None

    def _capacity(self, samples):
        return (samples * self.up + self.factor - 1) // self.factor

    def cu8_converter(self, profile, *, dc=None, balance=None, spur=None):
        """Convert one wire frame. The returned view is valid until the next conversion."""
        fmt = profile.wire_format
        wide = fmt == XOR24_12BIT
        capacity = max(profile.slot_sizes) // profile.sample_bytes
        lanes = ctypes.create_string_buffer(capacity * (4 if wide or spur else 2))
        lane = ctypes.c_int16 if balance else ctypes.c_uint8
        out = (lane * (2 * self._capacity(capacity)))()
        dc_state = dc.state if dc else None
        balance_state = balance.state if balance else None
        spur_state = spur.state if spur else None
        view = memoryview(out).cast("B")

        def convert(data):
            samples = _wire_samples(len(data), fmt)
            if samples > capacity:
                raise ValueError("wire frame exceeds profile slot size")
            _unpack_into(data, fmt, lanes)
            n = self.lib.iq_correct_to_u8_decim(
                self.state, dc_state, balance_state, spur_state, lanes, out, samples, wide)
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

    def _convert_float(self, wire, fmt, spur):
        samples = _wire_samples(len(wire), fmt)
        wide = fmt == XOR24_12BIT
        size = samples * (4 if wide or spur else 2)
        if self._lanes is None or len(self._lanes) < size:
            self._lanes = ctypes.create_string_buffer(size)
        capacity = 8 * self._capacity(samples)
        if self._floats is None or len(self._floats) < capacity:
            self._floats = ctypes.create_string_buffer(capacity)
        _unpack_into(wire, fmt, self._lanes)
        if spur:
            spur.apply(self._lanes, samples, wide)
            wide = True
        n = self.lib.iq_to_float_decim(self.state, self._lanes, self._floats, samples, wide)
        return self._floats, n

    def complex_float_array(self, wire, fmt, *, spur=None):
        """Writable complex64 view valid until the next conversion on this stream."""
        import numpy as np
        buf, n = self._convert_float(wire, fmt, spur)
        return np.frombuffer(buf, np.complex64, count=n // 8)

    def complex_float(self, wire, fmt, *, spur=None) -> bytes:
        buf, n = self._convert_float(wire, fmt, spur)
        return memoryview(buf).cast("B")[:n].tobytes()


def qualification_length(rate):
    from math import ceil
    return ceil(3 * 16384 * rate / 5274000) + 99


def qam_offset(data, rate, lane_bytes=1):
    return native("qam").qam_offset(data, len(data)//(2*lane_bytes), rate.numerator, rate.denominator, lane_bytes)


def recording_metadata(directory):
    meta = json.loads((directory / "capture.json").read_text())
    if (meta["version"] not in ("ISDB-IQ23", "ISDB-IQ24", "ISDB-IQ25", "ISDB-IQ26", "ISDB-IQ27", "ISDB-IQ28",
                                "ISDB-IQ29", VERSION.decode()) or
            meta["status"] != "ok" or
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
