"""Career stats, experience and GP/ZP balance messages (PWAPICommon Matchmaking, Player and Currency queries).

WriteStats, AddExperience and the GP/ZP add/remove messages come from game servers and tools rather than the
client, so they are registered on every role.
"""
from __future__ import annotations

import re
from datetime import datetime

from ..net.tcp import Connection
from ..protocol import Message, MessageType
from ..storage.base import utcnow
from .base import Context
from .game import _target_id, _user_id, on_item, on_shared

# Counters stored by WriteStats / match reports. The career page does not read these as <kills> tags.
STAT_NAMES = ("kills", "deaths", "assists", "suicides", "headshots", "matches", "fired", "hits", "kill_streak",
              "wins", "losses", "win_streak", "lose_streak", "score", "playtime", "total_cp", "max_cp")
# Best-of values rather than running totals.
MAX_STATS = {"kill_streak", "win_streak", "lose_streak", "max_cp", "streak"}

# Tokens the career SWF (addSocialProfileRefactoredStats) already knows how to label.
# A name outside this set, and outside the weapon / gear / gametype markers below, is handed to
# Localize("FoxMenuUI", "PlayerStats", name) and draws ?INT?FoxMenuUI.PlayerStats.<name>?
GENERAL_TOKENS = (
    "timeplayed", "timeused", "matches", "wins", "losses", "winpct",
    "kills", "deaths", "assists", "suicides", "headshots",
    "roundsfired", "roundshit", "acc", "earnedcp", "cpspent", "streak",
    "depotuses", "healthbuys", "healthrefill", "ammobuys", "heavyammobuys",
    "captures", "timecapturing", "tagscollected",
)
# Substrings that place a stored counter on the primaries, secondaries, gear, melee, tactical,
# depot, or gametype blocks. Taken from the same SWF string pool (_ar_ + FriendlyName, _pri_gen, gt_tdm_, ...).
CAREER_MARKERS = (
    "_pri_gen", "_sec_gen", "_gear_gen", "_mel_gen", "_tac_gen", "_dpt_gen", "_gt_gen",
    "_ar_", "_ar2_", "_m4_", "_ak_", "_blp_", "_blp2_", "_cr_", "_bas_", "_amr_",
    "_smg_", "_smg2_", "_smgi_", "_lmg_", "_lmg2_",
    "_9mm_", "_p45_", "_rev_", "_snub_", "_ap_", "_mp_", "_sg_", "_asg_", "_dg_",
    "_frag_", "_flg_", "_digi_", "_eg_", "_tox_", "_he_", "_pm_", "_smine_",
    "_pdec_", "_jamm_", "_holo_", "_com_", "_son_", "_mc_", "_ha_", "_tk_", "_ts_",
    "_thk_", "_cb_", "_thk2_", "_syr_", "_rep_", "_ammopk_", "_heal_", "_clo_",
    "_bcd_", "_beac_", "_hjam_", "_bcd2_", "_clo2_", "_fla_", "_hst_", "_hsrg_",
    "_hsmg_", "_rlav_", "_rl_", "_gl_", "_mg_", "_turr_", "_airs_", "_rg_",
    "_hsdec_", "_ka_", "_bot_",
)
_STAT_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")


def career_stat_name(name: str, extra_markers: set[str] | tuple[str, ...] = ()) -> bool:
    """True for a counter the career page can show, including weapon, gear, DLC, and gametype rows."""
    if not _STAT_NAME.fullmatch(name):
        return False
    if name in STAT_NAMES or name in GENERAL_TOKENS:
        return True
    if name.startswith("gt_"):
        return True
    if any(marker in name for marker in CAREER_MARKERS):
        return True
    return bool(extra_markers) and any(marker in name for marker in extra_markers)


