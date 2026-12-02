"""The FastAPI app: the bus, /health, the Drive loops (watcher, registry, last-message writer, from-router writer),
Telegram and the daily database backup."""

import asyncio
import json
import logging
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException

from app import config

try:
    from app import VERSION, backup, bus, channel, db, last, log, outfiles, registry, telegram, watcher
except config.MissingSetting as e:  # a setting read at import is missing: one line naming it, not a traceback
    raise SystemExit(f"router: {e}") from None

BUS_PREFIX = "/bus/"


class AsciiJSONResponse(JSONResponse):
    def render(self, content: object) -> bytes:
        return json.dumps(content, separators=(",", ":")).encode()


def bus_error(status: int, reason: str) -> Response:
    """The bus error body: the reason only, never the query."""
    return AsciiJSONResponse(status_code=status, content={"error": reason}, headers={"Cache-Control": "no-store"})


def create_app(background: bool = True) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        logging.basicConfig(stream=sys.stdout, format="%(message)s", level=logging.INFO)
        config.required("ROUTER_BRIDGE_TOKEN")
        log.redact()
        db.init()
        bus.startup()
        last.startup()
        loops: list[Callable[[], Awaitable[None]]] = [backup.run]
        if config.optional("ROUTER_DRIVE_SA_JSON"):
            loops += [watcher.run, registry.run, last.writer.run]
        else:
            log.event("watcher.skipped", reason="ROUTER_DRIVE_SA_JSON is not set")
        if writer := outfiles.writer():
            loops.append(writer.run)
        if telegram.enabled():
            loops += [telegram.sender, telegram.poller]
        else:
            log.event("telegram.skipped", reason="ROUTER_TELEGRAM_BOT_TOKEN or ROUTER_TELEGRAM_CHAT_ID is not set")
        tasks = [asyncio.create_task(loop()) for loop in loops] if background else []
        log.event("started", version=VERSION, background=background, telegram=telegram.enabled())
        yield
        for task in tasks:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    app = FastAPI(title="Router", version=VERSION, lifespan=lifespan)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError) -> JSONResponse:
        """FastAPI's 422 body, ASCII-escaped: a rejected lone surrogate echoed back cannot be encoded as UTF-8.
        The bus gets {"error": reason}, built from locations and messages only, never the input."""
        if request.url.path.startswith(BUS_PREFIX):
            return bus_error(422, "; ".join(f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors()))
        return AsciiJSONResponse(status_code=422, content={"detail": jsonable_encoder(exc.errors())})

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> Response:
        if request.url.path.startswith(BUS_PREFIX):
            response = bus_error(exc.status_code, str(exc.detail))
            response.headers.update(exc.headers or {})
            return response
        return await http_exception_handler(request, exc)

    @app.exception_handler(Exception)
    async def server_error(request: Request, _: Exception) -> Response:
        if request.url.path.startswith(BUS_PREFIX):
            return bus_error(500, "internal error")
        return PlainTextResponse("Internal Server Error", status_code=500)

    app.include_router(bus.router)
    app.include_router(channel.router)

    @app.get("/health")
    def health() -> dict[str, bool | str]:
        return {"ok": True, "version": VERSION}

    return app


app = create_app()
