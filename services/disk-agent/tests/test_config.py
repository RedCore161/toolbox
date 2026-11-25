import pytest

from diskagent.config import ConfigError, load_config


def write_env(tmp_path, text):
    path = tmp_path / ".env"
    path.write_text(text, encoding="utf-8")
    return path


def test_reads_repo_env_file(tmp_path):
    lines = ["# comment", "DISK_AGENT_TOKEN=abc", "DISK_SCAN_ROOTS=C:\\,D:\\", "DISK_THRESHOLD_MB=300"]
    env = write_env(tmp_path, "\n".join(lines) + "\n")
    config = load_config(env, environ={})
    assert config.token == "abc"
    assert config.scan_roots == ("C:\\", "D:\\")
    assert config.threshold_bytes == 300 * 1024**2


def test_environment_overrides_file(tmp_path):
    env = write_env(tmp_path, "DISK_AGENT_TOKEN=abc\n")
    config = load_config(env, environ={"DISK_AGENT_TOKEN": "xyz"})
    assert config.token == "xyz"


def test_defaults(tmp_path):
    env = write_env(tmp_path, 'DISK_AGENT_TOKEN="abc"\n')
    config = load_config(env, environ={})
    assert config.token == "abc"
    assert config.port == 8765
    assert config.threshold_mb == 250
    assert config.zip_margin_gb == 2
    assert config.zip_margin_bytes == 2 * 1024**3
    assert config.synology_user == "CHANGE_ME"
    assert config.data_dir.name == "toolbox-disk-agent"


def test_missing_token_raises(tmp_path):
    env = write_env(tmp_path, "DISK_AGENT_TOKEN=\n")
    with pytest.raises(ConfigError):
        load_config(env, environ={})
