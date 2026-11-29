"""Live view of connected nodes and their game servers (what the server browser lists)."""
from __future__ import annotations

import asyncio
import itertools
import json
import time
from dataclasses import dataclass, field
from typing import Any

from ..storage.base import GameServer, Node


@dataclass
class LivePlayer:
    user_id: int
    name: str
    team: int = -1
    joined: float = field(default_factory=time.time)


@dataclass
class LiveServer:
    key: str  # the node's own id for the server
    row: GameServer
    link: "NodeLink"
    players: dict[int, LivePlayer] = field(default_factory=dict)
    # The current match is (instance, epoch): the node's id of the running game process (new on every boot) and its
    # match counter. `participants` is everyone admitted to that match, including those who left; it is mirrored in
    # storage (match_participants), which is what a match report is validated against, and never reset by a report.
    instance: str = ""
    epoch: int = 0
    matched: bool = False   # instance / epoch have been set from a node message
    participants: set[int] = field(default_factory=set)
    seen: float = field(default_factory=time.time)
    # Resource numbers the node reports per heartbeat (protocol 2): pid, rss bytes, cpu_seconds, uptime, crashes.
    stats: dict[str, Any] = field(default_factory=dict)
    maps: list[str] = field(default_factory=list)
    modes: list[str] = field(default_factory=list)
    flow: dict[str, Any] = field(default_factory=dict)
    issued_match: str = ""

    @property
    def host(self) -> str:
        return self.link.node.public_host


class OrderFailed(Exception):
    pass


class NodeLink:
    """One connected agent. Orders are JSON messages with an id; the agent answers with an `ack` for that id."""

    ORDER_TIMEOUT = 60

    def __init__(self, node: Node, websocket: Any):
        self.node = node
        self.ws = websocket
        self.servers: dict[str, LiveServer] = {}
        self.port_range: tuple[int, int] = (0, 0)
        # Where the node's game servers read player data: "shim" (join tickets from this Main Server, served by a
        # local shim on the node) or "main" (they talk to a Main Server address directly).
        self.data_source = "main"
        # Node <-> Main Server message version and the orders the node understands (1 / [] for an old node).
        self.protocol = 1
        self.orders: set[str] = {"kick"}
        self.stats: dict[str, Any] = {}  # node-level block of the last heartbeat
        self.remote_control = node.tier == "official"  # community nodes opt in; official nodes default on
        self.rtt_ms: float | None = None
        self.rtt_at = 0.0
        self.ping_sent = 0.0
        # user_id -> when a join ticket was last issued to this node (a player on a "shim" node must have one).
        self.tickets: dict[int, float] = {}
        self.seen = time.time()
        self.credential = ""   # sha256 of the token this connection authenticated with
        self.source = ""       # remote address it connected from
        self.revoked = ""      # reason once the link has been cut by a revalidation
        self._ids = itertools.count(1)
        self._pending: dict[int, asyncio.Future] = {}

    async def send(self, message: dict) -> None:
        await self.ws.send(json.dumps(message))

    async def order(self, kind: str, _timeout: float | None = None, **fields: Any) -> dict:
        if kind not in self.orders:
            raise OrderFailed(f"node '{self.node.name}' (v{self.node.version}) does not support '{kind}'; update it")
        order_id = next(self._ids)
        future = asyncio.get_running_loop().create_future()
        self._pending[order_id] = future
        try:
            await self.send({"type": kind, "id": order_id, **fields})
            reply = await asyncio.wait_for(future, _timeout or self.ORDER_TIMEOUT)
        finally:
            self._pending.pop(order_id, None)
        if not reply.get("ok"):
            raise OrderFailed(reply.get("error") or f"{kind} failed")
        return reply

    def acked(self, message: dict) -> None:
        future = self._pending.get(message.get("id"))
        if future is not None and not future.done():
            future.set_result(message)

    def close(self) -> None:
        for future in self._pending.values():
            if not future.done():
                future.set_exception(OrderFailed("node disconnected"))

    @property
    def free_slots(self) -> int:
        return max(0, self.node.max_servers - len(self.servers)) if self.node.max_servers else 0


class Registry:
    def __init__(self) -> None:
        self.links: dict[int, NodeLink] = {}

    def servers(self) -> list[LiveServer]:
        return [s for link in self.links.values() for s in link.servers.values()]

    def server(self, server_id: int) -> LiveServer | None:
        return next((s for s in self.servers() if s.row.server_id == server_id), None)

    def player_server(self, user_id: int) -> LiveServer | None:
        return next((s for s in self.servers() if user_id in s.players), None)

    def pick_node(self, region: str = "") -> NodeLink | None:
        """Node with the most free server slots, preferring the requested region (PW master selection)."""
        candidates = [link for link in self.links.values() if link.node.enabled and link.free_slots > 0]
        if region:
            local = [link for link in candidates if link.node.region.lower() == region.lower()]
            candidates = local or candidates
        return max(candidates, key=lambda link: link.free_slots, default=None)
