"""GET /jobs: one full load, then only what changed since the cursor it returned."""
import threading
from dataclasses import asdict

import pytest
from fastapi.testclient import TestClient

from diskagent.api import create_app
from diskagent.jobs import ItemResult
from tests.conftest import TOKEN
from tests.test_jobs_recycle import BlockingSend, wait_finished, wait_until

UPDATE_KEYS = {"id", "state", "done_bytes", "current", "finished_at", "results_added"}


@pytest.fixture
def api(tree):
    with TestClient(create_app(tree.services.config, tree.services)) as c:
        c.headers["X-Agent-Token"] = TOKEN
        yield c


def test_full_load_without_cursor(tree, api):
    a = tree.write("a.bin", 100)
    tree.scan()
    job = wait_finished(tree.services, tree.services.jobs.submit("recycle", [a]).id)
    body = api.get("/jobs").json()
    assert body["full"] is True and set(body) == {"cursor", "full", "jobs"}
    assert body["jobs"] == [asdict(job)]
    assert isinstance(body["cursor"], str) and body["cursor"]


def test_nothing_changed_is_an_empty_delta(tree):
    a = tree.write("a.bin", 100)
    tree.scan()
    jobs = tree.services.jobs
    wait_finished(tree.services, jobs.submit("recycle", [a]).id)
    cursor = jobs.changes(None)["cursor"]
    assert jobs.changes(cursor) == {"cursor": cursor, "full": False, "added": [], "updated": [], "removed": []}


def test_new_job_comes_whole_then_only_its_changes(tree):
    a = tree.write("a.bin", 100)
    b = tree.write("b.bin", 200)
    tree.scan()
    svc = tree.services
    cursor = svc.jobs.changes(None)["cursor"]
    blocker = BlockingSend(svc.bin)
    job = svc.jobs.submit("recycle", [a, b])
    assert blocker.started.wait(10)

    first = svc.jobs.changes(cursor)
    assert first["full"] is False and first["updated"] == [] and first["removed"] == []
    assert [j["id"] for j in first["added"]] == [job.id]
    assert first["added"][0]["paths"] == [a, b] and first["added"][0]["state"] == "running"

    blocker.release.set()
    wait_finished(svc, job.id)
    second = svc.jobs.changes(first["cursor"])
    assert second["added"] == [] and second["removed"] == []
    [update] = second["updated"]
    assert set(update) == UPDATE_KEYS  # never the paths again
    assert update["id"] == job.id and update["state"] == "done" and update["done_bytes"] == 300
    assert [r["path"] for r in update["results_added"]] == [a, b]

    assert svc.jobs.changes(second["cursor"])["updated"] == []


def test_only_new_results_are_sent(tree):
    a = tree.write("a.bin", 100)
    b = tree.write("b.bin", 200)
    tree.scan()
    svc = tree.services
    fake = svc.bin
    send, step, calls = fake.send, threading.Semaphore(0), []

    def one_at_a_time(path):
        calls.append(path)
        assert step.acquire(timeout=10)
        send(path)

    fake.send = one_at_a_time
    job = svc.jobs.submit("recycle", [a, b])
    wait_until(lambda: calls == [a])
    cursor = svc.jobs.changes(None)["cursor"]
    step.release()  # a goes through, b waits
    wait_until(lambda: calls == [a, b] and len(job.results) == 1)
    mid = svc.jobs.changes(cursor)
    [update] = mid["updated"]
    assert [r["path"] for r in update["results_added"]] == [a]
    step.release()
    wait_finished(svc, job.id)
    [update] = svc.jobs.changes(mid["cursor"])["updated"]
    assert [r["path"] for r in update["results_added"]] == [b]


def test_trimmed_jobs_are_reported_as_removed(tree, monkeypatch):
    from diskagent import jobs as jobs_module

    monkeypatch.setattr(jobs_module, "JOBS_KEPT", 1)
    a = tree.write("a.bin", 100)
    b = tree.write("b.bin", 100)
    tree.scan()
    svc = tree.services
    old = wait_finished(svc, svc.jobs.submit("recycle", [a]).id)
    cursor = svc.jobs.changes(None)["cursor"]
    new = wait_finished(svc, svc.jobs.submit("recycle", [b]).id)
    delta = svc.jobs.changes(cursor)
    assert delta["removed"] == [old.id]
    assert [j["id"] for j in delta["added"]] == [new.id]


@pytest.mark.parametrize("cursor", ["", "garbage", "otherepoch:1", "x:y"])
def test_unusable_cursor_gets_a_full_list(tree, cursor):
    body = tree.services.jobs.changes(cursor)
    assert body["full"] is True and body["jobs"] == []


def test_cursor_from_another_agent_run_gets_a_full_list(tree):
    epoch, rev = tree.services.jobs.changes(None)["cursor"].split(":")
    assert tree.services.jobs.changes(f"{epoch}x:{rev}")["full"] is True
    assert tree.services.jobs.changes(f"{epoch}:{int(rev) + 5}")["full"] is True  # from the future


def test_cursor_older_than_the_removal_log_gets_a_full_list(tree, monkeypatch):
    from diskagent import jobs as jobs_module

    monkeypatch.setattr(jobs_module, "JOBS_KEPT", 1)
    monkeypatch.setattr(jobs_module, "REMOVALS_KEPT", 1)
    paths = [tree.write(f"{n}.bin", 100) for n in "abc"]
    tree.scan()
    svc = tree.services
    cursor = svc.jobs.changes(None)["cursor"]
    for p in paths:
        wait_finished(svc, svc.jobs.submit("recycle", [p]).id)
        svc.jobs.changes(None)  # someone else polls, so each job is seen before it is trimmed
    assert svc.jobs.changes(cursor)["full"] is True


def test_finished_state_never_arrives_without_its_results(tree):
    """The worker appends a result before it sets the state, so a 'done' in a delta carries every result."""
    a = tree.write("a.bin", 100)
    tree.scan()
    svc = tree.services
    job = wait_finished(svc, svc.jobs.submit("recycle", [a]).id)
    full = svc.jobs.changes(None)
    assert full["jobs"][0]["state"] == "done" and len(full["jobs"][0]["results"]) == 1


def test_crashed_job_records_its_result_before_failing(tree, monkeypatch):
    from diskagent import jobs as jobs_module

    a = tree.write("a.bin", 100)
    tree.scan()
    svc = tree.services
    states_at_append = []
    job_ref = {}

    class Results(list):
        def append(self, item):
            states_at_append.append(job_ref["job"].state)
            super().append(item)

    def boom(self, job):
        job_ref["job"] = job
        job.results = Results()
        raise RuntimeError("runner bug")

    monkeypatch.setattr(jobs_module.JobRunner, "_run", boom)
    job = wait_finished(svc, svc.jobs.submit("recycle", [a]).id)
    assert job.state == "failed" and states_at_append == ["running"]
    assert isinstance(job.results[0], ItemResult)
