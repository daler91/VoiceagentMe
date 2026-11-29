"""Text-mode conversation in the terminal: the same persona, prompt, and tools as a live one.

Use it to tune your context documents before wiring up phone or Discord:

    voiceagentme chat --as public            # what a stranger would hear on a call
    voiceagentme chat --caller Jane          # pretend to be a contact from contacts.yaml
    voiceagentme chat --kind voice_chat      # how it behaves in a group voice chat

Tools run through the same `CallSession.run_tool` the voice pipeline uses, so what a tool
does here is what it does on a call.
"""

from __future__ import annotations

import asyncio
import json
import sys

from loguru import logger

from ..config import Settings
from .session import CallSession, transcript_from_messages
from .tools import ToolOutcome

FALLBACK_BETA = "server-side-fallback-2026-07-01"
DIM = "\033[2m"
RESET = "\033[0m"


class TextChat:
    def __init__(self, settings: Settings, session: CallSession, *, show_usage: bool = True):
        import anthropic

        self.settings = settings
        self.session = session
        self.show_usage = show_usage
        self.client = anthropic.Anthropic()
        # The same opening a voice conversation has: the context, then whatever the agent
        # said first (a greeting on a call; usually nothing in a voice chat).
        self.messages: list[dict] = [{"role": "user", "content": session.call_context}]
        if session.greeting:
            self.messages.append({"role": "assistant", "content": session.greeting})

    def run(self) -> None:
        s = self.session
        print(f"{DIM}Chatting as: {s.caller.display}")
        print(f"Conversation: {s.kind.name} | access level: {s.caller.tier.value} | context mode: {s.mode} | model: {self.settings.llm.model}")
        print(f"Type /quit to hang up.{RESET}\n")
        if s.greeting:
            print(f"them> {s.greeting}")
        try:
            while True:
                try:
                    text = input("you>  ").strip()
                except EOFError:
                    break
                if not text:
                    continue
                if text in ("/quit", "/exit", "/hangup"):
                    break
                content = [{"type": "text", "text": text}]
                if note := s.retrieval_note(text):
                    content.append({"type": "text", "text": note})
                self.messages.append({"role": "user", "content": content})
                if self._respond():
                    break
        except KeyboardInterrupt:
            print()
        finally:
            self._wrap_up()

    def _request_kwargs(self) -> dict:
        llm = self.settings.llm
        cache: dict = {"type": "ephemeral"}
        if llm.cache_ttl == "1h":
            cache["ttl"] = "1h"
        kwargs: dict = {
            "model": llm.model,
            "max_tokens": llm.max_tokens,
            # Static persona prompt with its own breakpoint; the top-level cache_control
            # below caches the growing conversation after it.
            "system": [{"type": "text", "text": self.session.system_prompt, "cache_control": cache}],
            "tools": [t.anthropic(eager_input_streaming=True) for t in self.session.tools],
            "messages": self.messages,
            "output_config": {"effort": llm.effort},
            "cache_control": {"type": "ephemeral"},
        }
        if llm.refusal_fallback:
            kwargs.update(betas=[FALLBACK_BETA], fallbacks="default")
        return kwargs

    def _respond(self) -> bool:
        """Run the model (and any tools) until it finishes its turn. True = conversation over."""
        json_retries = 0
        while True:
            print("them> ", end="", flush=True)
            said = []
            try:
                with self.client.beta.messages.stream(**self._request_kwargs()) as stream:
                    for event in stream:
                        if event.type == "text":
                            said.append(event.text)
                            print(event.text, end="", flush=True)
                    response = stream.get_final_message()
            except ValueError:  # tool input JSON the SDK couldn't parse at all; re-issue the turn
                json_retries += 1
                if json_retries > 2:
                    raise
                continue
            print()
            quiet = self.session.kind.quiet_marker
            if quiet and "".join(said).strip() == quiet:
                print(f"{DIM}  [stays quiet: in a live conversation nothing would be said]{RESET}")
            self.messages.append({"role": "assistant", "content": response.content})
            if self.show_usage:
                u = response.usage
                print(
                    f"{DIM}  [tokens: {u.input_tokens} new, {u.cache_read_input_tokens or 0} cached, "
                    f"{u.cache_creation_input_tokens or 0} written to cache, {u.output_tokens} out]{RESET}"
                )
            if response.stop_reason == "refusal":
                print(f"{DIM}  [the model declined to answer this turn]{RESET}")
                return False
            tool_uses = [b for b in response.content if b.type == "tool_use"]
            if not tool_uses:
                return False
            if response.stop_reason == "max_tokens":
                print(f"{DIM}  [reply cut off at max_tokens; skipping its tool call]{RESET}")
                return False

            results, over = [], False
            for block in tool_uses:
                outcome = self._run_tool(block.name, block.input)
                result = {"type": "tool_result", "tool_use_id": block.id, "content": outcome.result}
                if outcome.is_error:
                    result["is_error"] = True
                results.append(result)
                over = over or outcome.ends_conversation
            self.messages.append({"role": "user", "content": results})
            if over:
                return True

    def _run_tool(self, name: str, args) -> ToolOutcome:
        """Run a tool the way a live conversation would, and show what it did."""
        s = self.session
        shown = s.tool(name).redact(args) if s.has_tool(name) else args
        print(f"{DIM}  [tool: {name} {json.dumps(shown, ensure_ascii=False)}]{RESET}")
        tier_before = s.caller.tier
        outcome = asyncio.run(s.run_tool(name, args))
        if outcome.is_error:
            print(f"{DIM}  [not done: {outcome.result}]{RESET}")
        if outcome.say:
            print(f"them> {outcome.say}")
        if s.caller.tier is not tier_before:
            print(f"{DIM}  [verified: access is now {s.caller.tier.value}]{RESET}")
        if outcome.ends_conversation:
            where = f"; a real call would now go to {s.transfer_to}" if s.transfer_to else ""
            print(f"{DIM}  [conversation over: {s.outcome}{where}]{RESET}")
        return outcome

    def _wrap_up(self) -> None:
        s = self.session
        s.finish(transcript_from_messages(self.messages, quiet_marker=s.kind.quiet_marker))
        for m in s.messages:
            print(f"{DIM}Message taken ({m.urgency}) from {m.caller_name}: {m.message}{RESET}")
        if s.notifier and s.worth_recording:
            try:
                path = s.notifier.call_finished(s)
                print(f"{DIM}Call record: {path}{RESET}")
            except Exception as e:
                logger.warning(f"Couldn't write the call record: {e}")


def main_loop(settings: Settings, session: CallSession, **kwargs) -> None:
    if not sys.stdin.isatty():
        logger.warning("stdin isn't a terminal; reading lines from it anyway.")
    TextChat(settings, session, **kwargs).run()
