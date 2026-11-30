"""Live status, calendar, memory across calls, and the code word."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from helpers import use

from voiceagentme.agent import (
    CALL,
    VOICE_CHAT,
    CallLog,
    CallSession,
    ContactBook,
    simulated_caller,
)
from voiceagentme.agent.after import Notifier
from voiceagentme.agent.callers import ContactsFile, voice_chat_caller
from voiceagentme.agent.live import LiveContext, code_word_matches, redact_code_word
from voiceagentme.agent.live.calendar import CalendarSource
from voiceagentme.agent.live.status import StatusBoard
from voiceagentme.agent.timefmt import parse_duration, parse_until, zone
from voiceagentme.agent.tools import TAKE_MESSAGE
from voiceagentme.config import Settings
from voiceagentme.knowledge import KnowledgeBase, Tier
from voiceagentme.storage import Store

EXAMPLE = Path(__file__).resolve().parents[1] / "me" / "about-me.example.md"
CHICAGO = zone("America/Chicago")
NOW = datetime(2026, 11, 27, 18, 0, tzinfo=UTC)  # Friday, noon in Chicago
MOM = "+15551112222"

ICS = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Test//EN
BEGIN:VEVENT
UID:weekly-1
SUMMARY:Design review
DTSTART;TZID=America/Chicago:20261103T140000
DTEND;TZID=America/Chicago:20261103T150000
RRULE:FREQ=WEEKLY;BYDAY=TU,FR
EXDATE;TZID=America/Chicago:20261201T140000
END:VEVENT
BEGIN:VEVENT
UID:allday-1
SUMMARY:Sam's birthday
DTSTART;VALUE=DATE:20261128
DTEND;VALUE=DATE:20261129
TRANSP:TRANSPARENT
END:VEVENT
BEGIN:VEVENT
UID:private-1
SUMMARY:Therapy
CLASS:PRIVATE
DTSTART:20261127T220000Z
DURATION:PT50M
END:VEVENT
BEGIN:VEVENT
UID:cancelled-1
SUMMARY:Cancelled thing
STATUS:CANCELLED
DTSTART:20261127T180000Z
DTEND:20261127T190000Z
END:VEVENT
BEGIN:VEVENT
UID:floating-1
SUMMARY:Dentist
DTSTART:20261130T090000
DTEND:20261130T100000
END:VEVENT
END:VCALENDAR
"""

CONTACTS = ContactsFile.model_validate(
    {
        "owner": {"phones": ["+15550000000"]},
        "contacts": [
            {"name": "Elena Rivera", "relationship": "mom", "tier": "trusted", "phones": [MOM], "discord_ids": ["42"],
             "notes": "Ask how the garden is doing.", "allow_transfer": True},
            {"name": "Priya Shah", "relationship": "coworker", "phones": ["+15553334444"]},
        ],
    }
)


@pytest.fixture
def settings(tmp_path) -> Settings:
    (tmp_path / "me").mkdir()
    (tmp_path / "me" / "about-me.md").write_text(EXAMPLE.read_text())
    s = Settings.model_validate(
        {
            "owner": {"name": "Alex Rivera", "timezone": "America/Chicago", "transfer_number": "+15559990000"},
            "notify": {"summarize": False},
        }
    )
    s.root = tmp_path
    return s


@pytest.fixture
def kb(settings) -> KnowledgeBase:
    return KnowledgeBase.load(settings)


@pytest.fixture
def book() -> ContactBook:
    return ContactBook(CONTACTS)


def live_context(settings, book, monkeypatch, *, code_word=None, calendar=False) -> LiveContext:
    if code_word:
        monkeypatch.setenv("CODE_WORD", code_word)
    else:
        monkeypatch.delenv("CODE_WORD", raising=False)
    monkeypatch.delenv("CALENDAR_ICS_URL", raising=False)
    live = LiveContext(settings, contacts=lambda: book)
    if calendar:
        live.calendar = calendar_source(settings.root / ".cache" / "calendar")
        live.calendar.refresh()
    return live


