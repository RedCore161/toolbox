import threading

from fastapi.testclient import TestClient

from diskagent import api as api_module
from diskagent.api import create_app
from types import SimpleNamespace

import pytest

from diskagent import recyclebin
from diskagent.recyclebin import BinStatus, RecycleBinError, WindowsRecycleBin
from diskagent.store import Store
from tests.conftest import MB, NOW, TOKEN, make_services

SUMMARY_KEYS = {"drive", "scan", "threshold_bytes", "big_files", "reclaimable_bytes", "recycle_bin",
                "types", "quick_wins", "recycle_bin_error"}


def wait_for_scan(services, timeout=30):
    t = services.scan_state.thread
    assert t is not None
    t.join(timeout)
    assert not t.is_alive()


def test_summary_without_scan(client, services):
    body = client.get("/summary").json()
    assert set(body) == SUMMARY_KEYS
    assert body["scan"]["state"] == "idle"
    assert body["scan"]["finished_at"] is None
    assert body["scan"]["error"] is None
    assert body["big_files"] == {"count": 0, "bytes": 0}
    assert body["reclaimable_bytes"] == 0
    assert body["types"] == [] and body["quick_wins"] == []
    assert body["threshold_bytes"] == services.config.threshold_bytes
    assert body["drive"]["total"] > 0


def test_summary_shape(client, services, small_store):
    services.bin.bin_status = BinStatus(5 * MB, 7, 500 * MB, True)
    body = client.get("/summary").json()
    assert set(body) == SUMMARY_KEYS
    assert body["recycle_bin"] == {"bytes": 5 * MB, "count": 7, "capacity": 500 * MB, "nuke_on_delete": True}
    assert set(body["drive"]) == {"root", "total", "used", "free"}
    scan = body["scan"]
    assert scan["state"] == "idle" and scan["finished_at"] == NOW and scan["started_at"] == NOW - 60
    assert scan["skipped_folders"] == 2 and scan["atime_reliable"] is True and scan["progress"] is None
    assert body["threshold_bytes"] == 250 * MB
    assert body["big_files"] == {"count": 3, "bytes": 960 * MB}
    assert body["reclaimable_bytes"] == 700 * MB  # safe + check, not keep
    assert {t["type"]: (t["bytes"], t["count"]) for t in body["types"]} == {
        "video": (300 * MB, 1), "log": (400 * MB, 1), "disk_image": (260 * MB, 1)}
    assert services.bin.calls and services.bin.calls[-1][0] == "status"


def test_requires_token(client, small_store):
    for url in ("/summary", "/files", "/folders"):
        assert client.get(url, headers={"X-Agent-Token": "nope"}).status_code == 401
    assert client.post("/scan", headers={"X-Agent-Token": "nope"}).status_code == 401


def test_files_filters_pass_through(client, small_store):
    body = client.get("/files").json()
    assert body["total"] == 3 and [i["size"] for i in body["items"]] == [400 * MB, 300 * MB, 260 * MB]
    assert set(body["items"][0]) == {"path", "size", "mtime", "atime", "type", "safety", "reason", "dup_group"}
    assert client.get("/files", params={"type": "video"}).json()["total"] == 1
    assert client.get("/files", params={"safety": "safe"}).json()["items"][0]["path"] == "C:\\a\\b\\old.log"
    assert client.get("/files", params={"folder": "C:\\A\\B"}).json()["total"] == 2
    assert client.get("/files", params={"q": "SYS"}).json()["total"] == 1
    assert client.get("/files", params={"min_age_days": 100000}).json()["total"] == 0
    assert client.get("/files", params={"min_age_days": -1000}).json()["total"] == 3
    page = client.get("/files", params={"sort": "size", "desc": "false", "limit": 1, "offset": 1}).json()
    assert page["total"] == 3 and [i["size"] for i in page["items"]] == [300 * MB]
    assert client.get("/files", params={"dupes_only": "true"}).json() == {"total": 0, "items": []}
    assert client.get("/files", params={"sort": "bogus"}).status_code == 400


def test_files_without_scan(client):
    assert client.get("/files").json() == {"total": 0, "items": []}


def test_folders_root_and_404(client, small_store):
    root = client.get("/folders").json()
    assert [c["path"] for c in root["children"]] == ["C:\\a"]
    assert root["files"] == []
    view = client.get("/folders", params={"path": "C:\\A"}).json()
    assert view["folder"]["path"] == "C:\\a"
    assert [c["path"] for c in view["children"]] == ["C:\\a\\b"]
    assert [f["path"] for f in view["files"]] == ["C:\\a\\Sys.iso"]
    assert view["other_bytes"] == 200 * MB
    assert client.get("/folders", params={"path": "C:\\nope"}).status_code == 404


def test_folders_without_scan(client):
    assert client.get("/folders").json()["children"] == []
    assert client.get("/folders", params={"path": "C:\\a"}).status_code == 404


