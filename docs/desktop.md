# Speaking for you in voice chats (desktop mode, Windows)

For when you're in a Discord voice chat, or any other voice app, and can't talk: the agent
listens to the chat and talks for you, in your voice, through your own account.

There's no bot account and nothing for server owners to add. Discord just sees you with a
microphone, so it works in any server, in DM and group calls, and in other apps (Zoom,
Teams, games).

```
friends' voices ──▶ Discord ──▶ your headphones ──(Windows loopback)──▶ agent
agent's voice ──▶ "CABLE Input" ══ virtual cable ══▶ "CABLE Output" ──▶ Discord mic ──▶ friends
what you type ──▶ agent ──▶ spoken in your voice
```

## How it behaves

- **It answers when someone says your name**, as you, using your notes and persona. Then it
  keeps listening for follow-ups for about 20 seconds (`voice_chat.follow_up_seconds`), so
  people don't have to keep saying your name. When something in that window isn't meant for
  it, it stays quiet.
- **It knows what was being talked about.** It keeps a running log of the chat, so when
  someone asks "Alex, you in?" it knows they mean the hiking trip mentioned a minute ago.
- **You can type.** Anything you type in its window is spoken in your voice, word for word.
- **You see everything.** Its window shows what people said (`[chat]`) and what it said for
  you (`[you, AI]`).
- **Side chatter doesn't cut it off.** Only your name, or a follow-up, interrupts it.

## Setup (once)

1. **Install the virtual cable.** Download VB-Audio Virtual Cable (free) from
   vb-audio.com/Cable, run the installer as administrator, and restart Windows. You'll then
   have a playback device called "CABLE Input" and a recording device called "CABLE Output".

2. **Install VoiceagentMe on the PC** (Python 3.11 or newer):
   ```powershell
   git clone <your repo>
   cd VoiceagentMe
   python -m venv .venv
   .venv\Scripts\activate
   pip install -e ".[voice,desktop]"
   copy .env.example .env
   ```
   In `.env`, fill in `ANTHROPIC_API_KEY`, `DEEPGRAM_API_KEY`, and `CARTESIA_API_KEY` (or
   `ELEVENLABS_API_KEY`).

3. **Point Discord at the cable.** Discord → User Settings → Voice & Video:
   - **Input Device:** `CABLE Output (VB-Audio Virtual Cable)`
   - **Output Device:** your headphones (where you hear your friends)
   - **Input Mode:** Voice Activity, not Push to Talk (nobody is pressing the key). Turn off
     "Automatically determine input sensitivity" and drag the slider most of the way left, so
     the start of each sentence isn't clipped.
   - **Voice Processing:** turn off Noise Suppression, Echo Cancellation, and Automatic Gain
     Control. They can clip or mute a synthetic voice.

4. **Tell it your names.** In `config/agent.yaml`, set `owner.name` and `owner.short_name`,
   and add nicknames people use:
   ```yaml
   voice_chat:
     trigger_names: ["Lex"]   # your first name and short name are included automatically
   ```

5. **Sound like you (optional).** Clone your voice in Cartesia or ElevenLabs and put the voice
   ID under `voice.tts.voice_id`.

## Try the persona first, without any audio

```powershell
voiceagentme chat --kind voice_chat --as contacts
```

Type what people in the chat would say ("person 1: Alex, you in for Saturday?") and see how
it answers, and when it decides to stay quiet. It uses the same prompt and tools as the real
thing, so this is the quickest way to tune how it behaves before setting up audio.

## Running it

```powershell
voiceagentme desktop --as contacts
```

Then join a voice channel in Discord as usual. Commands in its window:

| You type | What happens |
|---|---|
| anything | It says that, in your voice |
| `/auto off` | It stops answering on its own; it only says what you type |
| `/auto on` | It answers when people say your name again |
| `/stop` | It stops talking right now |
| `/quit` | It leaves |

`--as` sets what the chat may hear from your notes: `public`, `contacts` (the default), or
`trusted`. It can't tell who's in the channel, so this is your call: use `public` around
people you don't know, and `trusted` only in a chat with just family or close friends.

`voiceagentme desktop --no-auto` starts with auto-answer off, for typing only.

## Good to know

- **It hears everything on your headphones.** Game sounds, music, and videos on the same
  device get transcribed too and can confuse it. Send other apps to a different output
  (Windows Settings → System → Sound → Volume mixer → each app's output device) or keep them
  quiet. If your headphones aren't the default device, pass `--listen "<device name>"`
  (`--list-devices` shows the names).
- **Don't monitor the cable.** If Windows plays "CABLE Output" back to your headphones
  ("Listen to this device"), the agent hears itself.
- **It can't tell who's talking by name.** With `voice_chat.label_speakers` on (the default),
  it sees "person 1", "person 2", and so on.
- **Shared names:** if a friend has the same name as you, it may wake up when people talk to
  them. It usually decides it isn't for it and stays quiet.
- **Costs:** speech-to-text runs the whole time it's connected, since it has to listen for
  your name. The AI model only runs when you're addressed.
- **Nothing from the chat is saved** by default (`voice_chat.save_transcripts: false`). If it
  takes a message for you, that's still recorded and pushed.
- **Honesty:** it never claims to be human. If someone sincerely asks, it says it's your AI
  voice and that you're listening but can't talk. It helps to tell friends upfront;
  `voice_chat.announce` can say it once when it starts.
- **When something breaks:** you see it. If Claude or speech-to-text stops working, a
  `Problem:` line says so and the chat carries on; your friends hear nothing odd, and what
  you type is still spoken. If the voice itself stops, the session ends and the client
  reconnects, waiting longer between tries. See [reliability.md](reliability.md).
- **Running the agent elsewhere:** start `voiceagentme serve` on a server, then on the PC
  run `voiceagentme desktop --server wss://your-host/bridge/ws` with the same `OWNER_TOKEN`
  in `.env`. Only the audio client then runs on Windows.

## Troubleshooting

- **It won't start and lists a `PROBLEM`:** a key or setting it needs is missing (the speech
  keys, a voice ID). It checks before joining so you don't find out mid-chat.
- **"No playback device matches 'CABLE Input'":** VB-Cable isn't installed, or Windows hasn't
  restarted since. `voiceagentme desktop --list-devices` shows what it can see.
- **Friends can't hear it:** Discord's input device must be "CABLE Output". Use Discord's mic
  test ("Let's Check") while typing a line: the meter should move.
- **It never answers:** if no `[chat]` lines show up, it isn't hearing the chat; check
  `--listen`. If they show up but your name is misheard, add the misspellings you see to
  `voice_chat.trigger_names`.
- **It talks to itself:** something is playing the cable back into your headphones.
- **The first word gets cut off:** lower Discord's input sensitivity slider.
