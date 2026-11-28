"""Cleanup jobs: preflight checks, a one-at-a-time job queue, and the actions.

Nothing from the UI is trusted. `JobRunner.submit` runs the action's preflight before queueing, and the
worker runs it again when the job leaves the queue (an earlier job may have changed the disk or the bin).

Adding an action (Tasks 7/8) -- in the action's own module, which api.py imports so it registers:

    ACTIONS["zip"] = zip_and_replace    # (ctx, job, path, on_bytes, cancel) -> ItemResult
    PREFLIGHT["zip"] = lambda ctx, paths, destination: collect(ctx, paths, preflight_zip)

`collect` refuses while a scan runs, reduces the selection to top-level paths, runs the common checks
plus the given ones (each `check(ctx, top_level_paths, sizes)`, raising PreflightError) and raises one
PreflightError with every problem found; otherwise it returns the top-level paths. `sizes` maps each
top-level path to max(size in the scan store, size measured on disk now) -- never trust the scan alone
for space checks, things grow. A check that needs the destination is wrapped:
`collect(ctx, paths, lambda c, top, sizes: preflight_move(c, top, destination, sizes))`.
`measure_sizes(ctx, paths)` gives the same sizes outside a preflight (e.g. right before an item runs).

An action handles one top-level path. It reports progress within the item via `on_bytes(bytes_done)`,
should stop early when `cancel` is set, and may raise (the item is then recorded as failed with the
exception text). After an ok item the runner removes `path` from the scan store and, if
`ItemResult.target` is a file inside a scanned root (e.g. the zip written next to the original), adds it
(`update_store`; an action that fails after writing its target calls it itself). Every item gets a
history entry.
"""
from __future__ import annotations

import logging
import ntpath
import os
import stat
import threading
import uuid
from collections import deque
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from threading import Event
from typing import Callable, Iterator, Literal

from . import winapi
from .classify import Rules, file_type
from .config import Config
from .duplicates import refresh_groups
from .paths import extended, is_within, norm, top_level_only
from .recyclebin import BinStatus, RecycleBin, RecycleBinError
from .scanner import is_cloud_only, is_link
from .store import FileRow, FolderRow, History, HistoryEntry, Store

NOT_FOUND = "not found, rescan first"
CHANGED = "changed since the last scan, rescan first"
IN_USE = "in use by another program; close it (e.g. Outlook) and try again"
SCAN_RUNNING = "a scan is running, wait for it to finish"
IN_A_JOB = "already part of a job that hasn't finished; wait for it or cancel it"
NUKE_ON_DELETE = "the Recycle Bin is set to delete files immediately"
NOT_IN_BIN = "Windows did not put this in the Recycle Bin — it may have been deleted permanently"
BIN_MARGIN_SHARE = 0.01
BIN_MARGIN_MIN = 256 * 1024 ** 2
MTIME_SLACK = 2.0  # FAT and network shares round timestamps
JOBS_KEPT = 50
REMOVALS_KEPT = 500  # trimmed job ids remembered for deltas; an older cursor gets the full list again
_GB = 1024 ** 3
log = logging.getLogger(__name__)
_ATTR_DIRECTORY = 0x10


@dataclass
class ItemResult:
    path: str
    ok: bool
    target: str | None
    before: int
    after: int | None
    error: str | None


@dataclass
class Job:
    id: str
    action: Literal["recycle", "zip", "move"]
    paths: list[str]
    destination: str | None
    state: Literal["queued", "running", "done", "failed", "cancelled"]
    done_bytes: int
    total_bytes: int
    current: str
    results: list[ItemResult]
    created_at: float
    finished_at: float | None


@dataclass
class Problem:
    path: str  # "" for a problem with the whole batch
    reason: str


class PreflightError(Exception):
    def __init__(self, problems: list[Problem]):
        self.problems = list(problems)
        super().__init__("; ".join(f"{p.path or 'batch'}: {p.reason}" for p in self.problems))


