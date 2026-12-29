from voiceagent.config import Settings, load_config


def test_settings_round_trip(tmp_path):
    path = tmp_path / "new" / "settings.json"
    Settings(mode="robot", input="Mikrofon (Größe Ω)").save(path)
    assert Settings.load(path) == Settings(mode="robot", input="Mikrofon (Größe Ω)")


def test_broken_or_foreign_settings_fall_back(tmp_path):
    path = tmp_path / "settings.json"
    for content in ("", "[]", '{"mode": "gone", "removed_key": 1}'):
        path.write_text(content, encoding="utf-8")
        assert Settings.load(path) == Settings()


def test_config_defaults(tmp_path):
    config = load_config({"LOCALAPPDATA": str(tmp_path)})
    assert config.port == 8766 and config.model_dir == tmp_path / "toolbox-voice-agent" / "models"
