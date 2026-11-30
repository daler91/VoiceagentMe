"""Who is calling, and which privacy tier they get.

Identity comes from the channel, never from what the caller says:
  - phone:   the caller ID Twilio reports. Caller ID can be spoofed, so unless the carrier
             verified it (STIR/SHAKEN "A" attestation), the tier is capped at
             phone.unverified_caller_max_tier.
  - discord: the Discord user ID, which Discord authenticates.
  - other bridge channels: the user ID the (token-holding) bridge client reports, matched
             against `ids: {channel: [...]}` in contacts.yaml.
  - groups:  several people in one voice channel get the lowest tier among them.

A capped caller (a contact's number, but unverified) also doesn't get that contact's
per-person notes or transfers until they're verified, for example with the code word.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from pathlib import Path

import yaml
from loguru import logger
from pydantic import BaseModel, ConfigDict, Field

from ..config import TierField
from ..knowledge.tiers import Tier

STIR_VERIFIED = "TN-Validation-Passed-A"


class Contact(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    relationship: str = ""
    tier: TierField = Tier.CONTACTS
    phones: list[str] = Field(default_factory=list)
    discord_ids: list[str] = Field(default_factory=list)
    # User IDs on other platforms you connect through the bridge: {channel: [ids]}.
    ids: dict[str, list[str]] = Field(default_factory=dict)
    # Instructions for calls from this person ("Always ask if she needs a ride").
    # Only shown to the agent when this person calls.
    notes: str = ""
    # May the agent put this person through to your real phone when it's urgent?
    allow_transfer: bool = False


class OwnerIds(BaseModel):
    model_config = ConfigDict(extra="forbid")

    phones: list[str] = Field(default_factory=list)
    discord_ids: list[str] = Field(default_factory=list)
    ids: dict[str, list[str]] = Field(default_factory=dict)


def _platform_ids(discord_ids: list[str], ids: dict[str, list[str]]) -> set[tuple[str, str]]:
    keys = {("discord", str(uid)) for uid in discord_ids}
    keys |= {(channel, str(uid)) for channel, uids in ids.items() for uid in uids}
    return keys


class ContactsFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    owner: OwnerIds = Field(default_factory=OwnerIds)
    contacts: list[Contact] = Field(default_factory=list)


@dataclass(frozen=True)
class CallerIdentity:
    channel: str  # "phone", "discord", "web", "text", ...
    tier: Tier
    display: str  # how the call context describes them
    name: str | None = None
    relationship: str = ""
    caller_id: str | None = None  # phone number or platform user ID
    verified: bool = False
    is_owner: bool = False
    notes: str = ""
    allow_transfer: bool = False
    tier_note: str = ""  # why the tier was lowered, if it was
    # Memory key: "contact:<name>" for contacts (shared across channels), else the
    # number or platform ID. None for the owner, groups, and test callers.
    key: str | None = None
    # The tier this person would get if verified (set for contacts and the owner).
    contact_tier: Tier | None = None
    # The owner trying the agent out as a made-up caller, not a real conversation.
    is_test: bool = False

    @property
    def first_name(self) -> str | None:
        return self.name.split()[0] if self.name else None

    @property
    def capped(self) -> bool:
        """A known person getting less than their usual tier because they're unverified."""
        return self.contact_tier is not None and self.contact_tier.rank > self.tier.rank


def contact_key(name: str) -> str:
    return "contact:" + re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def normalize_phone(number: str | None) -> str:
    """Best-effort E.164. Store numbers in contacts.yaml as +15551234567 to be safe."""
    raw = (number or "").strip()
    digits = re.sub(r"\D", "", raw)
    if not digits:
        return ""
    if raw.startswith("+"):
        return "+" + digits
    if len(digits) == 10:  # assume North America
        return "+1" + digits
    return "+" + digits


