"""SQLite scan store (files, folders, meta) and the action history."""
import json
import ntpath
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from diskagent import paths

MAX_LIMIT = 500
_SORT_COLUMNS = {"size": "size", "mtime": "mtime", "atime": "atime", "path": "key"}


@dataclass
class FileRow:
    path: str
    size: int
    mtime: float
    atime: float
    type: str
    safety: str
    reason: str
    dup_group: int | None = None


@dataclass
class FolderRow:
    path: str
    parent: str | None
    name: str
    size: int
    file_count: int
    newest_mtime: float
    log_bytes: int
    safety: str
    reason: str


@dataclass
class FileFilter:
    type: str | None = None
    safety: str | None = None
    folder: str | None = None
    q: str | None = None
    min_age_days: float | None = None
    dupes_only: bool = False
    sort: str = "size"
    desc: bool = True
    offset: int = 0
    limit: int = 100


@dataclass
class FolderView:
    folder: FolderRow
    children: list[FolderRow]
    other_bytes: int
    files: list[FileRow]


@dataclass
class HistoryEntry:
    at: float
    job_id: str
    action: str
    path: str
    target: str | None
    before_bytes: int
    after_bytes: int | None
    ok: bool
    error: str | None


_SCHEMA = """
CREATE TABLE files (
    key TEXT PRIMARY KEY, path TEXT NOT NULL, dir_key TEXT NOT NULL,
    size INTEGER NOT NULL, mtime REAL NOT NULL, atime REAL NOT NULL,
    type TEXT NOT NULL, safety TEXT NOT NULL, reason TEXT NOT NULL, dup_group INTEGER);
CREATE INDEX files_size ON files(size);
CREATE INDEX files_dir ON files(dir_key);
CREATE TABLE folders (
    key TEXT PRIMARY KEY, path TEXT NOT NULL, parent_key TEXT, name TEXT NOT NULL,
    size INTEGER NOT NULL, file_count INTEGER NOT NULL, newest_mtime REAL NOT NULL,
    log_bytes INTEGER NOT NULL, safety TEXT NOT NULL, reason TEXT NOT NULL,
    parent TEXT);
CREATE INDEX folders_parent ON folders(parent_key);
CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);
"""

_FILE_COLS = "path, size, mtime, atime, type, safety, reason, dup_group"
_FOLDER_COLS = "path, parent, name, size, file_count, newest_mtime, log_bytes, safety, reason"


def _subtree_bounds(k: str) -> tuple[str, str]:
    """[lo, hi) key range holding everything strictly below folder key k."""
    prefix = k if k.endswith("\\") else k + "\\"
    return prefix, prefix[:-1] + chr(ord("\\") + 1)


def _ancestors(path: str) -> Iterator[str]:
    """Normalised ancestor folder paths of path, nearest first."""
    p = paths.norm(path)
    while True:
        parent = ntpath.dirname(p)
        if not parent or parent == p:
            return
        yield parent
        p = parent


