import os
import shutil
import stat
import subprocess
import threading
import time
import zipfile
from collections import namedtuple
from dataclasses import replace
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from diskagent import archive, manifest
from diskagent.api import create_app
from diskagent.archive import HAS_LINKS, VerifyError, estimate, zip_target
from diskagent.jobs import ItemRefused, PreflightError, Problem
from diskagent.paths import extended
from tests.conftest import TOKEN, Tree, make_services
from tests.test_jobs_recycle import wait_finished

MB = 1024 ** 2
GB = 1024 ** 3
Usage = namedtuple("Usage", "total used free")


@pytest.fixture
def ztree(tmp_path, monkeypatch):
    """Like `tree`, but without the 2 GB zip margin, so the tests don't depend on this PC's free space."""
    from diskagent import scanner

    monkeypatch.setattr(scanner, "MIN_FOLDER_BYTES", 0)
    root = tmp_path / "root"
    root.mkdir()
    return Tree(root, make_services(tmp_path, scan_roots=(str(root),), zip_margin_gb=0))


def job_for(path):
    return SimpleNamespace(id="j", action="zip", paths=[path])


def listing(folder):
    return sorted(os.listdir(folder))


def make_project(tree):
    tree.write("proj/a.txt", 0)
    (tree.root / "proj" / "a.txt").write_text("hello world\n" * 5000)
    (tree.root / "proj" / "sub").mkdir()
    (tree.root / "proj" / "sub" / "b.bin").write_bytes(os.urandom(300_000))
    (tree.root / "proj" / "empty" / "deeper").mkdir(parents=True)
    ro = tree.root / "proj" / "sub" / "readonly.txt"
    ro.write_text("keep me")
    os.chmod(ro, stat.S_IREAD)  # read-only attribute: the delete must clear it
    (tree.root / "proj" / "zero.bin").write_bytes(b"")
    return str(tree.root / "proj")


def read_all(folder):
    out = {}
    for dirpath, dirnames, filenames in os.walk(folder):
        rel = os.path.relpath(dirpath, folder)
        out[rel] = None
        for name in filenames:
            with open(os.path.join(dirpath, name), "rb") as f:
                out[os.path.join(rel, name)] = f.read()
    return out


def test_zip_folder_roundtrip(ztree, tmp_path):
    folder = make_project(ztree)
    original = read_all(folder)
    mtime = os.stat(os.path.join(folder, "a.txt")).st_mtime
    ztree.scan()
    svc = ztree.services
    job = wait_finished(svc, svc.jobs.submit("zip", [folder]).id)
    zip_path = str(ztree.root / "proj.zip")
    assert job.state == "done", job.results
    [r] = job.results
    assert (r.path, r.ok, r.target, r.error) == (folder, True, zip_path, None)
    assert r.before == sum(len(v) for v in original.values() if v is not None)
    assert r.after == os.path.getsize(zip_path)
    assert not os.path.exists(folder)
    assert listing(ztree.root) == ["proj.zip"]  # no .partial left behind
    with zipfile.ZipFile(zip_path) as zf:
        assert zf.testzip() is None
        names = set(zf.namelist())
        assert {"proj/", "proj/empty/", "proj/empty/deeper/", "proj/sub/", "proj/a.txt", "proj/zero.bin"} <= names
        assert zf.getinfo("proj/zero.bin").file_size == 0
        info = zf.getinfo("proj/a.txt")
        assert info.compress_type == zipfile.ZIP_DEFLATED
        assert abs(time.mktime(info.date_time + (0, 0, -1)) - mtime) <= 2  # mtime kept
        zf.extractall(tmp_path / "out")
    assert read_all(str(tmp_path / "out" / "proj")) == original


def test_zip_single_file(ztree):
    pst = ztree.write("mail.pst", 0)
    with open(pst, "wb") as f:
        f.write(b"mailbox " * 20000)
    ztree.scan()
    svc = ztree.services
    job = wait_finished(svc, svc.jobs.submit("zip", [pst]).id)
    assert job.state == "done", job.results
    zip_path = str(ztree.root / "mail.pst.zip")
    assert job.results[0].target == zip_path and not os.path.exists(pst)
    with zipfile.ZipFile(zip_path) as zf:
        assert zf.namelist() == ["mail.pst"]
        assert zf.read("mail.pst") == b"mailbox " * 20000