class JobsBusy(Exception):
    """A job is queued or running."""


@dataclass
class Context:
    config: Config
    store: Callable[[], Store | None]  # opens the current scan store (caller closes it) or None
    history: History
    bin: RecycleBin
    rules: Rules
    scan_busy: Callable[[], bool]
    now: Callable[[], float]


# ---- preflight --------------------------------------------------------------
def stored_sizes(ctx: Context, items: list[str]) -> dict[str, int]:
    """Size of each path according to the scan store (0 if unknown)."""
    store = ctx.store()
    if store is None:
        return {p: 0 for p in items}
    try:
        rows = {p: store.lookup(p) for p in items}
    finally:
        store.close()
    return {p: r.size if r is not None else 0 for p, r in rows.items()}


def _refuse_while_scanning(ctx: Context) -> None:
    if ctx.scan_busy():
        raise PreflightError([Problem("", SCAN_RUNNING)])


def _attrs(st: os.stat_result) -> int:
    return getattr(st, "st_file_attributes", 0)


def _is_dir(st: os.stat_result) -> bool:
    attrs = _attrs(st)
    return bool(attrs & _ATTR_DIRECTORY) if attrs else stat.S_ISDIR(st.st_mode)


def _walk(folder: str, check_locks: bool) -> tuple[int, bool]:
    """(bytes, a file is locked) for a folder, counted like the scanner does it: long-path safe,
    junctions and symlinks not followed, cloud-only files skipped. Stops at the first locked file."""
    total = 0
    stack = [extended(folder)]
    while stack:
        try:
            it = os.scandir(stack.pop())
        except OSError:
            continue  # unreadable folders already make the folder "keep" in the scan
        with it:
            for entry in it:
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                attrs = _attrs(st)
                if is_link(attrs, st):
                    continue
                if _is_dir(st):
                    stack.append(entry.path)
                    continue
                if is_cloud_only(attrs):
                    continue
                total += st.st_size
                if check_locks and winapi.is_locked(entry.path):
                    return total, True
    return total, False


def _disk_size(path: str) -> int:
    """Bytes of the item on disk now, as the scanner would count them (0 if missing, a link or cloud-only)."""
    try:
        st = os.stat(extended(path), follow_symlinks=False)
    except (OSError, ValueError):
        return 0
    attrs = _attrs(st)
    if is_link(attrs, st):
        return 0
    if _is_dir(st):
        return _walk(path, check_locks=False)[0]
    return 0 if is_cloud_only(attrs) else st.st_size


def measure_sizes(ctx: Context, items: list[str]) -> dict[str, int]:
    """max(size in the scan store, size on disk now) for each path: grown items are never underestimated."""
    stored = stored_sizes(ctx, items)
    return {p: max(stored[p], _disk_size(p)) for p in items}


def _item_check(ctx: Context, path: str, row: FileRow | FolderRow | None, scanned: bool) -> tuple[str | None, int]:
    """(problem or None, bytes measured on disk)."""
    try:
        st = os.stat(extended(path), follow_symlinks=False)
    except (OSError, ValueError):
        return NOT_FOUND, 0
    if not scanned:
        return NOT_FOUND, 0
    attrs, is_dir = _attrs(st), _is_dir(st)
    if is_link(attrs, st) or (not is_dir and is_cloud_only(attrs)):
        return CHANGED, 0  # the scan never lists these, so the item was replaced since
    if row is None or isinstance(row, FolderRow) != is_dir:
        return CHANGED, 0
    if not is_dir and (st.st_size != row.size or abs(st.st_mtime - row.mtime) > MTIME_SLACK):
        return CHANGED, st.st_size
    safety = ctx.rules.classify_folder(path) if is_dir else ctx.rules.classify_file(path, st.st_mtime, ctx.now())
    if safety.tag == "keep":
        return f"protected: {safety.reason}", 0
    if row.safety == "keep":
        return f"protected: {row.reason}", 0
    size, locked = _walk(path, check_locks=True) if is_dir else (st.st_size, winapi.is_locked(path))
    return (IN_USE if locked else None), size


