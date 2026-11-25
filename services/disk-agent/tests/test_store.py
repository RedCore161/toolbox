import pytest

from diskagent.store import FileFilter, FileRow, FolderRow, History, HistoryEntry, Store

MB = 1024 ** 2
NOW = 1_800_000_000.0
DAY = 86400.0


def fr(path, size, mtime=NOW, type="other", safety="check", reason=""):
    return FileRow(path, size, mtime, mtime, type, safety, reason)


def fo(path, parent, size, count, safety="check"):
    name = path.rsplit("\\", 1)[-1]
    return FolderRow(path, parent, name, size, count, NOW, 0, safety, "")


@pytest.fixture
def store(tmp_path):
    s = Store.create(tmp_path / "scan.db")
    s.set_meta(threshold_bytes=250 * MB)
    s.add_folders([
        fo("C:\\a", None, 900 * MB, 3),
        fo("C:\\a\\b", "C:\\a", 700 * MB, 2),
        fo("C:\\a\\c", "C:\\a", 100 * MB, 1),
    ])
    s.add_files([
        fr("C:\\a\\b\\movie.mp4", 300 * MB, NOW - 100 * DAY, "video", "check"),
        fr("C:\\a\\b\\old.log", 400 * MB, NOW - 10 * DAY, "log", "safe"),
        fr("C:\\a\\Top.iso", 260 * MB, NOW - 1 * DAY, "disk_image", "check"),
    ])
    return s


def test_filter_and_sort(store):
    total, rows = store.files(FileFilter(), now=NOW)
    assert total == 3
    assert [r.size for r in rows] == [400 * MB, 300 * MB, 260 * MB]
    assert [r.path for r in store.files(FileFilter(type="video"), now=NOW)[1]] == ["C:\\a\\b\\movie.mp4"]
    assert [r.path for r in store.files(FileFilter(safety="safe"), now=NOW)[1]] == ["C:\\a\\b\\old.log"]
    assert store.files(FileFilter(q="TOP"), now=NOW)[0] == 1
    total, rows = store.files(FileFilter(folder="C:\\A\\B"), now=NOW)
    assert total == 2
    assert store.files(FileFilter(folder="C:\\a"), now=NOW)[0] == 3
    total, rows = store.files(FileFilter(min_age_days=50), now=NOW)
    assert [r.path for r in rows] == ["C:\\a\\b\\movie.mp4"]
    _, rows = store.files(FileFilter(sort="mtime", desc=False), now=NOW)
    assert rows[0].path == "C:\\a\\b\\movie.mp4"
    total, rows = store.files(FileFilter(limit=1, offset=1), now=NOW)
    assert total == 3 and [r.size for r in rows] == [300 * MB]
    assert store.files(FileFilter(limit=9999), now=NOW)[0] == 3


def test_bad_sort_rejected(store):
    with pytest.raises(ValueError):
        store.files(FileFilter(sort="size; drop table files"), now=NOW)


def test_dupes_only(store):
    store.set_duplicates([["C:\\a\\b\\movie.mp4", "C:\\a\\Top.iso"]])
    total, rows = store.files(FileFilter(dupes_only=True), now=NOW)
    assert total == 2 and {r.dup_group for r in rows} == {1}


def test_folder_view_other_bytes(store):
    view = store.folder("C:\\a")
    assert [c.path for c in view.children] == ["C:\\a\\b", "C:\\a\\c"]
    assert view.other_bytes == 900 * MB - 800 * MB
    assert [f.path for f in view.files] == ["C:\\a\\Top.iso"]
    assert store.folder("C:\\nope") is None
    assert [r.path for r in store.roots()] == ["C:\\a"]


def test_apply_removed_updates_ancestors(store):
    store.apply_removed("C:\\a\\b\\old.log")
    assert store.lookup("C:\\a\\b").size == 300 * MB
    assert store.lookup("C:\\a\\b").file_count == 1
    assert store.lookup("C:\\a").size == 500 * MB
    assert store.lookup("C:\\a").file_count == 2
    assert store.lookup("C:\\a\\b\\old.log") is None


def test_apply_removed_folder(store):
    store.apply_removed("C:\\a\\b")
    assert store.lookup("C:\\a\\b") is None
    assert store.files(FileFilter(), now=NOW)[0] == 1
    assert store.lookup("C:\\a").size == 200 * MB
    assert store.lookup("C:\\a").file_count == 1


def test_apply_added(store):
    store.apply_added(fr("C:\\a\\c\\new.bin", 300 * MB))
    assert store.lookup("C:\\a\\c").size == 400 * MB
    assert store.lookup("C:\\a").size == 1200 * MB
    assert store.lookup("C:\\a\\c\\new.bin") is not None
    store.apply_added(fr("C:\\a\\c\\tiny.bin", 10 * MB))
    assert store.lookup("C:\\a\\c\\tiny.bin") is None
    assert store.lookup("C:\\a\\c").size == 410 * MB


