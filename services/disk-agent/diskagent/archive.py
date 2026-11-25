"""Zip & replace: estimate the zip, write it next to the item, verify it, then delete the original.

Importing this module registers the "zip" action and its preflight in jobs.ACTIONS / jobs.PREFLIGHT
(api.py imports it). The original is deleted only after the zip was written completely as
`<target>.partial`, re-read from disk, matched the manifest of what was zipped (and the source, walked
again last, still matched the manifest), and was renamed to its final name. Even then only the manifest
is deleted: files that are unchanged, then folders that are empty, so anything new or edited survives.
Folders are walked like the scanner walks them, but an item that contains junctions, symlinks
or cloud-only files is refused: those can't go into the zip, and deleting the original would lose them.
"""
from __future__ import annotations

import math
import ntpath
import os
import shutil
import stat
import time
import zipfile
import zlib
from dataclasses import dataclass, field
from threading import Event
from typing import Callable

from .classify import is_precompressed
from .jobs import (ACTIONS, PREFLIGHT, Context, ItemRefused, ItemResult, Job, PreflightError, Problem, collect,
                   update_store)
from .paths import extended, norm, top_level_only
from .scanner import is_cloud_only, is_link

HAS_LINKS = "contains links or online-only files; use Move or Recycle instead"
CANCELLED = "cancelled, the original was kept"
PARTIAL = ".partial"
SPACE_FACTOR = 1.1
COMPRESS_LEVEL = 6
SAMPLES_PER_FILE = 8
SAMPLED_FILES = 32
_CHUNK = 1024 ** 2
_GB = 1024 ** 3
_ATTR_DIRECTORY = 0x10
_DOS_ATTRS = 0x01 | 0x02 | 0x04 | 0x10 | 0x20  # read-only, hidden, system, directory, archive
_ENTRY_OVERHEAD = 128  # local + central header and ZIP64 extras per entry, besides the name (twice)
_END_OVERHEAD = 98  # end of central directory records
_ZIP_EPOCH = (1980, 1, 1, 0, 0, 0)
_ZIP_LAST = (2107, 12, 31, 23, 59, 58)


@dataclass
class Estimate:
    path: str
    size: int
    estimated: int
    precompressed: bool


class VerifyError(Exception):
    """The zip read back from disk doesn't match the source."""


class _Cancelled(Exception):
    pass


@dataclass
class _Entry:
    arcname: str  # "proj/sub/a.txt"; folders end in "/"
    path: str  # extended path
    st: os.stat_result


@dataclass
class Manifest:
    """What a walk found, and -- returned by create_zip -- exactly what went into the zip: each file with
    the stat it had when it was read. Verify and the delete of the original are checked against it."""

    files: list[_Entry] = field(default_factory=list)
    dirs: list[_Entry] = field(default_factory=list)
    unsafe: list[str] = field(default_factory=list)  # links and cloud-only files: never followed or read

    @property
    def size(self) -> int:
        return sum(e.st.st_size for e in self.files)


# ---- walking ----------------------------------------------------------------
def _attrs(st: os.stat_result) -> int:
    return getattr(st, "st_file_attributes", 0)


def _is_dir(st: os.stat_result) -> bool:
    attrs = _attrs(st)
    return bool(attrs & _ATTR_DIRECTORY) if attrs else stat.S_ISDIR(st.st_mode)


def _unsafe(st: os.stat_result) -> bool:
    attrs = _attrs(st)
    return is_link(attrs, st) or (not _is_dir(st) and is_cloud_only(attrs))