def test_scan_conflicts_while_running(client, services, monkeypatch):
    release = threading.Event()
    started = threading.Event()

    def blocking_scan(roots, rules, threshold, path, progress, cancel, now):
        started.set()
        release.wait(20)
        raise RuntimeError("stopped by test")

    monkeypatch.setattr(api_module, "scan", blocking_scan)
    assert client.post("/scan").status_code == 202
    assert started.wait(10)
    assert client.get("/summary").json()["scan"]["state"] == "scanning"
    assert client.post("/scan").status_code == 409
    release.set()
    wait_for_scan(services)


def test_scan_conflicts_while_job_runs(client, services):
    services.scan_state.job_running = True
    assert client.post("/scan").status_code == 409


def test_scan_rejects_small_threshold(client):
    assert client.post("/scan", json={"threshold_mb": 10}).status_code == 422


def test_scan_runs_and_replaces_store(tmp_path):
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "small.txt").write_bytes(b"x" * 1000)
    for name in ("a.bin", "b.bin"):  # identical big files -> one duplicate group
        (tree / name).write_bytes(b"\0" * (60 * MB))
    services = make_services(tmp_path, scan_roots=(str(tree),))
    with TestClient(create_app(services.config, services)) as c:
        c.headers["X-Agent-Token"] = TOKEN
        assert c.post("/scan", json={"threshold_mb": 50}).status_code == 202
        wait_for_scan(services)
        body = c.get("/summary").json()
        assert body["scan"]["state"] == "idle" and body["scan"]["error"] is None
        assert body["scan"]["finished_at"] is not None
        assert body["threshold_bytes"] == 50 * MB
        assert body["big_files"]["count"] == 2
        assert c.get("/files", params={"dupes_only": "true"}).json()["total"] == 2
        assert not (services.config.data_dir / "scan-new.db").exists()
        assert (services.config.data_dir / "scan.db").is_file()


def test_failed_scan_keeps_old_store(client, services, small_store, monkeypatch):
    def failing_scan(roots, rules, threshold, path, progress, cancel, now):
        raise RuntimeError("disk exploded")

    monkeypatch.setattr(api_module, "scan", failing_scan)
    before = small_store.read_bytes()
    assert client.post("/scan", json={"threshold_mb": 100}).status_code == 202
    wait_for_scan(services)
    body = client.get("/summary").json()
    assert body["scan"]["state"] == "idle"
    assert "disk exploded" in body["scan"]["error"]
    assert body["big_files"]["count"] == 3  # old results still served
    assert small_store.read_bytes() == before
    assert not (services.config.data_dir / "scan-new.db").exists()


def test_cancelled_scan_is_not_promoted(client, services, small_store, monkeypatch):
    real_scan = api_module.scan

    def cancelled_scan(roots, rules, threshold, path, progress, cancel, now):
        cancel.set()  # as if the user cancelled right after the start
        return real_scan(roots, rules, threshold, path, progress, cancel, now)

    monkeypatch.setattr(api_module, "scan", cancelled_scan)
    assert client.post("/scan").status_code == 202
    wait_for_scan(services)
    body = client.get("/summary").json()
    assert "cancel" in body["scan"]["error"].lower()
    assert body["big_files"]["count"] == 3
    assert not (services.config.data_dir / "scan-new.db").exists()


def test_windows_recycle_bin_status_is_sane():
    status = WindowsRecycleBin().status("C:\\")
    assert status.bytes >= 0 and status.count >= 0 and status.capacity >= 0
    assert isinstance(status.nuke_on_delete, bool)


def test_failed_bin_query_raises(monkeypatch):
    monkeypatch.setattr(recyclebin, "_shell32", SimpleNamespace(SHQueryRecycleBinW=lambda root, info: -2147467259))
    with pytest.raises(RecycleBinError, match="0x80004005"):
        WindowsRecycleBin().status("C:\\")


def test_summary_reports_unavailable_bin(client, services):
    def broken(drive):
        raise RecycleBinError("shell said no")

    services.bin.status = broken
    body = client.get("/summary").json()
    assert body["recycle_bin"] is None and body["recycle_bin_error"] == "shell said no"


def test_finished_scan_survives_a_reader_holding_scan_db(tmp_path, monkeypatch):
    monkeypatch.setattr(api_module, "_REPLACE_ATTEMPTS", 2)
    monkeypatch.setattr(api_module, "_REPLACE_DELAY", 0.01)
    monkeypatch.setattr(api_module, "_EXCLUSIVE_TIMEOUT", 0.05)
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "big.bin").write_bytes(b"\0" * (60 * MB))
    services = make_services(tmp_path, scan_roots=(str(tree),))
    services.config.data_dir.mkdir(parents=True, exist_ok=True)
    Store.create(services.scan_db).close()  # an old, empty scan
    with TestClient(create_app(services.config, services)) as c:
        c.headers["X-Agent-Token"] = TOKEN
        reader = Store.open(services.scan_db)  # raw reader, bypasses the gate
        assert c.post("/scan", json={"threshold_mb": 50}).status_code == 202
        wait_for_scan(services)
        assert services.scan_state.error is None
        assert (services.config.data_dir / "scan-new.db").is_file()  # kept, not discarded
        reader.close()
        body = c.get("/summary").json()  # next request promotes it
        assert body["big_files"]["count"] == 1
        assert not (services.config.data_dir / "scan-new.db").exists()
