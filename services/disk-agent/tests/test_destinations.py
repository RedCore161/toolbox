import subprocess
import threading

import pytest
from fastapi.testclient import TestClient

from diskagent import destinations, winapi
from diskagent.api import create_app
from diskagent.destinations import NOT_CONFIGURED, Destination, DestinationError
from tests.conftest import TOKEN, make_config, make_services

REAL_PROBE = destinations._probe  # conftest replaces it for every test
SECRET = "pa\\ss'w\"rd-S3cret"  # a backslash and both quote kinds: escaped differently by repr()
FORMS = (SECRET, repr(SECRET)[1:-1], SECRET.replace("\\", "\\\\"))


@pytest.fixture(autouse=True)
def fresh_cache():
    destinations.clear_cache()
    yield
    destinations.clear_cache()


@pytest.fixture(autouse=True)
def no_child_processes(monkeypatch):
    def no_run(*args, **kwargs):
        raise AssertionError("no child process may be started (its command line would show the password)")

    monkeypatch.setattr(subprocess, "run", no_run)
    monkeypatch.setattr(subprocess, "Popen", no_run)


def configured(tmp_path, **overrides):
    values = dict(synology_host="nas", synology_share="archive", synology_folder="toolbox-cleanup",
                  synology_user="leo", synology_password=SECRET)
    values.update(overrides)
    return make_config(tmp_path, **values)


class FakeConnect:
    """Stands in for winapi.add_connection; records each call."""

    def __init__(self, code=0, raises=None):
        self.calls = []
        self.code = code
        self.raises = raises

    def __call__(self, remote, user, password):
        self.calls.append((remote, user, password))
        if self.raises is not None:
            raise self.raises
        return self.code


def never_connect(*args):
    raise AssertionError("must not connect")


def assert_clean(text):
    for form in FORMS:
        assert form not in text


def test_synology_placeholder_unavailable(tmp_path):
    config = make_config(tmp_path)  # the CHANGE_ME defaults
    assert destinations.list_destinations(config, connect=never_connect) == [
        Destination("synology", "Synology", r"\\synology.local\archive\toolbox-cleanup", False, NOT_CONFIGURED)]
    assert NOT_CONFIGURED == "not configured: set SYNOLOGY_* in .env"
    for field in ("synology_host", "synology_share", "synology_user", "synology_password"):
        for value in ("", "CHANGE_ME"):
            [d] = destinations.list_destinations(configured(tmp_path, **{field: value}), connect=never_connect)
            assert (d.available, d.reason) == (False, NOT_CONFIGURED), field
    with pytest.raises(DestinationError, match="^not configured: set SYNOLOGY_\\* in .env$"):
        destinations.resolve(make_config(tmp_path), "synology", connect=never_connect)


def test_connect_passes_credentials_without_leaking_them(tmp_path):
    config = configured(tmp_path)
    connect = FakeConnect(code=86)  # ERROR_INVALID_PASSWORD
    [d] = destinations.list_destinations(config, connect=connect)
    assert connect.calls == [(r"\\nas\archive", "leo", SECRET)]
    assert d.path == r"\\nas\archive\toolbox-cleanup" and d.available is False
    assert d.reason == f"not reachable: {winapi.error_text(86)}"
    assert_clean(d.reason)
    assert_clean(repr(d))

    # an exception from the connect never contributes its text (it could hold the credentials)
    for raised in (OSError(f"can't connect with {SECRET!r}"), ValueError([SECRET]), RuntimeError(SECRET)):
        destinations.clear_cache()
        with pytest.raises(DestinationError) as exc:
            destinations.resolve(config, "synology", connect=FakeConnect(raises=raised))
        message = str(exc.value)
        assert message == f"not reachable: the connection couldn't be started ({type(raised).__name__})"
        assert exc.value.__context__ is None and exc.value.__cause__ is None  # no traceback leak


