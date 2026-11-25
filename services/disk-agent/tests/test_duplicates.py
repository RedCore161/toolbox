import os
from threading import Event

import pytest

from diskagent.duplicates import find_duplicates, mark_duplicates
from diskagent.store import FileFilter, FileRow, Store

MIB = 1024 ** 2
DUP_REASON = "Duplicate (a newer copy exists)"


def make(tmp_path, rel, data, mtime):
    p = tmp_path / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    os.utime(p, (mtime, mtime))
    return FileRow(str(p), len(data), mtime, mtime, "other", "check", "")


def no_progress(done, total):
    pass


def test_identical_files_form_one_group(tmp_path):
    data = os.urandom(4 * MIB)
    a = make(tmp_path, "x/a.bin", data, 1000)
    b = make(tmp_path, "y/b.bin", data, 2000)
    c = make(tmp_path, "z/c.bin", os.urandom(4 * MIB), 3000)
    groups = find_duplicates([a, b, c], no_progress, Event())
    assert len(groups) == 1
    assert sorted(groups[0]) == sorted([a.path, b.path])


def test_same_size_different_last_byte_is_not_a_group(tmp_path):
    data = os.urandom(4 * MIB)
    a = make(tmp_path, "a.bin", data, 1000)
    b = make(tmp_path, "b.bin", data[:-1] + bytes([data[-1] ^ 1]), 2000)
    assert find_duplicates([a, b], no_progress, Event()) == []


def test_difference_in_untouched_middle_is_caught_by_full_hash(tmp_path):
    data = bytearray(os.urandom(8 * MIB))
    other = bytearray(data)
    other[2 * MIB] ^= 1  # outside first/middle/last 1 MiB samples
    a = make(tmp_path, "a.bin", bytes(data), 1000)
    b = make(tmp_path, "b.bin", bytes(other), 2000)
    assert find_duplicates([a, b], no_progress, Event()) == []


def test_unreadable_file_is_skipped(tmp_path):
    data = os.urandom(MIB)
    a = make(tmp_path, "a.bin", data, 1000)
    b = make(tmp_path, "b.bin", data, 2000)
    gone = FileRow(str(tmp_path / "gone.bin"), len(data), 1, 1, "other", "check", "")
    groups = find_duplicates([a, b, gone], no_progress, Event())
    assert [sorted(g) for g in groups] == [sorted([a.path, b.path])]


def test_cancel_returns_empty(tmp_path):
    data = os.urandom(MIB)
    a = make(tmp_path, "a.bin", data, 1000)
    b = make(tmp_path, "b.bin", data, 2000)
    cancel = Event()
    cancel.set()
    assert find_duplicates([a, b], no_progress, cancel) == []


def test_progress_never_exceeds_total_and_is_monotonic(tmp_path, monkeypatch):
    monkeypatch.setattr("diskagent.duplicates._REPORT_EVERY", 0)
    data = os.urandom(MIB // 2)
    big = os.urandom(5 * MIB)
    files = [make(tmp_path, "a.bin", data, 1), make(tmp_path, "b.bin", data, 2),
             make(tmp_path, "c.bin", big, 3), make(tmp_path, "d.bin", big, 4)]
    calls = []
    find_duplicates(files, lambda d, t: calls.append((d, t)), Event())
    assert len(calls) > 2
    assert all(d <= t for d, t in calls)
    dones = [d for d, _ in calls]
    assert dones == sorted(dones)


def test_progress_reports_final_total(tmp_path):
    data = os.urandom(MIB)
    a = make(tmp_path, "a.bin", data, 1000)
    b = make(tmp_path, "b.bin", data, 2000)
    calls = []
    find_duplicates([a, b], lambda d, t: calls.append((d, t)), Event())
    assert calls and calls[-1][0] == calls[-1][1] > 0


@pytest.fixture
def store(tmp_path):
    s = Store.create(tmp_path / "scan.db")
    s.set_meta(threshold_bytes=0)
    return s


def rows(store):
    return {r.path: r for r in store.files(FileFilter(limit=500))[1]}


def test_mark_older_copy_safe_newest_stays_check(store):
    old = FileRow(r"C:\dir_a\old.bin", 5, 1000, 1000, "other", "check", "")
    new = FileRow(r"C:\dir_b\new.bin", 5, 2000, 2000, "other", "check", "")
    store.add_files([old, new])
    mark_duplicates(store, [[old.path, new.path]])
    r = rows(store)
    assert r[old.path].safety == "safe"
    assert r[old.path].reason == DUP_REASON
    assert r[new.path].safety == "check"
    assert r[old.path].dup_group is not None
    assert r[old.path].dup_group == r[new.path].dup_group


def test_keep_file_in_group_stays_keep(store):
    old = FileRow(r"C:\dir_a\old.bin", 5, 1000, 1000, "other", "keep", "System file")
    new = FileRow(r"C:\dir_b\new.bin", 5, 2000, 2000, "other", "check", "")
    store.add_files([old, new])
    mark_duplicates(store, [[old.path, new.path]])
    r = rows(store)
    assert r[old.path].safety == "keep"
    assert r[old.path].reason == "System file"
