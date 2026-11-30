"""The one database: status, calls, what was said, and messages."""

import sqlite3
import threading
from datetime import UTC, datetime, timedelta

import pytest

from voiceagentme import storage
from voiceagentme.storage import Call, Message, StatusRow, StorageError, Store

NOW = datetime(2026, 11, 27, 18, 0, tzinfo=UTC)


@pytest.fixture
def store(tmp_path) -> Store:
    return Store(tmp_path / "data" / "app.db")


def call(call_id: str, *, minutes_ago: int = 0, **fields) -> Call:
    return Call(id=call_id, started_at=NOW - timedelta(minutes=minutes_ago), **fields)


def test_nothing_is_written_until_the_database_is_used(tmp_path):
    store = Store(tmp_path / "data" / "app.db")
    assert not (tmp_path / "data").exists()
    assert store.status() == [] and store.calls() == [] and store.open_messages() == []
    assert (tmp_path / "data" / "app.db").exists()
    assert oct((tmp_path / "data" / "app.db").stat().st_mode & 0o777) == "0o600"  # yours alone


def test_status_lines(store):
    store.put_status(StatusRow("public", "Busy today", NOW))
    store.put_status(StatusRow("trusted", "At the hospital", NOW, NOW + timedelta(hours=3)))
    assert {row.tier: row.text for row in store.status()} == {"public": "Busy today", "trusted": "At the hospital"}
    [trusted] = [row for row in store.status() if row.tier == "trusted"]
    assert trusted.set_at == NOW and trusted.expires_at == NOW + timedelta(hours=3)  # times come back as they went in

    store.put_status(StatusRow("public", "Back tomorrow", NOW + timedelta(hours=4)), forget_expired_at=NOW + timedelta(hours=4))
    assert [(row.tier, row.text) for row in store.status()] == [("public", "Back tomorrow")]  # replaced, and the stale line dropped
    assert store.clear_status("trusted") == 0 and store.clear_status("public") == 1
    store.put_status(StatusRow("public", "a", NOW))
    store.put_status(StatusRow("contacts", "b", NOW))
    assert store.clear_status() == 2 and store.status() == []


def test_a_call_comes_back_as_it_was_saved(store):
    saved = store.save_call(
        call(
            "CA123", duration_seconds=95, channel="phone", caller_key="contact:elena-rivera", caller_name="Elena Rivera",
            caller_id="+15551112222", caller="Elena Rivera (your mom)", tier="trusted", tier_note="verified by code word",
            outcome="caller hung up", problem="Claude isn't answering", code_word_verified=True, code_word_failures=1,
            summary="Elena asked about Sunday dinner.", remembered=True, record_path="2026-11-27/120000-elena-CA123.md",
            turns=(("agent", "Hey Elena!"), ("caller", "Is Sunday dinner still on?")),
            messages=(Message("Is Sunday dinner still on?", from_name="Elena", callback="+15551112222"),
                      Message("Left a voicemail.", urgency="urgent", link="https://example.com/r.mp3")),
        )
    )  # fmt: skip
    first, second = saved.messages
    assert len(first.id) == 6 and first.id != second.id  # each message got a handle to refer to it by

    loaded = store.call("CA123")
    assert loaded == saved  # every field, the turns in order, the messages with their handles
    [listed] = store.calls()
    assert listed.messages == saved.messages and listed.turns == ()  # listings don't load what was said
    assert store.call("nope") is None


def test_saving_a_call_again_replaces_it(store):
    store.save_call(call("c1", summary="first", turns=(("caller", "one"), ("agent", "two")), messages=(Message("a"), Message("b"))))
    store.save_call(call("c1", summary="second", turns=(("caller", "three"),), messages=(Message("c"),)))
    loaded = store.call("c1")
    assert loaded.summary == "second" and loaded.turns == (("caller", "three"),)
    assert [m.text for m in loaded.messages] == ["c"] and len(store.calls()) == 1


def test_calls_are_listed_newest_first_and_filtered(store):
    store.save_call(call("old", minutes_ago=60 * 24 * 40, caller_key="contact:elena-rivera", remembered=True))
    store.save_call(call("mom", minutes_ago=30, caller_key="contact:elena-rivera", remembered=True))
    store.save_call(call("spam", minutes_ago=20, caller_key="phone:+15557778888"))
    store.save_call(call("new", minutes_ago=5, caller_key="contact:elena-rivera"))

    assert [c.id for c in store.calls()] == ["new", "spam", "mom", "old"]
    assert [c.id for c in store.calls(limit=2)] == ["new", "spam"]
    assert [c.id for c in store.calls(caller_key="contact:elena-rivera")] == ["new", "mom", "old"]
    assert [c.id for c in store.calls(caller_key="contact:elena-rivera", remembered_only=True)] == ["mom", "old"]
    month = NOW - timedelta(days=30)
    assert [c.id for c in store.calls(caller_key="contact:elena-rivera", remembered_only=True, since=month)] == ["mom"]


