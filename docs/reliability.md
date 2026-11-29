# When things break

The agent depends on things that can fail: a speech-to-text provider, a text-to-speech
provider, Claude, the server it runs on, and your own configuration. The goal of everything
on this page is that a caller never gets silence or a dropped call, and that you find out.

| What breaks | What the caller gets | How you find out |
|---|---|---|
| Claude errors, hangs, or rejects your key mid-call | "Sorry, I missed that. Could you say it again?" once; if it happens again, voicemail (phone) or a spoken apology (other channels) | Notification and call record, with the reason |
| Speech-to-text or text-to-speech stops working | The same, without the lines it can no longer say | Notification and call record |
| A key or setting is missing | The server refuses to start, with a list of what to fix. If it happens later, callers get voicemail | The startup message; `voiceagentme check` |
| The server restarts mid-call, or the audio stream can't reach it | Voicemail | Notification |
| An urgent call is transferred to you and you don't pick up | Voicemail | The voicemail notification |
| The server is down or unreachable | Voicemail, once you set up Twilio's fallback (below) | An uptime check on `/healthz` |
| You save a typo into your notes while the server runs | Nothing: calls keep using the last good copy | Notification and server log |
| The database can't be read or written (a full disk, a damaged file) | Nothing: the call is answered, without your status line or the caller's history | Notification; `voiceagentme check`. Each call's Markdown page is still written |

Set `notify.webhook_url` in `config/agent.yaml`. Without it, problems are only written to
the call records and the server log.

## During a call

A live call needs three services: one to hear, one to think, one to speak. The agent
watches all three (`voice/health.py`):

- **Hearing.** Speech-to-text reports an error.
- **Thinking.** Claude reports an error, the request times out, or no answer has started
  within `trouble.answer_timeout_seconds` (10 by default) of the caller finishing.
- **Speaking.** Text-to-speech reports an error, or text was sent to it and no sound came
  out within a few seconds.

One failure is forgiven. The agent says `trouble.say_again` ("Sorry, I missed that. Could
you say it again?"), which gets the caller to repeat themselves and shows whether the voice
still works. A hearing failure is forgiven silently, since the provider reconnects on its
own. If the same thing fails twice in a row, or a service reports that it can't work at all
(a rejected API key, for instance), the call ends:

- **On the phone**, the caller goes to voicemail (next section).
- **On other channels** (Discord, the browser page), the agent says `trouble.goodbye` if its
  voice still works, tells the client what went wrong, and hangs up.

A service that works again clears its count, so a single bad moment in a long call doesn't
add up.

```yaml
trouble:
  answer_timeout_seconds: 10
  say_again: "Sorry, I missed that. Could you say it again?"
  goodbye: "Sorry, I'm having technical trouble right now. Please try me again in a bit."
```

**Voice chats are different.** In a group chat through your own account
(`voiceagentme desktop`) the agent never interrupts your friends to apologize, and it
doesn't leave. A failed answer shows up on your screen (`Problem: Claude isn't answering.
You can still type what to say.`) and typed lines keep working, since they don't need
Claude. Only a dead voice ends the session; the client then reconnects, waiting longer
each time.

The reason a call ended is written in plain words wherever it goes: `Claude isn't
answering (its API key was rejected)`, `Text-to-speech isn't working, so the agent can't
speak`. Raw provider errors stay in the server log.

## Voicemail on the phone

When the agent can't take a call or has to give up on one, Twilio itself offers voicemail:
its voice reads `phone.voicemail.prompt`, beeps, and records. None of that needs your
speech providers or Claude, so it works when they're the problem.

```yaml
phone:
  voicemail:
    enabled: true
    prompt: "Sorry, {owner} can't take your call right now. Please leave a message after the beep."
    thanks: "Thanks. Your message has been saved. Goodbye."
    voice: ""          # a Twilio voice such as Polly.Joanna-Neural; empty = your account's default
    language: ""       # e.g. en-US
    max_seconds: 120
```

The recording becomes a message like any other:

- It's in `voiceagentme messages` and `GET /owner/messages`, with a link to the recording,
  and you get a notification with the same link.
- It has its own record in `data/calls/`, next to the record of the call that failed.
- The next time that person calls, the agent knows they left a voicemail you haven't dealt
  with. It is never given the link and can't hear the recording.

The recording itself stays in your Twilio account (Console → Monitor → Logs → Call
recordings) until you delete it. By default anyone who has the link can play it; the link
is long and unguessable, but if you'd rather require a login, turn on HTTP authentication
for media in Twilio's Voice settings and listen from the console instead.

With `enabled: false`, a call the agent can't finish is hung up after its apology.

## If the server itself is down

Everything above needs the server to be running. For when it isn't (a crash, a deploy, your
host having a bad day), give Twilio a fallback that doesn't involve the server at all:

1. In the Twilio Console, create a **TwiML Bin** with this, replacing the address with your
   `phone.public_base_url`:

   ```xml
   <?xml version="1.0" encoding="UTF-8"?>
   <Response>
     <Say>Sorry, I can't take your call right now. Please leave a message after the beep.</Say>
     <Record maxLength="120" playBeep="true" action="https://YOUR-SERVER/twilio/voicemail"/>
     <Hangup/>
   </Response>
   ```

2. On your phone number, under **Voice configuration → Primary handler fails**, choose that
   TwiML Bin.

Twilio now uses it whenever it can't get instructions from your server. When the caller
finishes, Twilio tells `/twilio/voicemail`: if the server is back by then (a restart
usually is), the voicemail is filed and you're notified as usual. If it's still down, the
recording waits in the Twilio console under Call recordings, and a caller who stays on the
line may hear the prompt again.

Use `<Record>` here, not a `<Dial>` to your own cell: if your cell forwards unanswered
calls to this number, that would loop.

Since nothing on the server can tell you that the server is down, point an uptime checker
(UptimeRobot, Better Stack, a cron job with `curl`) at `https://YOUR-SERVER/healthz`.

## Before you go live

```bash
voiceagentme check
```

lists what's in place and what isn't: the speech keys, a chosen voice, the tokens, the
phone settings, notifications. `voiceagentme serve` runs the same check and refuses to
start if a call couldn't possibly work (a missing speech key, no voice chosen, the two
access tokens set to the same value), so you find out at your desk and not from a caller.
Warnings don't stop it.

The check doesn't go online. It confirms a key is present, not that the provider accepts
it, so make a test call after changing keys. A key that's rejected shows up on that first
call as a notification saying so.

## How you hear about it

- **A call that failed** produces a notification whoever it was from, whatever
  `notify.push_on` says. Its record has a `Problem:` line.
- **Trouble with no call attached** (a webhook refused for a bad signature, a call Twilio
  connected that the server never saw, notes that wouldn't reload) is sent as
  "VoiceagentMe has a problem".
- **One notification per problem**: the same problem isn't sent again for 15 minutes, so an
  outage is one message, not one per caller. Every failed call is still recorded.

## What this doesn't do

- **Switch providers.** If Deepgram is down, calls go to voicemail; they don't move to
  another speech-to-text service. Pipecat can do this (`ServiceSwitcher`) if you want it.
- **Transcribe voicemail.** You get a link to the audio.
- **Survive a restart mid-call.** Calls in progress are held in memory, so a restart sends
  them to voicemail. One server process handles all calls.
- **Know that a provider accepts your key before the first call.** See above.
