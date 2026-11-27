"""Command line: `voiceagentme ingest | inspect | chat | serve`."""

from __future__ import annotations

import argparse
import sys

from loguru import logger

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
    p.add_argument("--search", metavar="QUERY", help="Try a retrieval query")
    p.add_argument("--tier", default="trusted", help="Tier for --search (default: trusted)")
    p.set_defaults(func=cmd_inspect)

    p = sub.add_parser("chat", help="Talk to your agent in the terminal, as a caller of some tier")
    who = p.add_mutually_exclusive_group()
    who.add_argument("--as", dest="as_tier", metavar="TIER", help="Simulate a caller at this tier: public, contacts, trusted (default: trusted)")
    who.add_argument("--caller", metavar="NAME", help="Pretend to be this person from contacts.yaml")
    who.add_argument("--phone", metavar="NUMBER", help="Pretend to call from this number")
    p.add_argument("--record", action="store_true", help="Write a call record and send notifications, like a real call")
    p.set_defaults(func=cmd_chat)

    p = sub.add_parser("serve", help="Run the server for phone (Twilio), Discord, and browser calls")
    p.add_argument("--host")
    p.add_argument("--port", type=int)
    p.set_defaults(func=cmd_serve)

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
        from .agent.prompt import build_system_prompt

        tier = _caller_tier(args.prompt)
        print(build_system_prompt(settings, kb.view(tier)))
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
    from .agent.callers import ContactBook, simulated_caller
    from .agent.chat import main_loop
    from .agent.session import CallSession
    from .knowledge.store import KnowledgeBase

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
        caller = simulated_caller(_caller_tier(args.as_tier or "trusted"), channel="text")
    session = CallSession(settings, kb, caller, transfer_available=caller.allow_transfer)
    main_loop(settings, session, record=args.record)


def cmd_serve(args, settings: Settings) -> None:
    import uvicorn

    from .channels.server import create_app

    app = create_app(settings)
    uvicorn.run(
        app,
        host=args.host or settings.server.host,
        port=args.port or settings.server.port,
        proxy_headers=True,
        forwarded_allow_ips="*",
    )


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
