"""Encode audio as a voice message: mono OGG/Opus, the format messengers use for voice notes."""

import shutil
import subprocess
import tempfile
from pathlib import Path

from rest_framework.exceptions import APIException

MAX_SECONDS = 30 * 60


class TranscodeError(APIException):
    status_code = 400
    default_detail = "Could not encode the audio."


def voice_message(upload):
    """Returns an anonymous temp file (positioned at 0) with the upload as mono 48 kHz Opus in an Ogg container."""
    with tempfile.TemporaryDirectory(prefix="voicemsg-") as tmp:
        src, dst = Path(tmp) / "in", Path(tmp) / "out.ogg"
        with src.open("wb") as f:
            for chunk in upload.chunks():
                f.write(chunk)
        cmd = [
            "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-i", str(src),
            "-vn", "-map_metadata", "-1", "-t", str(MAX_SECONDS),
            "-ac", "1", "-ar", "48000", "-c:a", "libopus", "-b:a", "32k", "-application", "voip",
            str(dst),
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        except subprocess.TimeoutExpired as exc:
            raise TranscodeError("Encoding took too long.") from exc
        if proc.returncode != 0 or not dst.exists() or dst.stat().st_size == 0:
            detail = (proc.stderr.strip().splitlines() or ["unknown error"])[-1]
            raise TranscodeError(f"ffmpeg could not read the audio: {detail}")
        out = tempfile.TemporaryFile()
        with dst.open("rb") as f:
            shutil.copyfileobj(f, out, 1 << 20)
        out.seek(0)
        return out
