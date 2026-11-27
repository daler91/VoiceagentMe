"""Privacy tiers: who is allowed to hear which parts of your context.

Every section of your context documents gets a tier, and every caller gets a tier.
A caller can hear a section when the section's tier is at or below theirs. `private`
content is never put in front of the model on any call.

    public    anyone who calls, including unknown numbers and spam
    contacts  people in your contact list
    trusted   family and close friends you mark as trusted
    private   notes for yourself; never used on calls
"""

from __future__ import annotations

from enum import Enum


class Tier(str, Enum):
    PUBLIC = "public"
    CONTACTS = "contacts"
    TRUSTED = "trusted"
    PRIVATE = "private"

    @property
    def rank(self) -> int:
        return _RANK[self]

    def can_see(self, content_tier: Tier) -> bool:
        """Whether a caller at this tier may hear content marked `content_tier`."""
        return content_tier is not Tier.PRIVATE and content_tier.rank <= self.rank

    @classmethod
    def parse(cls, value: str | Tier) -> Tier:
        if isinstance(value, Tier):
            return value
        key = value.strip().lower().replace("-", "_").replace(" ", "_")
        try:
            return _ALIASES[key]
        except KeyError:
            choices = ", ".join(t.value for t in cls)
            raise ValueError(f"Unknown tier {value!r}. Use one of: {choices}") from None

    @staticmethod
    def lowest(*tiers: Tier) -> Tier:
        return min(tiers, key=lambda t: t.rank)

    def __str__(self) -> str:
        return self.value


_RANK = {Tier.PUBLIC: 0, Tier.CONTACTS: 1, Tier.TRUSTED: 2, Tier.PRIVATE: 3}

# Tiers a caller can have. `private` is a content-only tier.
CALLER_TIERS: tuple[Tier, ...] = (Tier.PUBLIC, Tier.CONTACTS, Tier.TRUSTED)

_ALIASES = {
    "public": Tier.PUBLIC,
    "everyone": Tier.PUBLIC,
    "anyone": Tier.PUBLIC,
    "contacts": Tier.CONTACTS,
    "contact": Tier.CONTACTS,
    "known": Tier.CONTACTS,
    "friends": Tier.CONTACTS,
    "trusted": Tier.TRUSTED,
    "family": Tier.TRUSTED,
    "inner_circle": Tier.TRUSTED,
    "close": Tier.TRUSTED,
    "private": Tier.PRIVATE,
    "secret": Tier.PRIVATE,
    "never": Tier.PRIVATE,
    "me_only": Tier.PRIVATE,
}
