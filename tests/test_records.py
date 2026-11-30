"""The call log: every conversation in the database, a Markdown copy to read, and the
`calls` command. Plus bringing in what earlier versions kept as separate files."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from helpers import use

from voiceagentme import checks
from voiceagentme.agent import (
    CallLog,
    CallSession,
    ContactBook,
    Notifier,
    simulated_caller,
)
from voiceagentme.agent.after.records import render
from voiceagentme.agent.callers import ContactsFile
from voiceagentme.agent.database import open_store
from voiceagentme.agent.live import LiveContext
from voiceagentme.cli import main
from voiceagentme.config import Settings
from voiceagentme.knowledge import KnowledgeBase, Tier
from voiceagentme.storage import StorageError, Store

EXAMPLE = Path(__file__).resolve().parents[1] / "me" / "about-me.example.md"
NOW = datetime(2026, 11, 27, 18, 0, tzinfo=UTC)
MOM = "+15551112222"
CONTACTS = ContactsFile.model_validate(
    {"contacts": [{"name": "Elena Rivera", "relationship": "mom", "tier": "trusted", "phones": [MOM]}]}
)


@pytest.fixture
def settings(tmp_path, monkeypatch) -> Settings:
    monkeypatch.delenv("CODE_WORD", raising=False)
    monkeypatch.delenv("CALENDAR_ICS_URL", raising=False)
    (tmp_path / "me").mkdir()
    (tmp_path / "me" / "about-me.md").write_text(EXAMPLE.read_text())
    s = Settings.model_validate({"owner": {"name": "Alex Rivera", "timezone": "America/Chicago"}, "notify": {"summarize": False}})
    s.root = tmp_path
    return s


@pytest.fixture
def kb(settings) -> KnowledgeBase:
    return KnowledgeBase.load(settings)


@pytest.fixture
def book() -> ContactBook:
    return ContactBook(CONTACTS)


def a_call_from_mom(settings, kb, book, *, call_id="CA9f2c41d07a3b", days_ago=1) -> CallSession:
    live = LiveContext(settings, contacts=lambda: book)
    session = CallSession(settings, kb, book.identify_phone(MOM, stir_verstat="TN-Validation-Passed-A"), live=live, call_id=call_id)
    session.started_at = NOW - timedelta(days=days_ago)
    session.ended_at = session.started_at + timedelta(seconds=130)
    use(session, "take_message", {"message": "Is Sunday dinner still on?", "urgency": "normal"})
    session.transcript = [("agent", "Hey Elena! What's up?"), ("caller", "Is Sunday dinner still on?"), ("agent", "I'll check and get back to you.")]
    return session


# --- one record, kept twice -------------------------------------------------------------------


def test_a_call_is_kept_in_the_database_and_as_a_page_to_read(settings, kb, book):
    log = CallLog(settings)
    session = a_call_from_mom(settings, kb, book)
    call = log.save(session, "Elena asked whether Sunday dinner is still on.")

    page = log.copy_of(call)
    assert page.is_relative_to(settings.root / "data" / "calls") and page.name.endswith("-elena-rivera-CA9f2c41d07a3b.md")
    kept = log.find("CA9f2c41d07a3b")
    assert kept == call  # what went in is what comes out, message handles included
    assert (kept.caller_name, kept.channel, kept.tier, kept.kind, kept.duration_seconds) == ("Elena Rivera", "phone", "trusted", "call", 130)
    assert kept.remembered and not kept.test and kept.summary.startswith("Elena asked")
    assert kept.turns[1] == ("caller", "Is Sunday dinner still on?")
    # The page is written from the same record, so the two can't tell different stories.
    assert page.read_text() == render(kept) == log.text(kept)
    assert "**Elena:** Is Sunday dinner still on?" in page.read_text() and "## Summary" in page.read_text()

    page.unlink()  # the page is only a copy: lose it, and the record can still be read
    assert log.text(log.find("CA9f2c41")) == render(kept)


def test_deleting_a_call_removes_the_record_and_its_page(settings, kb, book):
    log = CallLog(settings)
    keep = log.save(a_call_from_mom(settings, kb, book, call_id="keep"), "Stays.")
    gone = log.save(a_call_from_mom(settings, kb, book, call_id="gone", days_ago=2), "Goes.")
    assert log.copy_of(gone).exists() and len(log.open_messages()) == 2

    assert log.delete("gone").id == "gone" and log.delete("gone") is None
    assert not log.copy_of(gone).exists() and log.copy_of(keep).exists()
    assert [c.id for c in log.recent()] == ["keep"] and len(log.open_messages()) == 1
    # And the agent no longer brings it up.
    context = CallSession(settings, kb, book.identify_phone(MOM, stir_verstat="TN-Validation-Passed-A"),
                          live=LiveContext(settings, contacts=lambda: book), now=NOW).call_context  # fmt: skip
    assert "Stays." in context and "Goes." not in context


# --- when the database can't be used ----------------------------------------------------------


def broken_store(settings) -> Store:
    path = settings.root / "not-a-database.db"
    path.write_text("this is not a database")
    return Store(path)


def test_a_call_is_not_lost_when_the_database_cannot_be_written(settings, kb, book, monkeypatch):
    pushed = []
    monkeypatch.setattr(Notifier, "_push", lambda self, title, body: pushed.append((title, body)))
    notifier = Notifier(settings)
    notifier.calls.store = broken_store(settings)

    for call_id in ("c1", "c2"):
        page = notifier.call_finished(a_call_from_mom(settings, kb, book, call_id=call_id))
        assert "Is Sunday dinner still on?" in page.read_text()  # the readable copy was still written
    titles = [title for title, _ in pushed]
    assert titles.count("VoiceagentMe has a problem") == 1  # told once, not once per call
    problem = next(body for title, body in pushed if title == "VoiceagentMe has a problem")
    assert "aren't being saved to the database" in problem and "data/calls" in problem
    assert titles.count("Call from Elena Rivera (phone)") == 2  # and the usual notification still went out for each


def test_a_call_is_still_logged_when_its_page_cannot_be_written(settings, kb, book, monkeypatch):
    pushed = []
    monkeypatch.setattr(Notifier, "_push", lambda self, title, body: pushed.append((title, body)))
    (settings.root / "data").mkdir()
    (settings.root / "data" / "calls").write_text("a file where the folder should be")

    notifier = Notifier(settings)
    notifier.call_finished(a_call_from_mom(settings, kb, book, call_id="c1"))
    assert notifier.calls.find("c1").turns[1] == ("caller", "Is Sunday dinner still on?")  # the database has all of it
    assert [m.text for m in notifier.calls.open_messages()] == ["Is Sunday dinner still on?"]
    assert "# Call from Elena Rivera (phone)" in notifier.calls.text(notifier.calls.find("c1"))  # and can still show it
    assert any("Markdown copies of your calls can't be written" in body for _, body in pushed)


def test_calls_are_answered_without_live_context_when_the_database_cannot_be_read(settings, kb, book):
    live = LiveContext(settings, contacts=lambda: book, store=broken_store(settings))
    session = CallSession(settings, kb, book.identify_phone(MOM, stir_verstat="TN-Validation-Passed-A"), live=live, now=NOW)
    assert "Elena Rivera (your mom)" in session.call_context  # who's calling comes from contacts, not the database
    assert "Your current status" not in session.call_context and "recent calls" not in session.call_context
    with pytest.raises(StorageError):  # your own commands don't pretend, though: they say what's wrong
        live.status.set("Busy", Tier.PUBLIC)


# --- coming from the files earlier versions kept ------------------------------------------------


def old_files(settings) -> None:
    data = settings.root / "data"
    (data / "memory").mkdir(parents=True)
    (data / "calls" / "2026-11-20").mkdir(parents=True)
    (data / "calls" / "2026-11-20" / "120000-elena-rivera-oldcall1.md").write_text("# Call from Elena Rivera (phone)\n\nThe old page.\n")
    (data / "status.json").write_text(json.dumps({"lines": {
        "contacts": {"text": "Driving to Dallas", "set_at": "2026-11-27T17:00:00+00:00", "expires_at": "2099-01-01T00:00:00+00:00"},
        "family": {"text": "At the hospital", "set_at": "2026-11-27T17:30:00+00:00", "expires_at": None},
        "nonsense": {"text": "skipped"},
    }}))  # fmt: skip
    (data / "memory" / "contact_elena-rivera.json").write_text(json.dumps({
        "key": "contact:elena-rivera", "name": "Elena Rivera",
        "calls": [
            {"id": "oldcall1", "at": "2026-11-20T18:00:00+00:00", "channel": "phone", "summary": "Asked about the garden.",
             "messages": [{"id": "a1b2c3", "text": "Call me about the garden", "urgency": "normal", "callback": MOM, "done": False}]},
            {"id": "oldcall2", "at": "2026-11-25T18:00:00+00:00", "channel": "discord", "summary": "Left a message: Dinner Sunday?",
             "messages": [{"id": "d4e5f6", "text": "Dinner Sunday?", "urgency": "low", "callback": "", "done": True}]},
            {"at": "not a date"},
        ],
    }))  # fmt: skip
    (data / "memory" / "phone_+15557778888.json").write_text(json.dumps({
        "key": "phone:+15557778888", "name": "unknown caller (+15557778888), not in your contacts",
        "calls": [{"id": "oldcall3", "at": "2026-11-26T18:00:00+00:00", "channel": "phone", "summary": "A recruiter called.",
                   "messages": [{"id": "0a0b0c", "text": "Design director role", "urgency": "low", "callback": "+15557778888", "done": False,
                                 "link": "https://example.com/v.mp3"}]}],
    }))  # fmt: skip
    (data / "memory" / "broken.json").write_text("{ not json")


def test_older_files_are_brought_into_the_database_once(settings, kb, book):
    old_files(settings)
    live = LiveContext(settings, contacts=lambda: book)
    log = CallLog(settings)

    # Your status is where you left it.
    assert live.status.for_caller(Tier.CONTACTS, NOW).text == "Driving to Dallas"
    assert live.status.for_caller(Tier.TRUSTED, NOW).text == "At the hospital"
    # Your open messages are still open, under the handles you knew them by, and the done one is still done.
    listed = log.open_messages()
    assert [(m.id, m.caller, m.text) for m in listed] == [
        ("a1b2c3", "Elena Rivera", "Call me about the garden"),
        ("0a0b0c", "unknown caller (+15557778888), not in your contacts", "Design director role"),
    ]
    assert listed[1].link == "https://example.com/v.mp3" and listed[0].callback == MOM
    # The agent still knows what it and Mom talked about.
    context = CallSession(settings, kb, book.identify_phone(MOM, stir_verstat="TN-Validation-Passed-A"), live=live, now=NOW).call_context
    assert "discord: Left a message: Dinner Sunday?" in context and "phone: Asked about the garden." in context
    assert '"Call me about the garden" (left Friday, November 20)' in context
    # Old calls are listed, and reading one shows the page that was written for it back then.
    assert [c.id for c in log.recent()] == ["oldcall3", "oldcall2", "oldcall1"]
    assert "The old page." in log.text(log.find("oldcall1"))
    assert "recorded by an earlier version" in log.text(log.find("oldcall2"))  # no page for this one: rebuilt from what's known

    # Nothing was deleted, and it isn't read again: changing the old file changes nothing now.
    (settings.root / "data" / "status.json").write_text(json.dumps({"lines": {"public": {"text": "Stale", "set_at": "2026-11-27T17:00:00+00:00"}}}))
    log.mark_done(["a1b2c3"])
    assert LiveContext(settings, contacts=lambda: book).status.for_caller(Tier.PUBLIC, NOW) is None
    assert [m.id for m in CallLog(settings).open_messages()] == ["0a0b0c"]
    assert (settings.root / "data" / "memory" / "contact_elena-rivera.json").exists()


def test_a_fresh_setup_has_nothing_to_bring_in(settings):
    store = open_store(settings)
    assert store.status() == [] and store.calls() == []
    assert not (settings.root / "data" / "calls").exists()


# --- the command line -----------------------------------------------------------------------------


@pytest.fixture
def project(tmp_path, monkeypatch, kb, book, settings):
    """A project folder with a few calls in it, and a way to run commands there."""
    (tmp_path / "config").mkdir()
    config = tmp_path / "config" / "agent.yaml"
    config.write_text("owner:\n  name: Alex Rivera\n  timezone: America/Chicago\nnotify:\n  summarize: false\n")
    log = CallLog(settings)
    log.save(a_call_from_mom(settings, kb, book, call_id="CA9f2c41d07a3bffff", days_ago=2), "Elena asked whether Sunday dinner is still on.")
    log.save(a_call_from_mom(settings, kb, book, call_id="CA9f2c41d07a3b0000", days_ago=1), "Elena called about the plumber.")
    stranger = CallSession(settings, kb, book.identify_phone("+15557778888"), call_id="b7e1")
    stranger.started_at = NOW
    stranger.fail("Claude isn't answering")
    stranger.finish([("caller", "Hello? Is this the hardware store?")])
    log.save(stranger)
    trying = CallSession(settings, kb, simulated_caller(Tier.PUBLIC, channel="web"), call_id="t35t")
    trying.started_at = NOW + timedelta(minutes=5)
    trying.finish([])
    log.save(trying)
    return lambda *args: main(["--config", str(config), *args])


def test_calls_command_lists_searches_shows_and_deletes(project, capsys, settings):
    project("calls")
    out = capsys.readouterr().out
    lines = out.splitlines()
    assert lines[0].startswith("t35t  Fri Nov 27 12:05  an unknown caller (web), ") and lines[0].endswith("[test call]")  # newest first, in your time zone
    assert "b7e1  Fri Nov 27 12:00  +15557778888 (phone), " in out and "    Problem: Claude isn't answering" in out
    assert "CA9f2c41d07a  Thu Nov 26 12:00  Elena Rivera (phone), 2m 10s: caller hung up  [1 message, 1 open]" in out
    assert "    Elena called about the plumber." in out

    project("calls", "--limit", "1")
    assert capsys.readouterr().out.count("(phone)") == 0  # only the newest: the test call

    project("calls", "--search", "PLUMBER")  # in a summary
    out = capsys.readouterr().out
    assert "plumber" in out and "Sunday dinner" not in out and "hardware" not in out
    project("calls", "--search", "hardware store")  # in what was said
    assert capsys.readouterr().out.startswith("b7e1  ")
    project("calls", "--search", "zebra")
    assert "No calls mention 'zebra'." in capsys.readouterr().out

    project("calls", "--show", "b7")  # the start of an ID is enough when it's the only one
    shown = capsys.readouterr().out
    assert "# Call from +15557778888 (phone)" in shown and "**Caller:** Hello? Is this the hardware store?" in shown
    with pytest.raises(SystemExit):
        project("calls", "--show", "CA9f2c41d07a")  # the two calls from Mom both start this way
    err = capsys.readouterr().err
    assert "2 calls have an ID starting 'CA9f2c41d07a'" in err and "CA9f2c41d07a3bffff" in err
    with pytest.raises(SystemExit):
        project("calls", "--show", "nope")
    assert "No call has an ID starting 'nope'" in capsys.readouterr().err

    log = CallLog(settings)
    page = log.copy_of(log.find("CA9f2c41d07a3bffff"))
    project("calls", "--delete", "CA9f2c41d07a3bf")
    assert "Deleted the call from Elena Rivera on Wed Nov 25 12:00: its record, what was said and 1 message." in capsys.readouterr().out
    assert not page.exists() and log.find("CA9f2c41d07a3bffff") is None and len(log.recent()) == 3
    project("messages")
    out = capsys.readouterr().out
    assert out.count("Is Sunday dinner still on?") == 1  # the deleted call's message went with it


def test_calls_command_on_an_empty_log(tmp_path, capsys):
    (tmp_path / "config").mkdir()
    config = tmp_path / "config" / "agent.yaml"
    config.write_text("owner:\n  name: Alex Rivera\n")
    main(["--config", str(config), "calls"])
    assert "No calls recorded yet." in capsys.readouterr().out
    main(["--config", str(config), "messages"])
    assert "No open messages." in capsys.readouterr().out


def test_setup_check_covers_the_database(settings):
    found = checks.check_setup(settings, areas=(checks.DATA,))
    assert [(f.level, f.area) for f in found] == [("ok", checks.DATA)] and "voiceagentme.db" in found[0].text

    settings.storage.path = Path("data/calls-are-here/app.db")
    (settings.root / "data").mkdir(exist_ok=True)
    (settings.root / "data" / "calls-are-here").write_text("a file where the folder should be")
    [finding] = checks.check_setup(settings, areas=(checks.DATA,))
    assert finding.level == "warning"  # calls still work without it, so it doesn't stop the server
    assert "Can't open the database" in finding.text and "Calls will still be answered" in finding.text
