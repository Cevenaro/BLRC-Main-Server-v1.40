"""Single-file JSON backend for development without MySQL."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import secrets
from dataclasses import asdict, replace
from datetime import datetime
from pathlib import Path

from .base import (FIRST_USER_ID, PROFILE_FIELDS, Account, CatalogItem, Clan, Friend, GameServer,
                   InventoryItem, Mail, MatchPlayer, MatchResult, NameTaken, Node, OnboardingRequest,
                   OnboardingSettings, Outcome, Profile, Storage, StoreItem, StorePrice, Transaction, utcnow)


def _dump(obj: dict) -> dict:
    out = {}
    for k, v in obj.items():
        if isinstance(v, bytes):
            out[k] = {"b64": base64.b64encode(v).decode()}
        elif isinstance(v, datetime):
            out[k] = {"dt": v.isoformat()}
        else:
            out[k] = v
    return out


def _load(obj: dict) -> dict:
    out = {}
    for k, v in obj.items():
        if isinstance(v, dict) and "b64" in v:
            out[k] = base64.b64decode(v["b64"])
        elif isinstance(v, dict) and "dt" in v:
            out[k] = datetime.fromisoformat(v["dt"])
        else:
            out[k] = v
    return out


class JsonStorage(Storage):
    def __init__(self, path: Path):
        self._path = path
        self._lock = asyncio.Lock()
        self._reset()

    def _reset(self) -> None:
        self._accounts: dict[int, Account] = {}
        self._profiles: dict[int, Profile] = {}
        self._funds: dict[int, tuple[int, int]] = {}
        self._catalog: list[CatalogItem] = []
        self._inventory: list[InventoryItem] = []
        self._clans: dict[int, Clan] = {}
        self._clan_members: dict[int, tuple[int, int]] = {}
        self._store_items: dict[int, StoreItem] = {}
        self._prices: dict[tuple[int, int, int], int] = {}
        self._stats: dict[int, dict[str, int]] = {}
        self._friends: list[Friend] = []
        self._mail: dict[str, Mail] = {}
        self._transactions: list[Transaction] = []
        self._nodes: dict[int, Node] = {}
        self._game_servers: dict[tuple[int, int], GameServer] = {}
        self._matches: list[MatchResult] = []
        self._participants: dict[tuple[int, str, int, int], str] = {}   # (node, instance, epoch, user) -> first seen
        self._onboarding_settings: OnboardingSettings | None = None
        self._onboarding_requests: dict[str, OnboardingRequest] = {}

    async def open(self) -> None:
        self._load()

    def _load(self) -> None:
        self._reset()
        if not self._path.exists():
            return
        raw = json.loads(self._path.read_text(encoding="utf-8"))
        self._accounts = {a["user_id"]: Account(**_load(a)) for a in raw.get("accounts", [])}
        self._profiles = {p["user_id"]: Profile(**_load(p)) for p in raw.get("profiles", [])}
        self._funds = {int(k): tuple(v) for k, v in raw.get("funds", {}).items()}
        self._catalog = [CatalogItem(**c) for c in raw.get("catalog", [])]
        self._inventory = [InventoryItem(**_load(i)) for i in raw.get("inventory", [])]
        self._clans = {c["clan_id"]: Clan(**c) for c in raw.get("clans", [])}
        self._clan_members = {int(k): tuple(v) for k, v in raw.get("clan_members", {}).items()}
        self._store_items = {s["item_id"]: StoreItem(**_load(s)) for s in raw.get("store_items", [])}
        self._prices = {(p[0], p[1], p[2]): p[3] for p in raw.get("store_prices", [])}
        self._stats = {int(k): v for k, v in raw.get("stats", {}).items()}
        self._friends = [Friend(**_load(f)) for f in raw.get("friends", [])]
        self._mail = {m["mail_id"]: Mail(**(_load(m) | {"items": tuple(m["items"])})) for m in raw.get("mail", [])}
        self._transactions = [Transaction(**_load(t)) for t in raw.get("transactions", [])]
        self._nodes = {n["node_id"]: Node(**_load(n)) for n in raw.get("nodes", [])}
        self._matches = [MatchResult(**(_load(m) | {"players": [MatchPlayer(**p) for p in m["players"]]}))
                         for m in raw.get("matches", [])]
        self._participants = {(p[0], p[1], p[2], p[3]): p[4] for p in raw.get("participants", [])}
        raw_os = raw.get("onboarding_settings")
        self._onboarding_settings = OnboardingSettings(**_load(raw_os)) if isinstance(raw_os, dict) else None
        self._onboarding_requests = {
            r["code"].upper(): OnboardingRequest(**_load(r))
            for r in raw.get("onboarding_requests", [])
        }

    def _save(self) -> None:
        """Persists everything. Callers mutate memory first, so when the write fails the in-memory state is rolled
        back to what is on disk (otherwise a retry would see work that was never stored, e.g. a 'duplicate' match)."""
        try:
            self._write()
        except BaseException:
            servers = self._game_servers  # runtime-only, not in the file
            self._load()
            self._game_servers = servers
            raise

    def _write(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        raw = {
            "accounts": [_dump(asdict(a)) for a in self._accounts.values()],
            "profiles": [_dump(asdict(p)) for p in self._profiles.values()],
            "funds": {str(k): list(v) for k, v in self._funds.items()},
            "catalog": [asdict(c) for c in self._catalog],
            "inventory": [_dump(asdict(i)) for i in self._inventory],
            "clans": [asdict(c) for c in self._clans.values()],
            "clan_members": {str(k): list(v) for k, v in self._clan_members.items()},
            "store_items": [_dump(asdict(s)) for s in self._store_items.values()],
            "store_prices": [[*k, v] for k, v in self._prices.items()],
            "stats": {str(k): v for k, v in self._stats.items()},
            "friends": [_dump(asdict(f)) for f in self._friends],
            "mail": [_dump(asdict(m)) for m in self._mail.values()],
            "transactions": [_dump(asdict(t)) for t in self._transactions],
            "nodes": [_dump(asdict(n)) for n in self._nodes.values()],
            "matches": [_dump(asdict(m) | {"players": [asdict(p) for p in m.players]}) for m in self._matches],
            "participants": [[*k, seen] for k, seen in self._participants.items()],
            "onboarding_settings": _dump(asdict(self._onboarding_settings)) if self._onboarding_settings else None,
            "onboarding_requests": [_dump(asdict(r)) for r in self._onboarding_requests.values()],
        }
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(raw, indent=1), encoding="utf-8")
        os.replace(tmp, self._path)

    # Reads return copies, like a database would: changing a returned object does nothing until it is saved.
    async def get_account(self, name: str) -> Account | None:
        lowered = name.lower()
        found = next((a for a in self._accounts.values() if a.name.lower() == lowered), None)
        return replace(found) if found else None

    async def get_account_by_id(self, user_id: int) -> Account | None:
        found = self._accounts.get(user_id)
        return replace(found) if found else None

    async def create_account(self, name: str, pass_hash: str, steam_id: int = 0) -> Account:
        async with self._lock:
            if await self.get_account(name):
                raise ValueError(f"account '{name}' already exists")
            user_id = max(self._accounts, default=FIRST_USER_ID - 1) + 1
            account = Account(user_id=user_id, name=name, pass_hash=pass_hash, steam_id=steam_id)
            self._accounts[user_id] = account
            self._save()
            return replace(account)

    async def update_account(self, account: Account) -> None:
        async with self._lock:
            self._accounts[account.user_id] = replace(account)
            self._save()

    async def list_accounts(self) -> list[Account]:
        return [replace(a) for a in sorted(self._accounts.values(), key=lambda a: a.user_id)]

    async def get_profile(self, user_id: int) -> Profile | None:
        found = self._profiles.get(user_id)
        return replace(found) if found else None

    async def save_profile(self, profile: Profile) -> None:
        async with self._lock:
            self._profiles[profile.user_id] = replace(profile)
            self._save()

    async def insert_profile(self, profile: Profile) -> bool:
        async with self._lock:
            if profile.user_id in self._profiles:
                return False
            self._profiles[profile.user_id] = replace(profile)
            self._save()
            return True

    async def update_profile(self, user_id: int, **fields) -> None:
        unknown = set(fields) - PROFILE_FIELDS
        if unknown:
            raise ValueError(f"unknown profile fields {sorted(unknown)}")
        async with self._lock:
            profile = self._profiles.get(user_id)
            if profile is None:
                return
            name = fields.get("player_name")
            if name and any(p.player_name.lower() == name.lower() and p.user_id != user_id
                            for p in self._profiles.values()):
                raise NameTaken(name)
            for key, value in fields.items():
                if key == "unlocks_or":
                    profile.unlocks |= value
                else:
                    setattr(profile, key, value)
            self._save()

    async def add_experience(self, user_id: int, amount: int) -> int | None:
        async with self._lock:
            profile = self._profiles.get(user_id)
            if profile is None:
                return None
            profile.experience = max(0, profile.experience + amount)
            self._save()
            return profile.experience

    async def player_name_taken(self, name: str, exclude_user_id: int) -> bool:
        lowered = name.lower()
        return any(p.player_name.lower() == lowered and p.user_id != exclude_user_id for p in self._profiles.values())

    async def find_profiles(self, name: str, exact: bool, limit: int = 20) -> list[Profile]:
        lowered = name.lower()
        found = [p for p in self._profiles.values()
                 if (p.player_name.lower() == lowered if exact else lowered in p.player_name.lower())]
        return sorted(found, key=lambda p: p.player_name.lower())[:limit]

    async def get_node_by_token(self, token_hash: str) -> Node | None:
        return next((n for n in self._nodes.values() if n.token_hash == token_hash), None)

    async def get_node(self, node_id: int) -> Node | None:
        found = self._nodes.get(node_id)
        return replace(found) if found else None

    async def list_nodes(self) -> list[Node]:
        return [replace(n) for n in sorted(self._nodes.values(), key=lambda x: x.node_id)]

    async def delete_node(self, node_id: int) -> bool:
        async with self._lock:
            removed = self._nodes.pop(node_id, None)
            if removed is None:
                return False
            self._save()
            return True

    async def get_node_by_pubkey(self, pubkey: str) -> Node | None:
        return next((n for n in self._nodes.values() if n.pubkey == pubkey), None)

    async def bind_node_key(self, source_ip: str, pubkey: str) -> Node | None:
        for node in self._nodes.values():
            if node.enabled and node.wg_ip == source_ip and not node.pubkey:
                node.pubkey = pubkey
                node.tier = "official"
                self._save()
                return node
        return None

    async def get_onboarding_settings(self, default_auto: bool = False,
                                      default_ttl: int = 172_800) -> OnboardingSettings:
        if self._onboarding_settings is not None:
            return replace(self._onboarding_settings)
        return OnboardingSettings(auto_approve=bool(default_auto), ttl_seconds=max(60, int(default_ttl)))

    async def set_onboarding_settings(self, auto_approve: bool, ttl_seconds: int = 172_800) -> OnboardingSettings:
        async with self._lock:
            ttl = max(60, min(int(ttl_seconds), 30 * 86_400))
            self._onboarding_settings = OnboardingSettings(
                auto_approve=bool(auto_approve), ttl_seconds=ttl, updated_at=utcnow()
            )
            self._save()
            return replace(self._onboarding_settings)

    async def upsert_onboarding_request(self, req: OnboardingRequest) -> OnboardingRequest:
        async with self._lock:
            code_u = req.code.strip().upper()
            pub_l = req.pubkey.strip().lower()
            for k in [k for k, v in self._onboarding_requests.items() if v.pubkey == pub_l and k != code_u]:
                self._onboarding_requests.pop(k, None)
            stored = replace(req, code=code_u, pubkey=pub_l, name=req.name[:64], region=req.region[:32],
                             public_host=req.public_host[:128], source=req.source[:64], version=req.version[:32],
                             status=req.status[:16])
            self._onboarding_requests[code_u] = stored
            self._save()
            return replace(stored)

    async def get_onboarding_request(self, code: str) -> OnboardingRequest | None:
        found = self._onboarding_requests.get(code.strip().upper())
        return replace(found) if found else None

    async def list_onboarding_requests(self, now: datetime | None = None) -> list[OnboardingRequest]:
        cutoff = now or utcnow()
        rows = [
            replace(r) for r in self._onboarding_requests.values()
            if r.status == "pending" and r.expires_at > cutoff
        ]
        return sorted(rows, key=lambda r: r.created_at)

    async def set_onboarding_request_status(self, code: str, status: str) -> bool:
        async with self._lock:
            row = self._onboarding_requests.get(code.strip().upper())
            if row is None:
                return False
            row.status = status[:16]
            self._save()
            return True

    async def prune_onboarding_requests(self, now: datetime | None = None) -> int:
        async with self._lock:
            cutoff = now or utcnow()
            doomed = [
                k for k, r in self._onboarding_requests.items()
                if r.expires_at <= cutoff and r.status in ("pending", "approved", "rejected")
            ]
            for k in doomed:
                self._onboarding_requests.pop(k, None)
            if doomed:
                self._save()
            return len(doomed)

    async def create_community_node(self, name: str, region: str, public_host: str, pubkey: str,
                                    version: str = "", force_enable: bool = False) -> Node:
        async with self._lock:
            pub = pubkey.strip().lower()
            existing = next((n for n in self._nodes.values() if n.pubkey == pub), None)
            if existing is not None:
                if force_enable and not existing.enabled:
                    existing.enabled = True
                    self._save()
                return replace(existing)
            base_name = (name or "Community Node").strip()[:64] or "Community Node"
            short = hashlib.sha256(bytes.fromhex(pub)).hexdigest()[:4].upper()
            candidates = [base_name, f"{base_name[:58]}-{short}"] + [
                f"{base_name[:55]}-{short}-{i}" for i in range(2, 12)
            ]
            taken = {n.name.lower() for n in self._nodes.values()}
            chosen = next((c for c in candidates if c.lower() not in taken), None)
            if chosen is None:
                raise ValueError(f"could not create community node '{base_name}': name taken")
            node_id = max(self._nodes, default=0) + 1
            digest = hashlib.sha256(secrets.token_bytes(32)).hexdigest()
            node = Node(
                node_id=node_id, name=chosen, token_hash=digest, region=region.strip()[:32],
                public_host=public_host.strip()[:128], version=version.strip()[:32], enabled=True,
                created=utcnow(), pubkey=pub, tier="community", community=True,
            )
            self._nodes[node_id] = node
            self._save()
            return replace(node)

    async def touch_node(self, node: Node) -> None:
        async with self._lock:
            stored = self._nodes.get(node.node_id)
            if stored is not None:
                stored.version, stored.max_servers, stored.last_seen = node.version, node.max_servers, node.last_seen
                if node.tier != "official":
                    if node.public_host:
                        stored.public_host = node.public_host
                    if node.region:
                        stored.region = node.region
                else:
                    stored.public_host = stored.public_host or node.public_host
                    stored.region = stored.region or node.region
                self._save()

    async def save_game_server(self, server: GameServer) -> int:
        key = (server.node_id, server.port)
        existing = self._game_servers.get(key)
        if existing is not None:
            server.server_id, server.started = existing.server_id, existing.started
        elif not server.server_id:
            server.server_id = max((s.server_id for s in self._game_servers.values()), default=0) + 1
        self._game_servers[key] = server
        return server.server_id

    async def delete_game_servers(self, node_id: int | None = None, server_id: int | None = None) -> None:
        def doomed(s: GameServer) -> bool:
            if server_id is not None:
                return s.server_id == server_id
            return node_id is None or s.node_id == node_id

        self._game_servers = {k: s for k, s in self._game_servers.items() if not doomed(s)}

    async def add_match(self, match: MatchResult) -> int:
        async with self._lock:
            match.match_id = max((m.match_id for m in self._matches), default=0) + 1
            self._matches.append(match)
            self._save()
            return match.match_id

    async def apply_match(self, match: MatchResult, stats: dict[int, dict[str, int]],
                          starting_funds: tuple[int, int]) -> int:
        async with self._lock:
            if match.match_uid and any(m.node_id == match.node_id and m.match_uid == match.match_uid
                                       for m in self._matches):
                return 0
            match.match_id = max((m.match_id for m in self._matches), default=0) + 1
            self._matches.append(match)
            for user_id, deltas in stats.items():
                current = self._stats.setdefault(user_id, {})
                for k, v in deltas.items():
                    current[k] = current.get(k, 0) + v
            for p in match.players:
                profile = self._profiles.get(p.user_id)
                if p.xp and profile is not None:
                    profile.experience += p.xp
                if p.gp:
                    gp, zp = self._funds.get(p.user_id, starting_funds)
                    self._funds[p.user_id] = (gp + p.gp, zp)
            self._save()
            return match.match_id

    async def add_participants(self, node_id: int, instance: str, epoch: int, user_ids) -> None:
        async with self._lock:
            now = utcnow().isoformat()
            added = False
            for user_id in user_ids:
                key = (node_id, instance, epoch, int(user_id))
                if key not in self._participants:
                    self._participants[key] = now
                    added = True
            if added:
                self._save()

    async def list_participants(self, node_id: int, instance: str, epoch: int) -> set[int]:
        return {k[3] for k in self._participants if k[:3] == (node_id, instance, epoch)}

    async def prune_participants(self, before: datetime) -> int:
        async with self._lock:
            doomed = [k for k, seen in self._participants.items() if datetime.fromisoformat(seen) < before]
            for k in doomed:
                del self._participants[k]
            if doomed:
                self._save()
            return len(doomed)

    async def get_stats(self, user_id: int) -> dict[str, int]:
        return dict(self._stats.get(user_id, {}))

    async def add_stats(self, user_id: int, deltas: dict[str, int], maxima: dict[str, int] | None = None) -> None:
        async with self._lock:
            stats = self._stats.setdefault(user_id, {})
            for k, v in deltas.items():
                stats[k] = stats.get(k, 0) + v
            for k, v in (maxima or {}).items():
                stats[k] = max(stats.get(k, 0), v)
            self._save()

    async def list_friends(self, owner_id: int) -> list[Friend]:
        return [replace(f) for f in self._friends if f.owner_id == owner_id]

    async def list_friendship(self, user_id: int) -> list[Friend]:
        return [replace(f) for f in self._friends if f.owner_id == user_id or f.friend_id == user_id]

    async def save_friend(self, friend: Friend) -> None:
        async with self._lock:
            self._friends = [f for f in self._friends
                             if (f.owner_id, f.friend_id) != (friend.owner_id, friend.friend_id)] + [friend]
            self._save()

    async def delete_friend(self, owner_id: int, friend_id: int) -> None:
        async with self._lock:
            self._friends = [f for f in self._friends if (f.owner_id, f.friend_id) != (owner_id, friend_id)]
            self._save()

    async def list_mail(self, recipient_id: int) -> list[Mail]:
        return [replace(m) for m in sorted((m for m in self._mail.values() if m.recipient_id == recipient_id),
                                           key=lambda m: m.sent)]

    async def save_mail(self, mail: Mail) -> None:
        async with self._lock:
            self._mail[mail.mail_id] = replace(mail)
            self._save()

    async def delete_mail(self, mail_id: str) -> None:
        async with self._lock:
            self._mail.pop(mail_id, None)
            self._save()

    async def add_transaction(self, t: Transaction) -> None:
        async with self._lock:
            self._transactions.append(t)
            self._save()

    async def list_transactions(self, user_id: int, limit: int = 50) -> list[Transaction]:
        return [t for t in reversed(self._transactions) if t.user_id == user_id][:limit]

    async def get_funds(self, user_id: int) -> tuple[int, int] | None:
        return self._funds.get(user_id)

    async def set_funds(self, user_id: int, gp: int, zp: int) -> None:
        async with self._lock:
            self._funds[user_id] = (gp, zp)
            self._save()

    async def list_catalog(self) -> list[CatalogItem]:
        return list(self._catalog)

    async def replace_catalog(self, items: list[CatalogItem]) -> None:
        async with self._lock:
            self._catalog = list(items)
            self._save()

    async def list_store_items(self) -> list[StoreItem]:
        return list(self._store_items.values())

    async def list_store_prices(self) -> list[StorePrice]:
        return [StorePrice(*k, v) for k, v in self._prices.items()]

    async def replace_store(self, items: list[StoreItem], prices: list[StorePrice]) -> None:
        async with self._lock:
            self._store_items = {s.item_id: s for s in items}
            self._prices = {(p.item_id, p.currency, p.length): p.price for p in prices}
            self._save()

    async def save_store_item(self, item: StoreItem) -> None:
        async with self._lock:
            self._store_items[item.item_id] = item
            self._save()

    async def set_price(self, item_id: int, currency: int, length: int, price: int | None) -> None:
        async with self._lock:
            if price is None:
                self._prices.pop((item_id, currency, length), None)
            else:
                self._prices[(item_id, currency, length)] = price
            self._save()

    async def list_inventory(self, user_id: int) -> list[InventoryItem]:
        return [replace(i) for i in self._inventory if i.user_id == user_id]

    # atomic money and asset operations: everything under the store lock, one _save (which rolls memory back when
    # the write fails)
    def _funds_of(self, user_id: int, starting: tuple[int, int]) -> tuple[int, int]:
        return self._funds.setdefault(user_id, tuple(starting))

    def _put_item(self, item: InventoryItem) -> None:
        self._inventory = [i for i in self._inventory if i.instance_id != item.instance_id] + [replace(item)]

    def _find_item(self, instance_id: str) -> InventoryItem | None:
        return next((i for i in self._inventory if i.instance_id == instance_id), None)

    async def adjust_funds(self, user_id: int, gp: int, zp: int, starting: tuple[int, int]) -> tuple[int, int] | None:
        async with self._lock:
            old_gp, old_zp = self._funds_of(user_id, starting)
            if old_gp + gp < 0 or old_zp + zp < 0:
                return None
            self._funds[user_id] = (old_gp + gp, old_zp + zp)
            self._save()
            return self._funds[user_id]

    async def purchase_item(self, user_id: int, item: InventoryItem, currency: int, cost: int, max_owned: int,
                            starting: tuple[int, int], transaction: Transaction) -> tuple[int, tuple[int, int]]:
        async with self._lock:
            gp, zp = self._funds_of(user_id, starting)
            if max_owned > 0:
                owned = sum(1 for i in self._inventory if i.user_id == user_id and i.item_id == item.item_id
                            and i.expires > item.purchased and not i.removed)
                if owned + 1 > max_owned:
                    return Outcome.MAX_OWNED, (gp, zp)
            if (zp if currency == 1 else gp) < cost:
                return Outcome.FUNDS, (gp, zp)
            self._funds[user_id] = (gp, zp - cost) if currency == 1 else (gp - cost, zp)
            self._put_item(item)
            self._transactions.append(transaction)
            self._save()
            return Outcome.OK, self._funds[user_id]

    async def renew_item(self, user_id: int, item: InventoryItem, expected_expires: datetime, currency: int,
                         cost: int, starting: tuple[int, int], transaction: Transaction) -> tuple[int, tuple[int, int]]:
        async with self._lock:
            gp, zp = self._funds_of(user_id, starting)
            stored = self._find_item(item.instance_id)
            if stored is not None and (stored.removed or stored.expires != expected_expires
                                       or stored.user_id != user_id):
                return Outcome.STALE, (gp, zp)
            if (zp if currency == 1 else gp) < cost:
                return Outcome.FUNDS, (gp, zp)
            self._funds[user_id] = (gp, zp - cost) if currency == 1 else (gp - cost, zp)
            self._put_item(item)
            self._transactions.append(transaction)
            self._save()
            return Outcome.OK, self._funds[user_id]

    async def activate_item(self, user_id: int, instance_id: str, at: datetime, expires: datetime | None,
                            transaction: Transaction) -> bool:
        async with self._lock:
            stored = self._find_item(instance_id)
            if stored is None or stored.user_id != user_id or stored.removed or stored.activated:
                return False
            stored.activated, stored.activated_at = True, at
            if expires is not None:
                stored.expires = expires
            self._transactions.append(transaction)
            self._save()
            return True

    async def send_mail(self, mail: Mail, items: list[InventoryItem], gp: int, zp: int,
                        starting: tuple[int, int], transactions: list[Transaction]) -> bool:
        async with self._lock:
            old_gp, old_zp = self._funds_of(mail.sender_id, starting)
            if old_gp < gp or old_zp < zp:
                return False
            for item in items:
                stored = self._find_item(item.instance_id)
                if stored is not None and (stored.removed or stored.user_id != item.user_id):
                    return False
            self._funds[mail.sender_id] = (old_gp - gp, old_zp - zp)
            for item in items:
                item.removed = True
                self._put_item(item)
            self._transactions.extend(transactions)
            self._mail[mail.mail_id] = replace(mail)
            self._save()
            return True

    async def claim_mail(self, mail_id: str, user_id: int, items: list[InventoryItem], gp: int, zp: int,
                         starting: tuple[int, int], transactions: list[Transaction]) -> bool:
        async with self._lock:
            mail = self._mail.get(mail_id)
            if mail is None or mail.recipient_id != user_id or mail.received:
                return False
            if gp or zp:
                old_gp, old_zp = self._funds_of(user_id, starting)
                self._funds[user_id] = (old_gp + gp, old_zp + zp)
            for item in items:
                self._put_item(item)
            self._transactions.extend(transactions)
            mail.received, mail.read = True, True
            mail.items, mail.gp, mail.zp = (-1, -1, -1, -1), 0, 0
            self._save()
            return True

    async def add_inventory(self, item: InventoryItem) -> None:
        await self.update_inventory(item)

    async def update_inventory(self, item: InventoryItem) -> None:
        async with self._lock:
            self._inventory = [i for i in self._inventory if i.instance_id != item.instance_id] + [item]
            self._save()

    async def create_clan(self, name: str, tag: str, owner_id: int, motd: str = "") -> Clan:
        async with self._lock:
            if any(c.name.lower() == name.lower() or c.tag.lower() == tag.lower() for c in self._clans.values()):
                raise ValueError("clan name or tag already exists")
            clan = Clan(max(self._clans, default=0) + 1, name, tag, owner_id, motd)
            self._clans[clan.clan_id] = clan
            self._clan_members[owner_id] = (clan.clan_id, 0)
            self._save()
            return clan

    async def set_clan_motd(self, clan_id: int, motd: str) -> None:
        async with self._lock:
            clan = self._clans.get(clan_id)
            if clan is not None:
                clan.motd = motd
                self._save()

    async def clan_conflicts(self, name: str, tag: str) -> tuple[bool, bool]:
        async with self._lock:
            return (any(c.name.lower() == name.lower() for c in self._clans.values()),
                    any(c.tag.lower() == tag.lower() for c in self._clans.values()))

    async def list_clan_members(self, clan_id: int) -> list[tuple[int, int]]:
        async with self._lock:
            return [(uid, rank) for uid, (cid, rank) in self._clan_members.items() if cid == clan_id]

    async def delete_clan(self, clan_id: int) -> None:
        async with self._lock:
            self._clans.pop(clan_id, None)
            self._clan_members = {uid: pair for uid, pair in self._clan_members.items() if pair[0] != clan_id}
            self._save()

    async def get_user_clan(self, user_id: int) -> tuple[Clan, int] | None:
        member = self._clan_members.get(user_id)
        if member is None or member[0] not in self._clans:
            return None
        return self._clans[member[0]], member[1]

    async def set_clan_member(self, clan_id: int, user_id: int, rank: int) -> None:
        async with self._lock:
            self._clan_members[user_id] = (clan_id, rank)
            self._save()
