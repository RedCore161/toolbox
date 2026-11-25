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


def test_newest_copy_safe_by_rule_does_not_make_every_copy_safe(store):
    kept = FileRow(r"C:\docs\report.bin", 5, 1000, 1000, "other", "check", "")
    temp = FileRow(r"C:\temp\report.bin", 5, 2000, 2000, "other", "safe", "Temporary files")
    store.add_files([kept, temp])
    mark_duplicates(store, [[kept.path, temp.path]])
    r = rows(store)
    assert (r[kept.path].safety, r[kept.path].reason) == ("check", "")  # the copy that stays
    assert (r[temp.path].safety, r[temp.path].reason) == ("safe", DUP_REASON)


def test_all_copies_safe_by_rule_newest_keeps_its_rule_tag(store):
    old = FileRow(r"C:\temp\a.dmp", 5, 1000, 1000, "other", "safe", "Crash dump")
    new = FileRow(r"C:\temp\b.dmp", 5, 2000, 2000, "other", "safe", "Crash dump")
    store.add_files([old, new])
    mark_duplicates(store, [[old.path, new.path]])
    r = rows(store)
    assert (r[old.path].safety, r[old.path].reason) == ("safe", DUP_REASON)
    assert (r[new.path].safety, r[new.path].reason) == ("safe", "Crash dump")


# ---- a removed copy re-evaluates its group (jobs.update_store) ----------------
@pytest.fixture
def dup_ctx(tmp_path):
    from tests.conftest import make_services

    svc = make_services(tmp_path, scan_roots=("C:\\",))
    s = Store.create(svc.scan_db)
    s.set_meta(threshold_bytes=0, roots=["C:\\"])
    from diskagent.store import FolderRow
    s.add_folders([FolderRow(r"C:\data", None, "data", 20, 4, 4000, 0, "check", ""),
                   FolderRow(r"C:\data\sub", r"C:\data", "sub", 5, 1, 4000, 0, "check", "")])
    s.add_files([FileRow(r"C:\data\a.bin", 5, 1000, 1000, "other", "check", ""),
                 FileRow(r"C:\data\b.bin", 5, 2000, 2000, "other", "check", ""),
                 FileRow(r"C:\data\c.bin", 5, 3000, 3000, "other", "check", ""),
                 FileRow(r"C:\data\sub\d.bin", 5, 4000, 4000, "other", "check", "")])
    s.close()
    return svc


def dup_rows(svc):
    s = svc.store()
    try:
        return rows(s)
    finally:
        s.close()


def mark(svc, groups):
    s = svc.store()
    try:
        mark_duplicates(s, groups)
    finally:
        s.close()


def test_last_copy_left_is_no_longer_a_duplicate(dup_ctx):
    from diskagent.jobs import update_store

    mark(dup_ctx, [[r"C:\data\a.bin", r"C:\data\b.bin"]])
    assert dup_rows(dup_ctx)[r"C:\data\a.bin"].safety == "safe"
    update_store(dup_ctx.jobs.ctx, r"C:\data\b.bin", None)  # the newest copy was recycled
    a = dup_rows(dup_ctx)[r"C:\data\a.bin"]
    assert (a.safety, a.reason, a.dup_group) == ("check", "", None)


def test_newest_remaining_copy_loses_the_duplicate_tag(dup_ctx):
    from diskagent.jobs import update_store

    mark(dup_ctx, [[r"C:\data\a.bin", r"C:\data\b.bin", r"C:\data\c.bin"]])
    update_store(dup_ctx.jobs.ctx, r"C:\data\c.bin", None)
    r = dup_rows(dup_ctx)
    assert (r[r"C:\data\b.bin"].safety, r[r"C:\data\b.bin"].reason) == ("check", "")
    assert (r[r"C:\data\a.bin"].safety, r[r"C:\data\a.bin"].reason) == ("safe", DUP_REASON)
    assert r[r"C:\data\a.bin"].dup_group == r[r"C:\data\b.bin"].dup_group is not None


def test_removed_folder_re_evaluates_the_groups_inside(dup_ctx):
    from diskagent.jobs import update_store

    mark(dup_ctx, [[r"C:\data\a.bin", r"C:\data\sub\d.bin"]])
    update_store(dup_ctx.jobs.ctx, r"C:\data\sub", None)
    a = dup_rows(dup_ctx)[r"C:\data\a.bin"]
    assert (a.safety, a.reason, a.dup_group) == ("check", "", None)


def test_remaining_copy_gets_its_rule_tag_back(dup_ctx):
    from diskagent.jobs import update_store

    s = dup_ctx.store()
    s.add_files([FileRow(r"C:\temp\x.dmp", 5, 500, 500, "other", "safe", "Crash dump")])
    s.close()
    mark(dup_ctx, [[r"C:\temp\x.dmp", r"C:\data\b.bin"]])
    update_store(dup_ctx.jobs.ctx, r"C:\data\b.bin", None)
    x = dup_rows(dup_ctx)[r"C:\temp\x.dmp"]
    assert (x.safety, x.reason, x.dup_group) == ("safe", "Crash dump", None)
