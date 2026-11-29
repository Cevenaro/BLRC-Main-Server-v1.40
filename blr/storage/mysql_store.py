"""MySQL backend (aiomysql). Migrations in sql/NNN_*.sql are applied in order on startup."""
from __future__ import annotations

import contextlib
import hashlib
import re
import secrets
import warnings
from datetime import datetime
from pathlib import Path

import aiomysql
import pymysql

# "Table already exists" / deprecation notes from CREATE TABLE IF NOT EXISTS are expected.
warnings.filterwarnings("ignore", category=pymysql.Warning)

from .. import log
from ..config import DatabaseConfig
from .base import (Account, CatalogItem, Clan, Friend, GameServer, InventoryItem, Mail, MatchResult, Node,
                   OnboardingRequest, OnboardingSettings, Outcome, NameTaken, PROFILE_FIELDS, Profile, Storage,
                   StoreItem, StorePrice, Transaction, utcnow)

SQL_DIR = Path(__file__).resolve().parents[2] / "sql"
logger = log.get("MySQL")

_ACCOUNT_COLS = "user_id, name, pass_hash, user_type, banned, steam_id, created, last_login"
_PROFILE_COLS = "user_id, player_name, experience, is_female, unlocks, title, badge, skills, profile_data, last_seen"
_STORE_COLS = ("item_id, activation_type, max_owned, hidden, unlock_level, discount, tags, rarity, live_at, "
               "expire_at")


def _store_row(s: StoreItem) -> tuple:
    return (s.item_id, s.activation_type, s.max_owned, int(s.hidden), s.unlock_level, s.discount, s.tags, s.rarity,
            s.live_at, s.expire_at)


def _account(row) -> Account:
    return Account(user_id=row[0], name=row[1], pass_hash=row[2], user_type=row[3], banned=bool(row[4]),
                   steam_id=row[5], created=row[6], last_login=row[7])


def _profile(row) -> Profile:
    return Profile(user_id=row[0], player_name=row[1], experience=row[2], is_female=bool(row[3]), unlocks=row[4],
                   title=row[5], badge=row[6], skills=row[7] or b"", profile_data=row[8] or b"", last_seen=row[9])


def split_statements(sql: str) -> list[str]:
    sql = re.sub(r"^\s*--.*$", "", sql, flags=re.MULTILINE)
    return [s.strip() for s in sql.split(";") if s.strip()]


SOFT_MARK = "@@SOFT@@"
MIGRATION_LOCK = "blr_migrate"
# MySQL error numbers meaning "this DDL was already applied" (table/column/key exists, nothing to drop).
ALREADY_APPLIED = {1050, 1060, 1061, 1068, 1091, 1826}


def split_migration(sql: str) -> list[tuple[str, bool]]:
    """(statement, soft) pairs. A statement preceded by a `--@soft` line may fail: it is logged and skipped."""
    sql = re.sub(r"^\s*--@soft\b.*$", SOFT_MARK, sql, flags=re.MULTILINE)
    out = []
    for stmt in split_statements(sql):   # strips the other comments first: they may contain semicolons
        soft = stmt.startswith(SOFT_MARK)
        out.append((stmt.removeprefix(SOFT_MARK).strip() if soft else stmt, soft))
    return out


_NODE_SQL = ("node_id, name, token_hash, region, public_host, version, max_servers, enabled, created, last_seen, "
             "wg_ip, wg_public_key, pubkey, tier, hold_rewards, community")


def _node_from_row(row) -> Node:
    return Node(*row[:7], enabled=bool(row[7]), created=row[8], last_seen=row[9], wg_ip=row[10],
                wg_public_key=row[11], pubkey=row[12] or "", tier=row[13] or "community",
                hold_rewards=bool(row[14]), community=bool(row[15]))


