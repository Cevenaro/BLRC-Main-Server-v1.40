"""config.toml loading. Secrets can come from the environment instead of the file."""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .log import get as get_log


@dataclass
class Endpoint:
    enabled: bool = True
    port: int = 0


@dataclass
class DatabaseConfig:
    backend: str = "json"  # "json" or "mysql"
    json_path: str = "data/store.json"
    host: str = "127.0.0.1"
    port: int = 3306
    name: str = "BLR"
    user: str = ""
    password: str = ""
    pool_size: int = 5
    # TLS to a remote MySQL: a CA bundle turns it on (server certificate verified); client cert/key are optional.
    # ssl_verify_identity also checks the host name against the certificate. Empty ssl_ca: plain connection.
    ssl_ca: str = ""
    ssl_cert: str = ""
    ssl_key: str = ""
    ssl_verify_identity: bool = True


@dataclass
class NodesConfig:
    # Seconds without a node heartbeat before its servers leave the server list.
    heartbeat_timeout: int = 30
    # Kick players who join a game server without a logged-in session.
    require_session: bool = True
    # TLS for wss:// (PEM files); plain ws:// when empty.
    tls_cert: str = ""
    tls_key: str = ""
    # Address the node API (/node, /node/join) listens on. Empty: 127.0.0.1 loopback only
    # (set to 0.0.0.0 or a private interface IP when nodes run on separate machines).
    bind_address: str = ""
    # true: a node must have a wg_ip in the database and connect from exactly that address.
    require_wireguard: bool = False
    # Community node onboarding policy.
    # false: requests wait in the onboarding queue for manual approval (`approve <code>`).
    # true: valid Ed25519 /node/join requests create a community node immediately.
    auto_approve_onboarding: bool = False
    # Seconds a manual onboarding request stays pending before expiring (172800 = 48 hours / 2 days).
    onboarding_ttl: int = 172_800


@dataclass
class RewardsConfig:
    """XP/GP for a finished match. Players with less than min_seconds in the match get nothing."""
    min_seconds: int = 60
    # Limits on what a node may report (a node is trusted to run the game, not to mint rewards without bound).
    max_match_seconds: int = 4 * 3600   # a report claiming a longer match is rejected
    max_reports_per_hour: int = 120     # match reports accepted per node and hour; more are dropped
    xp_per_kill: int = 50
    xp_per_minute: int = 20
    xp_per_match: int = 200
    xp_win_bonus: int = 300
    gp_per_kill: int = 5
    gp_per_minute: int = 2
    gp_per_match: int = 50
    gp_win_bonus: int = 100
    events: list = field(default_factory=list)


@dataclass
class RewardEvent:
    """A window, compared to the match end time, that multiplies XP and GP. Percents add when windows overlap."""
    name: str
    start: datetime
    end: datetime
    xp_percent: int = 0
    gp_percent: int = 0


@dataclass
class Config:
    bind_address: str = "0.0.0.0"
    # Ports of the client's "US / AU" region (auth/store/chat.blwest1.perfectworld.com).
    auth: Endpoint = field(default_factory=lambda: Endpoint(port=9000))
    item: Endpoint = field(default_factory=lambda: Endpoint(port=9001))
    super: Endpoint = field(default_factory=lambda: Endpoint(port=9002))
    social: Endpoint = field(default_factory=lambda: Endpoint(port=9003))
    # WebSocket API for blr-node dedicated server agents.
    node: Endpoint = field(default_factory=lambda: Endpoint(port=9010))
    nodes: NodesConfig = field(default_factory=NodesConfig)
    rewards: RewardsConfig = field(default_factory=RewardsConfig)
    auto_register: bool = True
    required_client_version: str = "v1.40"
    log_messages: bool = True
    log_dir: str = "logs"
    # Every account owns every catalog item (dev mode until a store exists).
    grant_all_items: bool = True
    max_inventory: int = 5000   # purchased/stored items per account; purchases beyond it answer InventoryCapped
    starting_gp: int = 1_000_000
    starting_zp: int = 1_000_000
    # XP given to new profiles; 6615302 is rank 50 (FoxUnlockInfo.RankData), which lifts every rank lock.
    starting_experience: int = 6_615_302
    # Region shown in friends' presence.
    region_name: str = "US"
    # Accounts that act as game servers (main-mode nodes log in as one): they may read other players' profile and
    # inventory. Everyone else can only touch their own data.
    server_accounts: tuple = ("gameserver",)
    # false: WriteStats / AddExperience / GP+ZP Add/Remove are refused for everybody. true: a server account may
    # send them. The real client and the nodes never do, so keep it off.
    allow_server_messages: bool = False
    # Item/Super/Social logins must come from the address that logged in on Auth. The login carries only the numeric
    # user id (no proof of possession is known for the v1.40 client), so this is the only check available.
    session_ip_check: bool = True
    # Connection limits. Heartbeats arrive every 60 s on a healthy connection.
    idle_timeout: int = 600       # seconds without any data on a logged-in connection
    login_timeout: int = 120      # seconds a connection may stay without a login
    max_connections: int = 256    # per role
    login_attempts: int = 10      # failed logins per source address ...
    login_window: int = 60        # ... within this many seconds before further attempts are refused
    database: DatabaseConfig = field(default_factory=DatabaseConfig)
    base_dir: Path = Path(".")

    def resolve(self, path: str) -> Path:
        p = Path(path)
        return p if p.is_absolute() else self.base_dir / p


