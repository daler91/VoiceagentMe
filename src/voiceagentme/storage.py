"""Where the app keeps what it has to remember: one SQLite database.

    status     what you're up to right now, one line per tier
    calls      every recorded conversation: who, when, how it went
    turns      what was said, line by line
    messages   what people left for you, open until you mark them done

It's one file (data/voiceagentme.db by default) that the server and the command line can
use at the same time. This module is the only place that knows SQL or the file's layout.
The rest of the app asks for calls and messages as plain objects, so "what did Mom and I
last talk about", "what's still open", a search, a dashboard, or a retention rule are each
a query here, not another file format.

What isn't in it, on purpose:

  - caches that can be rebuilt (.cache/: distilled profiles, token counts, calendar copies)
  - the Markdown call records in data/calls/, which are a readable copy of what's here

To change the layout, add a step to MIGRATIONS. Every database remembers which steps it
has had, and gets the rest the next time it's opened, so an upgrade never needs a manual
conversion.
"""

from __future__ import annotations

import os
import secrets
import sqlite3
import threading
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

from loguru import logger

# How long to wait for another process that's writing (the server, while you run a command).
BUSY_SECONDS = 10.0

# One entry per change to the layout, oldest first. Never edit an entry that has shipped:
# add a new one.
MIGRATIONS: list[tuple[str, ...]] = [
    (
        """
        CREATE TABLE meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE status (
            tier TEXT PRIMARY KEY,
            text TEXT NOT NULL,
            set_at TEXT NOT NULL,
            expires_at TEXT
        )
        """,
        """
        CREATE TABLE calls (
            id TEXT PRIMARY KEY,
            started_at TEXT NOT NULL,
            duration_seconds INTEGER NOT NULL DEFAULT 0,
            kind TEXT NOT NULL DEFAULT 'call',
            channel TEXT NOT NULL DEFAULT '',
            caller_key TEXT,
            caller_name TEXT,
            caller_id TEXT,
            caller TEXT NOT NULL DEFAULT '',
            tier TEXT NOT NULL DEFAULT '',
            tier_note TEXT NOT NULL DEFAULT '',
            outcome TEXT NOT NULL DEFAULT '',
            problem TEXT,
            code_word_verified INTEGER NOT NULL DEFAULT 0,
            code_word_failures INTEGER NOT NULL DEFAULT 0,
            summary TEXT,
            remembered INTEGER NOT NULL DEFAULT 0,
            test INTEGER NOT NULL DEFAULT 0,
            record_path TEXT
        )
        """,
        "CREATE INDEX calls_by_time ON calls (started_at)",
        "CREATE INDEX calls_by_caller ON calls (caller_key, started_at)",
        """
        CREATE TABLE turns (
            call_id TEXT NOT NULL REFERENCES calls (id) ON DELETE CASCADE,
            position INTEGER NOT NULL,
            role TEXT NOT NULL,
            text TEXT NOT NULL,
            PRIMARY KEY (call_id, position)
        )
        """,
        """
        CREATE TABLE messages (
            id TEXT PRIMARY KEY,
            call_id TEXT NOT NULL REFERENCES calls (id) ON DELETE CASCADE,
            position INTEGER NOT NULL,
            from_name TEXT NOT NULL DEFAULT '',
            text TEXT NOT NULL,
            urgency TEXT NOT NULL DEFAULT 'normal',
            callback TEXT NOT NULL DEFAULT '',
            link TEXT NOT NULL DEFAULT '',
            done INTEGER NOT NULL DEFAULT 0
        )
        """,
        "CREATE INDEX messages_by_call ON messages (call_id, position)",
        "CREATE INDEX messages_open ON messages (done)",
    ),
]


class StorageError(RuntimeError):
    """The database couldn't be read or written."""


@dataclass(frozen=True)
class StatusRow:
    tier: str
    text: str
    set_at: datetime
    expires_at: datetime | None = None


@dataclass(frozen=True)
class Message:
    """Something a caller left for the owner."""

    text: str
    from_name: str = ""  # who it's from, as the caller gave it
    urgency: str = "normal"
    callback: str = ""
    link: str = ""  # something to open with it, such as a voicemail recording
    done: bool = False
    id: str = ""  # a short handle, given when the message is saved


