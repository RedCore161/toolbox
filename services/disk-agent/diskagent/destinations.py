"""Where Move can put things: the Synology share from the config, or any absolute folder path.

The Synology share is connected with `net use` before it is used. The password is passed as an argument
(never through a shell) and scrubbed from every message this module produces; exceptions raised here
carry no chained exception that could hold the command line. A connect result is cached for 60 s.
"""
from __future__ import annotations

import ntpath
import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Callable

from .config import Config
from .paths import extended, norm

SYNOLOGY = "synology"
NOT_CONFIGURED = "not configured: set SYNOLOGY_* in .env"
PLACEHOLDER = "CHANGE_ME"
CACHE_SECONDS = 60.0
NET_USE_TIMEOUT = 60
_ALREADY_CONNECTED = re.compile(r"\b1219\b")  # ERROR_SESSION_CREDENTIAL_CONFLICT
_clock = time.monotonic
_cache: dict[tuple[str, str], tuple[float, str | None]] = {}  # (share, user) -> (when, error)
_lock = threading.Lock()

Runner = Callable[..., object]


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
    if secret:
        text = text.replace(secret, "***")
    return " ".join(text.split())


def _net_use(config: Config, run: Runner) -> str | None:
    """Connect the share; None on success, else the reason (password scrubbed)."""
    secret = config.synology_password
    args = ["net", "use", _share(config), secret, f"/user:{config.synology_user}", "/persistent:no"]
    try:
        done = run(args, capture_output=True, text=True, encoding="oem", errors="replace",
                   stdin=subprocess.DEVNULL, timeout=NET_USE_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as exc:  # the text may hold the command line
        return f"not reachable: {_scrub(str(exc) or type(exc).__name__, secret)}"
    code = getattr(done, "returncode", 1)
    output = f"{getattr(done, 'stderr', '') or ''}\n{getattr(done, 'stdout', '') or ''}"
    if code == 0:
        return None
    if (code == 1219 or _ALREADY_CONNECTED.search(output)) and _reachable(_share(config)):
        return None  # connected already, under other credentials: the share works
    return f"not reachable: {_scrub(output, secret) or f'net use failed with exit code {code}'}"


def _connect_error(config: Config, run: Runner | None) -> str | None:
    """None if the Synology share can be used, else why not. Cached for 60 s."""
    if not _configured(config):
        return NOT_CONFIGURED
    key = (_share(config).casefold(), config.synology_user)
    with _lock:  # one connect at a time; callers wait for its result instead of starting another
        cached = _cache.get(key)
        if cached is not None and _clock() - cached[0] < CACHE_SECONDS:
            return cached[1]
        error = _net_use(config, run or subprocess.run)
        _cache[key] = (_clock(), error)
        return error


def connect_synology(config: Config, run: Runner | None = None) -> None:
    """`net use \\\\<host>\\<share> <password> /user:<user> /persistent:no`. Raises DestinationError."""
    error = _connect_error(config, run)
    if error is not None:
        raise DestinationError(error)


def list_destinations(config: Config, run: Runner | None = None) -> list[Destination]:
    error = _connect_error(config, run)
    return [Destination(SYNOLOGY, "Synology", synology_path(config), error is None, error or "")]


def is_absolute_folder(path: str) -> bool:
    """A drive path with a root (C:\\x) or a UNC path (\\\\host\\share\\x)."""
    drive, rest = ntpath.splitdrive(path)
    return bool(drive) and (drive.startswith("\\\\") or rest.startswith(("\\", "/")))


def resolve(config: Config, destination: str | None, run: Runner | None = None) -> str:
    """The folder to move into: the Synology path after connecting it, or the given absolute folder path.
    Raises DestinationError with the reason."""
    if destination is None or not destination.strip():
        raise DestinationError("no destination given")
    if destination == SYNOLOGY:
        connect_synology(config, run)
        return synology_path(config)
    if not is_absolute_folder(destination):
        raise DestinationError("must be an absolute folder path")
    return norm(destination)
