"""Account, store, and game-server node administration CLI for BLRC Main Server v1.40.

Usage: python tools/admin.py [-c config.toml] <command> [args]
  accounts                      list accounts
  add <name> <password>         create an account
  passwd <name> <password>      change a password
  ban <name> | unban <name>
  profile <name>                show a profile
  set-xp <name> <xp>            set experience (6615302 = rank 50)
  set-name <account> <player name> [male|female]
  clan-create <clan name> <tag> <leader account>
  clan-add <account in clan> <account to add>
  migrate-json [path]           copy accounts/profiles/funds/catalog from the JSON store into the configured backend
  catalog-import                reload sql/items.sql and sql/store.sql into storage
  price-list <item id | name>   show store prices
  price-set <item id> <gp|zp> <1d|3d|7d|30d|90d|perm> <price|none>
  hide <item id> | unhide <item id>
  discount <item id> <factor>   price multiplier, e.g. 0.5
  funds <account> [gp] [zp]     show or set GP / ZP
  mail-send <account> <subject> <message> [item id ...] [gp=N] [zp=N] [length=1d|3d|7d|30d|90d|perm]
  stats <account> | transactions <account> | friends <account>
  joins                         list pending community node onboarding requests (48h window)
  approve <code>                approve a pending node onboarding code
  reject <code>                 reject a pending node onboarding code
  auto-onboard [on|off]         show or toggle automatic community node onboarding
  nodes                         list registered game server nodes
  node-remove <node_id>         revoke and delete a registered node
"""
from __future__ import annotations

import argparse
import asyncio
import sys
import uuid
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from blr import config as config_mod, passwords  # noqa: E402
from blr.nodes.handshake import code_for  # noqa: E402
from blr.storage import create  # noqa: E402
from blr.storage.base import Mail, OnboardingRequest, StoreItem, utcnow  # noqa: E402
from blr.storage.json_store import JsonStorage  # noqa: E402
from blr.storage.seed import read_catalog, read_store  # noqa: E402

LENGTHS = ("1d", "3d", "7d", "30d", "90d", "perm")
CURRENCIES = ("gp", "zp")


async def store_item(storage, item_id: int) -> StoreItem:
    return next((s for s in await storage.list_store_items() if s.item_id == item_id), None) or StoreItem(item_id)


async def print_prices(storage, query: str) -> None:
    catalog = await storage.list_catalog()
    matches = [c for c in catalog if str(c.item_id) == query] or \
              [c for c in catalog if query.lower() in c.name.lower()]
    prices = await storage.list_store_prices()
    metas = {s.item_id: s for s in await storage.list_store_items()}
    for c in matches[:50]:
        own = {(p.currency, p.length): p.price for p in prices if p.item_id == c.item_id}
        meta = metas.get(c.item_id)
        flags = " hidden" if meta and meta.hidden else ""
        flags += f" discount={meta.discount}" if meta and meta.discount != 1 else ""
        text = "  ".join(f"{LENGTHS[length]} {own[(cur, length)]}{CURRENCIES[cur].upper()}"
                         for cur in (0, 1) for length in range(6) if (cur, length) in own) or "default prices"
        print(f"{c.item_id:6d}  {c.category:22s}  {c.name}{flags}  [{text}]")


