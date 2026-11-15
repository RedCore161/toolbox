"""Music source separation over HTTP using Demucs (vocals, drums, bass, other; +guitar, piano with htdemucs_6s)."""

import io
import json
import os
import signal
import subprocess
import tempfile
import threading
import time
import zipfile
from contextlib import asynccontextmanager
from functools import lru_cache
from pathlib import Path

import numpy as np
import soundfile as sf
import torch
from demucs.apply import apply_model
from demucs.pretrained import get_model
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import Response

# Models baked into the image at build time (see Dockerfile); the first is the default.
MODELS = [m.strip() for m in os.environ.get("DEMUCS_MODELS", "htdemucs").split(",") if m.strip()]
DEVICE = os.environ.get("STEMS_DEVICE", "auto")
# Longer input is cut off (and the result says so). Separation holds every stem in memory.
MAX_DURATION = int(os.environ.get("STEMS_MAX_DURATION", 600))
# A 100 ms window louder than this counts as "active"; a stem active less than MIN_ACTIVE of the time is "empty".
ACTIVE_DB = -45.0
MIN_ACTIVE = 0.03

state: dict = {"device": None, "error": None}
lock = threading.Lock()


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


def resolve_device() -> torch.device:
    if DEVICE == "auto":
        return torch.device("cuda" if torch.cuda.is_available() else "cpu")
    return torch.device(DEVICE)


@lru_cache(maxsize=None)
def load_model(name: str):
    model = get_model(name)  # from the baked torch hub cache, no download
    model.eval()
    return model


def warm_up() -> None:
    try:
        state["device"] = resolve_device()
        load_model(MODELS[0])
    except Exception as exc:
        state["error"] = f"loading {MODELS[0]} failed: {exc!r}"
        print(state["error"], flush=True)


@asynccontextmanager
async def lifespan(_: FastAPI):
    threading.Thread(target=warm_up, daemon=True).start()
    if IDLE_TIMEOUT:
        threading.Thread(target=idle_watchdog, args=(lambda: state["device"] is not None or state["error"] is not None,),
                         daemon=True).start()
    yield


app = FastAPI(title="toolbox-stems", lifespan=lifespan)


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


@app.get("/health")
def health():
    if state["error"]:
        raise HTTPException(500, state["error"])
    if state["device"] is None or load_model.cache_info().currsize == 0:
        raise HTTPException(503, "model loading")
    return {"status": "ok", "models": MODELS, "default": MODELS[0], "device": str(state["device"]),
            "max_duration_s": MAX_DURATION}


# --- audio helpers -----------------------------------------------------------

def decode(path: str, sample_rate: int, channels: int) -> np.ndarray:
    """Any format ffmpeg reads (mp3, webm, mp4 video, ...) -> float32 (channels, samples), first audio stream."""
    proc = subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-i", path, "-map", "0:a:0", "-vn",
         "-t", str(MAX_DURATION), "-ac", str(channels), "-ar", str(sample_rate), "-f", "f32le", "-"],
        capture_output=True,
    )
    if proc.returncode != 0:
        detail = proc.stderr.decode(errors="replace").strip().splitlines()
        raise HTTPException(400, f"could not decode audio: {detail[-1] if detail else 'ffmpeg failed'}")
    audio = np.frombuffer(proc.stdout, dtype=np.float32)
    return audio.reshape(-1, channels).T.copy()


def probe_duration(path: str) -> float | None:
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", path],
        capture_output=True, text=True,
    )
    try:
        return float(proc.stdout.strip())
    except ValueError:
        return None


def to_db(power: float | np.ndarray) -> float | np.ndarray:
    return 10 * np.log10(np.maximum(power, 1e-12))


def analyse(audio: np.ndarray, sample_rate: int) -> dict:
    """Loudness and how much of the time the signal is audible (100 ms windows)."""
    power = (audio.astype(np.float64) ** 2).mean(axis=0)
    window = sample_rate // 10
    frames = len(power) // window
    frame_db = to_db(power[: frames * window].reshape(frames, window).mean(axis=1)) if frames else np.zeros(0)
    return {
        "rms_db": round(float(to_db(power.mean())), 1) if len(power) else -120.0,
        "peak_db": round(float(20 * np.log10(max(float(np.abs(audio).max(initial=0)), 1e-6))), 1),
        "active": round(float((frame_db > ACTIVE_DB).mean()), 3) if frames else 0.0,
        "energy": float(power.sum()),
    }


def flac_bytes(audio: np.ndarray, sample_rate: int) -> bytes:
    buf = io.BytesIO()
    sf.write(buf, np.clip(audio, -1, 1).T, sample_rate, format="FLAC", subtype="PCM_16")
    return buf.getvalue()


# --- separation --------------------------------------------------------------

@app.post("/separate")
def separate(audio: UploadFile = File(...), model: str = Form("")) -> Response:
    """Returns a ZIP: result.json, mix.flac (the decoded input) and one FLAC per stem."""
    name = model or MODELS[0]
    if name not in MODELS:
        raise HTTPException(400, f"model {name!r} not installed; have {MODELS}")
    if state["device"] is None:
        raise HTTPException(503, state["error"] or "model loading")

    demucs = load_model(name)
    sample_rate, channels = demucs.samplerate, demucs.audio_channels
    with tempfile.NamedTemporaryFile(suffix=Path(audio.filename or "").suffix) as src:
        src.write(audio.file.read())
        src.flush()
        source_duration = probe_duration(src.name)
        mix = decode(src.name, sample_rate, channels)
    if mix.shape[1] < sample_rate // 2:
        raise HTTPException(400, "audio is shorter than half a second or has no audio stream")

    started = time.monotonic()
    wav = torch.from_numpy(mix)
    ref = wav.mean(0)
    mean, std = ref.mean(), ref.std()
    if std < 1e-8:
        raise HTTPException(400, "the audio is silent")
    with lock, torch.inference_mode():
        # Same normalisation as `demucs.separate`: the models expect zero mean, unit variance.
        out = apply_model(demucs, ((wav - mean) / std)[None], device=state["device"], shifts=1, split=True,
                          overlap=0.25, progress=False)[0]
        out = (out * std + mean).cpu().numpy()
        if state["device"].type == "cuda":
            torch.cuda.empty_cache()
    latency = time.monotonic() - started

    stems = []
    files = {"mix.flac": flac_bytes(mix, sample_rate)}
    for stem_name, stem in zip(demucs.sources, out):
        files[f"{stem_name}.flac"] = flac_bytes(stem, sample_rate)
        stems.append({"name": stem_name, **analyse(stem, sample_rate)})
    total = sum(s["energy"] for s in stems) or 1.0
    for s in stems:
        s["share"] = round(s.pop("energy") / total, 3)
        s["present"] = s["active"] >= MIN_ACTIVE

    duration = mix.shape[1] / sample_rate
    mix_stats = analyse(mix, sample_rate)
    mix_stats.pop("energy")
    result = {
        "model": name,
        "device": str(state["device"]),
        "sample_rate": sample_rate,
        "duration_s": round(duration, 3),
        "truncated": bool(source_duration and source_duration > MAX_DURATION + 0.5),
        "latency_s": round(latency, 2),
        "mix": mix_stats,
        "stems": stems,
    }

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as archive:  # FLAC is already compressed
        archive.writestr("result.json", json.dumps(result))
        for filename, data in files.items():
            archive.writestr(filename, data)
    return Response(buf.getvalue(), media_type="application/zip")
