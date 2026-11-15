"""Start and stop the on-demand model containers through the Docker socket proxy.

The proxy only allows listing, inspecting, starting and stopping containers, and this module only
touches the compose services in ON_DEMAND of the backend's own compose project.
"""

import json
import os
import socket

import requests
from django.conf import settings
from rest_framework.exceptions import APIException

ON_DEMAND = ("stt", "vision", "stems", "voice")


class ContainerError(APIException):
    status_code = 503


def enabled() -> bool:
    return bool(settings.DOCKER_URL)


def _docker(method: str, path: str, **params):
    try:
        resp = requests.request(method, f"{settings.DOCKER_URL}{path}", params=params, timeout=30)
    except requests.RequestException as exc:
        raise ContainerError(f"docker: {exc}") from exc
    if resp.status_code >= 400:
        raise ContainerError(f"docker: {resp.status_code} {resp.text.strip()}")
    return resp.json() if resp.content else None


_project: str | None = None


def _project_name() -> str:
    """The compose project of this backend container (its hostname is the container id)."""
    global _project
    if _project is None:
        _project = os.environ.get("COMPOSE_PROJECT") or \
            _docker("GET", f"/containers/{socket.gethostname()}/json")["Config"]["Labels"]["com.docker.compose.project"]
    return _project


def find(service: str) -> dict | None:
    if service not in ON_DEMAND:
        raise ValueError(service)
    labels = [f"com.docker.compose.project={_project_name()}", f"com.docker.compose.service={service}"]
    found = _docker("GET", "/containers/json", all=1, filters=json.dumps({"label": labels}))
    return found[0] if found else None


def state(service: str) -> str:
    """Docker state ("running", "exited", "created", ...), "missing", or "unmanaged" without a proxy."""
    if not enabled():
        return "unmanaged"
    container = find(service)
    return container["State"] if container else "missing"


def start(service: str) -> None:
    container = find(service)
    if container is None:
        raise ContainerError(f"{service}: no container; run `docker compose --profile ondemand create`")
    _docker("POST", f"/containers/{container['Id']}/start")  # 304 when already running


def stop(service: str) -> None:
    container = find(service)
    if container is not None:
        _docker("POST", f"/containers/{container['Id']}/stop", t=10)
