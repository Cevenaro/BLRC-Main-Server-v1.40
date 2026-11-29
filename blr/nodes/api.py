"""WebSocket API for blr-node dedicated server agents (/node and /node/join).

Nodes authenticate via an Ed25519 challenge-response handshake on `/node` after onboarding via `/node/join`
(or via an optional legacy bearer token).
"""
from __future__ import annotations

import asyncio
import base64
import collections
import contextlib
import hashlib
import ipaddress
import json
import secrets
import ssl
import time
from datetime import timedelta
from http import HTTPStatus
from typing import Any

from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed

from .. import log
from ..handlers.base import Context
from ..handlers.game import basic_profile_reply
from ..handlers.inventory import inventory_reply
from ..storage.base import GameServer, Node, OnboardingRequest, utcnow
from .handshake import COMMUNITY_ORDERS, REMOTE_CONTROL_ORDERS, code_for, control18_is_proof, verify
from .registry import LivePlayer, LiveServer, NodeLink, OrderFailed
from .rewards import ReportResult, Status, record_match

logger = log.get("Nodes")
TICKET_WINDOW = 300
WS_MAX_SIZE = 4 * 2 ** 20
REVALIDATE_ON = {"ticket_request", "match_end", "player_joined"}
PARTICIPANT_RETENTION_DAYS = 30
AUTO_ONBOARD_PER_IP_HOUR = 10
MAX_WAITING_PER_SOURCE = 5
MAX_WAITING_TOTAL = 200


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _same_ip(a: str, b: str) -> bool:
    try:
        x, y = ipaddress.ip_address(a), ipaddress.ip_address(b)
    except ValueError:
        return False
    if x.version == 6 and x.ipv4_mapped:
        x = x.ipv4_mapped
    if y.version == 6 and y.ipv4_mapped:
        y = y.ipv4_mapped
    return x == y


def _bearer(connection: ServerConnection) -> str:
    value = connection.request.headers.get("Authorization", "")
    return value[7:].strip() if value.lower().startswith("bearer ") else ""