def _xml_attr(value: str) -> str:
    return (value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;"))


def _stamp(when: datetime | None) -> str:
    return (when or utcnow()).strftime("%Y-%m-%dT%H:%M:%S")


def _stat_value(value: int | float) -> str:
    if isinstance(value, float) and not value.is_integer():
        return f"{value:.2f}"
    return str(int(value))


def _stored(stats: dict[str, int], *keys: str) -> int:
    for key in keys:
        if key in stats and stats[key] is not None:
            try:
                return int(stats[key])
            except (TypeError, ValueError):
                continue
    return 0


def career_rows(stats: dict[str, int], extra_markers: set[str] | tuple[str, ...] = ()) -> list[tuple[str, int | float]]:
    """General counters under the names the career SWF labels, plus any stored weapon, gear, or mode row.

    Legacy columns (`playtime`, `score`, `fired`, `hits`) are renamed on the way out. `kd_ratio` is not a
    career-page name, so it is not sent.
    """
    fired = _stored(stats, "roundsfired", "fired")
    hits = _stored(stats, "roundshit", "hits")
    matches = _stored(stats, "matches")
    wins = _stored(stats, "wins")
    general: list[tuple[str, int | float]] = [
        ("timeplayed", _stored(stats, "timeplayed", "playtime")),
        ("timeused", _stored(stats, "timeused")),
        ("matches", matches),
        ("wins", wins),
        ("losses", _stored(stats, "losses")),
        ("winpct", (wins * 100 // matches) if matches else 0),
        ("kills", _stored(stats, "kills")),
        ("deaths", _stored(stats, "deaths")),
        ("assists", _stored(stats, "assists")),
        ("suicides", _stored(stats, "suicides")),
        ("headshots", _stored(stats, "headshots")),
        ("roundsfired", fired),
        ("roundshit", hits),
        ("acc", (hits * 100 // fired) if fired else 0),
        ("earnedcp", _stored(stats, "earnedcp", "score")),
        ("cpspent", _stored(stats, "cpspent", "total_cp")),
        ("streak", _stored(stats, "streak", "kill_streak")),
        ("depotuses", _stored(stats, "depotuses")),
        ("healthbuys", _stored(stats, "healthbuys")),
        ("healthrefill", _stored(stats, "healthrefill")),
        ("ammobuys", _stored(stats, "ammobuys")),
        ("heavyammobuys", _stored(stats, "heavyammobuys")),
        ("captures", _stored(stats, "captures")),
        ("timecapturing", _stored(stats, "timecapturing")),
        ("tagscollected", _stored(stats, "tagscollected")),
    ]
    rows = [(name, value) for name, value in general if value]
    seen = {name for name, _ in rows}
    for name in sorted(stats):
        if name in seen or name in STAT_NAMES or name not in GENERAL_TOKENS and not career_stat_name(name, extra_markers):
            continue
        if name in GENERAL_TOKENS:
            continue
        value = _stored(stats, name)
        if value:
            rows.append((name, value))
            seen.add(name)
    return rows


def stats_xml(user_id: int, player_name: str, stats: dict[str, int], created: datetime,
              updated: datetime | None = None, extra_markers: set[str] | tuple[str, ...] = ()) -> str:
    """ReadStatsForUser body after the `T:`.

    The v1.40 handler `0xbd0ef0` reads `<StatsItem ID PN CT WT stats_start stats_write last_update DT>`.
    `DT` is `<ArrayOfST><ST N V /></ArrayOfST>`. `N` has to be a token from the career SWF
    (`timeplayed`, `kills`, `kills_ar_pri_gen`, `gt_tdm_kills`, ...). Other names draw
    `?INT?FoxMenuUI.PlayerStats.<name>?`.
    """
    rows = career_rows(stats, extra_markers=extra_markers)
    inner = "<ArrayOfST>" + "".join(
        f'<ST N="{_xml_attr(name)}" V="{_stat_value(value)}" />' for name, value in rows) + "</ArrayOfST>"
    started = _stamp(created)
    written = _stamp(updated or created)
    return (f'<StatsItem ID="{user_id}" PN="{_xml_attr(player_name)}" CT="{started}" WT="{written}" '
            f'stats_start="{started}" stats_write="{written}" last_update="{written}" DT="{_xml_attr(inner)}" />')


@on_item(MessageType.ReadStatsForUser)
async def read_stats(ctx: Context, conn: Connection, message: Message) -> str:
    """Reply parser 0xBF1A70 keeps the text after `T:`. The career page walks that XML at 0xbd0ef0."""
    user_id = _target_id(conn, message)
    account = await ctx.storage.get_account_by_id(user_id)
    profile = await ctx.storage.get_profile(user_id)
    name = profile.player_name if profile is not None and profile.player_name else (
        account.name if account is not None else "")
    created = account.created if account is not None and account.created is not None else utcnow()
    updated = profile.last_seen if profile is not None and profile.last_seen is not None else created
    return f"T:{stats_xml(user_id, name, await ctx.storage.get_stats(user_id), created, updated)}"


@on_shared(MessageType.WriteStats)
async def write_stats(ctx: Context, conn: Connection, message: Message) -> str:
    """PWRankedGameReportReq: newline separated lines of space separated tokens. 'user-stats userid=N kills=N
    assists=N deaths=N ...' lines add to that user's counters; every reported user gets a match."""
    updated = 0
    for line in message.text.splitlines():
        tokens = line.split()
        if not tokens or tokens[0] != "user-stats":
            continue
        pairs = dict(t.split("=", 1) for t in tokens[1:] if "=" in t)
        if not pairs.get("userid", "").isdigit():
            continue
        values = {k: int(v) for k, v in pairs.items()
                  if career_stat_name(k) and v.lstrip("-").isdigit()}
        deltas = {k: v for k, v in values.items() if k not in MAX_STATS}
        deltas.setdefault("matches", 1)
        await ctx.storage.add_stats(int(pairs["userid"]), deltas, {k: v for k, v in values.items() if k in MAX_STATS})
        updated += 1
    conn.log.info(f"stats report for {updated} player(s)")
    return "T" if updated else "F"


@on_item(MessageType.QueryXP)
async def query_xp(ctx: Context, conn: Connection, message: Message) -> str:
    """PWXPQueryReq: request userId; reply T:userId:experience."""
    user_id = _target_id(conn, message)
    profile = await ctx.storage.get_profile(user_id)
    return f"T:{user_id}:{profile.experience}" if profile else "F"


@on_shared(MessageType.AddExperience)
async def add_experience(ctx: Context, conn: Connection, message: Message) -> str:
    """PWAddExperienceReq: userId:amount[:T]; reply T:userId. With the T flag the new total is pushed to the
    player as QueryXP."""
    fields = message.fields
    if len(fields) < 2 or not fields[0].isdigit() or not fields[1].lstrip("-").isdigit():
        return "F"
    user_id = int(fields[0])
    total = await ctx.storage.add_experience(user_id, int(fields[1]))
    if total is None:
        return f"F:{user_id}"
    conn.log.info(f"experience for {user_id} +{fields[1]} = {total}")
    session = ctx.sessions.get(user_id)
    if len(fields) > 2 and fields[2] == "T" and session is not None:
        await session.push("Item", MessageType.QueryXP, f"T:{user_id}:{total}")
    return f"T:{user_id}"


async def _funds(ctx: Context, user_id: int) -> tuple[int, int]:
    funds = await ctx.storage.get_funds(user_id)
    if funds is None:
        # Seeds the row atomically (a concurrent purchase or reward may create it first).
        funds = await ctx.storage.adjust_funds(user_id, 0, 0, (ctx.config.starting_gp, ctx.config.starting_zp))
    return funds


@on_shared(MessageType.GPQuery)
async def query_gp(ctx: Context, conn: Connection, message: Message) -> str:
    """PWGPQueryReq: T:userId:gp."""
    user_id = _user_id(conn, message)
    return f"T:{user_id}:{(await _funds(ctx, user_id))[0]}"


@on_shared(MessageType.ZPQuery)
async def query_zp(ctx: Context, conn: Connection, message: Message) -> str:
    """PWZPQueryReq: T:userId:zp."""
    user_id = _user_id(conn, message)
    return f"T:{user_id}:{(await _funds(ctx, user_id))[1]}"


async def push_funds(ctx: Context, user_id: int) -> None:
    """Pushes the user's current GP and ZP balance to their item connection (after mail debits or credits)."""
    session = ctx.sessions.get(user_id)
    funds = await ctx.storage.get_funds(user_id)
    if session is not None and funds is not None:
        await session.push("Item", MessageType.GPQuery, f"T:{user_id}:{funds[0]}")
        await session.push("Item", MessageType.ZPQuery, f"T:{user_id}:{funds[1]}")


async def change_funds(ctx: Context, user_id: int, gp: int = 0, zp: int = 0) -> tuple[int, int] | None:
    """Adds (or with negative values removes) currency and pushes the new balance to the player.
    None when the balance would go negative."""
    balance = await ctx.storage.adjust_funds(user_id, gp, zp, (ctx.config.starting_gp, ctx.config.starting_zp))
    if balance is None:
        return None
    new_gp, new_zp = balance
    session = ctx.sessions.get(user_id)
    if session is not None:
        if gp:
            await session.push("Item", MessageType.GPQuery, f"T:{user_id}:{new_gp}")
        if zp:
            await session.push("Item", MessageType.ZPQuery, f"T:{user_id}:{new_zp}")
    return new_gp, new_zp


async def _change(ctx: Context, conn: Connection, message: Message, currency: str, sign: int) -> None:
    """GP/ZP add and remove: userId:amount (ZPRemove: userId:itemId:amount). Like PWGPChangeReq there is no reply
    to the sender; the player gets the new balance pushed."""
    fields = message.fields
    amount_field = fields[2] if message.type == MessageType.ZPRemove and len(fields) > 2 else \
        (fields[1] if len(fields) > 1 else "")
    if not fields or not fields[0].isdigit() or not amount_field.isdigit() or int(amount_field) <= 0:
        conn.log.warning(f"bad {currency} change request: {message.text}")
        return
    amount = sign * int(amount_field)
    result = await change_funds(ctx, int(fields[0]), **{currency: amount})
    conn.log.info(f"{currency.upper()} {amount:+} for {fields[0]}: " + (f"{result}" if result else "insufficient"))


@on_shared(MessageType.GPAdd)
async def gp_add(ctx: Context, conn: Connection, message: Message) -> None:
    await _change(ctx, conn, message, "gp", 1)


@on_shared(MessageType.GPRemove)
async def gp_remove(ctx: Context, conn: Connection, message: Message) -> None:
    await _change(ctx, conn, message, "gp", -1)


@on_shared(MessageType.ZPAdd)
async def zp_add(ctx: Context, conn: Connection, message: Message) -> None:
    await _change(ctx, conn, message, "zp", 1)


@on_shared(MessageType.ZPRemove)
async def zp_remove(ctx: Context, conn: Connection, message: Message) -> None:
    await _change(ctx, conn, message, "zp", -1)