def _walk(path: str, strict: bool) -> Manifest:
    """Everything a zip of `path` holds. Links are not followed and cloud-only files not read; both are
    listed in `unsafe`. `strict` raises on unreadable entries instead of skipping them."""
    top = extended(path)
    st = os.stat(top, follow_symlinks=False)
    name = ntpath.basename(norm(path))
    tree = Manifest()
    if _unsafe(st):
        tree.unsafe.append(path)
    elif not _is_dir(st):
        tree.files.append(_Entry(name, top, st))
    else:
        tree.dirs.append(_Entry(name + "/", top, st))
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
                if _unsafe(est):
                    tree.unsafe.append(entry.path)
                elif _is_dir(est):
                    tree.dirs.append(_Entry(prefix + entry.name + "/", entry.path, est))
                    stack.append((entry.path, prefix + entry.name + "/"))
                else:
                    tree.files.append(_Entry(prefix + entry.name, entry.path, est))
    return tree


# ---- estimate ---------------------------------------------------------------
def _ratio(path: str, size: int, sample: int) -> float:
    """Compressed/raw size of up to 8 evenly spaced chunks of the file (1.0 if it can't be read)."""
    n = min(SAMPLES_PER_FILE, math.ceil(size / sample)) if size else 0
    if n == 0:
        return 1.0
    offsets = [0] if n == 1 else [round(i * (size - sample) / (n - 1)) for i in range(n)]
    raw = packed = 0
    try:
        with open(path, "rb") as f:
            for offset in offsets:
                f.seek(offset)
                chunk = f.read(sample)
                raw += len(chunk)
                packed += len(zlib.compress(chunk, COMPRESS_LEVEL))
    except OSError:
        return 1.0
    return packed / raw if raw else 1.0


def _estimate(path: str, tree: Manifest, sample: int) -> Estimate:
    files = sorted(tree.files, key=lambda e: e.st.st_size, reverse=True)
    sampled, rest = files[:SAMPLED_FILES], files[SAMPLED_FILES:]
    sampled_raw = sum(e.st.st_size for e in sampled)
    sampled_packed = sum(e.st.st_size * _ratio(e.path, e.st.st_size, sample) for e in sampled)
    average = sampled_packed / sampled_raw if sampled_raw else 1.0
    rest_raw = sum(e.st.st_size for e in rest)
    overhead = _END_OVERHEAD + sum(_ENTRY_OVERHEAD + 2 * len(e.arcname.encode())
                                   for e in tree.files + tree.dirs)
    size = sampled_raw + rest_raw
    precompressed = sum(e.st.st_size for e in files if is_precompressed(e.arcname))
    return Estimate(path, size, math.ceil(sampled_packed + rest_raw * average) + overhead,
                    size > 0 and 2 * precompressed >= size)


def estimate(path: str, sample: int = _CHUNK) -> Estimate:
    """Expected zip size of a file or folder, from zlib-compressed samples. Raises OSError if missing."""
    return _estimate(path, _walk(path, strict=False), sample)


# ---- space ------------------------------------------------------------------
def _gb(n: float) -> str:
    return f"{n / _GB:.1f}"


def _drive_root(path: str) -> str:
    return ntpath.splitdrive(norm(path))[0] + "\\"


def _no_space(need: int, free: int, margin: int) -> str:
    return (f"not enough free space for the zip: needs ~{_gb(need)} GB, {_gb(free)} GB free "
            f"(keeping {_gb(margin)} GB spare)")


def _needed(est: Estimate, size: int) -> int:
    """Bytes to plan for the zip: the estimate, scaled up when `size` is bigger than what was sampled, + 10 %."""
    if not est.size:
        base = max(est.estimated, size)  # nothing to sample on disk: plan for it uncompressed
    elif size > est.size:
        base = est.estimated * size / est.size
    else:
        base = est.estimated
    return math.ceil(base * SPACE_FACTOR)


def _space_problems(need_by_drive: dict[str, int], margin: int) -> tuple[list[str], dict[str, int]]:
    """(problems, free bytes per drive) for the bytes each drive must hold."""
    problems, free = [], {}
    for root, need in need_by_drive.items():
        try:
            free[root] = shutil.disk_usage(root).free
        except OSError as exc:
            free[root] = 0
            problems.append(f"free space on {root} can't be checked: {exc}")
            continue
        if need + margin > free[root]:
            problems.append(_no_space(need, free[root], margin))
    return problems, free


