import os
import shutil
import stat
import string
import threading
from collections import namedtuple
from dataclasses import replace
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from diskagent import destinations, manifest, mover
from diskagent.api import create_app
from diskagent.jobs import ItemRefused, PreflightError, Problem
from diskagent.mover import CANCELLED, HAS_LINKS, copy_verified, same_drive
from diskagent.paths import extended, mirror_path
from tests.conftest import TOKEN, Tree, make_services
from tests.test_archive import junction, listing, make_project, read_all
from tests.test_jobs_recycle import wait_finished

MB = 1024 ** 2
GB = 1024 ** 3
Usage = namedtuple("Usage", "total used free")


@pytest.fixture(autouse=True)
def fresh_cache():
    destinations.clear_cache()


@pytest.fixture
def mtree(tmp_path, monkeypatch):
    """Like `tree`, but without the 2 GB margin, so the tests don't depend on this PC's free space."""
    from diskagent import scanner

    monkeypatch.setattr(scanner, "MIN_FOLDER_BYTES", 0)
    root = tmp_path / "root"
    root.mkdir()
    return Tree(root, make_services(tmp_path, scan_roots=(str(root),), zip_margin_gb=0))


@pytest.fixture
def copying(monkeypatch):
    """Take the copy + verify + delete path even though tmp_path is on one drive."""
    monkeypatch.setattr(mover, "same_drive", lambda src, dst: False)


def job_for(path, destination):
    return SimpleNamespace(id="j", action="move", paths=[path], destination=destination)


def size_of(tree_contents):
    return sum(len(v) for v in tree_contents.values() if v is not None)


def all_names(folder):
    return [name for _, dirs, files in os.walk(extended(folder)) for name in dirs + files]


def test_move_to_other_folder_mirrors_path(mtree, tmp_path, copying):
    folder = make_project(mtree)
    original = read_all(folder)
    a = os.path.join(folder, "a.txt")
    mtime_ns = os.stat(a).st_mtime_ns
    mtree.scan()
    dest = str(tmp_path / "dest")
    svc = mtree.services
    job = wait_finished(svc, svc.jobs.submit("move", [folder], dest).id)
    target = mirror_path(folder, dest)
    assert target == os.path.join(dest, folder[0], folder[3:])  # <dest>\C\Users\...\proj
    assert job.state == "done", job.results
    [r] = job.results
    size = size_of(original)
    assert (r.path, r.ok, r.target, r.before, r.after, r.error) == (folder, True, target, size, size, None)
    assert not os.path.exists(folder)
    assert read_all(target) == original
    assert os.stat(os.path.join(target, "a.txt")).st_mtime_ns == mtime_ns  # copystat
    assert not os.stat(os.path.join(target, "sub", "readonly.txt")).st_mode & stat.S_IWRITE
    assert not [n for n in all_names(dest) if n.endswith(".partial")]
    [entry] = svc.history.list()
    assert (entry.job_id, entry.action, entry.path, entry.target, entry.before_bytes, entry.after_bytes,
            entry.ok, entry.error) == (job.id, "move", folder, target, size, size, True, None)
    store = svc.store()
    try:
        assert store.lookup(folder) is None and store.lookup(a) is None
    finally:
        store.close()


def test_move_single_file(mtree, tmp_path, copying):
    pst = mtree.write("mail.pst", 0)
    with open(pst, "wb") as f:
        f.write(os.urandom(300_000))
    data = open(pst, "rb").read()
    mtree.scan()
    dest = str(tmp_path / "dest")
    r = mover.move_item(mtree.ctx, job_for(pst, dest), pst, lambda n: None, threading.Event())
    target = mirror_path(pst, dest)
    assert (r.ok, r.target, r.before, r.after, r.error) == (True, target, 300_000, 300_000, None)
    assert open(target, "rb").read() == data and not os.path.exists(pst)