class Store:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(str(self.path), check_same_thread=False)

    @classmethod
    def create(cls, path: Path) -> "Store":
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        for suffix in ("", "-wal", "-shm", "-journal"):
            Path(str(path) + suffix).unlink(missing_ok=True)
        store = cls(path)
        store._db.executescript(_SCHEMA)
        store._db.commit()
        return store

    @classmethod
    def open(cls, path: Path) -> "Store":
        if not Path(path).exists():
            raise FileNotFoundError(path)
        return cls(path)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    # ---- writes -------------------------------------------------------
    def add_files(self, rows: list[FileRow]) -> None:
        data = [(paths.key(r.path), r.path, paths.key(ntpath.dirname(paths.norm(r.path))),
                 r.size, r.mtime, r.atime, r.type, r.safety, r.reason, r.dup_group)
                for r in rows]
        with self._lock:
            self._db.executemany("INSERT OR REPLACE INTO files VALUES (?,?,?,?,?,?,?,?,?,?)", data)
            self._db.commit()

    def add_folders(self, rows: list[FolderRow]) -> None:
        data = [(paths.key(r.path), r.path, paths.key(r.parent) if r.parent else None, r.name,
                 r.size, r.file_count, r.newest_mtime, r.log_bytes, r.safety, r.reason, r.parent)
                for r in rows]
        with self._lock:
            self._db.executemany("INSERT OR REPLACE INTO folders VALUES (?,?,?,?,?,?,?,?,?,?,?)", data)
            self._db.commit()

    def set_meta(self, **kv) -> None:
        with self._lock:
            self._db.executemany("INSERT OR REPLACE INTO meta VALUES (?,?)",
                                 [(k, json.dumps(v)) for k, v in kv.items()])
            self._db.commit()

    def _adjust_ancestors(self, path: str, d_size: int, d_count: int, mtime: float | None = None,
                          d_log: int = 0) -> None:
        for anc in _ancestors(path):
            self._db.execute(
                "UPDATE folders SET size = MAX(0, size + ?), file_count = MAX(0, file_count + ?),"
                " newest_mtime = MAX(newest_mtime, ?), log_bytes = MAX(0, log_bytes + ?) WHERE key = ?",
                (d_size, d_count, mtime or 0.0, d_log, paths.key(anc)))

    def apply_removed(self, path: str) -> set[int]:
        """The file or folder is gone. Returns the duplicate groups that lost a copy (re-evaluate them)."""
        k = paths.key(path)
        with self._lock:
            folder = self._db.execute("SELECT size, file_count, log_bytes FROM folders WHERE key=?",
                                      (k,)).fetchone()
            if folder:
                size, count, log = folder
                lo, hi = _subtree_bounds(k)
                groups = {g for (g,) in self._db.execute(
                    "SELECT DISTINCT dup_group FROM files WHERE key>=? AND key<? AND dup_group IS NOT NULL",
                    (lo, hi))}
                self._db.execute("DELETE FROM folders WHERE key=? OR (key>=? AND key<?)", (k, lo, hi))
                self._db.execute("DELETE FROM files WHERE key>=? AND key<?", (lo, hi))
            else:
                file = self._db.execute("SELECT size, type, dup_group FROM files WHERE key=?", (k,)).fetchone()
                if not file:
                    return set()
                size, count = file[0], 1
                log = size if file[1] == "log" else 0
                groups = {file[2]} if file[2] is not None else set()
                self._db.execute("DELETE FROM files WHERE key=?", (k,))
            self._adjust_ancestors(path, -size, -count, d_log=-log)
            self._db.commit()
        return groups

    def apply_added(self, row: FileRow) -> None:
        """A file appeared (or changed). A file already in the store adjusts its folders by the difference."""
        threshold = self.meta().get("threshold_bytes", 0)
        k = paths.key(row.path)
        log = row.size if row.type == "log" else 0
        with self._lock:
            old = self._db.execute("SELECT size, type FROM files WHERE key=?", (k,)).fetchone()
            d_size, d_count, d_log = row.size, 1, log
            if old:
                d_size, d_count, d_log = row.size - old[0], 0, log - (old[0] if old[1] == "log" else 0)
            if row.size >= threshold:
                self.add_files([row])
            elif old:
                self._db.execute("DELETE FROM files WHERE key=?", (k,))
            self._adjust_ancestors(row.path, d_size, d_count, row.mtime, d_log=d_log)
            self._db.commit()

    def set_duplicates(self, groups: list[list[str]]) -> None:
        with self._lock:
            self._db.execute("UPDATE files SET dup_group = NULL")
            for gid, group in enumerate(groups, start=1):
                self._db.executemany("UPDATE files SET dup_group=? WHERE key=?",
                                     [(gid, paths.key(p)) for p in group])
            self._db.commit()

    def clear_dup_group(self, path: str) -> None:
        with self._lock:
            self._db.execute("UPDATE files SET dup_group = NULL WHERE key=?", (paths.key(path),))
            self._db.commit()

    def set_safety(self, path: str, tag: str, reason: str) -> None:
        k = paths.key(path)
        with self._lock:
            for table in ("files", "folders"):
                self._db.execute(f"UPDATE {table} SET safety=?, reason=? WHERE key=?", (tag, reason, k))
            self._db.commit()

    # ---- reads --------------------------------------------------------
    def meta(self) -> dict:
        with self._lock:
            return {k: json.loads(v) for k, v in self._db.execute("SELECT k, v FROM meta")}

    def files(self, f: FileFilter, now: float | None = None) -> tuple[int, list[FileRow]]:
        import time
        if f.sort not in _SORT_COLUMNS:
            raise ValueError(f"unknown sort: {f.sort!r}")
        now = time.time() if now is None else now
        where, args = [], []
        if f.type:
            where.append("type=?"); args.append(f.type)
        if f.safety:
            where.append("safety=?"); args.append(f.safety)
        if f.folder:
            fk = paths.key(f.folder)
            lo, hi = _subtree_bounds(fk)
            where.append("(key>=? AND key<?)"); args += [lo, hi]
        if f.q:
            where.append("instr(key, ?) > 0"); args.append(f.q.casefold())
        if f.min_age_days is not None:
            where.append("mtime < ?"); args.append(now - f.min_age_days * 86400.0)
        if f.dupes_only:
            where.append("dup_group IS NOT NULL")
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        order = f"{_SORT_COLUMNS[f.sort]} {'DESC' if f.desc else 'ASC'}, key ASC"
        limit = max(0, min(int(f.limit), MAX_LIMIT))
        with self._lock:
            total = self._db.execute(f"SELECT COUNT(*) FROM files{clause}", args).fetchone()[0]
            rows = self._db.execute(
                f"SELECT {_FILE_COLS} FROM files{clause} ORDER BY {order} LIMIT ? OFFSET ?",
                args + [limit, max(0, int(f.offset))]).fetchall()
        return total, [FileRow(*r) for r in rows]

    def lookup(self, path: str) -> FileRow | FolderRow | None:
        k = paths.key(path)
        with self._lock:
            r = self._db.execute(f"SELECT {_FILE_COLS} FROM files WHERE key=?", (k,)).fetchone()
            if r:
                return FileRow(*r)
            r = self._db.execute(f"SELECT {_FOLDER_COLS} FROM folders WHERE key=?", (k,)).fetchone()
        return FolderRow(*r) if r else None

    def dup_group(self, group: int) -> list[FileRow]:
        with self._lock:
            rows = self._db.execute(f"SELECT {_FILE_COLS} FROM files WHERE dup_group=? ORDER BY key",
                                    (group,)).fetchall()
        return [FileRow(*r) for r in rows]

    def folder(self, path: str) -> FolderView | None:
        k = paths.key(path)
        with self._lock:
            r = self._db.execute(f"SELECT {_FOLDER_COLS} FROM folders WHERE key=?", (k,)).fetchone()
            if not r:
                return None
            kids = self._db.execute(
                f"SELECT {_FOLDER_COLS} FROM folders WHERE parent_key=? ORDER BY size DESC, key", (k,)).fetchall()
            files = self._db.execute(
                f"SELECT {_FILE_COLS} FROM files WHERE dir_key=? ORDER BY size DESC, key", (k,)).fetchall()
        folder = FolderRow(*r)
        children = [FolderRow(*c) for c in kids]
        return FolderView(folder, children, folder.size - sum(c.size for c in children),
                          [FileRow(*x) for x in files])

    def roots(self) -> list[FolderRow]:
        with self._lock:
            rows = self._db.execute(
                f"SELECT {_FOLDER_COLS} FROM folders WHERE parent_key IS NULL ORDER BY size DESC, key").fetchall()
        return [FolderRow(*r) for r in rows]

    def all_folders(self) -> Iterator[FolderRow]:
        with self._lock:
            rows = self._db.execute(f"SELECT {_FOLDER_COLS} FROM folders ORDER BY key").fetchall()
        for r in rows:
            yield FolderRow(*r)

    def type_totals(self) -> list[tuple[str, int, int]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT type, COUNT(*), SUM(size) FROM files GROUP BY type ORDER BY SUM(size) DESC, type").fetchall()
        return [(t, c, s) for t, c, s in rows]


class History:
    def __init__(self, path: Path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS history (id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL, job_id TEXT,"
            " action TEXT, path TEXT, target TEXT, before_bytes INTEGER, after_bytes INTEGER,"
            " ok INTEGER, error TEXT)")
        self._db.commit()

    def add(self, e: HistoryEntry) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO history (at, job_id, action, path, target, before_bytes, after_bytes, ok, error)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (e.at, e.job_id, e.action, e.path, e.target, e.before_bytes, e.after_bytes, int(e.ok), e.error))
            self._db.commit()

    def list(self, limit: int = 200) -> list[HistoryEntry]:
        with self._lock:
            rows = self._db.execute(
                "SELECT at, job_id, action, path, target, before_bytes, after_bytes, ok, error"
                " FROM history ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [HistoryEntry(r[0], r[1], r[2], r[3], r[4], r[5], r[6], bool(r[7]), r[8]) for r in rows]
