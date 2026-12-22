# SPDX-License-Identifier: Apache-2.0 OR MIT
"""SoapySDR RX client via the Meson-built C++ bridge (libpxs1ud_soapy.so)."""
import ctypes
from functools import cache
import json

import numpy as np

from . import lib_path

_ERR_BUF = 512


class SoapyError(RuntimeError):
    """Error reported by SoapySDR."""


@cache
def _lib():
    lib = ctypes.CDLL(str(lib_path("soapy")))
    ptr, cstr, dbl, sz = ctypes.c_void_p, ctypes.c_char_p, ctypes.c_double, ctypes.c_size_t
    i32 = ctypes.c_int

    lib.pxs1ud_soapy_free.argtypes = [ptr]
    lib.pxs1ud_soapy_free.restype = None

    lib.pxs1ud_soapy_enumerate.argtypes = [cstr, cstr, sz]
    lib.pxs1ud_soapy_enumerate.restype = ptr

    lib.pxs1ud_soapy_open.argtypes = [cstr, cstr, sz]
    lib.pxs1ud_soapy_open.restype = ptr

    lib.pxs1ud_soapy_close.argtypes = [ptr]
    lib.pxs1ud_soapy_close.restype = None

    lib.pxs1ud_soapy_info.argtypes = [ptr, cstr, sz]
    lib.pxs1ud_soapy_info.restype = ptr

    lib.pxs1ud_soapy_set_frequency.argtypes = [ptr, dbl, cstr, sz]
    lib.pxs1ud_soapy_set_frequency.restype = i32
    lib.pxs1ud_soapy_get_frequency.argtypes = [ptr]
    lib.pxs1ud_soapy_get_frequency.restype = dbl

    lib.pxs1ud_soapy_set_freq_correction.argtypes = [ptr, dbl, cstr, sz]
    lib.pxs1ud_soapy_set_freq_correction.restype = i32

    lib.pxs1ud_soapy_set_sample_rate.argtypes = [ptr, dbl, cstr, sz]
    lib.pxs1ud_soapy_set_sample_rate.restype = i32
    lib.pxs1ud_soapy_get_sample_rate.argtypes = [ptr]
    lib.pxs1ud_soapy_get_sample_rate.restype = dbl

    lib.pxs1ud_soapy_set_bandwidth.argtypes = [ptr, dbl, cstr, sz]
    lib.pxs1ud_soapy_set_bandwidth.restype = i32
    lib.pxs1ud_soapy_get_bandwidth.argtypes = [ptr]
    lib.pxs1ud_soapy_get_bandwidth.restype = dbl

    lib.pxs1ud_soapy_set_gain_mode.argtypes = [ptr, i32, cstr, sz]
    lib.pxs1ud_soapy_set_gain_mode.restype = i32
    lib.pxs1ud_soapy_set_gain.argtypes = [ptr, cstr, dbl, cstr, sz]
    lib.pxs1ud_soapy_set_gain.restype = i32

    lib.pxs1ud_soapy_set_dc_offset_mode.argtypes = [ptr, i32, cstr, sz]
    lib.pxs1ud_soapy_set_dc_offset_mode.restype = i32
    lib.pxs1ud_soapy_set_iq_balance_mode.argtypes = [ptr, i32, cstr, sz]
    lib.pxs1ud_soapy_set_iq_balance_mode.restype = i32
    lib.pxs1ud_soapy_write_setting.argtypes = [ptr, cstr, cstr, cstr, sz]
    lib.pxs1ud_soapy_write_setting.restype = i32

    lib.pxs1ud_soapy_start_stream.argtypes = [ptr, cstr, cstr, sz]
    lib.pxs1ud_soapy_start_stream.restype = i32
    lib.pxs1ud_soapy_stop_stream.argtypes = [ptr, cstr, sz]
    lib.pxs1ud_soapy_stop_stream.restype = i32
    lib.pxs1ud_soapy_mtu.argtypes = [ptr]
    lib.pxs1ud_soapy_mtu.restype = sz
    lib.pxs1ud_soapy_read_cf32.argtypes = [ptr, ptr, sz, ctypes.c_long, ctypes.POINTER(i32), cstr, sz]
    lib.pxs1ud_soapy_read_cf32.restype = i32
    return lib


def available() -> bool:
    try:
        _lib()
        return True
    except (FileNotFoundError, OSError):
        return False


def parse_kwargs(spec: str) -> dict[str, str]:
    """Parse a SoapySDR markup string ('k1=v1,k2=v2') into a dict."""
    out: dict[str, str] = {}
    for raw in spec.split(","):
        part = raw.strip()
        if not part:
            continue
        if "=" not in part:
            raise ValueError(f"invalid SoapySDR argument (expected key=value): {part!r}")
        k, v = part.split("=", 1)
        k, v = k.strip(), v.strip()
        if not k:
            raise ValueError(f"empty SoapySDR argument key in {spec!r}")
        out[k] = v
    return out


def format_kwargs(args: dict[str, str]) -> str:
    return ",".join(f"{k}={v}" for k, v in args.items())


def _take_json(lib, ptr, err):
    if not ptr:
        raise SoapyError(err.value.decode("utf-8", "replace") or "SoapySDR call failed")
    try:
        return json.loads(ctypes.string_at(ptr).decode("utf-8"))
    finally:
        lib.pxs1ud_soapy_free(ptr)


