from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from . import config as config_mod
from . import log, passwords
from .handlers import auth, chat, game, inventory, mail, player, social  # noqa: F401
from .handlers.base import Context, RoleHandler
from .net import tcp, udp
from .net.session import SessionRegistry
from .nodes.api import NodeService
from .release import RELEASE
from .storage import create as create_storage
from .storage.base import utcnow
from .storage.seed import seed_if_empty

logger = log.get("Main")
SESSION_SWEEP_SECONDS = 10
PING_PORT = 8999


def build_handlers(ctx: Context) -> dict[str, RoleHandler]:
    """The four TCP roles with their dispatch tables."""
    auth_handler = RoleHandler("Auth", ctx, auth.handlers)
    auth_handler.on_disconnect_hooks.append(auth.on_disconnected)
    social_handler = RoleHandler("Social", ctx, game.shared, game.social)
    social_handler.on_disconnect_hooks.append(chat.on_social_disconnected)
    return {
        "Auth": auth_handler,
        "Item": RoleHandler("Item", ctx, game.shared, game.item),
        "Super": RoleHandler("Super", ctx, game.shared, game.super_),
        "Social": social_handler,
    }


async def run(config_path: Path) -> None:
    cfg = config_mod.load(config_path)
    log.setup(cfg.resolve(cfg.log_dir))
    storage = create_storage(cfg)
    await storage.open()
    await seed_if_empty(storage)
    ctx = Context(cfg, storage, SessionRegistry())
    accounts = await storage.list_accounts()
    oset = await storage.get_onboarding_settings(
        default_auto=cfg.nodes.auto_approve_onboarding,
        default_ttl=cfg.nodes.onboarding_ttl,
    )
    logger.info(f"{RELEASE}, storage={cfg.database.backend}, {len(accounts)} account(s), "
                f"auto-register={'on' if cfg.auto_register else 'off'}, "
                f"auto-onboard={'on' if oset.auto_approve else 'off'} (ttl={oset.ttl_seconds // 3600}h)")

    handlers = build_handlers(ctx)
    roles = {
        "Auth": (cfg.auth, handlers["Auth"]),
        "Item": (cfg.item, handlers["Item"]),
        "Super": (cfg.super, handlers["Super"]),
        "Social": (cfg.social, handlers["Social"]),
    }

    servers = []
    transports = []
    for name, (endpoint, handler) in roles.items():
        if endpoint.enabled:
            servers.append(await tcp.serve(name, cfg.bind_address, endpoint.port, handler))
    if cfg.auth.enabled:
        transports.append(await udp.serve("AuthUdp", cfg.bind_address, cfg.auth.port, auth.respond_udp, cfg.log_messages))
        try:
            transports.append(await udp.serve("PingUdp", cfg.bind_address, PING_PORT, auth.respond_udp, cfg.log_messages))
        except OSError as exc:
            logger.warning(f"ping responder not started on udp {PING_PORT}: {exc}")
    node_svc: NodeService | None = None
    if cfg.node.enabled:
        node_svc = NodeService(ctx)
        servers.append(await node_svc.start())

    stop = asyncio.Event()
    asyncio.get_running_loop().run_in_executor(None, _command_loop, ctx, node_svc, asyncio.get_running_loop(), stop)
    beat = asyncio.create_task(_session_sweep(ctx))
    try:
        await stop.wait()
    finally:
        beat.cancel()
        if node_svc is not None and hasattr(node_svc, "_sweep_task"):
            node_svc._sweep_task.cancel()
        for s in servers:
            s.close()
        for t in transports:
            t.close()
        await storage.close()
        logger.info("stopped")


async def _session_sweep(ctx: Context) -> None:
    """Ends active sessions whose account was banned, deleted, or had its password changed."""
    while True:
        try:
            for s in ctx.sessions.all():
                current = await ctx.storage.get_account_by_id(s.account.user_id)
                if current is None or current.banned or current.pass_hash != s.account.pass_hash:
                    logger.warning(f"account {s.account.name} was banned, removed or changed: ending its session")
                    ctx.sessions.kick(s.account.user_id)
        except Exception as ex:
            logger.warning(f"session sweep failed: {ex}")
        await asyncio.sleep(SESSION_SWEEP_SECONDS)


