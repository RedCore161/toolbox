from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from diskagent.api import create_app
from diskagent.config import Config

TOKEN = "test-token"


def make_config(tmp_path, **overrides) -> Config:
    config = Config(
        token=TOKEN,
        port=8765,
        scan_roots=(str(tmp_path),),
        threshold_mb=250,
        zip_margin_gb=2,
        data_dir=tmp_path / "data",
        repo_dir=tmp_path / "repo",
        synology_host="synology.local",
        synology_share="archive",
        synology_folder="toolbox-cleanup",
        synology_user="CHANGE_ME",
        synology_password="CHANGE_ME",
    )
    return replace(config, **overrides)


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(make_config(tmp_path))) as c:
        c.headers["X-Agent-Token"] = TOKEN
        yield c
