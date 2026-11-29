"""Opening the app's database for a given setup.

Versions before the database kept your status in one JSON file and each caller's history
in another. The first time the database is created, those files are read into it, so an
upgrade doesn't lose your status, your open messages, or what the agent knows about past
calls. They're left where they were and never read again.
"""

from __future__ import annotations

import json
from datetime import datetime
from functools import partial
from pathlib import Path

from loguru import logger

from ..config import Settings
from ..knowledge.tiers import Tier
from ..storage import Call, Message, StatusRow, Store


def open_store(settings: Settings) -> Store:
    return Store(settings.path(settings.storage.path), on_create=partial(import_old_files, settings))


def import_old_files(settings: Settings, store: Store) -> None:
    status_file = settings.path(settings.status.file)
    memory_dir = settings.path(settings.memory.dir)
    lines = _import_status(status_file, store)
    calls, messages = _import_memory(memory_dir, settings.path(settings.notify.calls_dir), store)
    if lines or calls:
        logger.info(
            f"Brought {lines} status line(s), {calls} call(s) and {messages} message(s) into the new database at "
            f"{store.path}. The old files ({status_file}, {memory_dir}) are no longer used; delete them when you like."
        )


def _import_status(path: Path, store: Store) -> int:
    if not path.is_file():
        return 0
    count = 0
    for tier_name, entry in (_read_json(path) or {}).get("lines", {}).items():
        try:
            expires = entry.get("expires_at")
            store.put_status(
                StatusRow(
                    tier=Tier.parse(tier_name).value,
                    text=entry["text"],
                    set_at=datetime.fromisoformat(entry["set_at"]),
                    expires_at=datetime.fromisoformat(expires) if expires else None,
                )
            )
            count += 1
        except (KeyError, ValueError, TypeError, AttributeError) as e:
            logger.warning(f"Skipped a status line in {path} that couldn't be read: {e}")
    return count


def _import_memory(memory_dir: Path, records_dir: Path, store: Store) -> tuple[int, int]:
    if not memory_dir.is_dir():
        return 0, 0
    records = [p.relative_to(records_dir).as_posix() for p in records_dir.rglob("*.md")] if records_dir.is_dir() else []
    calls = messages = 0
    for path in sorted(memory_dir.glob("*.json")):
        data = _read_json(path)
        if not isinstance(data, dict):
            continue
        key = str(data.get("key") or path.stem)
        name = str(data.get("name") or key)
        for number, entry in enumerate(data.get("calls") or []):
            try:
                call_id = str(entry.get("id") or f"{path.stem}-{number}")
                call = Call(
                    id=call_id,
                    started_at=datetime.fromisoformat(entry["at"]),
                    channel=str(entry.get("channel") or ""),
                    caller_key=key,
                    # Contacts were filed under their name; everyone else under how they were described.
                    caller_name=name if key.startswith("contact:") else None,
                    caller=name,
                    summary=entry.get("summary"),
                    outcome="recorded by an earlier version",
                    remembered=True,
                    record_path=next((r for r in records if r.endswith(f"-{call_id}.md")), None),
                    messages=tuple(
                        Message(
                            text=str(m["text"]),
                            from_name=name,
                            urgency=str(m.get("urgency") or "normal"),
                            callback=str(m.get("callback") or ""),
                            link=str(m.get("link") or ""),
                            done=bool(m.get("done")),
                            id=str(m.get("id") or ""),
                        )
                        for m in entry.get("messages") or []
                    ),
                )
                store.save_call(call)
                calls += 1
                messages += len(call.messages)
            except (KeyError, ValueError, TypeError, AttributeError) as e:
                logger.warning(f"Skipped a call in {path} that couldn't be read: {e}")
    return calls, messages


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        logger.warning(f"Couldn't read {path}, so it wasn't brought into the database: {e}")
        return None
