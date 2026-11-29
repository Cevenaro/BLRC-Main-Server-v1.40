"""Hard limits reject a row. Soft flags are recorded. A community node holds a row that raises one."""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Abuse:
    min_humans_official: int = 1
    min_humans_community: int = 2
    kill_per_minute: float = 6
    capture_per_minute: float = 3
    mismatch_xp: int = 25
    mismatch_gp: int = 5
    mismatch_ratio: float = 0.02
    afk_active: float = 0.4
    bot_kill_share: float = 0.6
    bot_kill_factor: float = 0.25
    feed_share: float = 0.5
    feed_kills: int = 8
    daily_xp_full: int = 60_000
    daily_xp_max: int = 150_000
    new_account_days: int = 3
    community_factor: float = 1.0


@dataclass
class Decision:
    xp: int
    gp: int
    flags: list[str] = field(default_factory=list)
    state: str = "paid"  # paid, held, rejected
    reason: str = ""


def _mismatch(game: int | None, computed: int, flat: int, ratio: float) -> bool:
    if game is None:
        return False
    return abs(game - computed) > max(flat, abs(computed) * ratio)


def decide(xp: int, gp: int, *, community: bool, humans: int, elapsed: int, seconds_alive: int,
           active_seconds: int | None, counters: dict[str, int], victims: dict[str, int],
           eligible: bool, mode_counters: set[str], game_xp: int | None = None, game_gp: int | None = None,
           account_age_days: float | None = None, earned_today: int = 0, rules: Abuse | None = None) -> Decision:
    rules = rules or Abuse()
    flags: list[str] = []
    minutes = max(elapsed / 60, 1 / 60)
    kills = int(counters.get("Kill", 0)) + int(counters.get("KillBot", 0))
    if not eligible:
        return Decision(0, 0, ["ineligible"], "rejected", "below the match or play-time minimum")
    if seconds_alive > elapsed + 30:
        return Decision(0, 0, ["time"], "rejected", "seconds alive exceed the match")
    for name, count in counters.items():
        if name not in mode_counters and count:
            return Decision(0, 0, ["unknown"], "rejected", f"{name} is not scored in this mode")
    if kills > rules.kill_per_minute * minutes:
        return Decision(0, 0, ["rate"], "rejected", "kills per minute over the ceiling")
    if int(counters.get("Headshot", 0)) > kills:
        return Decision(0, 0, ["rate"], "rejected", "more headshots than kills")
    captures = sum(int(counters.get(n, 0)) for n in ("PointCapture", "CanisterCapture", "ClearCheckPoint"))
    if captures > rules.capture_per_minute * minutes:
        return Decision(0, 0, ["rate"], "rejected", "objective captures over the ceiling")
    if _mismatch(game_xp, xp, rules.mismatch_xp, rules.mismatch_ratio) or _mismatch(game_gp, gp, rules.mismatch_gp, rules.mismatch_ratio):
        flags.append("mismatch")
    if active_seconds is not None and seconds_alive and active_seconds < rules.afk_active * seconds_alive:
        flags.append("afk")
    bots = int(counters.get("KillBot", 0))
    if kills and bots / max(kills, 1) > rules.bot_kill_share:
        flags.append("bot_farm")
        xp = int(xp * rules.bot_kill_factor)
    if humans < (rules.min_humans_community if community else rules.min_humans_official):
        flags.append("bot_farm")
    top = max(victims.values(), default=0)
    if kills >= rules.feed_kills and top > rules.feed_share * kills:
        flags.append("feeding")
    if account_age_days is not None and account_age_days < rules.new_account_days:
        flags.append("new_account")
    if earned_today >= rules.daily_xp_max:
        xp = 0
        flags.append("daily")
    elif earned_today >= rules.daily_xp_full:
        xp = int(xp * 0.5)
        flags.append("daily")
    if community:
        xp = int(xp * rules.community_factor)
        gp = int(gp * rules.community_factor)
    state = "paid"
    if community and flags:
        state = "held"
        return Decision(0, 0, flags, state, "held for review")
    return Decision(xp, gp, flags, state, "")
