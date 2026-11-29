from __future__ import annotations

import abc
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone

FIRST_USER_ID = 1000


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


class NameTaken(Exception):
    """The player name already belongs to another profile."""


PROFILE_FIELDS = frozenset({"player_name", "is_female", "title", "badge", "skills", "profile_data", "last_seen",
                            "unlocks_or"})


class Outcome:
    """Result of purchase_item / renew_item."""
    OK, FUNDS, MAX_OWNED, STALE = range(4)


@dataclass
class Account:
    user_id: int
    name: str
    pass_hash: str
    user_type: int = 0
    banned: bool = False
    steam_id: int = 0
    created: datetime = field(default_factory=utcnow)
    last_login: datetime = field(default_factory=utcnow)


@dataclass
class Profile:
    """Mirrors PWAPICommon.Common.UserProfile."""
    user_id: int
    player_name: str = ""
    experience: int = 0
    is_female: bool = False
    unlocks: int = 0
    title: int = 0
    badge: int = 0
    skills: bytes = b""
    profile_data: bytes = b""
    last_seen: datetime = field(default_factory=utcnow)


@dataclass
class CatalogItem:
    item_id: int
    name: str
    category: str = ""


@dataclass
class StoreItem:
    """Per-item store metadata (PWAPICommon StoreItem)."""
    item_id: int
    activation_type: int = 0
    max_owned: int = 1
    hidden: bool = False
    unlock_level: int = 0
    discount: float = 1.0
    tags: str = ""
    rarity: int = 0
    live_at: datetime | None = None
    expire_at: datetime | None = None


@dataclass(frozen=True)
class StorePrice:
    item_id: int
    currency: int  # ECurrencyType: 0 GP, 1 ZP
    length: int  # EPurchaseLength
    price: int


@dataclass
class Clan:
    clan_id: int
    name: str
    tag: str
    owner_id: int
    motd: str = ""


@dataclass
class InventoryItem:
    instance_id: str
    user_id: int
    item_id: int
    store_id: str
    purchase_type: int = 0
    duration: int = 5  # EPurchaseLength: 0 one day .. 4 ninety days, 5 permanent
    purchased: datetime = field(default_factory=utcnow)
    expires: datetime = field(default_factory=utcnow)
    activated: bool = True
    activated_at: datetime | None = None
    removed: bool = False
    uses: int = 1  # stack bought as x1, x5, x10, x25 or x50; the inventory USE field


@dataclass
class Friend:
    """PWFriendItem, one direction (owner's view of friend)."""
    owner_id: int
    friend_id: int
    unique_id: str
    state: int = 0  # FriendState: 0 pending, 1 accepted, 2 denied
    added: datetime = field(default_factory=utcnow)


@dataclass
class Mail:
    """PWMailItem. items are unlock ids, -1 for an empty slot."""
    mail_id: str
    recipient_id: int
    sender_id: int = 0
    sender_name: str = ""
    sent: datetime = field(default_factory=utcnow)
    read: bool = False
    received: bool = False
    subject: str = ""
    message: str = ""
    items: tuple[int, int, int, int] = (-1, -1, -1, -1)
    gp: int = 0
    zp: int = 0
    duration: int = 5


@dataclass
class Transaction:
    """PWTransaction; type is ETransactionType."""
    user_id: int
    type: int
    item_id: int = 0
    instance_id: str = ""
    duration: int = 0
    amount: int = 0
    recipient_id: int = 0
    time: datetime = field(default_factory=utcnow)


@dataclass
class Node:
    """A registered blr-node dedicated server agent."""
    node_id: int
    name: str
    token_hash: str
    region: str = ""
    public_host: str = ""
    version: str = ""
    max_servers: int = 0
    enabled: bool = True
    created: datetime = field(default_factory=utcnow)
    last_seen: datetime | None = None
    # Optional tunnel address of the node. When set, the node API only accepts connections from that source IP.
    wg_ip: str = ""
    wg_public_key: str = ""
    # Ed25519 public key, hex. Empty until the node is approved under the key handshake.
    pubkey: str = ""
    tier: str = "community"  # community or official. A node cannot raise this itself.
    hold_rewards: bool = False
    community: bool = False