def test_search_looks_everywhere_a_person_would(store):
    store.save_call(call("a", minutes_ago=4, summary="Asked about Sunday dinner"))
    store.save_call(call("b", minutes_ago=3, turns=(("caller", "The plumber is coming at 4"),)))
    store.save_call(call("c", minutes_ago=2, messages=(Message("Call the dentist back", from_name="Dr. Okafor"),)))
    store.save_call(call("d", minutes_ago=1, caller_name="Priya Shah", caller_id="+15553334444", outcome="100% done_deal"))

    assert [c.id for c in store.calls(search="dinner")] == ["a"]
    assert [c.id for c in store.calls(search="PLUMBER")] == ["b"]  # what was said, whatever the capitals
    assert [c.id for c in store.calls(search="dentist")] == ["c"]
    assert [c.id for c in store.calls(search="okafor")] == ["c"]
    assert [c.id for c in store.calls(search="priya")] == ["d"] and [c.id for c in store.calls(search="3334444")] == ["d"]
    assert store.calls(search="nothing like this") == []
    # % and _ are just characters to someone typing a search, not wildcards.
    assert [c.id for c in store.calls(search="100%")] == ["d"] and [c.id for c in store.calls(search="done_deal")] == ["d"]
    assert store.calls(search="1_0") == [] and store.calls(search="%") == [store.calls(search="100%")[0]]
    assert len(store.calls(search="   ")) == 4  # an empty search is no search


def test_a_call_can_be_found_by_the_start_of_its_id(store):
    store.save_call(call("CA9f2c41d07a3b", minutes_ago=2))
    store.save_call(call("CA9f2cffff0000", minutes_ago=1))
    store.save_call(call("CA9f2c", minutes_ago=3))
    assert store.call("CA9f2c41").id == "CA9f2c41d07a3b"
    assert store.call("CA9f2c").id == "CA9f2c"  # an exact ID wins over longer ones that start with it
    assert store.call("CA9f") is None and store.matching_ids("CA9f") == ["CA9f2cffff0000", "CA9f2c41d07a3b", "CA9f2c"]
    assert store.matching_ids("") == [] and store.matching_ids("%") == []


def test_messages_stay_open_until_marked_done(store):
    store.save_call(call("c1", minutes_ago=30, caller_key="contact:elena-rivera", caller_name="Elena Rivera", remembered=True,
                         messages=(Message("Sunday dinner?", callback="+15551112222"), Message("Bring the ladder", urgency="low"))))  # fmt: skip
    store.save_call(call("c2", minutes_ago=20, caller="unknown caller (+15557778888), not in your contacts",
                         messages=(Message("Recruiter, call back", link="https://example.com/v.mp3"),)))  # fmt: skip
    store.save_call(call("c3", minutes_ago=10, test=True, caller="a test call", messages=(Message("just testing"),)))

    listed = store.open_messages()
    assert [m.text for m in listed] == ["Sunday dinner?", "Bring the ladder", "Recruiter, call back"]  # oldest first, no test calls
    assert [m.caller for m in listed] == ["Elena Rivera", "Elena Rivera", "unknown caller (+15557778888), not in your contacts"]
    assert listed[0].key == "contact:elena-rivera" and listed[0].callback == "+15551112222" and listed[0].at == NOW - timedelta(minutes=30)
    assert listed[2].link == "https://example.com/v.mp3" and listed[2].call_id == "c2"
    assert [m.text for m in store.open_messages(caller_key="contact:elena-rivera", remembered_only=True)] == ["Sunday dinner?", "Bring the ladder"]

    assert store.mark_done([listed[0].id, listed[0].id, "no-such"]) == 1
    assert store.mark_done([listed[0].id]) == 0  # already done
    assert [m.text for m in store.open_messages()] == ["Bring the ladder", "Recruiter, call back"]
    assert store.call("c1").messages[0].done
    assert store.mark_done() == 3 and store.open_messages() == []  # everything left, the test message included


