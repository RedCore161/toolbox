"""Offline speech-to-text over HTTP using Vosk."""

import json
import os
import signal
import subprocess
import tempfile
import threading
import time
from functools import lru_cache
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from vosk import KaldiRecognizer, Model, SetLogLevel

MODELS_DIR = Path(os.environ.get("MODELS_DIR", "/models"))
DEFAULT_LANGUAGE = os.environ.get("DEFAULT_LANGUAGE", "de")
SAMPLE_RATE = 16000
CHUNK_BYTES = 8000


# --- idle shutdown -----------------------------------------------------------
# The container is started on demand by the backend; exiting after IDLE_TIMEOUT seconds without
# requests frees its memory. Health checks don't count as activity. 0 disables it.
IDLE_TIMEOUT = int(os.environ.get("IDLE_TIMEOUT", 0))
activity = {"last": time.monotonic(), "busy": 0}


def idle_watchdog(ready=lambda: True) -> None:
    while True:
        time.sleep(15)
        if not ready():
            activity["last"] = time.monotonic()
        elif not activity["busy"] and time.monotonic() - activity["last"] > IDLE_TIMEOUT:
            print(f"idle for {IDLE_TIMEOUT} s, shutting down", flush=True)
            os.kill(os.getpid(), signal.SIGTERM)
            return

SetLogLevel(-1)
app = FastAPI(title="toolbox-stt")


@app.middleware("http")
async def track_activity(request: Request, call_next):
    if request.url.path == "/health":
        return await call_next(request)
    activity["busy"] += 1
    try:
        return await call_next(request)
    finally:
        activity["busy"] -= 1
        activity["last"] = time.monotonic()


def available_languages() -> list[str]:
    return sorted(p.name for p in MODELS_DIR.iterdir() if p.is_dir())


@lru_cache(maxsize=None)
def load_model(language: str) -> Model:
    return Model(str(MODELS_DIR / language))


@app.on_event("startup")
def warm_up() -> None:
    if DEFAULT_LANGUAGE in available_languages():
        load_model(DEFAULT_LANGUAGE)
    if IDLE_TIMEOUT:
        threading.Thread(target=idle_watchdog, daemon=True).start()


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "languages": available_languages(), "default": DEFAULT_LANGUAGE}


@app.post("/transcribe")
def transcribe(audio: UploadFile = File(...), language: str = Form(DEFAULT_LANGUAGE)) -> dict:
    if language not in available_languages():
        raise HTTPException(400, f"language {language!r} not installed; have {available_languages()}")

    with tempfile.NamedTemporaryFile(suffix=Path(audio.filename or "").suffix) as src:
        src.write(audio.file.read())
        src.flush()
        # ffmpeg normalises any input format to 16 kHz mono PCM, which is what Vosk expects.
        ffmpeg = subprocess.Popen(
            ["ffmpeg", "-loglevel", "error", "-i", src.name,
             "-ar", str(SAMPLE_RATE), "-ac", "1", "-f", "s16le", "-"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        recognizer = KaldiRecognizer(load_model(language), SAMPLE_RATE)
        recognizer.SetWords(True)

        segments = []
        while chunk := ffmpeg.stdout.read(CHUNK_BYTES):
            if recognizer.AcceptWaveform(chunk):
                segments.append(json.loads(recognizer.Result()))
        segments.append(json.loads(recognizer.FinalResult()))
        if ffmpeg.wait() != 0:
            raise HTTPException(400, f"could not decode audio: {ffmpeg.stderr.read().decode().strip()}")

    segments = [s for s in segments if s.get("text")]
    words = [w for s in segments for w in s.get("result", [])]
    return {
        "language": language,
        "text": " ".join(s["text"] for s in segments),
        "words": words,
        "duration_s": words[-1]["end"] if words else 0.0,
    }
