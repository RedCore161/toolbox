"""Disk walk: builds the scan store (folder totals + files above the threshold)."""
import ntpath
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence

from diskagent import paths, winapi
from diskagent.classify import Rules, file_type
from diskagent.store import FileRow, FolderRow, Store

MIN_FOLDER_BYTES = 50 * 1024 ** 2
# RECALL_ON_DATA_ACCESS | RECALL_ON_OPEN | OFFLINE: cloud-only placeholders
CLOUD_ATTRS = 0x400000 | 0x40000 | 0x1000
# mount point / junction, symlink
SKIPPED_REPARSE_TAGS = frozenset({0xA0000003, 0xA000000C})
_ATTR_REPARSE = 0x400
_PROGRESS_INTERVAL = 0.5
_REASON_CONTAINS = "Contains system or unreadable items"


@dataclass
class ScanProgress:
    folders: int
    bytes: int
    current: str


class _Dir:
    __slots__ = ("plain", "parent", "size", "count", "newest", "log", "has_keep",
                 "own_tag", "own_reason")

    def __init__(self, plain: str, parent: int | None):
        self.plain = plain
        self.parent = parent
        self.size = 0
        self.count = 0
        self.newest = 0.0
        self.log = 0
        self.has_keep = False
        self.own_tag = "check"
        self.own_reason = ""


def _attributes(entry: os.DirEntry, st: os.stat_result) -> int:
    return getattr(st, "st_file_attributes", 0)


def is_link(attrs: int, st: os.stat_result) -> bool:
    """Junction or symlink: never followed, never counted."""
    return bool(attrs & _ATTR_REPARSE) and getattr(st, "st_reparse_tag", 0) in SKIPPED_REPARSE_TAGS


def is_cloud_only(attrs: int) -> bool:
    """Cloud-only placeholder: uses no disk space and reading it downloads it; never counted."""
    return bool(attrs & CLOUD_ATTRS)


def scan(roots: Sequence[str], rules: Rules, threshold_bytes: int, store_path: Path,
         progress: Callable[[ScanProgress], None], cancel: threading.Event, now: float) -> Store:
    store = Store.create(store_path)
    started = time.time()
    store.set_meta(started_at=started, threshold_bytes=threshold_bytes,
                   roots=[paths.norm(r) for r in roots])

    dirs: list[_Dir] = []
    big_files: list[FileRow] = []
    skipped = 0
    total_bytes = 0
    last_report = 0.0

    def report(current: str, force: bool = False) -> None:
        nonlocal last_report
        t = time.monotonic()
        if force or t - last_report >= _PROGRESS_INTERVAL:
            last_report = t
            progress(ScanProgress(len(dirs), total_bytes, current))

    root_indexes: list[int] = []
    for root in roots:
        plain_root = paths.norm(root)
        dirs.append(_Dir(plain_root, None))
        root_indexes.append(len(dirs) - 1)

    stack = list(reversed(root_indexes))
    while stack:
        if cancel.is_set():
            break
        idx = stack.pop()
        d = dirs[idx]
        parent = dirs[d.parent] if d.parent is not None else None
        if parent is not None and parent.own_tag == "keep":
            d.own_tag, d.own_reason = "keep", parent.own_reason  # keep rules are hereditary
        else:
            s = rules.classify_folder(d.plain)
            d.own_tag, d.own_reason = s.tag, s.reason
        report(d.plain)
        try:
            with os.scandir(paths.extended(d.plain)) as it:
                entries = list(it)
        except OSError:
            skipped += 1
            d.has_keep = True
            continue
        subdirs: list[int] = []
        for entry in entries:
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            attrs = _attributes(entry, st)
            is_dir = bool(attrs & 0x10) if attrs else entry.is_dir(follow_symlinks=False)
            if is_link(attrs, st):
                continue
            plain = ntpath.join(d.plain, entry.name)
            if is_dir:
                dirs.append(_Dir(plain, idx))
                subdirs.append(len(dirs) - 1)
                continue
            if is_cloud_only(attrs):
                continue
            size = st.st_size
            d.size += size
            d.count += 1
            total_bytes += size
            if st.st_mtime > d.newest:
                d.newest = st.st_mtime
            if file_type(entry.name) == "log":
                d.log += size
            if size < threshold_bytes and rules.keep_file(plain):
                d.has_keep = True  # small keep file (e.g. Docker/WSL disk) protects its folder
            if size >= threshold_bytes:
                safety = rules.classify_file(plain, st.st_mtime, now)
                big_files.append(FileRow(plain, size, st.st_mtime, st.st_atime,
                                         file_type(entry.name), safety.tag, safety.reason))
                if safety.tag == "keep":
                    d.has_keep = True
        stack.extend(reversed(subdirs))

    # Roll totals up (children always come after their parent in `dirs`).
    for d in reversed(dirs):
        if d.own_tag == "keep":
            d.has_keep = True
        if d.parent is not None:
            p = dirs[d.parent]
            p.size += d.size
            p.count += d.count
            p.log += d.log
            p.newest = max(p.newest, d.newest)
            p.has_keep = p.has_keep or d.has_keep

    roots_set = set(root_indexes)
    folder_rows: list[FolderRow] = []
    for i, d in enumerate(dirs):
        if i not in roots_set and d.size < MIN_FOLDER_BYTES:
            continue
        if d.own_tag == "keep":
            tag, reason = "keep", d.own_reason
        elif d.has_keep:
            tag, reason = "keep", _REASON_CONTAINS
        else:
            tag, reason = d.own_tag, d.own_reason
        parent_plain = dirs[d.parent].plain if d.parent is not None else None
        folder_rows.append(FolderRow(d.plain, parent_plain, ntpath.basename(d.plain) or d.plain,
                                     d.size, d.count, d.newest, d.log, tag, reason))

    for i in range(0, len(big_files), 5000):
        store.add_files(big_files[i:i + 5000])
    store.add_folders(folder_rows)
    store.set_meta(finished_at=time.time(), skipped_folders=skipped,
                   atime_reliable=winapi.last_access_enabled(), cancelled=cancel.is_set())
    report("", force=True)
    return store