@dataclass
class GameServer:
    """A running BLR.exe server on a node, as last reported by its heartbeat."""
    server_id: int
    node_id: int
    port: int
    name: str = ""
    map: str = ""
    game_mode: str = ""
    players: int = 0
    bots: int = 0
    max_players: int = 16
    has_password: bool = False
    persistent: bool = False
    state: str = "starting"
    started: datetime = field(default_factory=utcnow)
    updated: datetime = field(default_factory=utcnow)


@dataclass
class MatchPlayer:
    user_id: int
    name: str = ""
    team: int = -1
    kills: int = 0
    deaths: int = 0
    assists: int = 0
    score: int = 0
    seconds: int = 0
    won: bool = False
    xp: int = 0
    gp: int = 0


@dataclass
class MatchResult:
    match_id: int
    server_id: int
    node_id: int
    server_name: str = ""
    map: str = ""
    game_mode: str = ""
    started: datetime = field(default_factory=utcnow)
    ended: datetime = field(default_factory=utcnow)
    winner: int = -1
    players: list[MatchPlayer] = field(default_factory=list)
    # Node-generated id of the match; (node_id, match_uid) is unique so a replayed report is paid once. "" = unknown.
    match_uid: str = ""


@dataclass
class OnboardingSettings:
    """Community node onboarding policy (persisted across restarts)."""
    auto_approve: bool = False
    ttl_seconds: int = 172_800
    updated_at: datetime = field(default_factory=utcnow)


@dataclass
class OnboardingRequest:
    """A community node waiting for onboarding approval (default 48h expiry)."""
    code: str
    pubkey: str
    name: str
    region: str = ""
    public_host: str = ""
    source: str = ""
    version: str = ""
    probe: bool = False
    status: str = "pending"   # pending, approved, rejected, deauthed
    created_at: datetime = field(default_factory=utcnow)
    expires_at: datetime = field(default_factory=utcnow)