def test_zip_name_collision(ztree):
    folder = ztree.root / "x"
    folder.mkdir()
    assert zip_target(str(folder)) == str(ztree.root / "x.zip")
    (ztree.root / "x.zip").write_bytes(b"not mine")
    assert zip_target(str(folder)) == str(ztree.root / "x (2).zip")
    (ztree.root / "x (2).zip.partial").write_bytes(b"left over")
    assert zip_target(str(folder)) == str(ztree.root / "x (3).zip")
    with pytest.raises(ValueError):
        zip_target("C:\\")

    ztree.write("x/data.txt", 100)
    ztree.scan()
    svc = ztree.services
    job = wait_finished(svc, svc.jobs.submit("zip", [str(folder)]).id)
    assert job.results[0].target == str(ztree.root / "x (3).zip")
    assert (ztree.root / "x.zip").read_bytes() == b"not mine"
    assert (ztree.root / "x (2).zip.partial").read_bytes() == b"left over"

    # a name taken after zip_target looked (a race) is never overwritten or cleaned up
    ztree.write("y/data.txt", 100)
    with pytest.raises(FileExistsError):
        archive.create_zip(str(ztree.root / "y"), str(ztree.root / "x.zip"), lambda n: None, threading.Event())
    assert (ztree.root / "x.zip").read_bytes() == b"not mine"


def test_verify_failure_keeps_original(ztree, monkeypatch):
    folder = make_project(ztree)
    original = read_all(folder)
    ztree.scan()

    def broken(src, zip_path, manifest):
        assert zip_path.endswith(".zip.partial") and os.path.exists(extended(zip_path))
        raise VerifyError("the zip doesn't match the original")

    monkeypatch.setattr(archive, "verify_zip", broken)
    svc = ztree.services
    job = wait_finished(svc, svc.jobs.submit("zip", [folder]).id)
    [r] = job.results
    assert job.state == "failed" and not r.ok and r.target is None
    assert r.error == "the zip doesn't match the original; nothing was deleted"
    assert read_all(folder) == original
    assert listing(ztree.root) == ["proj"]
    store = svc.store()
    try:
        assert store.lookup(folder) is not None
    finally:
        store.close()


def test_verify_rereads_the_zip_from_disk(ztree):
    folder = make_project(ztree)
    zip_path = str(ztree.root / "check.zip")
    manifest = archive.create_zip(folder, zip_path, lambda n: None, threading.Event())
    archive.verify_zip(folder, zip_path, manifest)
    ztree.write("proj/sub/new.txt", 10)  # the source no longer matches the zip
    with pytest.raises(VerifyError):
        archive.verify_zip(folder, zip_path, manifest)
    os.remove(ztree.root / "proj" / "sub" / "new.txt")
    archive.verify_zip(folder, zip_path, manifest)
    with zipfile.ZipFile(zip_path) as zf:
        info = zf.getinfo("proj/a.txt")
    at = info.header_offset + 30 + len(info.filename.encode()) + 10  # inside a.txt's compressed data
    with open(zip_path, "r+b") as f:
        f.seek(at)
        byte = f.read(1)
        f.seek(at)
        f.write(bytes([byte[0] ^ 0xFF]))
    with pytest.raises(VerifyError):
        archive.verify_zip(folder, zip_path, manifest)


def test_cancel_midway_keeps_original(ztree):
    folder = ztree.root / "big"
    folder.mkdir()
    (folder / "one.bin").write_bytes(os.urandom(3 * MB))
    (folder / "two.bin").write_bytes(os.urandom(3 * MB))
    ztree.scan()
    original = read_all(str(folder))
    cancel = threading.Event()
    seen = []

    def progress(n):
        seen.append(n)
        cancel.set()  # the user cancels after the first chunk

    result = archive.zip_and_replace(ztree.ctx, job_for(str(folder)), str(folder), progress, cancel)
    assert not result.ok and result.target is None and result.error == archive.CANCELLED
    assert seen == [MB]
    assert read_all(str(folder)) == original
    assert listing(ztree.root) == ["big"]


