"""Recycle Bin access: status via the shell API and the BitBucket registry settings."""
from __future__ import annotations

import ctypes
import ntpath
import shutil
from ctypes import wintypes
from dataclasses import dataclass
from typing import Protocol

from send2trash import send2trash

from diskagent import winapi

_BITBUCKET_KEY = r"Software\Microsoft\Windows\CurrentVersion\Explorer\BitBucket\Volume"
_POLICY_KEY = r"Software\Microsoft\Windows\CurrentVersion\Policies\Explorer"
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
_shell32.SHEmptyRecycleBinW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.DWORD]
_shell32.SHEmptyRecycleBinW.restype = ctypes.c_long
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
_kernel32.GetDriveTypeW.restype = wintypes.UINT

_SHERB_QUIET = 0x7  # NOCONFIRMATION | NOPROGRESSUI | NOSOUND
_E_UNEXPECTED = 0x8000FFFF  # what SHEmptyRecycleBinW returns for an already empty bin
_DRIVE_FIXED = 3


def _root(drive: str) -> str:
    return (ntpath.splitdrive(drive)[0] or drive.rstrip("\\")) + "\\"


def _require_fixed_drive(root: str) -> None:
    """Only local fixed drives have a Recycle Bin; network and removable drives delete permanently."""
    if _kernel32.GetDriveTypeW(root) != _DRIVE_FIXED:
        raise RecycleBinError(f"{root} has no Recycle Bin (not a local fixed drive)")


def _reg_dword(hive: int, subkey: str, name: str) -> int | None:
    """A registry value as an int, or None if the key or value is missing or not a number."""
    import winreg
    try:
        with winreg.OpenKey(hive, subkey) as key:
            return int(winreg.QueryValueEx(key, name)[0])
    except (OSError, ValueError, TypeError):
        return None


def _bin_settings(root: str) -> tuple[int | None, bool]:
    """(MaxCapacity in MB or None, NukeOnDelete) from HKCU; missing key/values -> (None, False)."""
    import winreg
    guid = winapi.volume_guid(root)
    if not guid:
        return None, False
    key = _BITBUCKET_KEY + "\\" + guid
    return (_reg_dword(winreg.HKEY_CURRENT_USER, key, "MaxCapacity"),
            bool(_reg_dword(winreg.HKEY_CURRENT_USER, key, "NukeOnDelete") or 0))


def _policy_no_recycle() -> bool:
    """Group policy "Do not move deleted files to the Recycle Bin" (user or machine): deletes immediately."""
    import winreg
    return any(_reg_dword(hive, _POLICY_KEY, "NoRecycleFiles") == 1
               for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE))


class WindowsRecycleBin:
    def status(self, drive: str) -> BinStatus:
        root = _root(drive)
        _require_fixed_drive(root)
        info = _SHQUERYRBINFO()
        info.cbSize = ctypes.sizeof(_SHQUERYRBINFO)
        used = count = 0
        hr = _shell32.SHQueryRecycleBinW(root, ctypes.byref(info))
        if hr != 0:
            raise RecycleBinError(f"SHQueryRecycleBinW failed for {root} (HRESULT 0x{hr & 0xFFFFFFFF:08X})")
        used, count = max(0, info.i64Size), max(0, info.i64NumItems)
        max_mb, nuke = _bin_settings(root)
        nuke = nuke or _policy_no_recycle()
        if max_mb is not None and max_mb > 0:
            capacity = max_mb * 1024 ** 2
        else:
            try:
                capacity = int(shutil.disk_usage(root).total * _DEFAULT_CAPACITY_SHARE)
            except OSError:
                capacity = 0
        return BinStatus(bytes=used, count=count, capacity=capacity, nuke_on_delete=nuke)

    def send(self, path: str) -> None:
        _require_fixed_drive(_root(path))  # elsewhere Windows deletes permanently instead
        send2trash(path)

    def empty(self, drive: str) -> None:
        root = _root(drive)
        hr = _shell32.SHEmptyRecycleBinW(None, root, _SHERB_QUIET)
        if hr != 0 and not (hr & 0xFFFFFFFF == _E_UNEXPECTED and self.status(root).count == 0):
            raise RecycleBinError(f"SHEmptyRecycleBinW failed for {root} (HRESULT 0x{hr & 0xFFFFFFFF:08X})")
