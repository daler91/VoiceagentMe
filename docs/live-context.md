# Live context: status, calendar, memory, and the code word

Your context document says who you are. These four say what's going on right now. They
follow the same privacy tiers as your notes, and none of them touches the cached persona
prompt: they go into each call's context or arrive as tool results, so caching keeps working.

## Status

What you're doing right now. Callers ask "what are you up to?" and "are you free?" more
than anything else.

```bash
voiceagentme status "Driving to Dallas, back tonight" --for 3h
voiceagentme status "In meetings all day" --tier public
voiceagentme status "At the hospital with Mom" --tier trusted --until 9pm
voiceagentme status                 # what each kind of caller hears
voiceagentme status --clear         # or --clear --tier trusted
```

Each tier has its own line, and a caller hears the most detailed one their tier allows. After
the three commands above, strangers hear "In meetings all day", your contacts hear "Driving
to Dallas", and family hears about the hospital. Without `--tier`, a line goes to
`status.default_tier` (contacts). A line with `--for` or `--until` expires on its own;
otherwise it stays until you change it.

**From Discord:** `/status set`, `/status show`, `/status clear`. The Discord bridge registers
the command in your server, and only you can use it: the agent checks the Discord user ID
against `owner.discord_ids` in `config/contacts.yaml`. See [discord.md](discord.md).

**From anything else** (a phone shortcut, home automation), call the owner API with your
`OWNER_TOKEN`:

```bash
curl -X POST https://your-host/owner/status \
  -H "Authorization: Bearer $OWNER_TOKEN" -H "Content-Type: application/json" \
  -d '{"text": "Driving, back by 7", "until": "7pm"}'
```

On an iPhone, a Shortcut with "Get Contents of URL" (method POST, the same header and JSON)
lets you set it by voice.

## Calendar

Connect your calendar through its private iCal link. That needs no login flow and works
with any calendar app that publishes one.

1. Get the link:
   - **Google Calendar:** Settings → your calendar → Integrate calendar → "Secret address in iCal format".
   - **Outlook:** Settings → Calendar → Shared calendars → Publish a calendar → ICS link.
2. Put it in `.env` as `CALENDAR_ICS_URL`. Comma-separate several calendars (work and
   personal). Treat it like a password: anyone with the link can read the calendar. It's
   never written to the logs.
3. Check what callers will see: `voiceagentme calendar`.

What each tier gets, by default (change it under `calendar.detail` in `config/agent.yaml`):

| Caller | Detail | The agent sees |
|---|---|---|
| public | `none` | "Your schedule isn't something you share with this caller." |
| contacts | `free_busy` | "busy 2:00 PM to 3:00 PM, 4:00 PM to 4:50 PM" |
| trusted | `titles` | "2:00 PM to 3:00 PM Design review; 4:00 PM to 4:50 PM busy" |

- Events marked **private** in your calendar show as just "busy", even at `titles`.
- Events marked **free** (all-day reminders, birthdays) don't count as busy time.
- Cancelled events are skipped. Recurring events, skipped occurrences, and all-day events
  are handled.
- Today and tomorrow go into every call (`calendar.context_days`). For other dates the
  agent uses its `check_calendar` tool, up to `calendar.lookahead_days` ahead.
- The agent can say when you look free, but it doesn't book anything: it says you'll
  confirm, and takes a message.
- The server refreshes the calendar in the background every `calendar.refresh_minutes` and
  keeps the last good copy on disk, so a slow or unreachable calendar never delays a call.

## Memory across calls

Every call is kept in the call log, with its summary and any messages. The next time that
person calls, the agent is told about their last few calls (`memory.max_calls` within
`memory.days`) and any messages you haven't dealt with yet. It can say "I got your message
about Sunday, I haven't gotten to it yet" instead of starting from scratch.

- **Contacts have one history across channels.** A phone call and a Discord call from your
  mom are the same thread.
