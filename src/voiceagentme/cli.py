"""Command line: `voiceagentme ingest | inspect | chat | check | serve | desktop | status | messages | calls | calendar`."""

from __future__ import annotations

import argparse
import sys

from loguru import logger

from .checks import ALL_AREAS, VOICE, YOU, check_setup, problems, report
from .config import ConfigError, Settings, load_settings
from .knowledge.tiers import CALLER_TIERS, Tier
from .logs import setup_logging


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="voiceagentme", description="A voice agent that answers your calls as you.")
    parser.add_argument("--config", help="Path to agent.yaml (default: config/agent.yaml)")
    parser.add_argument("-v", "--verbose", action="store_true", help="Debug logging")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("ingest", help="Read me/, count tokens, and distill your per-tier profiles with Claude")
    p.add_argument("--no-distill", action="store_true", help="Skip profile distillation (no model calls for it)")
    p.add_argument("--no-count", action="store_true", help="Skip exact token counting")
    p.set_defaults(func=cmd_ingest)

    p = sub.add_parser("inspect", help="Show how your documents were split into tiers, and what each caller gets")
    p.add_argument("--prompt", metavar="TIER", help="Print the full system prompt for a caller tier")
    p.add_argument("--kind", default="call", help="Conversation type for --prompt: call or voice_chat (default: call)")
    p.add_argument("--search", metavar="QUERY", help="Try a retrieval query")
    p.add_argument("--tier", default="trusted", help="Tier for --search (default: trusted)")
    p.set_defaults(func=cmd_inspect)

    p = sub.add_parser("chat", help="Talk to your agent in the terminal, as a caller of some tier")
    who = p.add_mutually_exclusive_group()
    who.add_argument("--as", dest="as_tier", metavar="TIER", help="Simulate a caller at this tier: public, contacts, trusted (default: trusted)")
    who.add_argument("--caller", metavar="NAME", help="Pretend to be this person from contacts.yaml")
    who.add_argument("--phone", metavar="NUMBER", help="Pretend to call from this number")
    p.add_argument("--kind", default="call", help="Conversation type to try: call or voice_chat (default: call)")
    p.add_argument("--record", action="store_true", help="Write a call record and send notifications, like a real call")
    p.set_defaults(func=cmd_chat)

    p = sub.add_parser("check", help="Check that everything needed to take calls is set up (nothing goes online)")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("serve", help="Run the server for phone (Twilio), Discord, and browser calls")
    p.add_argument("--host")
    p.add_argument("--port", type=int)
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("desktop", help="Speak for you in voice chats (Discord, etc.) through your own account (Windows)")
    p.add_argument("--as", dest="as_tier", metavar="TIER", help="What the chat may hear: public, contacts, trusted (default: voice_chat.default_tier)")
    p.add_argument("--no-auto", action="store_true", help="Start with auto-answer off: it only says what you type")
    p.add_argument("--listen", metavar="DEVICE", help="Where you hear the chat (default: your default speakers or headphones)")
    p.add_argument("--speak-into", metavar="DEVICE", default="CABLE Input", help="The virtual cable it speaks into (default: CABLE Input)")
    p.add_argument("--server", metavar="URL", help="Use an agent running elsewhere (ws://host:8000/bridge/ws) instead of starting one")
    p.add_argument("--port", type=int, default=8765, help="Port for the agent it starts (default 8765)")
    p.add_argument("--list-devices", action="store_true", help="List playback devices and exit")
    p.set_defaults(func=cmd_desktop)

    p = sub.add_parser("status", help="Show or set what the agent tells callers you're up to right now")
    p.add_argument("text", nargs="?", help='e.g. "Driving to Dallas, back tonight". Omit to show the current status.')
    when = p.add_mutually_exclusive_group()
    when.add_argument("--for", dest="duration", metavar="DURATION", help="How long it lasts: 30m, 2h, 1d")
    when.add_argument("--until", metavar="TIME", help="When it ends: 18:00, 6pm, tomorrow 9am")
    p.add_argument("--tier", help="Who hears it: public, contacts, trusted (default: status.default_tier)")
    p.add_argument("--clear", action="store_true", help="Clear the status (all tiers, or just --tier)")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("messages", help="List messages callers left that you haven't dealt with")
    p.add_argument("--done", nargs="+", metavar="ID", help="Mark messages done by ID, or `all`")
    p.set_defaults(func=cmd_messages)

    p = sub.add_parser("calls", help="List, search, read, or delete your recorded calls")
    p.add_argument("--search", metavar="TEXT", help="Only calls where this was said, summarized or left as a message, or from this caller")
    p.add_argument("--limit", type=int, default=20, help="How many to list (default 20)")
    one = p.add_mutually_exclusive_group()
    one.add_argument("--show", metavar="ID", help="Print one call's full record")
    one.add_argument("--delete", metavar="ID", help="Remove one call for good: its record, what was said, and its messages")
    p.set_defaults(func=cmd_calls)

    p = sub.add_parser("calendar", help="Show what each kind of caller sees of your calendar")
    p.add_argument("--days", type=int, default=2, help="How many days, starting today (default 2)")
    p.set_defaults(func=cmd_calendar)

    args = parser.parse_args(argv)
    setup_logging("DEBUG" if args.verbose else "INFO")
    try:
        settings = load_settings(args.config)
        args.func(args, settings)
    except ConfigError as e:
        print(f"Config problem: {e}", file=sys.stderr)
        sys.exit(2)
    except ImportError as e:
        print(f"Missing dependency: {e}\nFor calls, install the voice extra: pip install -e '.[voice]'", file=sys.stderr)
        sys.exit(2)
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as e:
        if type(e).__name__ == "AuthenticationError" or "Could not resolve authentication method" in str(e):
            print("No working Claude credentials. Set ANTHROPIC_API_KEY in .env (or run `ant auth login`).", file=sys.stderr)
            sys.exit(2)
        raise


