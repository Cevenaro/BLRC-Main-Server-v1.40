"""Match results reported by nodes: validated, stored once and paid out as career stats, XP and GP.

The node reports raw numbers only; every reward is computed here. The report is applied by
`Storage.apply_match` as one transaction, keyed by (node, match_uid), so a replayed report pays nothing twice.

Trust model: a node is trusted to run the game and to say who played; it is not trusted with unbounded rewards. A
report is checked against the participation this Main Server recorded for exactly that match (node, server instance,
epoch), so only users who were admitted to that match can be paid, whatever the live state is when a late or replayed
report arrives. A node that lies about who played inside those limits cannot be detected from here."""
from __future__ import annotations

import re
import collections
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum

from .. import log
from ..config import RewardEvent, RewardsConfig
from ..handlers.base import Context
from ..handlers.player import career_stat_name
from ..protocol import MessageType
from ..storage.base import MatchPlayer, MatchResult
from .registry import LiveServer

logger = log.get("Rewards")

# Career-page gametype prefixes (SWF needles gt_tdm_, gt_kc_, ...).
_MODE_STAT = {
    "TDM": "tdm", "KC": "kc", "CTF": "ctf", "DOM": "cp", "CP": "cp",
    "KOTH": "tkoth", "TKOTH": "tkoth", "SND": "snd", "DM": "dm", "LMS": "lms",
    "OS": "os", "LTS": "lts", "PL": "pl", "EOTS": "nw", "NW": "nw",
}


def _fold_mode_stats(mode: str, bucket: dict[str, int]) -> None:
    """Copies this match's totals onto gt_<mode>_* so the career gametype block can fill in."""
    tag = _MODE_STAT.get((mode or "").upper())
    if not tag:
        return
    prefix = f"gt_{tag}_"
    for source, dest in (("kills", "kills"), ("deaths", "deaths"), ("assists", "assists"),
                         ("suicides", "suicides"), ("wins", "wins"), ("losses", "losses"),
                         ("matches", "matches"), ("headshots", "headshots"),
                         ("playtime", "timeplayed"), ("score", "earnedcp"),
                         ("fired", "roundsfired"), ("hits", "roundshit")):
        value = int(bucket.get(source, 0) or 0)
        if value:
            bucket[prefix + dest] = value

# Sanity limits for numbers a node reports (a glitching game server must not mint millions of XP).
MAX_STAT = 1000          # kills / deaths / assists in one match
MAX_SCORE = 10_000_000
SECONDS_SLACK = 30       # a player cannot have been in the match longer than the match lasted, plus this
COMMUNITY_MIN_HUMANS = 2
COMMUNITY_PLAYER_PER_HOUR = 6
COMMUNITY_NODE_PER_DAY = 48
_player_hours: dict[int, collections.deque] = {}
_node_days: dict[int, collections.deque] = {}
# A personal boost and a team boost add, then every active event multiplies. The product cannot exceed this.
MAX_MULTIPLIER = 4.0
_PERCENT = re.compile(r"^\s*(\d+)%")


class Status(str, Enum):
    RECORDED = "recorded"    # paid now
    DUPLICATE = "duplicate"  # this match_uid was paid before
    REJECTED = "rejected"    # not paid and never will be (invalid or unverifiable); the node may drop it


@dataclass
class ReportResult:
    status: Status
    reason: str = ""
    match: MatchResult | None = None


def _time(value: float | None) -> datetime:
    when = datetime.fromtimestamp(value, timezone.utc) if value else datetime.now(timezone.utc)
    return when.replace(tzinfo=None, microsecond=0)


def _clamp(value, high: int) -> int:
    try:
        return max(0, min(int(value), high))
    except (TypeError, ValueError):
        return 0


