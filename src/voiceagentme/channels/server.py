"""The web server every call lands on.

    POST /twilio/voice          Twilio's "a call is coming in" webhook
    WS   /twilio/stream         Twilio media stream (phone audio)
    POST /twilio/after-stream   Twilio asks what to do once the agent is done
    WS   /bridge/ws             audio bridge: Discord sidecar, browser page, anything else
    GET  /web                   browser test page (talk to your agent from a laptop mic)
    *    /owner/...             your status and messages (see channels/owner.py)
    GET  /healthz               liveness check
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from importlib.resources import files

from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from loguru import logger

from ..config import Settings
from .bridge import BridgeChannel
from .context import AppContext
from .owner import OwnerAPI
from .twilio import TwilioChannel


def create_app(settings: Settings) -> FastAPI:
    ctx = AppContext(settings)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        kb = ctx.knowledge.get()
        for row in kb.summary():
            profile = "profile ready" if row["profile"] else "no profile (run `voiceagentme ingest`)"
            logger.info(f"Knowledge for {row['tier']} callers: ~{row['tokens']} tokens, {row['mode']} mode, {profile}")
        ctx.contacts()
        refresher = asyncio.create_task(_refresh_calendar(ctx)) if ctx.live.calendar else None
        yield
        if refresher:
            refresher.cancel()

    app = FastAPI(title="VoiceagentMe", lifespan=lifespan)
    app.include_router(TwilioChannel(ctx).router())
    app.include_router(OwnerAPI(ctx).router())
    if settings.bridge.enabled:
        app.include_router(BridgeChannel(ctx).router())

    if settings.bridge.enabled and settings.bridge.web_client:
        page = files("voiceagentme.channels").joinpath("web/index.html").read_text(encoding="utf-8")

        @app.get("/web", response_class=HTMLResponse)
        async def web_client() -> str:
            return page

    @app.get("/healthz")
    async def healthz() -> dict:
        return {"ok": True}

    return app


async def _refresh_calendar(ctx: AppContext) -> None:
    """Keep the calendar fresh in the background, so calls never wait on the network."""
    calendar = ctx.live.calendar
    while True:
        try:
            await asyncio.to_thread(calendar.refresh)
        except Exception as e:  # keep going; the last good copy stays in use
            logger.warning(f"Calendar refresh failed: {e}")
        await asyncio.sleep(calendar.refresh_seconds)
