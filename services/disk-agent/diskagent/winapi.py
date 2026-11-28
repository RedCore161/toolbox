"""Thin Windows API helpers (ctypes / winreg). None of them raise on non-error edge cases."""
import ctypes
import ntpath
import re
import struct
from ctypes import wintypes
from dataclasses import dataclass

from diskagent import paths

_ERROR_SHARING_VIOLATION = 32
_GENERIC_READ = 0x80000000
_OPEN_EXISTING = 3
_INVALID_HANDLE = ctypes.c_void_p(-1).value

_FS_KEY = r"SYSTEM\CurrentControlSet\Control\FileSystem"
_FS_VALUE = "NtfsDisableLastAccessUpdate"

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                  ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                                  ctypes.c_void_p]
_kernel32.CreateFileW.restype = ctypes.c_void_p
_kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
_kernel32.CloseHandle.restype = wintypes.BOOL
_kernel32.GetVolumeNameForVolumeMountPointW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR,
                                                        wintypes.DWORD]
_kernel32.GetVolumeNameForVolumeMountPointW.restype = wintypes.BOOL


def is_locked(path: str) -> bool:
    """True if another process holds the file open without sharing (sharing violation)."""
    handle = _kernel32.CreateFileW(paths.extended(path), _GENERIC_READ, 0, None,
                                   _OPEN_EXISTING, 0, None)
    if handle is None or handle == _INVALID_HANDLE:
        return ctypes.get_last_error() == _ERROR_SHARING_VIOLATION
    _kernel32.CloseHandle(handle)
    return False


def last_access_enabled() -> bool:
    """True if NTFS updates last-access times. A missing value (or any read error) -> False."""
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _FS_KEY) as k:
            value, _ = winreg.QueryValueEx(k, _FS_VALUE)
    except OSError:
        return False
    return (int(value) & 1) == 0


def volume_guid(root: str) -> str:
    """'{guid}' of the volume mounted at root (e.g. 'C:\\'); '' if it cannot be resolved."""
    mount = ntpath.normpath(root)
    if not mount.endswith("\\"):
        mount += "\\"
    buf = ctypes.create_unicode_buffer(64)
    if not _kernel32.GetVolumeNameForVolumeMountPointW(mount, buf, len(buf)):
        return ""
    m = re.search(r"\{[0-9A-Fa-f-]+\}", buf.value)
    return m.group(0) if m else ""


class _NETRESOURCEW(ctypes.Structure):
    _fields_ = [("dwScope", wintypes.DWORD), ("dwType", wintypes.DWORD), ("dwDisplayType", wintypes.DWORD),
                ("dwUsage", wintypes.DWORD), ("lpLocalName", wintypes.LPWSTR), ("lpRemoteName", wintypes.LPWSTR),
                ("lpComment", wintypes.LPWSTR), ("lpProvider", wintypes.LPWSTR)]


_RESOURCETYPE_DISK = 1
_mpr = ctypes.WinDLL("mpr")
_mpr.WNetAddConnection2W.argtypes = [ctypes.POINTER(_NETRESOURCEW), wintypes.LPCWSTR, wintypes.LPCWSTR,
                                     wintypes.DWORD]
_mpr.WNetAddConnection2W.restype = wintypes.DWORD


def add_connection(remote: str, user: str, password: str) -> int:
    """Connect `\\\\host\\share` with these credentials, without a drive letter or a child process
    (WNetAddConnection2W, not remembered). Returns the Windows error code (0 = connected)."""
    resource = _NETRESOURCEW()
    resource.dwType = _RESOURCETYPE_DISK
    resource.lpRemoteName = remote
    return int(_mpr.WNetAddConnection2W(ctypes.byref(resource), password, user, 0))


@dataclass(frozen=True)
class RemoteProtocol:
    """What Windows says about the network session behind a path on a share."""
    dialect: str  # e.g. "3.1.1"
    encrypted: bool
    signed: bool


_FILE_READ_ATTRIBUTES = 0x80
_FILE_SHARE_ALL = 7
_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000  # lets CreateFileW open folders
_FILE_REMOTE_PROTOCOL_INFO = 13
_REMOTE_INFO_SIZE = 116  # sizeof(FILE_REMOTE_PROTOCOL_INFO)
_ERROR_INVALID_PARAMETER = 87  # what the query answers for a path that isn't on a network share
_RPI_FLAG_PRIVACY = 0x8  # the session encrypts
_RPI_FLAG_INTEGRITY = 0x10  # the session signs
_SMB2_SHAREFLAG_ENCRYPT_DATA = 0x8000  # the share requires encryption
_kernel32.GetFileInformationByHandleEx.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
_kernel32.GetFileInformationByHandleEx.restype = wintypes.BOOL


def remote_protocol(path: str) -> RemoteProtocol | None:
    """The SMB session behind an existing file or folder, or None if it isn't on a network share
    (GetFileInformationByHandleEx(FileRemoteProtocolInfo): needs no admin rights). Raises OSError."""
    handle = _kernel32.CreateFileW(paths.extended(path), _FILE_READ_ATTRIBUTES, _FILE_SHARE_ALL, None,
                                   _OPEN_EXISTING, _FILE_FLAG_BACKUP_SEMANTICS, None)
    if handle is None or handle == _INVALID_HANDLE:
        code = ctypes.get_last_error()
        raise OSError(0, error_text(code), path, code)
    try:
        buf = ctypes.create_string_buffer(_REMOTE_INFO_SIZE)
        if not _kernel32.GetFileInformationByHandleEx(handle, _FILE_REMOTE_PROTOCOL_INFO, buf, len(buf)):
            code = ctypes.get_last_error()
            if code == _ERROR_INVALID_PARAMETER:
                return None
            raise OSError(0, error_text(code), path, code)
    finally:
        _kernel32.CloseHandle(handle)
    major, minor, revision, _, flags = struct.unpack_from("<HHHHI", buf.raw, 8)
    share_flags = struct.unpack_from("<I", buf.raw, 60)[0]  # after GenericReserved: Smb2.Server, .Share caps
    return RemoteProtocol(f"{major}.{minor}.{revision}",
                          bool(flags & _RPI_FLAG_PRIVACY or share_flags & _SMB2_SHAREFLAG_ENCRYPT_DATA),
                          bool(flags & _RPI_FLAG_INTEGRITY))


def error_text(code: int) -> str:
    """The system's message for a Windows error code, or 'Windows error N'."""
    text = " ".join(ctypes.FormatError(code).split()).rstrip(".")
    return text if text and not text.startswith("<no description") else f"Windows error {code}"