def _endpoint(raw: dict, default_port: int) -> Endpoint:
    return Endpoint(enabled=bool(raw.get("enabled", True)), port=int(raw.get("port", default_port)))


def _reward_events(raw) -> list:
    """[[rewards.events]] rows. A bad date is skipped and logged; it does not stop the server from starting."""
    if not isinstance(raw, list):
        return []
    logger = get_log("Config")
    out = []
    for row in raw:
        if not isinstance(row, dict):
            logger.warning("rewards.events entry ignored: not a table")
            continue
        name = str(row.get("name", ""))[:64]
        try:
            start = datetime.fromisoformat(str(row.get("start", "")))
            end = datetime.fromisoformat(str(row.get("end", "")))
        except ValueError:
            logger.warning(f"rewards.events {name!r} ignored: bad date")
            continue
        if end <= start:
            logger.warning(f"rewards.events {name!r} ignored: end is not after start")
            continue
        try:
            xp = max(0, int(row.get("xp_percent", 0) or 0))
            gp = max(0, int(row.get("gp_percent", 0) or 0))
        except (TypeError, ValueError):
            logger.warning(f"rewards.events {name!r} ignored: bad percent")
            continue
        out.append(RewardEvent(name, start, end, xp, gp))
    return out


def _fill(target: object, raw: dict) -> None:
    """Copies known keys from a TOML table onto a dataclass, converted to the field's default type."""
    for key, value in raw.items():
        if hasattr(target, key):
            setattr(target, key, type(getattr(target, key))(value))


def load(path: str | Path) -> Config:
    path = Path(path)
    cfg = Config(base_dir=path.parent.resolve())
    if path.exists():
        with path.open("rb") as f:
            raw = tomllib.load(f)
        server = raw.get("server", {})
        cfg.bind_address = server.get("bind_address", cfg.bind_address)
        cfg.auto_register = server.get("auto_register", cfg.auto_register)
        cfg.required_client_version = server.get("required_client_version", cfg.required_client_version)
        cfg.log_messages = server.get("log_messages", cfg.log_messages)
        cfg.log_dir = server.get("log_dir", cfg.log_dir)
        cfg.grant_all_items = server.get("grant_all_items", cfg.grant_all_items)
        cfg.max_inventory = int(server.get("max_inventory", cfg.max_inventory))
        cfg.starting_gp = server.get("starting_gp", cfg.starting_gp)
        cfg.starting_zp = server.get("starting_zp", cfg.starting_zp)
        cfg.starting_experience = server.get("starting_experience", cfg.starting_experience)
        cfg.region_name = server.get("region_name", cfg.region_name)
        cfg.server_accounts = tuple(str(n).lower() for n in server.get("server_accounts", cfg.server_accounts))
        cfg.allow_server_messages = bool(server.get("allow_server_messages", cfg.allow_server_messages))
        cfg.session_ip_check = bool(server.get("session_ip_check", cfg.session_ip_check))
        for key in ("idle_timeout", "login_timeout", "max_connections", "login_attempts", "login_window"):
            if key in server:
                setattr(cfg, key, int(server[key]))
        ports = raw.get("ports", {})
        cfg.auth = _endpoint(ports.get("auth", {}), 9000)
        cfg.item = _endpoint(ports.get("item", {}), 9001)
        cfg.super = _endpoint(ports.get("super", {}), 9002)
        cfg.social = _endpoint(ports.get("social", {}), 9003)
        cfg.node = _endpoint(ports.get("node", {}), 9010)
        _fill(cfg.nodes, raw.get("nodes", {}))
        rewards = dict(raw.get("rewards", {}))
        event_rows = rewards.pop("events", [])
        _fill(cfg.rewards, rewards)
        cfg.rewards.events = _reward_events(event_rows)
        db = raw.get("database", {})
        for key in ("backend", "json_path", "host", "name", "user", "password", "ssl_ca", "ssl_cert", "ssl_key"):
            if key in db:
                setattr(cfg.database, key, str(db[key]))
        if "ssl_verify_identity" in db:
            cfg.database.ssl_verify_identity = bool(db["ssl_verify_identity"])
        for key in ("port", "pool_size"):
            if key in db:
                setattr(cfg.database, key, int(db[key]))

    env = os.environ
    cfg.database.backend = env.get("BLR_DB_BACKEND", cfg.database.backend)
    cfg.database.host = env.get("BLR_DB_HOST", cfg.database.host)
    cfg.database.port = int(env.get("BLR_DB_PORT", cfg.database.port))
    cfg.database.name = env.get("BLR_DB_NAME", cfg.database.name)
    cfg.database.user = env.get("BLR_DB_USER", cfg.database.user)
    cfg.database.password = env.get("BLR_DB_PASSWORD", cfg.database.password)
    if "BLR_AUTO_APPROVE_ONBOARDING" in env:
        cfg.nodes.auto_approve_onboarding = env["BLR_AUTO_APPROVE_ONBOARDING"].strip().lower() in ("1", "true", "yes", "on")
    if "BLR_ONBOARDING_TTL" in env:
        cfg.nodes.onboarding_ttl = max(60, int(env["BLR_ONBOARDING_TTL"]))
    return cfg
