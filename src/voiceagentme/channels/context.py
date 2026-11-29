"""Shared state for the server: settings, knowledge, contacts, the call log, notifications."""

from __future__ import annotations

from functools import partial

from ..agent.callers import ContactBook
from ..agent.live import LiveContext
from ..agent.notify import Notifier
from ..agent.tools.base import run_in_background
from ..config import Settings
from ..knowledge.store import KnowledgeProvider


class AppContext:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.notifier = Notifier(settings)
        self.calls = self.notifier.calls  # every conversation, and the messages left in them
        self.knowledge = KnowledgeProvider(settings, on_problem=self.report)
        self._contacts_path = settings.path(settings.contacts_file)
        self._contacts_mtime: int | None = None
        self._contacts_loaded = False
        self._contacts = ContactBook()
        self.live = LiveContext(settings, contacts=self.contacts, store=self.calls.store)

    def report(self, problem: str) -> None:
        """Tell the owner something is broken, without making a call wait on the notification."""
        run_in_background(partial(self.notifier.problem, problem))

    def contacts(self) -> ContactBook:
        """The contact book, reloaded whenever contacts.yaml changes."""
        mtime = self._contacts_path.stat().st_mtime_ns if self._contacts_path.exists() else None
        if not self._contacts_loaded or mtime != self._contacts_mtime:
            self._contacts = ContactBook.load(self._contacts_path)
            self._contacts_mtime = mtime
            self._contacts_loaded = True
        return self._contacts