def _inspect(ctx: Context, top: list[str]) -> tuple[list[Problem], dict[str, int]]:
    """Common problems of the top-level paths and their sizes (max of stored and measured)."""
    store = ctx.store()
    if store is None:
        rows: dict[str, FileRow | FolderRow | None] = {p: None for p in top}
    else:
        try:
            rows = {p: store.lookup(p) for p in top}
        finally:
            store.close()  # the disk checks below may take a while; don't hold the scan store
    problems, sizes = [], {}
    for p in top:
        reason, measured = _item_check(ctx, p, rows[p], store is not None)
        row = rows[p]
        sizes[p] = max(row.size if row is not None else 0, measured)
        if reason:
            problems.append(Problem(p, reason))
    return problems, sizes


def preflight_common(ctx: Context, paths: list[str]) -> list[str]:
    """Checks every action needs. Returns the top-level paths or raises PreflightError (all problems)."""
    _refuse_while_scanning(ctx)
    top = top_level_only(list(paths))
    problems, _ = _inspect(ctx, top)
    if problems:
        raise PreflightError(problems)
    return top


def _gb(n: int) -> str:
    return f"{n / _GB:.1f}"


def _drive_root(path: str) -> str:
    return ntpath.splitdrive(norm(path))[0] + "\\"


def bin_margin(capacity: int) -> int:
    """Bytes the Recycle Bin must keep free besides what is sent. Sizes are logical; folders of many small
    files take more on disk, and a bin that overflows makes Windows delete or evict without asking."""
    return max(int(capacity * BIN_MARGIN_SHARE), BIN_MARGIN_MIN)


def _bin_free(status: BinStatus) -> int:
    return max(0, status.capacity - status.bytes)


def _bigger_than_bin(status: BinStatus) -> str:
    return f"bigger than the whole Recycle Bin ({_gb(status.capacity)} GB); use Zip & replace or Move instead"


def _no_room(status: BinStatus, margin: int) -> str:
    return (f"doesn't fit in the Recycle Bin: {_gb(_bin_free(status))} GB free of {_gb(status.capacity)} GB, "
            f"and {_gb(margin)} GB must stay spare; empty it first")


def _bin_status(ctx: Context, root: str) -> BinStatus:
    try:
        return ctx.bin.status(root)
    except RecycleBinError as exc:
        raise RecycleBinError(f"the Recycle Bin can't be checked right now: {exc}") from exc


def preflight_recycle(ctx: Context, paths: list[str], sizes: dict[str, int] | None = None) -> None:
    """The bin must exist, keep what it gets, and hold every item without evicting older ones.

    `sizes` (from `collect`) must not be smaller than what is on disk; measured here when not given."""
    top = top_level_only(list(paths))
    if sizes is None or any(p not in sizes for p in top):
        sizes = measure_sizes(ctx, top)
    by_drive: dict[str, list[str]] = {}
    for p in top:
        by_drive.setdefault(_drive_root(p), []).append(p)
    problems: list[Problem] = []
    for root, items in by_drive.items():
        try:
            status = _bin_status(ctx, root)
        except RecycleBinError as exc:
            problems.append(Problem("", str(exc)))
            continue
        if status.nuke_on_delete:
            problems += [Problem(p, NUKE_ON_DELETE) for p in items]
            continue
        margin = bin_margin(status.capacity)
        fitting = 0
        for p in items:
            if sizes[p] + margin > status.capacity:
                problems.append(Problem(p, _bigger_than_bin(status)))
            else:
                fitting += sizes[p]
        if fitting and fitting + margin > _bin_free(status):
            problems.append(Problem("", _no_room(status, margin)))
    if problems:
        raise PreflightError(problems)


Check = Callable[[Context, list[str], dict[str, int]], object]