def cmd_ingest(args, settings: Settings) -> None:
    from .knowledge.store import ingest

    kb = ingest(settings, distill=not args.no_distill, count_tokens=not args.no_count)
    _print_summary(kb)


def cmd_inspect(args, settings: Settings) -> None:
    from .knowledge.store import KnowledgeBase

    kb = KnowledgeBase.load(settings)
    if args.prompt:
        from .agent.session import CallSession

        # A throwaway session, so the prompt shows exactly what a conversation would get,
        # including the tools and instructions your setup turns on.
        kind = _kind(args.kind)
        caller = kind.test_caller(settings, _caller_tier(args.prompt))
        print(CallSession(settings, kb, caller, kind=kind, live=_live(settings)).system_prompt)
        return
    if args.search:
        tier = _caller_tier(args.tier)
        results = kb.search(args.search, tier, k=settings.knowledge.retrieve_k)
        if not results:
            print("No matches.")
        for chunk in results:
            print(f"--- [{chunk.tier.value}] {chunk.render()}\n")
        return

    source = settings.path(settings.knowledge.source_dir)
    print(f"Context documents in {source}:")
    for doc in kb.documents:
        tier = (doc.default_tier or settings.knowledge.default_tier).value
        print(f"  {doc.path.as_posix()}  (file tier: {tier})")
    print("\nSections:")
    for section in kb.sections:
        trail = " > ".join(h.title for h in section.headings) or f"(top of {section.doc})"
        print(f"  [{section.tier.value:8}] {trail}  (~{len(section.text) // 4} tokens)")
    print()
    _print_summary(kb)


