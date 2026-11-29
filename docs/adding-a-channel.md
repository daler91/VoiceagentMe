# Adding a voice channel

There are two ways to connect a new voice system. Both end at the same pipeline, so the
persona, tiers, tools, and call records work unchanged.

| | Speak the bridge protocol | Write a channel module |
|---|---|---|
| Where the code lives | Outside the agent, in any language | `src/voiceagentme/channels/` |
| Good for | Platforms with their own SDK (Discord, games, a mobile app, a SIP gateway) | Providers Pipecat already supports (Telnyx, Plivo, Exotel, Vonage, Daily, LiveKit, WebRTC) |
| Example | `bridges/discord/`, `channels/web/index.html` | `channels/twilio.py` |

Whichever you choose, **decide who the caller is from something they can't fake**: a
signed webhook, the platform's authenticated user ID, or a client you trust that holds
`BRIDGE_TOKEN`. Never trust identity the caller can type or say.

## Option A: the bridge protocol

One websocket per call, at `ws(s)://<agent>/bridge/ws`.

**1. Start** (client → server, first message, text):

```json
{
  "type": "start",
  "token": "<BRIDGE_TOKEN>",
  "channel": "myapp",
  "sample_rate": 16000,
  "caller": {"id": "user-123", "name": "Jane"}
}
```

- `channel`: a short name for the platform. It appears in call records, and the agent is
  told about it. `caller.id` is matched against that platform's IDs in contacts.yaml:
  `discord_ids` for `"discord"`, and `ids: {myapp: ["user-123"]}` for anything else.
- `sample_rate`: one of 8000, 16000, 24000, 44100, 48000. Audio both ways uses this rate.
- Instead of `caller`, send `"participants": [{"id": "...", "name": "..."}, ...]` for a group;
  everyone gets the lowest tier among them.
- Clients that need different handling have a row in `PROFILES` in `channels/bridge.py`:
  which conversation type they're in, how the caller is worked out, and whether the client
  is your own. Everything else is treated as a call from whoever the client names.
- `channel: "web"` is special: it's for testing, and takes `"test_tier": "public" | "contacts" | "trusted"`
  instead of a caller.
- `channel: "desktop"` is a group voice chat on your own account (`voiceagentme desktop`). It
  takes `"tier"` and `"auto_answer"`, wakes on your name, and accepts `{"type": "say",
  "text": ...}`, `{"type": "auto", "enabled": ...}` and `{"type": "interrupt"}`. It sends
  `{"type": "transcript", "role": "chat" | "you", "text": ...}` lines back.

A missing or wrong token, or a bad sample rate, closes the socket with code 1008 and a reason.

**2. Audio**, both ways, binary messages: raw PCM, 16-bit signed little-endian, mono.
Send the caller's audio continuously in small frames (20 ms is typical), **including
silence**: voice activity detection needs to hear the pauses to know when the caller is done.
The agent's audio arrives paced at real time.

**3. Control** (server → client, text):

| Message | Meaning | What the client does |
|---|---|---|
| `{"type": "clear"}` | The caller started talking over the agent | Drop all agent audio that hasn't played yet |
| `{"type": "end"}` | The agent hung up | Finish playing what's buffered; the socket closes next |

**4. Ending.** Either side closes the websocket. Close it when the caller hangs up.

A minimal client in Python:

```python
import asyncio, json, websockets

async def call(pcm_frames):              # async iterator of 20 ms, 16 kHz mono PCM chunks
    async with websockets.connect("ws://localhost:8000/bridge/ws") as ws:
        await ws.send(json.dumps({"type": "start", "token": "...", "channel": "myapp",
                                  "sample_rate": 16000, "caller": {"id": "42", "name": "Jane"}}))
        async def upload():
            async for frame in pcm_frames:
                await ws.send(frame)
        uploader = asyncio.create_task(upload())
        async for message in ws:
            if isinstance(message, bytes):
                play(message)            # your audio output
            elif json.loads(message)["type"] == "clear":
                stop_playback()
        uploader.cancel()
```

## Option B: a channel module

For a provider Pipecat already supports, build its transport and hand it to `run_call`.
`channels/twilio.py` is the full example. The core of it:

```python
from pipecat.transports.websocket.fastapi import FastAPIWebsocketParams, FastAPIWebsocketTransport
from pipecat.serializers.telnyx import TelnyxFrameSerializer

from ..agent.session import CallSession
from ..voice.pipeline import run_call

async def media_stream(self, websocket):
    await websocket.accept()
    # 1. Work out who is calling from an authenticated source (signed webhook, token).
    caller = self.ctx.contacts().identify_phone(verified_from_number, stir_verstat=...)
    # 2. One session per call. `kind` says what sort of conversation this is; a call is the default.
    session = CallSession(self.ctx.settings, self.ctx.knowledge.get(), caller,
                          live=self.ctx.live, notifier=self.ctx.notifier)
    # 3. The provider's transport.
    transport = FastAPIWebsocketTransport(
        websocket=websocket,
        params=FastAPIWebsocketParams(
            audio_in_enabled=True, audio_out_enabled=True, add_wav_header=False,
            serializer=TelnyxFrameSerializer(stream_id=..., call_control_id=...,
                                             outbound_encoding="PCMU", inbound_encoding="PCMU"),
        ),
    )
    # 4. Same pipeline as every other channel.
    await run_call(transport, session, audio_in_sample_rate=8000, audio_out_sample_rate=8000)
```

Then register the router in `channels/server.py`. Pipecat's serializers and transports are
listed in its docs: https://docs.pipecat.ai

If the channel has a meaningful label, add it to `CHANNEL_LABEL` in `agent/prompt.py` so the
agent knows how it's being reached ("Discord voice channel", "phone call", ...).

A channel only delivers audio and says who's on the line. What the agent says and does there
is the conversation type's job: pass `kind=` to `CallSession` for anything other than a
plain call, and see [extending.md](extending.md) to add a type or a tool.