def enumerate_devices(args: str = "") -> list[dict[str, str]]:
    lib = _lib()
    err = ctypes.create_string_buffer(_ERR_BUF)
    ptr = lib.pxs1ud_soapy_enumerate(args.encode("utf-8"), err, _ERR_BUF)
    return _take_json(lib, ptr, err)


class SoapyDevice:
    """Managed RX-only SoapySDR device handle with CF32 streaming."""

    def __init__(self, args: str = ""):
        self._lib = _lib()
        err = ctypes.create_string_buffer(_ERR_BUF)
        handle = self._lib.pxs1ud_soapy_open(args.encode("utf-8"), err, _ERR_BUF)
        if not handle:
            raise SoapyError(err.value.decode("utf-8", "replace") or "failed to open SoapySDR device")
        self._h = handle

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        if self._h:
            self._lib.pxs1ud_soapy_close(self._h)
            self._h = None

    def _check(self, rc: int, err):
        if rc != 0:
            raise SoapyError(err.value.decode("utf-8", "replace") or "SoapySDR call failed")

    def info(self) -> dict:
        err = ctypes.create_string_buffer(_ERR_BUF)
        ptr = self._lib.pxs1ud_soapy_info(self._h, err, _ERR_BUF)
        return _take_json(self._lib, ptr, err)

    def set_frequency(self, hz: float):
        err = ctypes.create_string_buffer(_ERR_BUF)
        self._check(self._lib.pxs1ud_soapy_set_frequency(self._h, float(hz), err, _ERR_BUF), err)

    def get_frequency(self) -> float:
        return float(self._lib.pxs1ud_soapy_get_frequency(self._h))

    def set_freq_correction(self, ppm: float):
        err = ctypes.create_string_buffer(_ERR_BUF)
        self._check(self._lib.pxs1ud_soapy_set_freq_correction(self._h, float(ppm), err, _ERR_BUF), err)

    def set_sample_rate(self, rate: float):
        err = ctypes.create_string_buffer(_ERR_BUF)
        self._check(self._lib.pxs1ud_soapy_set_sample_rate(self._h, float(rate), err, _ERR_BUF), err)

    def get_sample_rate(self) -> float:
        return float(self._lib.pxs1ud_soapy_get_sample_rate(self._h))

    def set_bandwidth(self, bw: float):
        err = ctypes.create_string_buffer(_ERR_BUF)
        self._check(self._lib.pxs1ud_soapy_set_bandwidth(self._h, float(bw), err, _ERR_BUF), err)

    def get_bandwidth(self) -> float:
        return float(self._lib.pxs1ud_soapy_get_bandwidth(self._h))

    def set_gain_mode(self, automatic: bool):
        err = ctypes.create_string_buffer(_ERR_BUF)
        self._check(self._lib.pxs1ud_soapy_set_gain_mode(self._h, int(bool(automatic)), err, _ERR_BUF), err)

    def set_gain(self, value: float, name: str | None = None):
        err = ctypes.create_string_buffer(_ERR_BUF)
        cname = name.encode("utf-8") if name else None
        self._check(self._lib.pxs1ud_soapy_set_gain(self._h, cname, float(value), err, _ERR_BUF), err)

    def set_dc_offset_mode(self, enable: bool):
        err = ctypes.create_string_buffer(_ERR_BUF)
        self._check(self._lib.pxs1ud_soapy_set_dc_offset_mode(self._h, int(bool(enable)), err, _ERR_BUF), err)

    def set_iq_balance_mode(self, enable: bool):
        err = ctypes.create_string_buffer(_ERR_BUF)
        self._check(self._lib.pxs1ud_soapy_set_iq_balance_mode(self._h, int(bool(enable)), err, _ERR_BUF), err)

    def write_setting(self, key: str, value: str):
        err = ctypes.create_string_buffer(_ERR_BUF)
        self._check(
            self._lib.pxs1ud_soapy_write_setting(
                self._h, key.encode("utf-8"), str(value).encode("utf-8"), err, _ERR_BUF
            ),
            err,
        )

    def start_stream(self, stream_args: str = ""):
        err = ctypes.create_string_buffer(_ERR_BUF)
        self._check(self._lib.pxs1ud_soapy_start_stream(self._h, stream_args.encode("utf-8"), err, _ERR_BUF), err)

    def stop_stream(self):
        err = ctypes.create_string_buffer(_ERR_BUF)
        self._check(self._lib.pxs1ud_soapy_stop_stream(self._h, err, _ERR_BUF), err)

    def mtu(self) -> int:
        return int(self._lib.pxs1ud_soapy_mtu(self._h))

    def read_cf32(self, buf: np.ndarray, timeout_us: int = 50_000) -> tuple[int, bool]:
        if buf.dtype != np.complex64 or not buf.flags.c_contiguous or not buf.flags.writeable:
            raise ValueError("read_cf32 requires a writable contiguous complex64 array")
        flags = ctypes.c_int(0)
        err = ctypes.create_string_buffer(_ERR_BUF)
        rc = self._lib.pxs1ud_soapy_read_cf32(
            self._h, buf.ctypes.data, buf.size, timeout_us, ctypes.byref(flags), err, _ERR_BUF
        )
        if rc == -2:
            return 0, True
        if rc < 0:
            raise SoapyError(err.value.decode("utf-8", "replace") or "readStream failed")
        return int(rc), False
