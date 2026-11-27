# VoiceagentMe

A voice agent that answers your phone calls, Discord calls, and any other voice system you
connect it to. It answers as you, using a context document you write about yourself.

```
  phone (Twilio) ──────────────┐
  Discord voice channel ─ bridge ┼─▶  speech-to-text ─▶ Claude ─▶ your voice (TTS)
  browser / anything else ─ bridge ┘         ▲
                                             │ persona prompt, cached
                              ┌──────────────┴──────────────┐
                              │ who's calling? → privacy tier │
                              │ your notes, filtered to tier  │
                              │ distilled profile of you      │
                              └───────────────────────────────┘
```

**What it does**

- **Knows you from a big document.** Write as much about yourself as you like: work, people,
  routines, opinions, how you talk, how you want calls handled. If it fits in the prompt
  (default: up to 60K tokens per caller), all of it goes in and is prompt-cached. If it's
  bigger, the agent gets a distilled profile of you, relevant excerpts on every turn, and a
  search tool.
- **Shares the right amount with each caller.** Every section of your notes has a tier
  (`public`, `contacts`, `trusted`, `private`). Every caller gets a tier from your contact list.
  The prompt for a call only contains what that caller may hear, so a stranger's call can't
  surface your family's details, however they ask.
- **Speaks as you, honestly.** First person, your style, optionally your cloned voice. It
  never claims to be human: if someone sincerely asks, it says it's an AI version of you.
- **Handles calls.** Takes messages (urgent ones are pushed to you during the call),
  politely ends spam calls, and transfers genuinely urgent calls from people you allow.
  Every call gets a Markdown record with a transcript and summary.
- **Connects to anything.** Phone calls come in through Twilio. Everything else (Discord,
  the browser test page, your next integration) speaks one small websocket protocol.

## Quick start: talk to yourself in the terminal

Get the persona right before touching phones. This needs only an Anthropic API key.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e .                  # core only: knowledge engine + text chat
cp .env.example .env              # add ANTHROPIC_API_KEY
cp me/about-me.example.md me/about-me.md   # then rewrite it about yourself
```

Set your name in `config/agent.yaml`, then:

```bash
voiceagentme inspect              # how your notes split into tiers, token counts
voiceagentme ingest               # exact token counts + distilled profile per tier
voiceagentme chat --as public     # what a stranger hears
voiceagentme chat --as trusted    # what family hears
```

`chat` prints token usage after each reply, so you can see the prompt cache working
(`cached` should cover your whole persona prompt from the second turn on).

## Real calls

Install the voice extras and add the speech keys:

```bash
pip install -e '.[voice]'         # Pipecat, Silero VAD, Deepgram, Cartesia/ElevenLabs, FastAPI
# .env: DEEPGRAM_API_KEY, CARTESIA_API_KEY (or ELEVENLABS_API_KEY), BRIDGE_TOKEN
voiceagentme serve
```

1. **Browser first.** Open `http://localhost:8000/web`, paste your `BRIDGE_TOKEN`, pick a
   tier, and talk. Use headphones.
2. **Phone.** Point a Twilio number at the server and, optionally, forward unanswered calls
   from your cell to it. See [docs/phone.md](docs/phone.md).
3. **Discord.** Run the small Node bridge; it joins your "call me" voice channel whenever
   someone's in it. See [docs/discord.md](docs/discord.md).
4. **Anything else.** See [docs/adding-a-channel.md](docs/adding-a-channel.md).

To sound like you, clone your voice in Cartesia or ElevenLabs and put the voice ID in
`config/agent.yaml` under `voice.tts.voice_id`.

## Writing your context document

Everything goes in `me/` (Markdown, text, PDF, or Word). Mark sections with a tier:

```markdown
# About me
<!-- tier: public -->
I'm Alex, a product designer in Austin.

# Family
<!-- tier: trusted -->
My partner is Sam...

# Health
<!-- tier: private -->
Never used on calls.
```

Unmarked content gets `knowledge.default_tier` (`contacts`), so unknown callers hear only
what you explicitly mark public. The full guide is in [me/README.md](me/README.md), and
[me/about-me.example.md](me/about-me.example.md) shows every feature.

People go in `config/contacts.yaml` (start from `config/contacts.example.yaml`): their
numbers and Discord IDs, a tier, per-person instructions, and whether they can be transferred.

## How the big document is handled

| Situation | What the agent gets | Cost and latency |
|---|---|---|
| The caller's tier fits under `full_context_max_tokens` | Distilled profile + all their allowed notes in the system prompt | Prompt is cached: after the first turn of a call, each turn reads it at a fraction of the price and much faster. Each call pre-warms the cache while the greeting plays. |
| Bigger than that | Profile + a table of contents; matching excerpts added to each caller turn; a `lookup_about_me` search tool | Smaller prompt per turn; an occasional lookup adds one model round trip, covered by a short filler line ("One sec."). |

The profile is distilled once per tier during `voiceagentme ingest` (with Claude Opus 5.5 at
high effort) and cached by content hash, so it's only rebuilt when your notes change.

Rough Claude cost at the time of writing, for a 30K-token persona prompt on Claude Opus 5.5:
the first request of a call writes the cache (about $0.15), and each later turn reads it
(about $0.006 per turn) plus the conversation and the reply. Smaller models cost much less:
set `llm.model` to `claude-sonnet-5-5` or `claude-haiku-5-5`, which also answer faster.

## Project layout

```
config/agent.yaml           behavior: model, voice, tiers, greetings, phone, notifications
config/contacts.yaml        your people (gitignored; start from contacts.example.yaml)
me/                         your context documents (gitignored except README + example)
src/voiceagentme/
  knowledge/                load docs, split sections, tiers, chunk, BM25 search, distill, cache
  agent/                    callers & tiers, persona prompt, tools, call session, records, text chat
  voice/                    Pipecat pipeline: VAD → STT → Claude → TTS, barge-in, prewarm
  channels/                 FastAPI server: Twilio webhooks + media stream, audio bridge, /web page
  cli.py                    voiceagentme ingest | inspect | chat | serve
bridges/discord/            Node sidecar: Discord voice channel ⇄ audio bridge
docs/                       architecture, phone, Discord, adding a channel
tests/                      offline tests (no API keys needed)
```

The layers only depend downward: `channels → voice → agent → knowledge`. You can use
`knowledge` and `agent` without any real-time dependencies (that's what `chat` does).
More in [docs/architecture.md](docs/architecture.md).

## Good to know

- **Caller ID can be spoofed.** Phone callers whose number isn't carrier-verified
  (STIR/SHAKEN "A") are capped at `phone.unverified_caller_max_tier` (default `contacts`).
  Forwarded calls often lose verification, so read [docs/phone.md](docs/phone.md) before
  relying on `trusted` over the phone. Discord identities are verified by Discord.
- **Rules about AI calls and call records vary by place.** Some places require telling people
  they're talking to an AI, and some require everyone's consent before a call is recorded,
  which a stored transcript may count as. The agent never denies being an AI, and
  `policy.disclosure: upfront` adds it to the greeting. Check what applies where you and
  your callers live.
- **Discord bots can't answer DM calls.** They join server voice channels, so the bridge
  watches one channel you choose.
- **Tests run offline:** `pip install -e '.[voice,dev]' && pytest`.
