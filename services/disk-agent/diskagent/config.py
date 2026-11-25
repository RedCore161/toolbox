"""Agent configuration: repo-root .env, overridden by real environment variables."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

REPO_DIR = Path(__file__).resolve().parents[3]
DEFAULT_ENV_FILE = REPO_DIR / ".env"


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Config:
    token: str = field(repr=False)  # secrets stay out of repr() and logs
    port: int
    scan_roots: tuple[str, ...]
    threshold_mb: int
    zip_margin_gb: float
    data_dir: Path
    repo_dir: Path
    synology_host: str
    synology_share: str
    synology_folder: str
    synology_user: str
    synology_password: str = field(repr=False)

    @property
    def threshold_bytes(self) -> int:
        return self.threshold_mb * 1024**2

    @property
    def zip_margin_bytes(self) -> int:
        return int(self.zip_margin_gb * 1024**3)


def parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def load_config(
    env_file: Path | None = DEFAULT_ENV_FILE,
    environ: Mapping[str, str] = os.environ,
) -> Config:
    values = parse_env_file(env_file) if env_file else {}
    values.update({k: v for k, v in environ.items() if k in values or k.startswith(("DISK_", "SYNOLOGY_"))})

    def get(key: str, default: str) -> str:
        return values.get(key) or default

    token = get("DISK_AGENT_TOKEN", "")
    if not token:
        raise ConfigError("DISK_AGENT_TOKEN is empty; set it in the repo-root .env")

    data = get("DISK_AGENT_DATA", "")
    if not data:
        data = str(Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "toolbox-disk-agent")

    try:
        port = int(get("DISK_AGENT_PORT", "8765"))
        threshold_mb = int(get("DISK_THRESHOLD_MB", "250"))
        zip_margin_gb = float(get("DISK_ZIP_MARGIN_GB", "2"))
    except ValueError as exc:
        raise ConfigError(f"invalid number in configuration: {exc}") from exc

    roots = tuple(r.strip() for r in get("DISK_SCAN_ROOTS", "C:\\").split(",") if r.strip())
    return Config(
        token=token,
        port=port,
        scan_roots=roots,
        threshold_mb=threshold_mb,
        zip_margin_gb=zip_margin_gb,
        data_dir=Path(data),
        repo_dir=REPO_DIR,
        synology_host=get("SYNOLOGY_HOST", "synology.local"),
        synology_share=get("SYNOLOGY_SHARE", "archive"),
        synology_folder=get("SYNOLOGY_FOLDER", "toolbox-cleanup"),
        synology_user=get("SYNOLOGY_USER", "CHANGE_ME"),
        synology_password=get("SYNOLOGY_PASSWORD", "CHANGE_ME"),
    )