def cmd_chat(args, settings: Settings) -> None:
    from .agent.callers import ContactBook
    from .agent.chat import main_loop
    from .agent.notify import Notifier
    from .agent.session import CallSession
    from .knowledge.store import KnowledgeBase

    kind = _kind(args.kind)
    if (args.caller or args.phone) and not kind.identifies_caller:
        raise ConfigError(f"In a {kind.name} conversation the agent can't tell who's speaking. Use --as TIER instead.")
    kb = KnowledgeBase.load(settings)
    contacts = ContactBook.load(settings.path(settings.contacts_file))
    if args.caller:
        contact = contacts.find_by_name(args.caller)
        if contact is None:
            raise ConfigError(f"No contact named {args.caller!r} in {settings.contacts_file}")
        caller = contacts.identify_contact(contact, channel="text")
    elif args.phone:
        caller = contacts.identify_phone(
            args.phone,
            stir_verstat="TN-Validation-Passed-A",
            unverified_max_tier=settings.phone.unverified_caller_max_tier,
            owner_name=settings.owner.first_name,
        )
    else:
        caller = kind.test_caller(settings, _caller_tier(args.as_tier) if args.as_tier else None)
    live = _live(settings, contacts)
    if live.calendar:
        live.calendar.refresh()
    # With --record it behaves like a real conversation afterwards: record, memory, pushes.
    notifier = Notifier(settings) if args.record else None
    session = CallSession(settings, kb, caller, kind=kind, live=live, notifier=notifier, channel_can_transfer=True)
    main_loop(settings, session)


def cmd_status(args, settings: Settings) -> None:
    from datetime import UTC, datetime

    from .agent.timefmt import parse_duration, parse_until

    live = _live(settings)
    now = datetime.now(UTC)
    if args.clear:
        tier = Tier.parse(args.tier) if args.tier else None
        live.status.clear(tier)
        print("Status cleared." if tier is None else f"Cleared the {tier.value} status line.")
        return
    if args.text:
        tier = _caller_tier(args.tier) if args.tier else settings.status.default_tier
        try:
            expires = None
            if args.duration:
                expires = now + parse_duration(args.duration)
            elif args.until:
                expires = parse_until(args.until, live.tz, now)
            live.status.set(args.text, tier, expires_at=expires, now=now)
        except ValueError as e:
            raise ConfigError(str(e)) from None
    lines = live.status.current(now)
    if not lines:
        print("No status set. Callers only know what's in your notes and calendar.")
        return
    for tier in CALLER_TIERS:
        if tier in lines:
            print(f"[{tier.value:8}] {lines[tier].describe(live.tz, now).removeprefix('Your current status ')}")
    hears = {t.value: (live.status.for_caller(t, now).text if live.status.for_caller(t, now) else "(nothing)") for t in CALLER_TIERS}
    print("What callers hear: " + "; ".join(f"{t}: {text}" for t, text in hears.items()))


def cmd_messages(args, settings: Settings) -> None:
    log, tz = _call_log(settings)
    if args.done:
        ids = None if args.done == ["all"] else args.done
        count = log.mark_done(ids)
        print(f"Marked {count} message{'s' if count != 1 else ''} done.")
        return
    messages = log.open_messages()
    if not messages:
        print("No open messages.")
        return
    for m in messages:
        callback = f"  (call back: {m.callback})" if m.callback else ""
        link = f"  {m.link}" if m.link else ""
        when = m.at.astimezone(tz).strftime("%a %b %d %H:%M")
        print(f"{m.id}  {when}  [{m.urgency}] {m.caller}: {m.text}{link}{callback}")
    print("\nMark one done with: voiceagentme messages --done <id>   (or --done all)")


SHORT_ID = 12  # enough of a call's ID to tell it from the others, and to type


