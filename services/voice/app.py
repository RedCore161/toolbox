"""Voice conversion over HTTP using Chatterbox VC (Resemble AI, MIT).

Takes a message recording (what is said, and how: timing, pauses, emphasis) and a sample of
another speaker, and returns the message spoken with that speaker's voice. Fully local: the model
weights are baked into the image and the Hugging Face hub runs offline.
"""

import io
import json
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path

import librosa
import numpy as np
import perth
import soundfile as sf
import torch
import torch.nn.functional as F
import torchaudio.functional as AF
from chatterbox.vc import ChatterboxVC
from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import Response

MODEL_NAME = "chatterbox-vc"
DEVICE = os.environ.get("VOICE_DEVICE", "auto")
# Longer messages are cut off (and the result says so).
MAX_DURATION = int(os.environ.get("VOICE_MAX_DURATION", 300))
# The model conditions on at most 10 s of the target voice; we pick the speech out of the sample first.
REF_MAX_S = 10.0
REF_MIN_S = 2.0
REF_SCAN_S = 120  # how much of the voice sample is searched for speech
# Long messages are converted in pieces cut at the quietest moment between CHUNK_MIN_S and CHUNK_MAX_S.
CHUNK_MIN_S, CHUNK_MAX_S = 8.0, 20.0

SR_IN = 16_000   # tokenizer and speaker encoder
SR_OUT = 24_000  # decoder and vocoder
TOKEN_HOP_IN = SR_IN // 25    # 640 samples at 16 kHz per speech token
TOKEN_HOP_OUT = SR_OUT // 25  # 960 samples at 24 kHz per speech token

state: dict = {"device": None, "model": None, "watermarker": None, "error": None}
lock = threading.Lock()


# --- idle shutdown -----------------------------------------------------------
# Started on demand by the backend; exits after IDLE_TIMEOUT seconds without requests. 0 disables it.
IDLE_TIMEOUT = int(os.environ.get("IDLE_TIMEOUT", 0))
activity = {"last": time.monotonic(), "busy": 0}


def idle_watchdog() -> None:
    while True:
        time.sleep(15)
        if state["model"] is None and state["error"] is None:
            activity["last"] = time.monotonic()  # still loading
        elif not activity["busy"] and time.monotonic() - activity["last"] > IDLE_TIMEOUT:
            print(f"idle for {IDLE_TIMEOUT} s, shutting down", flush=True)
            os.kill(os.getpid(), signal.SIGTERM)
            return


def resolve_device() -> str:
    if DEVICE == "auto":
        return "cuda" if torch.cuda.is_available() else "cpu"
    return DEVICE


def warm_up() -> None:
    try:
        device = resolve_device()
        state["model"] = ChatterboxVC.from_pretrained(device)  # from the baked HF cache, offline
        # Same imperceptible watermark the library's own generate() applies.
        state["watermarker"] = perth.PerthImplicitWatermarker()
        state["device"] = device
    except Exception as exc:
        state["error"] = f"loading {MODEL_NAME} failed: {exc!r}"
        print(state["error"], flush=True)


@asynccontextmanager
async def lifespan(_: FastAPI):
    threading.Thread(target=warm_up, daemon=True).start()
    if IDLE_TIMEOUT:
        threading.Thread(target=idle_watchdog, daemon=True).start()
    yield


app = FastAPI(title="toolbox-voice", lifespan=lifespan)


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
    if state["model"] is None:
        raise HTTPException(503, "model loading")
    return {"status": "ok", "model": MODEL_NAME, "device": state["device"], "max_duration_s": MAX_DURATION,
            "reference_s": REF_MAX_S}


# --- audio helpers -----------------------------------------------------------

