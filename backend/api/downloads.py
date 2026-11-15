"""Download the audio track of a web video: YouTube and the other sites yt-dlp supports."""

import re
import shutil
import tempfile
from pathlib import Path

import yt_dlp
from django.conf import settings
from rest_framework.exceptions import APIException

ANSI = re.compile(r"\x1b\[[0-9;]*m")
UNSAFE = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')
CONTENT_TYPES = {
    ".opus": "audio/ogg", ".ogg": "audio/ogg", ".m4a": "audio/mp4", ".mp3": "audio/mpeg",
    ".webm": "audio/webm", ".flac": "audio/flac", ".wav": "audio/wav", ".aac": "audio/aac",
}


class FetchError(APIException):
    status_code = 400
    default_detail = "Could not download the audio."


class _QuietLogger:
    """yt-dlp reports failures as exceptions; keep its progress chatter out of the gunicorn log."""

    def debug(self, msg): pass
    def info(self, msg): pass
    def warning(self, msg): pass
    def error(self, msg): pass


def _clean(msg: str) -> str:
    return ANSI.sub("", str(msg)).removeprefix("ERROR: ").strip()


def _clock(seconds: float) -> str:
    seconds = int(seconds)
    return f"{seconds // 60}:{seconds % 60:02d}"


def fetch_audio(url: str):
    """Returns (binary file positioned at 0, filename, content type). The file is an anonymous temp file."""
    max_s, max_mb = settings.AUDIO_FETCH_MAX_DURATION, settings.AUDIO_FETCH_MAX_MB
    with tempfile.TemporaryDirectory(prefix="fetch-") as tmp:
        opts = {
            "format": "bestaudio/best",
            "noplaylist": True,
            "playlist_items": "1",  # safety net if a playlist still gets past the checks below
            # No generic extractor: it would fetch any URL, including services on the internal network.
            "allowed_extractors": ["default", "-generic"],
            "outtmpl": str(Path(tmp) / "audio.%(ext)s"),
            "max_filesize": max_mb * 1024 * 1024,
            "socket_timeout": 30,
            "retries": 3,
            "logger": _QuietLogger(),
            "noprogress": True,
            # Audio only: copies the audio stream out of the container (no re-encode), e.g. webm -> opus.
            "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "best"}],
        }
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                # process=False: look at what the link is before resolving it. Processing a playlist would
                # extract every entry first, which takes minutes.
                info = ydl.extract_info(url, download=False, process=False)
                for _ in range(3):  # short links and redirects point at the real page
                    if info.get("_type") != "url":
                        break
                    info = ydl.extract_info(info["url"], ie_key=info.get("ie_key"), download=False, process=False)
                if info.get("_type") in ("playlist", "multi_video"):
                    raise FetchError("That link is a playlist. Link a single video.")
                if info.get("live_status") in ("is_live", "is_upcoming", "post_live"):
                    raise FetchError("Live streams can't be loaded.")
                duration = info.get("duration") or 0
                if duration > max_s:
                    raise FetchError(f"The video is {_clock(duration)} long; the limit is {_clock(max_s)} "
                                     "(AUDIO_FETCH_MAX_DURATION).")
                info = ydl.process_ie_result(info, download=True)
        except yt_dlp.utils.DownloadError as exc:
            msg = _clean(exc.msg if hasattr(exc, "msg") else exc)
            if "No suitable extractor" in msg or "Unsupported URL" in msg:
                msg = ("This site isn't supported. Use a YouTube link (or another site yt-dlp supports), "
                       "or download the file and drop it here.")
            raise FetchError(msg) from exc

        files = [p for p in Path(tmp).iterdir() if p.is_file() and not p.name.endswith(".part")]
        if not files:
            # yt-dlp skips a download over max_filesize without raising.
            raise FetchError(f"The audio is larger than {max_mb} MB (AUDIO_FETCH_MAX_MB).")
        path = max(files, key=lambda p: p.stat().st_size)

        out = tempfile.TemporaryFile()
        with path.open("rb") as src:
            shutil.copyfileobj(src, out, 1 << 20)
        out.seek(0)

    title = UNSAFE.sub(" ", info.get("title") or "").strip()[:150] or "audio"
    ext = path.suffix.lower()
    return out, f"{title}{ext}", CONTENT_TYPES.get(ext, "application/octet-stream")
