"""Configuration: `config/agent.yaml` holds behavior, `.env` holds secrets.

Every field has a default, so a minimal config only needs your name. Unknown keys are
rejected, so a typo in the YAML fails loudly instead of being silently ignored.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated, Literal

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field

from .knowledge.tiers import Tier

DEFAULT_CONFIG_PATH = Path("config/agent.yaml")

TierField = Annotated[Tier, BeforeValidator(Tier.parse)]
Effort = Literal["low", "medium", "high", "xhigh", "max"]


class ConfigError(RuntimeError):
    """Raised when something the user has to set is missing or invalid."""


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class OwnerConfig(_Model):
    name: str = "Your Name"
    # What people call you on the phone ("Alex" for "Alexandra Smith").
    short_name: str | None = None
    # IANA zone used to tell the agent your local time ("America/Chicago").
    timezone: str = "UTC"
    # Optional notes in your own words on how you talk. Added to the persona as-is.
    speaking_style: str = ""
    # Your real number, for live transfers on urgent phone calls (E.164, "+15551234567").
    # Must not forward back to this agent, or calls would loop.
    transfer_number: str | None = None

    @property
    def first_name(self) -> str:
        return self.short_name or self.name.split()[0]


class LLMConfig(_Model):
    # Model for live calls. Smaller models (claude-sonnet-5-5, claude-haiku-5-5)
    # answer faster; Opus is the best at sounding like you and judging what to share.
    model: str = "claude-opus-5-5"
    # Reasoning effort for live calls. "low" keeps replies quick.
    effort: Effort = "low"
    # Includes thinking tokens, so leave headroom even though spoken replies are short.
    max_tokens: int = 4096
    # Lifetime of the cached persona prompt. "5m" is cheaper; "1h" helps if calls
    # often come 5-60 minutes apart. Each call also pre-warms the cache on connect.
    cache_ttl: Literal["5m", "1h"] = "5m"
    prewarm: bool = True
    # If Claude declines a turn, retry it on a fallback model instead of going silent.
    refusal_fallback: bool = True


class KnowledgeConfig(_Model):
    # Folder with your context documents (.md, .txt, .pdf, .docx).
    source_dir: Path = Path("me")
    # Where distilled profiles and token counts are cached.
    cache_dir: Path = Path(".cache/knowledge")
    # Tier for content you haven't marked. "contacts" means unknown callers only hear
    # what you explicitly mark public.
    default_tier: TierField = Tier.CONTACTS
    # If a caller's allowed notes fit under this many tokens, all of them go into the
    # (cached) prompt. Above it, the agent gets a distilled profile plus retrieval.
    full_context_max_tokens: int = 60_000
    # Retrieval chunk size, in approximate tokens.
    chunk_tokens: int = 350
    # In retrieval mode, add the best-matching excerpts to each caller turn
    # automatically, which saves a tool round trip.
    auto_retrieve: bool = True
    retrieve_k: int = 4
    # Distill a per-tier profile of you with Claude during `voiceagentme ingest`.
    distill: bool = True
    distill_model: str = "claude-opus-5-5"
    distill_effort: Effort = "high"


class STTConfig(_Model):
    provider: Literal["deepgram"] = "deepgram"
    model: str = "nova-3"
    language: str = "en"


class TTSConfig(_Model):
    provider: Literal["cartesia", "elevenlabs"] = "cartesia"
    # The voice to speak with. Clone your own voice in Cartesia or ElevenLabs and
    # put its ID here to sound like you.
    voice_id: str = ""
    model: str | None = None


class VoiceConfig(_Model):
    stt: STTConfig = Field(default_factory=STTConfig)
    tts: TTSConfig = Field(default_factory=TTSConfig)
    # Spoken while a lookup runs in retrieval mode. Empty list = stay silent.
    thinking_fillers: list[str] = Field(default_factory=lambda: ["One sec.", "Hmm, let me think."])
    # Hang up politely after this long, whatever is happening. Caps cost.
    max_call_minutes: int = 15
    # Seconds of caller silence before "Are you still there?"; a second silence ends the call.
    idle_seconds: float = 12.0


class GreetingsConfig(_Model):
    # {owner} is your first name, {caller} the caller's first name.
    unknown: str = "Hey, this is {owner}. Who's calling?"
    known: str = "Hey {caller}! What's up?"
    # Used instead when policy.disclosure is "upfront".
    upfront_unknown: str = (
        "Hi, you've reached {owner}'s AI. I can answer for {owner} or take a message. "
        "Who's calling?"
    )
    upfront_known: str = "Hey {caller}, it's {owner}'s AI picking up. What's up?"


class PolicyConfig(_Model):
    # on_request: speak as you; if someone sincerely asks whether they're talking to
    #             a person or an AI, say it's an AI. Never denies it.
    # upfront:    also say it in the greeting.
    disclosure: Literal["on_request", "upfront"] = "on_request"


class VoicemailConfig(_Model):
    # When the agent can't take or finish a phone call, Twilio itself offers the caller
    # voicemail. That works even while the speech providers or Claude are down.
    enabled: bool = True
    # Spoken by Twilio's voice, not yours. {owner} is your first name.
    prompt: str = "Sorry, {owner} can't take your call right now. Please leave a message after the beep."
    thanks: str = "Thanks. Your message has been saved. Goodbye."
    # Twilio voice and language for those two lines, e.g. "Polly.Joanna-Neural" and "en-US".
    # Empty: your Twilio account's defaults.
    voice: str = ""
    language: str = ""
    max_seconds: int = 120


class PhoneConfig(_Model):
    # Public HTTPS URL Twilio reaches this server on, e.g. "https://abc123.ngrok.app".
    # Used to build the media-stream URL and to validate Twilio's signatures.
    public_base_url: str | None = None
    validate_signature: bool = True
    # Caller ID can be spoofed. Callers whose number isn't carrier-verified
    # (STIR/SHAKEN "A" attestation) are capped at this tier.
    unverified_caller_max_tier: TierField = Tier.CONTACTS
    voicemail: VoicemailConfig = Field(default_factory=VoicemailConfig)


class BridgeConfig(_Model):
    # The audio bridge websocket used by the Discord sidecar and the browser page.
    enabled: bool = True
    # Serve the browser test page at /web.
    web_client: bool = True


class ServerConfig(_Model):
    host: str = "0.0.0.0"
    port: int = 8000


class StorageConfig(_Model):
    # One file holds your status, your call history, and the messages people left.
    # To back those up, copy it (or the whole data/ folder).
    path: Path = Path("data/voiceagentme.db")


class NotifyConfig(_Model):
    # Every call also gets a Markdown record here, for reading: transcript, messages
    # taken, summary. The database above is what the app itself uses.
    calls_dir: Path = Path("data/calls")
    # Optional push notifications. Discord/Slack webhook URLs and ntfy.sh topics work.
    webhook_url: str | None = None
    # Which calls trigger a push: "messages" (only when a message was taken),
    # "known_or_messages" (also any call from a contact), or "all".
    # Urgent messages are always pushed immediately, during the call.
    push_on: Literal["messages", "known_or_messages", "all"] = "known_or_messages"
    # Write a short summary of each call with Claude.
    summarize: bool = True


class StatusConfig(_Model):
    # Your live status lines ("Driving to Dallas, back tonight"). See docs/live-context.md.
    # Where versions before the database kept them. Only read once, to bring them over.
    file: Path = Path("data/status.json")
    # Who hears a status line when you don't say.
    default_tier: TierField = Tier.CONTACTS


CalendarDetail = Literal["none", "free_busy", "titles"]


class CalendarDetailConfig(_Model):
    # none: nothing. free_busy: busy times only. titles: event names too
    # (events you mark private in your calendar always show as just "busy").
    public: CalendarDetail = "none"
    contacts: CalendarDetail = "free_busy"
    trusted: CalendarDetail = "titles"


class CalendarConfig(_Model):
    # The calendar itself is the secret iCal address in .env: CALENDAR_ICS_URL
    # (comma-separate several). Without it, the calendar features are off.
    lookahead_days: int = 14
    # Days of schedule put in every call's context (today and tomorrow by default).
    # The agent can look further ahead with its check_calendar tool.
    context_days: int = 2
    refresh_minutes: int = 10
    detail: CalendarDetailConfig = Field(default_factory=CalendarDetailConfig)


class MemoryConfig(_Model):
    # Tell the agent about each caller's recent calls and the messages they left that
    # are still open. (Your own list of messages works either way.)
    enabled: bool = True
    # Where versions before the database kept this. Only read once, to bring it over.
    dir: Path = Path("data/memory")
    max_calls: int = 5
    days: int = 30
    # Only show history when the caller's identity is verified (Discord, carrier-verified
    # caller ID, or the code word), so a spoofed number can't hear someone else's calls.
    require_verified: bool = True


class VoiceChatConfig(_Model):
    # Speaking for you in group voice chats through your own account (`voiceagentme desktop`).
    # It answers when someone says one of these names, plus your first name and short name.
    trigger_names: list[str] = Field(default_factory=list)
    # After it's addressed, how long it keeps listening for follow-ups without your name.
    follow_up_seconds: float = 20.0
    # What a voice chat may hear, unless you pick another with `--as`.
    default_tier: TierField = Tier.CONTACTS
    # Said once when it starts listening, e.g. "Hey, it's Alex's AI. Say my name if you
    # need me." Empty = say nothing.
    announce: str = ""
    # Label speakers ("person 1", "person 2") with Deepgram's diarization, so the agent can
    # follow who said what. It still can't know names.
    label_speakers: bool = True
    # Keep a transcript of each voice chat in data/calls. Off by default: it's your friends'
    # conversation. Messages taken are recorded and pushed either way.
    save_transcripts: bool = False

    def names(self, owner: OwnerConfig) -> list[str]:
        seen: dict[str, str] = {}
        for name in [*self.trigger_names, owner.first_name, owner.name.split()[0]]:
            if name and name.strip() and name.strip().lower() not in seen:
                seen[name.strip().lower()] = name.strip()
        return list(seen.values())


class TroubleConfig(_Model):
    # What a call does when the agent can't hear, think, or speak: a provider is down, a
    # key stopped working. See docs/reliability.md.
    # No answer this many seconds after the caller stops talking counts as a failure.
    answer_timeout_seconds: float = 10.0
    # Said after one failure, to get the caller to repeat.
    say_again: str = "Sorry, I missed that. Could you say it again?"
    # A second failure in a row ends the call. Phone callers go to voicemail
    # (phone.voicemail); on other channels the agent says this first.
    goodbye: str = "Sorry, I'm having technical trouble right now. Please try me again in a bit."


class CodeWordConfig(_Model):
    # The code word itself goes in .env as CODE_WORD. Without it, this feature is off.
    max_attempts: int = 2


class Settings(_Model):
    owner: OwnerConfig = Field(default_factory=OwnerConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    knowledge: KnowledgeConfig = Field(default_factory=KnowledgeConfig)
    voice: VoiceConfig = Field(default_factory=VoiceConfig)
    greetings: GreetingsConfig = Field(default_factory=GreetingsConfig)
    policy: PolicyConfig = Field(default_factory=PolicyConfig)
    phone: PhoneConfig = Field(default_factory=PhoneConfig)
    bridge: BridgeConfig = Field(default_factory=BridgeConfig)
    server: ServerConfig = Field(default_factory=ServerConfig)
    notify: NotifyConfig = Field(default_factory=NotifyConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    status: StatusConfig = Field(default_factory=StatusConfig)
    calendar: CalendarConfig = Field(default_factory=CalendarConfig)
    memory: MemoryConfig = Field(default_factory=MemoryConfig)
    code_word: CodeWordConfig = Field(default_factory=CodeWordConfig)
    trouble: TroubleConfig = Field(default_factory=TroubleConfig)
    voice_chat: VoiceChatConfig = Field(default_factory=VoiceChatConfig)
    contacts_file: Path = Path("config/contacts.yaml")

    # Project root that relative paths resolve against. Set by load_settings().
    root: Path = Field(default=Path("."), exclude=True)

    def path(self, p: Path) -> Path:
        return p if p.is_absolute() else (self.root / p)


def load_settings(path: str | Path | None = None) -> Settings:
    """Load `.env` and the YAML config. Relative paths resolve against the project root."""
    load_dotenv()
    config_path = Path(path or os.environ.get("VOICEAGENTME_CONFIG") or DEFAULT_CONFIG_PATH)
    data = {}
    if config_path.exists():
        data = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    try:
        settings = Settings.model_validate(data)
    except Exception as e:  # pydantic's message already names the bad field
        raise ConfigError(f"Invalid config in {config_path}:\n{e}") from e
    resolved = config_path.resolve()
    settings.root = resolved.parent.parent if resolved.parent.name == "config" else Path.cwd()
    return settings


def env(name: str, purpose: str) -> str:
    """Read a required secret from the environment, with a helpful error if missing."""
    value = os.environ.get(name, "").strip()
    if not value:
        raise ConfigError(f"{name} is not set; it's needed for {purpose}. Add it to your .env file.")
    return value
