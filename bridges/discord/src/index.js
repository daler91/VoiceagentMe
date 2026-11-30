// VoiceagentMe Discord bridge.
//
// Discord bots can't take DM or group calls; they join server voice channels. So this
// bot watches one voice channel (your "call me" channel). When someone joins, it hops
// in and connects them to the agent over the audio bridge websocket; when they leave,
// or the agent hangs up, it leaves too.
//
// Audio: Discord delivers each speaker as an Opus stream (decrypted with DAVE end-to-end
// encryption by @discordjs/voice). We decode to 48 kHz PCM, mix speakers into one mono
// stream, and send 20 ms frames to the agent. The agent's audio comes back as mono PCM
// and is played into the channel. {"type":"clear"} from the agent (the caller talked
// over it) drops whatever hasn't played yet.
//
// With OWNER_TOKEN set, it also registers a /status command in your server, so you can
// tell the agent what you're up to ("/status set text: Driving to Dallas for: 3h"). Only
// you can use it: the agent checks your Discord ID against owner.discord_ids in
// contacts.yaml. Calls themselves only need BRIDGE_TOKEN, so a machine that just carries
// calls doesn't have to hold the token that can change your status.

import { dirname, resolve } from "node:path";
import { PassThrough } from "node:stream";
import { fileURLToPath } from "node:url";

import {
  EndBehaviorType,
  NoSubscriberBehavior,
  StreamType,
  VoiceConnectionStatus,
  createAudioPlayer,
  createAudioResource,
  entersState,
  getVoiceConnection,
  joinVoiceChannel,
} from "@discordjs/voice";
import { Client, Events, GatewayIntentBits, MessageFlags, SlashCommandBuilder } from "discord.js";
import dotenv from "dotenv";
import prism from "prism-media";
import WebSocket from "ws";

import { FRAME_MS, FRAME_SAMPLES, Mixer, RATE, monoToStereo, stereoToMono } from "./audio.js";

// Settings come from the repo's .env (shared with the agent), then a local one if present.
const here = dirname(fileURLToPath(import.meta.url));
dotenv.config({ path: resolve(here, "../../../.env"), quiet: true });
dotenv.config({ quiet: true });

const config = {
  botToken: required("DISCORD_BOT_TOKEN"),
  guildId: required("DISCORD_GUILD_ID"),
  channelId: required("DISCORD_VOICE_CHANNEL_ID"),
  bridgeToken: required("BRIDGE_TOKEN"),
  ownerToken: (process.env.OWNER_TOKEN || "").trim(), // optional: turns on /status
  agentUrl: process.env.AGENT_BRIDGE_URL || "ws://localhost:8000/bridge/ws",
};

// The audio bridge protocol this speaks (see src/voiceagentme/channels/bridge.py).
const PROTOCOL_VERSION = 1;

function required(name) {
  const value = (process.env[name] || "").trim();
  if (!value) {
    console.error(`Missing ${name}. Add it to the .env file in the repo root (see .env.example).`);
    process.exit(2);
  }
  return value;
}

function log(...args) {
  console.log(new Date().toISOString(), ...args);
}

class AgentCall {
  constructor(guild, participants) {
    this.guild = guild;
    this.participants = participants;
    this.key = participants.map((p) => p.id).sort().join(",");
    this.closed = false;
    this.mixer = new Mixer();
    this.listening = new Set();
  }

