"""Move: copy an item to a destination, verify every copy, then delete the original permanently.

Importing this module registers the "move" action and its preflight in jobs.ACTIONS / jobs.PREFLIGHT
(api.py imports it). The target mirrors the original path under the destination (paths.mirror_path).

On one local drive the whole item is renamed: atomic, and never onto an existing name. Otherwise each
file is copied to `<file>.partial` while hashing what was read (sha256), the partial is read back from
disk and compared, gets the original's timestamps and attributes, and is renamed to its final name
(never replacing anything). Then the source is walked again and must still match the manifest of what
was copied; only then is that manifest deleted (manifest.delete_by_manifest: unchanged files, then empty
folders -- anything new or edited survives). On a failure or cancel before that, everything this job
created at the destination is removed again and the original stays. Items that contain junctions,
symlinks or cloud-only files are refused: reading cloud-only files downloads them, and following links
would copy or delete data outside the item.
"""
from __future__ import annotations

import errno
import hashlib
import ntpath
import os
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from threading import Event
from typing import Callable

from .destinations import DestinationError, resolve
from .jobs import (ACTIONS, PREFLIGHT, Context, ItemRefused, ItemResult, Job, PreflightError, Problem, collect,
                   measure_sizes, update_store)
from .manifest import (Manifest, VerifyError, delete_by_manifest, fingerprint, remove, remove_quietly, unchanged,
                       walk)
from .paths import extended, is_within, mirror_path, norm, top_level_only

HAS_LINKS = "contains links or online-only files; use Recycle instead"
CANCELLED = "cancelled, the original was kept"
INSIDE = "the destination is inside the item being moved"
UNAVAILABLE = "destination not available: "
PARTIAL = ".partial"
_CHUNK = 1024 ** 2
_GB = 1024 ** 3
# Files under SMALL_FILE are copied COPY_WORKERS at a time: for them the time goes into waiting for the
# destination (create, flush, read back, rename: each a round trip on a network share), not into the data.
# Bigger files go one at a time; the line is the bottleneck for them, and parallel writes only fragment.
SMALL_FILE = 1024 ** 2
COPY_WORKERS = 8
_ERROR_NOT_SAME_DEVICE = 17


class Cancelled(Exception):
    """The job was cancelled while copying."""


# ---- paths ------------------------------------------------------------------
def same_drive(src: str, dst: str) -> bool:
    """Both are paths on the same local drive letter (a plain rename moves the item)."""
    a, b = ntpath.splitdrive(norm(src))[0], ntpath.splitdrive(norm(dst))[0]
    return len(a) == 2 and a[1] == ":" and a[0].isalpha() and a.casefold() == b.casefold()


def _plain(path: object) -> str:
    p = str(path)
    if p.startswith("\\\\?\\UNC\\"):
        return "\\\\" + p[8:]
    return p[4:] if p.startswith("\\\\?\\") else p


def _reason(exc: BaseException) -> str:
    if isinstance(exc, OSError) and exc.strerror:
        return f"{exc.strerror}: {_plain(exc.filename)}" if exc.filename else exc.strerror
    return str(exc) or type(exc).__name__


def _target_of(parent: str, arcname: str) -> str:
    return ntpath.join(parent, *arcname.rstrip("/").split("/"))


def _target_problem(path: str, target: str) -> str | None:
    if not ntpath.basename(norm(path)):
        return "a whole drive can't be moved"
    if is_within(target, path):
        return INSIDE
    if os.path.lexists(extended(target)):
        return f"already exists at the destination: {target}"
    return None


def _existing_ancestor(path: str) -> str | None:
    """`path` or its nearest parent that exists; None if not even the drive or share is there."""
    p = norm(path)
    while not os.path.lexists(extended(p)):
        up = ntpath.dirname(p)
        if up == p:
            return None
        p = up
    return p


