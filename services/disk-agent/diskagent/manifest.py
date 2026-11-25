"""What an item holds, and deleting exactly that: shared by Zip & replace and Move.

`walk` lists a file or folder like the scanner sees it (long-path safe; junctions, symlinks and
cloud-only files are never followed or read, only listed in `unsafe`). The returned Manifest is what an
action copied or zipped; `fingerprint` compares two walks, and `delete_by_manifest` deletes only the
manifest's files that are unchanged since, then its folders that are empty -- anything new or edited
survives.
"""
from __future__ import annotations

import ntpath
import os
import stat
from dataclasses import dataclass, field
from typing import Callable

from .paths import extended, norm
from .scanner import is_cloud_only, is_link

_ATTR_DIRECTORY = 0x10


class VerifyError(Exception):
    """A copy or zip read back from disk doesn't match the source."""


@dataclass
class Entry:
    arcname: str  # "proj/sub/a.txt", relative to the item's parent; folders end in "/"
    path: str  # extended path
    st: os.stat_result


@dataclass
class Manifest:
    """What a walk found, each file with the stat it had then. Verify and delete are checked against it."""

    files: list[Entry] = field(default_factory=list)
    dirs: list[Entry] = field(default_factory=list)  # parents before their children
    unsafe: list[str] = field(default_factory=list)  # links and cloud-only files: never followed or read

    @property
    def size(self) -> int:
        return sum(e.st.st_size for e in self.files)


# ---- walking ----------------------------------------------------------------
def attrs(st: os.stat_result) -> int:
    return getattr(st, "st_file_attributes", 0)


def is_dir(st: os.stat_result) -> bool:
    a = attrs(st)
    return bool(a & _ATTR_DIRECTORY) if a else stat.S_ISDIR(st.st_mode)


def unsafe(st: os.stat_result) -> bool:
    a = attrs(st)
    return is_link(a, st) or (not is_dir(st) and is_cloud_only(a))


def walk(path: str, strict: bool) -> Manifest:
    """Everything `path` holds. Links are not followed and cloud-only files not read; both are listed in
    `unsafe`. `strict` raises on unreadable entries instead of skipping them. Raises OSError if missing."""
    top = extended(path)
    st = os.stat(top, follow_symlinks=False)
    name = ntpath.basename(norm(path))
    tree = Manifest()
    if unsafe(st):
        tree.unsafe.append(path)
    elif not is_dir(st):
        tree.files.append(Entry(name, top, st))
    else:
        tree.dirs.append(Entry(name + "/", top, st))
        stack = [(top, name + "/")]
        while stack:
            folder, prefix = stack.pop()
            try:
                with os.scandir(folder) as it:
                    entries = sorted(it, key=lambda e: e.name)
            except OSError:
                if strict:
                    raise
                continue
            for entry in entries:
                try:
                    est = entry.stat(follow_symlinks=False)
                except OSError:
                    if strict:
                        raise
                    continue
                if unsafe(est):
                    tree.unsafe.append(entry.path)
                elif is_dir(est):
                    tree.dirs.append(Entry(prefix + entry.name + "/", entry.path, est))
                    stack.append((entry.path, prefix + entry.name + "/"))
                else:
                    tree.files.append(Entry(prefix + entry.name, entry.path, est))
    return tree


def unchanged(e: Entry) -> bool:
    """The file is still the one in the manifest: same size and mtime, not replaced by a folder or link."""
    try:
        st = os.stat(e.path, follow_symlinks=False)
    except OSError:
        return False
    return not unsafe(st) and not is_dir(st) and (st.st_size, st.st_mtime_ns) == (e.st.st_size, e.st.st_mtime_ns)


def fingerprint(m: Manifest) -> set[tuple[str, int, int]]:
    return {(e.arcname, e.st.st_size, e.st.st_mtime_ns) for e in m.files} | {(d.arcname, -1, -1) for d in m.dirs}


# ---- deleting ---------------------------------------------------------------
def remove(func: Callable[[str], object], path: str) -> None:
    """func(path), clearing the read-only attribute and retrying once if that is what refused it."""
    try:
        func(path)
    except PermissionError:
        os.chmod(path, stat.S_IWRITE)
        func(path)


def remove_quietly(path: str) -> None:
    """Remove a file (read-only too) if it exists; never raises."""
    try:
        remove(os.remove, extended(path))
    except OSError:
        pass


@dataclass
class Deleted:
    removed: int
    kept: int
    total: int
    reason: str | None  # why the first item was kept


def delete_by_manifest(manifest: Manifest, changed: str) -> Deleted:
    """Delete exactly the manifest: each file only if it is unchanged, then the folders deepest first,
    each only if empty. Anything added or changed since (and its folders) survives. `changed` is the
    reason for a changed file, e.g. "changed since it was zipped"."""
    result = Deleted(0, 0, len(manifest.files) + len(manifest.dirs), None)

    def keep(reason: str) -> None:
        result.kept += 1
        result.reason = result.reason or reason

    for e in manifest.files:
        if not os.path.lexists(e.path):
            continue  # already gone; its data is in the copy
        if not unchanged(e):
            keep(f"{changed}: {e.arcname}")
            continue
        try:
            remove(os.remove, e.path)
            result.removed += 1
        except OSError as exc:
            keep(f"{e.arcname}: {exc.strerror or exc}")
    for d in sorted(manifest.dirs, key=lambda d: d.arcname.count("/"), reverse=True):
        try:
            remove(os.rmdir, d.path)  # fails on a folder that isn't empty
            result.removed += 1
        except FileNotFoundError:
            continue
        except OSError as exc:
            keep(f"{d.arcname}: {exc.strerror or exc}")
    return result
