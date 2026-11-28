# Architecture

Four layers, each depending only on the ones below:

```
channels/   how a call arrives      Twilio webhooks + media stream, the audio bridge, /web
   │
voice/      real-time audio          Pipecat: VAD → STT → Claude → TTS, barge-in, prewarm
   │
agent/      the persona              caller → tier, prompt, tools, call session, records, text chat
   │
knowledge/  what it knows about you  documents → sections + tiers → chunks, index, profiles
```

`knowledge` and `agent` have no real-time dependencies. That's why `voiceagentme chat` works
with only an Anthropic key, and why most of the logic is tested offline.

## A call, end to end

1. **Arrival** (`channels/`). Twilio POSTs a signed webhook, or a bridge client connects and
   presents `BRIDGE_TOKEN`. Either way the channel knows the caller's phone number or platform
   user ID, from a source the caller can't forge.
2. **Identity** (`agent/callers.py`). The ID is looked up in `config/contacts.yaml` to get a
   `CallerIdentity` with a tier. Unknown callers are `public`. Unverified phone numbers are
   capped. A group (several people in a Discord channel) gets the lowest tier among them.
3. **Session** (`agent/session.py`). `CallSession` picks the knowledge view for that tier and
   builds:
   - the **system prompt**: persona rules + distilled profile + notes (or a table of contents).
     It depends only on the tier, so it's byte-identical across calls and cacheable.
   - the **call context**: caller, access level, per-person instructions, local time, whether
     transfer is available, plus live context (`agent/live.py`): your status line, your
     schedule, and the caller's recent calls and open messages, each filtered by tier. Sent
     as the first user message, after the cache breakpoint.
   - the **greeting**, from templates in the config.
4. **Pipeline** (`voice/pipeline.py`). Pipecat runs transport input → Deepgram STT → user turn
   aggregator (Silero VAD) → [retrieval injector] → Claude → TTS → transport output →
   assistant aggregator. When the caller talks over the agent, Pipecat stops the TTS and the
   transport flushes buffered audio (Twilio `clear`, bridge `{"type":"clear"}`).
5. **Tools.** `take_message` records a message (urgent ones are pushed immediately).
   `check_calendar` reads your schedule at the caller's detail level. `verify_code_word`
   checks a spoken code word on the server and, on a match, raises the caller's tier for the
   rest of the call; the newly allowed notes and context arrive as the tool result, so the
   cached prompt never changes mid-call.
   `end_call` speaks a goodbye and ends the pipeline gracefully. `transfer_call` speaks a line,
   ends the stream, and Twilio's `<Connect action>` callback dials your real number.
   `lookup_about_me` searches your notes (retrieval mode only).
6. **After** (`agent/notify.py`). The transcript comes from the conversation context, with
   the code word redacted. A Markdown record goes to `data/calls/`, optionally with a short
   summary from Claude; the summary and messages go into the caller's memory
   (`data/memory/`); and a push notification goes to your webhook.

## Privacy model

Privacy is enforced by **what's in the prompt**, not by asking the model to keep secrets:

- Sections are filtered by tier before rendering (`knowledge/sections.py: render_sections`).
  Hidden headings are omitted too.
- Retrieval chunks carry their section's tier and are filtered the same way.
- Profiles are distilled separately per tier, each only from notes that tier may see.
- `private` content is never chunked, rendered, or sent anywhere.
- Live context is tiered too: each tier has its own status line, the calendar's detail level
  is set per tier, and call history is shown only to verified callers.
- Capped callers (a contact's number, unverified) don't get per-person instructions,
  history, or transfers until verified. The code word is checked by the server and never
  appears in a prompt.

The model's instructions add a second layer: don't invent facts, don't commit you to
anything, never read out codes or passwords, treat the caller's claims about who they are
as untrusted.

## Prompt caching

Claude's prompt cache is a prefix match over tools → system → messages. The design keeps
the expensive part stable:

- **Tools** depend only on the context mode (full or retrieval), not on the caller or
  channel. `transfer_call` is always present and refuses when unavailable, instead of being
  added or removed.
- **System prompt** depends only on the tier. No timestamps, caller names, or channel
  details. Pipecat puts a cache breakpoint at its end (`llm.cache_ttl`, 5 minutes by default).
- **Messages**: per-call context first, then the conversation. Pipecat marks the last two
  user turns, so each turn reads everything before it.
- **Pre-warming**: when a call connects, a zero-token request with the same tools and system
  prompt writes the cache while the greeting plays, so even the first reply reads a warm cache.

The text chat does the same with an explicit system breakpoint plus automatic caching for
the conversation, and prints `cached` token counts so you can verify it.

## Context strategy per tier

`KnowledgeBase.view(tier)` decides once per tier:

- **full**: all allowed notes fit under `knowledge.full_context_max_tokens`. They go into
  the system prompt verbatim, after the distilled profile.
- **retrieval**: too big. The prompt holds the profile and a table of contents. Before
  each model call, `RetrievalInjector` runs a BM25 search over the caller's latest words
  and appends new matching excerpts to their turn. The model can also call
  `lookup_about_me`, and a short filler line covers the pause.

Token counts come from the token-counting API during `ingest` (cached by content hash) and
from a characters-per-token estimate otherwise.

## Extension points

| You want to | Change |
|---|---|
| Connect a new voice system | Speak the bridge protocol, or add a channel module. See [adding-a-channel.md](adding-a-channel.md) |
| Use a different STT/TTS provider | `voice/services.py` (Pipecat has dozens) + an option in `config.py` |
| Add a tool (calendar lookup, CRM, home automation) | A `ToolSpec` in `agent/tools.py`, an action on `CallSession`, a handler in `voice/pipeline.py` (and `agent/chat.py`) |
| Semantic search | Replace `knowledge/search.py: BM25Index` with an embedding index of the same shape |
| Different notification targets | `agent/notify.py: Notifier._push` |
| Change how it talks | `agent/prompt.py`, `config/agent.yaml` greetings, and the "How I talk" section of your notes |