def test_same_drive_uses_rename(mtree, tmp_path, monkeypatch):
    folder = make_project(mtree)
    original = read_all(folder)
    mtree.scan()
    renames, real_rename = [], os.rename

    def spy(src, dst):
        renames.append((src, dst))
        real_rename(src, dst)

    def no_copy(*args):
        raise AssertionError("a move on one drive must not copy")

    monkeypatch.setattr(os, "rename", spy)
    monkeypatch.setattr(mover, "copy_verified", no_copy)
    dest = str(tmp_path / "dest")
    svc = mtree.services
    job = wait_finished(svc, svc.jobs.submit("move", [folder], dest).id)
    target = mirror_path(folder, dest)
    assert job.state == "done", job.results
    assert renames == [(extended(folder), extended(target))]
    assert read_all(target) == original and not os.path.exists(folder)
    [entry] = svc.history.list()
    size = size_of(original)
    assert (entry.action, entry.target, entry.before_bytes, entry.after_bytes, entry.ok) == (
        "move", target, size, size, True)


def test_same_drive_rule():
    assert same_drive("C:\\a\\b", "c:\\x\\C\\a\\b")
    assert not same_drive("C:\\a", "D:\\x\\C\\a")
    assert not same_drive("C:\\a", r"\\nas\archive\x\C\a")
    assert not same_drive(r"\\nas\archive\a", r"\\nas\archive\x\UNC\nas\archive\a")


def fail_copystat_of(monkeypatch, name):
    """shutil.copystat fails for the copy of `name` (as a full destination disk would)."""
    real = shutil.copystat

    def copystat(src, dst, **kwargs):
        if str(dst).endswith(name + ".partial"):
            raise OSError(28, "There is not enough space on the disk")
        return real(src, dst, **kwargs)

    monkeypatch.setattr(shutil, "copystat", copystat)


def test_copy_failure_cleans_target(mtree, tmp_path, copying, monkeypatch):
    folder = make_project(mtree)
    original = read_all(folder)
    mtree.scan()
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / "mine.txt").write_text("the user's own file")
    fail_copystat_of(monkeypatch, "b.bin")
    svc = mtree.services
    job = wait_finished(svc, svc.jobs.submit("move", [folder], str(dest)).id)
    [r] = job.results
    assert job.state == "failed" and not r.ok and r.target is None
    assert r.error == "There is not enough space on the disk; nothing was deleted"
    assert read_all(folder) == original
    assert listing(dest) == ["mine.txt"]  # all the job created is gone, nothing else
    store = svc.store()
    try:
        assert store.lookup(folder) is not None
    finally:
        store.close()
    [entry] = svc.history.list()
    assert (entry.action, entry.ok, entry.target) == ("move", False, None)


def test_copies_are_not_read_back(mtree, tmp_path, copying, monkeypatch):
    """The network connection is encrypted (destinations refuses it otherwise), which checks every packet;
    reading each copy back would send it over the line twice."""
    folder = make_project(mtree)
    original = read_all(folder)
    mtree.scan()
    dest = str(tmp_path / "dest")
    target = mirror_path(folder, dest)
    reads = []
    real_open = open

    def spy(file, mode="r", *args, **kwargs):
        if "r" in mode and "+" not in mode and str(file).startswith(extended(dest)):
            reads.append(file)
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(mover, "open", spy, raising=False)
    r = mover.move_item(mtree.ctx, job_for(folder, dest), folder, lambda n: None, threading.Event())
    assert r.ok, r.error
    assert read_all(target) == original
    assert reads == []


def test_cancel_cleans_target(mtree, tmp_path, copying):
    folder = mtree.root / "big"
    folder.mkdir()
    (folder / "one.bin").write_bytes(os.urandom(3 * MB))
    (folder / "two.bin").write_bytes(os.urandom(3 * MB))
    mtree.scan()
    original = read_all(str(folder))
    dest = tmp_path / "dest"
    cancel = threading.Event()
    seen = []

    def progress(n):
        seen.append(n)
        if n > 3 * MB:
            cancel.set()  # the user cancels while two.bin is being copied

    r = mover.move_item(mtree.ctx, job_for(str(folder), str(dest)), str(folder), progress, cancel)
    assert (r.ok, r.target, r.error) == (False, None, CANCELLED)
    assert seen == [MB, 2 * MB, 3 * MB, 4 * MB]
    assert read_all(str(folder)) == original
    assert not dest.exists()  # every folder the job made at the destination is gone again