def cmd_calls(args, settings: Settings) -> None:
    log, tz = _call_log(settings)
    if args.show or args.delete:
        call = _one_call(log, args.show or args.delete)
        if args.show:
            print(log.text(call))
            return
        log.delete(call.id)
        when = call.started_at.astimezone(tz).strftime("%a %b %d %H:%M")
        extra = f" and {len(call.messages)} message{'s' if len(call.messages) != 1 else ''}" if call.messages else ""
        print(f"Deleted the call from {_who(call)} on {when}: its record, what was said{extra}.")
        return

    calls = log.recent(search=args.search, limit=args.limit)
    if not calls:
        print(f"No calls mention {args.search!r}." if args.search else "No calls recorded yet.")
        return
    for call in calls:
        when = call.started_at.astimezone(tz).strftime("%a %b %d %H:%M")
        # A call brought in from an earlier version has no length on record.
        length = f", {call.duration_seconds // 60}m {call.duration_seconds % 60:02d}s" if call.duration_seconds else ""
        notes = ["test call"] if call.test else []
        if call.messages:
            still_open = sum(not m.done for m in call.messages)
            notes.append(f"{len(call.messages)} message{'s' if len(call.messages) != 1 else ''}, {still_open} open")
        print(f"{call.id[:SHORT_ID]}  {when}  {_who(call)} ({call.channel}){length}: {call.outcome}" + (f"  [{'; '.join(notes)}]" if notes else ""))
        if call.problem:
            print(f"    Problem: {call.problem}")
        if call.summary:
            print(f"    {call.summary}")
    print("\nRead one with: voiceagentme calls --show <id>   (--delete <id> removes it for good)")


def _who(call) -> str:
    return call.caller_name or call.caller_id or "an unknown caller"


def _one_call(log, wanted: str):
    call = log.find(wanted)
    if call is None:
        similar = log.similar_ids(wanted)
        if similar:
            raise ConfigError(f"{len(similar)} calls have an ID starting {wanted!r}: {', '.join(similar[:5])}. Give more of it.")
        raise ConfigError(f"No call has an ID starting {wanted!r}. `voiceagentme calls` lists them.")
    return call


def _call_log(settings: Settings):
    from .agent.records import CallLog
    from .agent.timefmt import zone

    return CallLog(settings), zone(settings.owner.timezone)


def cmd_calendar(args, settings: Settings) -> None:
    from datetime import UTC, datetime

    live = _live(settings)
    if live.calendar is None:
        raise ConfigError("No calendar connected. Put your calendar's secret iCal link in .env as CALENDAR_ICS_URL.")
    if not live.calendar.refresh() and live.calendar.last_error:
        print(f"(Couldn't fetch everything, showing cached copies: {live.calendar.last_error})\n")
    now = datetime.now(UTC)
    for tier in CALLER_TIERS:
        detail = live.calendar_detail(tier)
        print(f"== {tier.value} callers ({detail}) ==")
        print(live.calendar.describe(detail, now.astimezone(live.tz).date(), args.days, now))
        print()


def _live(settings: Settings, contacts=None):
    from .agent.callers import ContactBook
    from .agent.live import LiveContext

    book = contacts or ContactBook.load(settings.path(settings.contacts_file))
    return LiveContext(settings, contacts=lambda: book)


def cmd_desktop(args, settings: Settings) -> None:
    import asyncio
    import os
    import secrets

    from .desktop.audio import AudioDeviceError, DesktopAudio
    from .desktop.client import DesktopClient

    if args.list_devices:
        print("\n".join(DesktopAudio.devices()))
        return
    if settings.owner.name in ("", "Your Name") or settings.owner.first_name.lower() in ("you", "your"):
        raise ConfigError("Set owner.name and owner.short_name in config/agent.yaml first: your name is what wakes the agent.")
    tier = _caller_tier(args.as_tier) if args.as_tier else settings.voice_chat.default_tier
    # This is your own client, so it presents the owner token (see channels/auth.py).
    token = os.environ.get("OWNER_TOKEN", "").strip()
    if args.server and not token:
        raise ConfigError("Set OWNER_TOKEN (the same one the agent uses) to connect to it.")
    if not args.server:
        # The agent runs on this computer: find a missing key now, not in the middle of a chat.
        _ready_or_exit(settings, areas=(VOICE, YOU))
    try:
        audio = DesktopAudio(listen=args.listen, speak_into=args.speak_into)
    except AudioDeviceError as e:
        raise ConfigError(str(e)) from None

    url = args.server
    if not url:
        if not token:  # a private agent on this computer: any token will do
            token = secrets.token_urlsafe(24)
            os.environ["OWNER_TOKEN"] = token
        url = _start_local_agent(settings, args.port)

    names = ", ".join(settings.voice_chat.names(settings.owner))
    print(f"Hearing the chat from:  {audio.listen_name}")
    print(f"Speaking into:          {audio.output_name}  (pick its CABLE Output as your mic in Discord)")
    print(f"Wakes up on:            {names}   |   What the chat may hear: {tier.value}")
    asyncio.run(DesktopClient(url, token, tier=tier.value, audio=audio, auto_answer=not args.no_auto).run())


