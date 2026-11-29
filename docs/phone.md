# Phone calls (Twilio)

```
caller ──▶ your cell (no answer) ──forward──▶ Twilio number
                                                  │ POST /twilio/voice   (signed webhook)
                                                  ▼
                                     TwiML: <Connect><Stream wss://…/twilio/stream>
                                                  │ 8 kHz audio both ways
                                                  ▼
                                          VoiceagentMe pipeline
                                                  │ agent hangs up, transfers, or can't go on
                                                  ▼
                                     POST /twilio/after-stream → <Hangup/>, <Dial>, or voicemail
```

## 1. Get a number and expose the server

1. In the [Twilio Console](https://console.twilio.com), buy a voice-capable phone number.
2. Make the server reachable over HTTPS. For local testing:
   ```bash
   voiceagentme serve            # listens on :8000
   ngrok http 8000               # gives you https://<something>.ngrok.app
   ```
   In production, run it anywhere that supports websockets behind HTTPS (a small VPS,
   Fly.io, Render, Railway, ...).
3. Put that URL in `config/agent.yaml`:
   ```yaml
   phone:
     public_base_url: https://<something>.ngrok.app
   ```
   It's used to build the media-stream URL and to verify Twilio's signatures, so it must
   match what Twilio calls exactly.
4. Add `TWILIO_AUTH_TOKEN` (Console → Account → API keys & tokens) to `.env`. Every webhook
   is rejected unless its signature checks out. For a quick local test you can set
   `phone.validate_signature: false`, but don't leave it off on a public URL.

## 2. Point the number at the agent

Console → Phone Numbers → your number → **Voice configuration**:

- **A call comes in:** Webhook, `https://<your host>/twilio/voice`, HTTP POST.

Call the number. You should hear your greeting.

While you're on that page, set **Primary handler fails** to the voicemail fallback
described in [reliability.md](reliability.md#if-the-server-itself-is-down). It takes two
minutes and means callers get voicemail, not an error message, whenever the server is down.

## 3. Forward your own phone's unanswered calls

So the agent picks up when you don't, set conditional call forwarding on your cell to your
Twilio number. Codes differ by carrier; these are the common US ones (check your carrier's
help pages):

| Carrier type | Forward when unanswered / busy / unreachable | Turn off |
|---|---|---|
| GSM carriers (AT&T, T-Mobile and most outside the US) | `**004*+1XXXXXXXXXX#` (all three), or `**61*` no answer, `**67*` busy, `**62*` unreachable | `##004#` |
| Verizon | `*71` followed by the number (busy or no answer) | `*73` |

This replaces your carrier voicemail with the agent.

## Caller ID, verification, and tiers

Caller ID is easy to fake. The agent only grants a contact's full tier over the phone when
the carrier verified the number (STIR/SHAKEN attestation "A", which Twilio passes as
`StirVerstat`). Otherwise the caller is capped at `phone.unverified_caller_max_tier`
(`contacts` by default). The call record notes when that happened.

Until they're verified, capped callers also don't get their per-person instructions from
`contacts.yaml`, their call history, or transfers, since any of those could reveal
something private to a spoofer.

**Forwarded calls often lose that verification**, so with the defaults a family member
calling your cell (and getting forwarded) will usually get `contacts` access. Your options:

- **Set a code word (recommended).** Put `CODE_WORD` in `.env` and tell your family. When
  their access is capped, the agent asks for it, the server checks it, and they get their
  full access for the rest of the call. It also works when they call from a number you
  don't know. See [live-context.md](live-context.md#the-code-word).
- Keep the default. Family gets contacts-level answers over the phone; nothing sensitive
  depends on caller ID.
- Have close family call the Twilio number directly, which is more likely to arrive verified.
- Set `unverified_caller_max_tier: trusted`. Simple, but anyone who spoofs your mom's number
  hears what your mom would.

## Transfers to the real you

1. Set `owner.transfer_number` in `config/agent.yaml` (E.164).
2. Set `allow_transfer: true` on the contacts who may be put through.

When one of them has something genuinely urgent, the agent offers to connect them, says a
line, and ends its stream. Twilio then asks `/twilio/after-stream` what to do, and gets a
`<Dial>` to your number.

If you don't pick up (no answer, busy, phone off), the caller is offered voicemail, the
same way as when the agent can't take a call.

Use a number that doesn't forward unanswered calls back to the agent. If it does, the
forwarded call arrives from the Twilio number to itself and is rejected to prevent a loop.
The caller then gets voicemail too, but you'll have missed a call that could have rung
through.

## When the agent can't take the call

Callers aren't left with silence. If a speech provider or Claude fails during a call, the
agent asks the caller to repeat once, and if it's still failing, Twilio takes over with
voicemail: it reads a short prompt in its own voice and records a message, which reaches
you like any other message, with a link to the recording. The same happens when a call
can't start at all, or when the server restarted in the middle of one. Wording, voice, and
how you're told are covered in [reliability.md](reliability.md).

## Troubleshooting

`voiceagentme check` lists what's set up and what's missing.

- **403 on /twilio/voice**: the signature didn't match. `phone.public_base_url` must be the
  exact scheme and host Twilio uses (the log line shows the URL it validated against). You
  also get a notification the first time this happens.
- **500 on /twilio/voice**: `TWILIO_AUTH_TOKEN` isn't set.
- **Callers get voicemail instead of the agent**: the agent couldn't hold the call. The
  notification and the call record say why on their `Problem:` line (a rejected API key, a
  provider that's down). If it says the server has no conversation for the call, the
  `/twilio/stream` websocket isn't getting through: check that your host and any proxy in
  front of it allow websockets.
- **Robotic or slow replies**: try `llm.model: claude-sonnet-5-5` or `claude-haiku-5-5`, and
  keep `llm.effort: low`.