@pytest.mark.parametrize("one_drive", [False, True])
def test_long_path_move(mtree, tmp_path, monkeypatch, one_drive):
    monkeypatch.setattr(mover, "same_drive", lambda src, dst: one_drive)
    deep = str(mtree.root / "proj")
    for i in range(7):
        deep = os.path.join(deep, "d" * 40 + str(i))
    path = os.path.join(deep, "deep.txt")
    assert len(path) > 300
    os.makedirs(extended(deep))
    with open(extended(path), "wb") as f:
        f.write(b"deep data " * 1000)
    folder = str(mtree.root / "proj")
    mtree.scan()
    dest = str(tmp_path / "dest")
    svc = mtree.services
    job = wait_finished(svc, svc.jobs.submit("move", [folder], dest).id)
    assert job.state == "done", job.results
    assert not os.path.exists(extended(folder))
    moved = mirror_path(path, dest)
    assert len(moved) > 400
    with open(extended(moved), "rb") as f:
        assert f.read() == b"deep data " * 1000
    assert job.results[0].target == mirror_path(folder, dest)


def test_target_exists_refused(mtree, tmp_path, monkeypatch):
    pst = mtree.write("mail.pst", 5000)
    mtree.scan()
    dest = str(tmp_path / "dest")
    target = mirror_path(pst, dest)
    os.makedirs(os.path.dirname(target))
    with open(target, "w") as f:
        f.write("not mine")
    svc = mtree.services
    with pytest.raises(PreflightError) as exc:
        svc.jobs.submit("move", [pst], dest)
    assert exc.value.problems == [Problem(pst, f"already exists at the destination: {target}")]
    for one_drive in (True, False):  # refused right before moving too
        monkeypatch.setattr(mover, "same_drive", lambda src, dst: one_drive)
        with pytest.raises(ItemRefused, match="^already exists at the destination: "):
            mover.move_item(mtree.ctx, job_for(pst, dest), pst, lambda n: None, threading.Event())
    assert open(target).read() == "not mine" and os.path.getsize(pst) == 5000


@pytest.mark.parametrize("one_drive", [False, True])
def test_target_appearing_late_is_never_overwritten(mtree, tmp_path, monkeypatch, one_drive):
    folder = make_project(mtree)
    original = read_all(folder)
    mtree.scan()
    dest = str(tmp_path / "dest")
    target = mirror_path(folder, dest)
    monkeypatch.setattr(mover, "same_drive", lambda src, dst: one_drive)
    real_parents = mover._make_parents

    def parents_then_race(folder_path, created):
        real_parents(folder_path, created)
        os.mkdir(target)  # someone else creates the target after the check
        with open(os.path.join(target, "theirs.txt"), "w") as f:
            f.write("theirs")

    monkeypatch.setattr(mover, "_make_parents", parents_then_race)
    r = mover.move_item(mtree.ctx, job_for(folder, dest), folder, lambda n: None, threading.Event())
    assert not r.ok and r.target is None and r.error.endswith("; nothing was deleted")
    assert listing(target) == ["theirs.txt"]
    assert read_all(folder) == original