def collect(ctx: Context, paths: list[str], *checks: Check) -> list[str]:
    """The common checks plus an action's own; one PreflightError listing every problem."""
    _refuse_while_scanning(ctx)
    top = top_level_only(list(paths))
    problems, sizes = _inspect(ctx, top)
    for check in checks:
        try:
            check(ctx, top, sizes)
        except PreflightError as exc:
            problems += [p for p in exc.problems if p not in problems]
    if problems:
        raise PreflightError(problems)
    return top


def _preflight_recycle_job(ctx: Context, paths: list[str], destination: str | None) -> list[str]:
    return collect(ctx, paths, preflight_recycle)


# ---- actions ----------------------------------------------------------------
class ItemRefused(Exception):
    """An item that passed preflight can't be done safely right now; the reason is the message."""


def recycle_item(ctx: Context, job: Job, path: str, on_bytes: Callable[[int], None], cancel: Event) -> ItemResult:
    # Re-check right before sending: the item may have grown and earlier items have filled the bin.
    # Windows would otherwise silently delete an item that doesn't fit, or evict older bin items.
    size = measure_sizes(ctx, [path])[path]
    root = _drive_root(path)
    status = _bin_status(ctx, root)
    if status.nuke_on_delete:
        raise ItemRefused(NUKE_ON_DELETE)
    margin = bin_margin(status.capacity)
    if size + margin > status.capacity:
        raise ItemRefused(_bigger_than_bin(status))
    if size + margin > _bin_free(status):
        raise ItemRefused(_no_room(status, margin))
    ctx.bin.send(path)
    on_bytes(size)
    problem = _not_in_bin(ctx, root, status)
    if problem is None:
        return ItemResult(path, True, None, size, None, None)
    log.error("recycle %s: %s", path, problem)
    if not os.path.lexists(extended(path)):
        update_store(ctx, path, None)  # gone either way; the runner only updates the store for ok items
    return ItemResult(path, False, None, size, None, problem)


def _not_in_bin(ctx: Context, root: str, before: BinStatus) -> str | None:
    """Did the bin grow by what was just sent? Windows deletes permanently, without telling, what its
    bin won't take."""
    try:
        after = ctx.bin.status(root)
    except RecycleBinError as exc:
        return (f"sent to the Recycle Bin, but the bin can't be checked: {exc}; "
                "look in the Recycle Bin before emptying it")
    if after.bytes <= before.bytes and after.count <= before.count:
        return NOT_IN_BIN
    return None


ACTIONS: dict[str, Callable[[Context, Job, str, Callable[[int], None], Event], ItemResult]] = {
    "recycle": recycle_item,
}
PREFLIGHT: dict[str, Callable[[Context, list[str], str | None], list[str]]] = {
    "recycle": _preflight_recycle_job,
}


# ---- runner -----------------------------------------------------------------
@dataclass(frozen=True)
class _Seen:
    """What a poll last saw of a job: the fields that change while it runs, and how many results it had."""
    state: str
    done_bytes: int
    current: str
    finished_at: float | None
    results: int

    @staticmethod
    def of(job: Job) -> _Seen:
        state = job.state  # first: the worker appends a result before it moves the state on
        return _Seen(state, job.done_bytes, job.current, job.finished_at, len(job.results))

    def fields(self) -> dict:
        return {"state": self.state, "done_bytes": self.done_bytes, "current": self.current,
                "finished_at": self.finished_at}


