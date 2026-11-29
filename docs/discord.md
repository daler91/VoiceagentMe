# Discord calls

> Want the agent to talk for you in voice chats you're already in, on your own account?
> That's desktop mode: [desktop.md](desktop.md). This page is about a separate bot that
> answers a dedicated "call me" channel.

Discord bots can't take DM or group calls. They can join server voice channels, so the
bridge watches one voice channel, your "call me" channel. When someone joins it, the bot
hops in and connects them to your agent. When they leave, or the agent hangs up, it leaves.

```
Discord voice channel ⇄ bridges/discord (Node) ⇄ ws://…/bridge/ws ⇄ VoiceagentMe pipeline
         Opus + DAVE E2EE         48 kHz PCM, mixed to mono
```

The bridge is a small Node.js program because Discord now requires its DAVE end-to-end
encryption on voice, and `@discordjs/voice` (0.19+) can receive DAVE audio. The Python
Discord libraries can send DAVE audio but don't reliably receive it yet.

## 1. Create the bot

1. Go to the [Discord Developer Portal](https://discord.com/developers/applications) →
   **New Application** → **Bot** → **Reset Token**. Copy the token into `.env` as
   `DISCORD_BOT_TOKEN`. No privileged intents are needed.
2. **OAuth2 → URL Generator**: scopes `bot` and `applications.commands` (for `/status`);
   permissions **View Channels**, **Connect**, **Speak**. Open the generated URL and add the
   bot to your server.

## 2. Pick the channel

1. Create a voice channel, for example "call me".
2. Turn on Developer Mode (User Settings → Advanced), then right-click the server and the
   channel to **Copy ID**. Add them to `.env`:
   ```
   DISCORD_GUILD_ID=...
   DISCORD_VOICE_CHANNEL_ID=...
   ```
3. Channel permissions decide who can "call" you. A private channel for friends works like
   an allow-list.

## 3. Tell the agent who's who

Add people's Discord user IDs to `config/contacts.yaml` (right-click a user → Copy User ID),
and your own under `owner.discord_ids`. Unknown users get `public`. Discord authenticates
users, so these tiers aren't capped the way unverified phone numbers are.

## 4. Run it

```bash
voiceagentme serve                                    # terminal 1
cd bridges/discord && npm install && npm start        # terminal 2 (Node 22.12+)
```

The bridge reads the repo-root `.env`. If the agent runs on another machine, set
`AGENT_BRIDGE_URL=wss://your-host/bridge/ws`. Both sides need the same `BRIDGE_TOKEN`: that's
all the bridge needs to carry calls.

## Setting your status from Discord

If the bridge also has your `OWNER_TOKEN` (it does when it shares the agent's `.env`), it
registers a `/status` command in your server:

- `/status set text: Driving to Dallas, back tonight  for: 3h  tier: Your contacts`
- `/status show` and `/status clear`

Replies are visible only to you, and only you can use the command: the agent checks your
Discord ID against `owner.discord_ids` in `contacts.yaml`. If the command doesn't show up,
re-invite the bot with the `applications.commands` scope. More about status in
[live-context.md](live-context.md#status).

The two tokens are separate on purpose. `BRIDGE_TOKEN` lets a bridge bring calls in and
nothing else; `OWNER_TOKEN` can change your status and read your messages. If you run the
bridge on a machine you trust less than the agent's, leave `OWNER_TOKEN` out of its `.env`:
calls work the same and `/status` is simply not offered.

## How it behaves

- **One person** in the channel: they're the caller, with their contact tier.
- **Several people**: everyone hears the lowest tier among them, and the agent knows it's a group.
- **Someone joins or leaves mid-call**: the call restarts with the new group, so the tier is
  always right for whoever is listening. The agent greets again.
- **The agent hangs up**: the bot leaves and stays out until the channel's membership changes.
- Other bots in the channel (music bots) are ignored.

## Troubleshooting

- `Missing DISCORD_...`: the bridge couldn't find the variable in the repo-root `.env`.
- Connects then immediately drops: the agent rejected the bridge token (check the agent log),
  or the server isn't running at `AGENT_BRIDGE_URL`.
- Bot joins but doesn't hear you: make sure it has **Connect** and **Speak** in that channel,
  and that you aren't server-muted.
- `npm install` complains about opus: the bridge uses `opusscript` (no compiler needed). For
  lower CPU use you can install `@discordjs/opus` instead.
