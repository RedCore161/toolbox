from dataclasses import dataclass, field, replace

import pytest
from fastapi.testclient import TestClient

from diskagent.api import Services, create_app
from diskagent.config import Config
from diskagent.recyclebin import BinStatus
from diskagent.store import FileRow, FolderRow, History, Store

TOKEN = "test-token"
MB = 1024 ** 2
NOW = 1_800_000_000.0
DAY = 86400.0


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


@dataclass
class FakeRecycleBin:
    """Implements the RecycleBin Protocol; records calls as (name, argument)."""

    bin_status: BinStatus = field(default_factory=lambda: BinStatus(2 * MB, 3, 100 * MB, False))
    calls: list = field(default_factory=list)

    def status(self, drive: str) -> BinStatus:
        self.calls.append(("status", drive))
        return self.bin_status

    def send(self, path: str) -> None:
        self.calls.append(("send", path))

    def empty(self, drive: str) -> None:
        self.calls.append(("empty", drive))


def make_services(tmp_path, **config_overrides) -> Services:
    config = make_config(tmp_path, **config_overrides)
    return Services(config=config, bin=FakeRecycleBin(), history=History(config.data_dir / "history.db"))


@pytest.fixture
def services(tmp_path):
    return make_services(tmp_path)


@pytest.fixture
def client(services):
    with TestClient(create_app(services.config, services)) as c:
        c.headers["X-Agent-Token"] = TOKEN
        yield c


@pytest.fixture
def small_store(tmp_path):
    """A small closed scan store at data/scan.db; returns its path."""
    path = tmp_path / "data" / "scan.db"
    s = Store.create(path)
    s.set_meta(threshold_bytes=250 * MB, started_at=NOW - 60, finished_at=NOW, skipped_folders=2,
               atime_reliable=True)
    s.add_folders([
        FolderRow("C:\\a", None, "a", 900 * MB, 3, NOW, 0, "check", ""),
        FolderRow("C:\\a\\b", "C:\\a", "b", 700 * MB, 2, NOW, 0, "check", ""),
    ])
    s.add_files([
        FileRow("C:\\a\\b\\movie.mp4", 300 * MB, NOW - 100 * DAY, NOW, "video", "check", ""),
        FileRow("C:\\a\\b\\old.log", 400 * MB, NOW - 10 * DAY, NOW, "log", "safe", "Temporary files"),
        FileRow("C:\\a\\Sys.iso", 260 * MB, NOW - DAY, NOW, "disk_image", "keep", "Windows system file"),
    ])
    s.close()
    return path