class JobRunner:
    """FIFO job queue with one worker thread. `on_busy(bool)` reports whether jobs are queued or running."""

    def __init__(self, ctx: Context, on_busy: Callable[[bool], None] = lambda busy: None):
        self.ctx = ctx
        self._on_busy = on_busy
        self._lock = threading.Lock()
        self._wake = threading.Condition(self._lock)
        self._jobs: dict[str, Job] = {}  # insertion order = submission order
        self._queue: deque[Job] = deque()
        self._cancels: dict[str, Event] = {}
        self._sizes: dict[str, dict[str, int]] = {}
        self._holds = 0  # submissions in preflight and exclusive operations
        self._exclusive = False
        self._running: Job | None = None
        self._worker: threading.Thread | None = None
        # Change tracking for `changes()`. Jobs change outside the lock (the worker reports progress all the
        # time), so changes are noticed when someone asks, by comparing each job with what was last seen.
        self._epoch = uuid.uuid4().hex[:8]  # a cursor from an earlier agent run never matches
        self._rev = 0
        self._seen: dict[str, _Seen] = {}
        self._born: dict[str, int] = {}  # rev at which a job was first seen
        self._changed: dict[str, int] = {}  # rev of a job's last seen change
        self._result_revs: dict[str, list[int]] = {}  # rev at which each of its results was first seen
        self._removed: deque[tuple[int, str]] = deque()  # (rev, id) of trimmed jobs
        self._removed_floor = 0  # removals at or before this rev are forgotten

    # ---- public -------------------------------------------------------
    def submit(self, action: str, paths: list[str], destination: str | None = None) -> Job:
        if action not in ACTIONS or action not in PREFLIGHT:
            raise ValueError(f"unknown action: {action}")
        with self._lock:
            self._refuse_unfinished(paths)  # fail fast, before the slow checks
            self._holds += 1  # mark busy before the scan check, so no scan can start in between
            self._report()
        try:
            top = PREFLIGHT[action](self.ctx, paths, destination)
            sizes = measure_sizes(self.ctx, top)
            job = Job(uuid.uuid4().hex, action, top, destination, "queued", 0, sum(sizes.values()), "", [],
                      self.ctx.now(), None)  # type: ignore[arg-type]
            with self._lock:
                self._refuse_unfinished(top)  # again: another submit may have queued them meanwhile
                self._jobs[job.id] = job
                self._cancels[job.id] = Event()
                self._sizes[job.id] = sizes
                self._queue.append(job)
                self._trim()
                self._start_worker()
                self._wake.notify_all()
            log.info("job %s %s queued: %d items, %d bytes, destination %s", job.id, action, len(top),
                     job.total_bytes, destination)
            return job
        finally:
            with self._lock:
                self._holds -= 1
                self._report()

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            return self._jobs.get(job_id)

    def list(self) -> list[Job]:
        with self._lock:
            return list(reversed(self._jobs.values()))[:JOBS_KEPT]

    def changes(self, since: str | None) -> dict:
        """The job list for polling. Without a usable cursor: {"cursor", "full": True, "jobs": [...]}, newest
        first. With the cursor of an earlier answer: {"cursor", "full": False, "added": [whole new jobs],
        "updated": [{id, state, done_bytes, current, finished_at, results_added}], "removed": [ids]}.
        A cursor from another agent run, from the future or older than the remembered removals gets the full
        list again, so a client can always just apply what it gets."""
        with self._lock:
            self._observe()
            cursor = f"{self._epoch}:{self._rev}"
            jobs = list(reversed(self._jobs.values()))
            rev = self._since(since)
            if rev is None:
                return {"cursor": cursor, "full": True, "jobs": [self._whole(j) for j in jobs]}
            return {
                "cursor": cursor, "full": False,
                "added": [self._whole(j) for j in jobs if self._born[j.id] > rev],
                "updated": [self._update(j, rev) for j in jobs
                            if self._born[j.id] <= rev < self._changed[j.id]],
                "removed": [job_id for r, job_id in self._removed if r > rev],
            }

    def cancel(self, job_id: str) -> Job:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise KeyError(job_id)
            if job.state == "queued":
                self._queue.remove(job)
                job.state, job.finished_at = "cancelled", self.ctx.now()
                self._report()
            elif job.state == "running":
                self._cancels[job_id].set()
            return job

    def busy(self) -> bool:
        with self._lock:
            return self._busy()

    @contextmanager
    def exclusive(self) -> Iterator[None]:
        """Run something (Empty Recycle Bin) only while no job runs, and keep jobs from starting meanwhile."""
        with self._lock:
            if self._busy():
                raise JobsBusy()
            self._exclusive = True
            self._holds += 1
            self._report()
        try:
            yield
        finally:
            with self._lock:
                self._exclusive = False
                self._holds -= 1
                self._report()
                self._wake.notify_all()

    # ---- internals (lock held) ----------------------------------------
    def _busy(self) -> bool:
        return self._holds > 0 or bool(self._queue) or self._running is not None

    def _report(self) -> None:
        self._on_busy(self._busy())

    def _refuse_unfinished(self, paths: list[str]) -> None:
        """PreflightError for each path that is, holds or lies inside an item of a queued or running job."""
        busy = [p for j in [*self._queue, self._running] if j is not None for p in j.paths]
        problems = [Problem(p, IN_A_JOB) for p in dict.fromkeys(paths)
                    if any(is_within(p, b) or is_within(b, p) for b in busy)]
        if problems:
            raise PreflightError(problems)

    def _trim(self) -> None:
        finished = [j.id for j in self._jobs.values() if j.state not in ("queued", "running")]
        for job_id in finished[:max(0, len(self._jobs) - JOBS_KEPT)]:
            del self._jobs[job_id]
            if self._seen.pop(job_id, None) is None:
                continue  # never reported, so no client needs to hear it is gone
            for d in (self._born, self._changed, self._result_revs):
                d.pop(job_id, None)
            self._rev += 1
            self._removed.append((self._rev, job_id))
            while len(self._removed) > REMOVALS_KEPT:
                self._removed_floor = self._removed.popleft()[0]

    def _observe(self) -> None:
        """Give every job that changed since it was last seen the next rev. State is read before the results:
        the worker appends a result before it moves the state on, so a finished state comes with all of them."""
        rev = self._rev + 1
        for job in self._jobs.values():
            seen = _Seen.of(job)
            if self._seen.get(job.id) == seen:
                continue
            revs = self._result_revs.setdefault(job.id, [])
            if job.id not in self._seen or seen.results < len(revs):  # new, or results replaced: send it whole
                self._born[job.id] = rev
                revs.clear()
            revs.extend([rev] * (seen.results - len(revs)))
            self._seen[job.id] = seen
            self._changed[job.id] = rev
            self._rev = rev

    def _since(self, since: str | None) -> int | None:
        epoch, _, rev = (since or "").partition(":")
        if epoch != self._epoch or not rev.isdigit():
            return None
        n = int(rev)
        return n if self._removed_floor <= n <= self._rev else None

    def _whole(self, job: Job) -> dict:
        seen = self._seen[job.id]
        d = asdict(job)
        d.update(seen.fields(), results=d["results"][:seen.results])
        return d

    def _update(self, job: Job, since: int) -> dict:
        seen = self._seen[job.id]
        revs = self._result_revs[job.id]
        added = [asdict(r) for r, rev in zip(job.results, revs) if rev > since]
        return {"id": job.id, **seen.fields(), "results_added": added}

    def _start_worker(self) -> None:
        if self._worker is None:
            self._worker = threading.Thread(target=self._work, daemon=True, name="disk-jobs")
            self._worker.start()

    # ---- worker -------------------------------------------------------
    def _work(self) -> None:
        while True:
            with self._lock:
                while not self._queue or self._exclusive:
                    self._wake.wait()
                job = self._queue.popleft()
                job.state = "running"
                self._running = job
            try:
                self._run(job)
            except Exception as exc:  # noqa: BLE001 - a runner bug must not kill the queue
                log.exception("job %s %s crashed", job.id, job.action)
                job.results.append(ItemResult(job.current, False, None, 0, None, str(exc) or type(exc).__name__))
                job.state = "failed"  # after the result: a reader that sees the state also sees the result
            finally:
                job.current = ""
                if job.finished_at is None:
                    job.finished_at = self.ctx.now()
                with self._lock:
                    self._running = None
                    self._cancels.pop(job.id, None)
                    self._sizes.pop(job.id, None)
                    self._report()

    def _run(self, job: Job) -> None:
        cancel, sizes = self._cancels[job.id], self._sizes[job.id]
        try:
            PREFLIGHT[job.action](self.ctx, job.paths, job.destination)
        except PreflightError as exc:
            job.results = [ItemResult(p.path, False, None, sizes.get(p.path, 0), None, p.reason)
                           for p in exc.problems]
            job.state = "failed"
            log.warning("job %s %s refused when it started: %s", job.id, job.action, exc)
            return
        action = ACTIONS[job.action]
        for path in job.paths:
            if cancel.is_set():
                break
            job.current = path
            base, size = job.done_bytes, sizes.get(path, 0)

            def on_bytes(n: int, base: int = base) -> None:
                job.done_bytes = base + max(0, n)

            try:
                result = action(self.ctx, job, path, on_bytes, cancel)
            except Exception as exc:  # noqa: BLE001 - recorded per item; the job goes on
                result = ItemResult(path, False, None, size, None, str(exc) or type(exc).__name__)
            job.results.append(result)
            job.done_bytes = base + size
            _log_result(job, result)
            if result.ok:
                update_store(self.ctx, result.path, result.target)
            try:
                self.ctx.history.add(HistoryEntry(self.ctx.now(), job.id, job.action, path, result.target,
                                                  result.before, result.after, result.ok, result.error))
            except Exception:  # noqa: BLE001 - the item is done either way; its result stays as it is
                log.exception("job %s: history entry for %s could not be written", job.id, path)
        if cancel.is_set():
            job.state = "cancelled"
        elif job.results and not any(r.ok for r in job.results):
            job.state = "failed"
        else:
            job.state = "done"
        log.info("job %s %s: %s", job.id, job.action, job.state)