def test_long_path_zip(ztree, tmp_path):
    deep = str(ztree.root / "proj")
    for i in range(7):
        deep = os.path.join(deep, "d" * 40 + str(i))
    path = os.path.join(deep, "deep.txt")
    assert len(path) > 300
    os.makedirs(extended(deep))
    with open(extended(path), "wb") as f:
        f.write(b"deep data " * 1000)
    folder = str(ztree.root / "proj")
    ztree.scan()
    svc = ztree.services
    job = wait_finished(svc, svc.jobs.submit("zip", [folder]).id)
    assert job.state == "done", job.results
    assert not os.path.exists(extended(folder))
    with zipfile.ZipFile(str(ztree.root / "proj.zip")) as zf:
        [name] = [n for n in zf.namelist() if n.endswith("deep.txt")]
        assert len(name) > 290
        assert zf.read(name) == b"deep data " * 1000

    # a zip whose own path is longer than 260 characters
    inner = os.path.join(deep.replace(str(ztree.root / "proj"), str(tmp_path / "again")), "inner")
    os.makedirs(extended(inner))
    with open(extended(os.path.join(inner, "f.txt")), "wb") as f:
        f.write(b"x" * 5000)
    target = zip_target(inner)
    assert len(target) > 260
    manifest = archive.create_zip(inner, target, lambda n: None, threading.Event())
    archive.verify_zip(inner, target, manifest)


def test_estimate_text_vs_random(tmp_path):
    text = tmp_path / "notes.txt"
    text.write_bytes((b"the quick brown fox jumps over the lazy dog\n" * 30000)[:MB])
    rnd = tmp_path / "noise.bin"
    rnd.write_bytes(os.urandom(MB))
    video = tmp_path / "clip.mp4"
    video.write_bytes(os.urandom(200_000))

    e = estimate(str(text))
    assert e.size == MB and e.estimated < e.size * 0.2 and not e.precompressed
    e = estimate(str(rnd))
    assert e.estimated > e.size * 0.95 and not e.precompressed
    assert estimate(str(video)).precompressed

    folder = tmp_path / "mix"
    folder.mkdir()
    shutil.copy(text, folder / "a.txt")
    shutil.copy(rnd, folder / "b.bin")
    e = estimate(str(folder))
    assert e.size == 2 * MB and MB * 0.95 < e.estimated < MB * 1.3


def test_estimate_folder_samples_the_largest(tmp_path, monkeypatch):
    folder = tmp_path / "many"
    folder.mkdir()
    for i in range(40):
        (folder / f"f{i:02}.txt").write_bytes(b"a" * (1000 + i))
    sampled = []
    real = archive._ratio

    def spy(path, size, sample):
        sampled.append(size)
        return real(path, size, sample)

    monkeypatch.setattr(archive, "_ratio", spy)
    e = estimate(str(folder))
    assert sorted(sampled) == [1000 + i for i in range(8, 40)]  # the 32 largest
    assert e.size == sum(1000 + i for i in range(40)) and e.estimated < e.size * 0.5


def junction(link, target):
    subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)


def test_links_and_cloud_files_refused(ztree, tmp_path, monkeypatch):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "outside.txt").write_text("not ours")
    linked = ztree.root / "linked"
    ztree.write("linked/a.txt", 100)
    junction(linked / "link", elsewhere)
    cloudy = ztree.root / "cloudy"
    ztree.write("cloudy/local.txt", 100)
    ztree.write("cloudy/online.txt", 123)  # the only file of this size: made "cloud-only" below
    plain = ztree.root / "plain"
    ztree.write("plain/a.txt", 100)
    ztree.scan()
    real = manifest.attrs
    monkeypatch.setattr(manifest, "attrs", lambda st: 0x400000 if st.st_size == 123 else real(st))

    svc = ztree.services
    with pytest.raises(PreflightError) as exc:
        svc.jobs.submit("zip", [str(linked), str(cloudy), str(plain)])
    assert exc.value.problems == [Problem(str(linked), HAS_LINKS), Problem(str(cloudy), HAS_LINKS)]

    # a link that appears after the preflight is refused right before writing
    junction(plain / "late", elsewhere)
    with pytest.raises(ItemRefused, match="contains links or online-only files"):
        archive.zip_and_replace(ztree.ctx, job_for(str(plain)), str(plain), lambda n: None, threading.Event())
    assert (elsewhere / "outside.txt").read_text() == "not ours"
    assert sorted(os.listdir(ztree.root)) == ["cloudy", "linked", "plain"]


