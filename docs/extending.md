# Extending: tools and conversation types

The two things you're most likely to add are something new the agent can **do** (a tool)
and a new **kind of conversation** for it to be in. Each is one new file plus a line or two
to switch it on. The text chat and the voice pipeline pick both up without changes.

`tests/test_extending.py` does exactly what's described here, from outside the library, and
runs the result through the chat, the voice handler, and a whole call. Use it as a template.

## Add a tool

**1. Write it** in its own file, for example `src/voiceagentme/agent/tools/weather.py`:

```python
from .base import Tool, ToolError


async def _check_weather(session, args):
    if session.caller.tier.value == "public":
        raise ToolError("That's not something to look up for someone you don't know.")
    forecast = await fetch_forecast(args["city"])   # your own code
    return f"{forecast.summary} and {forecast.temperature} in {args['city']}."


CHECK_WEATHER = Tool(
    name="check_weather",
    description="Look up today's weather in a city. Use it when the caller asks about the weather.",
    properties={"city": {"type": "string", "description": "The city to check."}},
    required=("city",),
    run=_check_weather,
    filler=True,   # on a call, say "One sec." while it runs
)
```

**2. Export it** in `agent/tools/__init__.py`:

```python
from .weather import CHECK_WEATHER
```

**3. List it** in each conversation type that should offer it, for example in
`agent/conversations/call.py`:

```python
tools = (TAKE_MESSAGE, END_CALL, TRANSFER_CALL, CHECK_CALENDAR, VERIFY_CODE_WORD, CHECK_WEATHER)
```

That's all. Try it with `voiceagentme chat`; it behaves the same on a live call.

### What a tool is made of

| Field | What it's for |
|---|---|
| `name`, `description`, `properties`, `required` | What the model is told. The description is how it knows when to use the tool, so say that plainly. |
| `run(session, args)` | Does the work. A plain or an `async` function. `args` are already checked against `properties`. |
| `enabled(session)` | Whether your setup offers the tool at all (a key is set, a feature is connected). Default: always. |
| `guidance` | An optional instruction added to the persona while the tool is on. |
| `filler` | On a call, say a short filler line while it runs. For anything that takes a moment. |
| `secret_args` | Argument names never echoed to the terminal or logs. |

### What `run` returns

Return the result text for the model, or a `ToolOutcome` when the tool needs more than that:

| `ToolOutcome` field | Effect |
|---|---|
| `result` | Goes back to the model, which then answers the caller. |
| `say` | A line spoken to the caller right away, word for word. |
| `ends_conversation` | After `say`, the conversation is over: the call hangs up (or is handed off). |
| `background` | A function run on its own thread afterwards, for slow work that shouldn't hold up the reply. |

To refuse or report a failure, raise `ToolError("...")`. The message goes to the model, which
tells the caller in its own words. Anything else that goes wrong inside a tool is caught, logged,
and reported to the model as an internal error, so a bug in a tool can't leave a caller in silence.

### Rules worth keeping

- **`enabled` looks at your setup, never at the caller.** The tool list is part of the cached
  prompt, which everyone on a tier shares. To treat callers differently, decide inside `run`
  (check `session.caller.tier`, `session.caller.allow_transfer`, and so on) and refuse with
  `ToolError`. `transfer_call` works this way.
- **Privacy is your tool's job too.** Notes are filtered by tier before the model sees them, but
  a tool that fetches something new has to do its own filtering by `session.caller.tier`.
- **Don't block.** On a call, a slow `run` is silence. Use `async` for network calls, set
  `filler=True`, and put anything that can wait in `background`.
- **State lives on the session.** `session.messages`, `session.outcome`, `session.transfer_to`,
  and whatever else a channel needs to act on afterwards.

## Add a conversation type

A conversation type bundles the prompt, the tools, and the manners for one kind of exchange.
The two built in are `call` and `voice_chat`.

**1. Write it** in its own file, for example `src/voiceagentme/agent/conversations/voicemail.py`:

```python
from ..tools import END_CALL, TAKE_MESSAGE
from .base import Conversation, Listening


class Voicemail(Conversation):
    name = "voicemail"
    persona = """\
You are {name}'s voicemail. {never_human} {plain_speech}

# What you know
{already_filtered}
- {no_inventing} say you'll pass the question on.
- {stay_in_bounds}

# Limits
{no_commitments} {no_codes}

# What to do
- Take a message with take_message, then finish with end_call.{tool_notes}

{knowledge}"""
    tools = (TAKE_MESSAGE, END_CALL)
    bounds = "this voicemail box"

    def greeting(self, settings, caller):
        return f"You've reached {settings.owner.first_name}'s voicemail."

    def listening(self, settings):
        return Listening(idle_seconds=5, max_minutes=2)
```

