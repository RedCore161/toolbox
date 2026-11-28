import threading
from dataclasses import dataclass, field, replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from diskagent import scanner
from diskagent.api import Services, create_app
from diskagent.classify import Rules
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


GB = 1024 ** 3


def _bytes_of(path: str) -> int:
    p = Path(path)
    if p.is_dir():
        return sum(f.stat().st_size for f in p.rglob("*") if f.is_file())
    return p.stat().st_size if p.exists() else 0


@dataclass
class FakeRecycleBin:
    """Implements the RecycleBin Protocol; records calls as (name, argument).

    send() leaves the item on disk but, like Windows, makes the bin grow by it (unless `grows` is off)."""

    bin_status: BinStatus = field(default_factory=lambda: BinStatus(2 * MB, 3, 100 * GB, False))
    calls: list = field(default_factory=list)
    status_error: Exception | None = None  # raised by status() when set
    send_errors: dict = field(default_factory=dict)  # path -> exception raised by send(path)
    grows: bool = True

    def status(self, drive: str) -> BinStatus:
        self.calls.append(("status", drive))
        if self.status_error is not None:
            raise self.status_error
        return self.bin_status

    def send(self, path: str) -> None:
        self.calls.append(("send", path))
        if path in self.send_errors:
            raise self.send_errors[path]
        if self.grows:
            self.bin_status = replace(self.bin_status, bytes=self.bin_status.bytes + _bytes_of(path),
                                      count=self.bin_status.count + 1)

    def empty(self, drive: str) -> None:
        self.calls.append(("empty", drive))
        self.bin_status = replace(self.bin_status, bytes=0, count=0)


def make_services(tmp_path, **config_overrides) -> Services:
    config = make_config(tmp_path, **config_overrides)
    return Services(config=config, bin=FakeRecycleBin(), history=History(config.data_dir / "history.db"))


@pytest.fixture(autouse=True)
def no_network_probe(monkeypatch):
    """Destinations count as local drives, so no test asks a (made-up) network host whether its connection is
    encrypted. Tests of that check patch destinations._probe themselves."""
    from diskagent import destinations
    monkeypatch.setattr(destinations, "_probe", lambda path: None)


@pytest.fixture
def no_bin_margin(monkeypatch):
    """The Recycle Bin safety margin (>= 256 MiB) dwarfs byte-sized test files; tests of other bin rules
    with tiny bins turn it off."""
    from diskagent import jobs
    monkeypatch.setattr(jobs, "BIN_MARGIN_MIN", 0)
    monkeypatch.setattr(jobs, "BIN_MARGIN_SHARE", 0.0)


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


@dataclass
class Tree:
    """A real folder tree under tmp_path/root, scanned into the services' scan.db."""

    root: Path
    services: Services

    @property
    def ctx(self):
        return self.services.jobs.ctx

    def write(self, rel: str, size: int) -> str:
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x" * size)
        return str(p)

    def scan(self) -> None:
        cfg = self.services.config
        rules = Rules(cfg.scan_roots, [str(cfg.repo_dir), str(cfg.data_dir)])
        scanner.scan([str(self.root)], rules, 1, self.services.scan_db, lambda p: None,
                     threading.Event(), NOW).close()


@pytest.fixture
def tree(tmp_path, monkeypatch):
    monkeypatch.setattr(scanner, "MIN_FOLDER_BYTES", 0)  # keep every folder in the store
    root = tmp_path / "root"
    root.mkdir()
    return Tree(root, make_services(tmp_path, scan_roots=(str(root),)))