def test_connect_timeout(tmp_path, monkeypatch):
    assert destinations._timed_out() == "not reachable: the NAS didn't answer within 60 s"
    monkeypatch.setattr(destinations, "CONNECT_TIMEOUT", 0.05)
    release = threading.Event()

    def hangs(remote, user, password):
        release.wait(5)
        return 0

    try:
        with pytest.raises(DestinationError) as exc:
            destinations.resolve(configured(tmp_path), "synology", connect=hangs)
    finally:
        release.set()
    assert str(exc.value) == destinations._timed_out()
    assert_clean(str(exc.value))


def test_connect_1219_ok(tmp_path, monkeypatch):
    config = configured(tmp_path)
    monkeypatch.setattr(destinations, "_reachable", lambda path: path == r"\\nas\archive")
    connect = FakeConnect(code=1219)  # ERROR_SESSION_CREDENTIAL_CONFLICT
    assert destinations.resolve(config, "synology", connect=connect) == r"\\nas\archive\toolbox-cleanup"
    [d] = destinations.list_destinations(config, connect=connect)
    assert (d.available, d.reason) == (True, "")
    assert len(connect.calls) == 1  # cached

    destinations.clear_cache()
    monkeypatch.setattr(destinations, "_reachable", lambda path: False)
    with pytest.raises(DestinationError, match="^not reachable: already connected with other credentials$"):
        destinations.resolve(config, "synology", connect=FakeConnect(code=1219))


def test_connect_failure_codes(tmp_path):
    config = configured(tmp_path)
    for code, text in ((53, winapi.error_text(53)), (99999, "Windows error 99999")):
        destinations.clear_cache()
        [d] = destinations.list_destinations(config, connect=FakeConnect(code=code))
        assert (d.available, d.reason) == (False, f"not reachable: {text}")
    assert winapi.error_text(99999) == "Windows error 99999"


def test_connect_success_is_cached_for_60_seconds(tmp_path, monkeypatch):
    config = configured(tmp_path, synology_folder="")
    clock = [1000.0]
    monkeypatch.setattr(destinations, "_clock", lambda: clock[0])
    connect = FakeConnect(code=0)
    assert destinations.resolve(config, "synology", connect=connect) == r"\\nas\archive"
    clock[0] += 59
    destinations.resolve(config, "synology", connect=connect)
    assert len(connect.calls) == 1
    clock[0] += 2
    destinations.resolve(config, "synology", connect=connect)
    assert len(connect.calls) == 2

    failing = FakeConnect(code=53)
    clock[0] += 61
    for _ in range(2):  # a failure is cached too
        with pytest.raises(DestinationError, match="^not reachable: "):
            destinations.resolve(config, "synology", connect=failing)
    assert len(failing.calls) == 1


def test_scrub_catches_escaped_forms():
    text = f"Command '{['x', SECRET]}' failed: {SECRET} / {SECRET.replace(chr(92), chr(92) * 2)}"
    cleaned = destinations._scrub(text, SECRET)
    assert_clean(cleaned)
    assert cleaned.startswith("Command '['x', '***']' failed: *** / ***")


def test_default_connect_is_the_windows_api(tmp_path, monkeypatch):
    connect = FakeConnect(code=0)
    monkeypatch.setattr(winapi, "add_connection", connect)
    [d] = destinations.list_destinations(configured(tmp_path))  # no seam: the real default path
    assert d.available is True and connect.calls == [(r"\\nas\archive", "leo", SECRET)]


def test_add_connection_binding():
    """The real WNetAddConnection2W call: an empty share name fails at once (ERROR_BAD_NET_NAME), no network."""
    assert winapi.add_connection("", "nobody", "x") == 67


def test_resolve_folder_paths(tmp_path):
    config = make_config(tmp_path)
    assert destinations.resolve(config, "D:\\Backup\\", connect=never_connect) == "D:\\Backup"
    assert destinations.resolve(config, r"\\server\share\x", connect=never_connect) == r"\\server\share\x"
    for bad in ("Backup", "C:Backup", "\\Backup", "..\\x"):
        with pytest.raises(DestinationError, match="^must be an absolute folder path$"):
            destinations.resolve(config, bad, connect=never_connect)
    for missing in (None, "", "  "):
        with pytest.raises(DestinationError, match="^no destination given$"):
            destinations.resolve(config, missing, connect=never_connect)


