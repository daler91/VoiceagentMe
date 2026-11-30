# Architecture

Four layers, each depending only on the ones below:

```
channels/   how a call arrives      Twilio webhooks + media stream, the audio bridge, /web
   │
voice/      real-time audio          Pipecat: VAD → STT → Claude → TTS, barge-in, prewarm
   │
agent/      the persona              caller → tier, conversation types, tools, session, call log, text chat
   │
knowledge/  what it knows about you  documents → sections + tiers → chunks, index, profiles

storage.py  what it has to remember  one SQLite database, used by agent/ and nothing above it
claude.py   how Claude is asked      what every request shares; used wherever Claude is called
```

Inside `agent/`, the two parts that aren't about a conversation in progress have their own
packages: `live/` (what's true right now: status, calendar, memory of past calls, the code
word) and `after/` (once it's over: the call log, the summary, your notification).

`knowledge` and `agent` have no real-time dependencies. That's why `voiceagentme chat` works
with only an Anthropic key, and why most of the logic is tested offline.

## Conversation types and tools

Two ideas in the agent layer carry most of the behavior. Both are built so that the app
grows by adding a file, not by editing several.

**A conversation type** (`agent/conversations/`) is what kind of exchange the agent is in.
There are two: a `call` (someone reached you, and everything they say is for the agent) and
a `voice_chat` (a group chat you've joined, where it only answers to your name). Each is one
object that bundles:

| It decides | Call | Voice chat |
|---|---|---|
| The persona prompt | answering your phone as you | your voice among friends; may reply `[quiet]` |
| The tools | messages, end call, transfer, calendar, code word, notes lookup | messages, calendar, notes lookup |
| The call context | caller, access level, transfer, code-word hint | "chosen by you" access level |
| The first words | a greeting | nothing, unless you set an announcement |
| How to listen | every utterance; "still there?" after silence; time limit | only when named, plus follow-ups |
| What's kept | record and transcript | nothing, unless a message was taken |

The rules that must hold everywhere (never claim to be human, never invent facts, don't
over-share, no commitments, no codes) are shared sentences in `agent/prompt.py: CORE_RULES`.
Each persona places them word for word, and a test checks that every type contains every one.

**A tool** (`agent/tools/`) is something the agent can do. Each is defined once: what the
model is told about it, and the function that carries it out. That function returns a
`ToolOutcome`: the result for the model, plus optionally a line to say, whether the
conversation is over, and slow follow-up work to run in the background.

Nothing else knows a tool by name. The text chat and the voice pipeline both call
`CallSession.run_tool` and act on the outcome, so a tool behaves the same in the terminal
as on a call, and a refusal, bad arguments, or a crash inside a tool all come back as an
error the model can recover from.

Adding either is covered in [extending.md](extending.md).

## A call, end to end

1. **Arrival** (`channels/`). Twilio POSTs a signed webhook, or a bridge client connects and
   presents its token (`channels/auth.py`): `BRIDGE_TOKEN` for a bridge that reports who is
   calling, `OWNER_TOKEN` for your own clients. Either way the channel knows the caller's
   phone number or platform user ID, from a source the caller can't forge.
2. **Identity** (`agent/callers.py`). The ID is looked up in `config/contacts.yaml` to get a
   `CallerIdentity` with a tier. Unknown callers are `public`. Unverified phone numbers are
   capped. A group (several people in a Discord channel) gets the lowest tier among them.
3. **Session** (`agent/session.py`). The channel says which conversation type this is.
   `CallSession` picks the knowledge view for the caller's tier and asks the type for:
   - the **tools** this setup offers, and the **system prompt**: persona rules + distilled
     profile + notes (or a table of contents). Both depend only on the type, the tier, and
     your setup, so they're byte-identical across calls and cacheable.
   - the **call context**: caller, access level, per-person instructions, local time, whether
     transfer is available, plus live context (`agent/live/`): your status line, your
     schedule, and the caller's recent calls and open messages, each filtered by tier. Sent
     as the first user message, after the cache breakpoint.
   - the **greeting**, from templates in the config.
4. **Pipeline** (`voice/pipeline.py`). Pipecat runs transport input → Deepgram STT → user turn
   aggregator (Silero VAD) → [retrieval injector] → Claude → TTS → transport output →
   assistant aggregator. When the caller talks over the agent, Pipecat stops the TTS and the
   transport flushes buffered audio (Twilio `clear`, bridge `{"type":"clear"}`).
   The conversation type's listening policy picks the turn-taking (`voice/turns.py`): a call
   treats every utterance as a turn; a group chat only wakes on your name, and adds its
   overheard log and quiet filter (`voice/groupchat.py`).
5. **Tools.** The model's tool calls go through `CallSession.run_tool`, and the pipeline acts
   on the outcome. `take_message` records a message (urgent ones are pushed immediately).
   `check_calendar` reads your schedule at the caller's detail level. `verify_code_word`
   checks a spoken code word on the server and, on a match, raises the caller's tier for the
   rest of the call; the newly allowed notes and context arrive as the tool result, so the
   cached prompt never changes mid-call.
   `end_call` speaks a goodbye and ends the pipeline gracefully. `transfer_call` speaks a line,
   ends the stream, and Twilio's `<Connect action>` callback dials your real number.
   `lookup_about_me` searches your notes (retrieval mode only).
6. **After** (`agent/after/`). The transcript comes from the
   conversation context, with the code word redacted. The call goes into the call log,
   optionally with a short summary from Claude: one entry in the database, and a Markdown
   copy in `data/calls/` for reading. A push notification goes to your webhook.

## What it remembers

Everything the app has to keep lives in one SQLite file, behind one module (`storage.py`):
your status lines, every call with what was said, and the messages people left. The
server and the command line use it at the same time.

- **One record, several readers.** A call is saved once. Your messages list, what the agent
  is told about a caller's earlier calls (`agent/live/memory.py`), `voiceagentme calls --search`,
  and anything added later (a dashboard, retention rules) are queries over the same rows.
- **Only `storage.py` knows SQL.** The rest of the app passes plain `Call`, `Message` and
  `StatusRow` objects, so the layout can change in one place. Changes are numbered steps
  (`MIGRATIONS`) that each database applies once, the next time it's opened.
- **Not everything is in it.** Caches that can be rebuilt (distilled profiles, token
  counts, the calendar copy) stay in `.cache/`, so wiping one never costs the other. The
  Markdown pages in `data/calls/` are a copy for reading, written from the same record.
- **Calls don't depend on it.** If the database can't be read, a call goes ahead without
  your status line and the caller's history; if it can't be written, the Markdown page is
  still written and you're told.

Calls in progress are not in the database: they're in the server's memory, which is why
this runs as one process (see [reliability.md](reliability.md)).

## When something fails

The same layering decides who does what when a provider goes down ([reliability.md](reliability.md)
is the guide for running it):

- **The conversation type says what trouble means** (`Conversation.trouble()`, plain data).
  A call gives up after two failures in a row; a voice chat carries on and tells its owner.
- **The voice layer notices** (`voice/health.py`). `CallHealth` is a Pipecat observer, so a
  stuck stage can't block it. It tracks hearing, thinking, and speaking separately, from
  the services' own error reports and from watching for an answer that never comes, and
  applies the type's policy. `run_call` never raises: a conversation that can't go on ends
  with `session.failure` set to the reason in plain words.
- **The channel decides what the caller gets instead.** The phone channel answers Twilio's
  "the stream ended, now what?" with voicemail, which Twilio records without any help from
  the server's providers. The bridge sends its client an `error` message.
- **The agent layer tells you** (`agent/after/notify.py`): the reason is in the call record and
  the notification, and repeats of one problem are held back so an outage is one message.

Before any of that, `checks.py` refuses to start a server that couldn't hold a call at all.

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
- Access is split by what a client is for. `OWNER_TOKEN` covers what only you should do:
  set your status, read your messages, choose what a conversation may hear, speak typed
  lines. `BRIDGE_TOKEN` only lets a bridge bring a call in and say who's on it. Neither
  works in place of the other. A bridge's token is still worth protecting, since saying
  who's calling is what decides the tier.

The model's instructions add a second layer: don't invent facts, don't commit you to
anything, never read out codes or passwords, treat the caller's claims about who they are
as untrusted.

## Prompt caching

Claude's prompt cache is a prefix match over tools → system → messages. The design keeps
the expensive part stable:

- **Tools** depend only on the conversation type and your setup (notes size, calendar,
  code word), not on the caller or channel. `transfer_call` is always present on calls and
  refuses when unavailable, instead of being added or removed.
- **System prompt** depends only on the conversation type and the tier. No timestamps, caller names, or channel
  details. Pipecat puts a cache breakpoint at its end (`llm.cache_ttl`, 5 minutes by default).
- **Messages**: per-call context first, then the conversation. Pipecat marks the last two
  user turns, so each turn reads everything before it.
- **Pre-warming**: when a call connects, a zero-token request with the same tools and system
  prompt writes the cache while the greeting plays, so even the first reply reads a warm cache.

The text chat does the same with an explicit system breakpoint plus automatic caching for
the conversation, and prints `cached` token counts so you can verify it.

Four places call Claude: live calls, the text chat, the after-call summary, and profile
distilling. What they have to agree on (how the client is made, how long a live request
may take, how refusal fallbacks are asked for, how the cache is marked) is in `claude.py`,
once. The live-call route adds the fallback through a Pipecat method that isn't part of
its public interface; `tests/test_claude.py` runs that route against Pipecat itself, so an
upgrade that changes it fails a test instead of a call.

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
| Add a tool (send a text, look something up, home automation) | One `Tool` in `agent/tools/`, listed in the conversation types that offer it. See [extending.md](extending.md) |
| Add a kind of conversation (voicemail box, outbound call, meeting) | One `Conversation` subclass in `agent/conversations/`. See [extending.md](extending.md) |
| Change how turns are taken | A strategy in `voice/turns.py`, selected from the type's `Listening` policy |
| Semantic search | Replace `knowledge/search.py: BM25Index` with an embedding index of the same shape |
| Change how Claude is called everywhere (a timeout, a beta, a fallback) | `claude.py` |
| Different notification targets | `agent/after/notify.py: Notifier._push` |
| Do something with past calls (a dashboard, an export, retention rules) | A query in `storage.py`, offered through `agent/after/records.py: CallLog` |
| Change what a failing call does | The type's `trouble()`, the wording under `trouble:` and `phone.voicemail:` in `config/agent.yaml`, or what your channel does with `session.failure` |
| Change how it talks | The persona in `agent/conversations/call.py` or `voice_chat.py`, the shared rules in `agent/prompt.py`, `config/agent.yaml` greetings, and the "How I talk" section of your notes |