class MySqlStorage(Storage):
    def __init__(self, cfg: DatabaseConfig):
        self._cfg = cfg
        self._pool: aiomysql.Pool | None = None

    def _ssl_context(self):
        """TLS to MySQL when `ssl_ca` is configured (server certificate verified, host name too unless switched off);
        None for a plain connection, which is what a database on this machine uses."""
        cfg = self._cfg
        if not cfg.ssl_ca:
            if cfg.host not in ("127.0.0.1", "localhost", "::1"):
                logger.warning(f"database {cfg.host} is remote and [database] ssl_ca is not set: the password and all "
                               f"data cross the network unencrypted")
            return None
        import ssl
        context = ssl.create_default_context(cafile=str(Path(cfg.ssl_ca)))
        context.check_hostname = bool(cfg.ssl_verify_identity)
        if cfg.ssl_cert:
            context.load_cert_chain(cfg.ssl_cert, cfg.ssl_key or None)
        return context

    async def open(self) -> None:
        self._pool = await aiomysql.create_pool(
            host=self._cfg.host, port=self._cfg.port, user=self._cfg.user, password=self._cfg.password,
            db=self._cfg.name, maxsize=self._cfg.pool_size, autocommit=True, charset="utf8mb4",
            ssl=self._ssl_context())
        logger.info(f"connected to {self._cfg.user}@{self._cfg.host}:{self._cfg.port}/{self._cfg.name}")
        await self.migrate()

    async def close(self) -> None:
        if self._pool is not None:
            self._pool.close()
            await self._pool.wait_closed()

    async def _fetchone(self, sql: str, args=()):
        async with self._pool.acquire() as conn, conn.cursor() as cur:
            await cur.execute(sql, args)
            return await cur.fetchone()

    async def _fetchall(self, sql: str, args=()):
        async with self._pool.acquire() as conn, conn.cursor() as cur:
            await cur.execute(sql, args)
            return await cur.fetchall()

    async def _execute(self, sql: str, args=()) -> int:
        async with self._pool.acquire() as conn, conn.cursor() as cur:
            await cur.execute(sql, args)
            return cur.lastrowid

    async def migrate(self) -> None:
        """Apply pending `sql/NNN_*.sql`. MySQL commits DDL implicitly, so a migration is not atomic: a crash between
        its DDL and the `schema_version` row leaves it half applied. Hence (1) a server-side lock, shared with the BLR
        Manager's migrate button, so two runners never interleave, and (2) on a re-run, "already exists" errors count
        as done instead of wedging start-up for good."""
        async with self._pool.acquire() as conn, conn.cursor() as cur:
            await cur.execute("SELECT GET_LOCK(%s, 60)", (MIGRATION_LOCK,))
            if (await cur.fetchone())[0] != 1:
                raise RuntimeError("could not get the migration lock (another migration is running)")
            try:
                await cur.execute("CREATE TABLE IF NOT EXISTS schema_version (version INT NOT NULL PRIMARY KEY, "
                                  "applied DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP)")
                await cur.execute("SELECT version FROM schema_version")
                applied = {r[0] for r in await cur.fetchall()}
                for path in sorted(SQL_DIR.glob("[0-9][0-9][0-9]_*.sql")):
                    version = int(path.name[:3])
                    if version in applied:
                        continue
                    logger.info(f"applying migration {path.name}")
                    for statement, soft in split_migration(path.read_text(encoding="utf-8")):
                        try:
                            await cur.execute(statement)
                        except pymysql.err.MySQLError as ex:
                            code = ex.args[0] if ex.args else 0
                            if code in ALREADY_APPLIED:
                                logger.warning(f"migration {path.name}: already applied ({ex}): {statement[:120]}")
                            elif soft:
                                logger.warning(f"migration {path.name}: optional statement skipped ({ex}): "
                                               f"{statement[:120]}")
                            else:
                                raise
                    await cur.execute("INSERT INTO schema_version (version) VALUES (%s)", (version,))
            finally:
                await cur.execute("SELECT RELEASE_LOCK(%s)", (MIGRATION_LOCK,))

    # accounts
    async def get_account(self, name: str) -> Account | None:
        row = await self._fetchone(f"SELECT {_ACCOUNT_COLS} FROM accounts WHERE name = %s", (name,))
        return _account(row) if row else None

    async def get_account_by_id(self, user_id: int) -> Account | None:
        row = await self._fetchone(f"SELECT {_ACCOUNT_COLS} FROM accounts WHERE user_id = %s", (user_id,))
        return _account(row) if row else None

    async def create_account(self, name: str, pass_hash: str, steam_id: int = 0) -> Account:
        if await self.get_account(name):
            raise ValueError(f"account '{name}' already exists")
        user_id = await self._execute("INSERT INTO accounts (name, pass_hash, steam_id) VALUES (%s, %s, %s)",
                                      (name, pass_hash, steam_id))
        return await self.get_account_by_id(user_id)

    async def update_account(self, account: Account) -> None:
        await self._execute(
            "UPDATE accounts SET name=%s, pass_hash=%s, user_type=%s, banned=%s, steam_id=%s, last_login=%s "
            "WHERE user_id=%s",
            (account.name, account.pass_hash, account.user_type, int(account.banned), account.steam_id,
             account.last_login, account.user_id))

    async def list_accounts(self) -> list[Account]:
        return [_account(r) for r in await self._fetchall(f"SELECT {_ACCOUNT_COLS} FROM accounts ORDER BY user_id")]

    # profiles
    async def get_profile(self, user_id: int) -> Profile | None:
        row = await self._fetchone(f"SELECT {_PROFILE_COLS} FROM profiles WHERE user_id = %s", (user_id,))
        return _profile(row) if row else None

    async def save_profile(self, p: Profile) -> None:
        await self._execute(
            f"INSERT INTO profiles ({_PROFILE_COLS}) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
            "ON DUPLICATE KEY UPDATE player_name=VALUES(player_name), experience=VALUES(experience), "
            "is_female=VALUES(is_female), unlocks=VALUES(unlocks), title=VALUES(title), badge=VALUES(badge), "
            "skills=VALUES(skills), profile_data=VALUES(profile_data), last_seen=VALUES(last_seen)",
            (p.user_id, p.player_name, p.experience, int(p.is_female), p.unlocks, p.title, p.badge, p.skills,
             p.profile_data, p.last_seen))

    async def insert_profile(self, p: Profile) -> bool:
        async with self._pool.acquire() as conn, conn.cursor() as cur:
            await cur.execute(
                f"INSERT IGNORE INTO profiles ({_PROFILE_COLS}) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (p.user_id, p.player_name, p.experience, int(p.is_female), p.unlocks, p.title, p.badge, p.skills,
                 p.profile_data, p.last_seen))
            return cur.rowcount == 1

    async def update_profile(self, user_id: int, **fields) -> None:
        if not fields:
            return
        unknown = set(fields) - PROFILE_FIELDS
        if unknown:
            raise ValueError(f"unknown profile fields {sorted(unknown)}")
        sets, args = [], []
        for key, value in fields.items():
            if key == "unlocks_or":
                sets.append("unlocks = unlocks | %s")
            else:
                sets.append(f"{key} = %s")
                value = int(value) if key == "is_female" else value
            args.append(value)
        try:
            await self._execute(f"UPDATE profiles SET {', '.join(sets)} WHERE user_id = %s", (*args, user_id))
        except pymysql.err.IntegrityError as ex:
            if ex.args and ex.args[0] == 1062 and "name_key" in str(ex):  # ux_profiles_name_key (migration 011)
                raise NameTaken(fields.get("player_name", "")) from None
            raise

    async def add_experience(self, user_id: int, amount: int) -> int | None:
        async with self._tx() as cur:
            await cur.execute("UPDATE profiles SET experience = GREATEST(0, experience + %s) WHERE user_id = %s",
                              (amount, user_id))
            await cur.execute("SELECT experience FROM profiles WHERE user_id = %s", (user_id,))
            row = await cur.fetchone()
            return row[0] if row else None

    async def player_name_taken(self, name: str, exclude_user_id: int) -> bool:
        row = await self._fetchone("SELECT 1 FROM profiles WHERE player_name = %s AND user_id <> %s LIMIT 1",
                                   (name, exclude_user_id))
        return row is not None

    async def find_profiles(self, name: str, exact: bool, limit: int = 20) -> list[Profile]:
        if exact:
            rows = await self._fetchall(f"SELECT {_PROFILE_COLS} FROM profiles WHERE player_name = %s LIMIT %s",
                                        (name, limit))
        else:
            pattern = "%" + name.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            rows = await self._fetchall(f"SELECT {_PROFILE_COLS} FROM profiles WHERE player_name LIKE %s "
                                        "ORDER BY player_name LIMIT %s", (pattern, limit))
        return [_profile(r) for r in rows]

    # stats
    async def get_stats(self, user_id: int) -> dict[str, int]:
        rows = await self._fetchall("SELECT stat, value FROM player_stats WHERE user_id = %s", (user_id,))
        return {r[0]: r[1] for r in rows}

    async def add_stats(self, user_id: int, deltas: dict[str, int], maxima: dict[str, int] | None = None) -> None:
        async with self._pool.acquire() as conn, conn.cursor() as cur:
            if deltas:
                await cur.executemany("INSERT INTO player_stats (user_id, stat, value) VALUES (%s, %s, %s) "
                                      "ON DUPLICATE KEY UPDATE value = value + VALUES(value)",
                                      [(user_id, k, v) for k, v in deltas.items()])
            if maxima:
                await cur.executemany("INSERT INTO player_stats (user_id, stat, value) VALUES (%s, %s, %s) "
                                      "ON DUPLICATE KEY UPDATE value = GREATEST(value, VALUES(value))",
                                      [(user_id, k, v) for k, v in maxima.items()])

    # friends
    async def list_friends(self, owner_id: int) -> list[Friend]:
        rows = await self._fetchall("SELECT owner_id, friend_id, unique_id, state, added FROM friends "
                                    "WHERE owner_id = %s", (owner_id,))
        return [Friend(*r) for r in rows]

    async def list_friendship(self, user_id: int) -> list[Friend]:
        rows = await self._fetchall("SELECT owner_id, friend_id, unique_id, state, added FROM friends "
                                    "WHERE owner_id = %s OR friend_id = %s", (user_id, user_id))
        return [Friend(*r) for r in rows]

    async def save_friend(self, f: Friend) -> None:
        await self._execute("INSERT INTO friends (owner_id, friend_id, unique_id, state, added) "
                            "VALUES (%s, %s, %s, %s, %s) ON DUPLICATE KEY UPDATE state=VALUES(state)",
                            (f.owner_id, f.friend_id, f.unique_id, f.state, f.added))

    async def delete_friend(self, owner_id: int, friend_id: int) -> None:
        await self._execute("DELETE FROM friends WHERE owner_id = %s AND friend_id = %s", (owner_id, friend_id))

    # mail
    async def list_mail(self, recipient_id: int) -> list[Mail]:
        rows = await self._fetchall(
            "SELECT mail_id, recipient_id, sender_id, sender_name, sent, is_read, received, subject, message, "
            "item_a, item_b, item_c, item_d, gp, zp, duration FROM mail WHERE recipient_id = %s ORDER BY sent",
            (recipient_id,))
        return [Mail(*r[:5], read=bool(r[5]), received=bool(r[6]), subject=r[7], message=r[8],
                     items=tuple(r[9:13]), gp=r[13], zp=r[14], duration=r[15]) for r in rows]

    async def save_mail(self, m: Mail) -> None:
        await self._execute(
            "REPLACE INTO mail (mail_id, recipient_id, sender_id, sender_name, sent, is_read, received, subject, "
            "message, item_a, item_b, item_c, item_d, gp, zp, duration) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (m.mail_id, m.recipient_id, m.sender_id, m.sender_name, m.sent, int(m.read), int(m.received), m.subject,
             m.message, *m.items, m.gp, m.zp, m.duration))

    async def delete_mail(self, mail_id: str) -> None:
        await self._execute("DELETE FROM mail WHERE mail_id = %s", (mail_id,))

    # transactions
    async def add_transaction(self, t: Transaction) -> None:
        await self._execute(
            "INSERT INTO transactions (time, user_id, type, item_id, instance_id, duration, amount, recipient_id) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            (t.time, t.user_id, t.type, t.item_id, t.instance_id, t.duration, t.amount, t.recipient_id))

    async def list_transactions(self, user_id: int, limit: int = 50) -> list[Transaction]:
        rows = await self._fetchall(
            "SELECT user_id, type, item_id, instance_id, duration, amount, recipient_id, time FROM transactions "
            "WHERE user_id = %s ORDER BY transaction_id DESC LIMIT %s", (user_id, limit))
        return [Transaction(*r) for r in rows]

    # heartbeat
    async def write_status(self, status: dict, sessions: list[dict]) -> None:
        async with self._pool.acquire() as conn, conn.cursor() as cur:
            await cur.execute(
                "REPLACE INTO server_status (id, started, updated, pid, version, ports, online) "
                "VALUES (1, %s, %s, %s, %s, %s, %s)",
                (status["started"], status["updated"], status["pid"], status["version"], status["ports"],
                 len(sessions)))
            await cur.execute("DELETE FROM online_sessions")
            if sessions:
                await cur.executemany(
                    "INSERT INTO online_sessions (user_id, account, player_name, roles, since) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    [(s["user_id"], s["account"], s["player_name"], s["roles"], s["since"]) for s in sessions])

    # game server nodes
    async def get_node_by_token(self, token_hash: str) -> Node | None:
        row = await self._fetchone(f"SELECT {_NODE_SQL} FROM nodes WHERE token_hash = %s", (token_hash,))
        return _node_from_row(row) if row else None

    async def get_node(self, node_id: int) -> Node | None:
        row = await self._fetchone(f"SELECT {_NODE_SQL} FROM nodes WHERE node_id = %s", (node_id,))
        return _node_from_row(row) if row else None

    async def list_nodes(self) -> list[Node]:
        rows = await self._fetchall(f"SELECT {_NODE_SQL} FROM nodes ORDER BY node_id")
        return [_node_from_row(r) for r in rows]

    async def delete_node(self, node_id: int) -> bool:
        existing = await self.get_node(node_id)
        if existing is None:
            return False
        await self._execute("DELETE FROM nodes WHERE node_id = %s", (node_id,))
        return True

    async def get_node_by_pubkey(self, pubkey: str) -> Node | None:
        row = await self._fetchone(f"SELECT {_NODE_SQL} FROM nodes WHERE pubkey = %s", (pubkey,))
        return _node_from_row(row) if row else None

    async def bind_node_key(self, source_ip: str, pubkey: str) -> Node | None:
        row = await self._fetchone(
            "SELECT node_id FROM nodes WHERE wg_ip = %s AND enabled = 1 AND pubkey = ''", (source_ip,))
        if row is None:
            return None
        await self._execute(
            "UPDATE nodes SET pubkey = %s, tier = 'official' WHERE node_id = %s AND pubkey = ''",
            (pubkey, row[0]))
        return await self.get_node(row[0])

    async def get_onboarding_settings(self, default_auto: bool = False,
                                      default_ttl: int = 172_800) -> OnboardingSettings:
        row = await self._fetchone(
            "SELECT auto_approve, ttl_seconds, updated_at FROM node_onboarding_settings WHERE id = 1"
        )
        if row is None:
            return OnboardingSettings(auto_approve=bool(default_auto), ttl_seconds=max(60, int(default_ttl)))
        return OnboardingSettings(auto_approve=bool(row[0]), ttl_seconds=max(60, int(row[1])), updated_at=row[2])

    async def set_onboarding_settings(self, auto_approve: bool, ttl_seconds: int = 172_800) -> OnboardingSettings:
        ttl = max(60, min(int(ttl_seconds), 30 * 86_400))
        now = utcnow()
        await self._execute(
            "REPLACE INTO node_onboarding_settings (id, auto_approve, ttl_seconds, updated_at) "
            "VALUES (1, %s, %s, %s)",
            (int(bool(auto_approve)), ttl, now),
        )
        return OnboardingSettings(auto_approve=bool(auto_approve), ttl_seconds=ttl, updated_at=now)

    @staticmethod
    def _onboarding_req_from_row(row) -> OnboardingRequest:
        return OnboardingRequest(
            code=row[0], pubkey=row[1], name=row[2], region=row[3] or "", public_host=row[4] or "",
            source=row[5] or "", version=row[6] or "", probe=bool(row[7]), status=row[8] or "pending",
            created_at=row[9], expires_at=row[10],
        )

    async def upsert_onboarding_request(self, req: OnboardingRequest) -> OnboardingRequest:
        await self._execute(
            "INSERT INTO node_onboarding_requests "
            "(code, pubkey, name, region, public_host, source, version, probe, status, created_at, expires_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
            "ON DUPLICATE KEY UPDATE "
            "pubkey=VALUES(pubkey), name=VALUES(name), region=VALUES(region), public_host=VALUES(public_host), "
            "source=VALUES(source), version=VALUES(version), probe=VALUES(probe), status=VALUES(status), "
            "created_at=VALUES(created_at), expires_at=VALUES(expires_at)",
            (req.code.upper(), req.pubkey.lower(), req.name[:64], req.region[:32], req.public_host[:128],
             req.source[:64], req.version[:32], int(bool(req.probe)), req.status[:16], req.created_at, req.expires_at),
        )
        return req

    async def get_onboarding_request(self, code: str) -> OnboardingRequest | None:
        row = await self._fetchone(
            "SELECT code, pubkey, name, region, public_host, source, version, probe, status, created_at, expires_at "
            "FROM node_onboarding_requests WHERE code = %s",
            (code.strip().upper(),),
        )
        return self._onboarding_req_from_row(row) if row else None

    async def list_onboarding_requests(self, now: datetime | None = None) -> list[OnboardingRequest]:
        cutoff = now or utcnow()
        rows = await self._fetchall(
            "SELECT code, pubkey, name, region, public_host, source, version, probe, status, created_at, expires_at "
            "FROM node_onboarding_requests WHERE status = 'pending' AND expires_at > %s ORDER BY created_at ASC",
            (cutoff,),
        )
        return [self._onboarding_req_from_row(r) for r in rows]

    async def set_onboarding_request_status(self, code: str, status: str) -> bool:
        code_u = code.strip().upper()
        row = await self._fetchone("SELECT code FROM node_onboarding_requests WHERE code = %s", (code_u,))
        if row is None:
            return False
        await self._execute("UPDATE node_onboarding_requests SET status = %s WHERE code = %s", (status[:16], code_u))
        return True

    async def prune_onboarding_requests(self, now: datetime | None = None) -> int:
        cutoff = now or utcnow()
        async with self._pool.acquire() as conn, conn.cursor() as cur:
            await cur.execute(
                "DELETE FROM node_onboarding_requests "
                "WHERE expires_at <= %s AND status IN ('pending', 'approved', 'rejected')",
                (cutoff,),
            )
            return cur.rowcount or 0

    async def create_community_node(self, name: str, region: str, public_host: str, pubkey: str,
                                    version: str = "", force_enable: bool = False) -> Node:
        pub = pubkey.strip().lower()
        existing = await self.get_node_by_pubkey(pub)
        if existing is not None:
            if force_enable and not existing.enabled:
                await self._execute("UPDATE nodes SET enabled = 1 WHERE node_id = %s", (existing.node_id,))
                existing = await self.get_node(existing.node_id)
                assert existing is not None
            return existing
        base_name = (name or "Community Node").strip()[:64] or "Community Node"
        short = hashlib.sha256(bytes.fromhex(pub)).hexdigest()[:4].upper()
        candidates = [base_name, f"{base_name[:58]}-{short}"] + [
            f"{base_name[:55]}-{short}-{i}" for i in range(2, 12)
        ]
        now = utcnow()
        last_err: Exception | None = None
        for candidate in candidates:
            digest = hashlib.sha256(secrets.token_bytes(32)).hexdigest()
            try:
                node_id = await self._execute(
                    "INSERT INTO nodes (name, region, public_host, wg_ip, wg_public_key, token_hash, version, "
                    "created, community, pubkey, tier, enabled) "
                    "VALUES (%s, %s, %s, '', '', %s, %s, %s, 1, %s, 'community', 1)",
                    (candidate, region.strip()[:32], public_host.strip()[:128], digest, version.strip()[:32], now, pub),
                )
                created = await self.get_node(node_id)
                if created is not None:
                    return created
            except pymysql.err.IntegrityError as err:
                last_err = err
                # Check if another concurrent request inserted the same pubkey first
                raced = await self.get_node_by_pubkey(pub)
                if raced is not None:
                    return raced
                continue
        raise ValueError(f"could not create community node '{base_name}': {last_err}")

    async def touch_node(self, node: Node) -> None:
        if node.tier != "official":
            await self._execute(
                "UPDATE nodes SET version=%s, max_servers=%s, last_seen=%s, "
                "public_host=IF(%s <> '', %s, public_host), region=IF(%s <> '', %s, region) WHERE node_id=%s",
                (node.version, node.max_servers, node.last_seen,
                 node.public_host, node.public_host, node.region, node.region, node.node_id))
        else:
            await self._execute(
                "UPDATE nodes SET version=%s, max_servers=%s, last_seen=%s, "
                "public_host=IF(public_host = '', %s, public_host), region=IF(region = '', %s, region) WHERE node_id=%s",
                (node.version, node.max_servers, node.last_seen, node.public_host, node.region, node.node_id))

    async def save_game_server(self, s: GameServer) -> int:
        if s.server_id:
            await self._execute(
                "UPDATE game_servers SET name=%s, map=%s, game_mode=%s, players=%s, bots=%s, max_players=%s, "
                "has_password=%s, persistent=%s, state=%s, updated=%s WHERE server_id=%s",
                (s.name, s.map, s.game_mode, s.players, s.bots, s.max_players, int(s.has_password),
                 int(s.persistent), s.state, s.updated, s.server_id))
            return s.server_id
        await self._execute(
            "INSERT INTO game_servers (node_id, port, name, map, game_mode, players, bots, max_players, has_password, "
            "persistent, state, started, updated) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
            "ON DUPLICATE KEY UPDATE server_id=LAST_INSERT_ID(server_id), name=VALUES(name), map=VALUES(map), "
            "game_mode=VALUES(game_mode), players=VALUES(players), bots=VALUES(bots), "
            "max_players=VALUES(max_players), has_password=VALUES(has_password), persistent=VALUES(persistent), "
            "state=VALUES(state), updated=VALUES(updated)",
            (s.node_id, s.port, s.name, s.map, s.game_mode, s.players, s.bots, s.max_players, int(s.has_password),
             int(s.persistent), s.state, s.started, s.updated))
        row = await self._fetchone("SELECT server_id FROM game_servers WHERE node_id = %s AND port = %s",
                                   (s.node_id, s.port))
        return row[0]

    async def delete_game_servers(self, node_id: int | None = None, server_id: int | None = None) -> None:
        if server_id is not None:
            await self._execute("DELETE FROM game_servers WHERE server_id = %s", (server_id,))
        elif node_id is not None:
            await self._execute("DELETE FROM game_servers WHERE node_id = %s", (node_id,))
        else:
            await self._execute("DELETE FROM game_servers")

    @staticmethod
    async def _insert_match(cur, m: MatchResult) -> int:
        await cur.execute(
            "INSERT INTO match_results (server_id, node_id, server_name, map, game_mode, started, ended, winner, "
            "match_uid) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (m.server_id, m.node_id, m.server_name, m.map, m.game_mode, m.started, m.ended, m.winner,
             m.match_uid or None))
        match_id = cur.lastrowid
        if m.players:
            await cur.executemany(
                "INSERT INTO match_players (match_id, user_id, name, team, kills, deaths, assists, score, seconds, "
                "won, xp, gp) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                [(match_id, p.user_id, p.name, p.team, p.kills, p.deaths, p.assists, p.score, p.seconds,
                  int(p.won), p.xp, p.gp) for p in m.players])
        return match_id

    async def add_match(self, m: MatchResult) -> int:
        async with self._pool.acquire() as conn, conn.cursor() as cur:
            return await self._insert_match(cur, m)

    async def apply_match(self, m: MatchResult, stats: dict[int, dict[str, int]],
                          starting_funds: tuple[int, int]) -> int:
        async with self._pool.acquire() as conn:
            await conn.begin()
            try:
                async with conn.cursor() as cur:
                    try:
                        match_id = await self._insert_match(cur, m)
                    except pymysql.err.IntegrityError as ex:
                        if ex.args and ex.args[0] == 1062:  # ux_match_results_uid: already recorded
                            await conn.rollback()
                            return 0
                        raise
                    for user_id, deltas in stats.items():
                        await cur.executemany(
                            "INSERT INTO player_stats (user_id, stat, value) VALUES (%s, %s, %s) "
                            "ON DUPLICATE KEY UPDATE value = value + VALUES(value)",
                            [(user_id, k, v) for k, v in deltas.items()])
                    for p in m.players:
                        if p.xp:
                            await cur.execute("UPDATE profiles SET experience = experience + %s WHERE user_id = %s",
                                              (p.xp, p.user_id))
                        if p.gp:
                            await cur.execute(
                                "INSERT INTO funds (user_id, gp, zp) VALUES (%s, %s, %s) "
                                "ON DUPLICATE KEY UPDATE gp = gp + %s",
                                (p.user_id, starting_funds[0] + p.gp, starting_funds[1], p.gp))
                await conn.commit()
                return match_id
            except BaseException:
                await conn.rollback()
                raise

    # match participation
    async def add_participants(self, node_id: int, instance: str, epoch: int, user_ids) -> None:
        rows = [(node_id, instance, epoch, int(u)) for u in user_ids]
        if rows:
            async with self._pool.acquire() as conn, conn.cursor() as cur:
                await cur.executemany("INSERT IGNORE INTO match_participants (node_id, instance, epoch, user_id) "
                                      "VALUES (%s, %s, %s, %s)", rows)

    async def list_participants(self, node_id: int, instance: str, epoch: int) -> set[int]:
        rows = await self._fetchall("SELECT user_id FROM match_participants WHERE node_id = %s AND instance = %s "
                                    "AND epoch = %s", (node_id, instance, epoch))
        return {r[0] for r in rows}

    async def prune_participants(self, before: datetime) -> int:
        async with self._pool.acquire() as conn, conn.cursor() as cur:
            await cur.execute("DELETE FROM match_participants WHERE first_seen < %s", (before,))
            return cur.rowcount

    # funds
    async def get_funds(self, user_id: int) -> tuple[int, int] | None:
        row = await self._fetchone("SELECT gp, zp FROM funds WHERE user_id = %s", (user_id,))
        return (row[0], row[1]) if row else None

    async def set_funds(self, user_id: int, gp: int, zp: int) -> None:
        await self._execute("INSERT INTO funds (user_id, gp, zp) VALUES (%s, %s, %s) "
                            "ON DUPLICATE KEY UPDATE gp=VALUES(gp), zp=VALUES(zp)", (user_id, gp, zp))

    # atomic money and asset operations (see Storage)
    @contextlib.asynccontextmanager
    async def _tx(self, seed: tuple[int, tuple[int, int]] | None = None):
        """One connection, one transaction: commit when the block ends, roll back on any exception.
        `seed=(user_id, starting)` first makes sure the user's funds row exists. That INSERT IGNORE runs in autocommit
        mode, before BEGIN: inside the transaction two concurrent ones both take a shared lock on the duplicate key
        and then deadlock when they upgrade it for the FOR UPDATE (found by tests/test_money.py)."""
        async with self._pool.acquire() as conn:
            if seed is not None:
                async with conn.cursor() as cur:
                    await cur.execute("INSERT IGNORE INTO funds (user_id, gp, zp) VALUES (%s, %s, %s)",
                                      (seed[0], *seed[1]))
            await conn.begin()
            try:
                async with conn.cursor() as cur:
                    yield cur
                await conn.commit()
            except BaseException:
                await conn.rollback()
                raise

    @staticmethod
    async def _lock_funds(cur, user_id: int) -> tuple[int, int]:
        """Row-locks the user's funds (the row exists: `_tx(seed=...)`). Every money operation takes this lock
        first, which serializes them per user and keeps one lock order, so they cannot deadlock each other."""
        await cur.execute("SELECT gp, zp FROM funds WHERE user_id = %s FOR UPDATE", (user_id,))
        row = await cur.fetchone()
        return row[0], row[1]

    @staticmethod
    async def _put_inventory(cur, item: InventoryItem) -> None:
        await cur.execute(
            "INSERT INTO inventory (instance_id, user_id, item_id, store_id, purchase_type, duration, purchased, "
            "expires, activated, activated_at, removed, uses) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
            "ON DUPLICATE KEY UPDATE duration=VALUES(duration), expires=VALUES(expires), "
            "activated=VALUES(activated), activated_at=VALUES(activated_at), removed=VALUES(removed), uses=VALUES(uses)",
            (item.instance_id, item.user_id, item.item_id, item.store_id, item.purchase_type, item.duration,
             item.purchased, item.expires, int(item.activated), item.activated_at, int(item.removed), max(1, item.uses)))

    @staticmethod
    async def _put_transaction(cur, t: Transaction) -> None:
        await cur.execute(
            "INSERT INTO transactions (time, user_id, type, item_id, instance_id, duration, amount, recipient_id) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            (t.time, t.user_id, t.type, t.item_id, t.instance_id, t.duration, t.amount, t.recipient_id))

    @staticmethod
    async def _put_mail(cur, m: Mail) -> None:
        await cur.execute(
            "REPLACE INTO mail (mail_id, recipient_id, sender_id, sender_name, sent, is_read, received, subject, "
            "message, item_a, item_b, item_c, item_d, gp, zp, duration) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (m.mail_id, m.recipient_id, m.sender_id, m.sender_name, m.sent, int(m.read), int(m.received), m.subject,
             m.message, *m.items, m.gp, m.zp, m.duration))

    async def adjust_funds(self, user_id: int, gp: int, zp: int, starting: tuple[int, int]) -> tuple[int, int] | None:
        async with self._tx((user_id, starting)) as cur:
            old_gp, old_zp = await self._lock_funds(cur, user_id)
            if old_gp + gp < 0 or old_zp + zp < 0:
                return None
            await cur.execute("UPDATE funds SET gp = gp + %s, zp = zp + %s WHERE user_id = %s", (gp, zp, user_id))
            return old_gp + gp, old_zp + zp

    async def purchase_item(self, user_id: int, item: InventoryItem, currency: int, cost: int, max_owned: int,
                            starting: tuple[int, int], transaction: Transaction) -> tuple[int, tuple[int, int]]:
        async with self._tx((user_id, starting)) as cur:
            gp, zp = await self._lock_funds(cur, user_id)
            if max_owned > 0:
                await cur.execute("SELECT COUNT(*) FROM inventory WHERE user_id = %s AND item_id = %s "
                                  "AND expires > %s AND removed = 0", (user_id, item.item_id, item.purchased))
                if (await cur.fetchone())[0] + 1 > max_owned:
                    return Outcome.MAX_OWNED, (gp, zp)
            if (zp if currency == 1 else gp) < cost:
                return Outcome.FUNDS, (gp, zp)
            gp, zp = (gp, zp - cost) if currency == 1 else (gp - cost, zp)
            await cur.execute("UPDATE funds SET gp = %s, zp = %s WHERE user_id = %s", (gp, zp, user_id))
            await self._put_inventory(cur, item)
            await self._put_transaction(cur, transaction)
            return Outcome.OK, (gp, zp)

    async def renew_item(self, user_id: int, item: InventoryItem, expected_expires: datetime, currency: int,
                         cost: int, starting: tuple[int, int], transaction: Transaction) -> tuple[int, tuple[int, int]]:
        async with self._tx((user_id, starting)) as cur:
            gp, zp = await self._lock_funds(cur, user_id)
            await cur.execute("SELECT expires, removed FROM inventory WHERE instance_id = %s AND user_id = %s "
                              "FOR UPDATE", (item.instance_id, user_id))
            row = await cur.fetchone()
            if row is not None and (row[1] or row[0] != expected_expires):
                return Outcome.STALE, (gp, zp)
            if (zp if currency == 1 else gp) < cost:
                return Outcome.FUNDS, (gp, zp)
            gp, zp = (gp, zp - cost) if currency == 1 else (gp - cost, zp)
            await cur.execute("UPDATE funds SET gp = %s, zp = %s WHERE user_id = %s", (gp, zp, user_id))
            await self._put_inventory(cur, item)  # a starter grant has no row yet: this stores it
            await self._put_transaction(cur, transaction)
            return Outcome.OK, (gp, zp)

    async def activate_item(self, user_id: int, instance_id: str, at: datetime, expires: datetime | None,
                            transaction: Transaction) -> bool:
        async with self._tx() as cur:
            await cur.execute(
                "UPDATE inventory SET activated = 1, activated_at = %s, expires = COALESCE(%s, expires) "
                "WHERE instance_id = %s AND user_id = %s AND activated = 0 AND removed = 0",
                (at, expires, instance_id, user_id))
            if cur.rowcount == 0:
                return False
            await self._put_transaction(cur, transaction)
            return True

    async def send_mail(self, mail: Mail, items: list[InventoryItem], gp: int, zp: int,
                        starting: tuple[int, int], transactions: list[Transaction]) -> bool:
        async with self._tx((mail.sender_id, starting)) as cur:
            old_gp, old_zp = await self._lock_funds(cur, mail.sender_id)
            if old_gp < gp or old_zp < zp:
                return False
            for item in items:
                await cur.execute("SELECT removed FROM inventory WHERE instance_id = %s AND user_id = %s FOR UPDATE",
                                  (item.instance_id, item.user_id))
                row = await cur.fetchone()
                if row is not None and row[0]:
                    return False
            if gp or zp:
                await cur.execute("UPDATE funds SET gp = gp - %s, zp = zp - %s WHERE user_id = %s",
                                  (gp, zp, mail.sender_id))
            for item in items:
                item.removed = True
                await self._put_inventory(cur, item)
            for t in transactions:
                await self._put_transaction(cur, t)
            await self._put_mail(cur, mail)
            return True

    async def claim_mail(self, mail_id: str, user_id: int, items: list[InventoryItem], gp: int, zp: int,
                         starting: tuple[int, int], transactions: list[Transaction]) -> bool:
        async with self._tx((user_id, starting) if gp or zp else None) as cur:
            await cur.execute("SELECT received FROM mail WHERE mail_id = %s AND recipient_id = %s FOR UPDATE",
                              (mail_id, user_id))
            row = await cur.fetchone()
            if row is None or row[0]:
                return False
            if gp or zp:
                await self._lock_funds(cur, user_id)
                await cur.execute("UPDATE funds SET gp = gp + %s, zp = zp + %s WHERE user_id = %s", (gp, zp, user_id))
            for item in items:
                await self._put_inventory(cur, item)
            for t in transactions:
                await self._put_transaction(cur, t)
            await cur.execute("UPDATE mail SET received = 1, is_read = 1, item_a = -1, item_b = -1, item_c = -1, "
                              "item_d = -1, gp = 0, zp = 0 WHERE mail_id = %s", (mail_id,))
            return True

    # catalog
    async def list_catalog(self) -> list[CatalogItem]:
        rows = await self._fetchall("SELECT item_id, name, category FROM catalog_items ORDER BY item_id")
        return [CatalogItem(item_id=r[0], name=r[1], category=r[2]) for r in rows]

    async def replace_catalog(self, items: list[CatalogItem]) -> None:
        async with self._pool.acquire() as conn, conn.cursor() as cur:
            await cur.execute("DELETE FROM catalog_items")
            if items:
                await cur.executemany("INSERT INTO catalog_items (item_id, name, category) VALUES (%s, %s, %s)",
                                      [(i.item_id, i.name, i.category) for i in items])

    async def upsert_catalog_items(self, items: list[CatalogItem]) -> None:
        if not items:
            return
        async with self._pool.acquire() as conn, conn.cursor() as cur:
            await cur.executemany("REPLACE INTO catalog_items (item_id, name, category) VALUES (%s, %s, %s)",
                                  [(i.item_id, i.name, i.category) for i in items])

    # store metadata and prices
    async def list_store_items(self) -> list[StoreItem]:
        rows = await self._fetchall(f"SELECT {_STORE_COLS} FROM store_items")
        return [StoreItem(r[0], r[1], r[2], bool(r[3]), r[4], float(r[5]), r[6], r[7], r[8], r[9]) for r in rows]

    async def list_store_prices(self) -> list[StorePrice]:
        rows = await self._fetchall("SELECT item_id, currency, purchase_length, price FROM store_prices")
        return [StorePrice(*r) for r in rows]

    async def replace_store(self, items: list[StoreItem], prices: list[StorePrice]) -> None:
        async with self._pool.acquire() as conn, conn.cursor() as cur:
            await cur.execute("DELETE FROM store_items")
            await cur.execute("DELETE FROM store_prices")
            if items:
                await cur.executemany(f"INSERT INTO store_items ({_STORE_COLS}) VALUES "
                                      "(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)", [_store_row(s) for s in items])
            if prices:
                await cur.executemany("INSERT INTO store_prices (item_id, currency, purchase_length, price) "
                                      "VALUES (%s, %s, %s, %s)",
                                      [(p.item_id, p.currency, p.length, p.price) for p in prices])

    async def save_store_item(self, item: StoreItem) -> None:
        await self._execute(f"REPLACE INTO store_items ({_STORE_COLS}) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                            _store_row(item))

    async def set_price(self, item_id: int, currency: int, length: int, price: int | None) -> None:
        if price is None:
            await self._execute("DELETE FROM store_prices WHERE item_id=%s AND currency=%s AND purchase_length=%s",
                                (item_id, currency, length))
        else:
            await self._execute("REPLACE INTO store_prices (item_id, currency, purchase_length, price) "
                                "VALUES (%s, %s, %s, %s)", (item_id, currency, length, price))

    # purchased inventory
    async def list_inventory(self, user_id: int) -> list[InventoryItem]:
        rows = await self._fetchall(
            "SELECT instance_id, user_id, item_id, store_id, purchase_type, duration, purchased, expires, "
            "activated, activated_at, removed, uses FROM inventory WHERE user_id = %s", (user_id,))
        return [InventoryItem(*r[:8], activated=bool(r[8]), activated_at=r[9], removed=bool(r[10]),
                              uses=r[11]) for r in rows]

    async def add_inventory(self, item: InventoryItem) -> None:
        await self.update_inventory(item)

    async def update_inventory(self, item: InventoryItem) -> None:
        await self._execute(
            "INSERT INTO inventory (instance_id, user_id, item_id, store_id, purchase_type, duration, purchased, "
            "expires, activated, activated_at, removed, uses) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
            "ON DUPLICATE KEY UPDATE duration=VALUES(duration), expires=VALUES(expires), "
            "activated=VALUES(activated), activated_at=VALUES(activated_at), removed=VALUES(removed), uses=VALUES(uses)",
            (item.instance_id, item.user_id, item.item_id, item.store_id, item.purchase_type, item.duration,
             item.purchased, item.expires, int(item.activated), item.activated_at, int(item.removed), max(1, item.uses)))

    # clans
    async def create_clan(self, name: str, tag: str, owner_id: int, motd: str = "") -> Clan:
        clan_id = await self._execute(
            "INSERT INTO clans (name, tag, owner_id, motd) VALUES (%s, %s, %s, %s)",
            (name, tag, owner_id, motd))
        await self.set_clan_member(clan_id, owner_id, 0)
        return Clan(clan_id, name, tag, owner_id, motd)

    async def set_clan_motd(self, clan_id: int, motd: str) -> None:
        await self._execute("UPDATE clans SET motd = %s WHERE clan_id = %s", (motd, clan_id))

    async def clan_conflicts(self, name: str, tag: str) -> tuple[bool, bool]:
        rows = await self._fetchall(
            "SELECT name, tag FROM clans WHERE name = %s OR tag = %s", (name, tag))
        return (any(row[0].lower() == name.lower() for row in rows),
                any(row[1].lower() == tag.lower() for row in rows))

    async def list_clan_members(self, clan_id: int) -> list[tuple[int, int]]:
        rows = await self._fetchall(
            "SELECT user_id, rank_id FROM clan_members WHERE clan_id = %s ORDER BY rank_id, user_id",
            (clan_id,))
        return [(row[0], row[1]) for row in rows]

    async def delete_clan(self, clan_id: int) -> None:
        await self._execute("DELETE FROM clans WHERE clan_id = %s", (clan_id,))

    async def get_user_clan(self, user_id: int) -> tuple[Clan, int] | None:
        row = await self._fetchone(
            "SELECT c.clan_id, c.name, c.tag, c.owner_id, c.motd, m.rank_id FROM clan_members m "
            "JOIN clans c ON c.clan_id = m.clan_id WHERE m.user_id = %s", (user_id,))
        return (Clan(*row[:5]), row[5]) if row else None

    async def set_clan_member(self, clan_id: int, user_id: int, rank: int) -> None:
        await self._execute("INSERT INTO clan_members (user_id, clan_id, rank_id) VALUES (%s, %s, %s) "
                            "ON DUPLICATE KEY UPDATE clan_id=VALUES(clan_id), rank_id=VALUES(rank_id)",
                            (user_id, clan_id, rank))
