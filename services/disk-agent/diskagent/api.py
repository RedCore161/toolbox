"""HTTP API of the disk agent. Everything except /health needs the X-Agent-Token header."""
from __future__ import annotations

import gc
import hmac
import ntpath
import os
import shutil
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Iterator

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import paths, winapi
from .classify import Rules
from .config import Config
from .duplicates import find_duplicates, mark_duplicates
from .quickwins import all_files, quick_wins
from .recyclebin import RecycleBin, WindowsRecycleBin
from .scanner import scan
from .store import FileFilter, FolderRow, History, Store

VERSION = "1"
PUBLIC_PATHS = {"/health"}
MIN_THRESHOLD_MB = 50
_REPLACE_ATTEMPTS = 50
_REPLACE_DELAY = 0.1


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


@dataclass
class Services:
    """Collaborators shared by the routes; later tasks add the job runner."""

    config: Config
    bin: RecycleBin
    history: History
    scan_state: ScanState = field(default_factory=ScanState)

    @property
    def scan_db(self) -> Path:
        return self.config.data_dir / "scan.db"

    def store(self) -> Store | None:
        """Open the current scan store, or None if there is none. The caller closes it.

        Every call opens its own connection, so a connection is only ever used by one thread
        and nothing keeps scan.db open between requests (os.replace can swap it on Windows).
        """
        if not self.scan_db.is_file():
            return None
        try:
            return Store.open(self.scan_db)
        except (OSError, sqlite3.Error):
            return None


class ScanRequest(BaseModel):
    threshold_mb: int | None = Field(default=None, ge=MIN_THRESHOLD_MB)


@contextmanager
def open_store(services: Services) -> Iterator[Store | None]:
    store = services.store()
    try:
        yield store
    finally:
        if store is not None:
            store.close()


# ---- scan job ---------------------------------------------------------------
def _replace_store(new: Path, current: Path) -> None:
    """Atomically swap in the new scan; retries while a reader still holds the old file (Windows)."""
    for attempt in range(_REPLACE_ATTEMPTS):
        try:
            os.replace(new, current)
            return
        except PermissionError:
            if attempt == _REPLACE_ATTEMPTS - 1:
                raise
            time.sleep(_REPLACE_DELAY)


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
    try:
        rules = Rules(cfg.scan_roots, [str(cfg.repo_dir), str(cfg.data_dir)])
        roots = paths.top_level_only(list(cfg.scan_roots))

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
        store.close()
        store = None
        _replace_store(new_path, services.scan_db)
    except BaseException as exc:  # noqa: BLE001 - recorded for /summary, the old scan stays
        st.error = str(exc) or type(exc).__name__
        if store is not None:
            store.close()
            store = None
        _discard(new_path)
    finally:
        st.progress = None
        st.state = "idle"


def start_scan(services: Services, threshold_mb: int | None) -> None:
    cfg, st = services.config, services.scan_state
    with st.lock:
        if st.state != "idle" or st.job_running:
            raise HTTPException(409, "a scan or job is already running")
        st.state, st.error, st.progress = "scanning", None, None
        st.started_at = time.time()
        st.cancel.clear()
        threshold = (threshold_mb or cfg.threshold_mb) * 1024 ** 2
        st.thread = threading.Thread(target=run_scan, args=(services, threshold), daemon=True,
                                     name="disk-scan")
        st.thread.start()


# ---- summary ----------------------------------------------------------------
def _drive_info(config: Config) -> dict:
    root = (ntpath.splitdrive(config.scan_roots[0])[0] or config.scan_roots[0]) + "\\"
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
        "recycle_bin": asdict(services.bin.status(drive["root"])),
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

    return app