def _destination_problem(dest_root: str) -> str | None:
    """The destination folder must exist or be creatable: its nearest existing parent is a folder."""
    existing = _existing_ancestor(dest_root)
    if existing is None:
        drive = ntpath.splitdrive(norm(dest_root))[0]
        root = drive if drive.startswith("\\\\") else drive + "\\"  # \\host\share or C:\
        return f"{root} doesn't exist"
    if not os.path.isdir(extended(existing)):
        return f"{existing} is not a folder"
    return None


# ---- space ------------------------------------------------------------------
def _gb(n: float) -> str:
    return f"{n / _GB:.1f}"


def _no_space(need: int, free: int, margin: int) -> str:
    return (f"not enough space at the destination: needs {_gb(need)} GB, {_gb(free)} GB free "
            f"(keeping {_gb(margin)} GB spare)")


def _free_bytes(dest_root: str) -> int:
    return shutil.disk_usage(extended(_existing_ancestor(dest_root) or dest_root)).free


def _check_space(ctx: Context, dest_root: str, size: int) -> None:
    margin = ctx.config.zip_margin_bytes
    try:
        free = _free_bytes(dest_root)
    except OSError as exc:
        raise ItemRefused(f"free space at the destination can't be checked: {_reason(exc)}") from None
    if size + margin > free:
        raise ItemRefused(_no_space(size, free, margin))


# ---- preflight --------------------------------------------------------------
def preflight_move(ctx: Context, paths: list[str], destination: str | None,
                   sizes: dict[str, int] | None = None) -> None:
    """The destination resolves and exists (or can be created); per item: no target there yet, the target
    not inside the item, no links or cloud-only files inside; room at the destination for Σ size + margin
    (items renamed on one drive need none). `sizes` (from `collect`) are the sizes to plan for."""
    top = top_level_only(list(paths))
    try:
        dest_root = resolve(ctx.config, destination)
    except DestinationError as exc:
        raise PreflightError([Problem("", UNAVAILABLE + str(exc))]) from None
    problem = _destination_problem(dest_root)
    if problem:
        raise PreflightError([Problem("", UNAVAILABLE + problem)])
    if sizes is None or any(p not in sizes for p in top):
        sizes = measure_sizes(ctx, top)
    problems: list[Problem] = []
    need, copies = 0, False
    for p in top:
        target = mirror_path(p, dest_root)
        reason = _target_problem(p, target)
        if reason:
            problems.append(Problem(p, reason))
            continue
        try:
            tree = walk(p, strict=False)
        except (OSError, ValueError):
            continue  # missing: the common checks report it
        if tree.unsafe:
            problems.append(Problem(p, HAS_LINKS))
            continue
        if not same_drive(p, target):
            need, copies = need + sizes[p], True
    if copies:
        margin = ctx.config.zip_margin_bytes
        try:
            free = _free_bytes(dest_root)
        except OSError as exc:
            problems.append(Problem("", f"free space at the destination can't be checked: {_reason(exc)}"))
        else:
            if need + margin > free:
                problems.append(Problem("", _no_space(need, free, margin)))
    if problems:
        raise PreflightError(problems)


def _preflight_move_job(ctx: Context, paths: list[str], destination: str | None) -> list[str]:
    return collect(ctx, paths, lambda c, top, sizes: preflight_move(c, top, destination, sizes))


