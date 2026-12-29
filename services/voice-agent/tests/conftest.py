import threading
import time

import numpy as np
import pytest
from fastapi.testclient import TestClient

from voiceagent import api, audio
from voiceagent.config import Config

HEADERS = {"X-Toolbox": "1"}


class FakeConverter:
    """Stands in for the models; Voice is replaced as well, so nothing here needs a GPU."""

    speech = 10.0

    def target(self, wave):
        return ("target", len(wave))

    def speech_seconds(self, wave):
        return self.speech


class FakeVoice:
    active, inference_ms, latency_ms, reserve = True, 5.0, 100, 10

    def __init__(self, converter, target, robot=False):
        self.target, self.robot = target, robot

    def process(self, chunk):
        return chunk * 0.5


class FakeStream:
    latency = 0.01


class FakeRecorder:
    """A microphone that delivers a tone as fast as it is read."""

    def __init__(self, device):
        self.device, self.stream, self.closed = device, FakeStream(), False
        self.chunks = self

    def start(self): ...

    def get(self, timeout=None):
        time.sleep(0.001)
        return np.full(audio.CHUNK, 0.2, dtype=np.float32)

    def empty(self):
        return True

    def close(self):
        self.closed = True


class FakePlayer:
    def __init__(self, device, margin):
        self.device, self.stream, self.closed = device, FakeStream(), False
        self.buffer = audio.Buffer(margin, slack=10)

    def start(self): ...

    def close(self):
        self.closed = True


@pytest.fixture
def hardware(monkeypatch):
    """Connected devices; tests may change the lists."""
    found = {
        "input": [audio.Device(0, "Headset", True), audio.Device(1, "Mikrofon (LCS USB Audio)", False),
                  audio.Device(2, "CABLE Output (VB-Audio Virtual Cable)", False)],
        "output": [audio.Device(3, "Speakers", True), audio.Device(4, "CABLE Input (VB-Audio Virtual Cable)", False)],
    }
    from voiceagent import pipeline

    monkeypatch.setattr(audio, "devices", lambda kind: found[kind])
    monkeypatch.setattr(audio, "refresh", lambda: None)
    monkeypatch.setattr(audio, "Recorder", FakeRecorder)
    monkeypatch.setattr(pipeline, "Recorder", FakeRecorder)
    monkeypatch.setattr(pipeline, "Player", FakePlayer)
    monkeypatch.setattr(api, "Voice", FakeVoice)
    return found


@pytest.fixture
def client(hardware, tmp_path):
    app = api.create_app(Config(port=0, device="cpu", data_dir=tmp_path), load=lambda config: FakeConverter())
    with TestClient(app, base_url="http://127.0.0.1", headers=HEADERS) as client:
        client.agent = app.state.agent
        for _ in range(200):
            if client.agent.converter:
                break
            threading.Event().wait(0.01)
        yield client