# ---- preflight --------------------------------------------------------------
def preflight_zip(ctx: Context, paths: list[str], sizes: dict[str, int] | None = None) -> None:
    """No links or cloud-only files inside, and room on each drive for the zips (estimate × 1.1 + margin).

    `sizes` (from `collect`) are the sizes to plan for; the estimate is scaled up to them."""
    sizes = sizes or {}
    problems: list[Problem] = []
    need_by_drive: dict[str, int] = {}
    for p in top_level_only(list(paths)):
        try:
            tree = _walk(p, strict=False)
        except (OSError, ValueError):
            continue  # missing: the common checks report it
        if tree.unsafe:
            problems.append(Problem(p, HAS_LINKS))
            continue
        root = _drive_root(p)
        need_by_drive[root] = need_by_drive.get(root, 0) + _needed(_estimate(p, tree, _CHUNK), sizes.get(p, 0))
    problems += [Problem("", reason) for reason in _space_problems(need_by_drive, ctx.config.zip_margin_bytes)[0]]
    if problems:
        raise PreflightError(problems)


def _preflight_zip_job(ctx: Context, paths: list[str], destination: str | None) -> list[str]:
    return collect(ctx, paths, preflight_zip)


def estimate_batch(ctx: Context, paths: list[str]) -> dict:
    """Body of POST /estimate: estimates of the top-level paths and whether their zips fit.
    Raises FileNotFoundError (with the plain path as `filename`) for a missing path."""
    items = []
    for p in top_level_only(list(paths)):
        try:
            items.append(estimate(p))
        except FileNotFoundError as exc:
            raise FileNotFoundError(exc.errno, exc.strerror, p) from exc
    need_by_drive: dict[str, int] = {}
    for e in items:
        root = _drive_root(e.path)
        need_by_drive[root] = need_by_drive.get(root, 0) + _needed(e, e.size)
    problems, free = _space_problems(need_by_drive, ctx.config.zip_margin_bytes)
    return {"items": items, "total_size": sum(e.size for e in items),
            "total_estimated": sum(e.estimated for e in items),
            "free_bytes": free.get(_drive_root(items[0].path), 0) if items else 0, "fits": not problems}


# ---- writing and checking ---------------------------------------------------
def zip_target(path: str) -> str:
    """`<parent>\\<name>.zip`, or `<name> (2).zip`, `(3)` ... when that name (or its .partial) is taken."""
    parent, name = ntpath.split(norm(path))
    if not name:
        raise ValueError(f"can't zip a drive root: {path}")
    n = 1
    while True:
        candidate = ntpath.join(parent, f"{name}.zip" if n == 1 else f"{name} ({n}).zip")
        if not os.path.lexists(extended(candidate)) and not os.path.lexists(extended(candidate + PARTIAL)):
            return candidate
        n += 1


def _info(e: _Entry, is_dir: bool) -> zipfile.ZipInfo:
    try:
        date_time = tuple(time.localtime(e.st.st_mtime)[:6])
    except (OSError, OverflowError, ValueError):
        date_time = _ZIP_EPOCH
    info = zipfile.ZipInfo(e.arcname, min(max(date_time, _ZIP_EPOCH), _ZIP_LAST))
    mode = (stat.S_IFDIR | 0o755) if is_dir else (stat.S_IFREG | 0o644)
    info.external_attr = (mode << 16) | (_attrs(e.st) & _DOS_ATTRS) | (_ATTR_DIRECTORY if is_dir else 0)
    if is_dir:
        info.CRC = info.compress_size = 0  # zipfile.mkdir expects them set on a ZipInfo
    else:
        info.compress_type = zipfile.ZIP_DEFLATED
        info.compress_level = COMPRESS_LEVEL
        info.file_size = e.st.st_size  # lets zipfile pick ZIP64 for big files up front
    return info


