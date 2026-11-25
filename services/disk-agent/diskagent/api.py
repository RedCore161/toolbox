"""HTTP API of the disk agent. Everything except /health needs the X-Agent-Token header."""
from __future__ import annotations

import hmac
from dataclasses import dataclass

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .config import Config

VERSION = "1"
PUBLIC_PATHS = {"/health"}


@dataclass
class Services:
    """Collaborators shared by the routes; later tasks add store, history, bin, runner."""

    config: Config


def create_app(config: Config, services: Services | None = None) -> FastAPI:
    app = FastAPI(title="Toolbox disk agent", version=VERSION)
    app.state.services = services or Services(config=config)

    @app.middleware("http")
    async def require_token(request: Request, call_next):
        if request.url.path not in PUBLIC_PATHS:
            sent = request.headers.get("X-Agent-Token", "")
            if not hmac.compare_digest(sent.encode(), config.token.encode()):
                return JSONResponse({"detail": "missing or wrong agent token"}, status_code=401)
        return await call_next(request)

    @app.get("/health")
    def health():
        return {"ok": True, "version": VERSION}

    return app
