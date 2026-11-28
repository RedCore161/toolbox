"""Where Move can put things: the Synology share from the config, or any absolute folder path.

The Synology share is connected with WNetAddConnection2W (winapi.add_connection) before it is used: no
child process, so the password is on no command line and in no process-creation log. Error text is
built from the Windows error code only -- never from exception text, which could hold the credentials --
and scrubbed of the password (also in its repr-escaped forms) as a second line of defence. Exceptions
raised here carry no chained exception. A connect waits at most 60 s; its result is cached for 60 s.

A destination on a network share is only used over an encrypted SMB connection: Move doesn't read its
copies back, and SMB encryption checks every packet (AES-GCM/CCM), so damage on the way is caught there.
Windows says per open handle whether the session encrypts (winapi.remote_protocol, no admin rights).
"""
from __future__ import annotations

import ntpath
import os
import threading
import time
from dataclasses import dataclass
from typing import Callable

from . import winapi
from .config import Config
from .paths import extended, norm

SYNOLOGY = "synology"
NOT_CONFIGURED = "not configured: set SYNOLOGY_* in .env"
NOT_ENCRYPTED = ("the network connection isn't encrypted, and Move relies on that instead of reading every copy "
                 "back; on the Synology set Control Panel > File Services > SMB > Advanced settings > "
                 "Transport encryption mode to Force")
CANT_CHECK = "can't check whether the connection to the network folder is encrypted: "
PLACEHOLDER = "CHANGE_ME"
CACHE_SECONDS = 60.0
CONNECT_TIMEOUT = 60.0
_ERROR_SESSION_CREDENTIAL_CONFLICT = 1219
_clock = time.monotonic
_cache: dict[tuple[str, str], tuple[float, str | None]] = {}  # (share, user) -> (when, error)
_lock = threading.Lock()

Connect = Callable[[str, str, str], int]  # (\\host\share, user, password) -> Windows error code


class DestinationError(Exception):
    """The destination can't be used; the message is the reason."""


@dataclass
class Destination:
    id: str
    label: str
    path: str
    available: bool
    reason: str


def clear_cache() -> None:
    with _lock:
        _cache.clear()


def _share(config: Config) -> str:
    return f"\\\\{config.synology_host}\\{config.synology_share}"


def synology_path(config: Config) -> str:
    folder = config.synology_folder.strip("\\/")
    return f"{_share(config)}\\{folder}" if folder else _share(config)


def _configured(config: Config) -> bool:
    values = (config.synology_host, config.synology_share, config.synology_user, config.synology_password)
    return all(v.strip() and v.strip() != PLACEHOLDER for v in values)


def _reachable(path: str) -> bool:
    return os.path.isdir(extended(path))


def _scrub(text: str, secret: str) -> str:
    """`text` without the secret: as is, as repr() escapes it, and with doubled backslashes."""
    if secret:
        for form in sorted({secret, repr(secret)[1:-1], secret.replace("\\", "\\\\")}, key=len, reverse=True):
            text = text.replace(form, "***")
    return " ".join(text.split())


def _timed_out() -> str:
    return f"not reachable: the NAS didn't answer within {CONNECT_TIMEOUT:g} s"


def _connect(config: Config, connect: Connect) -> str | None:
    """Connect the share; None on success, else the reason. Waits at most CONNECT_TIMEOUT (the call has no
    timeout of its own; a late finish is harmless)."""
    share, secret = _share(config), config.synology_password
    outcome: dict[str, object] = {}

    def attempt() -> None:
        try:
            outcome["code"] = int(connect(share, config.synology_user, secret))
        except BaseException as exc:  # noqa: BLE001 - only the type is kept: the text could hold credentials
            outcome["failed"] = type(exc).__name__

    worker = threading.Thread(target=attempt, daemon=True, name="synology-connect")
    worker.start()
    worker.join(CONNECT_TIMEOUT)
    if worker.is_alive():
        return _timed_out()
    if "failed" in outcome:
        return f"not reachable: the connection couldn't be started ({outcome['failed']})"
    code = outcome["code"]
    if code == 0:
        return None
    if code == _ERROR_SESSION_CREDENTIAL_CONFLICT:
        # connected already under other credentials: fine if the share can be used
        return None if _reachable(share) else "not reachable: already connected with other credentials"
    return f"not reachable: {_scrub(winapi.error_text(code), secret)}"


def _probe(path: str) -> winapi.RemoteProtocol | None:
    """The network session behind the nearest existing folder of `path`; None for a local drive (or when
    nothing of it exists: the move's own checks report that). Raises OSError."""
    p = norm(path)
    while not os.path.exists(extended(p)):
        up = ntpath.dirname(p)
        if up == p:
            return None
        p = up
    return winapi.remote_protocol(p)


def encryption_problem(path: str) -> str | None:
    """None if data moved into `path` is protected on the way: a local drive or an encrypted SMB session."""
    try:
        session = _probe(path)
    except OSError as exc:
        return CANT_CHECK + (exc.strerror or type(exc).__name__)
    return NOT_ENCRYPTED if session is not None and not session.encrypted else None


def _connect_error(config: Config, connect: Connect | None) -> str | None:
    """None if the Synology share can be used, else why not. Cached for 60 s."""
    if not _configured(config):
        return NOT_CONFIGURED
    key = (_share(config).casefold(), config.synology_user)
    with _lock:  # one connect at a time; callers wait for its result instead of starting another
        cached = _cache.get(key)
        if cached is not None and _clock() - cached[0] < CACHE_SECONDS:
            return cached[1]
        error = _connect(config, connect or winapi.add_connection) or encryption_problem(synology_path(config))
        _cache[key] = (_clock(), error)
        return error


def connect_synology(config: Config, connect: Connect | None = None) -> None:
    """Connect `\\\\<host>\\<share>` with the configured user and password. Raises DestinationError."""
    error = _connect_error(config, connect)
    if error is not None:
        raise DestinationError(error)


def list_destinations(config: Config, connect: Connect | None = None) -> list[Destination]:
    error = _connect_error(config, connect)
    return [Destination(SYNOLOGY, "Synology", synology_path(config), error is None, error or "")]


def is_absolute_folder(path: str) -> bool:
    """A drive path with a root (C:\\x) or a UNC path (\\\\host\\share\\x)."""
    drive, rest = ntpath.splitdrive(path)
    return bool(drive) and (drive.startswith("\\\\") or rest.startswith(("\\", "/")))


def resolve(config: Config, destination: str | None, connect: Connect | None = None) -> str:
    """The folder to move into: the Synology path after connecting it, or the given absolute folder path.
    Raises DestinationError with the reason."""
    if destination is None or not destination.strip():
        raise DestinationError("no destination given")
    if destination == SYNOLOGY:
        connect_synology(config, connect)
        return synology_path(config)
    if not is_absolute_folder(destination):
        raise DestinationError("must be an absolute folder path")
    path = norm(destination)
    problem = encryption_problem(path)
    if problem:
        raise DestinationError(problem)
    return path
