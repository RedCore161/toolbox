import os
import subprocess
import threading
import time

import pytest

from diskagent import scanner
from diskagent.classify import Rules
from diskagent.paths import extended
from diskagent.scanner import ScanProgress, scan
from diskagent.store import FileFilter

NOW = time.time()


def make(path, size=0):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.truncate(size)


def run(tmp_path, root, rules=None, cancel=None, progress=None):
    rules = rules or Rules([str(root)], [])
    return scan([str(root)], rules, 1000, tmp_path / "db" / "scan.db",
                progress or (lambda p: None), cancel or threading.Event(), NOW)


@pytest.fixture(autouse=True)
def small_folders(monkeypatch):
    monkeypatch.setattr(scanner, "MIN_FOLDER_BYTES", 0)


@pytest.fixture
def root(tmp_path):
    r = tmp_path / "root"
    r.mkdir()
    return r


def big(store):
    return store.files(FileFilter(), now=NOW)


def test_big_files_and_folder_totals(tmp_path, root):
    make(str(root / "a" / "big.bin"), 2000)
    make(str(root / "a" / "small.bin"), 500)
    make(str(root / "a" / "sub" / "mid.mp4"), 1500)
    store = run(tmp_path, root)
    total, rows = big(store)
    assert total == 2
    assert {os.path.basename(r.path) for r in rows} == {"big.bin", "mid.mp4"}
    assert store.lookup(str(root / "a")).size == 4000
    assert store.lookup(str(root / "a")).file_count == 3
    assert store.lookup(str(root / "a" / "sub")).size == 1500
    assert store.lookup(str(root)).size == 4000
    assert store.lookup(str(root)).parent is None
    assert store.lookup(str(root / "a")).parent == str(root)
    m = store.meta()
    assert m["threshold_bytes"] == 1000 and m["skipped_folders"] == 0
    assert m["roots"] == [str(root)] and m["finished_at"] >= m["started_at"]
    assert isinstance(m["atime_reliable"], bool)
    mp4 = [r for r in rows if r.path.endswith("mid.mp4")][0]
    assert mp4.type == "video"


def test_newest_mtime_and_log_bytes(tmp_path, root):
    make(str(root / "d" / "x.log"), 700)
    make(str(root / "d" / "y.bin"), 300)
    os.utime(root / "d" / "x.log", (1_000_000, 1_000_000))
    os.utime(root / "d" / "y.bin", (2_000_000, 2_000_000))
    store = run(tmp_path, root)
    f = store.lookup(str(root / "d"))
    assert f.log_bytes == 700
    assert f.newest_mtime == 2_000_000


def test_junction_not_followed(tmp_path, root):
    target = tmp_path / "target"
    make(str(target / "inner.bin"), 2000)
    make(str(root / "real" / "x.bin"), 10)
    link = root / "link"
    subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                   check=True, capture_output=True)
    store = run(tmp_path, root)
    assert big(store)[0] == 0
    assert store.lookup(str(root)).size == 10
    assert store.lookup(str(link)) is None
    store.close()
    # scanning the target directly sees the file once
    store2 = run(tmp_path, target)
    assert big(store2)[0] == 1


def test_cloud_only_skipped(tmp_path, root, monkeypatch):
    make(str(root / "cloud.bin"), 2000)
    make(str(root / "local.bin"), 3000)
    real = scanner._attributes

    def fake(entry, st):
        return 0x400000 if entry.name == "cloud.bin" else real(entry, st)

    monkeypatch.setattr(scanner, "_attributes", fake)
    store = run(tmp_path, root)
    total, rows = big(store)
    assert [os.path.basename(r.path) for r in rows] == ["local.bin"]
    assert store.lookup(str(root)).size == 3000
    assert store.lookup(str(root)).file_count == 1


def test_long_paths(tmp_path, root):
    deep = str(root)
    for i in range(8):
        deep = os.path.join(deep, "d" * 40 + str(i))
    path = os.path.join(deep, "deep.bin")
    assert len(path) > 300
    os.makedirs(extended(deep), exist_ok=True)
    with open(extended(path), "wb") as f:
        f.truncate(5000)
    store = run(tmp_path, root)
    total, rows = big(store)
    assert total == 1
    assert rows[0].path == path and not rows[0].path.startswith("\\\\?\\")
    assert store.lookup(path) is not None


def test_unreadable_folder_marks_parent_keep(tmp_path, root, monkeypatch):
    make(str(root / "p" / "locked" / "f.bin"), 2000)
    make(str(root / "p" / "ok" / "g.bin"), 2000)
    real = os.scandir

    def fake(path):
        if str(path).endswith("locked"):
            raise PermissionError(5, "denied")
        return real(path)

    monkeypatch.setattr(os, "scandir", fake)
    store = run(tmp_path, root)
    assert store.meta()["skipped_folders"] == 1
    p = store.lookup(str(root / "p"))
    assert p.safety == "keep" and p.reason == "Contains system or unreadable items"
    assert store.lookup(str(root)).safety == "keep"
    assert store.lookup(str(root / "p" / "ok")).safety == "check"


def test_keep_inside_propagates(tmp_path, root):
    make(str(root / "x" / "a.bin"), 2000)
    make(str(root / "y" / "b.bin"), 2000)
    protected = str(root / "y")
    store = run(tmp_path, root, Rules([str(root)], [protected]))
    assert store.lookup(protected).safety == "keep"
    assert store.lookup(protected).reason == "Used by the toolbox itself"
    assert store.lookup(str(root)).reason == "Contains system or unreadable items"
    assert store.lookup(str(root / "x")).safety == "check"
    # keep is inherited by files inside a keep folder
    assert [r.safety for r in big(store)[1] if r.path.endswith("b.bin")] == ["keep"]


def test_cancel_stops_early(tmp_path, root, monkeypatch):
    for i in range(5):
        make(str(root / f"d{i}" / "f.bin"), 2000)
    cancel = threading.Event()
    real = os.scandir
    calls = []

    def fake(path):
        calls.append(path)
        cancel.set()
        return real(path)

    monkeypatch.setattr(os, "scandir", fake)
    store = run(tmp_path, root, cancel=cancel)
    assert len(calls) == 1
    assert store.meta()["cancelled"] is True


def test_progress_called(tmp_path, root):
    make(str(root / "a" / "f.bin"), 2000)
    seen = []
    run(tmp_path, root, progress=seen.append)
    assert seen and all(isinstance(p, ScanProgress) for p in seen)


def test_small_docker_disk_marks_folder_keep(tmp_path, root):
    make(str(root / "Users" / "me" / "AppData" / "Local" / "Docker" / "wsl" / "small" / "ext4.vhdx"), 500)
    make(str(root / "Users" / "me" / "AppData" / "Local" / "Docker" / "wsl" / "big" / "ext4.vhdx"), 2000)
    make(str(root / "other" / "plain.bin"), 2000)
    store = run(tmp_path, root)
    small = store.lookup(str(root / "Users" / "me" / "AppData" / "Local" / "Docker" / "wsl" / "small"))
    assert small.safety == "keep" and small.reason == "Contains system or unreadable items"
    big_row = [r for r in big(store)[1] if os.path.basename(os.path.dirname(r.path)) == "big"][0]
    assert big_row.safety == "keep" and big_row.reason == "Docker / WSL disk (see quick wins)"
    assert store.lookup(str(root / "other")).safety == "check"
