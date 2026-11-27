"""Shared state for the server: settings, knowledge, contacts, notifications."""

from __future__ import annotations

from ..agent.callers import ContactBook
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
        self._contacts = ContactBook()

    def contacts(self) -> ContactBook:
        """The contact book, reloaded whenever contacts.yaml changes."""
        mtime = self._contacts_path.stat().st_mtime_ns if self._contacts_path.exists() else None
        if mtime != self._contacts_mtime or self._contacts_mtime is None:
            self._contacts = ContactBook.load(self._contacts_path)
            self._contacts_mtime = mtime
        return self._contacts