def test_preflight_zip_space(ztree, monkeypatch):
    a = ztree.root / "a"
    ztree.write("a/data.bin", 0)
    (a / "data.bin").write_bytes(os.urandom(MB))
    ztree.scan()
    ctx = replace(ztree.ctx, config=replace(ztree.ctx.config, zip_margin_gb=2))
    monkeypatch.setattr(shutil, "disk_usage", lambda p: Usage(100 * GB, 99 * GB, 2 * GB))
    with pytest.raises(PreflightError) as exc:
        archive.preflight_zip(ctx, [str(a)])
    [problem] = exc.value.problems
    assert problem.path == ""
    assert problem.reason.startswith("not enough free space for the zip: needs ~0.0 GB, 2.0 GB free")
    assert problem.reason.endswith("(keeping 2.0 GB spare)")

    monkeypatch.setattr(shutil, "disk_usage", lambda p: Usage(100 * GB, 97 * GB, 3 * GB))
    archive.preflight_zip(ctx, [str(a)])  # fits

    # the space is re-checked right before each item is written
    monkeypatch.setattr(shutil, "disk_usage", lambda p: Usage(100 * GB, 99 * GB, GB))
    with pytest.raises(ItemRefused, match="not enough free space for the zip"):
        archive.zip_and_replace(ctx, job_for(str(a)), str(a), lambda n: None, threading.Event())
    assert listing(ztree.root) == ["a"]


def test_preflight_zip_counts_grown_items(ztree, monkeypatch):
    a = ztree.write("a.bin", 0)
    with open(a, "wb") as f:
        f.write(os.urandom(MB))
    monkeypatch.setattr(shutil, "disk_usage", lambda p: Usage(10 * GB, 0, 3 * MB))
    archive.preflight_zip(ztree.ctx, [a], {a: MB})
    with pytest.raises(PreflightError):
        archive.preflight_zip(ztree.ctx, [a], {a: 3 * MB})  # the scan saw it bigger than it is now


def test_store_updated_after_zip(ztree):
    folder = make_project(ztree)
    ztree.write("other.bin", 500)
    ztree.scan()
    svc = ztree.services
    store = svc.store()
    try:
        root_before = store.lookup(str(ztree.root)).size
        proj_size = store.lookup(folder).size
    finally:
        store.close()
    job = wait_finished(svc, svc.jobs.submit("zip", [folder]).id)
    zip_path = str(ztree.root / "proj.zip")
    zip_size = os.path.getsize(zip_path)
    store = svc.store()
    try:
        assert store.lookup(folder) is None
        assert store.lookup(os.path.join(folder, "a.txt")) is None
        assert store.lookup(zip_path).size == zip_size
        assert store.lookup(str(ztree.root)).size == root_before - proj_size + zip_size
    finally:
        store.close()
    [entry] = svc.history.list()
    assert (entry.job_id, entry.action, entry.path, entry.target, entry.before_bytes, entry.after_bytes,
            entry.ok, entry.error) == (job.id, "zip", folder, zip_path, proj_size, zip_size, True, None)