def _start_local_agent(settings: Settings, port: int) -> str:
    """Run the agent server on this computer in a background thread."""
    import threading
    import time

    import uvicorn

    from .channels.server import create_app

    server = uvicorn.Server(uvicorn.Config(create_app(settings), host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, name="voiceagentme-agent", daemon=True)
    thread.start()
    deadline = time.monotonic() + 60
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            raise ConfigError(f"The agent couldn't start on port {port}. Is something else using it? Try --port.")
        time.sleep(0.1)
    return f"ws://127.0.0.1:{port}/bridge/ws"


def cmd_check(args, settings: Settings) -> None:
    findings = check_setup(settings)
    print(report(findings))
    bad = problems(findings)
    if bad:
        print(f"\n{len(bad)} problem{'s' if len(bad) != 1 else ''} to fix before this can take calls.")
        sys.exit(1)
    print("\nReady to take calls. (This checked that everything is in place, not that each provider accepts your keys: make a test call for that.)")


def _ready_or_exit(settings: Settings, areas: tuple[str, ...] = ALL_AREAS) -> None:
    """Refuse to start something that can't hold a conversation. Better you find out now
    than a caller does."""
    findings = check_setup(settings, areas)
    shown = report(findings, show_ok=False)
    if shown:
        print(shown, file=sys.stderr)
    if problems(findings):
        raise ConfigError("this setup can't take calls yet. Fix the problems above (`voiceagentme check` lists everything).")


def cmd_serve(args, settings: Settings) -> None:
    import uvicorn

    from .channels.server import create_app

    _ready_or_exit(settings)
    app = create_app(settings)
    uvicorn.run(
        app,
        host=args.host or settings.server.host,
        port=args.port or settings.server.port,
        proxy_headers=True,
        forwarded_allow_ips="*",
    )


def _kind(name: str):
    from .agent.conversations import KINDS

    if name not in KINDS:
        raise ConfigError(f"Unknown conversation type {name!r}. Choose from: {', '.join(KINDS)}.")
    return KINDS[name]


def _caller_tier(value: str) -> Tier:
    tier = Tier.parse(value)
    if tier not in CALLER_TIERS:
        raise ConfigError("Callers can be public, contacts, or trusted (private is for notes only).")
    return tier


def _print_summary(kb) -> None:
    limit = kb.settings.knowledge.full_context_max_tokens
    print(f"What each caller gets (full mode up to {limit:,} tokens, retrieval above):")
    print(f"  {'tier':10}{'sections':>9}{'tokens':>10}  {'mode':10}profile")
    for row in kb.summary():
        tokens = f"{row['tokens']:,}" if row["exact"] else f"~{row['tokens']:,}"
        profile = "yes" if row["profile"] else "no"
        print(f"  {row['tier']:10}{row['sections']:>9}{tokens:>10}  {row['mode']:10}{profile}")
    public = kb.view(Tier.PUBLIC)
    if not public.notes.strip():
        logger.warning("Nothing is marked public, so unknown callers only learn your name. Mark a section `<!-- tier: public -->`.")
    if not kb.documents:
        logger.warning("No documents yet: copy me/about-me.example.md to me/about-me.md and make it yours.")


if __name__ == "__main__":
    main()
