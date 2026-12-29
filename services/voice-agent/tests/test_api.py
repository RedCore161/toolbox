from pathlib import Path

import pytest

from voiceagent import api


def test_starts_on_the_usb_microphone_and_the_virtual_cable(client):
    status = client.post("/api/start").json()
    assert status["state"] == "on"
    pipeline = client.agent.pipeline
    assert pipeline.recorder.device.name == "Mikrofon (LCS USB Audio)"
    assert [p.device.name for p in pipeline.players] == ["CABLE Input (VB-Audio Virtual Cable)"]


def test_stop_releases_the_microphone(client):
    client.post("/api/start")
    pipeline = client.agent.pipeline
    assert client.post("/api/stop").json()["state"] == "off"
    assert pipeline.recorder.closed and all(p.closed for p in pipeline.players)


def test_never_falls_back_to_speakers_without_a_cable(client, hardware):
    hardware["output"] = hardware["output"][:1]
    response = client.post("/api/start")
    assert response.status_code == 409 and "VB-CABLE" in response.json()["detail"]
    assert client.get("/api/status").json()["state"] == "off"


def test_unplugged_microphone_is_reported_not_replaced(client):
    client.put("/api/settings", json={"input": "Old microphone"})
    response = client.post("/api/start")
    assert response.status_code == 409 and "Old microphone is not connected" in response.json()["detail"]


def test_cable_as_microphone_is_refused(client):
    client.put("/api/settings", json={"input": "CABLE Output (VB-Audio Virtual Cable)"})
    assert client.post("/api/start").status_code == 409


@pytest.mark.parametrize("mode, robot", [("neural", False), ("female", False), ("robot", True)])
def test_mode_can_change_while_running(client, mode, robot):
    client.put("/api/settings", json={"mode": "original"})
    client.post("/api/start")
    pipeline = client.agent.pipeline
    client.put("/api/settings", json={"mode": mode})
    assert client.agent.pipeline is pipeline and pipeline.voice.robot is robot


def test_new_device_restarts_the_stream(client):
    client.post("/api/start")
    old = client.agent.pipeline
    client.put("/api/settings", json={"input": "Headset"})
    assert old.recorder.closed and client.agent.pipeline.recorder.device.name == "Headset"


def test_listening_along_adds_a_second_output(client):
    client.post("/api/start")
    client.put("/api/settings", json={"monitor": client.get("/api/devices").json()["default_monitor"]})
    names = [p.device.name for p in client.agent.pipeline.players]
    assert names == ["CABLE Input (VB-Audio Virtual Cable)", "Speakers"]


def test_settings_survive_a_restart_but_the_microphone_stays_off(client):
    client.put("/api/settings", json={"mode": "robot", "volume_db": 3})
    client.post("/api/start")
    again = api.Agent(client.agent.config, lambda config: client.agent.converter)
    assert (again.settings.mode, again.settings.volume_db, again.status()["state"]) == ("robot", 3, "off")
    again.close()


def test_test_recording_does_not_need_the_cable(client, hardware):
    hardware["output"] = []
    assert client.get("/api/test/output.wav").status_code == 404
    assert client.post("/api/test").status_code == 200
    for which in ("input", "output"):
        assert client.get(f"/api/test/{which}.wav").content.startswith(b"RIFF")


def test_own_voice_is_recorded_used_and_deleted(client):
    assert client.put("/api/settings", json={"voice": "own"}).status_code == 409
    assert client.post("/api/own-voice").status_code == 200
    assert client.agent.config.own_voice.is_file()
    assert client.put("/api/settings", json={"voice": "own"}).status_code == 200
    status = client.delete("/api/own-voice").json()
    assert status["settings"]["voice"] == "thorsten" and not client.agent.config.own_voice.exists()


def test_own_voice_needs_enough_speech(client):
    client.agent.converter.speech = 2.0
    assert client.post("/api/own-voice").status_code == 422
    assert not client.agent.config.own_voice.exists()


def test_other_websites_cannot_switch_the_microphone_on(client):
    assert client.post("/api/start", headers={"X-Toolbox": ""}).status_code == 403
    assert client.get("/api/status", headers={"Host": "evil.example"}).status_code == 400
    assert client.get("/api/status").json()["state"] == "off"


def test_model_failure_is_shown(hardware, tmp_path):
    def fail(config):
        raise RuntimeError("no GPU")

    agent = api.Agent(api.Config(port=0, device="cpu", data_dir=tmp_path), fail)
    for _ in range(100):
        if agent.model_error:
            break
        __import__("time").sleep(0.01)
    assert agent.status()["models"] == "error" and agent.status()["model_error"] == "no GPU"
    agent.close()


def test_page_is_served(client):
    assert "Live voice" in client.get("/").text
    static = Path(api.__file__).parent / "static"
    for name in ("app.js", "app.css"):
        assert client.get(f"/static/{name}").content == (static / name).read_bytes()