def test_apply_added_existing_key_adjusts_by_the_difference(store):
    store.apply_added(fr("C:\\a\\c\\new.log", 300 * MB, type="log"))
    store.apply_added(fr("C:\\A\\C\\NEW.LOG", 350 * MB, type="log"))  # same file again, grown
    assert store.lookup("C:\\a\\c").size == 450 * MB
    assert store.lookup("C:\\a\\c").file_count == 2
    assert store.lookup("C:\\a").size == 1250 * MB
    assert store.lookup("C:\\a").log_bytes == 350 * MB
    assert store.lookup("C:\\a\\c\\new.log").size == 350 * MB
    store.apply_added(fr("C:\\a\\c\\new.log", 10 * MB, type="log"))  # shrank below the threshold
    assert store.lookup("C:\\a\\c\\new.log") is None
    assert store.lookup("C:\\a\\c").size == 110 * MB and store.lookup("C:\\a\\c").file_count == 2
    assert store.lookup("C:\\a").log_bytes == 10 * MB


def test_lookup_is_case_insensitive(store):
    assert store.lookup("c:\\A\\B\\MOVIE.MP4").path == "C:\\a\\b\\movie.mp4"
    assert store.lookup("C:\\A\\B\\").path == "C:\\a\\b"
    assert store.lookup("C:\\zzz") is None


def test_set_safety_and_totals(store):
    store.set_safety("c:\\a\\top.iso", "keep", "why")
    row = store.lookup("C:\\a\\Top.iso")
    assert (row.safety, row.reason) == ("keep", "why")
    totals = store.type_totals()
    assert totals[0] == ("log", 1, 400 * MB)
    assert sum(t[1] for t in totals) == 3


def test_meta_roundtrip_and_reopen(store, tmp_path):
    store.set_meta(started_at=1.5, roots=["C:\\"], atime_reliable=False)
    again = Store.open(tmp_path / "scan.db")
    m = again.meta()
    assert m["roots"] == ["C:\\"] and m["atime_reliable"] is False and m["started_at"] == 1.5
    assert len(list(again.all_folders())) == 3


def test_history_roundtrip(tmp_path):
    h = History(tmp_path / "history.db")
    h.add(HistoryEntry(1.0, "j1", "recycle", "C:\\x", None, 10, None, True, None))
    h.add(HistoryEntry(2.0, "j2", "zip", "C:\\y", "\\\\nas\\z", 20, 5, False, "boom"))
    rows = h.list()
    assert [e.job_id for e in rows] == ["j2", "j1"]
    assert rows[0].target == "\\\\nas\\z" and rows[0].ok is False and rows[0].error == "boom"
    assert rows[1].after_bytes is None and rows[1].ok is True
    assert len(h.list(limit=1)) == 1


def test_apply_removed_subtracts_log_bytes(tmp_path):
    s = Store.create(tmp_path / "scan.db")
    s.set_meta(threshold_bytes=250 * MB)
    s.add_folders([
        FolderRow("C:\\a", None, "a", 1000 * MB, 4, NOW, 700 * MB, "check", ""),
        FolderRow("C:\\a\\b", "C:\\a", "b", 700 * MB, 2, NOW, 400 * MB, "check", ""),
        FolderRow("C:\\a\\logs", "C:\\a", "logs", 300 * MB, 2, NOW, 300 * MB, "check", ""),
    ])
    s.add_files([
        fr("C:\\a\\b\\old.log", 400 * MB, NOW, "log", "safe"),
        fr("C:\\a\\b\\movie.mp4", 300 * MB, NOW, "video"),
    ])
    s.apply_removed("C:\\a\\b\\old.log")
    assert s.lookup("C:\\a\\b").log_bytes == 0
    assert s.lookup("C:\\a").log_bytes == 300 * MB
    s.apply_removed("C:\\a\\b\\movie.mp4")
    assert s.lookup("C:\\a").log_bytes == 300 * MB
    s.apply_removed("C:\\a\\logs")
    assert s.lookup("C:\\a").log_bytes == 0
    assert s.lookup("C:\\a").size == 0
    s.close()


def test_apply_removed_reports_the_dup_groups_it_touched(store):
    store.set_duplicates([["C:\\a\\b\\movie.mp4", "C:\\a\\Top.iso"]])
    assert store.apply_removed("C:\\a\\Top.iso") == {1}
    assert [r.path for r in store.dup_group(1)] == ["C:\\a\\b\\movie.mp4"]
    assert store.apply_removed("C:\\a\\b") == {1}
    assert store.dup_group(1) == []
    assert store.apply_removed("C:\\a\\c") == set()


def test_clear_dup_group(store):
    store.set_duplicates([["C:\\a\\b\\movie.mp4", "C:\\a\\Top.iso"]])
    store.clear_dup_group("C:\\A\\TOP.ISO")
    assert store.lookup("C:\\a\\Top.iso").dup_group is None
    assert store.lookup("C:\\a\\b\\movie.mp4").dup_group == 1