def payout(rules: RewardsConfig | None, p: MatchPlayer, mode: str = "TDM", elapsed: int | None = None,
           result: str = "", counters: dict | None = None) -> tuple[int, int]:
    """Unboosted XP and GP from the v1.40 tables (fallback when FoxPRI values are absent).
    In-match XP, time GP, and kill GP pay in full; only the end-of-match win/lose/placement bonus
    checks end_bonus_eligible(elapsed, p.seconds)."""
    from ..rewards.calc import gp_for, xp_for
    from ..rewards.tables import load
    tables = load()
    match_len = int(p.seconds if elapsed is None else max(elapsed, p.seconds))
    counted = counters or {"Kill": p.kills, "Assist": p.assists}
    xp, _ = xp_for(tables, mode, counted, result, elapsed=max(match_len, 1), seconds=p.seconds, current_xp=0)
    gp, _ = gp_for(tables, mode, seconds=p.seconds, kills=int(counted.get("Kill", p.kills)),
                   result=result, elapsed=max(match_len, 1))
    return xp, gp


def _percent_of(name: str) -> tuple[int, bool] | None:
    """('100% XP' -> 100, personal), ('50% Team XP' -> 50, team). None when the name has no leading percent."""
    match = _PERCENT.match(name)
    if not match:
        return None
    return int(match.group(1)), "team" in name.lower()


def _scale(amount: int, personal: int, team: int, event: int) -> int:
    if amount <= 0:
        return 0
    factor = (1 + (personal + team) / 100) * (1 + event / 100)
    return int(amount * min(factor, MAX_MULTIPLIER))


def _event_percents(rules: RewardsConfig, when: datetime) -> tuple[int, int]:
    xp = gp = 0
    for event in rules.events:
        if isinstance(event, RewardEvent) and event.start <= when <= event.end:
            xp += event.xp_percent
            gp += event.gp_percent
    return xp, gp


async def _owned_boosts(ctx: Context, user_ids: list[int], when: datetime) -> dict[int, tuple[int, int, int, int]]:
    """user -> (personal XP%, personal GP%, team XP%, team GP%). Best owned percent of each kind.
    A row counts only when it is activated, not removed, and not past expires."""
    catalog = {c.item_id: c for c in await ctx.storage.list_catalog()}
    found: dict[int, tuple[int, int, int, int]] = {}
    for user_id in user_ids:
        personal_xp = personal_gp = team_xp = team_gp = 0
        for item in await ctx.storage.list_inventory(user_id):
            if item.removed or not item.activated or item.expires <= when:
                continue
            entry = catalog.get(item.item_id)
            if entry is None or entry.category not in ("XPBoost", "GPBoost"):
                continue
            parsed = _percent_of(entry.name)
            if parsed is None:
                continue
            percent, team = parsed
            if entry.category == "XPBoost":
                if team:
                    team_xp = max(team_xp, percent)
                else:
                    personal_xp = max(personal_xp, percent)
            elif team:
                team_gp = max(team_gp, percent)
            else:
                personal_gp = max(personal_gp, percent)
        found[user_id] = (personal_xp, personal_gp, team_xp, team_gp)
    return found


def _apply_bonuses(rules: RewardsConfig, players: list[MatchPlayer],
                   owned: dict[int, tuple[int, int, int, int]], when: datetime,
                   in_game_totals: dict[int, tuple[int, int]] | None = None) -> None:
    team_xp: dict[int, int] = {}
    team_gp: dict[int, int] = {}
    for player in players:
        _, _, tx, tg = owned.get(player.user_id, (0, 0, 0, 0))
        if player.team >= 0:
            team_xp[player.team] = max(team_xp.get(player.team, 0), tx)
            team_gp[player.team] = max(team_gp.get(player.team, 0), tg)
    event_xp, event_gp = _event_percents(rules, when)
    for player in players:
        px, pg, _, _ = owned.get(player.user_id, (0, 0, 0, 0))
        tx = team_xp.get(player.team, 0) if player.team >= 0 else 0
        tg = team_gp.get(player.team, 0) if player.team >= 0 else 0
        base_xp, base_gp = player.xp, player.gp
        pri_xp, pri_gp = (in_game_totals or {}).get(player.user_id, (base_xp, base_gp))
        # Reconcile FoxPRI's in-game boost (BonusExperience / BonusGP shown on AAR) with SQL boosts without double-counting:
        boosted_xp = max(pri_xp, _scale(base_xp, px, tx, 0))
        boosted_gp = max(pri_gp, _scale(base_gp, pg, tg, 0))
        if event_xp > 0 and boosted_xp > 0:
            boosted_xp = min(int(boosted_xp * (1 + event_xp / 100)), int(base_xp * MAX_MULTIPLIER))
        if event_gp > 0 and boosted_gp > 0:
            boosted_gp = min(int(boosted_gp * (1 + event_gp / 100)), int(base_gp * MAX_MULTIPLIER))
        player.xp = boosted_xp
        player.gp = boosted_gp


