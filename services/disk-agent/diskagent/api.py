"""HTTP API of the disk agent. Everything except /health needs the X-Agent-Token header."""
from __future__ import annotations

import gc
import hmac
import logging
import ntpath
import os
import shutil
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Iterator, Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import archive, destinations, mover, paths, winapi  # archive and mover register "zip" and "move"
from .classify import Rules
from .config import Config
from .duplicates import find_duplicates, mark_duplicates
from .jobs import Context, JobRunner, JobsBusy, PreflightError
from .quickwins import all_files, quick_wins
from .recyclebin import RecycleBin, RecycleBinError, WindowsRecycleBin
from .scanner import scan
from .store import FileFilter, FolderRow, History, Store

VERSION = "1"
PUBLIC_PATHS = {"/health"}
MIN_THRESHOLD_MB = 50
_REPLACE_ATTEMPTS = 50
_REPLACE_DELAY = 0.1
_EXCLUSIVE_TIMEOUT = 30.0
log = logging.getLogger(__name__)


class Gate:
    """Reader/writer gate: requests hold it shared, the scan swap takes it exclusively."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._readers = 0
        self._writer = False

    def acquire_shared(self) -> None:
        with self._cond:
            while self._writer:
                self._cond.wait()
            self._readers += 1

    def release_shared(self) -> None:
        with self._cond:
            self._readers -= 1
            self._cond.notify_all()

    @contextmanager
    def exclusive(self, timeout: float) -> Iterator[None]:
        with self._cond:
            self._writer = True  # new readers wait, so the swap cannot starve
            try:
                if not self._cond.wait_for(lambda: self._readers == 0, timeout):
                    raise TimeoutError("readers still hold the scan store")
            except BaseException:
                self._writer = False
                self._cond.notify_all()
                raise
        try:
            yield
        finally:
            with self._cond:
                self._writer = False
                self._cond.notify_all()


@dataclass
class ScanState:
    """Progress of the background scan; shared between the routes and the scan thread."""

    state: str = "idle"  # idle | scanning | hashing
    started_at: float | None = None
    progress: dict | None = None
    error: str | None = None
    job_running: bool = False  # set by the action runner (Task 6); blocks new scans
    cancel: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)
    pending_promote: bool = False  # scan-new.db is complete but could not be swapped in yet


@dataclass
class Services:
    """Collaborators shared by the routes."""

    config: Config
    bin: RecycleBin
    history: History
    scan_state: ScanState = field(default_factory=ScanState)
    gate: Gate = field(default_factory=Gate)
    _promote_lock: threading.Lock = field(default_factory=threading.Lock)
    jobs: JobRunner = field(init=False)

    def __post_init__(self) -> None:
        cfg, st = self.config, self.scan_state
        ctx = Context(config=cfg, store=self.store, history=self.history, bin=self.bin,
                      rules=Rules(cfg.scan_roots, [str(cfg.repo_dir), str(cfg.data_dir)]),
                      scan_busy=lambda: st.state in ("scanning", "hashing"), now=time.time)

        def set_job_running(busy: bool) -> None:
            with st.lock:  # same lock as start_scan: a scan and a job never both start
                st.job_running = busy

        self.jobs = JobRunner(ctx, on_busy=set_job_running)

    @property
    def scan_db(self) -> Path:
        return self.config.data_dir / "scan.db"

    def store(self) -> Store | None:
        """Open the current scan store, or None if there is none. The caller closes it.

        Every call opens its own connection, so a connection is only ever used by one thread
        and nothing keeps scan.db open between requests (os.replace can swap it on Windows).
        """
        self.promote_pending()
        self.gate.acquire_shared()
        try:
            store = Store.open(self.scan_db)
        except (OSError, sqlite3.Error):
            self.gate.release_shared()
            return None
        close, released = store.close, []

        def close_and_release() -> None:
            try:
                close()
            finally:
                if not released:
                    released.append(True)
                    self.gate.release_shared()

        store.close = close_and_release  # type: ignore[method-assign]
        return store

    def promote_pending(self) -> None:
        """Swap in a finished scan that could not replace scan.db earlier (best effort, never raises)."""
        st = self.scan_state
        new = self.config.data_dir / "scan-new.db"
        if not st.pending_promote:
            return
        with self._promote_lock:
            if not st.pending_promote:
                return
            if not new.is_file():
                st.pending_promote = False
                return
            try:
                with self.gate.exclusive(0.0):
                    os.replace(new, self.scan_db)
                st.pending_promote = False
            except (OSError, TimeoutError):
                pass  # a reader still holds scan.db; try again on the next request


class ScanRequest(BaseModel):
    threshold_mb: int | None = Field(default=None, ge=MIN_THRESHOLD_MB)


class JobRequest(BaseModel):
    action: Literal["recycle", "zip", "move"]
    paths: list[str] = Field(min_length=1)
    destination: str | None = None


class EstimateRequest(BaseModel):
    paths: list[str] = Field(min_length=1)


@contextmanager
def open_store(services: Services) -> Iterator[Store | None]:
    store = services.store()
    try:
        yield store
    finally:
        if store is not None:
            store.close()


# ---- scan job ---------------------------------------------------------------
def _replace_store(services: Services, new: Path) -> bool:
    """Swap in the new scan under the exclusive gate. False if readers (or the OS) still hold scan.db."""
    for attempt in range(_REPLACE_ATTEMPTS):
        try:
            with services.gate.exclusive(_EXCLUSIVE_TIMEOUT):
                os.replace(new, services.scan_db)
            return True
        except (PermissionError, TimeoutError):
            time.sleep(_REPLACE_DELAY)  # e.g. a reader that bypassed the gate
    return False


def _discard(path: Path) -> None:
    gc.collect()  # drop a connection leaked by a failed scan, so Windows lets go of the file
    for suffix in ("", "-wal", "-shm", "-journal"):
        try:
            Path(str(path) + suffix).unlink(missing_ok=True)
        except OSError:
            pass  # Store.create clears leftovers on the next scan


def run_scan(services: Services, threshold_bytes: int) -> None:
    """Body of the scan thread: scan, find duplicates, then promote -- only if all of it succeeded."""
    cfg, st = services.config, services.scan_state
    new_path = cfg.data_dir / "scan-new.db"
    store: Store | None = None
    started = time.monotonic()
    try:
        rules = Rules(cfg.scan_roots, [str(cfg.repo_dir), str(cfg.data_dir)])
        roots = paths.top_level_only(list(cfg.scan_roots))
        log.info("scan started: roots %s, threshold %d bytes", roots, threshold_bytes)

        def on_scan(p) -> None:
            st.progress = asdict(p)

        store = scan(roots, rules, threshold_bytes, new_path, on_scan, st.cancel, time.time())
        if st.cancel.is_set():
            raise RuntimeError("Scan cancelled")
        st.state = "hashing"
        folders = (st.progress or {}).get("folders", 0)

        def on_hash(done: int, total: int) -> None:
            st.progress = {"folders": folders, "bytes": done, "current": "", "hashed_bytes": done,
                           "total_bytes": total}

        groups = find_duplicates(list(all_files(store)), on_hash, st.cancel)
        if st.cancel.is_set():
            raise RuntimeError("Scan cancelled")
        mark_duplicates(store, groups)
        files = sum(c for _, c, _ in store.type_totals())
        store.close()
        store = None
        promoted = _replace_store(services, new_path)
        if not promoted:
            st.pending_promote = True  # complete scan: kept and promoted by the next request
        log.info("scan finished in %.0f s: %d big files, %d duplicate groups%s", time.monotonic() - started,
                 files, len(groups), "" if promoted else " (swapped in on the next request)")
    except BaseException as exc:  # noqa: BLE001 - recorded for /summary, the old scan stays
        st.error = str(exc) or type(exc).__name__
        if st.cancel.is_set():
            log.info("scan cancelled")
        else:
            log.error("scan failed: %s", st.error, exc_info=True)
        if store is not None:
            store.close()
            store = None
        _discard(new_path)
    finally:
        st.progress = None
        st.state = "idle"


def start_scan(services: Services, threshold_mb: int | None) -> None:
    cfg, st = services.config, services.scan_state
    services.promote_pending()
    with st.lock:
        if st.state != "idle" or st.job_running:
            raise HTTPException(409, "a scan or job is already running")
        st.state, st.error, st.progress = "scanning", None, None
        st.pending_promote = False  # a rescan supersedes an unpromoted result
        st.started_at = time.time()
        st.cancel.clear()
        threshold = (threshold_mb or cfg.threshold_mb) * 1024 ** 2
        st.thread = threading.Thread(target=run_scan, args=(services, threshold), daemon=True,
                                     name="disk-scan")
        st.thread.start()


# ---- summary ----------------------------------------------------------------
def _drive_root(config: Config) -> str:
    return (ntpath.splitdrive(config.scan_roots[0])[0] or config.scan_roots[0]) + "\\"


def _drive_info(config: Config) -> dict:
    root = _drive_root(config)
    try:
        usage = shutil.disk_usage(root)
        return {"root": root, "total": usage.total, "used": usage.used, "free": usage.free}
    except OSError:
        return {"root": root, "total": 0, "used": 0, "free": 0}


def _summary(services: Services) -> dict:
    cfg, st = services.config, services.scan_state
    meta: dict = {}
    types: list[dict] = []
    wins: list = []
    reclaimable = 0
    with open_store(services) as store:
        if store is not None:
            meta = store.meta()
            types = [{"type": t, "bytes": s, "count": c} for t, c, s in store.type_totals()]
            reclaimable = sum(f.size for safety in ("safe", "check") for f in all_files(store, safety=safety))
            wins = [asdict(w) for w in quick_wins(store, time.time(), os.path.expanduser("~"))]
    state = st.state
    started = st.started_at if state != "idle" else meta.get("started_at")
    drive = _drive_info(cfg)
    try:
        recycle_bin, recycle_bin_error = asdict(services.bin.status(drive["root"])), None
    except RecycleBinError as exc:
        recycle_bin, recycle_bin_error = None, str(exc)
    return {
        "drive": drive,
        "scan": {
            "state": state,
            "started_at": started,
            "finished_at": meta.get("finished_at"),
            "progress": st.progress if state != "idle" else None,
            "skipped_folders": meta.get("skipped_folders", 0),
            "atime_reliable": bool(meta.get("atime_reliable", False)),
            "error": st.error,
        },
        "threshold_bytes": meta.get("threshold_bytes", cfg.threshold_bytes),
        "big_files": {"count": sum(t["count"] for t in types), "bytes": sum(t["bytes"] for t in types)},
        "reclaimable_bytes": reclaimable,
        "recycle_bin": recycle_bin,
        "recycle_bin_error": recycle_bin_error,
        "types": types,
        "quick_wins": wins,
    }


def create_app(config: Config, services: Services | None = None) -> FastAPI:
    app = FastAPI(title="Toolbox disk agent", version=VERSION)
    app.state.services = services or Services(
        config=config, bin=WindowsRecycleBin(), history=History(config.data_dir / "history.db"))
    svc: Services = app.state.services

    @app.middleware("http")
    async def require_token(request: Request, call_next):
        if request.url.path not in PUBLIC_PATHS:
            sent = request.headers.get("X-Agent-Token", "")
            if not hmac.compare_digest(sent.encode(), config.token.encode()):
                return JSONResponse({"detail": "missing or wrong agent token"}, status_code=401)
        return await call_next(request)

    @app.get("/health")
    def health():
        return {"ok": True, "version": VERSION}

    @app.post("/scan", status_code=202)
    def post_scan(body: ScanRequest | None = None):
        start_scan(svc, body.threshold_mb if body else None)
        return {"state": "scanning"}

    @app.get("/summary")
    def get_summary():
        return _summary(svc)

    @app.get("/files")
    def get_files(type: str | None = None, safety: str | None = None, folder: str | None = None,
                  q: str | None = None, min_age_days: float | None = None, dupes_only: bool = False,
                  sort: str = "size", desc: bool = True, offset: int = 0, limit: int = 100):
        flt = FileFilter(type=type, safety=safety, folder=folder, q=q, min_age_days=min_age_days,
                         dupes_only=dupes_only, sort=sort, desc=desc, offset=offset, limit=limit)
        with open_store(svc) as store:
            if store is None:
                return {"total": 0, "items": []}
            try:
                total, rows = store.files(flt)
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
        return {"total": total, "items": [asdict(r) for r in rows]}

    @app.get("/folders")
    def get_folders(path: str = ""):
        with open_store(svc) as store:
            if not path:
                roots = store.roots() if store is not None else []
                top = FolderRow("", None, "", sum(r.size for r in roots), sum(r.file_count for r in roots),
                                max((r.newest_mtime for r in roots), default=0.0),
                                sum(r.log_bytes for r in roots), "check", "")
                return {"folder": asdict(top), "children": [asdict(r) for r in roots],
                        "other_bytes": 0, "files": []}
            view = store.folder(path) if store is not None else None
        if view is None:
            raise HTTPException(404, "folder not in the last scan")
        return asdict(view)

    # ---- jobs -------------------------------------------------------------
    @app.post("/estimate")
    def post_estimate(body: EstimateRequest):
        """Expected zip sizes; read-only. Only local paths listed in the last scan are read."""
        try:
            result = archive.estimate_batch(svc.jobs.ctx, body.paths)
        except FileNotFoundError as exc:
            raise HTTPException(404, f"not found, rescan first: {exc.filename}") from exc
        except (OSError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc
        result["items"] = [asdict(e) for e in result["items"]]
        return result

    @app.post("/jobs", status_code=201)
    def post_job(body: JobRequest):
        try:
            job = svc.jobs.submit(body.action, body.paths, body.destination)
        except PreflightError as exc:
            return JSONResponse({"detail": "refused, nothing was changed",
                                 "problems": [asdict(p) for p in exc.problems]}, status_code=409)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return asdict(job)

    @app.get("/destinations")
    def get_destinations():
        return [asdict(d) for d in destinations.list_destinations(config)]

    @app.get("/jobs")
    def get_jobs(since: str | None = Query(None, max_length=64)):
        return svc.jobs.changes(since)  # whole list without `since`, then only what changed

    @app.get("/jobs/{job_id}")
    def get_job(job_id: str):
        job = svc.jobs.get(job_id)
        if job is None:
            raise HTTPException(404, "no such job")
        return asdict(job)

    @app.post("/jobs/{job_id}/cancel")
    def cancel_job(job_id: str):
        try:
            return asdict(svc.jobs.cancel(job_id))
        except KeyError:
            raise HTTPException(404, "no such job") from None

    @app.post("/recycle-bin/empty")
    def empty_recycle_bin():
        root = _drive_root(config)
        try:
            with svc.jobs.exclusive():
                svc.bin.empty(root)
                status = svc.bin.status(root)
        except JobsBusy:
            raise HTTPException(409, "a job is running, wait for it to finish") from None
        except RecycleBinError as exc:
            raise HTTPException(503, str(exc)) from exc
        return asdict(status)

    @app.get("/history")
    def get_history(limit: int = Query(200, ge=1, le=1000)):
        return [asdict(e) for e in svc.history.list(limit)]

    return app
