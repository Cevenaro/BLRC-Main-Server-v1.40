"""Scoring, GP, playlist and rank tables. Loaded from config.bin when it is present, else the ini snapshot."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

_HERE = Path(__file__).resolve().parent
SNAPSHOT = _HERE / "snapshot.json"

MODES = ("DM", "TDM", "CTDM", "CP", "EOTS", "CTF", "TKOTH", "KC", "PL")


def _parse_ini(text: str) -> dict[str, dict[str, str]]:
    sections: dict[str, dict[str, str]] = {}
    current: dict[str, str] | None = None
    for raw in text.splitlines():
        line = raw.split(";", 1)[0].strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = sections.setdefault(line[1:-1], {})
            continue
        if current is None or "=" not in line:
            continue
        key, value = line.split("=", 1)
        current[key.strip()] = value.strip()
    return sections


def _num(value: str, default: float = 0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


class Tables:
    def __init__(self, scoring: dict[str, dict[str, str]], game: dict[str, dict[str, str]],
                 playlists: list[dict], ranks: list[int], source: str, digest: str):
        self.scoring = scoring
        self.game = game
        self.playlists = playlists
        self.ranks = ranks
        self.source = source
        self.digest = digest

    def scoring_for(self, mode: str) -> dict[str, float]:
        """Base FoxScoringInfo merged with the mode override. A typo key does not replace the base key."""
        base = {k: _num(v) for k, v in self.scoring.get("FoxGame.FoxScoringInfo", {}).items()}
        over = self.scoring.get(f"FoxGame.FoxScoringInfo{mode}", {})
        for key, value in over.items():
            if key.endswith("F") and key[:-1] in base and key[:-1] not in over:
                continue
            base[key] = _num(value)
        return base

    def xp_value(self, mode: str, counter: str) -> float:
        return self.scoring_for(mode).get(f"Exp{counter}", 0)

    def gp_rules(self, mode: str) -> dict[str, float]:
        rules = {k: _num(v) for k, v in self.game.get("FoxGame.FoxGame", {}).items() if k.startswith("GP") or k.startswith("Private") or k.startswith("AntiCheat")}
        rules.update({k: _num(v) for k, v in self.game.get(f"FoxGame.FoxGameMP_{mode}", {}).items()})
        return rules

    def eligibility(self) -> dict[str, float]:
        from .calc import END_BONUS_SECONDS, FULL_ATTEND_FRACTION, MIN_ATTEND_FRACTION
        return {
            "min_seconds": END_BONUS_SECONDS,
            "min_fraction": MIN_ATTEND_FRACTION,
            "full_fraction": FULL_ATTEND_FRACTION,
        }

    def experience_cap(self) -> int:
        return max(self.ranks) if self.ranks else 0

    def playlist_multipliers(self, name: str, level: int) -> tuple[float, float]:
        xp = gp = 1.0
        for row in self.playlists:
            if row.get("name") != name and name:
                continue
            if row.get("name") != name:
                continue
            max_level = row.get("max_level")
            min_level = row.get("min_level")
            if max_level is not None and level > max_level:
                continue
            if min_level is not None and level < min_level:
                continue
            xp = float(row.get("xp", 1))
            gp = float(row.get("gp", 1))
        return xp, gp


def _from_sections(scoring_text: str, game_text: str, playlist_text: str, unlocks_text: str, source: str, digest: str) -> Tables:
    scoring = _parse_ini(scoring_text)
    game = _parse_ini(game_text)
    ranks = []
    for key, value in _parse_ini(unlocks_text).get("FoxGame.FoxUnlockInfo", {}).items():
        if key != "RankData" and not key.startswith("RankData"):
            continue
        # one RankData line is stored as the last write if keys collide; parse the raw lines instead
    for line in unlocks_text.splitlines():
        body = line.split(";", 1)[0].strip()
        if not body or "RankScore=" not in body or "RankData" not in body:
            continue
        body = body.lstrip("#").strip()
        score = body.split("RankScore=", 1)[1].split(",", 1)[0].strip()
        ranks.append(int(float(score)))
    playlists = []
    current: dict | None = None
    for line in playlist_text.splitlines():
        body = line.split(";", 1)[0].strip()
        if body.startswith("[") and body.endswith("]"):
            if current:
                playlists.append(current)
            current = {"name": body[1:-1].split()[0]}
            continue
        if current is None or "=" not in body or body.startswith("#"):
            continue
        key, value = body.split("=", 1)
        key, value = key.strip(), value.strip()
        if key == "XPMultiplier":
            current["xp"] = float(value)
        elif key == "GPMultiplier":
            current["gp"] = float(value)
        elif key == "MaxLevel":
            current["max_level"] = int(float(value))
        elif key == "MinLevel":
            current["min_level"] = int(float(value))
        elif key in ("FriendlyName", "Name"):
            current["name"] = value
    if current:
        playlists.append(current)
    return Tables(scoring, game, playlists, ranks, source, digest)


def from_ini_dir(path: Path) -> Tables:
    scoring = (path / "FoxScoring.ini").read_text(encoding="utf-8")
    game = (path / "FoxGame.ini").read_text(encoding="utf-8")
    playlists = (path / "FoxPlaylists.ini").read_text(encoding="utf-8")
    unlocks = (path / "FoxUnlocks.ini").read_text(encoding="utf-8")
    digest = hashlib.sha256((scoring + game + playlists + unlocks).encode("utf-8")).hexdigest()
    return _from_sections(scoring, game, playlists, unlocks, str(path), digest)


_CACHE: Tables | None = None


def load(config_bin: Path | None = None) -> Tables:
    """Loads the v1.40 scoring, GP, playlist, and rank tables from the bundled snapshot."""
    global _CACHE
    if config_bin is None and _CACHE is not None:
        return _CACHE
    if config_bin is not None and config_bin.is_dir():
        return from_ini_dir(config_bin)
    if not SNAPSHOT.is_file():
        raise ValueError("scoring tables snapshot.json is missing")
    raw = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    built = Tables(raw["scoring"], raw["game"], raw["playlists"], raw["ranks"], raw["source"], raw["digest"])
    _CACHE = built
    return built