def calendar_source(cache_dir, fetch=lambda url: ICS) -> CalendarSource:
    return CalendarSource(["webcal://cal.example.com/secret/basic.ics"], tz=CHICAGO, cache_dir=cache_dir, fetch=fetch)


# --- time parsing -------------------------------------------------------------------------


def test_durations_and_times():
    assert parse_duration("30m") == timedelta(minutes=30)
    assert parse_duration("1h30m") == timedelta(hours=1, minutes=30)
    assert parse_duration("2d") == timedelta(days=2)
    assert parse_duration("45") == timedelta(minutes=45)
    with pytest.raises(ValueError):
        parse_duration("soon")
    assert parse_until("6pm", CHICAGO, NOW).astimezone(CHICAGO).hour == 18
    assert parse_until("18:30", CHICAGO, NOW).astimezone(CHICAGO).minute == 30
    assert parse_until("9am", CHICAGO, NOW).astimezone(CHICAGO).day == 28  # 9am already passed today
    assert parse_until("tomorrow 6pm", CHICAGO, NOW).astimezone(CHICAGO).day == 28
    with pytest.raises(ValueError):
        parse_until("13pm", CHICAGO, NOW)


# --- status -------------------------------------------------------------------------------


def test_status_lines_by_tier_and_expiry(tmp_path):
    board = StatusBoard(Store(tmp_path / "app.db"))
    board.set("Busy today", Tier.PUBLIC, now=NOW)
    board.set("At the hospital with Mom, back tonight", Tier.TRUSTED, expires_at=NOW + timedelta(hours=3), now=NOW)

    assert board.for_caller(Tier.PUBLIC, NOW).text == "Busy today"
    assert board.for_caller(Tier.CONTACTS, NOW).text == "Busy today"  # most detailed line they may hear
    assert board.for_caller(Tier.TRUSTED, NOW).text.startswith("At the hospital")
    later = NOW + timedelta(hours=4)
    assert board.for_caller(Tier.TRUSTED, later).text == "Busy today"  # trusted line expired

    reloaded = StatusBoard(Store(tmp_path / "app.db"))  # another process: the server reads it for every call
    line = reloaded.for_caller(Tier.TRUSTED, NOW)
    assert line.describe(CHICAGO, NOW + timedelta(minutes=30)) == (
        "Your current status (set 30 minutes ago, until 3:00 PM): At the hospital with Mom, back tonight"
    )
    assert reloaded.clear(Tier.TRUSTED) == 1
    assert reloaded.for_caller(Tier.TRUSTED, NOW).text == "Busy today"
    with pytest.raises(ValueError):
        board.set("  ", Tier.PUBLIC)
    with pytest.raises(ValueError):
        board.set("secret", Tier.PRIVATE)


# --- calendar -----------------------------------------------------------------------------


def test_calendar_detail_levels(tmp_path):
    cal = calendar_source(tmp_path)
    assert cal.refresh()
    today = NOW.astimezone(CHICAGO).date()

    busy = cal.describe("free_busy", today, 2, NOW)
    assert "Today (Friday, November 27): busy 2:00 PM to 3:00 PM, 4:00 PM to 4:50 PM" in busy
    assert "Design review" not in busy and "Therapy" not in busy
    assert "Tomorrow (Saturday, November 28): nothing on your calendar" in busy  # birthday is marked free
    assert "12:00 PM" not in busy  # the cancelled event is skipped

    titles = cal.describe("titles", today, 2, NOW)
    assert "2:00 PM to 3:00 PM Design review; 4:00 PM to 4:50 PM busy" in titles  # private stays private
    assert "all day: Sam's birthday (marked free)" in titles

    assert "isn't something you share" in cal.describe("none", today, 2, NOW)
    assert "9:00 AM to 10:00 AM Dentist" in cal.check("titles", "2026-11-30", 1, NOW)  # floating time
    assert "nothing on your calendar" in cal.check("titles", "2026-12-01", 1, NOW)  # skipped occurrence
    assert "Design review" in cal.check("titles", "2026-12-04", 1, NOW)
    with pytest.raises(ValueError):
        cal.check("titles", "next friday", 1, NOW)
    with pytest.raises(ValueError):
        cal.check("titles", "2027-06-01", 1, NOW)
    assert cal.urls == ["https://cal.example.com/secret/basic.ics"]