@dataclass(frozen=True)
class Call:
    """One recorded conversation."""

    id: str
    started_at: datetime
    duration_seconds: int = 0
    kind: str = "call"  # the conversation type
    channel: str = ""
    caller_key: str | None = None  # the same person across channels; None when unknown
    caller_name: str | None = None
    caller_id: str | None = None  # their number or platform ID
    caller: str = ""  # how the agent was told who this is
    tier: str = ""
    tier_note: str = ""
    outcome: str = ""
    problem: str | None = None  # why it was cut short, if it was
    code_word_verified: bool = False
    code_word_failures: int = 0
    summary: str | None = None
    remembered: bool = False  # part of what the agent is told about this caller's past calls
    test: bool = False  # the owner trying things out, not a real caller
    record_path: str | None = None  # the Markdown copy, relative to the records folder
    turns: tuple[tuple[str, str], ...] = ()  # (role, text), in order; empty if not loaded or not kept
    messages: tuple[Message, ...] = ()


@dataclass(frozen=True)
class OpenMessage:
    """A message nobody has dealt with yet, with the call it came from."""

    id: str
    key: str | None
    caller: str
    text: str
    urgency: str
    callback: str
    at: datetime
    link: str = ""
    call_id: str = ""


class Store:
    def __init__(self, path: Path, *, on_create: Callable[[Store], None] | None = None):
        """`on_create` runs once, right after a brand-new database has been set up: the
        moment to bring in data from wherever it lived before."""
        self.path = Path(path)
        self._on_create = on_create
        self._ready = False
        self._setup = threading.Lock()

    # --- status ------------------------------------------------------------------------

    def status(self) -> list[StatusRow]:
        with self._read() as db:
            rows = db.execute("SELECT tier, text, set_at, expires_at FROM status").fetchall()
        return [StatusRow(r["tier"], r["text"], _time(r["set_at"]), _time(r["expires_at"])) for r in rows]

    def put_status(self, row: StatusRow, *, forget_expired_at: datetime | None = None) -> None:
        """Set one tier's line. With `forget_expired_at`, lines that ran out by then are dropped."""
        with self._write() as db:
            if forget_expired_at is not None:
                db.execute("DELETE FROM status WHERE expires_at IS NOT NULL AND expires_at <= ?", (_stamp(forget_expired_at),))
            db.execute(
                "INSERT OR REPLACE INTO status (tier, text, set_at, expires_at) VALUES (?, ?, ?, ?)",
                (row.tier, row.text, _stamp(row.set_at), _stamp(row.expires_at)),
            )

    def clear_status(self, tier: str | None = None) -> int:
        with self._write() as db:
            if tier is None:
                return db.execute("DELETE FROM status").rowcount
            return db.execute("DELETE FROM status WHERE tier = ?", (tier,)).rowcount

    # --- calls -------------------------------------------------------------------------

    def save_call(self, call: Call) -> Call:
        """Store a call with its turns and messages, replacing an earlier save of the same
        call. Returns it with each message's handle filled in."""
        with self._write() as db:
            db.execute("DELETE FROM calls WHERE id = ?", (call.id,))  # its turns and messages go with it
            db.execute(
                """
                INSERT INTO calls (id, started_at, duration_seconds, kind, channel, caller_key, caller_name,
                    caller_id, caller, tier, tier_note, outcome, problem, code_word_verified,
                    code_word_failures, summary, remembered, test, record_path)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    call.id, _stamp(call.started_at), int(call.duration_seconds), call.kind, call.channel,
                    call.caller_key, call.caller_name, call.caller_id, call.caller, call.tier, call.tier_note,
                    call.outcome, call.problem, int(call.code_word_verified), int(call.code_word_failures),
                    call.summary, int(call.remembered), int(call.test), call.record_path,
                ),
            )  # fmt: skip
            db.executemany(
                "INSERT INTO turns (call_id, position, role, text) VALUES (?, ?, ?, ?)",
                [(call.id, position, role, text) for position, (role, text) in enumerate(call.turns)],
            )
            saved = []
            for position, message in enumerate(call.messages):
                # A message keeps the handle it has, unless another call's message got there first.
                handle = message.id if message.id and not _taken(db, message.id) else _new_handle(db)
                db.execute(
                    """
                    INSERT INTO messages (id, call_id, position, from_name, text, urgency, callback, link, done)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (handle, call.id, position, message.from_name, message.text, message.urgency,
                     message.callback, message.link, int(message.done)),
                )  # fmt: skip
                saved.append(replace(message, id=handle))
        return replace(call, messages=tuple(saved))

    def call(self, call_id: str) -> Call | None:
        """One call with everything that was said. `call_id` can be the start of an ID, as
        long as only one call's ID starts that way."""
        matches = self.matching_ids(call_id)
        if len(matches) != 1:
            return None
        with self._read() as db:
            row = db.execute("SELECT * FROM calls WHERE id = ?", (matches[0],)).fetchone()
            return _calls(db, [row], with_turns=True)[0] if row else None

    def matching_ids(self, start: str) -> list[str]:
        """The IDs of calls that are `start` or begin with it."""
        if not start:
            return []
        with self._read() as db:
            if db.execute("SELECT 1 FROM calls WHERE id = ?", (start,)).fetchone():
                return [start]
            rows = db.execute("SELECT id FROM calls WHERE id LIKE ? ESCAPE '\\' ORDER BY started_at DESC", (_like(start) + "%",))
            return [row["id"] for row in rows]

    def calls(
        self,
        *,
        caller_key: str | None = None,
        remembered_only: bool = False,
        since: datetime | None = None,
        search: str | None = None,
        limit: int = 20,
    ) -> list[Call]:
        """Calls, newest first, each with its messages (but not what was said: see `call`)."""
        where, values = [], []
        if caller_key is not None:
            where.append("caller_key = ?")
            values.append(caller_key)
        if remembered_only:
            where.append("remembered = 1")
        if since is not None:
            where.append("started_at >= ?")
            values.append(_stamp(since))
        if search and search.strip():
            pattern = f"%{_like(search.strip())}%"
            columns = ("summary", "caller", "caller_name", "caller_id", "outcome", "problem", "channel")
            anywhere = [f"{column} LIKE ? ESCAPE '\\'" for column in columns]
            anywhere.append("EXISTS (SELECT 1 FROM turns WHERE turns.call_id = calls.id AND turns.text LIKE ? ESCAPE '\\')")
            anywhere.append(
                "EXISTS (SELECT 1 FROM messages WHERE messages.call_id = calls.id"
                " AND (messages.text LIKE ? ESCAPE '\\' OR messages.from_name LIKE ? ESCAPE '\\'))"
            )
            where.append("(" + " OR ".join(anywhere) + ")")
            values += [pattern] * (len(columns) + 3)
        sql = "SELECT * FROM calls" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY started_at DESC, id LIMIT ?"
        with self._read() as db:
            return _calls(db, db.execute(sql, (*values, int(limit))).fetchall())

    def delete_call(self, call_id: str) -> Call | None:
        """Remove a call for good, with what was said and its messages. Returns what it was."""
        with self._write() as db:
            row = db.execute("SELECT * FROM calls WHERE id = ?", (call_id,)).fetchone()
            if row is None:
                return None
            [call] = _calls(db, [row])
            db.execute("DELETE FROM calls WHERE id = ?", (call_id,))
            return call

    # --- messages ----------------------------------------------------------------------

    def open_messages(self, *, caller_key: str | None = None, remembered_only: bool = False) -> list[OpenMessage]:
        """Messages not yet marked done, oldest first. Without a caller, every real one;
        messages from the owner's own test calls aren't listed."""
        where = ["messages.done = 0"]
        values: list = []
        if caller_key is None:
            where.append("calls.test = 0")
        else:
            where.append("calls.caller_key = ?")
            values.append(caller_key)
        if remembered_only:
            where.append("calls.remembered = 1")
        sql = (
            "SELECT messages.*, calls.caller_key, calls.caller_name, calls.caller, calls.started_at"
            " FROM messages JOIN calls ON calls.id = messages.call_id"
            f" WHERE {' AND '.join(where)} ORDER BY calls.started_at, messages.position"
        )
        with self._read() as db:
            rows = db.execute(sql, values).fetchall()
        return [
            OpenMessage(
                id=r["id"],
                key=r["caller_key"],
                caller=r["caller_name"] or r["caller"] or r["from_name"] or "Unknown caller",
                text=r["text"],
                urgency=r["urgency"],
                callback=r["callback"],
                at=_time(r["started_at"]),
                link=r["link"],
                call_id=r["call_id"],
            )
            for r in rows
        ]

    def mark_done(self, ids: Iterable[str] | None = None) -> int:
        """Mark messages dealt with. `ids=None` marks every open one. Returns how many changed."""
        with self._write() as db:
            if ids is None:
                return db.execute("UPDATE messages SET done = 1 WHERE done = 0").rowcount
            return sum(db.execute("UPDATE messages SET done = 1 WHERE done = 0 AND id = ?", (i,)).rowcount for i in set(ids))

    # --- notes to itself ---------------------------------------------------------------

    def note(self, key: str) -> str | None:
        with self._read() as db:
            row = db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set_note(self, key: str, value: str) -> None:
        with self._write() as db:
            db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value))

    # --- the file ----------------------------------------------------------------------
    # A connection per operation: nothing is shared between threads, and a command you run
    # while the server is up simply waits its turn.

    @contextmanager
    def _read(self) -> Iterator[sqlite3.Connection]:
        with self._connection() as db:
            yield db

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
            except BaseException:
                db.execute("ROLLBACK")
                raise
            db.execute("COMMIT")

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        try:
            self._prepare()
            db = self._open()
        except (sqlite3.Error, OSError) as e:
            raise StorageError(f"Can't open the database at {self.path}: {e}") from e
        try:
            yield db
        except sqlite3.Error as e:
            raise StorageError(f"The database at {self.path} couldn't be read or written: {e}") from e
        finally:
            db.close()

    def _open(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=BUSY_SECONDS, isolation_level=None)  # transactions are explicit
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        return db

    def _prepare(self) -> None:
        """Create the database, or bring an older one up to date, the first time it's used."""
        if self._ready:
            return
        with self._setup:
            if self._ready:
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            new_file = not self.path.exists()
            db = self._open()
            try:
                db.execute("PRAGMA journal_mode = WAL")  # readers never wait for a writer
                db.execute("BEGIN IMMEDIATE")  # two processes starting at once take turns here
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if version > len(MIGRATIONS):
                    db.execute("ROLLBACK")
                    raise StorageError(
                        f"The database at {self.path} was written by a newer version of VoiceagentMe "
                        f"(layout {version}; this version knows up to {len(MIGRATIONS)}). Update the app."
                    )
                for number, steps in enumerate(MIGRATIONS[version:], start=version + 1):
                    for statement in steps:
                        db.execute(statement)
                    db.execute(f"PRAGMA user_version = {number}")
                db.execute("COMMIT")
            finally:
                db.close()
            if new_file:
                try:
                    os.chmod(self.path, 0o600)  # calls and messages are nobody else's business
                except OSError:
                    pass
            self._ready = True
            if version == 0 and self._on_create:
                try:
                    self._on_create(self)
                except Exception:  # the new database works either way
                    logger.exception(f"Setting up the new database at {self.path} didn't finish")


