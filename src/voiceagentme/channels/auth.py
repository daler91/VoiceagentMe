"""Who may connect: two tokens, for two kinds of client.

    OWNER_TOKEN   You. The owner API (/owner/...), the browser test page, and the desktop
                  client: anything that changes your status, reads your messages, speaks
                  typed lines in your voice, or chooses what a conversation may hear.
    BRIDGE_TOKEN  Services that bring other people's conversations in: the Discord bridge,
                  and whatever you connect later. A bridge says who is on the line, and
                  can do nothing else.

They're separate so a machine that only runs a bridge doesn't hold the keys to your status
and messages, and so either can be replaced without touching the other. Neither works in
the other's place. Both are still secrets: a bridge vouches for who is calling, so whoever
holds its token can claim to be any of your contacts.

Twilio uses neither. Its requests are verified by signature (see twilio.py).
"""

from __future__ import annotations

import hmac
import os
from dataclasses import dataclass
from enum import Enum


class Role(Enum):
    OWNER = "owner"
    BRIDGE = "bridge"

    @property
    def env(self) -> str:
        """The environment variable that holds this role's token."""
        return f"{self.name}_TOKEN"

    @property
    def token(self) -> str:
        return os.environ.get(self.env, "").strip()


@dataclass(frozen=True)
class Refusal:
    reason: str  # fine to tell the client
    configured: bool = True  # False: this server has no token for the role at all


def refusal(role: Role, presented: object) -> Refusal | None:
    """Why `presented` doesn't get in as `role`, or None if it does."""
    expected = role.token
    if not expected:
        return Refusal(f"{role.env} isn't set on the agent", configured=False)
    given = str(presented or "").strip()
    if _same(given, expected):
        return None
    for other in Role:
        if other is not role and other.token and _same(given, other.token):
            # Someone has their own two tokens the wrong way round. Say so, or it's a long hunt.
            return Refusal(f"that's the {other.env}; this needs the {role.env}")
    return Refusal("wrong or missing token")


def _same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())