**2. Register it** in `agent/conversations/__init__.py`:

```python
from .voicemail import Voicemail

VOICEMAIL = Voicemail()
KINDS = {kind.name: kind for kind in (CALL, VOICE_CHAT, VOICEMAIL)}
```

**3. Send conversations to it.** Whatever creates the session passes `kind=`:

```python
session = CallSession(settings, kb, caller, kind=VOICEMAIL, live=live, notifier=notifier)
```

For clients of the audio bridge, that's one row in `PROFILES` in `channels/bridge.py`.

Then look at it and talk to it:

```bash
voiceagentme inspect --prompt public --kind voicemail
voiceagentme chat --kind voicemail --as public
```

### The persona's placeholders

| Placeholder | Filled with |
|---|---|
| `{name}`, `{first}` | Your full and first name. |
| `{never_human}`, `{plain_speech}`, `{already_filtered}`, `{no_inventing}`, `{stay_in_bounds}`, `{no_commitments}`, `{no_codes}` | The shared rules from `agent/prompt.py: CORE_RULES`. Include all of them; `tests/test_conversations.py` fails if a type leaves one out. `{no_inventing}` ends with a colon, for you to finish with what to do instead. |
| `{style}` | Your `speaking_style`, as a bullet. Place it at the end of a bullet list. |
| `{tool_notes}` | Instructions brought by enabled tools, as bullets. Place it at the end of a bullet list. |
| `{knowledge}` | The "About you" section: profile, and notes or their topics. |
| `{quiet}` | The type's `quiet_marker`, if it has one. |

Mention a tool in the persona only if the type always has it. The same test fails when a
prompt names a tool the conversation doesn't offer.

Searching your notes (`lookup_about_me`) isn't something a type lists. Every type gets it
automatically whenever your notes are too big for the prompt, because the `{knowledge}`
section is what tells the agent to use it.

### What a type can set or override

| Attribute or method | What it decides | Default |
|---|---|---|
| `tools` | Every tool it can offer, in a fixed order | none |
| `audience`, `bounds` | Wording inside the shared rules | "this caller", "the call context" |
| `prompt_extras(settings)` | Values for placeholders of its own | none |
| `context_lines(session)`, `access_line(caller)`, `context_source`, `who_label` | What the per-conversation context says | a caller, by tier |
| `greeting(settings, caller)` | Its first words; empty to wait | empty |
| `listening(settings)` | How turns are taken (below) | every utterance, no limits |
| `trouble(settings)` | What to do when a speech provider or Claude fails (below) | carry on, tell the client |
| `quiet_marker` | A reply that means "say nothing" | none |
| `keeps_transcript(settings)`, `always_recorded` | What's kept afterwards | everything |
| `identifies_caller`, `test_caller(settings, tier)` | Whether callers are known, and a stand-in for the terminal | known |

### How turns are taken

`listening()` returns plain data, and `voice/turns.py` turns it into pipeline pieces:

| `Listening` field | Meaning |
|---|---|
| `wake_names` | Only answer when one of these is said. Empty: everything said is for the agent. |
| `follow_up_seconds` | After being addressed, keep listening this long without the name. |
| `label_speakers` | Tell speakers apart in what it hears ("person 1: ..."). |
| `idle_seconds` | Ask "are you still there?" after this much silence, then hang up. 0: never. |
| `max_minutes` | End after this long. 0: no limit. |

If a new type needs a way of taking turns that these don't describe, add a class next to
`EveryUtterance` and `AddressedByName` in `voice/turns.py` and pick it in `turn_taking()`.

### When something breaks

`trouble()` returns plain data too, and `voice/health.py` acts on it when the agent can't
hear, think, or speak:

| `Trouble` field | Meaning |
|---|---|
| `answer_seconds` | No answer this long after the other side stops talking counts as a failure. 0: staying silent can be the answer. |
| `retry_line` | Said after one failure, to get them to repeat. Empty: say nothing. |
| `give_up_after` | End the conversation after this many failures in a row. 0: never; tell the client and carry on. |
| `goodbye` | Said before ending, if the voice still works and the channel has nowhere better to send the caller. |

The default suits a conversation whose client is your own, like the voice chat: nothing is
said, nothing ends, and the client is told. A type where someone is waiting for an answer
should give up, as `Call` does:

```python
from .base import Conversation, Listening, Trouble


class Voicemail(Conversation):
    ...

    def trouble(self, settings):
        return Trouble(answer_seconds=10, retry_line="Sorry, say that again?", give_up_after=2,
                       goodbye="Sorry, something's wrong on my end. Please call back later.")
```

What happens after it gives up belongs to the channel: the phone line offers voicemail,
and bridge clients get an `error` message. See [reliability.md](reliability.md).

## Connect a new voice system

See [adding-a-channel.md](adding-a-channel.md).