  async start() {
    log(`Starting call with ${this.participants.map((p) => p.name).join(", ")}`);
    this.connection =
      getVoiceConnection(config.guildId) ||
      joinVoiceChannel({
        guildId: config.guildId,
        channelId: config.channelId,
        adapterCreator: this.guild.voiceAdapterCreator,
        selfDeaf: false, // we have to hear people
        selfMute: false,
      });
    try {
      await entersState(this.connection, VoiceConnectionStatus.Ready, 20_000);
    } catch (err) {
      log("Couldn't connect to the voice channel:", err.message);
      this.stop("voice connection failed", { leave: true });
      return;
    }

    // maxMissedFrames: Infinity keeps the player alive (sending silence) between replies.
    this.player = createAudioPlayer({
      behaviors: { noSubscriber: NoSubscriberBehavior.Play, maxMissedFrames: Infinity },
    });
    this.connection.subscribe(this.player);
    this.resetPlayback();

    this.onSpeaking = (userId) => this.listen(userId);
    this.connection.receiver.speaking.on("start", this.onSpeaking);

    this.ws = new WebSocket(config.agentUrl);
    this.ws.on("open", () => {
      const start = { type: "start", v: PROTOCOL_VERSION, token: config.bridgeToken, channel: "discord", sample_rate: RATE };
      if (this.participants.length === 1) start.caller = this.participants[0];
      else start.participants = this.participants;
      this.ws.send(JSON.stringify(start));
      this.startTicker();
    });
    this.ws.on("message", (data, isBinary) => {
      if (this.closed) return;
      if (isBinary) {
        this.playback.write(monoToStereo(data));
        return;
      }
      const msg = JSON.parse(data.toString());
      if (msg.type === "ready") log(`The agent picked up (call ${msg.call})`);
      if (msg.type === "clear") this.resetPlayback();
      if (msg.type === "error") log(`The agent has a problem${msg.fatal ? " and is ending the call" : ""}: ${msg.message}`);
      if (msg.type === "end") log("The agent ended the call");
    });
    this.ws.on("close", (code, reason) => {
      if (code === 1008) log(`The agent refused the connection: ${reason.length ? reason : "check BRIDGE_TOKEN"}`);
      else log(`Agent connection closed (${code}${reason.length ? `: ${reason}` : ""})`);
      // Give the last words a moment to play, then leave until the channel changes.
      setTimeout(() => this.stop("agent hung up", { leave: true }), 1500);
    });
    this.ws.on("error", (err) => log("Agent connection error:", err.message));
  }

  // Send exactly one 20 ms frame per 20 ms of wall time, catching up after timer jitter,
  // so the agent's voice activity detection sees real-time audio (silence included).
  startTicker() {
    const startedAt = performance.now();
    let sent = 0;
    this.ticker = setInterval(() => {
      if (this.ws.readyState !== WebSocket.OPEN) return;
      const due = Math.floor((performance.now() - startedAt) / FRAME_MS) - sent;
      for (let i = 0; i < Math.min(due, 10); i++) this.ws.send(this.mixer.nextFrame());
      sent += due;
    }, FRAME_MS / 2);
  }

  listen(userId) {
    if (this.closed || this.listening.has(userId)) return;
    if (!this.participants.some((p) => p.id === userId)) return; // e.g. a music bot in the channel
    this.listening.add(userId);
    const opus = this.connection.receiver.subscribe(userId, {
      end: { behavior: EndBehaviorType.AfterSilence, duration: 1000 },
    });
    const decoder = new prism.opus.Decoder({ rate: RATE, channels: 2, frameSize: FRAME_SAMPLES });
    opus.pipe(decoder);
    decoder.on("data", (pcm) => this.mixer.push(userId, stereoToMono(pcm)));
    const done = () => {
      this.listening.delete(userId);
      this.mixer.remove(userId);
    };
    opus.once("end", done);
    opus.once("error", done);
    decoder.once("error", (err) => {
      log(`Couldn't decode audio from ${userId}:`, err.message);
      done();
    });
  }

  // A fresh stream for the agent's audio. Replacing it is how buffered speech is dropped
  // instantly when the caller interrupts.
  resetPlayback() {
    if (this.playback) this.playback.end();
    this.playback = new PassThrough();
    this.player.play(createAudioResource(this.playback, { inputType: StreamType.Raw }));
  }

  stop(reason, { leave = false } = {}) {
    if (this.closed) return;
    this.closed = true;
    log(`Call ended: ${reason}`);
    clearInterval(this.ticker);
    if (this.connection && this.onSpeaking) this.connection.receiver.speaking.off("start", this.onSpeaking);
    if (this.ws && this.ws.readyState <= WebSocket.OPEN) this.ws.close(1000, reason.slice(0, 100));
    if (this.playback) this.playback.end();
    if (this.player) this.player.stop(true);
    if (leave) getVoiceConnection(config.guildId)?.destroy();
  }
}

const client = new Client({ intents: [GatewayIntentBits.Guilds, GatewayIntentBits.GuildVoiceStates] });
let call = null;
let reconcileTimer = null;

function humansInChannel() {
  const channel = client.channels.cache.get(config.channelId);
  if (!channel || !channel.isVoiceBased()) return [];
  return [...channel.members.values()]
    .filter((member) => !member.user.bot)
    .map((member) => ({ id: member.id, name: member.displayName }));
}

// Called whenever someone joins or leaves the channel. The agent decides how much to
// share from who is on the call, so a change of people means a fresh call.
function reconcile() {
  clearTimeout(reconcileTimer);
  reconcileTimer = setTimeout(async () => {
    const humans = humansInChannel();
    const key = humans.map((h) => h.id).sort().join(",");
    if (call && call.key === key) return; // same people (even if the agent already hung up)
    if (call) call.stop("people in the channel changed", { leave: humans.length === 0 });
    call = null;
    if (humans.length === 0) return;
    const guild = await client.guilds.fetch(config.guildId);
    call = new AgentCall(guild, humans);
    await call.start();
  }, 750);
}