def _calls(db: sqlite3.Connection, rows: list[sqlite3.Row], *, with_turns: bool = False) -> list[Call]:
    calls = []
    for row in rows:
        messages = db.execute("SELECT * FROM messages WHERE call_id = ? ORDER BY position", (row["id"],)).fetchall()
        turns = db.execute("SELECT role, text FROM turns WHERE call_id = ? ORDER BY position", (row["id"],)).fetchall() if with_turns else []
        calls.append(
            Call(
                id=row["id"],
                started_at=_time(row["started_at"]),
                duration_seconds=row["duration_seconds"],
                kind=row["kind"],
                channel=row["channel"],
                caller_key=row["caller_key"],
                caller_name=row["caller_name"],
                caller_id=row["caller_id"],
                caller=row["caller"],
                tier=row["tier"],
                tier_note=row["tier_note"],
                outcome=row["outcome"],
                problem=row["problem"],
                code_word_verified=bool(row["code_word_verified"]),
                code_word_failures=row["code_word_failures"],
                summary=row["summary"],
                remembered=bool(row["remembered"]),
                test=bool(row["test"]),
                record_path=row["record_path"],
                turns=tuple((t["role"], t["text"]) for t in turns),
                messages=tuple(
                    Message(
                        text=m["text"],
                        from_name=m["from_name"],
                        urgency=m["urgency"],
                        callback=m["callback"],
                        link=m["link"],
                        done=bool(m["done"]),
                        id=m["id"],
                    )
                    for m in messages
                ),
            )
        )
    return calls


def _new_handle(db: sqlite3.Connection) -> str:
    """A short ID that's easy to type after `--done`, and not already taken."""
    while True:
        handle = secrets.token_hex(3)
        if not _taken(db, handle):
            return handle


def _taken(db: sqlite3.Connection, handle: str) -> bool:
    return db.execute("SELECT 1 FROM messages WHERE id = ?", (handle,)).fetchone() is not None


def _stamp(moment: datetime | None) -> str | None:
    """Times are stored as UTC text in one fixed format, so they sort and compare as text."""
    if moment is None:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).isoformat(timespec="microseconds")


def _time(stamp: str | None) -> datetime | None:
    return datetime.fromisoformat(stamp) if stamp else None


def _like(text: str) -> str:
    """Make `text` match literally inside a LIKE pattern."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
