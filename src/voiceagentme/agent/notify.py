"""After a call: an optional summary, the call log entry, and push notifications.

The record itself is the call log's job (agent/records.py). Push notifications go to
notify.webhook_url. Discord and Slack incoming-webhook URLs and ntfy.sh topic URLs are
recognized; anything else gets a generic JSON body.

It's also how you hear that something is broken: a call that was cut short by a technical
problem says so in its record and its notification, and `problem()` reports trouble that
has no call to attach to. Repeats of the same problem are held back for a while, so an
outage is one notification, not one per caller.
"""

from __future__ import annotations

import json
import threading
import time
import urllib.request
from pathlib import Path

from loguru import logger

from ..config import Settings
from .records import CallLog, title
from .session import CallSession, TakenMessage

FALLBACK_BETA = "server-side-fallback-2026-07-01"
# How long the same problem stays quiet after you've been told about it once.
PROBLEM_QUIET_SECONDS = 15 * 60

SUMMARY_PROMPT = """\
Summarize this call for {owner} in one to three plain sentences: who called, what they \
wanted, and anything {owner} needs to do. The "agent" lines were spoken by an AI answering \
as {owner}. Output only the summary."""


class Notifier:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.calls = CallLog(settings, on_problem=self.problem)
        self._told: dict[str, float] = {}  # problem -> when you were last told about it
        self._told_lock = threading.Lock()

    def urgent_message(self, session: CallSession, message: TakenMessage) -> None:
        body = f"{message.message}"
        if message.callback_number:
            body += f"\nCall back: {message.callback_number}"
        self._push(f"URGENT message from {message.caller_name}", body)

    def call_finished(self, session: CallSession) -> Path:
        summary = None
        if self.settings.notify.summarize and session.transcript:
            summary = self._summarize(session)
        call = self.calls.save(session, summary)
        path = self.calls.copy_of(call)
        if self._should_push(session):
            self._push(title(call), _push_body(session, summary, path))
        return path

    def problem(self, what: str) -> bool:
        """Tell the owner something is broken that isn't tied to one call. Returns whether
        a notification went out (False: they were told about the same thing recently)."""
        if not self._worth_telling(what):
            return False
        self._push("VoiceagentMe has a problem", what)
        return True

    def _worth_telling(self, problem: str) -> bool:
        now = time.monotonic()
        with self._told_lock:
            last = self._told.get(problem)
            if last is not None and now - last < PROBLEM_QUIET_SECONDS:
                return False
            self._told[problem] = now
            return True

    # --- summary -----------------------------------------------------------------------

    def _summarize(self, session: CallSession) -> str | None:
        try:
            import anthropic

            client = anthropic.Anthropic()
            owner = self.settings.owner.first_name
            transcript = "\n".join(f"{role}: {text}" for role, text in session.transcript)
            messages = "\n".join(f"- ({m.urgency}) {m.caller_name}: {m.message}" for m in session.messages)
            content = f"Caller: {session.caller.display}\n\nTranscript:\n{transcript}"
            if messages:
                content += f"\n\nMessages taken:\n{messages}"
            kwargs = {}
            if self.settings.llm.refusal_fallback:
                kwargs = {"betas": [FALLBACK_BETA], "fallbacks": "default"}
            response = client.beta.messages.create(
                model=self.settings.llm.model,
                max_tokens=2048,
                system=SUMMARY_PROMPT.format(owner=owner),
                messages=[{"role": "user", "content": content}],
                output_config={"effort": "low"},
                **kwargs,
            )
            if response.stop_reason == "refusal":
                return None
            return "".join(b.text for b in response.content if b.type == "text").strip() or None
        except Exception as e:  # a summary is nice to have; never lose the record over it
            logger.warning(f"Couldn't summarize call {session.id}: {e}")
            return None

    # --- push --------------------------------------------------------------------------

    def _should_push(self, session: CallSession) -> bool:
        if session.code_word_failures and not session.verified_by_code_word:
            return True  # someone tried the code word and got it wrong: always worth knowing
        rule = self.settings.notify.push_on
        if rule == "all":
            wanted = True
        elif rule == "messages":
            wanted = bool(session.messages)
        else:
            wanted = bool(session.messages) or session.caller.name is not None
        # A call that failed is worth knowing about whoever it was from, but one
        # notification per problem is enough while it lasts.
        return wanted or bool(session.failure and self._worth_telling(session.failure))

    def _push(self, title: str, body: str) -> None:
        url = self.settings.notify.webhook_url
        if not url:
            return
        headers = {"Content-Type": "application/json", "User-Agent": "voiceagentme"}
        if "discord.com/api/webhooks" in url or "discordapp.com/api/webhooks" in url:
            data = json.dumps({"content": f"**{title}**\n{body}"[:1990]}).encode()
        elif "hooks.slack.com" in url:
            data = json.dumps({"text": f"*{title}*\n{body}"}).encode()
        elif "ntfy" in url:
            data = body.encode()
            headers = {"Title": title.encode("ascii", "ignore").decode(), "User-Agent": "voiceagentme"}
        else:
            data = json.dumps({"title": title, "text": body}).encode()
        try:
            request = urllib.request.Request(url, data=data, headers=headers, method="POST")
            with urllib.request.urlopen(request, timeout=10):
                pass
        except Exception as e:
            logger.warning(f"Push notification failed: {e}")


def _push_body(session: CallSession, summary: str | None, path: Path) -> str:
    parts = []
    if session.failure:
        parts.append(f"Problem: {session.failure}")
    if session.code_word_failures and not session.verified_by_code_word:
        parts.append(f"Warning: the caller got the code word wrong {session.code_word_failures} time(s).")
    if summary:
        parts.append(summary)
    for m in session.messages:
        callback = f" (call back {m.callback_number})" if m.callback_number else ""
        link = f" {m.link}" if m.link else ""
        parts.append(f"[{m.urgency}] {m.caller_name}: {m.message}{link}{callback}")
    if not parts:
        parts.append(f"{session.duration_seconds}s call, no message left.")
    parts.append(f"Record: {path.name}")
    return "\n".join(parts)