def _remove_quietly(path: str) -> None:
    try:
        os.remove(extended(path))
    except OSError:
        pass


def create_zip(src: str, zip_path: str, progress: Callable[[int], None], cancel: Event) -> Manifest:
    """Write `src` into a new zip at `zip_path` (Deflate level 6, ZIP64, mtimes and empty folders kept)
    and return the manifest of what went in.

    `progress(bytes_read)`; stops when `cancel` is set. On any failure the zip is removed again.
    Raises ItemRefused if `src` contains links or cloud-only files."""
    manifest = _walk(src, strict=True)
    if manifest.unsafe:
        raise ItemRefused(HAS_LINKS)
    done = 0
    # "x": fails if the name exists, so the cleanup below only ever removes a file this call created.
    zf = zipfile.ZipFile(extended(zip_path), "x", zipfile.ZIP_DEFLATED, allowZip64=True,
                         compresslevel=COMPRESS_LEVEL)
    try:
        with zf:
            for d in manifest.dirs:
                zf.mkdir(_info(d, is_dir=True))
            for e in manifest.files:
                if cancel.is_set():
                    raise _Cancelled()
                read = 0
                with open(e.path, "rb") as f, zf.open(_info(e, is_dir=False), "w") as out:
                    while chunk := f.read(_CHUNK):
                        if cancel.is_set():
                            raise _Cancelled()
                        out.write(chunk)
                        read += len(chunk)
                        progress(done + read)
                done += read
                if read != e.st.st_size or not _unchanged(e):
                    raise OSError(f"changed while zipping: {e.arcname}")
    except BaseException:
        _remove_quietly(zip_path)
        raise
    return manifest


def _unchanged(e: _Entry) -> bool:
    """The file is still the one in the manifest: same size and mtime, not replaced by a folder or link."""
    try:
        st = os.stat(e.path, follow_symlinks=False)
    except OSError:
        return False
    return not _unsafe(st) and not _is_dir(st) and (st.st_size, st.st_mtime_ns) == (e.st.st_size, e.st.st_mtime_ns)


def _fingerprint(m: Manifest) -> set[tuple[str, int, int]]:
    return {(e.arcname, e.st.st_size, e.st.st_mtime_ns) for e in m.files} | {(d.arcname, -1, -1) for d in m.dirs}


def verify_zip(src: str, zip_path: str, manifest: Manifest) -> None:
    """Re-open the zip from disk: every CRC must check out and its (name, size) entries must equal the
    manifest's. Then -- last, so the check covers the whole verify -- walk the source again: any file
    added, removed or changed (size or mtime) since it was zipped fails the verify."""
    expected = {(e.arcname, e.st.st_size) for e in manifest.files} | {(d.arcname, 0) for d in manifest.dirs}
    try:
        with zipfile.ZipFile(extended(zip_path)) as zf:
            bad = zf.testzip()
            found = [(i.filename, i.file_size) for i in zf.infolist()]
    except Exception as exc:  # noqa: BLE001 - any read error means the zip can't be trusted
        raise VerifyError(f"the zip can't be read back: {exc or type(exc).__name__}") from exc
    if bad is not None:
        raise VerifyError(f"the zip is damaged: {bad}")
    if len(found) != len(expected) or set(found) != expected:
        raise VerifyError("the zip doesn't match the original")
    try:
        now = _walk(src, strict=True)
    except OSError as exc:
        raise VerifyError(f"the original can't be read again: {exc}") from exc
    if now.unsafe:
        raise VerifyError(HAS_LINKS)
    if _fingerprint(now) != _fingerprint(manifest):
        raise VerifyError("the original changed while it was being zipped")


# ---- deleting the original --------------------------------------------------
def _clear_readonly_and_retry(func: Callable[[str], object], path: str, exc: BaseException) -> None:
    if not isinstance(exc, PermissionError):
        raise exc
    os.chmod(path, stat.S_IWRITE)
    func(path)


