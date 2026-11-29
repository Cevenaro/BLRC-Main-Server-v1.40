"""XP and GP from reported counters. Multipliers are a hypothesis until the natives are decompiled: the
independent factors multiply, then a personal or team percent is (1 + percent/100), added together."""
from __future__ import annotations

from .tables import Tables

RESULT_XP = {
    "win": "ExpTeamWin",
    "lose": "ExpTeamLose",
    "1st": "ExpFirstPlace",
    "2nd": "ExpSecondPlace",
    "3rd": "ExpThirdPlace",
}
RESULT_GP = {
    "win": "GPEarnedGameWin",
    "lose": "GPEarnedGameLose",
    "1st": "GPEarnedWinFirst",
    "2nd": "GPEarnedWinSecond",
    "3rd": "GPEarnedWinThird",
    "other": "GPEarnedGameEnd",
}


def modifier(playlist: float = 1, settings: float = 1, private: float = 1, anticheat: float = 1,
             personal_pct: float = 0, team_pct: float = 0, event: float = 1) -> float:
    return playlist * settings * private * anticheat * (1 + personal_pct / 100 + team_pct / 100) * event


# End-of-match win/loss/placement bonus eligibility (FoxGame.uc AddWinningsToScore / GiveEndGameGPToPlayers):
# In-match XP (TotalExperienceGainedThroughRounds), time GP, and kill GP are ALWAYS paid at 100% for any
# player who spawned in; only the win/lose/1st/2nd/3rd end bonus checks minimum match/play duration.
END_BONUS_SECONDS = 90
MIN_ATTEND_FRACTION = 0.0
FULL_ATTEND_FRACTION = 1.0
MIN_ATTEND_SECONDS = 0


def end_bonus_eligible(elapsed: int, seconds: int) -> bool:
    """True when a table-computed fallback match qualifies for the end-of-match win/lose/placement bonus."""
    elapsed = max(0, int(elapsed))
    seconds = max(0, int(seconds))
    if elapsed <= 0 or seconds <= 0:
        return False
    need = min(elapsed, END_BONUS_SECONDS)
    return seconds >= need or (elapsed < END_BONUS_SECONDS and seconds >= max(1, elapsed - 5))


def xp_for(tables: Tables, mode: str, counters: dict[str, int], result: str, *, elapsed: int,
           current_xp: int, seconds: int | None = None, playlist: float = 1, settings: float = 1,
           private: bool = False, anticheat_off: bool = False, personal_pct: float = 0,
           team_pct: float = 0, event: float = 1) -> tuple[int, dict]:
    scoring = tables.scoring_for(mode)
    parts: dict[str, int] = {}
    for name, count in counters.items():
        if count <= 0:
            continue
        gained = int(scoring.get(f"Exp{name}", 0) * count)
        if gained:
            parts[name] = gained
    played = elapsed if seconds is None else seconds
    result_key = RESULT_XP.get(result, "") if end_bonus_eligible(elapsed, played) else ""
    if result_key and scoring.get(result_key):
        parts[result] = int(scoring[result_key])
    raw = sum(parts.values())
    rules = tables.gp_rules(mode)
    priv = rules.get("PrivateMatchXPMultiplier", 0.1) if private else 1
    cheat = rules.get("AntiCheatDisabledXPMultiplier", 0.25) if anticheat_off else 1
    scaled = raw * modifier(playlist, settings, priv, cheat, personal_pct, team_pct, event)
    capped = min(scaled, max(0, elapsed) * 17)
    cap = tables.experience_cap()
    room = max(0, cap - current_xp) if cap else capped
    paid = int(min(capped, room))
    return paid, {"raw": raw, "parts": parts, "match_cap": int(max(0, elapsed) * 17), "lifetime_room": int(room)}


def gp_for(tables: Tables, mode: str, *, seconds: int, kills: int, result: str, elapsed: int | None = None,
           private: bool = False, anticheat_off: bool = False, personal_pct: float = 0, team_pct: float = 0,
           event: float = 1, playlist: float = 1) -> tuple[int, dict]:
    rules = tables.gp_rules(mode)
    played = min(max(0, seconds), 3600)
    match_len = played if elapsed is None else max(0, int(elapsed))
    time_gp = int(rules.get("GPEarnedPerSecond", 0.15) * played)
    kill_gp = int(min(max(0, kills) * rules.get("GPEarnedPerKill", 2), rules.get("MaxGPKillEarn", 30)))
    end = int(rules.get(RESULT_GP.get(result, ""), 0)) if end_bonus_eligible(match_len, seconds) else 0
    raw = time_gp + kill_gp + end
    priv = rules.get("PrivateMatchGPMultiplier", 0.1) if private else 1
    cheat = rules.get("AntiCheatDisabledGPMultiplier", 0.25) if anticheat_off else 1
    paid = int(raw * modifier(playlist, 1, priv, cheat, personal_pct, team_pct, event))
    return paid, {"time": time_gp, "kills": kill_gp, "result": end}


def attendance_factor(elapsed: int, seconds: int) -> float:
    """In v1.40 BLR, earned combat XP, time GP, and kill GP are never scaled down by attendance."""
    return 1.0 if int(seconds) > 0 and int(elapsed) > 0 else 0.0


def eligible(tables: Tables, elapsed: int, seconds_alive: int) -> bool:
    return int(seconds_alive) > 0 and int(elapsed) > 0