class ContactBook:
    def __init__(self, data: ContactsFile | None = None):
        self.data = data or ContactsFile()
        self._by_phone: dict[str, Contact] = {}
        self._by_platform: dict[tuple[str, str], Contact] = {}
        for contact in self.data.contacts:
            for phone in contact.phones:
                self._by_phone[normalize_phone(phone)] = contact
            for key in _platform_ids(contact.discord_ids, contact.ids):
                self._by_platform[key] = contact
        owner = self.data.owner
        self._owner_phones = {normalize_phone(p) for p in owner.phones}
        self._owner_platform = _platform_ids(owner.discord_ids, owner.ids)

    @classmethod
    def load(cls, path: Path) -> ContactBook:
        if not path.exists():
            logger.warning(f"No contacts file at {path}; every caller is treated as unknown (public).")
            return cls()
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        return cls(ContactsFile.model_validate(raw))

    def find_by_name(self, name: str) -> Contact | None:
        wanted = name.strip().lower()
        for contact in self.data.contacts:
            if contact.name.lower() == wanted or contact.name.split()[0].lower() == wanted:
                return contact
        return None

    # --- identification ------------------------------------------------------------

    def identify_phone(
        self,
        number: str | None,
        *,
        stir_verstat: str | None = None,
        unverified_max_tier: Tier = Tier.CONTACTS,
        owner_name: str = "you",
    ) -> CallerIdentity:
        phone = normalize_phone(number)
        verified = (stir_verstat or "").startswith(STIR_VERIFIED)
        shown = phone or "a blocked number"

        if phone and phone in self._owner_phones:
            identity = self.identify_owner("phone", phone, owner_name=owner_name, verified=verified)
            identity = replace(identity, display=f"you - this is your own number ({shown}), so it's probably the real you testing")
        elif phone and (contact := self._by_phone.get(phone)):
            identity = self._from_contact(contact, channel="phone", caller_id=phone, verified=verified)
        else:
            return CallerIdentity(
                channel="phone",
                tier=Tier.PUBLIC,
                display=f"unknown caller ({shown}), not in your contacts",
                caller_id=phone or None,
                verified=verified,
                key=f"phone:{phone}" if phone else None,
            )

        if not verified and identity.tier.rank > unverified_max_tier.rank:
            note = (
                f"Caller ID matches but isn't carrier-verified, so this call gets "
                f"{unverified_max_tier.value} access instead of {identity.tier.value}."
            )
            # Until they're verified, they also don't get the per-person notes or transfers.
            identity = replace(identity, tier=unverified_max_tier, tier_note=note, notes="", allow_transfer=False)
        return identity

    def identify_platform(self, channel: str, user_id: str | None, display_name: str | None = None, *, owner_name: str = "you") -> CallerIdentity:
        uid = str(user_id) if user_id else ""
        label = display_name or (f"user {uid}" if uid else "someone")
        if uid and (channel, uid) in self._owner_platform:
            identity = self.identify_owner(channel, uid, owner_name=owner_name, verified=True)
            return replace(identity, display=f"you - this is your own {channel} account, so it's probably the real you testing")
        if uid and (contact := self._by_platform.get((channel, uid))):
            return self._from_contact(contact, channel=channel, caller_id=uid, verified=True)
        return CallerIdentity(
            channel=channel,
            tier=Tier.PUBLIC,
            display=f"{channel} user \"{label}\", not in your contacts",
            caller_id=uid or None,
            verified=bool(uid),
            key=f"{channel}:{uid}" if uid else None,
        )

    def identify_group(self, channel: str, members: list[tuple[str, str | None]], *, owner_name: str = "you") -> CallerIdentity:
        """Several people at once (a Discord voice channel). Everyone hears the lowest tier."""
        identities = [self.identify_platform(channel, uid, name, owner_name=owner_name) for uid, name in members]
        if len(identities) == 1:
            return identities[0]
        tier = Tier.lowest(*(i.tier for i in identities))
        who = "; ".join(i.display for i in identities)
        return CallerIdentity(
            channel=channel,
            tier=tier,
            display=f"a group of {len(identities)} people: {who}",
            verified=all(i.verified for i in identities),
            tier_note="Several people are on this call, so it uses the lowest access level among them.",
        )

    def identify_contact(self, contact: Contact, *, channel: str, caller_id: str | None = None) -> CallerIdentity:
        """A specific contact, treated as verified (CLI simulations, code-word checks)."""
        caller_id = caller_id or next(iter(contact.phones + contact.discord_ids), "")
        return self._from_contact(contact, channel=channel, caller_id=caller_id, verified=True)

    def identify_owner(self, channel: str, caller_id: str | None, *, owner_name: str, verified: bool) -> CallerIdentity:
        return CallerIdentity(
            channel=channel,
            tier=Tier.TRUSTED,
            display="you - the real you, probably testing",
            name=owner_name,
            caller_id=caller_id,
            verified=verified,
            is_owner=True,
            contact_tier=Tier.TRUSTED,
        )

    @staticmethod
    def _from_contact(contact: Contact, *, channel: str, caller_id: str, verified: bool) -> CallerIdentity:
        rel = f" (your {contact.relationship})" if contact.relationship else ""
        return CallerIdentity(
            channel=channel,
            tier=contact.tier,
            display=f"{contact.name}{rel}",
            name=contact.name,
            relationship=contact.relationship,
            caller_id=caller_id,
            verified=verified,
            notes=contact.notes,
            allow_transfer=contact.allow_transfer,
            key=contact_key(contact.name),
            contact_tier=contact.tier,
        )


def simulated_caller(tier: Tier, *, channel: str = "text", name: str | None = None) -> CallerIdentity:
    """A made-up caller at a given tier, for trying the agent out (CLI chat, browser page)."""
    who = name or {Tier.PUBLIC: "an unknown caller", Tier.CONTACTS: "someone you know", Tier.TRUSTED: "a close friend or family member"}[tier]
    return CallerIdentity(
        channel=channel,
        tier=tier,
        display=f"{who} (a test call from the real you, simulating a {tier.value}-tier caller)",
        name=name,
        verified=True,
        is_test=True,
    )


def voice_chat_caller(tier: Tier) -> CallerIdentity:
    """Everyone in a group voice chat you've joined on your own account (desktop mode).

    Speakers can't be told apart in the mixed audio, so the tier is the one you choose.
    """
    return CallerIdentity(
        channel="desktop",
        tier=tier,
        display="the people in a group voice chat you've joined on your own account (who's speaking isn't known)",
        verified=False,
    )