def test_partial_delete_keeps_the_zip(ztree, monkeypatch):
    folder = make_project(ztree)
    ztree.scan()
    real_verify, handles = archive.verify_zip, []

    def verify_then_lock(src, zip_path, manifest):
        real_verify(src, zip_path, manifest)
        handles.append(open(os.path.join(folder, "sub", "b.bin"), "rb"))  # no delete sharing: can't be removed

    monkeypatch.setattr(archive, "verify_zip", verify_then_lock)
    svc = ztree.services
    try:
        job = wait_finished(svc, svc.jobs.submit("zip", [folder]).id)
    finally:
        for h in handles:
            h.close()
    zip_path = str(ztree.root / "proj.zip")
    [r] = job.results
    assert not r.ok and r.target == zip_path and r.after == os.path.getsize(zip_path)
    # b.bin and the two folders holding it are kept, of 4 files + 4 folders
    assert r.error.startswith(f"zip verified at {zip_path}; original only partly deleted: 3 of 8 items kept (")
    assert listing(folder) == ["sub"] and listing(os.path.join(folder, "sub")) == ["b.bin"]
    with zipfile.ZipFile(zip_path) as zf:
        assert zf.testzip() is None and "proj/a.txt" in zf.namelist()
    store = svc.store()
    try:
        assert store.lookup(zip_path) is not None and store.lookup(folder) is None
    finally:
        store.close()
    [entry] = svc.history.list()
    assert (entry.target, entry.ok, entry.after_bytes) == (zip_path, False, r.after)


def test_original_not_deleted_at_all(ztree, monkeypatch):
    pst = ztree.write("mail.pst", 5000)
    ztree.scan()
    real_verify, handles = archive.verify_zip, []

    def verify_then_lock(src, zip_path, manifest):
        real_verify(src, zip_path, manifest)
        handles.append(open(pst, "rb"))

    monkeypatch.setattr(archive, "verify_zip", verify_then_lock)
    try:
        r = archive.zip_and_replace(ztree.ctx, job_for(pst), pst, lambda n: None, threading.Event())
    finally:
        for h in handles:
            h.close()
    zip_path = str(ztree.root / "mail.pst.zip")
    assert not r.ok and r.target == zip_path
    assert r.error.startswith(f"zip verified at {zip_path}; the original was not deleted (")
    assert os.path.getsize(pst) == 5000
    store = ztree.services.store()
    try:
        assert store.lookup(pst) is not None and store.lookup(zip_path) is not None
    finally:
        store.close()


def test_file_added_during_verify_survives(ztree, monkeypatch):
    folder = make_project(ztree)
    ztree.scan()
    real_testzip = zipfile.ZipFile.testzip
    new = ztree.root / "proj" / "sub" / "new_during_verify.txt"

    def add_then_test(self):
        new.write_bytes(b"important new data")
        return real_testzip(self)

    monkeypatch.setattr(zipfile.ZipFile, "testzip", add_then_test)
    r = archive.zip_and_replace(ztree.ctx, job_for(folder), folder, lambda n: None, threading.Event())
    assert not r.ok and r.target is None and r.error.endswith("; nothing was deleted")
    assert new.read_bytes() == b"important new data"
    assert os.path.exists(os.path.join(folder, "a.txt"))
    assert listing(ztree.root) == ["proj"]


def test_same_size_edit_during_verify_keeps_original(ztree, monkeypatch):
    folder = make_project(ztree)
    a = os.path.join(folder, "a.txt")
    with open(a, "wb") as f:
        f.write(b"version-1 " * 1000)
    ztree.scan()
    real_testzip = zipfile.ZipFile.testzip

    def edit_then_test(self):
        with open(a, "wb") as f:
            f.write(b"version-2 " * 1000)  # same size, new content
        return real_testzip(self)

    monkeypatch.setattr(zipfile.ZipFile, "testzip", edit_then_test)
    r = archive.zip_and_replace(ztree.ctx, job_for(folder), folder, lambda n: None, threading.Event())
    assert not r.ok and r.error.endswith("; nothing was deleted")
    with open(a, "rb") as f:
        assert f.read() == b"version-2 " * 1000
    assert listing(ztree.root) == ["proj"]


