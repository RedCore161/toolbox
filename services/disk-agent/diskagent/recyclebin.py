"""Recycle Bin access: status via the shell API and the BitBucket registry settings."""
from __future__ import annotations

import ctypes
import ntpath
import shutil
from ctypes import wintypes
from dataclasses import dataclass
from typing import Protocol

from diskagent import winapi

_BITBUCKET_KEY = r"Software\Microsoft\Windows\CurrentVersion\Explorer\BitBucket\Volume"
_DEFAULT_CAPACITY_SHARE = 0.05


@dataclass
class BinStatus:
    bytes: int
    count: int
    capacity: int
    nuke_on_delete: bool


class RecycleBinError(Exception):
    """The bin could not be queried; callers must not assume it is empty."""


class RecycleBin(Protocol):
    def status(self, drive: str) -> BinStatus: ...

    def send(self, path: str) -> None: ...

    def empty(self, drive: str) -> None: ...


class _SHQUERYRBINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("i64Size", ctypes.c_int64), ("i64NumItems", ctypes.c_int64)]


_shell32 = ctypes.WinDLL("shell32", use_last_error=True)
_shell32.SHQueryRecycleBinW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(_SHQUERYRBINFO)]
_shell32.SHQueryRecycleBinW.restype = ctypes.c_long


def _root(drive: str) -> str:
    return (ntpath.splitdrive(drive)[0] or drive.rstrip("\\")) + "\\"


def _bin_settings(root: str) -> tuple[int | None, bool]:
    """(MaxCapacity in MB or None, NukeOnDelete) from HKCU; missing key/values -> (None, False)."""
    import winreg
    guid = winapi.volume_guid(root)
    if not guid:
        return None, False
    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, _BITBUCKET_KEY + "\\" + guid)
    except OSError:
        return None, False
    with key:
        def value(name: str):
            try:
                return int(winreg.QueryValueEx(key, name)[0])
            except (OSError, ValueError, TypeError):
                return None
        return value("MaxCapacity"), bool(value("NukeOnDelete") or 0)


class WindowsRecycleBin:
    def status(self, drive: str) -> BinStatus:
        root = _root(drive)
        info = _SHQUERYRBINFO()
        info.cbSize = ctypes.sizeof(_SHQUERYRBINFO)
        used = count = 0
        hr = _shell32.SHQueryRecycleBinW(root, ctypes.byref(info))
        if hr != 0:
            raise RecycleBinError(f"SHQueryRecycleBinW failed for {root} (HRESULT 0x{hr & 0xFFFFFFFF:08X})")
        used, count = max(0, info.i64Size), max(0, info.i64NumItems)
        max_mb, nuke = _bin_settings(root)
        if max_mb is not None and max_mb > 0:
            capacity = max_mb * 1024 ** 2
        else:
            try:
                capacity = int(shutil.disk_usage(root).total * _DEFAULT_CAPACITY_SHARE)
            except OSError:
                capacity = 0
        return BinStatus(bytes=used, count=count, capacity=capacity, nuke_on_delete=nuke)

    def send(self, path: str) -> None:
        raise NotImplementedError("implemented in Task 6")

    def empty(self, drive: str) -> None:
        raise NotImplementedError("implemented in Task 6")