- **History needs a verified caller.** It's shown only when the caller's identity is verified:
  Discord, carrier-verified caller ID, or the code word. Otherwise a spoofed number could hear
  someone else's past calls. `memory.require_verified: false` turns this off.
- **Marking messages done:**
  ```bash
  voiceagentme messages               # open messages, with IDs
  voiceagentme messages --done a1b2c3
  voiceagentme messages --done all
  ```
  Or `POST /owner/messages/done` with `{"ids": [...]}` or `{"all": true}`.
- **Voicemail is a message too.** When a phone call falls back to voicemail (see
  [reliability.md](reliability.md)), it's listed here with a link to the recording, and the
  agent knows that person left one. The link is for you; the agent never sees it.
- **Your list has every real message.** That includes ones from a withheld number and ones
  taken in a group voice chat, where there's nobody to file a history under.
- Unknown callers become part of what the agent remembers only if they leave a message, so
  spam doesn't pile up there. Their calls are still in `voiceagentme calls`.
- Test calls (the browser page, `voiceagentme chat --as ...`) aren't remembered, and
  messages left in them stay out of your list. `voiceagentme chat --caller Elena --record`
  is treated as real, which is handy for trying it out.
- `memory.enabled: false` stops the agent being told about past calls. Calls are still
  logged and your messages list still works.

## Your calls

```bash
voiceagentme calls                      # recent calls, newest first
voiceagentme calls --search plumber     # where this was said, summarized, or left as a message
voiceagentme calls --show 9f2c41        # one call in full; the start of its ID is enough
voiceagentme calls --delete 9f2c41      # remove it for good
```

Each call is also written as a Markdown page under `data/calls/`, which is handy for
reading or syncing somewhere. The page is a copy. To really remove a call, use `--delete`:
it takes the entry, what was said, its messages and the page together, and the agent stops
bringing that call up.

## The code word

Calls forwarded from your cell usually lose caller-ID verification, so by default family
gets only contacts-level answers over the phone (caller ID can be faked, so an unverified
number is treated with suspicion). A code word fixes that without trusting caller ID.

**Setup:** put a code word in `.env` as `CODE_WORD`, and tell your family. Use a few words
rather than digits; speech recognition handles words more reliably ("blue pineapple").

**How it works:**

- A caller can ask to be verified when their number matches a contact but isn't verified,
  or when they say they're family calling from an unknown number. The agent then asks for
  the code word.
- The agent passes what they said to its `verify_code_word` tool, and the server compares
  it, ignoring case and punctuation. The code word is never in the AI's prompt, so the AI
  can't reveal it, however it's asked.
- On a match, the caller gets their full access for the rest of the call. The agent
  receives the notes, status, schedule, and call history they're now allowed, plus their
  per-person instructions and transfer permission. From an unknown number, the name they
  give decides who they are: it has to be a contact with more access, or you.
- After two wrong tries (`code_word.max_attempts`), the agent stops asking. You get a push
  notification whenever someone gets it wrong.
- The code word is replaced with "[code word]" in transcripts, call records, summaries,
  and memory.

**Limits:** it's one shared word, so anyone who knows it can claim to be any of your trusted
contacts. Change it if it gets out. Until a capped caller is verified, they also don't get
their per-person instructions from `contacts.yaml` or transfers, because those could reveal
something private to a spoofer.

## Where it lives

| Piece | Code | Data |
|---|---|---|
| Status | `agent/live/status.py` | the database, `data/voiceagentme.db` |
| Calendar | `agent/live/calendar.py` | `.cache/calendar/` (last good copy) |
| Calls and messages | `agent/after/records.py` | the database, plus a Markdown copy in `data/calls/` |
| Memory | `agent/live/memory.py` | nothing of its own: it reads the call log |
| Code word | `agent/tools/code_word.py`, `agent/live/code_word.py` | `CODE_WORD` in `.env` |
| Owner API | `channels/owner.py` | |

Everything in the database goes through one module, `storage.py`. To back up your status,
history and messages, copy `data/`.