# ---- the network connection must be encrypted (copies aren't read back) ------------------------
ENCRYPTED = winapi.RemoteProtocol("3.1.1", encrypted=True, signed=True)
PLAIN = winapi.RemoteProtocol("3.1.1", encrypted=False, signed=False)


def test_unencrypted_synology_is_unavailable(tmp_path, monkeypatch):
    probed = []
    monkeypatch.setattr(destinations, "_probe", lambda path: probed.append(path) or PLAIN)
    config = configured(tmp_path)
    [d] = destinations.list_destinations(config, connect=FakeConnect(code=0))
    assert (d.available, d.reason) == (False, destinations.NOT_ENCRYPTED)
    assert probed == [r"\\nas\archive\toolbox-cleanup"]
    with pytest.raises(DestinationError) as exc:
        destinations.resolve(config, "synology", connect=FakeConnect(code=0))
    assert str(exc.value) == destinations.NOT_ENCRYPTED
    assert "Transport encryption mode" in destinations.NOT_ENCRYPTED

    destinations.clear_cache()
    monkeypatch.setattr(destinations, "_probe", lambda path: ENCRYPTED)
    [d] = destinations.list_destinations(config, connect=FakeConnect(code=0))
    assert (d.available, d.reason) == (True, "")


def test_unencrypted_network_folder_is_refused(tmp_path, monkeypatch):
    config = make_config(tmp_path)
    monkeypatch.setattr(destinations, "_probe", lambda path: PLAIN)
    with pytest.raises(DestinationError) as exc:
        destinations.resolve(config, r"\\server\share\x", connect=never_connect)
    assert str(exc.value) == destinations.NOT_ENCRYPTED
    monkeypatch.setattr(destinations, "_probe", lambda path: ENCRYPTED)
    assert destinations.resolve(config, r"\\server\share\x", connect=never_connect) == r"\\server\share\x"
    monkeypatch.setattr(destinations, "_probe", lambda path: None)  # a local drive
    assert destinations.resolve(config, "D:\\Backup", connect=never_connect) == "D:\\Backup"


def test_connection_that_cannot_be_checked_is_refused(tmp_path, monkeypatch):
    def fails(path):
        raise OSError(0, "The network path was not found", path, 53)

    monkeypatch.setattr(destinations, "_probe", fails)
    with pytest.raises(DestinationError) as exc:
        destinations.resolve(make_config(tmp_path), r"\\server\share\x", connect=never_connect)
    assert str(exc.value) == ("can't check whether the connection to the network folder is encrypted: "
                              "The network path was not found")


def test_probe_asks_the_nearest_existing_folder(tmp_path, monkeypatch):
    asked = []
    monkeypatch.setattr(winapi, "remote_protocol", lambda path: asked.append(path) or PLAIN)
    (tmp_path / "a").mkdir()
    assert REAL_PROBE(str(tmp_path / "a" / "b" / "c")) == PLAIN
    assert asked == [str(tmp_path / "a")]


def test_remote_protocol_of_a_local_folder_is_none(tmp_path):
    assert winapi.remote_protocol(str(tmp_path)) is None
    with pytest.raises(OSError):
        winapi.remote_protocol(str(tmp_path / "missing"))


def test_destinations_endpoint(tmp_path, monkeypatch):
    monkeypatch.setattr(winapi, "add_connection", never_connect)
    services = make_services(tmp_path)
    with TestClient(create_app(services.config, services)) as api:
        api.headers["X-Agent-Token"] = TOKEN
        r = api.get("/destinations")
    assert r.status_code == 200
    assert r.json() == [{"id": "synology", "label": "Synology", "path": r"\\synology.local\archive\toolbox-cleanup",
                         "available": False, "reason": NOT_CONFIGURED}]
