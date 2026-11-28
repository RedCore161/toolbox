"""Moves of many small files copy several at a time; items already in an unfinished job are refused."""
import os
import threading
import time

import pytest

from diskagent import mover
from diskagent.jobs import IN_A_JOB, PreflightError
from diskagent.mover import CANCELLED
from diskagent.paths import mirror_path
from tests.test_archive import read_all
from tests.test_jobs_recycle import BlockingSend, wait_finished
from tests.test_mover import copying, fresh_cache, job_for, mtree  # noqa: F401 - fixtures

MB = 1024 ** 2


def many_small(tree, n=40):
    folder = tree.root / "many"
    for i in range(n):
        sub = folder / f"d{i % 4}"
        sub.mkdir(parents=True, exist_ok=True)
        (sub / f"f{i}.txt").write_bytes(os.urandom(1000 + i))
    return str(folder)


@pytest.fixture
def concurrency(monkeypatch):
    """Records how many copy_verified calls run at once; each takes a little while."""
    real, lock, state = mover.copy_verified, threading.Lock(), {"now": 0, "max": 0, "calls": 0}

    def tracked(src, dst, progress, cancel):
        with lock:
            state["now"] += 1
            state["calls"] += 1
            state["max"] = max(state["max"], state["now"])
        try:
            time.sleep(0.02)
            real(src, dst, progress, cancel)
        finally:
            with lock:
                state["now"] -= 1

    monkeypatch.setattr(mover, "copy_verified", tracked)
    return state


def test_small_files_are_copied_several_at_a_time(mtree, tmp_path, copying, concurrency):
    folder = many_small(mtree)
    original = read_all(folder)
    mtree.scan()
    seen = []
    dest = str(tmp_path / "dest")
    r = mover.move_item(mtree.ctx, job_for(folder, dest), folder, seen.append, threading.Event())
    assert r.ok, r.error
    assert read_all(mirror_path(folder, dest)) == original and not os.path.exists(folder)
    assert concurrency["calls"] == 40
    assert 1 < concurrency["max"] <= mover.COPY_WORKERS
    assert seen[-1] == r.before == sum(1000 + i for i in range(40))
    assert seen == sorted(seen)  # the total never goes backwards


def test_big_files_are_copied_one_at_a_time(mtree, tmp_path, copying, concurrency):
    folder = mtree.root / "big"
    folder.mkdir()
    for name in ("one.bin", "two.bin", "three.bin"):
        (folder / name).write_bytes(os.urandom(mover.SMALL_FILE))
    mtree.scan()
    r = mover.move_item(mtree.ctx, job_for(str(folder), str(tmp_path / "dest")), str(folder), lambda n: None,
                        threading.Event())
    assert r.ok, r.error
    assert concurrency["max"] == 1


def test_one_bad_small_file_fails_the_item_and_cleans_up(mtree, tmp_path, copying, monkeypatch):
    folder = many_small(mtree)
    original = read_all(folder)
    mtree.scan()
    real_hash = mover._sha256

    def corrupt_one(path):
        if path.endswith("f7.txt.partial"):
            with open(path, "r+b") as f:
                byte = f.read(1)
                f.seek(0)
                f.write(bytes([byte[0] ^ 0xFF]))
        return real_hash(path)

    monkeypatch.setattr(mover, "_sha256", corrupt_one)
    dest = tmp_path / "dest"
    r = mover.move_item(mtree.ctx, job_for(folder, str(dest)), folder, lambda n: None, threading.Event())
    assert (r.ok, r.error) == (False, "the copy doesn't match the original: f7.txt; nothing was deleted")
    assert read_all(folder) == original
    assert not dest.exists()


def test_cancel_while_small_files_copy(mtree, tmp_path, copying, concurrency):
    folder = many_small(mtree)
    original = read_all(folder)
    mtree.scan()
    cancel = threading.Event()

    def progress(n):
        if n > 5000:
            cancel.set()

    dest = tmp_path / "dest"
    r = mover.move_item(mtree.ctx, job_for(folder, str(dest)), folder, progress, cancel)
    assert (r.ok, r.error) == (False, CANCELLED)
    assert concurrency["calls"] < 40  # stopped early
    assert read_all(folder) == original and not dest.exists()


# ---- the same item twice ---------------------------------------------------------
def test_item_in_an_unfinished_job_is_refused(tree):
    a = tree.write("a.bin", 100)
    b = tree.write("proj/b.bin", 100)
    c = tree.write("c.bin", 100)
    proj = str(tree.root / "proj")
    tree.scan()
    svc = tree.services
    blocker = BlockingSend(svc.bin)
    running = svc.jobs.submit("recycle", [a])
    assert blocker.started.wait(10)
    queued = svc.jobs.submit("recycle", [proj])
    for paths, clash in (([a], a), ([b], b), ([str(tree.root)], str(tree.root))):
        with pytest.raises(PreflightError) as exc:
            svc.jobs.submit("recycle", paths)
        assert [(p.path, p.reason) for p in exc.value.problems] == [(clash, IN_A_JOB)]
    with pytest.raises(PreflightError) as exc:
        svc.jobs.submit("recycle", [c, a])  # only the clashing item is named
    assert [p.path for p in exc.value.problems] == [a]
    blocker.release.set()
    wait_finished(svc, running.id)
    wait_finished(svc, queued.id)
    job = wait_finished(svc, svc.jobs.submit("recycle", [c]).id)  # finished jobs don't block anything
    assert job.state == "done"


def test_item_in_an_unfinished_job_gets_409(tree):
    from fastapi.testclient import TestClient

    from diskagent.api import create_app
    from tests.conftest import TOKEN

    a = tree.write("a.bin", 100)
    tree.scan()
    svc = tree.services
    blocker = BlockingSend(svc.bin)
    svc.jobs.submit("recycle", [a])
    assert blocker.started.wait(10)
    with TestClient(create_app(svc.config, svc)) as api:
        api.headers["X-Agent-Token"] = TOKEN
        r = api.post("/jobs", json={"action": "move", "paths": [a], "destination": str(tree.root.parent / "x")})
        assert r.status_code == 409
        assert r.json()["problems"] == [{"path": a, "reason": IN_A_JOB}]
    blocker.release.set()