def _command_loop(ctx: Context, node_svc: NodeService | None, loop: asyncio.AbstractEventLoop, stop: asyncio.Event) -> None:
    logger.info(
        "commands: accounts, add <name> <pw>, passwd <name> <pw>, ban <name>, unban <name>, online, "
        "joins, nodes, approve <code>, reject <code>, auto-onboard <on|off>, quit"
    )

    def call(coro):
        return asyncio.run_coroutine_threadsafe(coro, loop).result()

    for line in sys.stdin:
        parts = line.split(maxsplit=2)
        if not parts:
            continue
        cmd = parts[0].lower()
        try:
            if cmd == "accounts":
                for a in call(ctx.storage.list_accounts()):
                    logger.info(f"{a.user_id} {a.name}{' [banned]' if a.banned else ''} last login {a.last_login}")
            elif cmd == "add" and len(parts) == 3:
                a = call(ctx.storage.create_account(parts[1], passwords.hash_password(parts[2])))
                logger.info(f"created {a.name} ({a.user_id})")
            elif cmd == "passwd" and len(parts) == 3:
                a = call(ctx.storage.get_account(parts[1]))
                if a is None:
                    logger.warning("no such account")
                    continue
                a.pass_hash = passwords.hash_password(parts[2])
                call(ctx.storage.update_account(a))
                logger.info("password changed")
            elif cmd in ("ban", "unban") and len(parts) >= 2:
                a = call(ctx.storage.get_account(parts[1]))
                if a is None:
                    logger.warning("no such account")
                    continue
                a.banned = cmd == "ban"
                call(ctx.storage.update_account(a))
                logger.info("done")
            elif cmd == "online":
                logger.info(f"{len(ctx.sessions)} online")
            elif cmd == "joins":
                now_dt = utcnow()
                reqs = call(ctx.storage.list_onboarding_requests(now_dt))
                if not reqs:
                    logger.info("no pending onboarding requests")
                for r in reqs:
                    rem_h = max(0, int((r.expires_at - now_dt).total_seconds())) // 3600
                    logger.info(f"code={r.code} name='{r.name}' host={r.public_host or '-'} region={r.region or '-'} "
                                f"expires_in={rem_h}h")
            elif cmd == "nodes":
                rows = call(ctx.storage.list_nodes())
                if not rows:
                    logger.info("no nodes registered")
                for n in rows:
                    live = node_svc is not None and n.node_id in node_svc.registry.links
                    logger.info(f"id={n.node_id} '{n.name}' [{n.tier}] host={n.public_host or '-'} "
                                f"{'ONLINE' if live else 'offline'}")
            elif cmd == "approve" and len(parts) >= 2:
                if node_svc is not None:
                    node = call(node_svc.approve_join(parts[1]))
                else:
                    code = parts[1].strip().upper()
                    req = call(ctx.storage.get_onboarding_request(code))
                    if req is None or req.expires_at <= utcnow():
                        logger.warning(f"no pending onboarding request for {code}")
                        continue
                    node = call(ctx.storage.create_community_node(
                        req.name, req.region, req.public_host, req.pubkey, req.version, force_enable=True))
                    call(ctx.storage.set_onboarding_request_status(code, "approved"))
                logger.info(f"approved node {node.node_id} '{node.name}'")
            elif cmd == "reject" and len(parts) >= 2:
                if node_svc is not None:
                    call(node_svc.reject_join(parts[1]))
                else:
                    call(ctx.storage.set_onboarding_request_status(parts[1].strip().upper(), "rejected"))
                logger.info(f"rejected {parts[1].strip().upper()}")
            elif cmd == "auto-onboard" and len(parts) >= 2:
                val = parts[1].strip().lower() in ("1", "true", "on", "yes")
                cur = call(ctx.storage.get_onboarding_settings(
                    ctx.config.nodes.auto_approve_onboarding, ctx.config.nodes.onboarding_ttl))
                updated = call(ctx.storage.set_onboarding_settings(val, cur.ttl_seconds))
                logger.info(f"auto_approve_onboarding = {updated.auto_approve} (ttl={updated.ttl_seconds // 3600}h)")
            elif cmd in ("quit", "exit"):
                loop.call_soon_threadsafe(stop.set)
                return
            else:
                logger.warning("unknown command")
        except Exception as ex:
            logger.error(str(ex))
