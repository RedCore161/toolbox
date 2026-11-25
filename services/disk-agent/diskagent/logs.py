"""The agent's log file: <data_dir>\\agent.log, rotated at 2 MB, 5 files kept.

Modules log to logging.getLogger(__name__) (all below "diskagent"). Never log the token or the
Synology password; Config's repr() leaves both out.
"""
from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler

from .config import Config

LOG_NAME = "agent.log"
MAX_BYTES = 2 * 1024 ** 2
BACKUPS = 4  # agent.log + agent.log.1 ... .4
_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"

log = logging.getLogger("diskagent")


def setup(config: Config) -> RotatingFileHandler:
    """Attach the rotating log file to the "diskagent" logger (replacing an earlier one) and log the start."""
    config.data_dir.mkdir(parents=True, exist_ok=True)
    for old in [h for h in log.handlers if getattr(h, "_diskagent_file", False)]:
        log.removeHandler(old)
        old.close()
    handler = RotatingFileHandler(config.data_dir / LOG_NAME, maxBytes=MAX_BYTES, backupCount=BACKUPS,
                                  encoding="utf-8")
    handler.setFormatter(logging.Formatter(_FORMAT))
    handler._diskagent_file = True  # type: ignore[attr-defined]
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    log.info("disk agent starting: %r", config)
    return handler
