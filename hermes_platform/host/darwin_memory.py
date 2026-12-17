"""Live macOS memory readings. Never fork a helper under memory pressure."""

from __future__ import annotations

import ctypes
from dataclasses import dataclass


@dataclass(frozen=True)
class DarwinMemory:
    swap_used_bytes: int
    free_pct: int
    pressure_level: int


class _XswUsage(ctypes.Structure):
    _fields_ = [
        ("total", ctypes.c_uint64),
        ("available", ctypes.c_uint64),
        ("used", ctypes.c_uint64),
        ("page_size", ctypes.c_uint32),
        ("encrypted", ctypes.c_int),
    ]


def read_darwin_memory() -> DarwinMemory | None:
    """Read one uncached sample, rejecting failed or short sysctl reads."""
    swap = _XswUsage()
    free = ctypes.c_int()
    level = ctypes.c_int()
    try:
        read = ctypes.CDLL(None).sysctlbyname
        read.argtypes = [ctypes.c_char_p, ctypes.c_void_p,
                         ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p,
                         ctypes.c_size_t]
        read.restype = ctypes.c_int
        for key, value in (
            (b"vm.swapusage", swap),
            (b"kern.memorystatus_level", free),
            (b"kern.memorystatus_vm_pressure_level", level),
        ):
            size = ctypes.c_size_t(ctypes.sizeof(value))
            rc = read(key, ctypes.byref(value), ctypes.byref(size), None, 0)
            if rc != 0 or size.value != ctypes.sizeof(value):
                return None
    except (AttributeError, OSError):
        return None
    if swap.used > swap.total or not 0 <= free.value <= 100:
        return None
    return DarwinMemory(swap.used, free.value, level.value)
