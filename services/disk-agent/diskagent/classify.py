"""File types and keep/safe/check classification rules."""
import ntpath
from dataclasses import dataclass
from typing import Literal, Sequence

from diskagent import paths

TYPES = ("video", "disk_image", "archive", "installer", "mail", "database",
         "log", "ai_model", "audio", "image", "other")

_EXTENSIONS = {
    "video": ".mp4 .mkv .mov .avi .wmv .m4v .webm .mts .m2ts",
    "disk_image": ".iso .img .vhd .vhdx .vmdk .vdi .qcow2",
    "archive": ".zip .7z .rar .tar .gz .tgz .bz2 .xz .cab",
    "installer": ".exe .msi .msix .appx",
    "mail": ".pst .ost",
    "database": ".db .sqlite .mdf .ldf .bak .accdb .mdb",
    "log": ".log .etl",
    "ai_model": ".safetensors .gguf .ckpt .pt .pth .onnx",
    "audio": ".wav .flac .mp3 .aiff .m4a .ogg",
    "image": ".jpg .jpeg .png .tif .tiff .psd .raw .cr2 .nef .dng",
}
_TYPE_BY_EXT = {ext: t for t, exts in _EXTENSIONS.items() for ext in exts.split()}

_PRECOMPRESSED_TYPES = {"video", "archive", "installer"}
_PRECOMPRESSED_EXTS = {".iso", ".jpg", ".jpeg", ".png", ".mp3", ".m4a", ".ogg", ".flac"}

_SYSTEM_FOLDERS = ("windows", "program files", "program files (x86)", "programdata",
                   "$recycle.bin", "system volume information", "recovery",
                   "$winreagent", "$windows.~bt", "$windows.~ws")
_SYSTEM_FILES = ("pagefile.sys", "hiberfil.sys", "swapfile.sys", "dumpstack.log.tmp")
_DOWNLOAD_TYPES = {"installer", "archive"}
_DOWNLOAD_MAX_AGE = 30 * 86400.0

_REASON_SYSTEM_FOLDER = "Windows system folder"
_REASON_SYSTEM_FILE = "Windows system file"
_REASON_DOCKER = "Docker / WSL disk (see quick wins)"
_REASON_TOOLBOX = "Used by the toolbox itself"
_REASON_DOWNLOAD = "Installer or download older than 30 days"
_REASON_DUMP = "Crash dump"
_REASON_TEMP = "Temporary files"


def _ext(name: str) -> str:
    return ntpath.splitext(name)[1].casefold()


def file_type(name: str) -> str:
    return _TYPE_BY_EXT.get(_ext(name), "other")


def is_precompressed(name: str) -> bool:
    return file_type(name) in _PRECOMPRESSED_TYPES or _ext(name) in _PRECOMPRESSED_EXTS


@dataclass(frozen=True)
class Safety:
    tag: Literal["keep", "safe", "check"]
    reason: str


_CHECK = Safety("check", "")


def _parts(p: str) -> list[str]:
    """Case-folded components below the drive."""
    return [c for c in paths.key(p).split("\\")[1:] if c]


def _has_run(parts: list[str], run: tuple[str, ...]) -> bool:
    """True if `run` occurs as consecutive components with at least one more after it."""
    n = len(run)
    return any(parts[i:i + n] == list(run) for i in range(len(parts) - n))


class Rules:
    def __init__(self, scan_roots: Sequence[str], protected: Sequence[str]):
        self._drives = {ntpath.splitdrive(r)[0].casefold() for r in scan_roots}
        self._drives.discard("")
        self._protected = [str(p) for p in protected]

    def _drive(self, p: str) -> str:
        return ntpath.splitdrive(paths.norm(p))[0].casefold()

    def _keep(self, path: str, is_file: bool) -> Safety | None:
        parts = _parts(path)
        if self._drive(path) in self._drives and parts:
            if parts[0] in _SYSTEM_FOLDERS:
                return Safety("keep", _REASON_SYSTEM_FOLDER)
            if is_file and len(parts) == 1 and parts[0] in _SYSTEM_FILES:
                return Safety("keep", _REASON_SYSTEM_FILE)
        if is_file and _ext(path) in (".vhd", ".vhdx") and (
                _has_run(parts, ("appdata", "local", "docker"))
                or _has_run(parts, ("appdata", "local", "packages"))):
            return Safety("keep", _REASON_DOCKER)
        if any(paths.is_within(path, p) for p in self._protected):
            return Safety("keep", _REASON_TOOLBOX)
        return None

    def keep_file(self, path: str) -> Safety | None:
        """Keep verdict for a file by its file-only/location rules, or None.

        Cheap prefilter on the name so it can run for every file in a scan: only
        file-only keep rules (vhd/vhdx, system files) can apply beyond the folder rules.
        """
        name = ntpath.basename(path).casefold()
        if _ext(name) not in (".vhd", ".vhdx") and name not in _SYSTEM_FILES:
            return None
        return self._keep(path, True)

    def classify_file(self, path: str, mtime: float, now: float) -> Safety:
        keep = self._keep(path, True)
        if keep:
            return keep
        parts = _parts(path)
        on_scanned_drive = self._drive(path) in self._drives
        ftype = file_type(path)
        if (on_scanned_drive and len(parts) > 3 and parts[0] == "users"
                and parts[2] == "downloads"
                and (ftype in _DOWNLOAD_TYPES or _ext(path) == ".iso")
                and now - mtime > _DOWNLOAD_MAX_AGE):
            return Safety("safe", _REASON_DOWNLOAD)
        if _ext(path) == ".dmp":
            return Safety("safe", _REASON_DUMP)
        if _has_run(parts, ("appdata", "local", "temp")) or (
                on_scanned_drive and len(parts) > 1 and parts[0] == "temp"):
            return Safety("safe", _REASON_TEMP)
        return _CHECK

    def classify_folder(self, path: str) -> Safety:
        return self._keep(path, False) or _CHECK