def test_links_and_cloud_files_refused(mtree, tmp_path, monkeypatch):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "outside.txt").write_text("not ours")
    linked = mtree.root / "linked"
    mtree.write("linked/a.txt", 100)
    junction(linked / "link", elsewhere)
    cloudy = mtree.root / "cloudy"
    mtree.write("cloudy/local.txt", 100)
    mtree.write("cloudy/online.txt", 123)  # the only file of this size: made "cloud-only" below
    plain = mtree.root / "plain"
    mtree.write("plain/a.txt", 100)
    mtree.scan()
    real = manifest.attrs
    monkeypatch.setattr(manifest, "attrs", lambda st: 0x400000 if st.st_size == 123 else real(st))
    assert HAS_LINKS == "contains links or online-only files; use Recycle instead"

    dest = str(tmp_path / "dest")
    svc = mtree.services
    with pytest.raises(PreflightError) as exc:
        svc.jobs.submit("move", [str(linked), str(cloudy), str(plain)], dest)
    assert exc.value.problems == [Problem(str(linked), HAS_LINKS), Problem(str(cloudy), HAS_LINKS)]

    # a link that appears after the preflight is refused right before moving
    junction(plain / "late", elsewhere)
    for one_drive in (True, False):
        monkeypatch.setattr(mover, "same_drive", lambda src, dst: one_drive)
        with pytest.raises(ItemRefused, match="^contains links or online-only files"):
            mover.move_item(mtree.ctx, job_for(str(plain), dest), str(plain), lambda n: None, threading.Event())
    assert (elsewhere / "outside.txt").read_text() == "not ours"
    assert not os.path.exists(dest)


def missing_drive():
    for letter in reversed(string.ascii_uppercase):
        if not os.path.exists(f"{letter}:\\"):
            return f"{letter}:"
    pytest.skip("every drive letter is in use")


def test_preflight_move_destination_checks(mtree, tmp_path, monkeypatch):
    folder = make_project(mtree)
    mtree.scan()
    svc = mtree.services

    def problems(destination):
        with pytest.raises(PreflightError) as exc:
            svc.jobs.submit("move", [folder], destination)
        return exc.value.problems

    assert problems("relative\\folder") == [
        Problem("", "destination not available: must be an absolute folder path")]
    assert problems(None) == [Problem("", "destination not available: no destination given")]
    assert problems("synology") == [
        Problem("", "destination not available: not configured: set SYNOLOGY_* in .env")]
    drive = missing_drive()
    assert problems(f"{drive}\\Backup") == [Problem("", f"destination not available: {drive}\\ doesn't exist")]
    (tmp_path / "afile").write_text("x")
    assert problems(str(tmp_path / "afile" / "sub")) == [
        Problem("", f"destination not available: {tmp_path / 'afile'} is not a folder")]
    assert problems(os.path.join(folder, "backup")) == [
        Problem(folder, "the destination is inside the item being moved")]

    with TestClient(create_app(svc.config, svc)) as api:
        api.headers["X-Agent-Token"] = TOKEN
        r = api.post("/jobs", json={"action": "move", "paths": [folder], "destination": "Backup"})
    assert r.status_code == 409
    assert r.json()["problems"] == [
        {"path": "", "reason": "destination not available: must be an absolute folder path"}]


def test_preflight_move_space(mtree, tmp_path, monkeypatch):
    a = mtree.root / "a"
    mtree.write("a/data.bin", MB)
    mtree.scan()
    ctx = replace(mtree.ctx, config=replace(mtree.ctx.config, zip_margin_gb=2))
    dest = str(tmp_path / "dest")
    asked = []

    def usage(p):
        asked.append(p)
        return Usage(100 * GB, 98 * GB, 2 * GB)

    monkeypatch.setattr(shutil, "disk_usage", usage)
    monkeypatch.setattr(mover, "same_drive", lambda src, dst: False)
    with pytest.raises(PreflightError) as exc:
        mover.preflight_move(ctx, [str(a)], dest, {str(a): MB})
    assert exc.value.problems == [Problem("", "not enough space at the destination: needs 0.0 GB, "
                                              "2.0 GB free (keeping 2.0 GB spare)")]
    assert asked == [extended(str(tmp_path))]  # the nearest folder that exists
    with pytest.raises(PreflightError):  # the scan saw it bigger than it is now: plan for that
        mover.preflight_move(ctx, [str(a)], dest, {str(a): 2 * GB})

    monkeypatch.setattr(shutil, "disk_usage", lambda p: Usage(100 * GB, 97 * GB, 3 * GB))
    mover.preflight_move(ctx, [str(a)], dest, {str(a): MB})  # fits

    # the space is re-checked right before each item is copied
    monkeypatch.setattr(shutil, "disk_usage", lambda p: Usage(100 * GB, 99 * GB, 2 * GB))
    with pytest.raises(ItemRefused, match="^not enough space at the destination"):
        mover.move_item(ctx, job_for(str(a), dest), str(a), lambda n: None, threading.Event())
    assert listing(mtree.root) == ["a"] and not os.path.exists(dest)

    # a rename on one drive needs no room
    monkeypatch.setattr(mover, "same_drive", lambda src, dst: True)
    mover.preflight_move(ctx, [str(a)], dest, {str(a): MB})


