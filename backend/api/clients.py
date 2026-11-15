"""HTTP clients for the internal model services."""

import json
import tempfile
import time
import zipfile
from contextlib import contextmanager

import requests
from django.conf import settings
from rest_framework.exceptions import APIException

from . import containers


class ServiceError(APIException):
    """Upstream service failure; DRF renders it as {"detail": ...} with a matching status."""

    def __init__(self, service: str, status: int, detail):
        # Client errors (bad audio, unknown language) pass through; everything else is a bad gateway.
        self.status_code = status if 400 <= status < 500 or status == 503 else 502
        super().__init__(f"{service}: {detail}")


def _request(service: str, url: str, **kwargs) -> requests.Response:
    try:
        resp = requests.post(url, timeout=settings.SERVICE_TIMEOUT, **kwargs)
    except requests.RequestException as exc:
        raise ServiceError(service, 503, str(exc)) from exc
    if not resp.ok:
        try:
            detail = resp.json().get("detail", resp.text)
        except ValueError:
            detail = resp.text
        raise ServiceError(service, resp.status_code, detail)
    return resp


def _post(service: str, url: str, **kwargs) -> dict:
    return _request(service, url, **kwargs).json()


def health(base_url: str) -> dict:
    try:
        resp = requests.get(f"{base_url}/health", timeout=5)
        return {"ok": resp.ok, **(resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {})}
    except requests.RequestException as exc:
        return {"ok": False, "detail": str(exc)}


def ensure_running(service: str) -> None:
    """Start an on-demand service if needed and wait until it reports healthy."""
    base_url = settings.SERVICE_URLS[service]
    if health(base_url)["ok"] or not containers.enabled():
        return
    containers.start(service)
    deadline = time.monotonic() + settings.SERVICE_START_TIMEOUT
    while not (status := health(base_url))["ok"]:
        if containers.state(service) != "running":
            raise ServiceError(service, 503, "container stopped during startup, check `docker compose logs`")
        if time.monotonic() > deadline:
            raise ServiceError(service, 503, f"not ready after {settings.SERVICE_START_TIMEOUT} s: {status.get('detail')}")
        time.sleep(1)


def transcribe(audio_file, language: str = "") -> dict:
    ensure_running("stt")
    audio_file.seek(0)
    return _post(
        "stt",
        f"{settings.STT_URL}/transcribe",
        files={"audio": (audio_file.name, audio_file)},
        data={"language": language} if language else {},
    )


def predict(image_file, task: str, query: str) -> dict:
    ensure_running("vision")
    image_file.seek(0)
    return _post(
        "vision",
        f"{settings.VISION_URL}/predict",
        files={"image": (image_file.name, image_file)},
        data={"task": task, "query": query},
    )


def _rewind(*files):
    for f in files:
        f.seek(0)


@contextmanager
def _zip_result(service: str, url: str, **kwargs):
    """POST and yield (result, ZipFile) from an archive with result.json and audio files.
    The archive is spooled to a temp file: a few minutes of stems are 100+ MB."""
    ensure_running(service)
    resp = _request(service, url, stream=True, **kwargs)
    with tempfile.TemporaryFile() as tmp:
        try:
            for chunk in resp.iter_content(1 << 20):
                tmp.write(chunk)
        except requests.RequestException as exc:
            raise ServiceError(service, 502, f"download interrupted: {exc}") from exc
        tmp.seek(0)
        try:
            archive = zipfile.ZipFile(tmp)
            result = json.loads(archive.read("result.json"))
        except (zipfile.BadZipFile, KeyError, ValueError) as exc:
            raise ServiceError(service, 502, f"unexpected response: {exc}") from exc
        with archive:
            yield result, archive


def separate(audio_file, model: str = ""):
    """Split audio into stems. Context manager yielding (result, ZipFile): result.json, mix.flac, <stem>.flac."""
    _rewind(audio_file)
    return _zip_result("stems", f"{settings.STEMS_URL}/separate",
                       files={"audio": (audio_file.name, audio_file)}, data={"model": model} if model else {})


def convert_voice(source_file, voice_file):
    """Speak `source_file` with the voice of `voice_file`. Context manager yielding (result, ZipFile):
    result.json, converted.flac and reference.flac (the part of the voice sample that was used)."""
    _rewind(source_file, voice_file)
    return _zip_result("voice", f"{settings.VOICE_URL}/convert",
                       files={"source": (source_file.name, source_file), "voice": (voice_file.name, voice_file)})


def encrypt(items: list[str], passphrase: str | None = None) -> dict:
    """To the vault key, or symmetric AES-256 with `passphrase`. Returns {"items", "fingerprint"}."""
    return _post("vault", f"{settings.VAULT_URL}/encrypt", json={"items": items, "passphrase": passphrase})


def decrypt(items: list[str], passphrase: str | None = None) -> list[str | None]:
    """Without a passphrase, messages the vault key can't open come back as None."""
    return _post("vault", f"{settings.VAULT_URL}/decrypt", json={"items": items, "passphrase": passphrase})["items"]
