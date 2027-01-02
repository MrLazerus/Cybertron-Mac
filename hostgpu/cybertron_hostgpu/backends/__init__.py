"""The backends, by the names of ``hostgpu.BACKENDS``."""
from __future__ import annotations

import importlib

from .base import Backend, Places
from .none import NoBackend

# A module is imported only when its backend is asked for, so that a broken one cannot stop "off" or the log.
_MODULES = {"mac-mlx": ("mac_mlx", "MacMlxBackend"), "windows-cuda-wsl": ("windows_cuda_wsl", "WindowsCudaBackend")}


def load(name: str, places: Places) -> Backend:
    """The backend ``name``, or the one that can do nothing when this version does not have it."""
    if name not in _MODULES:
        return NoBackend(places)
    module, cls = _MODULES[name]
    try:
        return getattr(importlib.import_module("." + module, __name__), cls)(places)
    except ModuleNotFoundError as error:
        if error.name != "%s.%s" % (__name__, module):
            raise
        return NoBackend(places)
