"""Agent configuration from VOICE_AGENT_* environment variables, and the user's saved choices."""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Mapping

ROOT = Path(__file__).resolve().parents[1]
MODES = ("neural", "female", "robot", "original")


@dataclass(frozen=True)
class Config:
    port: int
    device: str
    data_dir: Path

    @property
    def model_dir(self) -> Path:
        return self.data_dir / "models"

    @property
    def own_voice(self) -> Path:
        return self.data_dir / "own-voice.wav"

    @property
    def settings_file(self) -> Path:
        return self.data_dir / "settings.json"


def load_config(environ: Mapping[str, str] = os.environ) -> Config:
    local = environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Config(
        port=int(environ.get("VOICE_AGENT_PORT") or 8766),
        device=environ.get("VOICE_AGENT_DEVICE") or "cuda",
        data_dir=Path(environ.get("VOICE_AGENT_DATA") or Path(local) / "toolbox-voice-agent"),
    )


@dataclass
class Settings:
    """Devices are stored by name: PortAudio's numbers change whenever something is plugged in."""

    mode: str = "neural"
    voice: str = "thorsten"  # target of the neural mode: "thorsten" or "own"
    input: str | None = None
    output: str | None = None
    monitor: str | None = None  # None = don't listen along
    volume_db: float = 0.0

    @classmethod
    def load(cls, path: Path) -> "Settings":
        try:
            stored = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return cls()
        known = cls.__dataclass_fields__
        settings = cls(**{k: v for k, v in stored.items() if k in known}) if isinstance(stored, dict) else cls()
        if settings.mode not in MODES:
            settings.mode = cls.mode
        return settings

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        part = path.with_suffix(".part")
        part.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")
        part.replace(path)
