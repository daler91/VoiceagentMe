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

The bridge client vouches for who the caller is, which is why every connection has to
present BRIDGE_TOKEN.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import os

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from loguru import logger
from pipecat.frames.frames import (
    AudioRawFrame,
    CancelFrame,
    EndFrame,
    Frame,
    InputAudioRawFrame,
    InterruptionFrame,
)
from pipecat.serializers.base_serializer import FrameSerializer
from pipecat.transports.websocket.fastapi import (
    FastAPIWebsocketParams,
    FastAPIWebsocketTransport,
)

from ..agent.callers import CallerIdentity, simulated_caller
from ..agent.session import CallSession
from ..knowledge.tiers import CALLER_TIERS, Tier
from ..voice.pipeline import run_call
from .context import AppContext

ALLOWED_SAMPLE_RATES = {8000, 16000, 24000, 44100, 48000}
# Pipeline rates: 16 kHz is plenty for VAD and speech recognition; 24 kHz is a native
# rate for the TTS providers. The serializer converts to and from the wire rate.
PIPELINE_IN_RATE = 16000
PIPELINE_OUT_RATE = 24000


class BridgeFrameSerializer(FrameSerializer):
    def __init__(self, wire_sample_rate: int):
        super().__init__(
            FrameSerializer.InputParams(
                audio_in_sample_rate=wire_sample_rate,
                audio_out_sample_rate=wire_sample_rate,
            )
        )

    async def serialize(self, frame: Frame) -> str | bytes | None:
        if isinstance(frame, InterruptionFrame):
            await self._reset_audio_out()
            return json.dumps({"type": "clear"})
        if isinstance(frame, AudioRawFrame):
            return await self._resample_audio_out(frame) or None
        if isinstance(frame, (EndFrame, CancelFrame)):
            return json.dumps({"type": "end"})
        return None

    async def deserialize(self, data: str | bytes) -> Frame | None:
        if isinstance(data, (bytes, bytearray)):
            pcm = bytes(data[: len(data) - (len(data) % 2)])  # whole 16-bit samples only
            audio = await self._resample_audio_in(pcm)
            if not audio:
                return None
            return InputAudioRawFrame(audio=audio, num_channels=1, sample_rate=self._sample_rate)
        return None  # no client control messages after "start" yet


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
        try:
            caller = self._identify(channel, start)
        except ValueError as e:
            await _close(websocket, str(e))
            return
        session = CallSession(self.ctx.settings, self.ctx.knowledge.get(), caller, transfer_available=False)
        transport = FastAPIWebsocketTransport(
            websocket=websocket,
            params=FastAPIWebsocketParams(
                audio_in_enabled=True,
                audio_out_enabled=True,
                add_wav_header=False,
                serializer=BridgeFrameSerializer(sample_rate),
            ),
        )
        await run_call(
            transport,
            session,
            self.ctx.settings,
            self.ctx.notifier,
            audio_in_sample_rate=PIPELINE_IN_RATE,
            audio_out_sample_rate=PIPELINE_OUT_RATE,
        )

    def _identify(self, channel: str, start: dict) -> CallerIdentity:
        owner = self.ctx.settings.owner.first_name
        if channel == "web":
            # The browser page is for you, testing what different callers would hear.
            tier = Tier.parse(str(start.get("test_tier") or "public"))
            if tier not in CALLER_TIERS:
                raise ValueError("test_tier must be public, contacts, or trusted")
            return simulated_caller(tier, channel="web")
        contacts = self.ctx.contacts()
        if participants := start.get("participants"):
            members = [(str(p.get("id", "")), p.get("name")) for p in participants if isinstance(p, dict)]
            return contacts.identify_group(channel, members, owner_name=owner)
        caller = start.get("caller") or {}
        return contacts.identify_platform(channel, caller.get("id"), caller.get("name"), owner_name=owner)


async def _close(websocket: WebSocket, reason: str) -> None:
    try:
        await websocket.close(code=1008, reason=reason[:120])
    except RuntimeError:
        pass
