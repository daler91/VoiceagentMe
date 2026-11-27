"""Shared state for the server: settings, knowledge, contacts, notifications."""

from __future__ import annotations

from ..agent.callers import ContactBook
from ..agent.live import LiveContext
from ..agent.notify import Notifier
from ..config import Settings
from ..knowledge.store import KnowledgeProvider


class AppContext:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.knowledge = KnowledgeProvider(settings)
        self.notifier = Notifier(settings)
        self._contacts_path = settings.path(settings.contacts_file)
        self._contacts_mtime: int | None = None
        self._contacts_loaded = False
        self._contacts = ContactBook()
        self.live = LiveContext(settings, contacts=self.contacts)

    def contacts(self) -> ContactBook:
        """The contact book, reloaded whenever contacts.yaml changes."""
        mtime = self._contacts_path.stat().st_mtime_ns if self._contacts_path.exists() else None
        if not self._contacts_loaded or mtime != self._contacts_mtime:
            self._contacts = ContactBook.load(self._contacts_path)
            self._contacts_mtime = mtime
            self._contacts_loaded = True
        return self._contacts