class NodeService:
    SWEEP_INTERVAL = 5

    def __init__(self, ctx: Context):
        self.ctx = ctx
        self.registry = ctx.nodes
        self._live: set[NodeLink] = set()
        self._reports: dict[int, collections.deque] = {}
        self._join_waiters: dict[str, set[asyncio.Event]] = {}
        self._auto_joins: dict[str, collections.deque] = {}
        self._seats: dict[int, tuple[int, str, str, float]] = {}
        self._pruned = time.time()

    async def start(self) -> Any:
        await self.ctx.storage.delete_game_servers()
        await self._prune_participants()
        cfg = self.ctx.config
        tls = None
        if cfg.nodes.tls_cert:
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.load_cert_chain(cfg.resolve(cfg.nodes.tls_cert), cfg.resolve(cfg.nodes.tls_key) if cfg.nodes.tls_key
                                else None)
        host = cfg.nodes.bind_address or "127.0.0.1"
        hosts = [host] if host in ("0.0.0.0", "::", "127.0.0.1") else [host, "127.0.0.1"]
        if host not in ("127.0.0.1", "::1") and tls is None and not cfg.nodes.require_wireguard:
            logger.warning(f"node API on {host} without TLS: consider setting [nodes] tls_cert for remote nodes")
        server = await serve(self._session, hosts, cfg.node.port, process_request=self._authorize,
                             ssl=tls, ping_interval=20, ping_timeout=20, max_size=WS_MAX_SIZE)
        logger.info(f"listening on {'wss' if tls else 'ws'}://{','.join(hosts)}:{cfg.node.port}"
                    + (" (WireGuard required)" if cfg.nodes.require_wireguard else ""))
        self._sweep_task = asyncio.create_task(self._sweep())
        return server

    def _note_forwarded(self, connection: ServerConnection, request) -> None:
        peer = connection.remote_address[0]
        forwarded = ""
        if peer in ("127.0.0.1", "::1"):
            headers = getattr(request, "headers", None)
            raw = (headers.get("X-Forwarded-For") or "") if headers is not None else ""
            forwarded = raw.split(",")[0].strip()
        connection.blr_forwarded = forwarded

    def _client_source(self, connection: ServerConnection) -> str:
        return getattr(connection, "blr_forwarded", "") or connection.remote_address[0]

    async def _authorize(self, connection: ServerConnection, request) -> Any:
        self._note_forwarded(connection, request)
        token = _bearer(connection)
        path = request.path.split("?")[0]
        if path in ("/", "/node"):
            if token:
                node = await self.ctx.storage.get_node_by_token(token_hash(token))
                if node is not None and node.enabled and node.token_hash:
                    source = self._client_source(connection)
                    if self._source_allowed(node, source):
                        connection.blr_node = node
                        connection.blr_credential = token_hash(token)
                        connection.blr_join = False
                        return None
                    logger.warning(f"[{node.name}] valid token from {source}, but its tunnel address is "
                                   f"{node.wg_ip or 'not set'}")
                    return connection.respond(HTTPStatus.UNAUTHORIZED, "unauthorized\n")
            connection.blr_node = None
            connection.blr_key_auth = True
            return None
        elif path == "/node/join":
            connection.blr_node = None
            connection.blr_join = True
            return None
        logger.warning(f"rejected {connection.remote_address[0]} on {path}")
        return connection.respond(HTTPStatus.UNAUTHORIZED, "unauthorized\n")

    def _source_allowed(self, node, source: str) -> bool:
        if source in ("127.0.0.1", "::1") and getattr(node, "tier", "") != "official":
            return True
        if node.wg_ip:
            return _same_ip(source, node.wg_ip)
        return not self.ctx.config.nodes.require_wireguard

    async def _session(self, connection: ServerConnection) -> None:
        if getattr(connection, "blr_join", False):
            await self._join_session(connection)
        elif getattr(connection, "blr_key_auth", False):
            node = await self._key_hello(connection)
            if node is not None:
                await self._node_session(connection, node)
        elif connection.blr_node is not None:
            await self._node_session(connection, connection.blr_node)

    async def _key_hello(self, connection: ServerConnection):
        """Challenge, then a signed hello. The tier comes from the stored key, not from the hello."""
        nonce = secrets.token_hex(16)
        try:
            await connection.send(json.dumps({"type": "challenge", "nonce": nonce, "time": int(time.time())}))
            raw = await asyncio.wait_for(connection.recv(), 20)
            message = json.loads(raw)
        except (asyncio.TimeoutError, json.JSONDecodeError, ConnectionClosed):
            return None
        public = str(message.get("pubkey") or "").strip().lower()
        if message.get("type") != "hello" or not verify(public, nonce, str(message.get("signature") or "")):
            await connection.send(json.dumps({"type": "error", "error": "bad signature"}))
            return None
        node = await self.ctx.storage.get_node_by_pubkey(public)
        source = self._client_source(connection)
        if node is None:
            node = await self.ctx.storage.bind_node_key(source, public)
        if node is None or not node.enabled:
            await connection.send(json.dumps({"type": "error", "error": "this key is not approved"}))
            return None
        if node.tier == "official" and not self._source_allowed(node, source):
            await connection.send(json.dumps({"type": "error", "error": "official nodes connect from their tunnel address"}))
            return None
        connection.blr_credential = node.token_hash
        connection.blr_hello = message
        return node

    async def _onboarding_settings(self):
        cfg = self.ctx.config.nodes
        return await self.ctx.storage.get_onboarding_settings(
            default_auto=cfg.auto_approve_onboarding,
            default_ttl=cfg.onboarding_ttl,
        )

    def _wake_join(self, code: str) -> None:
        for ev in list(self._join_waiters.get(code.upper(), ())):
            ev.set()

    async def approve_join(self, code: str) -> Node:
        """Approves a pending onboarding request by short code and wakes any open /node/join socket."""
        clean = code.strip().upper()
        req = await self.ctx.storage.get_onboarding_request(clean)
        now_dt = utcnow()
        if req is None or req.status not in ("pending", "deauthed") or req.expires_at <= now_dt:
            raise ValueError(f"no pending onboarding request for code '{clean}'")
        node = await self.ctx.storage.create_community_node(
            name=req.name, region=req.region, public_host=req.public_host,
            pubkey=req.pubkey, version=req.version, force_enable=True,
        )
        await self.ctx.storage.set_onboarding_request_status(clean, "approved")
        self._wake_join(clean)
        logger.info(f"node onboarding {clean} approved as '{node.name}' (id {node.node_id})")
        return node

    async def reject_join(self, code: str) -> None:
        """Rejects a pending onboarding request by short code."""
        clean = code.strip().upper()
        req = await self.ctx.storage.get_onboarding_request(clean)
        if req is None or req.status == "approved":
            raise ValueError(f"no pending onboarding request for code '{clean}'")
        await self.ctx.storage.set_onboarding_request_status(clean, "rejected")
        self._wake_join(clean)
        logger.info(f"node onboarding {clean} rejected")

    async def _join_session(self, connection: ServerConnection) -> None:
        """A node asks for its public key to be approved. Auto-approves when enabled, or queues for 2 days."""
        source = self._client_source(connection)
        try:
            raw = await asyncio.wait_for(connection.recv(), 20)
            if len(raw) > 4096:
                await connection.send(json.dumps({"type": "error", "error": "message is too large"}))
                return
            message = json.loads(raw)
        except (asyncio.TimeoutError, json.JSONDecodeError, ConnectionClosed):
            return
        public = str(message.get("pubkey") or "").strip().lower()
        name = str(message.get("name") or "").strip()
        try:
            code = code_for(public)
        except ValueError:
            await connection.send(json.dumps({"type": "error", "error": "a valid public key and a name are required"}))
            return
        if not name or len(name) > 64:
            await connection.send(json.dumps({"type": "error", "error": "a valid public key and a name are required"}))
            return
        region = str(message.get("region") or "").strip()[:32]
        host = str(message.get("public_host") or "").strip()[:128]
        version = str(message.get("version") or "").strip()[:32]

        existing = await self.ctx.storage.get_node_by_pubkey(public)
        if existing is not None:
            if not existing.enabled:
                await connection.send(json.dumps({"type": "error", "error": "this node has been disabled"}))
                return
            await self.ctx.storage.set_onboarding_request_status(code, "approved")
            await connection.send(json.dumps({"type": "approved", "name": existing.name, "code": code}))
            return

        now_dt = utcnow()
        prev = await self.ctx.storage.get_onboarding_request(code)
        if prev is not None and prev.status == "rejected" and prev.expires_at > now_dt:
            await connection.send(json.dumps({"type": "error", "error": "rejected"}))
            return

        settings = await self._onboarding_settings()
        ttl = max(60, int(settings.ttl_seconds))
        probe = await self._probe_host(host)

        if settings.auto_approve and (prev is None or prev.status != "deauthed"):
            recent = self._auto_joins.setdefault(source, collections.deque())
            now_ts = time.time()
            while recent and now_ts - recent[0] > 3600:
                recent.popleft()
            if len(recent) >= AUTO_ONBOARD_PER_IP_HOUR:
                await connection.send(json.dumps({
                    "type": "error",
                    "error": "too many automatic onboarding requests from this address; try again later",
                }))
                return
            node = await self.ctx.storage.create_community_node(
                name=name, region=region, public_host=host, pubkey=public, version=version,
            )
            recent.append(now_ts)
            if prev is not None:
                await self.ctx.storage.set_onboarding_request_status(code, "approved")
            logger.info(f"node onboarding {code} auto-approved as '{node.name}' (id {node.node_id}) "
                        f"from {source}, host probe {probe}")
            with contextlib.suppress(ConnectionClosed):
                await connection.send(json.dumps({
                    "type": "approved", "name": node.name, "code": code, "auto": True,
                }))
            return

        await self.ctx.storage.prune_onboarding_requests(now_dt)
        waiting = await self.ctx.storage.list_onboarding_requests(now_dt)
        other_from_source = sum(1 for r in waiting if r.source == source and r.code != code)
        if other_from_source >= MAX_WAITING_PER_SOURCE:
            await connection.send(json.dumps({"type": "error", "error": "this address already has too many waiting requests"}))
            return
        if len(waiting) >= MAX_WAITING_TOTAL and all(r.code != code for r in waiting):
            await connection.send(json.dumps({"type": "error", "error": "too many nodes are waiting"}))
            return

        created_at = prev.created_at if (prev and prev.status == "pending" and prev.expires_at > now_dt) else now_dt
        expires_at = now_dt + timedelta(seconds=ttl)
        req = OnboardingRequest(
            code=code, pubkey=public, name=name, region=region, public_host=host,
            source=source, version=version, probe=probe, status="pending",
            created_at=created_at, expires_at=expires_at,
        )
        await self.ctx.storage.upsert_onboarding_request(req)
        logger.info(f"node onboarding {code} queued for '{name}' from {source} (ttl {ttl}s, approve with `approve {code}`)")

        waiter = asyncio.Event()
        self._join_waiters.setdefault(code, set()).add(waiter)
        closed_task = asyncio.create_task(connection.wait_closed())
        try:
            await connection.send(json.dumps({"type": "pending", "code": code, "expires_in": ttl}))
            while not closed_task.done():
                now_check = utcnow()
                approved_node = await self.ctx.storage.get_node_by_pubkey(public)
                if approved_node is not None and approved_node.enabled:
                    await connection.send(json.dumps({"type": "approved", "name": approved_node.name, "code": code}))
                    return
                cur = await self.ctx.storage.get_onboarding_request(code)
                if cur is None or cur.status == "rejected":
                    await connection.send(json.dumps({"type": "error", "error": "rejected"}))
                    return
                if cur.status == "approved":
                    await connection.send(json.dumps({"type": "approved", "name": cur.name, "code": code}))
                    return
                remaining = (cur.expires_at - now_check).total_seconds()
                if remaining <= 0:
                    await connection.send(json.dumps({"type": "expired"}))
                    return
                waiter.clear()
                wake_task = asyncio.create_task(waiter.wait())
                try:
                    await asyncio.wait(
                        {wake_task, closed_task},
                        timeout=min(5.0, max(0.5, remaining)),
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    wake_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await wake_task
        except ConnectionClosed:
            pass
        finally:
            closed_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await closed_task
            bucket = self._join_waiters.get(code)
            if bucket is not None:
                bucket.discard(waiter)
                if not bucket:
                    self._join_waiters.pop(code, None)

    async def _probe_host(self, host: str) -> bool:
        """UDP 8999 is the server-browser ping. A reply means that address is running a node."""
        if not host or len(host) > 253:
            return False
        frame = bytes.fromhex("3c3c3c00083e3e3e")
        got = asyncio.Event()

        class Probe(asyncio.DatagramProtocol):
            def datagram_received(self, data, addr):
                got.set()

        loop = asyncio.get_running_loop()
        try:
            transport, _ = await loop.create_datagram_endpoint(Probe, local_addr=("0.0.0.0", 0))
        except OSError:
            return False
        try:
            transport.sendto(frame, (host, 8999))
            await asyncio.wait_for(got.wait(), 1.5)
            return True
        except asyncio.TimeoutError:
            return False
        finally:
            transport.close()

    async def _prune_participants(self) -> None:
        try:
            gone = await self.ctx.storage.prune_participants(utcnow() - timedelta(days=PARTICIPANT_RETENTION_DAYS))
            if gone:
                logger.info(f"pruned {gone} old match participation row(s)")
            await self.ctx.storage.prune_onboarding_requests(utcnow())
        except Exception as ex:
            logger.warning(f"could not prune match participation: {ex!r}")

    def _reports_exhausted(self, node_id: int) -> bool:
        recent = self._reports.setdefault(node_id, collections.deque())
        while recent and time.time() - recent[0] > 3600:
            recent.popleft()
        return len(recent) >= self.ctx.config.rewards.max_reports_per_hour

    async def _revoked(self, link: NodeLink) -> str:
        try:
            node = await self.ctx.storage.get_node(link.node.node_id)
        except Exception as ex:
            logger.warning(f"[{link.node.name}] could not revalidate: {ex!r}")
            return ""
        if node is None:
            return "node deleted"
        if node.token_hash != link.credential:
            return "token rotated"
        if not node.enabled:
            return "node disabled"
        if not self._source_allowed(node, link.source):
            return "address no longer allowed"
        link.node.wg_ip, link.node.enabled = node.wg_ip, node.enabled
        return ""

    async def _drop_if_revoked(self, link: NodeLink) -> bool:
        reason = await self._revoked(link)
        if reason:
            logger.warning(f"[{link.node.name}] revoked ({reason}), closing the link")
            link.revoked = reason
            try:
                await link.ws.close(4001, reason)
            except Exception:
                pass
        return bool(reason)

    async def _node_session(self, connection: ServerConnection, node) -> None:
        link = NodeLink(node, connection)
        link.credential = getattr(connection, "blr_credential", "")
        link.source = self._client_source(connection)
        self._live.add(link)
        pending = getattr(connection, "blr_hello", None)
        if pending:
            try:
                await self._node_message(link, pending)
            except Exception as ex:
                logger.error(f"[{node.name}] hello: {ex!r}")
        try:
            async for raw in connection:
                try:
                    message = json.loads(raw)
                except json.JSONDecodeError:
                    logger.warning(f"[{node.name}] bad JSON")
                    continue
                link.seen = time.time()
                try:
                    await self._node_message(link, message)
                except Exception as ex:
                    logger.error(f"[{node.name}] {message.get('type')}: {ex!r}")
        except ConnectionClosed:
            pass
        finally:
            self._live.discard(link)
            if self.registry.links.get(node.node_id) is link:
                del self.registry.links[node.node_id]
                await self.ctx.storage.delete_game_servers(node_id=node.node_id)
            link.close()
            logger.info(f"[{node.name}] disconnected, {len(link.servers)} server(s) dropped")

    async def _node_message(self, link: NodeLink, m: dict) -> None:
        kind = m.get("type")
        if link.revoked:
            return
        if kind in REVALIDATE_ON and await self._drop_if_revoked(link):
            return
        if kind == "ack":
            link.acked(m)
        elif kind == "hello":
            await self._hello(link, m)
        elif link.node.node_id not in self.registry.links:
            await link.send({"type": "error", "error": "hello first"})
        elif kind == "pong":
            sent = float(m.get("t") or 0)
            if sent > 0:
                link.rtt_ms = round(max(0.0, (time.time() - sent) * 1000))
                link.rtt_at = time.time()
        elif kind == "heartbeat":
            reported = {str(s.get("key")) for s in m.get("servers", [])}
            node_block = m.get("node") or {}
            link.stats = node_block or link.stats
            if "remote_control" in node_block:
                link.remote_control = bool(node_block["remote_control"])
            for raw in m.get("servers", []):
                await self._upsert(link, raw)
            for key in [k for k in link.servers if k not in reported]:
                await self._remove(link, key, "missing from heartbeat")
        elif kind == "server_started":
            await self._upsert(link, m.get("server", {}))
        elif kind == "server_stopped":
            await self._remove(link, str(m.get("key")), m.get("reason", ""))
        elif kind == "player_joined":
            await self._joined(link, m)
        elif kind == "player_left":
            server = link.servers.get(str(m.get("key")))
            if server is not None:
                left = server.players.pop(int(m.get("user_id", 0)), None)
                if left:
                    logger.info(f"[{server.row.name}] {left.name} ({left.user_id}) left")
        elif kind == "ticket_request":
            await self._ticket(link, m)
        elif kind == "match_start":
            match_id = secrets.token_hex(16)
            server = link.servers.get(str(m.get("key")))
            if server is not None:
                server.issued_match = match_id
            await link.send({"type": "match_assigned", "key": m.get("key"), "instance": m.get("instance"),
                             "epoch": m.get("epoch"), "match_id": match_id})
        elif kind == "match_end":
            server = link.servers.get(str(m.get("key")))
            if self._reports_exhausted(link.node.node_id):
                result = ReportResult(Status.REJECTED, "too many match reports this hour")
                logger.warning(f"[{link.node.name}] match report {m.get('match_uid')} dropped: {result.reason}")
            else:
                result = await record_match(self.ctx, link.node.node_id, server, m)
                if result.status is Status.RECORDED:
                    self._reports.setdefault(link.node.node_id, collections.deque()).append(time.time())
            await link.send({"type": "match_ack", "match_uid": str(m.get("match_uid", "")),
                             "status": result.status.value, "reason": result.reason})
        else:
            logger.warning(f"[{link.node.name}] unknown message {kind}")

    async def _ticket(self, link: NodeLink, m: dict) -> None:
        user_id = int(m.get("user_id", 0))
        client_ip = str(m.get("client_ip") or "")
        reply: dict[str, Any] = {"type": "join_ticket", "req": m.get("req"), "user_id": user_id, "ok": False}
        session = self.ctx.sessions.get(user_id) if user_id > 0 else None
        proved = control18_is_proof(str(m.get("control18") or ""))
        key = str(m.get("key") or m.get("server_key") or "")
        seat = self._seats.get(user_id)
        if (user_id > 0 and seat is not None and time.time() - seat[3] < TICKET_WINDOW
                and seat[1] and key and (seat[0] != link.node.node_id or seat[1] != key)):
            logger.warning(f"[{link.node.name}] no join ticket for user {user_id}: already on another server")
            await link.send(reply)
            return
        if (not proved and link.node.tier != "official" and self.ctx.config.nodes.require_session
                and (session is None or (client_ip and session.ip != client_ip))):
            logger.warning(f"[{link.node.name}] no join ticket for user {user_id}: login IP does not match")
            await link.send(reply)
            return
        if user_id > 0 and (session is not None or not self.ctx.config.nodes.require_session):
            profile = await basic_profile_reply(self.ctx, user_id)
            inventory, count = await inventory_reply(self.ctx, user_id)
            reply |= {"ok": True,
                      "profile": base64.b64encode(profile if isinstance(profile, bytes) else profile.encode()).decode(),
                      "inventory": base64.b64encode(inventory).decode()}
            link.tickets[user_id] = time.time()
            server = link.servers.get(key)
            match_id = server.issued_match if server is not None else ""
            self._seats[user_id] = (link.node.node_id, key, match_id, time.time())
            if server is not None and server.instance and user_id not in server.participants:
                server.participants.add(user_id)
                await self.ctx.storage.add_participants(link.node.node_id, server.instance, server.epoch, [user_id])
            logger.info(f"[{link.node.name}] join ticket for user {user_id}: {count} items, "
                        f"{len(reply['inventory'])} bytes")
        else:
            logger.warning(f"[{link.node.name}] no join ticket for user {user_id}: not logged in")
        await link.send(reply)

    async def _hello(self, link: NodeLink, m: dict) -> None:
        node = link.node
        old = self.registry.links.get(node.node_id)
        if old is not None and old is not link:
            logger.warning(f"[{node.name}] replaced an older connection")
            await old.ws.close(1000, "replaced")
        node.version = str(m.get("version", ""))[:32]
        node.max_servers = int(m.get("max_servers", 0))
        reported_host = str(m.get("public_host", "")).strip()[:128]
        reported_region = str(m.get("region", "")).strip()[:32]
        if node.tier != "official":
            if reported_host:
                node.public_host = reported_host
            if reported_region:
                node.region = reported_region
        else:
            node.public_host = node.public_host or reported_host
            node.region = node.region or reported_region
        node.last_seen = utcnow()
        await self.ctx.storage.touch_node(node)
        ports = m.get("port_range") or [0, 0]
        link.port_range = (int(ports[0]), int(ports[1]))
        link.data_source = "shim" if m.get("data_source") == "shim" else "main"
        link.protocol = int(m.get("protocol", 1) or 1)
        if "remote_control" in m:
            link.remote_control = bool(m["remote_control"])
        else:
            link.remote_control = node.tier == "official"
        if link.protocol < 3:
            logger.warning(f"[{node.name}] protocol {link.protocol} node: its match reports carry no instance / "
                           f"epoch and will be rejected (unpaid); update blr-node")
        if link.protocol >= 2:
            link.orders = {str(o) for o in m.get("orders", [])} & REMOTE_CONTROL_ORDERS
        if node.tier != "official":
            link.orders &= COMMUNITY_ORDERS
            link.data_source = "shim"
        self.registry.links[node.node_id] = link
        logger.info(f"[{node.name}] online: region {node.region or '-'}, host {node.public_host or '-'}, "
                    f"v{node.version}, {node.max_servers} slot(s), tier {node.tier}")
        await link.send({"type": "welcome", "node_id": node.node_id, "name": node.name,
                         "heartbeat_timeout": self.ctx.config.nodes.heartbeat_timeout,
                         "tier": node.tier, "scopes": sorted(link.orders),
                         "data_source": link.data_source})
        for raw in m.get("servers", []):
            await self._upsert(link, raw)

    async def _upsert(self, link: NodeLink, raw: dict) -> LiveServer:
        key = str(raw.get("key"))
        server = link.servers.get(key)
        row = GameServer(server_id=server.row.server_id if server else 0, node_id=link.node.node_id,
                         port=int(raw.get("port", 0)), name=str(raw.get("name", ""))[:64],
                         map=str(raw.get("map", ""))[:64], game_mode=str(raw.get("mode", ""))[:32],
                         players=int(raw.get("players", 0)), bots=int(raw.get("bots", 0)),
                         max_players=int(raw.get("max_players", 16)), has_password=bool(raw.get("has_password")),
                         persistent=bool(raw.get("persistent")), state=str(raw.get("state", "running"))[:16],
                         started=server.row.started if server else utcnow(), updated=utcnow())
        row.server_id = await self.ctx.storage.save_game_server(row)
        if server is None:
            server = LiveServer(key=key, row=row, link=link)
            link.servers[key] = server
            logger.info(f"[{link.node.name}] server {row.server_id} '{row.name}' {row.map} {row.game_mode} "
                        f"on {link.node.public_host}:{row.port} ({row.state})")
        server.row, server.seen = row, time.time()
        server.stats = {k: raw[k] for k in ("pid", "rss", "cpu_seconds", "uptime", "crashes") if k in raw}
        server.flow = {
            k: raw[k]
            for k in (
                "world", "level", "levels", "game_status", "game_flow", "menu_time",
                "next_map", "next_map_name", "next_game_class", "player_wait", "min_to_start",
                "countdown_started", "last_transition", "matches_started",
                "playlist", "min_players", "goal_score", "time_limit", "min_level", "max_level",
                "repeat_maps", "repeat_modes",
            )
            if k in raw
        }
        if isinstance(raw.get("maps"), list):
            server.maps = [str(item) for item in raw["maps"] if str(item).strip()][:16]
        if isinstance(raw.get("modes"), list):
            server.modes = [str(item) for item in raw["modes"] if str(item).strip()][:16]
        await self._sync_match(server, raw)
        if "player_list" in raw:
            listed = {int(p.get("user_id", 0)): p for p in raw["player_list"]}
            for user_id in [u for u in server.players if u not in listed]:
                del server.players[user_id]
            for user_id, p in listed.items():
                if user_id > 0 and user_id not in server.players:
                    await self._admit(link, server, user_id, str(p.get("name", "")), int(p.get("player_id", 0)),
                                      int(p.get("team", -1)))
        return server

    async def _sync_match(self, server: LiveServer, m: dict) -> None:
        instance, epoch = str(m.get("instance", ""))[:40], int(m.get("epoch", 0) or 0)
        if server.matched and (instance, epoch) == (server.instance, server.epoch):
            return
        carried = set(server.players) if server.matched else set()
        server.instance, server.epoch, server.matched = instance, epoch, True
        storage, node_id = self.ctx.storage, server.link.node.node_id
        server.participants = (await storage.list_participants(node_id, instance, epoch)) if instance else set()
        if carried and instance:
            server.participants |= carried
            await storage.add_participants(node_id, instance, epoch, carried)

    async def _admit(self, link: NodeLink, server: LiveServer, user_id: int, name: str, player_id: int,
                     team: int) -> bool:
        if user_id not in server.participants:
            session = self.ctx.sessions.get(user_id) if user_id > 0 else None
            reason = ""
            if session is None and self.ctx.config.nodes.require_session:
                reason = "Not logged in"
            elif (link.data_source == "shim" and user_id > 0
                  and time.time() - link.tickets.get(user_id, 0) > TICKET_WINDOW):
                reason = "No join ticket"
            if reason:
                logger.warning(f"[{server.row.name}] {name} (user {user_id}) refused: {reason}, kicking")
                asyncio.create_task(self._kick(server, player_id, user_id, name, reason))
                return False
        server.players[user_id] = LivePlayer(user_id, name, team)
        if user_id > 0 and user_id not in server.participants:
            needs_ticket = link.data_source == "shim"
            if needs_ticket and time.time() - link.tickets.get(user_id, 0) > TICKET_WINDOW:
                logger.warning(f"[{server.row.name}] {name} (user {user_id}) has no ticket for this match, not paid")
            else:
                server.participants.add(user_id)
                if server.instance:
                    await self.ctx.storage.add_participants(link.node.node_id, server.instance, server.epoch, [user_id])
        return True

    async def _remove(self, link: NodeLink, key: str, reason: str) -> None:
        server = link.servers.pop(key, None)
        if server is not None:
            await self.ctx.storage.delete_game_servers(server_id=server.row.server_id)
            logger.info(f"[{link.node.name}] server {server.row.server_id} '{server.row.name}' stopped"
                        + (f": {reason}" if reason else ""))

    async def _joined(self, link: NodeLink, m: dict) -> None:
        server = link.servers.get(str(m.get("key")))
        if server is None:
            return
        await self._sync_match(server, m)
        user_id, player_id = int(m.get("user_id", 0)), int(m.get("player_id", 0))
        name = str(m.get("name", ""))
        if await self._admit(link, server, user_id, name, player_id, int(m.get("team", -1))):
            logger.info(f"[{server.row.name}] {name} ({user_id}) joined")

    async def _kick(self, server: LiveServer, player_id: int, user_id: int, name: str, reason: str) -> None:
        try:
            await server.link.order("kick", key=server.key, player_id=player_id, user_id=user_id, reason=reason)
            logger.info(f"[{server.row.name}] kicked {name}: {reason}")
        except (OrderFailed, asyncio.TimeoutError, ConnectionClosed) as ex:
            logger.warning(f"[{server.row.name}] kick {name} failed: {ex}")

    async def _sweep(self) -> None:
        timeout = self.ctx.config.nodes.heartbeat_timeout
        while True:
            await asyncio.sleep(self.SWEEP_INTERVAL)
            now = time.time()
            if now - self._pruned > 3600:
                self._pruned = now
                await self._prune_participants()
            for link in list(self._live):
                if not link.revoked:
                    await self._drop_if_revoked(link)
            for link in list(self.registry.links.values()):
                if now - link.ping_sent >= 30:
                    link.ping_sent = now
                    try:
                        await link.send({"type": "ping", "t": now})
                    except Exception:
                        pass
                if now - link.seen > timeout:
                    logger.warning(f"[{link.node.name}] no heartbeat for {timeout}s, dropping")
                    await link.ws.close(1011, "heartbeat timeout")
                    continue
                for key, server in list(link.servers.items()):
                    if now - server.seen > timeout:
                        await self._remove(link, key, "no heartbeat")