def _remove(func: Callable[[str], object], path: str) -> None:
    try:
        func(path)
    except PermissionError as exc:
        _clear_readonly_and_retry(func, path, exc)


@dataclass
class _Deleted:
    removed: int
    kept: int
    total: int
    reason: str | None  # why the first item was kept


def _delete_original(manifest: Manifest) -> _Deleted:
    """Delete exactly what was zipped: each file only if it is unchanged, then the folders deepest first,
    each only if empty. Anything added or changed since it was zipped (and its folders) survives."""
    result = _Deleted(0, 0, len(manifest.files) + len(manifest.dirs), None)

    def keep(reason: str) -> None:
        result.kept += 1
        result.reason = result.reason or reason

    for e in manifest.files:
        if not os.path.lexists(e.path):
            continue  # already gone; its data is in the zip
        if not _unchanged(e):
            keep(f"changed since it was zipped: {e.arcname}")
            continue
        try:
            _remove(os.remove, e.path)
            result.removed += 1
        except OSError as exc:
            keep(f"{e.arcname}: {exc.strerror or exc}")
    for d in sorted(manifest.dirs, key=lambda d: d.arcname.count("/"), reverse=True):
        try:
            _remove(os.rmdir, d.path)  # fails on a folder that isn't empty
            result.removed += 1
        except FileNotFoundError:
            continue
        except OSError as exc:
            keep(f"{d.arcname}: {exc.strerror or exc}")
    return result


# ---- the action -------------------------------------------------------------
def zip_and_replace(ctx: Context, job: Job, path: str, progress: Callable[[int], None],
                    cancel: Event) -> ItemResult:
    # Re-check right before writing: links may have appeared, and earlier items used up space.
    tree = _walk(path, strict=True)
    if tree.unsafe:
        raise ItemRefused(HAS_LINKS)
    est = _estimate(path, tree, _CHUNK)
    need = _needed(est, est.size)
    problems, _ = _space_problems({_drive_root(path): need}, ctx.config.zip_margin_bytes)
    if problems:
        raise ItemRefused(problems[0])
    target = zip_target(path)
    partial = target + PARTIAL
    try:
        manifest = create_zip(path, partial, progress, cancel)  # removes its own partial zip on failure
    except _Cancelled:
        return ItemResult(path, False, None, est.size, None, CANCELLED)
    try:
        verify_zip(path, partial, manifest)
        if cancel.is_set():
            raise _Cancelled()
        after = os.stat(extended(partial)).st_size
        os.rename(extended(partial), extended(target))  # never replaces an existing file
    except _Cancelled:
        _remove_quietly(partial)
        return ItemResult(path, False, None, est.size, None, CANCELLED)
    except VerifyError as exc:
        _remove_quietly(partial)
        return ItemResult(path, False, None, est.size, None, f"{exc}; nothing was deleted")
    except BaseException:
        _remove_quietly(partial)
        raise
    try:
        deleted = _delete_original(manifest)
    except Exception as exc:  # noqa: BLE001 - the zip exists either way: report it, never lose track of it
        update_store(ctx, path, target)
        return ItemResult(path, False, target, manifest.size, after,
                          f"zip verified at {target}; original only partly deleted: {exc}")
    if not deleted.kept:
        return ItemResult(path, True, target, manifest.size, after, None)
    # The runner only updates the store for ok items. An untouched original stays in it.
    update_store(ctx, path if deleted.removed else None, target)
    if not deleted.removed:
        error = f"zip verified at {target}; the original was not deleted ({deleted.reason})"
    else:
        error = (f"zip verified at {target}; original only partly deleted: "
                 f"{deleted.kept} of {deleted.total} items kept ({deleted.reason})")
    return ItemResult(path, False, target, manifest.size, after, error)


ACTIONS["zip"] = zip_and_replace
PREFLIGHT["zip"] = _preflight_zip_job
