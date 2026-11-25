import subprocess
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from diskagent import destinations
from diskagent.api import create_app
from diskagent.destinations import NOT_CONFIGURED, Destination, DestinationError
from tests.conftest import TOKEN, make_config, make_services

SECRET = "s3cr3t-Pa55"


@pytest.fixture(autouse=True)
def fresh_cache():
    destinations.clear_cache()
    yield
    destinations.clear_cache()


def configured(tmp_path, **overrides):
    values = dict(synology_host="nas", synology_share="archive", synology_folder="toolbox-cleanup",
                  synology_user="leo", synology_password=SECRET)
    values.update(overrides)
    return make_config(tmp_path, **values)


class FakeRun:
    """Stands in for subprocess.run; records each call's arguments."""

    def __init__(self, returncode=0, stdout="", stderr="", raises=None):
        self.calls = []
        self.result = SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)
        self.raises = raises

    def __call__(self, args, **kwargs):
        self.calls.append((list(args), kwargs))
        if self.raises is not None:
            raise self.raises
        return self.result


def never_run(*args, **kwargs):
    raise AssertionError("net use must not run")


def test_synology_placeholder_unavailable(tmp_path):
    config = make_config(tmp_path)  # the CHANGE_ME defaults
    assert destinations.list_destinations(config, run=never_run) == [
        Destination("synology", "Synology", r"\\synology.local\archive\toolbox-cleanup", False, NOT_CONFIGURED)]
    assert NOT_CONFIGURED == "not configured: set SYNOLOGY_* in .env"
    for field in ("synology_host", "synology_share", "synology_user", "synology_password"):
        for value in ("", "CHANGE_ME"):
            [d] = destinations.list_destinations(configured(tmp_path, **{field: value}), run=never_run)
            assert (d.available, d.reason) == (False, NOT_CONFIGURED), field
    with pytest.raises(DestinationError, match="^not configured: set SYNOLOGY_\\* in .env$"):
        destinations.resolve(make_config(tmp_path), "synology", run=never_run)


def test_net_use_called_without_logging_password(tmp_path):
    config = configured(tmp_path)
    run = FakeRun(returncode=2, stdout="",
                  stderr=f"System error 86 has occurred.\r\n\r\nThe specified network password ({SECRET}) "
                         "is not correct.\r\n")
    [d] = destinations.list_destinations(config, run=run)
    [(args, kwargs)] = run.calls
    assert args == ["net", "use", r"\\nas\archive", SECRET, "/user:leo", "/persistent:no"]
    assert kwargs.get("shell", False) is False
    assert d.path == r"\\nas\archive\toolbox-cleanup" and d.available is False
    assert d.reason.startswith("not reachable: System error 86 has occurred.")
    assert SECRET not in d.reason and "***" in d.reason

    # an exception from run (whose text holds the command line) never leaks the password either
    for raised in (subprocess.TimeoutExpired(args, 30), subprocess.CalledProcessError(2, args, SECRET, SECRET),
                   OSError(f"can't start {args}")):
        destinations.clear_cache()
        with pytest.raises(DestinationError) as exc:
            destinations.resolve(config, "synology", run=FakeRun(raises=raised))
        message = str(exc.value)
        assert message.startswith("not reachable: ") and SECRET not in message
        assert exc.value.__context__ is None and exc.value.__cause__ is None  # no traceback leak
    assert SECRET not in repr(d)


def test_net_use_1219_ok(tmp_path, monkeypatch):
    config = configured(tmp_path)
    conflict = dict(returncode=2, stderr="System error 1219 has occurred.\r\n\r\nMultiple connections to a server "
                                          "or shared resource by the same user ... are not allowed.\r\n")
    monkeypatch.setattr(destinations, "_reachable", lambda path: path == r"\\nas\archive")
    run = FakeRun(**conflict)
    assert destinations.resolve(config, "synology", run=run) == r"\\nas\archive\toolbox-cleanup"
    [d] = destinations.list_destinations(config, run=run)
    assert (d.available, d.reason) == (True, "")
    assert len(run.calls) == 1  # cached

    destinations.clear_cache()
    monkeypatch.setattr(destinations, "_reachable", lambda path: False)
    with pytest.raises(DestinationError, match="^not reachable: System error 1219"):
        destinations.resolve(config, "synology", run=FakeRun(**conflict))


def test_connect_success_is_cached_for_60_seconds(tmp_path, monkeypatch):
    config = configured(tmp_path, synology_folder="")
    clock = [1000.0]
    monkeypatch.setattr(destinations, "_clock", lambda: clock[0])
    run = FakeRun(returncode=0)
    assert destinations.resolve(config, "synology", run=run) == r"\\nas\archive"
    clock[0] += 59
    destinations.resolve(config, "synology", run=run)
    assert len(run.calls) == 1
    clock[0] += 2
    destinations.resolve(config, "synology", run=run)
    assert len(run.calls) == 2

    failing = FakeRun(returncode=2, stderr="System error 53 has occurred.\r\n\r\nThe network path was not found.")
    clock[0] += 61
    for _ in range(2):  # a failure is cached too
        with pytest.raises(DestinationError, match="^not reachable: System error 53 has occurred. "
                                                   "The network path was not found.$"):
            destinations.resolve(config, "synology", run=failing)
    assert len(failing.calls) == 1


def test_resolve_folder_paths(tmp_path):
    config = make_config(tmp_path)
    assert destinations.resolve(config, "D:\\Backup\\", run=never_run) == "D:\\Backup"
    assert destinations.resolve(config, r"\\server\share\x", run=never_run) == r"\\server\share\x"
    for bad in ("Backup", "C:Backup", "\\Backup", "..\\x"):
        with pytest.raises(DestinationError, match="^must be an absolute folder path$"):
            destinations.resolve(config, bad, run=never_run)
    for missing in (None, "", "  "):
        with pytest.raises(DestinationError, match="^no destination given$"):
            destinations.resolve(config, missing, run=never_run)


def test_destinations_endpoint(tmp_path, monkeypatch):
    monkeypatch.setattr(subprocess, "run", never_run)
    services = make_services(tmp_path)
    with TestClient(create_app(services.config, services)) as api:
        api.headers["X-Agent-Token"] = TOKEN
        r = api.get("/destinations")
    assert r.status_code == 200
    assert r.json() == [{"id": "synology", "label": "Synology", "path": r"\\synology.local\archive\toolbox-cleanup",
                         "available": False, "reason": NOT_CONFIGURED}]