async def main(args: argparse.Namespace) -> int:
    cfg = config_mod.load(args.config)
    storage = create(cfg)
    await storage.open()
    try:
        cmd, rest = args.command, args.args
        if cmd == "accounts":
            for a in await storage.list_accounts():
                p = await storage.get_profile(a.user_id)
                gp_zp = await storage.get_funds(a.user_id)
                print(f"{a.user_id:6d}  {a.name:20s}  player={p.player_name if p else '-':20s}  "
                      f"xp={p.experience if p else 0:<9d}  funds={gp_zp}  "
                      f"{'BANNED  ' if a.banned else ''}last={a.last_login}")
        elif cmd == "add" and len(rest) == 2:
            a = await storage.create_account(rest[0], passwords.hash_password(rest[1]))
            print(f"created {a.name} (user_id={a.user_id})")
        elif cmd == "passwd" and len(rest) == 2:
            a = await storage.get_account(rest[0])
            if a is None:
                print("no such account")
                return 1
            a.pass_hash = passwords.hash_password(rest[1])
            await storage.update_account(a)
            print("updated")
        elif cmd in ("ban", "unban") and len(rest) == 1:
            a = await storage.get_account(rest[0])
            if a is None:
                print("no such account")
                return 1
            a.banned = cmd == "ban"
            await storage.update_account(a)
            print("updated")
        elif cmd == "profile" and len(rest) == 1:
            a = await storage.get_account(rest[0])
            if a is None:
                print("no such account")
                return 1
            p = await storage.get_profile(a.user_id)
            print(p)
        elif cmd == "set-xp" and len(rest) == 2:
            a = await storage.get_account(rest[0])
            if a is None:
                print("no such account")
                return 1
            p, _ = await storage.get_or_create_profile(a.user_id)
            p.experience = int(rest[1])
            await storage.save_profile(p)
            print(f"experience={p.experience}")
        elif cmd == "set-name" and len(rest) in (2, 3):
            a = await storage.get_account(rest[0])
            if a is None:
                print("no such account")
                return 1
            p, _ = await storage.get_or_create_profile(a.user_id)
            p.player_name = rest[1]
            if len(rest) == 3:
                p.is_female = rest[2].lower().startswith("f")
            await storage.save_profile(p)
            print(f"player_name={p.player_name} female={p.is_female}")
        elif cmd == "clan-create" and len(rest) == 3:
            leader = await storage.get_account(rest[2])
            if leader is None:
                print("no such leader account")
                return 1
            c = await storage.create_clan(rest[0], rest[1], leader.user_id)
            print(f"created clan {c.clan_id} [{c.tag}] {c.name}")
        elif cmd == "clan-add" and len(rest) == 2:
            member = await storage.get_account(rest[0])
            target = await storage.get_account(rest[1])
            if not member or not target:
                print("account not found")
                return 1
            clan = await storage.get_user_clan(member.user_id)
            if not clan:
                print(f"{member.name} is not in a clan")
                return 1
            await storage.set_clan_member(clan[0].clan_id, target.user_id, 4)
            print(f"added {target.name} to [{clan[0].tag}]")
        elif cmd == "migrate-json":
            src_path = Path(rest[0]) if rest else cfg.resolve("data/store.json")
            source = JsonStorage(src_path)
            await source.open()
            id_map: dict[int, int] = {}
            for a in await source.list_accounts():
                existing = await storage.get_account(a.name)
                target = existing or await storage.create_account(a.name, a.pass_hash, a.steam_id)
                target.pass_hash, target.banned, target.last_login = a.pass_hash, a.banned, a.last_login
                await storage.update_account(target)
                id_map[a.user_id] = target.user_id
                print(f"account {a.name}: {a.user_id} -> {target.user_id}")
                profile = await source.get_profile(a.user_id)
                if profile:
                    profile.user_id = target.user_id
                    await storage.save_profile(profile)
                funds = await source.get_funds(a.user_id)
                if funds:
                    await storage.set_funds(target.user_id, *funds)
            catalog = await source.list_catalog()
            if catalog:
                await storage.replace_catalog(catalog)
                print(f"catalog: {len(catalog)} items")
        elif cmd == "catalog-import":
            catalog = read_catalog()
            items, prices = read_store()
            await storage.replace_catalog(catalog)
            await storage.replace_store(items, prices)
            print(f"catalog: {len(catalog)} items, store: {len(items)} items, {len(prices)} prices")
        elif cmd == "price-list" and rest:
            await print_prices(storage, " ".join(rest))
        elif cmd == "price-set" and len(rest) == 4 and rest[1].lower() in CURRENCIES and rest[2].lower() in LENGTHS:
            price = None if rest[3].lower() == "none" else int(rest[3])
            await storage.set_price(int(rest[0]), CURRENCIES.index(rest[1].lower()), LENGTHS.index(rest[2].lower()),
                                    price)
            await print_prices(storage, rest[0])
        elif cmd in ("hide", "unhide") and len(rest) == 1:
            s = await store_item(storage, int(rest[0]))
            s.hidden = cmd == "hide"
            await storage.save_store_item(s)
            await print_prices(storage, rest[0])
        elif cmd == "discount" and len(rest) == 2:
            s = await store_item(storage, int(rest[0]))
            s.discount = float(rest[1])
            await storage.save_store_item(s)
            await print_prices(storage, rest[0])
        elif cmd == "joins":
            now_dt = utcnow()
            await storage.prune_onboarding_requests(now_dt)
            reqs = await storage.list_onboarding_requests(now_dt)
            if not reqs:
                print("no pending node onboarding requests")
            for r in reqs:
                rem = max(0, int((r.expires_at - now_dt).total_seconds()))
                print(f"{r.code}  name='{r.name}'  host={r.public_host or '-'}  region={r.region or '-'}  "
                      f"udp8999={'up' if r.probe else 'down'}  expires_in={rem // 3600}h{(rem % 3600) // 60:02d}m")
        elif cmd == "approve" and len(rest) == 1:
            code = rest[0].strip().upper()
            now_dt = utcnow()
            req = await storage.get_onboarding_request(code)
            if req is None or req.status not in ("pending", "deauthed") or req.expires_at <= now_dt:
                print(f"no pending onboarding request for code '{code}'")
                return 1
            node = await storage.create_community_node(
                name=req.name, region=req.region, public_host=req.public_host,
                pubkey=req.pubkey, version=req.version, force_enable=True,
            )
            await storage.set_onboarding_request_status(code, "approved")
            print(f"approved {code} -> node_id={node.node_id} name='{node.name}' [{node.tier}]")
        elif cmd == "reject" and len(rest) == 1:
            code = rest[0].strip().upper()
            req = await storage.get_onboarding_request(code)
            if req is None or req.status == "approved":
                print(f"no pending onboarding request for code '{code}'")
                return 1
            await storage.set_onboarding_request_status(code, "rejected")
            print(f"rejected {code}")
        elif cmd == "auto-onboard":
            cur = await storage.get_onboarding_settings(
                default_auto=cfg.nodes.auto_approve_onboarding,
                default_ttl=cfg.nodes.onboarding_ttl,
            )
            if rest:
                enable = rest[0].strip().lower() in ("1", "true", "on", "yes")
                cur = await storage.set_onboarding_settings(enable, cur.ttl_seconds)
            print(f"auto_approve_onboarding = {cur.auto_approve}  ttl = {cur.ttl_seconds}s ({cur.ttl_seconds // 3600}h)")
        elif cmd == "nodes":
            rows = await storage.list_nodes()
            if not rows:
                print("no registered nodes")
            for n in rows:
                print(f"{n.node_id:4d}  {n.name:24s}  tier={n.tier:10s}  host={n.public_host or '-':18s}  "
                      f"region={n.region or '-':6s}  enabled={n.enabled}  last_seen={n.last_seen}")
        elif cmd == "node-remove" and len(rest) == 1:
            nid = int(rest[0])
            node = await storage.get_node(nid)
            if node is None:
                print(f"no node with id {nid}")
                return 1
            if node.pubkey:
                now_dt = utcnow()
                await storage.upsert_onboarding_request(OnboardingRequest(
                    code=code_for(node.pubkey), pubkey=node.pubkey, name=node.name,
                    status="deauthed", created_at=now_dt, expires_at=now_dt + timedelta(days=365),
                ))
            await storage.delete_node(nid)
            print(f"removed node {nid} ('{node.name}')")
        elif cmd in ("funds", "mail-send", "stats", "transactions", "friends") and rest:
            a = await storage.get_account(rest[0])
            if a is None:
                print("no such account")
                return 1
            if cmd == "funds":
                if len(rest) >= 2:
                    gp, zp = await storage.get_funds(a.user_id) or (cfg.starting_gp, cfg.starting_zp)
                    await storage.set_funds(a.user_id, int(rest[1]), int(rest[2]) if len(rest) > 2 else zp)
                print(f"{a.name}: GP/ZP = {await storage.get_funds(a.user_id)}")
            elif cmd == "mail-send" and len(rest) >= 3:
                extra = dict(x.split("=", 1) for x in rest[3:] if "=" in x)
                items = [int(x) for x in rest[3:] if x.isdigit()][:4]
                mail = Mail(mail_id=str(uuid.uuid4()), recipient_id=a.user_id, sender_name="Admin", subject=rest[1],
                            message=rest[2], items=tuple(items + [-1] * (4 - len(items))),
                            gp=int(extra.get("gp", 0)), zp=int(extra.get("zp", 0)),
                            duration=LENGTHS.index(extra.get("length", "perm")))
                await storage.save_mail(mail)
                print(f"mail {mail.mail_id} to {a.name}: items={mail.items} gp={mail.gp} zp={mail.zp}")
            elif cmd == "stats":
                print(await storage.get_stats(a.user_id) or "no stats")
            elif cmd == "transactions":
                for t in await storage.list_transactions(a.user_id):
                    print(f"{t.time}  type={t.type} item={t.item_id} instance={t.instance_id} amount={t.amount} "
                          f"to={t.recipient_id}")
            elif cmd == "friends":
                for f in await storage.list_friends(a.user_id):
                    print(f"{f.friend_id}  state={f.state} added={f.added}")
        else:
            print(__doc__)
            return 1
        return 0
    finally:
        await storage.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("-c", "--config", default=str(ROOT / "config.toml"))
    parser.add_argument("command", nargs="?", default="")
    parser.add_argument("args", nargs="*")
    sys.exit(asyncio.run(main(parser.parse_args())))
