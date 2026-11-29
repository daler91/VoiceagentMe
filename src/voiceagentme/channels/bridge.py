"""The audio bridge: one small websocket protocol for every voice system that isn't a phone line.

The Discord sidecar and the browser test page speak it, and so can anything else you
connect later (a SIP gateway, a mobile app, a game server). See docs/adding-a-channel.md.

    client -> server  1. text   {"type": "start", "token": BRIDGE_TOKEN, "channel": "discord",
                                 "sample_rate": 48000, "caller": {"id": "123", "name": "Jane"}}
                                 (or "participants": [{"id", "name"}, ...] for a group,
                                  or "test_tier": "public" when channel is "web")
                      2. binary raw PCM: 16-bit signed little-endian, mono, at sample_rate
    server -> client     binary agent audio, same format
                         text   {"type": "clear"}  stop playing buffered audio (caller barged in)
                                {"type": "end"}    the agent hung up
    Either side closes the websocket to end the call.

Group voice chats through your own account use channel "desktop" (see `voiceagentme
desktop`). The start message carries "tier" (what the chat may hear) and "auto_answer",
and the client can also send:
        {"type": "say", "text": "..."}         speak this in your voice (you typed it)
        {"type": "auto", "enabled": false}     stop or resume answering on its own
        {"type": "interrupt"}                  stop talking right now
    and receives {"type": "transcript", "role": "chat" | "you", "text": "..."} lines.

The bridge client vouches for who the caller is, which is why every connection has to
present BRIDGE_TOKEN.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import os
from collections.abc import Callable
from dataclasses import dataclass

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from loguru import logger
from pipecat.frames.frames import (
    AudioRawFrame,
    CancelFrame,
    EndFrame,
    Frame,
    InputAudioRawFrame,
    InterruptionFrame,
    InterruptionWorkerFrame,
    OutputTransportMessageFrame,
    OutputTransportMessageUrgentFrame,
    TTSSpeakFrame,
)
from pipecat.serializers.base_serializer import FrameSerializer
from pipecat.transports.websocket.fastapi import (
    FastAPIWebsocketParams,
    FastAPIWebsocketTransport,
)

from ..agent.callers import CallerIdentity, simulated_caller, voice_chat_caller
from ..agent.conversations import CALL, VOICE_CHAT, Conversation
from ..agent.session import CallSession
from ..knowledge.tiers import CALLER_TIERS, Tier
from ..voice.groupchat import VoiceChatControls
from ..voice.pipeline import run_call
from .context import AppContext

ALLOWED_SAMPLE_RATES = {8000, 16000, 24000, 44100, 48000}
# Pipeline rates: 16 kHz is plenty for VAD and speech recognition; 24 kHz is a native
# rate for the TTS providers. The serializer converts to and from the wire rate.
PIPELINE_IN_RATE = 16000
PIPELINE_OUT_RATE = 24000


class BridgeFrameSerializer(FrameSerializer):
    def __init__(self, wire_sample_rate: int, *, controls: VoiceChatControls | None = None):
        super().__init__(
            FrameSerializer.InputParams(
                audio_in_sample_rate=wire_sample_rate,
                audio_out_sample_rate=wire_sample_rate,
            )
        )
        # Set when the client is the owner's own (see ClientProfile.owner_controls): it may
        # send typed lines and flip the auto-answer switch.
        self._controls = controls

    async def serialize(self, frame: Frame) -> str | bytes | None:
        if isinstance(frame, InterruptionFrame):
            await self._reset_audio_out()
            return json.dumps({"type": "clear"})
        if isinstance(frame, AudioRawFrame):
            return await self._resample_audio_out(frame) or None
        if isinstance(frame, (EndFrame, CancelFrame)):
            return json.dumps({"type": "end"})
        if isinstance(frame, (OutputTransportMessageFrame, OutputTransportMessageUrgentFrame)):
            if self.should_ignore_frame(frame) or not isinstance(frame.message, dict):
                return None
            return json.dumps(frame.message)
        return None

    async def deserialize(self, data: str | bytes) -> Frame | None:
        if isinstance(data, (bytes, bytearray)):
            pcm = bytes(data[: len(data) - (len(data) % 2)])  # whole 16-bit samples only
            audio = await self._resample_audio_in(pcm)
            if not audio:
                return None
            return InputAudioRawFrame(audio=audio, num_channels=1, sample_rate=self._sample_rate)
        if self._controls is None:
            return None  # only the owner's own client may send control messages
        try:
            message = json.loads(data)
        except json.JSONDecodeError:
            return None
        kind = message.get("type") if isinstance(message, dict) else None
        if kind == "say" and str(message.get("text", "")).strip():
            return TTSSpeakFrame(str(message["text"]).strip())
        if kind == "auto":
            self._controls.auto_answer = bool(message.get("enabled"))
            logger.info(f"Auto-answer {'on' if self._controls.auto_answer else 'off'}")
        if kind == "interrupt":
            return InterruptionWorkerFrame()
        return None


def _tier_from(start: dict, key: str, default: Tier | str) -> Tier:
    tier = Tier.parse(str(start.get(key) or default))
    if tier not in CALLER_TIERS:
        raise ValueError(f"{key} must be public, contacts, or trusted")
    return tier


def _from_contacts(ctx: AppContext, channel: str, start: dict) -> CallerIdentity:
    """The usual case: the client says who is on the line, and contacts.yaml says who that is."""
    contacts = ctx.contacts()
    owner = ctx.settings.owner.first_name
    if participants := start.get("participants"):
        members = [(str(p.get("id", "")), p.get("name")) for p in participants if isinstance(p, dict)]
        return contacts.identify_group(channel, members, owner_name=owner)
    caller = start.get("caller") or {}
    return contacts.identify_platform(channel, caller.get("id"), caller.get("name"), owner_name=owner)


def _owner_chosen_tier(ctx: AppContext, channel: str, start: dict) -> CallerIdentity:
    """Your own account in a group voice chat: you choose what the chat may hear."""
    return voice_chat_caller(_tier_from(start, "tier", ctx.settings.voice_chat.default_tier))


def _test_tier(ctx: AppContext, channel: str, start: dict) -> CallerIdentity:
    """The browser page is for you, testing what different callers would hear."""
    return simulated_caller(_tier_from(start, "test_tier", "public"), channel=channel)


@dataclass(frozen=True)
class ClientProfile:
    """How the bridge treats one kind of client: what conversation it's in, how to work out
    who's on the line, and whether the client is the owner's own (so it may send typed
    lines and switches). A new client type that needs special handling is a row below."""

    kind: Conversation
    identify: Callable[[AppContext, str, dict], CallerIdentity]
    owner_controls: bool = False


PROFILES = {
    "desktop": ClientProfile(VOICE_CHAT, _owner_chosen_tier, owner_controls=True),
    "web": ClientProfile(CALL, _test_tier),
}
DEFAULT_PROFILE = ClientProfile(CALL, _from_contacts)  # discord, and anything else you connect


class BridgeChannel:
    def __init__(self, ctx: AppContext):
        self.ctx = ctx

    def router(self) -> APIRouter:
        router = APIRouter()
        router.add_api_websocket_route("/bridge/ws", self.handle)
        return router

    async def handle(self, websocket: WebSocket) -> None:
        await websocket.accept()
        try:
            start = json.loads(await asyncio.wait_for(websocket.receive_text(), timeout=10))
        except (TimeoutError, json.JSONDecodeError, WebSocketDisconnect, KeyError, RuntimeError):
            await _close(websocket, "expected a start message")
            return

        expected = os.environ.get("BRIDGE_TOKEN", "")
        if not expected:
            logger.error("BRIDGE_TOKEN isn't set; refusing bridge connections. Add it to .env.")
            await _close(websocket, "bridge not configured")
            return
        if not isinstance(start, dict) or start.get("type") != "start" or not hmac.compare_digest(
            str(start.get("token", "")).encode(), expected.encode()
        ):
            logger.warning("Rejected a bridge connection with a missing or wrong token")
            await _close(websocket, "unauthorized")
            return

        sample_rate = int(start.get("sample_rate") or 16000)
        if sample_rate not in ALLOWED_SAMPLE_RATES:
            await _close(websocket, f"sample_rate must be one of {sorted(ALLOWED_SAMPLE_RATES)}")
            return

        channel = str(start.get("channel") or "bridge")
        profile = PROFILES.get(channel, DEFAULT_PROFILE)
        try:
            caller = profile.identify(self.ctx, channel, start)
        except ValueError as e:
            await _close(websocket, str(e))
            return
        controls = VoiceChatControls(auto_answer=bool(start.get("auto_answer", True))) if profile.owner_controls else None

        session = CallSession(
            self.ctx.settings,
            self.ctx.knowledge.get(),
            caller,
            kind=profile.kind,
            live=self.ctx.live,
            notifier=self.ctx.notifier,
        )
        transport = FastAPIWebsocketTransport(
            websocket=websocket,
            params=FastAPIWebsocketParams(
                audio_in_enabled=True,
                audio_out_enabled=True,
                add_wav_header=False,
                serializer=BridgeFrameSerializer(sample_rate, controls=controls),
            ),
        )
        await run_call(
            transport,
            session,
            audio_in_sample_rate=PIPELINE_IN_RATE,
            audio_out_sample_rate=PIPELINE_OUT_RATE,
            controls=controls,
        )


async def _close(websocket: WebSocket, reason: str) -> None:
    try:
        await websocket.close(code=1008, reason=reason[:120])
    except RuntimeError:
        pass
