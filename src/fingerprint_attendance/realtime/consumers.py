"""A ready WebSocket consumer (``[channels]`` extra).

Clients connect and receive every broadcast event; they may narrow subscriptions by sending
``{"subscribe": ["fpa.device.ABC123"]}`` (group names produced by
``REALTIME_GROUP_NAME_BUILDER``). Access is decided by ``REALTIME_CONSUMER_PERMISSION``. With
owner scoping, a connection only ever receives its own owner's events.
"""

from __future__ import annotations

from typing import Any

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncJsonWebsocketConsumer

from .. import owners
from ..conf import settings
from .backends import ALL_GROUP, owner_group, staff_only

__all__ = ["EventsConsumer", "staff_only"]


class EventsConsumer(AsyncJsonWebsocketConsumer):
    default_groups = [ALL_GROUP]

    async def connect(self) -> None:
        check = settings.import_("REALTIME_CONSUMER_PERMISSION")
        if not check(self.scope):
            await self.close(code=4403)
            return
        self.owner = await database_sync_to_async(owners.scope_owner)(self.scope)
        if self.owner is None:
            await self.close(code=4403)
            return
        self.joined: set[str] = set()
        self.subscribed: list[str] = []
        for group in self.default_groups:
            await self._join(group)
        await self.accept()

    async def _join(self, name: str) -> None:
        group = name if self.owner is owners.ALL_OWNERS else owner_group(self.owner, name)
        await self.channel_layer.group_add(group, self.channel_name)
        self.joined.add(group)
        self.subscribed.append(name)

    async def disconnect(self, code: int) -> None:
        for group in getattr(self, "joined", set()):
            await self.channel_layer.group_discard(group, self.channel_name)

    async def receive_json(self, content: Any, **kwargs: Any) -> None:
        groups = content.get("subscribe") if isinstance(content, dict) else None
        if not isinstance(groups, list):
            return
        # narrowing: leave the catch-all group and join only the requested ones
        for group in list(self.joined):
            await self.channel_layer.group_discard(group, self.channel_name)
        self.joined.clear()
        self.subscribed.clear()
        for group in groups[:50]:
            if isinstance(group, str) and group.startswith("fpa."):
                await self._join(group)
        await self.send_json({"subscribed": sorted(set(self.subscribed))})

    async def fpa_event(self, message: dict[str, Any]) -> None:
        await self.send_json({"event": message["event"], "payload": message["payload"]})
