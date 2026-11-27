"""Text-mode conversation in the terminal: the same persona, prompt, and tools as a call.

Use it to tune your context documents before wiring up phone or Discord:

    voiceagentme chat --as public      # what a stranger would hear
    voiceagentme chat --caller Jane    # pretend to be a contact from contacts.yaml
"""

from __future__ import annotations

import json
import sys

from loguru import logger

from ..config import Settings
from .notify import Notifier
from .session import CallSession, ToolError, transcript_from_messages

FALLBACK_BETA = "server-side-fallback-2026-07-01"
DIM = "\033[2m"
RESET = "\033[0m"


class TextChat:
    def __init__(self, settings: Settings, session: CallSession, *, record: bool = False, show_usage: bool = True):
        import anthropic

        self.settings = settings
        self.session = session
        self.record = record
        self.show_usage = show_usage
        self.client = anthropic.Anthropic()
        self.notifier = Notifier(settings)
        # The same opening a voice call has: call context, then the greeting already spoken.
        self.messages: list[dict] = [
            {"role": "user", "content": session.call_context},
            {"role": "assistant", "content": session.greeting},
        ]

    def run(self) -> None:
        s = self.session
        print(f"{DIM}Chatting as: {s.caller.display}")
        print(f"Access level: {s.caller.tier.value} | context mode: {s.mode} | model: {self.settings.llm.model}")
        print(f"Type /quit to hang up.{RESET}\n")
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
        """Run the model (and any tools) until it finishes its turn. True = call ended."""
        json_retries = 0
        while True:
            print("them> ", end="", flush=True)
            try:
                with self.client.beta.messages.stream(**self._request_kwargs()) as stream:
                    for event in stream:
                        if event.type == "text":
                            print(event.text, end="", flush=True)
                    response = stream.get_final_message()
            except ValueError:  # tool input JSON the SDK couldn't parse at all; re-issue the turn
                json_retries += 1
                if json_retries > 2:
                    raise
                continue
            print()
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

            results, ended = [], False
            for block in tool_uses:
                try:
                    output, ends_call = self._run_tool(block.name, block.input)
                    results.append({"type": "tool_result", "tool_use_id": block.id, "content": output})
                    ended = ended or ends_call
                except ToolError as e:
                    results.append({"type": "tool_result", "tool_use_id": block.id, "content": str(e), "is_error": True})
                except ValueError as e:  # bad or truncated arguments
                    results.append(
                        {
                            "type": "tool_result",
                            "tool_use_id": block.id,
                            "content": json.dumps({"INVALID_INPUT": str(e)}),
                            "is_error": True,
                        }
                    )
            self.messages.append({"role": "user", "content": results})
            if ended:
                return True

    def _run_tool(self, name: str, args) -> tuple[str, bool]:
        s = self.session
        shown = {**args, "code_word": "***"} if isinstance(args, dict) and "code_word" in args else args
        print(f"{DIM}  [tool: {name} {json.dumps(shown, ensure_ascii=False)}]{RESET}")
        if name == "lookup_about_me":
            query = s.tool(name).validate(args)["query"]
            return s.lookup(query), False
        if name == "take_message":
            message = s.take_message(args)
            if message.urgency == "urgent" and self.record:
                self.notifier.urgent_message(s, message)
            return "Message saved. Briefly confirm to the caller.", False
        if name == "end_call":
            print(f"them> {s.end(args)}")
            print(f"{DIM}  [call ended]{RESET}")
            return "Call ended.", True
        if name == "transfer_call":
            line = s.transfer(args)
            print(f"them> {line}")
            print(f"{DIM}  [would transfer to {s.transfer_to}; ending the chat]{RESET}")
            return "Transferring.", True
        if name == "check_calendar":
            return s.check_calendar(args), False
        if name == "verify_code_word":
            result = s.verify_code_word(args)
            if s.verified_by_code_word:
                print(f"{DIM}  [verified: access is now {s.caller.tier.value}]{RESET}")
            return result, False
        raise ToolError(f"Unknown tool {name}")

    def _wrap_up(self) -> None:
        s = self.session
        s.finish(transcript_from_messages(self.messages))
        for m in s.messages:
            print(f"{DIM}Message taken ({m.urgency}) from {m.caller_name}: {m.message}{RESET}")
        if self.record:
            try:
                path = self.notifier.call_finished(s)
                print(f"{DIM}Call record: {path}{RESET}")
            except Exception as e:
                logger.warning(f"Couldn't write the call record: {e}")


def main_loop(settings: Settings, session: CallSession, **kwargs) -> None:
    if not sys.stdin.isatty():
        logger.warning("stdin isn't a terminal; reading lines from it anyway.")
    TextChat(settings, session, **kwargs).run()