# ---- copying ----------------------------------------------------------------
def _sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def copy_verified(src: str, dst: str, progress: Callable[[int], None], cancel: Event) -> None:
    """Copy the file `src` to `dst` through `<dst>.partial`: sha256 of what was read, the partial read back
    from disk and compared, timestamps and attributes copied, then renamed to `dst`.

    Never overwrites: FileExistsError if `dst` or `<dst>.partial` exists. `progress(bytes_copied)`;
    raises Cancelled when `cancel` is set, VerifyError when the copy or the source doesn't check out.
    On any failure the partial is removed again."""
    name = ntpath.basename(norm(_plain(dst)))
    source, partial, final = extended(src), extended(dst) + PARTIAL, extended(dst)
    before = os.stat(source)
    digest, done = hashlib.sha256(), 0
    out = open(partial, "xb")  # "x": never an existing file, so the cleanup only removes our own
    try:
        with out:
            with open(source, "rb") as f:
                while chunk := f.read(_CHUNK):
                    if cancel.is_set():
                        raise Cancelled()
                    out.write(chunk)
                    digest.update(chunk)
                    done += len(chunk)
                    progress(done)
            out.flush()
            os.fsync(out.fileno())
        after = os.stat(source)
        if done != after.st_size or (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise VerifyError(f"changed while it was being copied: {name}")
        if _sha256(partial) != digest.hexdigest():
            raise VerifyError(f"the copy doesn't match the original: {name}")
        shutil.copystat(source, partial)
        os.rename(partial, final)  # fails rather than replacing an existing file
    except BaseException:
        remove_quietly(partial)
        raise


@dataclass
class _Made:
    """What this job created at the destination; only that is ever removed again."""

    dirs: list[str] = field(default_factory=list)  # parents before their children
    files: list[str] = field(default_factory=list)

    def undo(self) -> None:
        for f in reversed(self.files):
            remove_quietly(f)
        for d in reversed(self.dirs):
            try:
                remove(os.rmdir, extended(d))  # only if empty: never anything that isn't ours
            except OSError:
                pass


def _make_parents(folder: str, created: list[str]) -> None:
    """Create `folder` and its missing parents, recording each folder this call created."""
    missing, p = [], norm(folder)
    while not os.path.lexists(extended(p)):
        missing.append(p)
        up = ntpath.dirname(p)
        if up == p:
            break
        p = up
    for p in reversed(missing):
        try:
            os.mkdir(extended(p))
        except FileExistsError:
            if not os.path.isdir(extended(p)):
                raise
            continue  # made by someone else meanwhile: not ours to remove
        created.append(p)


def _rename(path: str, target: str) -> bool:
    """Rename the item to `target` (never onto an existing name). False if they are on different volumes."""
    try:
        os.rename(extended(path), extended(target))
    except OSError as exc:
        if getattr(exc, "winerror", None) == _ERROR_NOT_SAME_DEVICE or exc.errno == errno.EXDEV:
            return False
        raise
    return True


class _Either:
    """Set when the job is cancelled or another copy failed: the copies still running stop early."""

    def __init__(self, cancel: Event):
        self.cancel, self.failed = cancel, Event()

    def is_set(self) -> bool:
        return self.cancel.is_set() or self.failed.is_set()


class _Progress:
    """The item's byte total over copies running side by side; each reports its own file's bytes."""

    def __init__(self, report: Callable[[int], None]):
        self.report, self.total, self.lock = report, 0, threading.Lock()

    def file(self) -> Callable[[int], None]:
        last = 0

        def update(n: int) -> None:
            nonlocal last
            with self.lock:
                self.total += n - last
                last = n
                self.report(self.total)
        return update


def _copy_file(e, parent: str, progress: Callable[[int], None], stop, made: _Made, lock: threading.Lock) -> None:
    if stop.is_set():
        raise Cancelled()
    dst = _target_of(parent, e.arcname)
    copy_verified(e.path, dst, progress, stop)
    with lock:
        made.files.append(dst)
    if not unchanged(e):
        raise VerifyError(f"changed while it was being copied: {e.arcname}")


def _copy_tree(tree: Manifest, target: str, progress: Callable[[int], None], cancel: Event, made: _Made) -> None:
    parent = ntpath.dirname(norm(target))
    for d in tree.dirs:
        dst = _target_of(parent, d.arcname)
        os.mkdir(extended(dst))  # fails if it exists
        made.dirs.append(dst)
    total, lock = _Progress(progress), threading.Lock()
    small = [e for e in tree.files if e.st.st_size < SMALL_FILE]
    for e in tree.files:
        if e.st.st_size >= SMALL_FILE:
            _copy_file(e, parent, total.file(), cancel, made, lock)
    if small:
        stop = _Either(cancel)
        errors: list[BaseException] = []
        with ThreadPoolExecutor(COPY_WORKERS, thread_name_prefix="disk-copy") as pool:
            for future in [pool.submit(_copy_file, e, parent, total.file(), stop, made, lock) for e in small]:
                try:
                    future.result()
                except BaseException as exc:  # noqa: BLE001 - collected; the first real failure is raised below
                    stop.failed.set()
                    errors.append(exc)
        if errors:  # a real failure explains more than the copies it stopped
            raise next((x for x in errors if not isinstance(x, Cancelled)), errors[0])
    for d in reversed(tree.dirs):  # folder timestamps last: filling a folder changes them
        try:
            shutil.copystat(d.path, extended(_target_of(parent, d.arcname)))
        except OSError:
            pass


def _verify_source(path: str, tree: Manifest) -> None:
    """Walk the original again, last: anything added, removed or changed since it was copied fails."""
    try:
        now = walk(path, strict=True)
    except OSError as exc:
        raise VerifyError(f"the original can't be read again: {_reason(exc)}") from exc
    if now.unsafe:
        raise VerifyError(HAS_LINKS)
    if fingerprint(now) != fingerprint(tree):
        raise VerifyError("the original changed while it was being copied")


# ---- the action -------------------------------------------------------------
def move_item(ctx: Context, job: Job, path: str, progress: Callable[[int], None], cancel: Event) -> ItemResult:
    # Re-check right before moving: the target may have appeared, links too, and earlier items used space.
    try:
        dest_root = resolve(ctx.config, job.destination)
    except DestinationError as exc:
        raise ItemRefused(UNAVAILABLE + str(exc)) from None
    target = mirror_path(path, dest_root)
    reason = _target_problem(path, target)
    if reason:
        raise ItemRefused(reason)
    tree = walk(path, strict=True)
    if tree.unsafe:
        raise ItemRefused(HAS_LINKS)
    size = tree.size
    one_drive = same_drive(path, target)
    if not one_drive:
        _check_space(ctx, dest_root, size)
    if cancel.is_set():
        return ItemResult(path, False, None, size, None, CANCELLED)
    made = _Made()
    try:
        _make_parents(ntpath.dirname(norm(target)), made.dirs)
        if one_drive:
            if _rename(path, target):
                progress(size)
                return ItemResult(path, True, target, size, size, None)
            _check_space(ctx, dest_root, size)  # another volume mounted in a folder: copy after all
        _copy_tree(tree, target, progress, cancel, made)
        _verify_source(path, tree)
        if cancel.is_set():
            raise Cancelled()
    except Cancelled:
        made.undo()
        return ItemResult(path, False, None, size, None, CANCELLED)
    except (VerifyError, OSError) as exc:
        made.undo()
        return ItemResult(path, False, None, size, None, f"{_reason(exc)}; nothing was deleted")
    except BaseException:
        made.undo()
        raise
    try:
        deleted = delete_by_manifest(tree, "changed since it was copied")
    except Exception as exc:  # noqa: BLE001 - the copy exists either way: report it, never lose track of it
        update_store(ctx, path, target)
        return ItemResult(path, False, target, size, size,
                          f"copied and verified to {target}; original only partly deleted: {exc}")
    if not deleted.kept:
        return ItemResult(path, True, target, size, size, None)
    # The runner only updates the store for ok items. An untouched original stays in it.
    update_store(ctx, path if deleted.removed else None, target)
    if not deleted.removed:
        error = f"copied and verified to {target}; the original was not deleted ({deleted.reason})"
    else:
        error = (f"copied and verified to {target}; original only partly deleted: "
                 f"{deleted.kept} of {deleted.total} items kept ({deleted.reason})")
    return ItemResult(path, False, target, size, size, error)


ACTIONS["move"] = move_item
PREFLIGHT["move"] = _preflight_move_job
