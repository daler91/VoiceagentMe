"""Is this setup able to take calls?

Run before the server starts (and by `voiceagentme check`), so a missing key is found by
you at your desk and not by someone calling you. Nothing here goes online: it checks that
what's needed is present and consistent, not that each provider accepts it. A key that a
provider rejects shows up on the first call, where voice/health.py reports it.
"""

from __future__ import annotations

import importlib.util
import os
from dataclasses import dataclass
from typing import Literal
from zoneinfo import ZoneInfo

from .config import Settings

Level = Literal["problem", "warning", "ok"]
# Areas, so a command can check just what it uses.
VOICE, YOU, DATA, TOKENS, PHONE, NOTIFY = "voice", "you", "data", "tokens", "phone", "notify"
ALL_AREAS = (VOICE, YOU, DATA, TOKENS, PHONE, NOTIFY)

TTS_KEYS = {"cartesia": "CARTESIA_API_KEY", "elevenlabs": "ELEVENLABS_API_KEY"}
TTS_NAMES = {"cartesia": "Cartesia", "elevenlabs": "ElevenLabs"}
SHORT_TOKEN = 16


@dataclass(frozen=True)
class Finding:
    level: Level
    area: str
    text: str


def check_setup(settings: Settings, areas: tuple[str, ...] = ALL_AREAS) -> list[Finding]:
    found: list[Finding] = []

    def note(level: Level, area: str, text: str) -> None:
        if area in areas:
            found.append(Finding(level, area, text))

    def need(area: str, name: str, purpose: str) -> bool:
        if _env(name):
            note("ok", area, f"{name} is set ({purpose}).")
            return True
        note("problem", area, f"{name} isn't set. It's needed for {purpose}. Add it to .env.")
        return False

    # --- hearing, thinking, speaking: nothing works without these ---------------------------
    if importlib.util.find_spec("pipecat") is None:
        note("problem", VOICE, "The voice extra isn't installed. Run: pip install -e '.[voice]'")
    need(VOICE, "DEEPGRAM_API_KEY", "speech-to-text")
    tts = settings.voice.tts
    need(VOICE, TTS_KEYS[tts.provider], f"text-to-speech with {TTS_NAMES[tts.provider]}")
    if tts.voice_id.strip():
        note("ok", VOICE, f"A {TTS_NAMES[tts.provider]} voice is chosen (voice.tts.voice_id).")
    else:
        note("problem", VOICE, "voice.tts.voice_id is empty in config/agent.yaml. Pick or clone a voice in your text-to-speech provider's dashboard and paste its ID there.")
    if _env("ANTHROPIC_API_KEY"):
        note("ok", VOICE, "ANTHROPIC_API_KEY is set (Claude).")
    else:
        note("warning", VOICE, "ANTHROPIC_API_KEY isn't set. Unless you've logged in with `ant auth login`, the agent won't be able to think.")

    # --- you -------------------------------------------------------------------------------
    owner = settings.owner
    if owner.name.strip() in ("", "Your Name"):
        note("warning", YOU, "owner.name in config/agent.yaml is still the placeholder, so the agent doesn't know whose calls it's answering.")
    try:
        ZoneInfo(owner.timezone)
    except Exception:
        note("problem", YOU, f"owner.timezone {owner.timezone!r} isn't a time zone name like America/Chicago.")
    source = settings.path(settings.knowledge.source_dir)
    documents = [p for p in source.rglob("*") if p.is_file() and p.suffix.lower() in (".md", ".txt", ".pdf", ".docx")] if source.is_dir() else []
    if not [p for p in documents if p.name.lower() != "readme.md" and ".example." not in p.name]:
        note("warning", YOU, f"No context documents in {source}, so the agent knows nothing about you. Copy me/about-me.example.md to me/about-me.md and make it yours.")

    # --- what it remembers -----------------------------------------------------------------
    if DATA in areas:
        from .agent.database import open_store
        from .storage import StorageError

        try:
            store = open_store(settings)
            store.status()
            note("ok", DATA, f"Your status, call history and messages are kept in {store.path}.")
        except StorageError as e:
            # Calls don't depend on it: they're still answered, and still recorded as files.
            note("warning", DATA, f"{e} Calls will still be answered, but your status, call history and messages list won't work.")

    # --- tokens ------------------------------------------------------------------------------
    owner_token, bridge_token = _env("OWNER_TOKEN"), _env("BRIDGE_TOKEN")
    if owner_token and owner_token == bridge_token:
        note("problem", TOKENS, "OWNER_TOKEN and BRIDGE_TOKEN are the same. They have to differ: the point of two is that a bridge can't act as you.")
    if owner_token:
        note("ok", TOKENS, "OWNER_TOKEN is set (owner API, browser test page, desktop client).")
    else:
        note("warning", TOKENS, "OWNER_TOKEN isn't set, so the owner API, the browser test page and remote desktop clients are off.")
    if settings.bridge.enabled:
        if bridge_token:
            note("ok", TOKENS, "BRIDGE_TOKEN is set (Discord bridge and other bridges).")
        else:
            note("warning", TOKENS, "BRIDGE_TOKEN isn't set, so bridges such as Discord can't connect.")
    for name, token in (("OWNER_TOKEN", owner_token), ("BRIDGE_TOKEN", bridge_token)):
        if token and len(token) < SHORT_TOKEN:
            note("warning", TOKENS, f"{name} is short. Use a long random one: python -c \"import secrets; print(secrets.token_urlsafe(32))\"")

    # --- phone -------------------------------------------------------------------------------
    phone = settings.phone
    if not phone.validate_signature:
        note("warning", PHONE, "phone.validate_signature is off: anyone who finds this server can pose as any caller. Fine for local testing only.")
    elif _env("TWILIO_AUTH_TOKEN"):
        note("ok", PHONE, "TWILIO_AUTH_TOKEN is set (verifying that phone calls come from Twilio).")
    else:
        note("warning", PHONE, "TWILIO_AUTH_TOKEN isn't set, so phone calls will be refused. Skip this if you don't use the phone channel.")
    if phone.validate_signature and not phone.public_base_url:
        note("warning", PHONE, "phone.public_base_url isn't set. Twilio's signature check then depends on your proxy passing the original address through; set it to the public https address Twilio calls.")
    if phone.voicemail.enabled:
        note("ok", PHONE, "Voicemail is on for calls the agent can't take or finish.")
    else:
        note("warning", PHONE, "phone.voicemail.enabled is off: a call the agent can't take or finish is just hung up on.")

    # --- hearing about it ----------------------------------------------------------------------
    if settings.notify.webhook_url:
        note("ok", NOTIFY, "Notifications are on (notify.webhook_url).")
    else:
        note("warning", NOTIFY, "notify.webhook_url isn't set, so nothing is pushed to you: messages, voicemail and failures are only saved for you to look up (`voiceagentme messages`, `voiceagentme calls`).")
    return found


def problems(findings: list[Finding]) -> list[Finding]:
    return [f for f in findings if f.level == "problem"]


def report(findings: list[Finding], *, show_ok: bool = True) -> str:
    labels = {"problem": "PROBLEM", "warning": "warning", "ok": "ok"}
    lines = [f"{labels[f.level]:>8}  {f.text}" for f in findings if show_ok or f.level != "ok"]
    return "\n".join(lines)


def _env(name: str) -> str:
    return os.environ.get(name, "").strip()
