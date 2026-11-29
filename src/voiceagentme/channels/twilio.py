"""Phone calls through Twilio Media Streams.

  1. Someone calls your Twilio number, or your cell forwards an unanswered call to it.
  2. Twilio POSTs to /twilio/voice. We check Twilio's signature, remember who is calling
     under a one-time token, and answer with TwiML that opens a two-way media stream
     to /twilio/stream carrying that token.
  3. The stream carries 8 kHz mu-law audio both ways; Pipecat's TwilioFrameSerializer
     converts it, and run_call() does the rest.
  4. When the agent hangs up or transfers, the stream closes and Twilio asks
     /twilio/after-stream what to do next: <Hangup/>, or <Dial> your real number.
     If you don't pick up a transfer, /twilio/after-transfer offers voicemail.

When the agent can't take a call, or has to give up partway (see voice/health.py), the
caller isn't dropped. /twilio/after-stream answers with voicemail instead: Twilio's own
voice asks for a message and Twilio records it, which works while the speech providers or
Claude are down. Twilio then tells /twilio/voicemail, and the recording becomes a message
for you like any other. A call this server doesn't know (it restarted mid-call, or the
media stream never reached it) gets voicemail too. If the server can't be reached at all,
Twilio's fallback URL takes over: see docs/reliability.md.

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
from datetime import UTC, datetime
from functools import partial
from html import escape

from fastapi import APIRouter, HTTPException, Request, Response, WebSocket
from loguru import logger
from pipecat.frames.frames import (
    Frame,
    OutputTransportMessageFrame,
    OutputTransportMessageUrgentFrame,
)
from pipecat.runner.utils import parse_telephony_websocket
from pipecat.serializers.twilio import TwilioFrameSerializer
from pipecat.transports.websocket.fastapi import (
    FastAPIWebsocketParams,
    FastAPIWebsocketTransport,
)
from starlette.websockets import WebSocketState

from ..agent.session import CallSession
from ..agent.tools import TakenMessage
from ..agent.tools.base import run_in_background
from ..voice.pipeline import run_call
from .context import AppContext

PENDING_TTL_SECONDS = 60
SESSION_TTL_SECONDS = 300
TWILIO_SAMPLE_RATE = 8000


class PhoneSerializer(TwilioFrameSerializer):
    """Twilio's media stream only takes its own kinds of message, so notes meant for other
    clients (transcript lines, what went wrong) stop here."""

    async def serialize(self, frame: Frame) -> str | bytes | None:
        if isinstance(frame, (OutputTransportMessageFrame, OutputTransportMessageUrgentFrame)):
            return None
        return await super().serialize(frame)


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
        self._sessions: dict[str, CallSession] = {}  # CallSid -> session, kept a while for after-stream

    def router(self) -> APIRouter:
        router = APIRouter(prefix="/twilio")
        router.add_api_route("/voice", self.incoming_call, methods=["POST"])
        router.add_api_route("/after-stream", self.after_stream, methods=["POST"])
        router.add_api_route("/after-transfer", self.after_transfer, methods=["POST"])
        router.add_api_route("/voicemail", self.voicemail_left, methods=["POST"])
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
        call_sid = form.get("CallSid", "")
        # Not popped: if Twilio asks twice, it gets the same answer.
        session = self._sessions.get(call_sid)
        if session and session.transfer_to:
            logger.info(f"Call {session.id}: transferring to {session.transfer_to}")
            # Twilio reports back how the transfer went, so a caller you don't pick up for
            # isn't left at a dead end.
            report_to = f"{escape(self._public_base(request))}/twilio/after-transfer"
            return _twiml(f'<Dial action="{report_to}">{escape(session.transfer_to)}</Dial>')
        on_the_line = form.get("CallStatus", "in-progress") == "in-progress"
        if on_the_line and (session is None or session.failure):
            if session is None:
                # Twilio connected a call that never became a conversation here, or the
                # server restarted in the middle of one.
                logger.warning(f"Call {call_sid} has no conversation on this server; offering voicemail")
                self.ctx.report(
                    "A phone call reached Twilio but this server has no conversation for it: either the "
                    "media stream (the /twilio/stream websocket) can't get through, or the server "
                    "restarted mid-call. The caller was offered voicemail."
                )
            if self.ctx.settings.phone.voicemail.enabled:
                return self._voicemail(request)
        return _twiml("<Hangup/>")

    async def after_transfer(self, request: Request) -> Response:
        """A transfer to the real you ended. If you never picked up (no answer, busy, or
        your phone forwarded the call straight back here), the caller gets voicemail."""
        form = await self._validated_form(request)
        reached = form.get("DialCallStatus") in ("completed", "answered")
        on_the_line = form.get("CallStatus", "in-progress") == "in-progress"
        if not reached and on_the_line and self.ctx.settings.phone.voicemail.enabled:
            logger.info(f"Call {form.get('CallSid', '')}: the transfer wasn't picked up ({form.get('DialCallStatus')}); offering voicemail")
            return self._voicemail(request)
        return _twiml("<Hangup/>")

    # --- voicemail -----------------------------------------------------------------------

    def _voicemail(self, request: Request) -> Response:
        """TwiML that has Twilio ask for a message and record it. Nothing in it needs the
        speech providers or Claude."""
        cfg = self.ctx.settings.phone.voicemail
        prompt = cfg.prompt.replace("{owner}", self.ctx.settings.owner.first_name)
        return _twiml(
            self._say(prompt)
            + f'<Record action="{escape(self._public_base(request))}/twilio/voicemail" '
            f'maxLength="{int(cfg.max_seconds)}" playBeep="true"/>'
            # Only reached when nothing was recorded.
            "<Hangup/>"
        )

    def _say(self, text: str) -> str:
        cfg = self.ctx.settings.phone.voicemail
        attributes = "".join(
            f' {name}="{escape(value)}"' for name, value in (("voice", cfg.voice), ("language", cfg.language)) if value
        )
        return f"<Say{attributes}>{escape(text)}</Say>"

    async def voicemail_left(self, request: Request) -> Response:
        """Twilio finished recording a voicemail (the caller hung up, pressed a key, or ran
        out of time). Also the `action` for the fallback TwiML in docs/reliability.md."""
        form = await self._validated_form(request)
        if form.get("RecordingUrl"):
            # Filing it writes to disk and sends your notification; don't hold the line for that.
            run_in_background(partial(self._file_voicemail, form))
        return _twiml(self._say(self.ctx.settings.phone.voicemail.thanks) + "<Hangup/>")

    def _file_voicemail(self, form: dict[str, str]) -> None:
        """Turn a recording into a message for the owner: record, memory, notification."""
        settings = self.ctx.settings
        number = form.get("From", "")
        url = form["RecordingUrl"]
        if not url.rsplit("/", 1)[-1].count("."):
            url += ".mp3"  # plays anywhere; without an extension Twilio serves WAV
        try:
            caller = self.ctx.contacts().identify_phone(
                number,
                stir_verstat=form.get("StirVerstat", ""),
                unverified_max_tier=settings.phone.unverified_caller_max_tier,
                owner_name=settings.owner.first_name,
            )
            session = CallSession(
                settings,
                self.ctx.knowledge.get(),
                caller,
                live=self.ctx.live,
                notifier=self.ctx.notifier,
                # Its own record, next to the one for the call that led to it.
                call_id=f"{form['CallSid']}-voicemail" if form.get("CallSid") else None,
            )
            session.messages.append(
                TakenMessage(
                    caller_name=caller.name or "Unknown caller",
                    message=f"Left a voicemail{_length(form.get('RecordingDuration'))}.",
                    callback_number=caller.caller_id or "",
                    urgency="normal",
                    taken_at=datetime.now(UTC),
                    link=url,
                )
            )
            session.outcome = "left a voicemail"
            session.finish([])
            self.ctx.notifier.call_finished(session)
        except Exception:
            # Whatever is wrong, the owner still has to hear that someone left a message.
            logger.exception(f"Couldn't file the voicemail from {number or 'an unknown number'}")
            self.ctx.notifier.problem(
                f"Someone left a voicemail ({number or 'unknown number'}) that couldn't be filed with "
                f"your messages. Listen to it here: {url}"
            )

    # --- media stream --------------------------------------------------------------------

    async def media_stream(self, websocket: WebSocket) -> None:
        await websocket.accept()
        try:
            transport_type, call_data = await parse_telephony_websocket(websocket)
        except ValueError:
            await _close(websocket)
            return
        pending = self._pending.pop(str(call_data.body.get("session_token", "")), None)
        if transport_type != "twilio" or pending is None or pending.call_sid != call_data.call_id:
            logger.warning("Rejected a media stream without a valid session token")
            await _close(websocket, code=1008)
            return

        settings = self.ctx.settings
        try:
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
                notifier=self.ctx.notifier,
                call_id=pending.call_sid,
                channel_can_transfer=True,
            )
        except Exception as e:
            # Closing the stream sends Twilio to after-stream, which offers voicemail.
            logger.exception(f"Couldn't set up call {pending.call_sid}")
            self.ctx.report(f"Phone calls can't be answered: setting up the call failed ({type(e).__name__}: {e}).")
            await _close(websocket)
            return
        self._sessions[pending.call_sid] = session

        serializer = PhoneSerializer(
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
                audio_in_sample_rate=TWILIO_SAMPLE_RATE,
                audio_out_sample_rate=TWILIO_SAMPLE_RATE,
                # If the agent fails, voicemail takes over; it needn't say goodbye itself.
                hand_off_failures=settings.phone.voicemail.enabled,
            )
        finally:
            # A conversation that never got going leaves the stream open; closing it is
            # what moves Twilio on to after-stream.
            await _close(websocket)
            asyncio.get_running_loop().call_later(SESSION_TTL_SECONDS, self._sessions.pop, pending.call_sid, None)

    # --- helpers -------------------------------------------------------------------------

    async def _validated_form(self, request: Request) -> dict[str, str]:
        form = {k: str(v) for k, v in (await request.form()).items()}
        if not self.ctx.settings.phone.validate_signature:
            return form
        auth_token = os.environ.get("TWILIO_AUTH_TOKEN", "")
        signature = request.headers.get("X-Twilio-Signature", "")
        looks_like_twilio = bool(signature and form.get("CallSid"))
        if not auth_token:
            logger.error("TWILIO_AUTH_TOKEN isn't set, so Twilio webhooks can't be verified. Set it, or set phone.validate_signature: false for local testing.")
            if looks_like_twilio:
                self.ctx.report("Phone calls are being refused: TWILIO_AUTH_TOKEN isn't set on the server, so it can't tell that they come from Twilio.")
            raise HTTPException(status_code=500, detail="Webhook verification is not configured")
        url = self._public_base(request) + request.url.path
        if request.url.query:
            url += "?" + request.url.query
        if not twilio_signature_ok(auth_token, url, form, signature):
            logger.warning(f"Rejected a webhook with a bad Twilio signature (validated against {url}; check phone.public_base_url)")
            if looks_like_twilio:
                self.ctx.report(
                    "A phone call was refused because its Twilio signature didn't match. If real calls "
                    "aren't getting through, check phone.public_base_url and TWILIO_AUTH_TOKEN."
                )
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


def _length(seconds: str | None) -> str:
    """ " (1 minute 5 seconds)" for a recording's duration, or nothing if Twilio didn't say."""
    try:
        total = int(seconds or 0)
    except ValueError:
        return ""
    if total <= 0:
        return ""
    minutes, rest = divmod(total, 60)
    parts = [f"{n} {unit}{'s' if n != 1 else ''}" for n, unit in ((minutes, "minute"), (rest, "second")) if n]
    return f" ({' '.join(parts)})"


async def _close(websocket: WebSocket, code: int = 1000) -> None:
    if websocket.application_state is WebSocketState.DISCONNECTED:
        return
    try:
        await websocket.close(code=code)
    except Exception:
        pass  # the other side got there first