def test_changes_after_verify_survive_the_delete(ztree, monkeypatch):
    folder = make_project(ztree)
    a = os.path.join(folder, "a.txt")
    ztree.scan()
    real_verify = archive.verify_zip
    size = os.path.getsize(a)
    late = ztree.root / "proj" / "empty" / "deeper" / "late.txt"

    def verify_then_change(src, zip_path, manifest):
        real_verify(src, zip_path, manifest)
        with open(a, "wb") as f:
            f.write(b"z" * size)  # same size, new content
        st = os.stat(a)
        os.utime(a, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
        late.write_bytes(b"late")

    monkeypatch.setattr(archive, "verify_zip", verify_then_change)
    r = archive.zip_and_replace(ztree.ctx, job_for(folder), folder, lambda n: None, threading.Event())
    zip_path = str(ztree.root / "proj.zip")
    assert not r.ok and r.target == zip_path
    # a.txt, proj/, empty/ and empty/deeper/ are kept (late.txt was never in the manifest)
    assert r.error.startswith(f"zip verified at {zip_path}; original only partly deleted: 4 of 8 items kept (")
    assert "changed since it was zipped" in r.error
    with open(a, "rb") as f:
        assert f.read() == b"z" * size
    assert late.read_bytes() == b"late"
    assert listing(folder) == ["a.txt", "empty"]


def test_cancel_between_verify_and_rename(ztree, monkeypatch):
    folder = make_project(ztree)
    original = read_all(folder)
    ztree.scan()
    cancel = threading.Event()
    real_verify = archive.verify_zip

    def verify_then_cancel(src, zip_path, manifest):
        real_verify(src, zip_path, manifest)
        cancel.set()

    monkeypatch.setattr(archive, "verify_zip", verify_then_cancel)
    r = archive.zip_and_replace(ztree.ctx, job_for(folder), folder, lambda n: None, cancel)
    assert not r.ok and r.target is None and r.error == archive.CANCELLED
    assert read_all(folder) == original
    assert listing(ztree.root) == ["proj"]


def test_estimate_endpoint(ztree, monkeypatch):
    text = ztree.root / "notes.txt"
    text.write_bytes(b"hello world\n" * 50000)
    ztree.scan()
    with TestClient(create_app(ztree.services.config, ztree.services)) as api:
        api.headers["X-Agent-Token"] = TOKEN
        monkeypatch.setattr(shutil, "disk_usage", lambda p: Usage(100 * GB, 90 * GB, 10 * GB))
        r = api.post("/estimate", json={"paths": [str(text), str(text)]})
        assert r.status_code == 200
        body = r.json()
        assert set(body) == {"items", "total_size", "total_estimated", "free_bytes", "fits"}
        [item] = body["items"]
        assert item["path"] == str(text) and item["size"] == 600000 and item["precompressed"] is False
        assert body["total_size"] == 600000 and body["total_estimated"] == item["estimated"]
        assert body["free_bytes"] == 10 * GB and body["fits"] is True
        monkeypatch.setattr(shutil, "disk_usage", lambda p: Usage(100 * GB, 100 * GB - 1000, 1000))
        assert api.post("/estimate", json={"paths": [str(text)]}).json()["fits"] is False
        missing = api.post("/estimate", json={"paths": [str(ztree.root / "gone")]})
        assert missing.status_code == 404
        assert api.post("/estimate", json={"paths": []}).status_code == 422


def test_estimate_only_reads_what_the_scan_listed(ztree, tmp_path, monkeypatch):
    listed = ztree.write("listed.bin", 1000)
    ztree.scan()
    unlisted = ztree.write("new.bin", 1000)  # on disk, but not in the scan
    outside = tmp_path / "elsewhere.bin"
    outside.write_bytes(b"x" * 1000)
    read = []
    real_estimate = archive.estimate
    monkeypatch.setattr(archive, "estimate", lambda p, *a: read.append(p) or real_estimate(p, *a))
    with TestClient(create_app(ztree.services.config, ztree.services)) as api:
        api.headers["X-Agent-Token"] = TOKEN
        assert api.post("/estimate", json={"paths": [listed]}).status_code == 200
        for path in (unlisted, str(outside)):
            r = api.post("/estimate", json={"paths": [listed, path]})
            assert r.status_code == 404 and r.json()["detail"] == f"not found, rescan first: {path}"
        for path in ("\\\\nas\\share\\x.bin", "//nas/share/x.bin", "\\\\?\\" + listed, "\\\\.\\" + listed):
            r = api.post("/estimate", json={"paths": [path]})
            assert r.status_code == 400 and "not a local path" in r.json()["detail"], path
    assert read == [listed]
