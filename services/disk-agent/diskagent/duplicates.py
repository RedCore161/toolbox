"""Duplicate detection: size -> sampled hash -> full hash; marks all copies but one safe."""
import hashlib
import time
from collections import defaultdict
from threading import Event
from typing import Callable

from diskagent import paths
from diskagent.store import FileRow, Store

CHUNK = 1024 ** 2
_READ = 8 * CHUNK
_REPORT_EVERY = 0.5
DUPLICATE_REASON = "Duplicate (a newer copy exists)"


def _sampled_bytes(size: int) -> int:
    offsets = (0, max(0, size // 2 - CHUNK // 2), max(0, size - CHUNK))
    return sum(min(CHUNK, size - o) for o in offsets)


class _Cancelled(Exception):
    pass


class _Hasher:
    def __init__(self, total: int, progress: Callable[[int, int], None], cancel: Event):
        self.total, self.progress, self.cancel = total, progress, cancel
        self.done = 0
        self._last = time.monotonic()

    def _advance(self, n: int) -> None:
        if self.cancel.is_set():
            raise _Cancelled
        self.done += n
        now = time.monotonic()
        if now - self._last >= _REPORT_EVERY:
            self._last = now
            self.progress(self.done, self.total)

    def sampled(self, row: FileRow) -> str | None:
        """sha256 over the first, middle and last 1 MiB (whatever those ranges cover)."""
        h = hashlib.sha256()
        try:
            with open(paths.extended(row.path), "rb") as f:
                for offset in (0, max(0, row.size // 2 - CHUNK // 2), max(0, row.size - CHUNK)):
                    f.seek(offset)
                    data = f.read(CHUNK)
                    h.update(data)
                    self._advance(len(data))
        except OSError:
            return None
        return h.hexdigest()

    def full(self, row: FileRow) -> str | None:
        h = hashlib.sha256()
        try:
            with open(paths.extended(row.path), "rb") as f:
                while data := f.read(_READ):
                    h.update(data)
                    self._advance(len(data))
        except OSError:
            return None
        return h.hexdigest()


def _collisions(rows: list[FileRow], key_of) -> list[list[FileRow]]:
    buckets: dict[str, list[FileRow]] = defaultdict(list)
    for row in rows:
        k = key_of(row)
        if k is not None:
            buckets[k].append(row)
    return [b for b in buckets.values() if len(b) >= 2]


def find_duplicates(files: list[FileRow], progress: Callable[[int, int], None],
                    cancel: Event) -> list[list[str]]:
    """Groups (>= 2 paths) of byte-identical files. Returns [] if cancelled."""
    by_size: dict[int, list[FileRow]] = defaultdict(list)
    for row in files:
        by_size[row.size].append(row)
    candidates = [g for g in by_size.values() if len(g) >= 2]
    total = sum(_sampled_bytes(r.size) for g in candidates for r in g)
    hasher = _Hasher(total, progress, cancel)
    groups: list[list[str]] = []
    try:
        for same_size in candidates:
            for sampled in _collisions(same_size, hasher.sampled):
                hasher.total += sum(r.size for r in sampled)
                for identical in _collisions(sampled, hasher.full):
                    groups.append([r.path for r in identical])
    except _Cancelled:
        return []
    progress(hasher.done, hasher.done)
    return groups


Tag = tuple[str, str]  # (safety, reason) by the classification rules alone


def _settle(store: Store, rows: list[FileRow], rule_tag: Callable[[FileRow], Tag]) -> None:
    """Tag one group: a single copy keeps its rule-based tag -- the newest copy that the rules don't
    already call safe (the newest of all if they call every copy safe) -- and every other copy that
    isn't "keep" becomes safe as a duplicate. So at least one copy is never green because of us."""
    tags = {r.path: rule_tag(r) for r in rows}
    candidates = [r for r in rows if tags[r.path][0] != "safe"] or rows
    keeper = max(candidates, key=lambda r: (r.mtime, r.path))
    for row in rows:
        tag = tags[row.path]
        if row is not keeper and tag[0] != "keep":
            tag = ("safe", DUPLICATE_REASON)
        if tag != (row.safety, row.reason):
            store.set_safety(row.path, *tag)


def mark_duplicates(store: Store, groups: list[list[str]]) -> None:
    """Record dup groups of a fresh scan and tag them (see `_settle`); its stored tags are the rules' tags."""
    store.set_duplicates(groups)
    for group in groups:
        rows = [r for r in (store.lookup(p) for p in group) if isinstance(r, FileRow)]
        if len(rows) >= 2:
            _settle(store, rows, lambda r: (r.safety, r.reason))


def refresh_groups(store: Store, groups: set[int], rule_tag: Callable[[FileRow], Tag]) -> None:
    """Re-evaluate groups that lost copies (Store.apply_removed): one copy left is no duplicate any more
    and gets its rule-based tag back; otherwise the copy that stays is picked again."""
    for group in groups:
        rows = store.dup_group(group)
        if len(rows) >= 2:
            _settle(store, rows, rule_tag)
            continue
        for row in rows:
            store.clear_dup_group(row.path)
            store.set_safety(row.path, *rule_tag(row))
