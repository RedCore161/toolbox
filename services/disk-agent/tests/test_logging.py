import logging
import sqlite3
from logging.handlers import RotatingFileHandler

import pytest

from diskagent import api as api_module
from diskagent import logs
from diskagent.store import Store
from tests.conftest import MB, make_config, make_services
from tests.test_jobs_recycle import wait_finished


@pytest.fixture
def log_file(tmp_path):
    config = make_config(tmp_path, token="tok-SECRET-123", synology_password="pw-SECRET-456")
    handler = logs.setup(config)
    yield config, handler
    logs.log.removeHandler(handler)
    handler.close()


def test_setup_writes_a_rotating_log_without_secrets(log_file):
    config, handler = log_file
    assert isinstance(handler, RotatingFileHandler)
    assert handler.baseFilename == str(config.data_dir / "agent.log")
    assert (handler.maxBytes, handler.backupCount) == (2 * MB, 4)
    logging.getLogger("diskagent.jobs").info("hello from a job")
    handler.flush()
    text = (config.data_dir / "agent.log").read_text(encoding="utf-8")
    assert "disk agent starting" in text and "hello from a job" in text
    assert "SECRET" not in text


def test_setup_twice_keeps_one_file_handler(log_file):
    config, first = log_file
    second = logs.setup(config)
    try:
        assert [h for h in logs.log.handlers if isinstance(h, RotatingFileHandler)] == [second]
    finally:
        logs.log.removeHandler(second)
        second.close()


def messages(caplog, level=logging.INFO):
    return [r.getMessage() for r in caplog.records if r.levelno >= level and r.name.startswith("diskagent")]


def test_scan_start_end_and_error_are_logged(tmp_path, caplog, monkeypatch):
    root = tmp_path / "tree"
    root.mkdir()
    (root / "a.bin").write_bytes(b"x" * 100)
    services = make_services(tmp_path, scan_roots=(str(root),))
    with caplog.at_level(logging.INFO, logger="diskagent"):
        api_module.run_scan(services, 50 * MB)
    text = "\n".join(messages(caplog))
    assert "scan started" in text and "scan finished" in text

    def failing_scan(*args):
        raise RuntimeError("disk exploded")

    monkeypatch.setattr(api_module, "scan", failing_scan)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="diskagent"):
        api_module.run_scan(services, 50 * MB)
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert errors and "scan failed" in errors[0].getMessage() and errors[0].exc_info


def test_every_item_result_is_logged(tree, caplog):
    a = tree.write("a.bin", 1000)
    b = tree.write("b.bin", 2000)
    tree.scan()
    svc = tree.services
    svc.bin.send_errors[a] = OSError("access denied")
    with caplog.at_level(logging.INFO, logger="diskagent"):
        wait_finished(svc, svc.jobs.submit("recycle", [a, b]).id)
    text = "\n".join(messages(caplog))
    assert f"recycle {a}" in text and "access denied" in text
    assert f"recycle {b}" in text and "ok" in text


def test_history_failure_is_logged_and_the_job_goes_on(tree, caplog, monkeypatch):
    a = tree.write("a.bin", 1000)
    b = tree.write("b.bin", 2000)
    tree.scan()
    svc = tree.services

    def broken_add(entry):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(svc.history, "add", broken_add)
    with caplog.at_level(logging.INFO, logger="diskagent"):
        job = wait_finished(svc, svc.jobs.submit("recycle", [a, b]).id)
    assert job.state == "done"
    assert [(r.path, r.ok, r.error) for r in job.results] == [(a, True, None), (b, True, None)]
    failures = [r for r in caplog.records if r.levelno >= logging.ERROR and "history" in r.getMessage()]
    assert len(failures) == 2 and all(r.exc_info for r in failures)


def test_store_update_failure_is_logged(tree, caplog, monkeypatch):
    a = tree.write("a.bin", 1000)
    tree.scan()
    svc = tree.services

    def broken(self, path):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(Store, "apply_removed", broken)
    with caplog.at_level(logging.INFO, logger="diskagent"):
        job = wait_finished(svc, svc.jobs.submit("recycle", [a]).id)
    assert job.results[0].ok
    failures = [r for r in caplog.records if r.levelno >= logging.ERROR and "scan store" in r.getMessage()]
    assert failures and failures[0].exc_info