class Storage(abc.ABC):
    async def open(self) -> None:
        pass

    async def close(self) -> None:
        pass

    # accounts
    @abc.abstractmethod
    async def get_account(self, name: str) -> Account | None: ...

    @abc.abstractmethod
    async def get_account_by_id(self, user_id: int) -> Account | None: ...

    @abc.abstractmethod
    async def create_account(self, name: str, pass_hash: str, steam_id: int = 0) -> Account: ...

    @abc.abstractmethod
    async def update_account(self, account: Account) -> None: ...

    @abc.abstractmethod
    async def list_accounts(self) -> list[Account]: ...

    # profiles
    @abc.abstractmethod
    async def get_profile(self, user_id: int) -> Profile | None: ...

    @abc.abstractmethod
    async def save_profile(self, profile: Profile) -> None: ...

    @abc.abstractmethod
    async def player_name_taken(self, name: str, exclude_user_id: int) -> bool: ...

    @abc.abstractmethod
    async def find_profiles(self, name: str, exact: bool, limit: int = 20) -> list[Profile]:
        """Profiles by player name, case-insensitive; exact match or names containing `name`."""

    # stats
    @abc.abstractmethod
    async def get_stats(self, user_id: int) -> dict[str, int]: ...

    @abc.abstractmethod
    async def add_stats(self, user_id: int, deltas: dict[str, int], maxima: dict[str, int] | None = None) -> None:
        """Adds deltas to counters; maxima keep the larger of old and new value (best streaks)."""

    # friends
    @abc.abstractmethod
    async def list_friends(self, owner_id: int) -> list[Friend]: ...

    async def list_friendship(self, user_id: int) -> list[Friend]:
        """Rows this user owns and rows where they are the other person (an incoming request)."""

    @abc.abstractmethod
    async def save_friend(self, friend: Friend) -> None: ...

    @abc.abstractmethod
    async def delete_friend(self, owner_id: int, friend_id: int) -> None: ...

    # mail
    @abc.abstractmethod
    async def list_mail(self, recipient_id: int) -> list[Mail]: ...

    @abc.abstractmethod
    async def save_mail(self, mail: Mail) -> None: ...

    @abc.abstractmethod
    async def delete_mail(self, mail_id: str) -> None: ...

    # transactions
    @abc.abstractmethod
    async def add_transaction(self, t: Transaction) -> None: ...

    @abc.abstractmethod
    async def list_transactions(self, user_id: int, limit: int = 50) -> list[Transaction]: ...

    # funds
    @abc.abstractmethod
    async def get_funds(self, user_id: int) -> tuple[int, int] | None: ...

    @abc.abstractmethod
    async def set_funds(self, user_id: int, gp: int, zp: int) -> None: ...

    # catalog
    @abc.abstractmethod
    async def list_catalog(self) -> list[CatalogItem]: ...

    @abc.abstractmethod
    async def replace_catalog(self, items: list[CatalogItem]) -> None: ...

    async def upsert_catalog_items(self, items: list[CatalogItem]) -> None:
        """Non-destructively insert or update catalog items by item_id."""
        by_id = {c.item_id: c for c in await self.list_catalog()}
        for item in items:
            by_id[item.item_id] = item
        await self.replace_catalog(sorted(by_id.values(), key=lambda c: c.item_id))

    # store metadata and prices
    @abc.abstractmethod
    async def list_store_items(self) -> list[StoreItem]: ...

    @abc.abstractmethod
    async def list_store_prices(self) -> list[StorePrice]: ...

    @abc.abstractmethod
    async def replace_store(self, items: list[StoreItem], prices: list[StorePrice]) -> None: ...

    @abc.abstractmethod
    async def save_store_item(self, item: StoreItem) -> None: ...

    @abc.abstractmethod
    async def set_price(self, item_id: int, currency: int, length: int, price: int | None) -> None:
        """None removes the price (that length is no longer sold)."""

    async def upsert_store_items(self, items: list[StoreItem], prices: list[StorePrice],
                                 preserve_custom: bool = True) -> None:
        """Non-destructively insert or update DLC store items and default prices."""
        existing_items = {s.item_id: s for s in await self.list_store_items()}
        existing_priced_ids = {p.item_id for p in await self.list_store_prices()}
        for item in items:
            if not (preserve_custom and item.item_id in existing_items):
                await self.save_store_item(item)
        for p in prices:
            if not (preserve_custom and p.item_id in existing_priced_ids):
                await self.set_price(p.item_id, p.currency, p.length, p.price)

    # purchased inventory
    @abc.abstractmethod
    async def list_inventory(self, user_id: int) -> list[InventoryItem]: ...

    @abc.abstractmethod
    async def add_inventory(self, item: InventoryItem) -> None: ...

    @abc.abstractmethod
    async def update_inventory(self, item: InventoryItem) -> None:
        """Insert or replace by instance id."""

    # clans
    @abc.abstractmethod
    async def create_clan(self, name: str, tag: str, owner_id: int, motd: str = "") -> Clan: ...

    async def set_clan_motd(self, clan_id: int, motd: str) -> None: ...

    @abc.abstractmethod
    async def clan_conflicts(self, name: str, tag: str) -> tuple[bool, bool]:
        """(name taken, tag taken), case-insensitive."""

    @abc.abstractmethod
    async def list_clan_members(self, clan_id: int) -> list[tuple[int, int]]:
        """(user_id, rank_id) for the clan. Rank 0 is the leader."""

    @abc.abstractmethod
    async def delete_clan(self, clan_id: int) -> None:
        """Remove the clan and its members."""

    @abc.abstractmethod
    async def get_user_clan(self, user_id: int) -> tuple[Clan, int] | None:
        """The user's clan and EClanRank."""

    @abc.abstractmethod
    async def set_clan_member(self, clan_id: int, user_id: int, rank: int) -> None: ...

    async def write_status(self, status: dict, sessions: list[dict]) -> None:
        """Optional status snapshot hook."""

    # game server nodes
    @abc.abstractmethod
    async def get_node_by_token(self, token_hash: str) -> Node | None: ...

    @abc.abstractmethod
    async def get_node(self, node_id: int) -> Node | None:
        """The node as stored now (None once deleted); used to revalidate a live link."""

    async def list_nodes(self) -> list[Node]:
        return []

    async def delete_node(self, node_id: int) -> bool:
        return False

    async def get_node_by_pubkey(self, pubkey: str) -> Node | None:
        return None

    async def bind_node_key(self, source_ip: str, pubkey: str) -> Node | None:
        """The existing official node has a tunnel address and no key yet. The first signed hello from that
        address claims it. A community node has no tunnel address, so it cannot take this path."""
        return None

    async def get_onboarding_settings(self, default_auto: bool = False,
                                      default_ttl: int = 172_800) -> OnboardingSettings:
        return OnboardingSettings(auto_approve=default_auto, ttl_seconds=default_ttl)

    async def set_onboarding_settings(self, auto_approve: bool, ttl_seconds: int = 172_800) -> OnboardingSettings:
        return OnboardingSettings(auto_approve=bool(auto_approve), ttl_seconds=max(60, int(ttl_seconds)))

    async def upsert_onboarding_request(self, req: OnboardingRequest) -> OnboardingRequest:
        return req

    async def get_onboarding_request(self, code: str) -> OnboardingRequest | None:
        return None

    async def list_onboarding_requests(self, now: datetime | None = None) -> list[OnboardingRequest]:
        return []

    async def set_onboarding_request_status(self, code: str, status: str) -> bool:
        return False

    async def prune_onboarding_requests(self, now: datetime | None = None) -> int:
        return 0

    async def create_community_node(self, name: str, region: str, public_host: str, pubkey: str,
                                    version: str = "", force_enable: bool = False) -> Node:
        raise NotImplementedError

    @abc.abstractmethod
    async def touch_node(self, node: Node) -> None:
        """Stores what the node reported at hello (version, capacity, host if unset) and last_seen."""

    @abc.abstractmethod
    async def save_game_server(self, server: GameServer) -> int:
        """Insert (server_id 0) or update by (node_id, port); returns the server_id."""

    @abc.abstractmethod
    async def delete_game_servers(self, node_id: int | None = None, server_id: int | None = None) -> None:
        """Removes one server, a node's servers, or all (both None, at startup)."""

    @abc.abstractmethod
    async def add_match(self, match: MatchResult) -> int: ...

    @abc.abstractmethod
    async def apply_match(self, match: MatchResult, stats: dict[int, dict[str, int]],
                          starting_funds: tuple[int, int]) -> int:
        """Stores the match and applies its results (career stats, XP and GP from each MatchPlayer) as one unit:
        everything or nothing. Returns the match_id, or 0 when (node_id, match_uid) was already recorded, in which
        case nothing is applied. starting_funds seeds the funds row of a player who has none yet."""

    # Who took part in which match. A match is identified by (node, server instance, epoch): the instance changes
    # whenever the node boots a server process, the epoch whenever that server starts a new match. Persisted, so a
    # report that is replayed after a Main Server restart is still checked against the real participants.
    @abc.abstractmethod
    async def add_participants(self, node_id: int, instance: str, epoch: int, user_ids: Iterable[int]) -> None: ...

    @abc.abstractmethod
    async def list_participants(self, node_id: int, instance: str, epoch: int) -> set[int]: ...

    @abc.abstractmethod
    async def prune_participants(self, before: datetime) -> int:
        """Forgets participation rows first seen before `before`; returns how many."""

    # Money and asset operations. Each is one atomic unit: either everything below happens (funds, inventory, mail,
    # ledger rows) or nothing does, and concurrent calls for the same user are serialized (MySQL: the user's funds row
    # is locked first; JSON: the store lock). `starting` seeds the funds row of a user who has none yet.
    @abc.abstractmethod
    async def adjust_funds(self, user_id: int, gp: int, zp: int, starting: tuple[int, int]) -> tuple[int, int] | None:
        """Adds (negative removes) currency. Returns the new balance, or None when it would go negative."""

    @abc.abstractmethod
    async def purchase_item(self, user_id: int, item: InventoryItem, currency: int, cost: int, max_owned: int,
                            starting: tuple[int, int], transaction: Transaction) -> tuple[int, tuple[int, int]]:
        """Debits `cost`, adds `item` and logs `transaction`, after checking funds and (max_owned > 0) that the user
        holds fewer than max_owned live copies. Returns (Outcome, balance)."""

    @abc.abstractmethod
    async def renew_item(self, user_id: int, item: InventoryItem, expected_expires: datetime, currency: int,
                         cost: int, starting: tuple[int, int], transaction: Transaction) -> tuple[int, tuple[int, int]]:
        """Debits `cost` and stores the renewed `item` if the stored copy still expires at `expected_expires`
        (Outcome.STALE otherwise: it changed meanwhile, recompute and retry). Returns (Outcome, balance)."""

    @abc.abstractmethod
    async def activate_item(self, user_id: int, instance_id: str, at: datetime, expires: datetime | None,
                            transaction: Transaction) -> bool:
        """Activates a stored, not yet activated item (rental starts, `expires` when given) and logs `transaction`.
        False when nothing changed (unknown, removed or already active)."""

    @abc.abstractmethod
    async def send_mail(self, mail: Mail, items: list[InventoryItem], gp: int, zp: int,
                        starting: tuple[int, int], transactions: list[Transaction]) -> bool:
        """Debits the sender gp/zp, retires the attached `items` (each must be live; unknown ones, e.g. starter
        grants, are stored as removed) and stores the mail. False (nothing changed) when the sender lacks funds or an
        item is already gone."""

    @abc.abstractmethod
    async def claim_mail(self, mail_id: str, user_id: int, items: list[InventoryItem], gp: int, zp: int,
                         starting: tuple[int, int], transactions: list[Transaction]) -> bool:
        """Marks the mail received (and emptied) exactly once, adding `items` and crediting gp/zp in the same unit.
        False when it was already received or is gone."""

    # Profile writes touch only the columns they own, so a stale read-modify-write cannot undo a concurrent XP reward
    # or another edit (save_profile writes every column and is kept for the manager and tools).
    @abc.abstractmethod
    async def insert_profile(self, profile: Profile) -> bool:
        """Creates the profile unless one exists. True when this call created it."""

    @abc.abstractmethod
    async def update_profile(self, user_id: int, **fields) -> None:
        """Updates only the given columns: player_name, is_female, title, badge, skills, profile_data, last_seen,
        or unlocks_or (a bit mask OR-ed into unlocks). Raises NameTaken when player_name belongs to someone else."""

    @abc.abstractmethod
    async def add_experience(self, user_id: int, amount: int) -> int | None:
        """Atomically adds XP (never below 0). Returns the new total, None when the profile does not exist."""

    async def get_or_create_profile(self, user_id: int, defaults: Profile | None = None) -> tuple[Profile, bool]:
        profile = await self.get_profile(user_id)
        if profile is not None:
            return profile, False
        created = await self.insert_profile(defaults or Profile(user_id=user_id))
        profile = await self.get_profile(user_id)
        assert profile is not None
        return profile, created
