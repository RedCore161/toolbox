"""Entry point: python agent.py (binds to 127.0.0.1 only)."""
import sys

import uvicorn

from diskagent.api import create_app
from diskagent.config import ConfigError, load_config


def main() -> int:
    try:
        config = load_config()
    except ConfigError as exc:
        print(f"Disk agent cannot start: {exc}", file=sys.stderr)
        return 1
    uvicorn.run(create_app(config), host="127.0.0.1", port=config.port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
