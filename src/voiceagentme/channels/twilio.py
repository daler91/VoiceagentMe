"""Phone calls through Twilio Media Streams.

  1. Someone calls your Twilio number, or your cell forwards an unanswered call to it.
  2. Twilio POSTs to /twilio/voice. We check Twilio's signature, remember who is calling
     under a one-time token, and answer with TwiML that opens a two-way media stream
     to /twilio/stream carrying that token.
  3. The stream carries 8 kHz mu-law audio both ways; Pipecat's TwilioFrameSerializer
     converts it, and run_call() does the rest.
  4. When the agent hangs up or transfers, the stream closes and Twilio asks
     /twilio/after-stream what to do next: <Hangup/>, or <Dial> your real number.

Caller identity comes from the signed webhook, never from the media stream itself, so a
client that connects to /twilio/stream directly can't claim to be your mom.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import os
import secrets
import time
from dataclasses import dataclass
from html import escape

from fastapi import APIRouter, HTTPException, Request, Response, WebSocket
from loguru import logger
from pipecat.runner.utils import parse_telephony_websocket
from pipecat.serializers.twilio import TwilioFrameSerializer
from pipecat.transports.websocket.fastapi import (
    FastAPIWebsocketParams,
    FastAPIWebsocketTransport,
)

from ..agent.session import CallSession
from ..voice.pipeline import run_call
from .context import AppContext

PENDING_TTL_SECONDS = 60
TWILIO_SAMPLE_RATE = 8000


@dataclass
class PendingCall:
    call_sid: str
    from_number: str
    to_number: str
    stir_verstat: str
    created: float


class TwilioChannel:
    def __init__(self, ctx: AppContext):
        self.ctx = ctx
        self._pending: dict[str, PendingCall] = {}  # one-time token -> verified call details
        self._sessions: dict[str, CallSession] = {}  # CallSid -> session, until after-stream

    def router(self) -> APIRouter:
        router = APIRouter(prefix="/twilio")
        router.add_api_route("/voice", self.incoming_call, methods=["POST"])
        router.add_api_route("/after-stream", self.after_stream, methods=["POST"])
        router.add_api_websocket_route("/stream", self.media_stream)
        return router

    # --- webhooks ------------------------------------------------------------------------

    async def incoming_call(self, request: Request) -> Response:
        form = await self._validated_form(request)
        from_number, to_number = form.get("From", ""), form.get("To", "")
        if from_number and from_number == to_number:
            # A transferred call forwarded straight back here; don't loop.
            return _twiml("<Reject/>")
        self._expire_pending()
        token = secrets.token_urlsafe(24)
        self._pending[token] = PendingCall(
            call_sid=form.get("CallSid", ""),
            from_number=from_number,
            to_number=to_number,
            stir_verstat=form.get("StirVerstat", ""),
            created=time.monotonic(),
        )
        base = self._public_base(request)
        stream_url = ("wss://" if base.startswith("https://") else "ws://") + base.split("://", 1)[1] + "/twilio/stream"
        return _twiml(
            f'<Connect action="{escape(base)}/twilio/after-stream">'
            f'<Stream url="{escape(stream_url)}">'
            f'<Parameter name="session_token" value="{token}"/>'
            "</Stream></Connect>"
        )

    async def after_stream(self, request: Request) -> Response:
        form = await self._validated_form(request)
        session = self._sessions.pop(form.get("CallSid", ""), None)
        if session and session.transfer_to:
            logger.info(f"Call {session.id}: transferring to {session.transfer_to}")
            return _twiml(f"<Dial>{escape(session.transfer_to)}</Dial>")
        return _twiml("<Hangup/>")

    # --- media stream --------------------------------------------------------------------

    async def media_stream(self, websocket: WebSocket) -> None:
        await websocket.accept()
        try:
            transport_type, call_data = await parse_telephony_websocket(websocket)
        except ValueError:
            return
        pending = self._pending.pop(str(call_data.body.get("session_token", "")), None)
        if transport_type != "twilio" or pending is None or pending.call_sid != call_data.call_id:
            logger.warning("Rejected a media stream without a valid session token")
            await websocket.close(code=1008)
            return

        settings = self.ctx.settings
        caller = self.ctx.contacts().identify_phone(
            pending.from_number,
            stir_verstat=pending.stir_verstat,
            unverified_max_tier=settings.phone.unverified_caller_max_tier,
            owner_name=settings.owner.first_name,
        )
        session = CallSession(
            settings,
            self.ctx.knowledge.get(),
            caller,
            live=self.ctx.live,
            call_id=pending.call_sid,
            channel_can_transfer=True,
        )
        self._sessions[pending.call_sid] = session

        serializer = TwilioFrameSerializer(
            stream_sid=call_data.stream_id or "",
            call_sid=call_data.call_id,
            # Hang-ups and transfers happen in /twilio/after-stream instead, which works
            # without REST credentials and can't cut a transfer short.
            params=TwilioFrameSerializer.InputParams(auto_hang_up=False),
        )
        transport = FastAPIWebsocketTransport(
            websocket=websocket,
            params=FastAPIWebsocketParams(
                audio_in_enabled=True,
                audio_out_enabled=True,
                add_wav_header=False,
                serializer=serializer,
            ),
        )
        try:
            await run_call(
                transport,
                session,
                settings,
                self.ctx.notifier,
                audio_in_sample_rate=TWILIO_SAMPLE_RATE,
                audio_out_sample_rate=TWILIO_SAMPLE_RATE,
            )
        finally:
            # after-stream normally pops the session; drop it anyway if Twilio never asks.
            asyncio.get_running_loop().call_later(300, self._sessions.pop, pending.call_sid, None)

    # --- helpers -------------------------------------------------------------------------

    async def _validated_form(self, request: Request) -> dict[str, str]:
        form = {k: str(v) for k, v in (await request.form()).items()}
        if not self.ctx.settings.phone.validate_signature:
            return form
        auth_token = os.environ.get("TWILIO_AUTH_TOKEN", "")
        if not auth_token:
            logger.error("TWILIO_AUTH_TOKEN isn't set, so Twilio webhooks can't be verified. Set it, or set phone.validate_signature: false for local testing.")
            raise HTTPException(status_code=500, detail="Webhook verification is not configured")
        url = self._public_base(request) + request.url.path
        if request.url.query:
            url += "?" + request.url.query
        if not twilio_signature_ok(auth_token, url, form, request.headers.get("X-Twilio-Signature", "")):
            logger.warning(f"Rejected a webhook with a bad Twilio signature (validated against {url}; check phone.public_base_url)")
            raise HTTPException(status_code=403, detail="Invalid signature")
        return form

    def _public_base(self, request: Request) -> str:
        configured = self.ctx.settings.phone.public_base_url
        if configured:
            return configured.rstrip("/")
        proto = request.headers.get("x-forwarded-proto", request.url.scheme)
        host = request.headers.get("x-forwarded-host", request.headers.get("host", request.url.netloc))
        return f"{proto}://{host}"

    def _expire_pending(self) -> None:
        cutoff = time.monotonic() - PENDING_TTL_SECONDS
        for token in [t for t, p in self._pending.items() if p.created < cutoff]:
            del self._pending[token]


def twilio_signature_ok(auth_token: str, url: str, params: dict[str, str], signature: str) -> bool:
    """Twilio's request signature: HMAC-SHA1 over the URL plus sorted POST params, base64."""
    payload = url + "".join(key + params[key] for key in sorted(params))
    digest = hmac.new(auth_token.encode("utf-8"), payload.encode("utf-8"), hashlib.sha1).digest()
    return hmac.compare_digest(base64.b64encode(digest).decode("ascii"), signature or "")


def _twiml(body: str) -> Response:
    return Response(
        content=f'<?xml version="1.0" encoding="UTF-8"?><Response>{body}</Response>',
        media_type="application/xml",
    )