def test_calendar_falls_back_to_cached_copy(tmp_path):
    calendar_source(tmp_path).refresh()

    def offline(url):
        raise OSError("network down")

    cal = calendar_source(tmp_path, fetch=offline)
    assert not cal.refresh()
    assert "secret" not in cal.last_error  # the secret part of the URL never shows up
    assert "Design review" in cal.describe("titles", NOW.astimezone(CHICAGO).date(), 1, NOW)


# --- memory -------------------------------------------------------------------------------


def hang_up(session, summary=None, *, started=None) -> CallLog:
    """End a call and file it, the way the end of a real one does."""
    if started:
        session.started_at = started
    session.finish([])
    log = CallLog(session.settings)
    log.save(session, summary)
    return log


def test_memory_across_channels_and_open_messages(settings, kb, book, monkeypatch):
    live = live_context(settings, book, monkeypatch)
    phone_call = CallSession(settings, kb, book.identify_phone(MOM, stir_verstat="TN-Validation-Passed-A"), live=live)
    use(phone_call, "take_message", {"message": "Is Sunday dinner still on?", "urgency": "normal"})
    log = hang_up(phone_call, "Elena asked whether Sunday dinner is still on.", started=NOW - timedelta(days=1))

    # A day later she calls on Discord: same person, same history.
    discord_call = CallSession(settings, kb, book.identify_platform("discord", "42"), live=live, now=NOW)
    context = discord_call.call_context
    assert "Yesterday at 12:00 PM, phone: Elena asked whether Sunday dinner is still on." in context
    assert '"Is Sunday dinner still on?" (left yesterday)' in context

    [message] = log.open_messages()
    assert message.caller == "Elena Rivera"
    assert log.mark_done([message.id]) == 1
    after = CallSession(settings, kb, book.identify_platform("discord", "42"), live=live, now=NOW).call_context
    assert "You've dealt with the messages they left." in after
    assert log.open_messages() == []


def test_a_call_without_a_summary_is_still_described(settings, kb, book, monkeypatch):
    live = live_context(settings, book, monkeypatch)
    mom = book.identify_phone(MOM, stir_verstat="TN-Validation-Passed-A")
    quick = CallSession(settings, kb, mom, live=live)
    quick.ended_at = NOW - timedelta(days=2) + timedelta(seconds=100)
    quick.started_at = NOW - timedelta(days=2)
    CallLog(settings).save(quick)  # no summary was written (summaries off, or Claude was down)
    left_one = CallSession(settings, kb, mom, live=live)
    use(left_one, "take_message", {"message": "Bring the ladder back", "urgency": "low"})
    hang_up(left_one, started=NOW - timedelta(days=1))

    context = CallSession(settings, kb, mom, live=live, now=NOW).call_context
    assert "Yesterday at 12:00 PM, phone: Left a message: Bring the ladder back" in context
    assert "phone: A call of about 2 minutes; no summary was written." in context


def test_unknown_callers_are_remembered_only_with_a_message(settings, kb, book, monkeypatch):
    live = live_context(settings, book, monkeypatch)
    number = "phone:+15557778888"
    spam = CallSession(settings, kb, book.identify_phone("+15557778888"), live=live)
    log = hang_up(spam, "Car warranty robocall.")
    assert len(log.recent()) == 1  # the call is on record...
    assert live.memory.recent_calls(number, datetime.now(UTC)) == []  # ...but it isn't something the agent brings up
    recruiter = CallSession(settings, kb, book.identify_phone("+15557778888"), live=live)
    use(recruiter, "take_message", {"message": "Design director role, call back", "urgency": "low"})
    hang_up(recruiter, "A recruiter called.")
    assert [m.text for m in log.open_messages()] == ["Design director role, call back"]
    assert [call.summary for call in live.memory.recent_calls(number, datetime.now(UTC))] == ["A recruiter called."]