def _log_result(job: Job, r: ItemResult) -> None:
    if r.ok:
        log.info("job %s: %s %s -> %s: ok (%s -> %s bytes)", job.id, job.action, r.path, r.target, r.before, r.after)
    else:
        log.warning("job %s: %s %s -> %s: failed: %s", job.id, job.action, r.path, r.target, r.error)


# ---- scan store upkeep --------------------------------------------------------
def update_store(ctx: Context, path: str | None, target: str | None) -> None:
    """Keep the scan store in step with the disk after an item: `path` (if given) is gone, `target`
    (a file, if given) exists.

    Opens and closes the store itself (never call it while holding one). A failure here only makes the
    store stale; the next preflight refuses stale items ("rescan first")."""
    try:
        store = ctx.store()
    except Exception:  # noqa: BLE001
        log.exception("scan store could not be opened to record %s / %s", path, target)
        return
    if store is None:
        return
    try:
        if path:
            groups = store.apply_removed(path)
            if groups:  # a removed copy can leave the last copy tagged as a "safe" duplicate
                refresh_groups(store, groups, lambda row: _rule_tag(ctx, row))
        if target:
            added = _added_row(ctx, store, target)
            if added is not None:
                store.apply_added(added)
    except Exception:  # noqa: BLE001
        log.exception("scan store could not be updated for %s / %s (it is stale until the next scan)", path, target)
    finally:
        store.close()


def _rule_tag(ctx: Context, row: FileRow) -> tuple[str, str]:
    safety = ctx.rules.classify_file(row.path, row.mtime, ctx.now())
    return safety.tag, safety.reason


def _added_row(ctx: Context, store: Store, target: str) -> FileRow | None:
    if not any(is_within(target, root) for root in store.meta().get("roots", [])):
        return None
    try:
        st = os.stat(extended(target))
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    safety = ctx.rules.classify_file(target, st.st_mtime, ctx.now())
    return FileRow(target, st.st_size, st.st_mtime, st.st_atime, file_type(target), safety.tag, safety.reason)