// --- /status: tell the agent what you're up to --------------------------------------

const statusCommand = new SlashCommandBuilder()
  .setName("status")
  .setDescription("What your agent tells callers you're up to right now")
  .addSubcommand((sub) =>
    sub
      .setName("set")
      .setDescription("Set your status")
      .addStringOption((o) => o.setName("text").setDescription("e.g. Driving to Dallas, back tonight").setRequired(true))
      .addStringOption((o) => o.setName("for").setDescription("How long it lasts: 30m, 2h, 1d"))
      .addStringOption((o) =>
        o
          .setName("tier")
          .setDescription("Who hears it (default: your contacts)")
          .addChoices(
            { name: "Everyone, including unknown callers", value: "public" },
            { name: "Your contacts", value: "contacts" },
            { name: "Family and close friends", value: "trusted" },
          ),
      ),
  )
  .addSubcommand((sub) => sub.setName("show").setDescription("Show your current status"))
  .addSubcommand((sub) => sub.setName("clear").setDescription("Clear your status"));

// The agent's HTTP address, from its websocket address: ws://host:8000/bridge/ws -> http://host:8000
const agentHttp = (() => {
  const url = new URL(config.agentUrl);
  url.protocol = url.protocol === "wss:" ? "https:" : "http:";
  return url.origin;
})();

async function ownerApi(method, path, discordUserId, body) {
  if (!config.ownerToken) throw new Error("/status is off. Give this bridge OWNER_TOKEN to turn it on.");
  const response = await fetch(agentHttp + path, {
    method,
    headers: {
      Authorization: `Bearer ${config.ownerToken}`,
      "Content-Type": "application/json",
      "X-Discord-User-Id": discordUserId,
    },
    body: body ? JSON.stringify(body) : undefined,
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.detail || `the agent answered ${response.status}`);
  return data;
}

async function handleStatus(interaction) {
  const sub = interaction.options.getSubcommand();
  let content;
  if (sub === "set") {
    const body = { text: interaction.options.getString("text", true) };
    const duration = interaction.options.getString("for");
    const tier = interaction.options.getString("tier");
    if (duration) body.for = duration;
    if (tier) body.tier = tier;
    const result = await ownerApi("POST", "/owner/status", interaction.user.id, body);
    content = `Set for ${result.tier} callers. ${result.described}`;
  } else if (sub === "clear") {
    await ownerApi("DELETE", "/owner/status", interaction.user.id);
    content = "Status cleared.";
  } else {
    const { lines } = await ownerApi("GET", "/owner/status", interaction.user.id);
    content = lines.length ? lines.map((l) => `**${l.tier}**: ${l.described}`).join("\n") : "No status set.";
  }
  await interaction.reply({ content, flags: MessageFlags.Ephemeral });
}

client.on(Events.InteractionCreate, async (interaction) => {
  if (!interaction.isChatInputCommand() || interaction.commandName !== "status") return;
  try {
    await handleStatus(interaction);
  } catch (err) {
    const content = `Couldn't do that: ${err.message}`;
    if (interaction.replied || interaction.deferred) await interaction.followUp({ content, flags: MessageFlags.Ephemeral });
    else await interaction.reply({ content, flags: MessageFlags.Ephemeral });
  }
});

client.once(Events.ClientReady, async () => {
  log(`Logged in as ${client.user.tag}. Watching voice channel ${config.channelId}.`);
  const guild = await client.guilds.fetch(config.guildId);
  await guild.channels.fetch(config.channelId);
  try {
    // Without the owner token the command couldn't do anything, so it isn't offered
    // (and an earlier registration is removed).
    await guild.commands.set(config.ownerToken ? [statusCommand.toJSON()] : []);
    if (!config.ownerToken) log("OWNER_TOKEN isn't set, so the /status command is off. Calls work without it.");
  } catch (err) {
    log(`Couldn't register /status (${err.message}). Re-invite the bot with the applications.commands scope.`);
  }
  reconcile();
});

client.on(Events.VoiceStateUpdate, (before, after) => {
  if (before.member?.user.bot && after.member?.user.bot) return;
  if (before.channelId === config.channelId || after.channelId === config.channelId) reconcile();
});

function shutdown() {
  log("Shutting down");
  if (call) call.stop("bridge shutting down", { leave: true });
  client.destroy().finally(() => process.exit(0));
}
process.on("SIGINT", shutdown);
process.on("SIGTERM", shutdown);

client.login(config.botToken);