def test_source_changed_during_copy_keeps_original(mtree, tmp_path, copying):
    folder = make_project(mtree)
    mtree.scan()
    new = mtree.root / "proj" / "sub" / "new_during_copy.txt"

    def progress(n):
        if not new.exists():
            new.write_bytes(b"important new data")

    dest = tmp_path / "dest"
    r = mover.move_item(mtree.ctx, job_for(folder, str(dest)), folder, progress, threading.Event())
    assert (r.ok, r.target) == (False, None)
    assert r.error == "the original changed while it was being copied; nothing was deleted"
    assert new.read_bytes() == b"important new data"
    assert os.path.exists(os.path.join(folder, "a.txt"))
    assert not dest.exists()


def test_changes_after_verify_survive_the_delete(mtree, tmp_path, copying, monkeypatch):
    folder = make_project(mtree)
    a = os.path.join(folder, "a.txt")
    mtree.scan()
    size = os.path.getsize(a)
    real_verify = mover._verify_source

    def verify_then_change(path, tree):
        real_verify(path, tree)
        with open(a, "wb") as f:
            f.write(b"z" * size)  # same size, new content
        st = os.stat(a)
        os.utime(a, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))

    monkeypatch.setattr(mover, "_verify_source", verify_then_change)
    dest = str(tmp_path / "dest")
    svc = mtree.services
    job = wait_finished(svc, svc.jobs.submit("move", [folder], dest).id)
    target = mirror_path(folder, dest)
    [r] = job.results
    assert not r.ok and r.target == target
    # a.txt and proj\ are kept, of 4 files + 4 folders
    assert r.error.startswith(f"copied and verified to {target}; original only partly deleted: 2 of 8 items kept (")
    assert "changed since it was copied: proj/a.txt" in r.error
    assert listing(folder) == ["a.txt"] and open(a, "rb").read() == b"z" * size
    assert os.path.exists(os.path.join(target, "sub", "b.bin"))
    store = svc.store()
    try:
        assert store.lookup(os.path.join(folder, "sub", "b.bin")) is None
    finally:
        store.close()
    [entry] = svc.history.list()
    assert (entry.action, entry.target, entry.ok) == ("move", target, False)


def test_copy_verified_never_overwrites(tmp_path):
    src = tmp_path / "src.bin"
    src.write_bytes(os.urandom(5000))
    dst = tmp_path / "dst.bin"
    dst.write_bytes(b"existing")
    with pytest.raises(FileExistsError):
        copy_verified(str(src), str(dst), lambda n: None, threading.Event())
    assert dst.read_bytes() == b"existing" and listing(tmp_path) == ["dst.bin", "src.bin"]

    left_over = tmp_path / "other.bin.partial"
    left_over.write_bytes(b"someone's partial")
    with pytest.raises(FileExistsError):
        copy_verified(str(src), str(tmp_path / "other.bin"), lambda n: None, threading.Event())
    assert left_over.read_bytes() == b"someone's partial"

    copy_verified(str(src), str(tmp_path / "copy.bin"), lambda n: None, threading.Event())
    assert (tmp_path / "copy.bin").read_bytes() == src.read_bytes()
    assert os.stat(tmp_path / "copy.bin").st_mtime_ns == os.stat(src).st_mtime_ns