def decode(path: str, sample_rate: int, max_s: float) -> np.ndarray:
    """Any format ffmpeg reads (mp3, webm, mp4 video, ...) -> mono float32, first audio stream."""
    proc = subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-i", path, "-map", "0:a:0", "-vn",
         "-t", str(max_s), "-ac", "1", "-ar", str(sample_rate), "-f", "f32le", "-"],
        capture_output=True,
    )
    if proc.returncode != 0:
        detail = proc.stderr.decode(errors="replace").strip().splitlines()
        raise HTTPException(400, f"could not decode audio: {detail[-1] if detail else 'ffmpeg failed'}")
    return np.frombuffer(proc.stdout, dtype=np.float32).copy()


def probe_duration(path: str) -> float | None:
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", path],
        capture_output=True, text=True,
    )
    try:
        return float(proc.stdout.strip())
    except ValueError:
        return None


def rms(x: np.ndarray) -> float:
    return float(np.sqrt(np.mean(np.square(x, dtype=np.float64)))) if len(x) else 0.0


def speech_only(wav: np.ndarray, sr: int, max_s: float) -> np.ndarray:
    """Concatenate the non-silent parts (pauses shortened to 0.15 s), up to max_s seconds."""
    intervals = librosa.effects.split(wav, top_db=35, frame_length=2048, hop_length=512)
    gap = np.zeros(int(0.15 * sr), dtype=np.float32)
    pad = int(0.05 * sr)
    parts, total = [], 0
    for start, end in intervals:
        if end - start < 0.1 * sr:
            continue  # clicks, breaths
        seg = wav[max(0, start - pad): end + pad]
        parts += [seg, gap]
        total += len(seg) + len(gap)
        if total >= max_s * sr:
            break
    return np.concatenate(parts)[: int(max_s * sr)] if parts else np.zeros(0, dtype=np.float32)