def test_memory_needs_a_verified_caller(settings, kb, book, monkeypatch):
    live = live_context(settings, book, monkeypatch)
    verified = CallSession(settings, kb, book.identify_phone(MOM, stir_verstat="TN-Validation-Passed-A"), live=live)
    hang_up(verified, "Talked about the garden.", started=NOW - timedelta(days=1))
    assert "garden" in CallSession(settings, kb, book.identify_phone(MOM, stir_verstat="TN-Validation-Passed-A"), live=live, now=NOW).call_context
    spoofable = CallSession(settings, kb, book.identify_phone(MOM, stir_verstat="TN-Validation-Passed-C"), live=live, now=NOW)
    assert "garden" not in spoofable.call_context  # neither the history nor her per-person notes

    later = NOW + timedelta(days=60)
    assert live.memory.recent_calls("contact:elena-rivera", NOW) != []
    assert live.memory.recent_calls("contact:elena-rivera", later) == []  # older than memory.days by then


def test_memory_can_be_turned_off_without_losing_your_messages(settings, kb, book, monkeypatch):
    settings.memory.enabled = False
    live = live_context(settings, book, monkeypatch)
    assert live.memory is None
    mom = book.identify_phone(MOM, stir_verstat="TN-Validation-Passed-A")
    call = CallSession(settings, kb, mom, live=live)
    use(call, "take_message", {"message": "Is Sunday dinner still on?", "urgency": "normal"})
    log = hang_up(call, "Elena asked about dinner.", started=NOW - timedelta(days=1))

    assert "Sunday dinner" not in CallSession(settings, kb, mom, live=live, now=NOW).call_context  # the agent isn't told
    assert [m.text for m in log.open_messages()] == ["Is Sunday dinner still on?"]  # you still are
    settings.memory.enabled = True  # and turning it back on doesn't dig up calls from while it was off
    assert "Sunday dinner" not in CallSession(settings, kb, mom, live=live_context(settings, book, monkeypatch), now=NOW).call_context


def test_messages_from_anyone_real_reach_your_list(settings, kb, book, monkeypatch):
    """A message isn't only worth listing when the caller could be identified."""
    live = live_context(settings, book, monkeypatch)
    message = {"urgency": "normal"}
    blocked = CallSession(settings, kb, book.identify_phone(""), live=live)  # caller ID withheld
    use(blocked, "take_message", {**message, "message": "It's Dana, call me"})
    friends = CallSession(settings, kb, voice_chat_caller(Tier.CONTACTS), kind=VOICE_CHAT, live=live)
    use(friends, "take_message", {**message, "message": "Tell Alex the trip moved to Sunday"})
    trying_it_out = CallSession(settings, kb, simulated_caller(Tier.PUBLIC, channel="web"), live=live)
    use(trying_it_out, "take_message", {**message, "message": "testing, testing"})
    for session in (blocked, friends, trying_it_out):
        log = hang_up(session)

    assert [m.text for m in log.open_messages()] == ["It's Dana, call me", "Tell Alex the trip moved to Sunday"]
    assert [call.test for call in log.recent()].count(True) == 1  # your own test call is on record, marked as one


# --- live context in the call -------------------------------------------------------------


