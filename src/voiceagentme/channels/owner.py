"""Owner API: set your status and clear messages from anything that can make HTTP requests.

Every request needs `Authorization: Bearer <BRIDGE_TOKEN>`. The Discord bridge also sends
`X-Discord-User-Id`, and then the request only succeeds if that user is you
(owner.discord_ids in contacts.yaml), so other people in your server can't use /status.

    GET    /owner/status                  current status lines, by tier
    POST   /owner/status                  {"text": "...", "tier": "contacts", "for": "2h" | "until": "6pm"}
    DELETE /owner/status[?tier=trusted]   clear one tier's line, or all of them
    GET    /owner/messages                messages you haven't dealt with yet
    POST   /owner/messages/done           {"ids": ["a1b2c3"]} or {"all": true}

Handy for a phone shortcut ("Hey Siri, I'm driving") or a home-automation hook.
"""

from __future__ import annotations

import hmac
import os
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from ..agent.timefmt import parse_duration, parse_until
from ..knowledge.tiers import CALLER_TIERS, Tier
from .context import AppContext


class StatusRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    text: str
    tier: str | None = None
    for_: str | None = Field(default=None, alias="for")
    until: str | None = None


class DoneRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ids: list[str] = Field(default_factory=list)
    all: bool = False


class OwnerAPI:
    def __init__(self, ctx: AppContext):
        self.ctx = ctx

    def router(self) -> APIRouter:
        router = APIRouter(prefix="/owner", dependencies=[Depends(self._authorize)])
        router.add_api_route("/status", self.get_status, methods=["GET"])
        router.add_api_route("/status", self.set_status, methods=["POST"])
        router.add_api_route("/status", self.clear_status, methods=["DELETE"])
        router.add_api_route("/messages", self.list_messages, methods=["GET"])
        router.add_api_route("/messages/done", self.mark_done, methods=["POST"])
        return router

    def _authorize(
        self,
        authorization: str = Header(default=""),
        x_discord_user_id: str | None = Header(default=None),
    ) -> None:
        expected = os.environ.get("BRIDGE_TOKEN", "")
        if not expected:
            raise HTTPException(status_code=503, detail="BRIDGE_TOKEN isn't set on the server")
        token = authorization.removeprefix("Bearer ").strip()
        if not hmac.compare_digest(token.encode(), expected.encode()):
            raise HTTPException(status_code=401, detail="Wrong or missing token")
        if x_discord_user_id is not None:
            owner_ids = {str(i) for i in self.ctx.contacts().data.owner.discord_ids}
            if x_discord_user_id not in owner_ids:
                raise HTTPException(status_code=403, detail="Only the owner can do that")

    # --- status ------------------------------------------------------------------------

    def get_status(self) -> dict:
        tz = self.ctx.live.tz
        now = datetime.now(UTC)
        return {
            "lines": [
                {
                    "tier": tier.value,
                    "text": line.text,
                    "set_at": line.set_at.isoformat(),
                    "expires_at": line.expires_at.isoformat() if line.expires_at else None,
                    "described": line.describe(tz, now),
                }
                for tier, line in sorted(self.ctx.live.status.current(now).items(), key=lambda kv: kv[0].rank)
            ]
        }

    def set_status(self, body: StatusRequest) -> dict:
        settings = self.ctx.settings
        now = datetime.now(UTC)
        try:
            tier = Tier.parse(body.tier) if body.tier else settings.status.default_tier
            if tier not in CALLER_TIERS:
                raise ValueError("tier must be public, contacts, or trusted")
            expires = None
            if body.for_:
                expires = now + parse_duration(body.for_)
            elif body.until:
                expires = parse_until(body.until, self.ctx.live.tz, now)
            line = self.ctx.live.status.set(body.text, tier, expires_at=expires, now=now)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from None
        return {"ok": True, "described": line.describe(self.ctx.live.tz, now), "tier": line.tier.value}

    def clear_status(self, tier: str | None = None) -> dict:
        try:
            target = Tier.parse(tier) if tier else None
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from None
        return {"ok": True, "cleared": self.ctx.live.status.clear(target)}

    # --- messages ----------------------------------------------------------------------

    def list_messages(self) -> dict:
        memory = self.ctx.live.memory
        if memory is None:
            return {"messages": []}
        return {
            "messages": [
                {
                    "id": m.id,
                    "from": m.caller,
                    "text": m.text,
                    "urgency": m.urgency,
                    "callback": m.callback,
                    "at": m.at.isoformat(),
                }
                for m in memory.open_messages()
            ]
        }

    def mark_done(self, body: DoneRequest) -> dict:
        memory = self.ctx.live.memory
        if memory is None:
            raise HTTPException(status_code=400, detail="Memory is turned off (memory.enabled)")
        if not body.all and not body.ids:
            raise HTTPException(status_code=400, detail='Send {"ids": [...]} or {"all": true}')
        return {"ok": True, "marked": memory.mark_done(None if body.all else body.ids)}
