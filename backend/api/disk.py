"""Proxy to the Windows disk agent. Cleanup actions are only forwarded for requests that arrive on the local-only port."""

import re

import requests
from django.conf import settings

from . import clients

# Submitting a job runs the agent's preflight (it walks every selected folder) and emptying the bin can
# take long too: both may use nearly all of gunicorn's 600 s. destinations/ waits up to 60 s for the NAS.
SLOW = 590

# (method, regex on the path below /api/disk/, local_only, timeout in seconds)
ROUTES = [
    ("GET", re.compile(r"summary/"), False, 30),
    ("POST", re.compile(r"scan/"), False, 30),
    ("GET", re.compile(r"files/"), False, 30),
    ("GET", re.compile(r"folders/"), False, 30),
    ("POST", re.compile(r"estimate/"), False, 120),
    ("GET", re.compile(r"jobs/"), False, 30),
    ("GET", re.compile(r"jobs/[\w-]+/"), False, 30),
    ("POST", re.compile(r"jobs/"), True, SLOW),
    ("POST", re.compile(r"jobs/[\w-]+/cancel/"), True, 30),
    ("POST", re.compile(r"recycle-bin/empty/"), True, SLOW),
    ("GET", re.compile(r"history/"), False, 30),
    ("GET", re.compile(r"destinations/"), False, 90),
]


def match_route(method: str, sub: str):
    """Returns (local_only, timeout) for an allowed route, else None."""
    for route_method, pattern, local_only, timeout in ROUTES:
        if route_method == method and pattern.fullmatch(sub):
            return local_only, timeout
    return None


def agent(method: str, path: str, *, params=None, json=None, timeout=30) -> requests.Response:
    """Call the agent. Does not raise on 4xx/5xx, so problem payloads (409) pass through."""
    try:
        return requests.request(method, f"{settings.DISK_AGENT_URL}{path}", params=params, json=json,
                                headers={"X-Agent-Token": settings.DISK_AGENT_TOKEN}, timeout=timeout)
    except requests.RequestException as exc:
        raise clients.ServiceError("disk agent", 503, str(exc)) from exc


def is_local_request(request) -> bool:
    """True when the connection came in on the local-only gunicorn port. The socket belongs to the
    connection, so a client can't fake it with a header. Without gunicorn (runserver) it is False."""
    sock = request.META.get("gunicorn.socket")
    return sock is not None and sock.getsockname()[1] == settings.DISK_LOCAL_INTERNAL_PORT