def test_call_context_has_status_schedule_and_is_filtered(settings, kb, book, monkeypatch):
    live = live_context(settings, book, monkeypatch, calendar=True)
    live.status.set("Busy today", Tier.PUBLIC, now=NOW)
    live.status.set("Driving to Dallas, back tonight", Tier.CONTACTS, now=NOW)

    stranger = CallSession(settings, kb, simulated_caller(Tier.PUBLIC, channel="phone"), live=live, now=NOW)
    assert "Your current status (set just now): Busy today" in stranger.call_context
    assert "Your schedule: not shared with this caller." in stranger.call_context

    coworker = CallSession(settings, kb, book.identify_phone("+15553334444"), live=live, now=NOW)
    assert "Driving to Dallas" in coworker.call_context
    assert "busy 2:00 PM to 3:00 PM" in coworker.call_context and "Design review" not in coworker.call_context

    mom = CallSession(settings, kb, book.identify_platform("discord", "42"), live=live, now=NOW)
    assert "Design review" in mom.call_context
    assert mom.system_prompt == CallSession(settings, kb, book.identify_platform("discord", "42"), live=live).system_prompt
    assert "Driving" not in mom.system_prompt  # live context never enters the cached prompt
    assert "check_calendar" in [t.name for t in mom.tools]
    looked_up = use(mom, "check_calendar", {"start_date": "2026-12-04", "days": "1"})
    assert "2:00 PM to 3:00 PM Design review" in looked_up.result and not looked_up.is_error
    assert use(mom, "check_calendar", {"start_date": "tomorrow"}).is_error  # told to use a real date


# --- code word ----------------------------------------------------------------------------


def test_code_word_upgrades_an_unverified_contact(settings, kb, book, monkeypatch):
    live = live_context(settings, book, monkeypatch, code_word="Blue Pineapple")
    live.status.set("Busy", Tier.CONTACTS, now=NOW)
    live.status.set("At Mom's for dinner", Tier.TRUSTED, now=NOW)
    caller = book.identify_phone(MOM, stir_verstat="TN-Validation-Passed-C")  # forwarded, unverified
    session = CallSession(settings, kb, caller, live=live, channel_can_transfer=True, now=NOW)

    assert session.caller.tier is Tier.CONTACTS and session.caller.capped
    assert not session.transfer_available and "garden" not in session.call_context
    assert "ask for the code word" in session.call_context
    assert "code word" in session.system_prompt and "pineapple" not in session.system_prompt.lower()
    assert "pineapple" not in session.call_context.lower()

    assert "not the code word" in use(session, "verify_code_word", {"code_word": "yellow banana"}).result
    briefing = use(session, "verify_code_word", {"code_word": "blue, pineapple!"}).result
    assert session.caller.tier is Tier.TRUSTED and session.verified_by_code_word
    assert "Biscuit" in briefing  # trusted-only notes, now shareable
    assert "Ask how the garden is doing." in briefing
    assert "At Mom's for dinner" in briefing
    assert "Transfer to the real you is now available" in briefing
    assert use(session, "transfer_call", {"reason": "urgent", "message_to_caller": "Hang on"}).say == "Hang on"


def test_code_word_attempts_are_limited(settings, kb, book, monkeypatch):
    live = live_context(settings, book, monkeypatch, code_word="blue pineapple")
    session = CallSession(settings, kb, book.identify_phone(MOM), live=live)
    use(session, "verify_code_word", {"code_word": "one"})
    assert "Don't ask again" in use(session, "verify_code_word", {"code_word": "two"}).result
    locked = use(session, "verify_code_word", {"code_word": "blue pineapple"})  # right, but too late
    assert locked.is_error and "Too many" in locked.result
    assert session.caller.tier is Tier.CONTACTS
    session.finish([])
    assert Notifier(settings)._should_push(session)  # wrong code words are always pushed


def test_code_word_for_an_unknown_number(settings, kb, book, monkeypatch):
    live = live_context(settings, book, monkeypatch, code_word="blue pineapple")
    session = CallSession(settings, kb, book.identify_phone("+15557778888"), live=live)
    assert "ask their name" in use(session, "verify_code_word", {"code_word": "blue pineapple"}).result
    assert session.caller.tier is Tier.PUBLIC
    briefing = use(session, "verify_code_word", {"code_word": "blue pineapple", "claimed_name": "Elena"}).result
    assert session.caller.name == "Elena Rivera" and session.caller.tier is Tier.TRUSTED
    assert "calling from +15557778888" in briefing
    assert "Fieldnote" in briefing  # contacts-tier notes were hidden from the unknown caller too

    owner = CallSession(settings, kb, book.identify_phone("+15557778888"), live=live)
    use(owner, "verify_code_word", {"code_word": "blue pineapple", "claimed_name": "Alex"})
    assert owner.caller.is_owner