def chunk_bounds(wav: np.ndarray) -> list[tuple[int, int]]:
    """Split points at the quietest 20 ms between CHUNK_MIN_S and CHUNK_MAX_S, on speech-token boundaries."""
    n, frame = len(wav), SR_IN // 50
    energy = np.convolve(np.square(wav, dtype=np.float64)[: n // frame * frame].reshape(-1, frame).mean(1),
                         np.ones(5) / 5, mode="same")
    bounds, start = [], 0
    while n - start > CHUNK_MAX_S * SR_IN:
        lo, hi = int((start + CHUNK_MIN_S * SR_IN) // frame), int((start + CHUNK_MAX_S * SR_IN) // frame)
        cut = (lo + int(np.argmin(energy[lo:hi]))) * frame
        cut = cut // TOKEN_HOP_IN * TOKEN_HOP_IN
        bounds.append((start, cut))
        start = cut
    bounds.append((start, n))
    return bounds


def speaker_similarity(model: ChatterboxVC, a16: np.ndarray, b16: np.ndarray) -> float:
    """Cosine similarity of the model's own speaker embeddings (CAM++ x-vectors), first 30 s of each."""
    enc = model.s3gen.speaker_encoder
    emb = [enc.inference(torch.from_numpy(x[: 30 * SR_IN]).float()[None].to(model.device)) for x in (a16, b16)]
    return round(float(F.cosine_similarity(emb[0], emb[1]).item()), 3)


def flac_bytes(audio: np.ndarray, sample_rate: int) -> bytes:
    buf = io.BytesIO()
    sf.write(buf, np.clip(audio, -1, 1), sample_rate, format="FLAC", subtype="PCM_16")
    return buf.getvalue()


def save_upload(upload: UploadFile, tmpdir: str, name: str) -> str:
    path = str(Path(tmpdir) / f"{name}{Path(upload.filename or '').suffix}")
    with open(path, "wb") as f:
        shutil.copyfileobj(upload.file, f, 1 << 20)
    return path


# --- conversion --------------------------------------------------------------

@app.post("/convert")
def convert(source: UploadFile = File(..., description="the message: what to say and how"),
            voice: UploadFile = File(..., description="a sample of the target speaker")) -> Response:
    """Returns a ZIP: result.json, converted.flac (24 kHz mono) and reference.flac (the voice actually used)."""
    if state["model"] is None:
        raise HTTPException(503, state["error"] or "model loading")
    with tempfile.TemporaryDirectory() as tmp:
        src_path, voice_path = save_upload(source, tmp, "source"), save_upload(voice, tmp, "voice")
        source_duration = probe_duration(src_path)
        src16 = decode(src_path, SR_IN, MAX_DURATION)
        voice24 = decode(voice_path, SR_OUT, REF_SCAN_S)
    if len(src16) < SR_IN // 2:
        raise HTTPException(400, "the message is shorter than half a second or has no audio stream")
    if rms(src16) < 1e-4:
        raise HTTPException(400, "the message is silent")
    ref24 = speech_only(voice24, SR_OUT, REF_MAX_S)
    ref24 = ref24[: len(ref24) // TOKEN_HOP_OUT * TOKEN_HOP_OUT]  # whole speech tokens
    if len(ref24) < REF_MIN_S * SR_OUT:
        raise HTTPException(400, f"the voice sample has less than {REF_MIN_S:.0f} s of speech; "
                                 f"use {REF_MAX_S:.0f} s or more of clear speech")

    model: ChatterboxVC = state["model"]
    started = time.monotonic()
    bounds = chunk_bounds(src16)
    with lock, torch.inference_mode():
        ref_dict = model.s3gen.embed_ref(ref24, SR_OUT, device=model.device)
        pieces = []
        for start, end in bounds:
            chunk = src16[start:end]
            pad = (-len(chunk)) % TOKEN_HOP_IN
            chunk = np.pad(chunk, (0, pad))
            tokens, _ = model.s3gen.tokenizer(torch.from_numpy(chunk)[None].to(model.device))
            wav, _ = model.s3gen.inference(speech_tokens=tokens, ref_dict=ref_dict)
            wav = wav.squeeze(0).float().cpu().numpy()
            # Drop the output of the padding so pieces line up with the message's timing.
            pieces.append(wav[: (end - start) * SR_OUT // SR_IN])
        out = np.concatenate(pieces)
        out = state["watermarker"].apply_watermark(out, sample_rate=SR_OUT).astype(np.float32)

        # Match the message's loudness, then keep peaks below -0.3 dBFS.
        gain = rms(src16) / max(rms(out), 1e-6)
        out *= min(gain, 10.0)
        peak = float(np.abs(out).max(initial=0))
        if peak > 0.966:
            out *= 0.966 / peak

        out16 = AF.resample(torch.from_numpy(out), SR_OUT, SR_IN).numpy()
        ref16 = AF.resample(torch.from_numpy(ref24), SR_OUT, SR_IN).numpy()
        similarity = {
            "converted_to_voice": speaker_similarity(model, out16, ref16),
            "message_to_voice": speaker_similarity(model, src16, ref16),
        }
        if model.device.startswith("cuda"):
            torch.cuda.empty_cache()
    latency = time.monotonic() - started

    result = {
        "model": MODEL_NAME,
        "device": model.device,
        "sample_rate": SR_OUT,
        "duration_s": round(len(out) / SR_OUT, 3),
        "truncated": bool(source_duration and source_duration > MAX_DURATION + 0.5),
        "reference_s": round(len(ref24) / SR_OUT, 2),
        "chunks": len(bounds),
        "latency_s": round(latency, 2),
        # Cosine similarity of speaker embeddings, -1..1; the same voice is usually above ~0.6.
        "similarity": similarity,
        "watermarked": True,
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as archive:
        archive.writestr("result.json", json.dumps(result))
        archive.writestr("converted.flac", flac_bytes(out, SR_OUT))
        archive.writestr("reference.flac", flac_bytes(ref24, SR_OUT))
    return Response(buf.getvalue(), media_type="application/zip")
