"""``python -m dashboard``: Ducat's screen at http://127.0.0.1:8095, for this machine only.

It has no control of any kind: every route is a GET, it holds no signing secret, and the broker it is given can only
read. Approving, halting and raising cash stay signed commands (``risk_router.core_ctl``).
"""

from __future__ import annotations

import argparse
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

import tier0_core
from dashboard.collect import ReadOnlyBroker, Sources, collect

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
           "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                                      "img-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"}
FILES = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"), "/app.css": ("app.css", "text/css")}


def create_app(sources: Sources, *, on_close: Any = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        if on_close is not None:
            await on_close()

    app = FastAPI(title="Ducat", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    # Only this machine's own names: a web page elsewhere cannot point its domain here and read the account.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])

    @app.get("/api/state")
    async def state() -> JSONResponse:
        return JSONResponse(await collect(sources), headers=HEADERS)

    def serve(name: str, kind: str) -> Any:
        async def page() -> FileResponse:
            return FileResponse(HERE / "static" / name, media_type=kind, headers=HEADERS)
        return page

    for path, (name, kind) in FILES.items():
        app.get(path)(serve(name, kind))
    return app


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m dashboard", description=__doc__.split("\n\n")[0])
    parser.add_argument("--port", type=int, default=8095)
    args = parser.parse_args()
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
    from risk_router.alpaca_async import AsyncAlpaca
    key, secret = os.getenv("CORE_ALPACA_KEY_ID", "").strip(), os.getenv("CORE_ALPACA_SECRET_KEY", "").strip()
    alpaca = AsyncAlpaca(key, secret) if key and secret else None
    sources = Sources(
        broker=ReadOnlyBroker(alpaca) if alpaca else None,
        policy=tier0_core.load_policy(Path(os.getenv("CORE_POLICY_PATH", str(ROOT / "policy" / "core.toml")))),
        state_dir=ROOT / os.getenv("CORE_STATE_DIR", "core-state"), shadow_dir=ROOT / "shadow-state",
        log_dir=Path.home() / "Library" / "Logs", router_url=os.getenv("CORE_ROUTER_URL", "http://127.0.0.1:8080"))
    uvicorn.run(create_app(sources, on_close=alpaca.aclose if alpaca else None), host="127.0.0.1", port=args.port,
                log_level="warning")


if __name__ == "__main__":
    main()
