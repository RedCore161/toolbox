"""Quick-win cards: ready-made cleanup suggestions derived from a scan store."""
from __future__ import annotations

import ntpath
import re
from dataclasses import dataclass, field
from typing import Iterator, Literal

from diskagent import paths
from diskagent.classify import _REASON_DOCKER, _REASON_DOWNLOAD
from diskagent.store import FileFilter, FileRow, FolderRow, Store

MAX_PATHS = 500
DAY = 86400.0
STALE_DAYS = 730
OLD_PROJECT_MIN_BYTES = 1024 ** 3
OLD_PROJECT_LIMIT = 20
LOG_SHARE = 0.8
_SHELL_FOLDERS = {"desktop", "documents", "downloads", "pictures", "videos", "music", "appdata"}
_DRIVE_ROOT = re.compile(r"^[A-Za-z]:\\?$")

_DOCKER_DETAIL = ("Docker's virtual disk only grows. Free space inside Docker first, then compact the file. "
                  "Don't use `docker system prune`: it removes the toolbox's stopped on-demand containers "
                  "(stt, vision, stems, voice). Run the diskpart steps in an admin terminal.")
_HIBERNATION_DETAIL = ("The hibernation file takes a large part of your RAM size on disk. Turning hibernation "
                       "off deletes it and also turns off Fast Startup. Run the command in an admin terminal.")


@dataclass
class QuickWin:
    id: str
    title: str
    bytes: int
    count: int
    kind: Literal["select", "filter", "info"]
    detail: str
    paths: list[str] = field(default_factory=list)
    filter: dict = field(default_factory=dict)
    commands: list[str] = field(default_factory=list)


def all_files(store: Store, **filters) -> Iterator[FileRow]:
    """Every file row of the store (pages through the store's per-call limit)."""
    offset = 0
    while True:
        total, rows = store.files(FileFilter(offset=offset, limit=500, **filters))
        yield from rows
        offset += len(rows)
        if not rows or offset >= total:
            return


def _capped(rows) -> list[str]:
    return [r.path for r in sorted(rows, key=lambda r: -r.size)[:MAX_PATHS]]


def _outermost(rows: list[FolderRow]) -> list[FolderRow]:
    keys = {paths.key(r.path) for r in rows}
    result = []
    for r in rows:
        p = paths.norm(r.path)
        while True:
            parent = ntpath.dirname(p)
            if not parent or parent == p:
                result.append(r)
                break
            if paths.key(parent) in keys:
                break
            p = parent
    return result


def _is_profile_root(path: str, home: str) -> bool:
    n = paths.norm(path)
    parts = [c for c in n.split("\\") if c]
    return paths.key(n) == paths.key(home) or (len(parts) == 3 and parts[1].casefold() == "users")


def _is_protected_location(path: str, home: str) -> bool:
    """Drive root, <drive>\\Users, a user profile root, or a profile's direct shell folder."""
    n = paths.norm(path)
    if _DRIVE_ROOT.match(n) or _is_profile_root(n, home):
        return True
    if ntpath.basename(n).casefold() == "users" and _DRIVE_ROOT.match(ntpath.dirname(n)):
        return True  # holds every profile
    name = ntpath.basename(n).casefold()
    return _is_profile_root(ntpath.dirname(n), home) and (name in _SHELL_FOLDERS or name.startswith("onedrive"))


def quick_wins(store: Store, now: float, home: str) -> list[QuickWin]:
    meta = store.meta()
    threshold = meta.get("threshold_bytes", 0)
    atime_reliable = bool(meta.get("atime_reliable", False))
    files = list(all_files(store))
    folders = list(store.all_folders())
    cards: list[QuickWin] = []

    def add(card: QuickWin) -> None:
        if card.bytes > 0:
            cards.append(card)

    vhdx = sorted((f for f in files if f.reason == _REASON_DOCKER and f.path.casefold().endswith(".vhdx")),
                  key=lambda r: -r.size)
    commands = ["docker builder prune", "docker image prune", "wsl --shutdown", "diskpart"]
    for f in vhdx[:MAX_PATHS]:
        commands += [f'select vdisk file="{f.path}"', "attach vdisk readonly", "compact vdisk", "detach vdisk"]
    commands.append("exit")
    add(QuickWin("docker_disk", "Docker / WSL virtual disk", sum(f.size for f in vhdx), len(vhdx), "info",
                 _DOCKER_DETAIL, _capped(vhdx), commands=commands))

    hiber = [f for f in files if ntpath.basename(f.path).casefold() == "hiberfil.sys"]
    add(QuickWin("hibernation", "Hibernation file", sum(f.size for f in hiber), len(hiber), "info",
                 _HIBERNATION_DETAIL, _capped(hiber), commands=["powercfg /h off"]))

    dl = [f for f in files if f.safety == "safe" and f.reason == _REASON_DOWNLOAD]
    add(QuickWin("downloads_installers", "Old installers and downloads", sum(f.size for f in dl), len(dl),
                 "select", "Installers and archives in Downloads that are older than 30 days.", _capped(dl)))

    cutoff = now - STALE_DAYS * DAY
    stale = [f for f in files if f.safety != "keep"
             and max(f.mtime, f.atime if atime_reliable else 0.0) < cutoff]
    add(QuickWin("untouched_2y", "Untouched for 2 years", sum(f.size for f in stale), len(stale), "select",
                 "Big files that were neither changed nor opened for two years.", _capped(stale)))

    groups: dict[int, list[FileRow]] = {}
    for f in files:
        if f.dup_group is not None:
            groups.setdefault(f.dup_group, []).append(f)
    freed = removable = 0
    for rows in groups.values():
        newest = max(rows, key=lambda r: (r.mtime, r.path))
        freed += sum(r.size for r in rows if r is not newest)
        removable += len(rows) - 1
    add(QuickWin("duplicates", "Duplicate files", freed, removable, "filter",
                 "Identical files. Removing every copy except the newest frees this much.",
                 filter={"dupes_only": True}))

    logs = _outermost([f for f in folders if f.safety != "keep" and f.size >= threshold and f.size > 0
                       and f.log_bytes / f.size >= LOG_SHARE])
    add(QuickWin("log_folders", "Log folders", sum(f.size for f in logs), len(logs), "select",
                 "Folders that consist mostly of log files.", _capped(logs)))

    old = _outermost([f for f in folders
                      if f.safety != "keep" and f.newest_mtime < cutoff and f.size >= OLD_PROJECT_MIN_BYTES
                      and not _is_protected_location(f.path, home)])
    old = sorted(old, key=lambda r: -r.size)[:OLD_PROJECT_LIMIT]
    add(QuickWin("old_projects", "Old project folders", sum(f.size for f in old), len(old), "select",
                 "Folders over 1 GiB where nothing changed for two years.", [f.path for f in old]))
    return cards