def _recent(bucket: dict[int, collections.deque], key: int, window: float) -> collections.deque:
    recent = bucket.setdefault(key, collections.deque())
    now = time.time()
    while recent and now - recent[0] > window:
        recent.popleft()
    return recent


def _player_hourly_full(user_id: int) -> bool:
    return len(_recent(_player_hours, user_id, 3600)) >= COMMUNITY_PLAYER_PER_HOUR


def _node_daily_full(node_id: int) -> bool:
    return len(_recent(_node_days, node_id, 86400)) >= COMMUNITY_NODE_PER_DAY


def _note_community_pay(node_id: int, players: list[MatchPlayer]) -> None:
    now = time.time()
    _recent(_node_days, node_id, 86400).append(now)
    for player in players:
        _recent(_player_hours, player.user_id, 3600).append(now)


def _reject(node_id: int, reason: str) -> ReportResult:
    logger.warning(f"match report from node {node_id} rejected: {reason}")
    return ReportResult(Status.REJECTED, reason)


async def record_match(ctx: Context, node_id: int, server: LiveServer | None, report: dict) -> ReportResult:
    """report: the node's match_end message (match_uid, instance, epoch, name, map, mode, started, ended, winner,
    players[]). `server` is only used for the name and id when the node still lists the server."""
    rules = ctx.config.rewards
    match_uid = str(report.get("match_uid", ""))[:64]
    if not match_uid:
        return _reject(node_id, "no match_uid (the report could not be deduplicated)")
    instance = str(report.get("instance", ""))[:40]
    try:
        epoch = int(report.get("epoch", -1))
    except (TypeError, ValueError):
        epoch = -1
    if not instance or epoch < 0:
        return _reject(node_id, f"{match_uid}: no server instance / match epoch; update blr-node")
    try:
        started, ended = float(report.get("started") or 0), float(report.get("ended") or 0)
    except (TypeError, ValueError):
        started = ended = 0
    if started <= 0 or ended <= started:
        return _reject(node_id, f"{match_uid}: missing or inconsistent timestamps")
    duration = int(ended - started)
    if duration > rules.max_match_seconds:
        return _reject(node_id, f"{match_uid}: claims a {duration}s match (limit {rules.max_match_seconds}s)")
    reported_elapsed = _clamp(report.get("elapsed", 0), rules.max_match_seconds)
    match_elapsed = reported_elapsed if reported_elapsed > 0 else duration

    from ..rewards.tables import load as load_tables
    exp_cap = load_tables().experience_cap()

    winner = int(report.get("winner", -1))
    server_name = server.row.name if server else str(report.get("name", ""))[:64]
    match = MatchResult(match_id=0, server_id=server.row.server_id if server else 0, node_id=node_id,
                        server_name=server_name, map=str(report.get("map", ""))[:64],
                        game_mode=str(report.get("mode", ""))[:32], started=_time(started), ended=_time(ended),
                        winner=winner, match_uid=match_uid)
    participants = await ctx.storage.list_participants(node_id, instance, epoch)
    seen: set[int] = set()
    ffa_winner_taken = False
    in_game_totals: dict[int, tuple[int, int]] = {}
    suicides_by_user: dict[int, int] = {}
    extra_career: dict[int, dict[str, int]] = {}
    for raw in report.get("players", [])[:256]:
        try:
            user_id = int(raw.get("user_id", 0))
        except (TypeError, ValueError):
            continue
        if user_id <= 0 or user_id in seen:
            continue
        seen.add(user_id)
        if user_id not in participants:   # also when nobody is recorded: no evidence, no reward
            logger.warning(f"match on {server_name}: user {user_id} was not admitted to this match, ignored")
            continue
        if await ctx.storage.get_account_by_id(user_id) is None:
            logger.warning(f"match on {server_name}: no account {user_id}, ignored")
            continue
        team = int(raw.get("team", -1))
        placement = str(raw.get("placement") or "")
        if winner >= 0:
            won = team == winner        # derived from the team result, not taken from the node
        else:
            won = (bool(raw.get("won")) or placement == "1st") and not ffa_winner_taken
            ffa_winner_taken = ffa_winner_taken or won
        max_secs = min(max(duration, match_elapsed) + SECONDS_SLACK, rules.max_match_seconds)
        seconds = _clamp(raw.get("seconds", 0), max_secs)
        p = MatchPlayer(user_id=user_id, name=str(raw.get("name", ""))[:64], team=team,
                        kills=_clamp(raw.get("kills", 0), MAX_STAT), deaths=_clamp(raw.get("deaths", 0), MAX_STAT),
                        assists=_clamp(raw.get("assists", 0), MAX_STAT), score=_clamp(raw.get("score", 0), MAX_SCORE),
                        seconds=seconds, won=won)
        suicides_by_user[user_id] = _clamp(raw.get("suicides", 0), MAX_STAT)
        extra: dict[str, int] = {}
        for source, dest in (("headshots", "headshots"), ("fired", "fired"), ("roundsfired", "fired"),
                             ("hits", "hits"), ("roundshit", "hits")):
            amount = _clamp(raw.get(source, 0), MAX_STAT)
            if amount:
                extra[dest] = amount
        career = raw.get("career") if isinstance(raw.get("career"), dict) else {}
        for key, val in career.items():
            name = str(key)
            if career_stat_name(name):
                extra[name] = _clamp(val, MAX_STAT)
        if extra:
            extra_career[user_id] = extra
        mode = str(report.get("mode") or "TDM")
        result = ""
        if winner >= 0:
            result = "win" if won else "lose"
        elif placement in ("1st", "2nd", "3rd", "other"):
            result = placement
        elif mode == "DM" and won:
            result = "1st"
        counted = raw.get("counters") if isinstance(raw.get("counters"), dict) else None
        fb_xp, fb_gp = payout(rules, p, mode, match_elapsed, result, counted)

        round_xp = _clamp(raw.get("round_xp", 0), MAX_SCORE)
        end_xp = _clamp(raw.get("end_xp", 0), 5_000)
        pri_bonus_xp = _clamp(raw.get("bonus_xp", 0), MAX_SCORE)
        game_gp = _clamp(raw.get("game_gp", 0), 10_000)
        pri_bonus_gp = _clamp(raw.get("bonus_gp", 0), 10_000)

        # FoxGame.GetXPCapForMode() = ElapsedTime * 17 (FoxGame.uc:2789).
        xp_cap = max(match_elapsed, p.seconds, 60) * 17
        gp_cap = int(0.25 * min(max(match_elapsed, p.seconds, 1), 3600)) + 30 + 100

        if round_xp > 0 or end_xp > 0:
            p.xp = min(round_xp + end_xp, xp_cap)
            pri_total_xp = min(round_xp + end_xp + pri_bonus_xp, int(xp_cap * MAX_MULTIPLIER))
            if p.score < round_xp:
                p.score = round_xp
        else:
            p.xp = pri_total_xp = fb_xp

        if game_gp > 0:
            p.gp = min(game_gp, gp_cap)
            pri_total_gp = min(game_gp + pri_bonus_gp, int(gp_cap * MAX_MULTIPLIER))
        elif "round_xp" in raw:
            # Player left mid-match before GiveEndGameGPToPlayers() ran: pay time + kill GP without win/loss bonus.
            _, early_gp = payout(rules, p, mode, match_elapsed, "", counted)
            p.gp = pri_total_gp = early_gp
        else:
            p.gp = pri_total_gp = fb_gp

        in_game_totals[user_id] = (pri_total_xp, pri_total_gp)
        match.players.append(p)
    if not match.players:
        return _reject(node_id, f"{match_uid}: none of its {len(seen)} player(s) took part in this match "
                                f"({len(participants)} recorded)")
    node = await ctx.storage.get_node(node_id)
    if node is not None and node.tier != "official":
        if len(match.players) < COMMUNITY_MIN_HUMANS:
            return _reject(node_id, f"{match_uid}: a community match needs {COMMUNITY_MIN_HUMANS} players")
        if _node_daily_full(node_id):
            return _reject(node_id, f"{match_uid}: this node has reached its daily community cap")
        match.players = [p for p in match.players if not _player_hourly_full(p.user_id)]
        if not match.players:
            return _reject(node_id, f"{match_uid}: every player has reached the hourly community cap")
        if node.hold_rewards:
            for p in match.players:
                p.xp = p.gp = 0
                in_game_totals[p.user_id] = (0, 0)
        _note_community_pay(node_id, match.players)
    owned = await _owned_boosts(ctx, [p.user_id for p in match.players], match.ended)
    _apply_bonuses(rules, match.players, owned, match.ended, in_game_totals)

    if exp_cap > 0:
        for p in match.players:
            if p.xp > 0:
                prof = await ctx.storage.get_profile(p.user_id)
                if prof is not None:
                    p.xp = max(0, min(p.xp, exp_cap - prof.experience))

    stats = {p.user_id: {"kills": p.kills, "deaths": p.deaths, "assists": p.assists,
                         "suicides": suicides_by_user.get(p.user_id, 0), "score": p.score,
                         "playtime": p.seconds, "matches": 1, "wins": int(p.won),
                         "losses": int(not p.won and (winner >= 0 or match.game_mode in ("DM", "LMS") and len(match.players) > 1))}
             for p in match.players}
    for user_id, bucket in stats.items():
        bucket.update(extra_career.get(user_id, {}))
        _fold_mode_stats(match.game_mode, bucket)
    cfg = ctx.config
    match.match_id = await ctx.storage.apply_match(match, stats, (cfg.starting_gp, cfg.starting_zp))
    if not match.match_id:
        logger.info(f"match {match.match_uid} from node {node_id} was already recorded")
        return ReportResult(Status.DUPLICATE, "already recorded")

    for p in match.players:
        session = ctx.sessions.get(p.user_id)
        if session is None:
            continue
        if p.xp:
            profile = await ctx.storage.get_profile(p.user_id)
            if profile is not None:
                await session.push("Item", MessageType.QueryXP, f"T:{p.user_id}:{profile.experience}")
        if p.gp:
            funds = await ctx.storage.get_funds(p.user_id)
            if funds is not None:
                await session.push("Item", MessageType.GPQuery, f"T:{p.user_id}:{funds[0]}")
                await session.push("Item", MessageType.QueryAllFunds, f"T:{p.user_id}:{funds[1]}:{funds[0]}")
    paid_summary = ", ".join(f"{p.name}(+{p.xp}XP/+ {p.gp}GP)".replace("+ ", "+") for p in match.players)
    logger.info(f"match {match.match_id} on {server_name}: {match.map} {match.game_mode}, "
                f"{len(match.players)} player(s), winner {winner} [{paid_summary}]")
    return ReportResult(Status.RECORDED, match=match)