def test_deleting_a_call_takes_everything_about_it(store):
    store.save_call(call("keep", messages=(Message("stay"),)))
    store.save_call(call("gone", turns=(("caller", "secret"),), messages=(Message("also secret"),), record_path="x.md"))
    removed = store.delete_call("gone")
    assert removed.record_path == "x.md" and store.delete_call("gone") is None
    assert [c.id for c in store.calls()] == ["keep"] and [m.text for m in store.open_messages()] == ["stay"]
    with sqlite3.connect(store.path) as raw:  # nothing left behind in any table
        assert raw.execute("SELECT count(*) FROM turns").fetchone()[0] == 0
        assert raw.execute("SELECT count(*) FROM messages").fetchone()[0] == 1
        assert "secret" not in "".join(str(row) for row in raw.execute("SELECT * FROM calls"))


def test_a_handle_from_elsewhere_is_kept_unless_it_is_taken(store):
    first = store.save_call(call("c1", messages=(Message("one", id="a1b2c3"),)))
    second = store.save_call(call("c2", messages=(Message("two", id="a1b2c3"),)))  # the same handle, from another file
    assert first.messages[0].id == "a1b2c3" and second.messages[0].id != "a1b2c3"
    assert store.save_call(call("c1", messages=(Message("one again", id="a1b2c3"),))).messages[0].id == "a1b2c3"


def test_the_server_and_a_command_can_use_it_at_once(tmp_path):
    path = tmp_path / "app.db"
    server, command = Store(path), Store(path)  # two processes are two Stores on one file
    server.put_status(StatusRow("public", "Busy", NOW))
    assert [row.text for row in command.status()] == ["Busy"]
    command.clear_status()
    assert server.status() == []

    errors = []

    def record_calls(which: int):
        try:
            for n in range(25):
                Store(path).save_call(call(f"{which}-{n}", messages=(Message(f"m{which}-{n}"),)))
        except Exception as e:  # pragma: no cover - the assertion below reports it
            errors.append(e)

    threads = [threading.Thread(target=record_calls, args=(which,)) for which in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == [] and len(server.calls(limit=1000)) == 100
    handles = [m.id for m in server.open_messages()]
    assert len(handles) == len(set(handles)) == 100


def test_layout_changes_are_applied_in_order_and_only_once(tmp_path, monkeypatch):
    path = tmp_path / "app.db"
    created = []
    Store(path, on_create=created.append).save_call(call("c1", summary="kept"))
    assert len(created) == 1

    # A later version adds a step: existing databases get just that step.
    monkeypatch.setattr(storage, "MIGRATIONS", [*storage.MIGRATIONS, ("ALTER TABLE calls ADD COLUMN mood TEXT",)])
    upgraded = Store(path, on_create=created.append)
    assert upgraded.call("c1").summary == "kept" and len(created) == 1  # the data survives; it isn't "new" again
    with sqlite3.connect(path) as raw:
        assert raw.execute("PRAGMA user_version").fetchone()[0] == 2
        assert raw.execute("SELECT mood FROM calls").fetchall() == [(None,)]
    Store(path).calls()  # opening it again changes nothing

    # An older app meeting a newer database says so, and doesn't touch it.
    monkeypatch.setattr(storage, "MIGRATIONS", storage.MIGRATIONS[:1])
    with pytest.raises(StorageError, match="newer version"):
        Store(path).calls()


def test_a_step_that_fails_leaves_the_database_as_it_was(tmp_path, monkeypatch):
    path = tmp_path / "app.db"
    Store(path).save_call(call("c1"))
    monkeypatch.setattr(storage, "MIGRATIONS", [*storage.MIGRATIONS, ("ALTER TABLE calls ADD COLUMN mood TEXT", "THIS IS NOT SQL")])
    with pytest.raises(StorageError):
        Store(path).calls()
    monkeypatch.undo()
    assert Store(path).call("c1") is not None
    with sqlite3.connect(path) as raw:
        assert raw.execute("PRAGMA user_version").fetchone()[0] == 1
        assert "mood" not in [row[1] for row in raw.execute("PRAGMA table_info(calls)")]


def test_a_database_that_cannot_be_opened_says_so(tmp_path):
    (tmp_path / "app.db").write_text("this is not a database")
    with pytest.raises(StorageError, match="app.db"):
        Store(tmp_path / "app.db").status()
    blocked = tmp_path / "file"
    blocked.write_text("in the way")
    with pytest.raises(StorageError, match="Can't open"):
        Store(blocked / "app.db").status()
