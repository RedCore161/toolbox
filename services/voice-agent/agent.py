"""Entry point: python agent.py (binds to 127.0.0.1 only)."""
import logging
import sys

import uvicorn

from voiceagent.api import create_app
from voiceagent.config import load_config


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    config = load_config()
    print(f"Live voice: http://127.0.0.1:{config.port}/", flush=True)
    uvicorn.run(create_app(config), host="127.0.0.1", port=config.port, access_log=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
