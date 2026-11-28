import os
import threading
import time

import pytest
from fastapi.testclient import TestClient

from diskagent.api import create_app
from tests.conftest import TOKEN


def wait_until(cond, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return
        time.sleep(0.01)
    raise AssertionError("timed out")


def wait_finished(services, job_id):
    wait_until(lambda: services.jobs.get(job_id).state not in ("queued", "running"))
    wait_until(lambda: not services.scan_state.job_running)
    return services.jobs.get(job_id)


@pytest.fixture
def api(tree):
    with TestClient(create_app(tree.services.config, tree.services)) as c:
        c.headers["X-Agent-Token"] = TOKEN
        yield c


class BlockingSend:
    """Makes the fake bin's send() wait until released, to hold a job in the running state."""

    def __init__(self, fake):
        self.fake, self.started, self.release = fake, threading.Event(), threading.Event()
        self._send = fake.send
        fake.send = self

    def __call__(self, path):
        self.started.set()
        assert self.release.wait(10)
        self._send(path)


def test_recycle_job_sends_and_updates_store(tree):
    a = tree.write("proj/a.bin", 3000)
    tree.write("proj/sub/b.bin", 4000)
    tree.write("keep.bin", 500)
    sub = str(tree.root / "proj" / "sub")
    tree.scan()
    svc = tree.services
    job = svc.jobs.submit("recycle", [a, sub, a])
    assert job.paths == [a, sub] and job.total_bytes == 7000 and len(job.id) == 32
    job = wait_finished(svc, job.id)
    assert job.state == "done" and job.done_bytes == 7000 and job.finished_at is not None
    assert [(r.path, r.ok, r.target, r.before, r.after, r.error) for r in job.results] == [
        (a, True, None, 3000, None, None), (sub, True, None, 4000, None, None)]
    assert [c for c in svc.bin.calls if c[0] == "send"] == [("send", a), ("send", sub)]
    store = svc.store()
    try:
        assert store.lookup(a) is None and store.lookup(sub) is None
        assert store.lookup(str(tree.root / "proj")).size == 0
        assert store.lookup(str(tree.root)).size == 500
    finally:
        store.close()
    history = svc.history.list()
    assert [(e.path, e.action, e.ok, e.before_bytes, e.target, e.after_bytes, e.job_id) for e in history] == [
        (sub, "recycle", True, 4000, None, None, job.id), (a, "recycle", True, 3000, None, None, job.id)]
    assert svc.jobs.list()[0].id == job.id and not svc.jobs.busy()


def test_send_failure_recorded(tree):
    a = tree.write("a.bin", 1000)
    b = tree.write("b.bin", 2000)
    tree.scan()
    svc = tree.services
    svc.bin.send_errors[a] = OSError("access denied")
    job = wait_finished(svc, svc.jobs.submit("recycle", [a, b]).id)
    assert job.state == "done"
    assert [(r.path, r.ok, r.error) for r in job.results] == [(a, False, "access denied"), (b, True, None)]
    store = svc.store()
    try:
        assert store.lookup(a) is not None and store.lookup(b) is None
    finally:
        store.close()
    assert {(e.path, e.ok, e.error) for e in svc.history.list()} == {(a, False, "access denied"), (b, True, None)}


def test_job_fails_when_every_item_fails(tree):
    a = tree.write("a.bin", 1000)
    tree.scan()
    tree.services.bin.send_errors[a] = OSError("nope")
    job = wait_finished(tree.services, tree.services.jobs.submit("recycle", [a]).id)
    assert job.state == "failed"


def test_jobs_api_409_payload(tree, api):
    a = tree.write("a.bin", 1000)
    gone = str(tree.root / "gone.bin")
    tree.scan()
    r = api.post("/jobs", json={"action": "recycle", "paths": [a, gone]})
    assert r.status_code == 409
    body = r.json()
    assert body["detail"] and body["problems"] == [{"path": gone, "reason": "not found, rescan first"}]
    assert api.get("/jobs").json()["jobs"] == []
    assert not tree.services.scan_state.job_running
    assert api.post("/jobs", json={"action": "recycle", "paths": []}).status_code == 422
    assert api.post("/jobs", json={"action": "shred", "paths": [a]}).status_code == 422


def test_jobs_api_roundtrip(tree, api):
    a = tree.write("a.bin", 1000)
    tree.scan()
    r = api.post("/jobs", json={"action": "recycle", "paths": [a]})
    assert r.status_code == 201
    job = r.json()
    assert set(job) == {"id", "action", "paths", "destination", "state", "done_bytes", "total_bytes",
                        "current", "results", "created_at", "finished_at"}
    wait_finished(tree.services, job["id"])
    got = api.get(f"/jobs/{job['id']}").json()
    assert got["state"] == "done" and got["results"][0]["ok"] is True
    assert [j["id"] for j in api.get("/jobs").json()["jobs"]] == [job["id"]]
    assert api.get("/jobs/nope").status_code == 404
    assert api.post("/jobs/nope/cancel").status_code == 404
    history = api.get("/history", params={"limit": 5}).json()
    assert history[0]["path"] == a and history[0]["ok"] is True and history[0]["target"] is None


def test_cancel_queued_and_running(tree):
    a = tree.write("a.bin", 100)
    b = tree.write("b.bin", 100)
    c = tree.write("c.bin", 100)
    tree.scan()
    svc = tree.services
    blocker = BlockingSend(svc.bin)
    first = svc.jobs.submit("recycle", [a, b])
    assert blocker.started.wait(10)
    second = svc.jobs.submit("recycle", [c])
    assert svc.jobs.cancel(second.id).state == "cancelled"
    assert svc.jobs.get(second.id).finished_at is not None
    svc.jobs.cancel(first.id)
    blocker.release.set()
    first = wait_finished(svc, first.id)
    assert first.state == "cancelled"
    assert [r.path for r in first.results] == [a]  # stopped before b
    assert ("send", c) not in svc.bin.calls and ("send", b) not in svc.bin.calls


def test_queued_job_is_rechecked_when_it_starts(tree):
    a = tree.write("a.bin", 100)
    b = tree.write("b.bin", 100)
    tree.scan()
    svc = tree.services
    blocker = BlockingSend(svc.bin)
    first = svc.jobs.submit("recycle", [a])
    assert blocker.started.wait(10)
    second = svc.jobs.submit("recycle", [b])
    os.remove(b)  # changes while the job waits in the queue
    blocker.release.set()
    second = wait_finished(svc, second.id)
    assert second.state == "failed"
    assert [(r.path, r.ok, r.error) for r in second.results] == [(b, False, "not found, rescan first")]
    assert ("send", b) not in svc.bin.calls
    assert svc.jobs.get(first.id).state == "done"


def test_job_blocks_scan_and_empty(tree, api):
    a = tree.write("a.bin", 100)
    tree.scan()
    svc = tree.services
    blocker = BlockingSend(svc.bin)
    job = svc.jobs.submit("recycle", [a])
    assert blocker.started.wait(10)
    assert svc.scan_state.job_running and svc.jobs.busy()
    assert api.post("/scan").status_code == 409
    assert api.post("/recycle-bin/empty").status_code == 409
    blocker.release.set()
    wait_finished(svc, job.id)
    assert not svc.scan_state.job_running


def test_empty_recycle_bin(tree, api):
    r = api.post("/recycle-bin/empty")
    assert r.status_code == 200
    assert r.json() == {"bytes": 0, "count": 0, "capacity": 100 * 1024 ** 3, "nuke_on_delete": False}
    drive = os.path.splitdrive(str(tree.root))[0] + "\\"
    assert ("empty", drive) in tree.services.bin.calls


def test_windows_bin_refuses_drives_without_a_bin(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from diskagent import recyclebin
    from diskagent.recyclebin import RecycleBinError, WindowsRecycleBin

    sent = []
    monkeypatch.setattr(recyclebin, "_kernel32", SimpleNamespace(GetDriveTypeW=lambda root: 4))  # remote
    monkeypatch.setattr(recyclebin, "send2trash", sent.append)
    f = tmp_path / "x.bin"
    f.write_bytes(b"x")
    with pytest.raises(RecycleBinError, match="no Recycle Bin"):
        WindowsRecycleBin().send(str(f))
    with pytest.raises(RecycleBinError, match="no Recycle Bin"):
        WindowsRecycleBin().status(str(f))
    assert sent == [] and f.exists()


def test_windows_bin_empty_of_an_empty_bin_is_ok(monkeypatch):
    from types import SimpleNamespace

    from diskagent import recyclebin
    from diskagent.recyclebin import BinStatus, RecycleBinError, WindowsRecycleBin

    calls = []
    monkeypatch.setattr(recyclebin, "_shell32", SimpleNamespace(
        SHEmptyRecycleBinW=lambda hwnd, root, flags: calls.append((root, flags)) or -2147418113))  # E_UNEXPECTED
    monkeypatch.setattr(WindowsRecycleBin, "status", lambda self, drive: BinStatus(0, 0, 100, False))
    WindowsRecycleBin().empty("C:\\")
    assert calls == [("C:\\", 7)]
    monkeypatch.setattr(WindowsRecycleBin, "status", lambda self, drive: BinStatus(10, 1, 100, False))
    with pytest.raises(RecycleBinError, match="0x8000FFFF"):
        WindowsRecycleBin().empty("C:\\")


POLICY_KEY = r"Software\Microsoft\Windows\CurrentVersion\Policies\Explorer"
BITBUCKET_KEY = r"Software\Microsoft\Windows\CurrentVersion\Explorer\BitBucket\Volume\{guid}"


@pytest.fixture
def registry(monkeypatch):
    """WindowsRecycleBin.status() on C:\\ with an empty bin and a fake registry: {(hive, key, name): value}."""
    from types import SimpleNamespace

    from diskagent import recyclebin

    values = {}
    monkeypatch.setattr(recyclebin, "_reg_dword", lambda hive, key, name: values.get((hive, key, name)))
    monkeypatch.setattr(recyclebin, "_require_fixed_drive", lambda root: None)
    monkeypatch.setattr(recyclebin.winapi, "volume_guid", lambda root: "{guid}")
    monkeypatch.setattr(recyclebin, "_shell32", SimpleNamespace(SHQueryRecycleBinW=lambda root, info: 0))
    return values


@pytest.mark.parametrize("hive_name", ["HKEY_CURRENT_USER", "HKEY_LOCAL_MACHINE"])
def test_no_recycle_files_policy_counts_as_nuke_on_delete(registry, hive_name):
    import winreg

    from diskagent.recyclebin import WindowsRecycleBin

    hive = getattr(winreg, hive_name)
    registry[(winreg.HKEY_CURRENT_USER, BITBUCKET_KEY, "MaxCapacity")] = 1000
    status = WindowsRecycleBin().status("C:\\")
    assert (status.capacity, status.nuke_on_delete) == (1000 * 1024 ** 2, False)
    registry[(hive, POLICY_KEY, "NoRecycleFiles")] = 0
    assert WindowsRecycleBin().status("C:\\").nuke_on_delete is False
    registry[(hive, POLICY_KEY, "NoRecycleFiles")] = 1
    assert WindowsRecycleBin().status("C:\\").nuke_on_delete is True


def test_nuke_on_delete_setting_still_counts(registry):
    import winreg

    from diskagent.recyclebin import WindowsRecycleBin

    registry[(winreg.HKEY_CURRENT_USER, BITBUCKET_KEY, "NukeOnDelete")] = 1
    assert WindowsRecycleBin().status("C:\\").nuke_on_delete is True


def test_grown_folder_is_never_sent(tree, no_bin_margin):
    from diskagent.jobs import PreflightError
    from diskagent.recyclebin import BinStatus

    tree.write("proj/a.bin", 100)
    folder = str(tree.root / "proj")
    tree.scan()
    tree.write("proj/grown.bin", 5000)
    svc = tree.services
    svc.bin.bin_status = BinStatus(8000, 1, 10000, False)
    with pytest.raises(PreflightError):
        svc.jobs.submit("recycle", [folder])
    assert not any(c[0] == "send" for c in svc.bin.calls)


def test_total_bytes_uses_the_size_on_disk(tree):
    tree.write("proj/a.bin", 100)
    folder = str(tree.root / "proj")
    tree.scan()
    tree.write("proj/grown.bin", 400)
    job = tree.services.jobs.submit("recycle", [folder])
    assert job.total_bytes == 500
    job = wait_finished(tree.services, job.id)
    assert job.results[0].before == 500 and job.done_bytes == 500


def test_item_refused_when_the_bin_fills_mid_job(tree, no_bin_margin):
    from dataclasses import replace

    from diskagent.recyclebin import BinStatus

    a = tree.write("a.bin", 3000)
    b = tree.write("b.bin", 3000)
    tree.scan()
    svc = tree.services
    fake = svc.bin
    fake.bin_status = BinStatus(0, 0, 10000, False)
    real_send = fake.send

    def send_and_fill(path):
        real_send(path)
        fake.bin_status = replace(fake.bin_status, bytes=fake.bin_status.bytes + 5000)  # + a's 3000: 2000 left

    fake.send = send_and_fill
    job = wait_finished(svc, svc.jobs.submit("recycle", [a, b]).id)
    assert [(r.path, r.ok) for r in job.results] == [(a, True), (b, False)]
    assert job.results[1].error.startswith("doesn't fit in the Recycle Bin:")
    assert ("send", b) not in fake.calls
    assert job.state == "done"


def test_item_refused_when_it_grew_mid_job(tree, no_bin_margin):
    from diskagent.recyclebin import BinStatus

    a = tree.write("a.bin", 100)
    tree.write("proj/x.bin", 100)
    folder = str(tree.root / "proj")
    tree.scan()
    svc = tree.services
    svc.bin.bin_status = BinStatus(0, 0, 3000, False)
    blocker = BlockingSend(svc.bin)
    job = svc.jobs.submit("recycle", [a, folder])
    assert blocker.started.wait(10)
    tree.write("proj/grown.bin", 5000)  # grows while the first item is being sent
    blocker.release.set()
    job = wait_finished(svc, job.id)
    assert [(r.path, r.ok) for r in job.results] == [(a, True), (folder, False)]
    assert job.results[1].error.startswith("bigger than the whole Recycle Bin")
    assert ("send", folder) not in svc.bin.calls


# ---- safety margin and post-send check ------------------------------------------
GB = 1024 ** 3
MB = 1024 ** 2


def test_bin_margin_is_one_percent_but_at_least_256_mib():
    from diskagent.jobs import bin_margin

    assert bin_margin(10 * GB) == 256 * MB
    assert bin_margin(100 * GB) == GB
    assert bin_margin(0) == 256 * MB


def test_preflight_keeps_the_margin_free(tree):
    from diskagent.jobs import PreflightError, preflight_recycle
    from diskagent.recyclebin import BinStatus

    a = tree.write("a.bin", 1000)
    b = tree.write("b.bin", 400)
    tree.scan()
    tree.services.bin.bin_status = BinStatus(99 * GB - 500, 9, 100 * GB, False)  # 1 GB + 500 bytes free
    with pytest.raises(PreflightError) as exc:
        preflight_recycle(tree.ctx, [a])  # 1000 bytes would leave less than the 1 GB margin
    assert [p.reason for p in exc.value.problems] == [
        "doesn't fit in the Recycle Bin: 1.0 GB free of 100.0 GB, and 1.0 GB must stay spare; empty it first"]
    preflight_recycle(tree.ctx, [b])


def test_item_refused_inside_the_margin(tree):
    from dataclasses import replace

    from diskagent.recyclebin import BinStatus

    a = tree.write("a.bin", 300)
    b = tree.write("b.bin", 300)
    tree.scan()
    svc = tree.services
    svc.bin.bin_status = BinStatus(99 * GB - 1000, 9, 100 * GB, False)  # room for 1000 bytes beyond the margin
    real_send = svc.bin.send

    def send_and_fill(path):
        real_send(path)
        svc.bin.bin_status = replace(svc.bin.bin_status, bytes=svc.bin.bin_status.bytes + 500)

    svc.bin.send = send_and_fill
    job = wait_finished(svc, svc.jobs.submit("recycle", [a, b]).id)
    assert [(r.path, r.ok) for r in job.results] == [(a, True), (b, False)]
    assert job.results[1].error.startswith("doesn't fit in the Recycle Bin:")
    assert ("send", b) not in svc.bin.calls


NOT_IN_BIN = "Windows did not put this in the Recycle Bin — it may have been deleted permanently"


def test_item_that_did_not_reach_the_bin_is_reported(tree, caplog):
    from dataclasses import replace

    a = tree.write("a.bin", 1000)
    b = tree.write("b.bin", 2000)
    tree.scan()
    svc = tree.services
    svc.bin.grows = False

    def delete_permanently(path):  # what a nuking bin does: gone, and the bin didn't grow
        svc.bin.calls.append(("send", path))
        if path == a:
            os.remove(path)
        else:
            svc.bin.bin_status = replace(svc.bin.bin_status, count=svc.bin.bin_status.count + 1)

    svc.bin.send = delete_permanently
    with caplog.at_level("ERROR", logger="diskagent"):
        job = wait_finished(svc, svc.jobs.submit("recycle", [a, b]).id)
    assert [(r.path, r.ok, r.error) for r in job.results] == [(a, False, NOT_IN_BIN), (b, True, None)]
    assert {(e.path, e.ok, e.error) for e in svc.history.list()} == {(a, False, NOT_IN_BIN), (b, True, None)}
    store = svc.store()
    try:
        assert store.lookup(a) is None  # gone from disk either way
    finally:
        store.close()
    assert any(a in r.getMessage() and NOT_IN_BIN in r.getMessage() for r in caplog.records)


def test_bin_that_cannot_be_checked_after_sending_is_reported(tree):
    from diskagent.recyclebin import RecycleBinError

    a = tree.write("a.bin", 1000)
    tree.scan()
    svc = tree.services
    real_send = svc.bin.send

    def send_then_fail(path):
        real_send(path)
        svc.bin.status_error = RecycleBinError("shell said no")

    svc.bin.send = send_then_fail
    job = wait_finished(svc, svc.jobs.submit("recycle", [a]).id)
    assert not job.results[0].ok
    assert job.results[0].error == ("sent to the Recycle Bin, but the bin can't be checked: shell said no; "
                                    "look in the Recycle Bin before emptying it")