def test_code_word_is_redacted_from_records(settings, kb, book, monkeypatch):
    live = live_context(settings, book, monkeypatch, code_word="Blue Pineapple")
    assert code_word_matches(" BLUE  pineapple. ", "blue pineapple")
    assert redact_code_word("it's blue-pineapple, ok?", "Blue Pineapple") == "it's [code word], ok?"
    session = CallSession(settings, kb, book.identify_phone(MOM), live=live)
    use(session, "verify_code_word", {"code_word": "blue pineapple"})
    session.finish([("caller", "Hi it's Mom. The code word is Blue Pineapple."), ("agent", "Hey Mom!")])
    record = Notifier(settings).call_finished(session).read_text()
    assert "Pineapple" not in record and "[code word]" in record
    assert "- Code word: verified" in record
    kept = CallLog(settings).find(session.id)
    assert kept.code_word_verified and ("caller", "Hi it's Mom. The code word is [code word].") in kept.turns
    database = settings.path(settings.storage.path)
    on_disk = b"".join(p.read_bytes() for p in database.parent.glob(database.name + "*"))
    assert b"Pineapple" not in on_disk and b"pineapple" not in on_disk  # nowhere in the database files either


def test_tool_list_follows_the_setup_not_the_caller(settings, kb, book, monkeypatch):
    def names(session):
        return [t.name for t in session.tools]

    plain = live_context(settings, book, monkeypatch)
    assert names(CallSession(settings, kb, simulated_caller(Tier.PUBLIC), live=plain)) == ["take_message", "end_call", "transfer_call"]
    assert names(CallSession(settings, kb, voice_chat_caller(Tier.PUBLIC), kind=VOICE_CHAT, live=plain)) == ["take_message"]

    # Connecting a calendar and setting a code word adds their tools, for every caller alike.
    full = live_context(settings, book, monkeypatch, code_word="blue pineapple", calendar=True)
    settings.knowledge.full_context_max_tokens = 100  # notes too big for the prompt: retrieval mode
    big = KnowledgeBase.load(settings)
    everything = ["lookup_about_me", "take_message", "end_call", "transfer_call", "check_calendar", "verify_code_word"]
    for caller in (simulated_caller(Tier.PUBLIC), book.identify_phone(MOM), book.identify_platform("discord", "42")):
        assert names(CallSession(settings, big, caller, kind=CALL, live=full)) == everything
    # A voice chat has no call to end or transfer, and no code word: you chose its tier.
    assert names(CallSession(settings, big, voice_chat_caller(Tier.TRUSTED), kind=VOICE_CHAT, live=full)) == [
        "lookup_about_me",
        "take_message",
        "check_calendar",
    ]
    with pytest.raises(ValueError):
        TAKE_MESSAGE.validate({"message": "hi", "urgency": "soonish"})


def test_cli_status_messages_calendar(tmp_path, capsys, monkeypatch):
    from voiceagentme.cli import main

    (tmp_path / "config").mkdir()
    config = tmp_path / "config" / "agent.yaml"
    config.write_text("owner:\n  name: Alex Rivera\n  timezone: America/Chicago\n")
    monkeypatch.delenv("CALENDAR_ICS_URL", raising=False)
    run = lambda *args: main(["--config", str(config), *args])  # noqa: E731

    run("status", "Driving to Dallas", "--for", "2h", "--tier", "public")
    out = capsys.readouterr().out
    assert "[public  ] (set just now, until" in out and "public: Driving to Dallas" in out
    run("status", "--clear")
    assert "Status cleared." in capsys.readouterr().out
    run("messages")
    assert "No open messages." in capsys.readouterr().out
    with pytest.raises(SystemExit):
        run("calendar")  # no CALENDAR_ICS_URL
    assert "CALENDAR_ICS_URL" in capsys.readouterr().err
