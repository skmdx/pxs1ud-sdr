# SPDX-License-Identifier: Apache-2.0 OR MIT
"""Runtime discovery for built PX-S1UD native libraries and static assets."""
import os
from pathlib import Path


def _resolve_dirs() -> tuple[Path, Path]:
    env_lib = os.environ.get("PXS1UD_SDR_LIBDIR")
    env_data = os.environ.get("PXS1UD_SDR_DATADIR")
    if env_lib and env_data:
        return Path(env_lib), Path(env_data)
    pkg_dir = Path(__file__).resolve().parent
    try:
        from . import _layout  # type: ignore[attr-defined]
    except ImportError as exc:
        raise RuntimeError(
            "pxs1ud-sdr artifacts are not configured; build with 'meson setup build && meson compile -C build' "
            "and invoke the built commands or 'meson devenv -C build'"
        ) from exc
    return (pkg_dir / _layout.REL_LIBDIR).resolve(), (pkg_dir / _layout.REL_DATADIR).resolve()


def lib_path(component: str) -> Path:
    libdir, _ = _resolve_dirs()
    path = libdir / f"libpxs1ud_{component}.so"
    if not path.is_file():
        raise FileNotFoundError(f"missing built native library: {path}")
    return path


def data_path(*parts: str) -> Path:
    _, datadir = _resolve_dirs()
    path = datadir.joinpath(*parts)
    if not path.exists():
        raise FileNotFoundError(f"missing built resource: {path}")
    return path
