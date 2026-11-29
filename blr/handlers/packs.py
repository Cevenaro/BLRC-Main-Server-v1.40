"""What a Mini Mart pack or lockbox grants when it is activated.

Prize lists come from the client text (FoxUnlocks.ini PackUnlocks + Unlocks.int [PackDesc]) matched to catalog
names. A line that only names datanodes has no item in the catalog (those are gem slots, not unlock rows), so it
pays GP instead. Lockboxes have no description; they pay a fixed GP amount. Confirmed against the text files,
not in-game.
"""
from __future__ import annotations

import random
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from ..storage.base import CatalogItem

ROOT = Path(__file__).resolve().parents[2]
UNLOCKS_INI = ROOT / "data" / "FoxUnlocks.ini"
UNLOCKS_INT = ROOT / "data" / "Unlocks.int"

# EPurchaseLength index for a day count. Missing means permanent.
_LENGTH = {1: 0, 3: 1, 7: 2, 30: 3, 90: 4}
_SUFFIXES = (
    ("body camo", "BodyCamo"),
    ("weapon camo", "WeaponCamo"),
    ("weapon tag", "Hangers"),
    ("tactical gear", "Tactical"),
    ("emote", "Taunt"),
    ("premade", "PrimaryPreset"),
    ("receiver", "Receiver"),
    ("ammo", "Magazine"),
)
# No cooked lockbox table. Opening one pays this much GP.
LOCKBOX_GP = {1500: 1000, 1799: 10000}
ULTIMATE_XP = 100_000


@dataclass(frozen=True)
class Prize:
    item_id: int = 0
    length: int = 5  # EPurchaseLength, 5 = permanent
    gp: int = 0


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def _days(text: str) -> int | None:
    match = re.search(r"(\d+)\s*-?\s*day", text, re.I)
    return int(match.group(1)) if match else None


def _length(days: int | None, permanent: bool) -> int:
    if permanent or days is None:
        return 5
    return _LENGTH.get(days, 5)


def _fragments(description: str) -> tuple[str, list[str]]:
    """The lead sentence, then each listed prize."""
    if "<br>*" in description:
        head, *rest = re.split(r"<br>\s*\*\s*", description)
        return head, [part.strip() for part in rest if part.strip()]
    if "<br>" in description:
        head, *rest = re.split(r"<br>\s*", description)
        return head, [part.strip() for part in rest if part.strip()]
    if ":" in description:
        head, body = description.split(":", 1)
        parts = re.split(r",\s*|\s+or\s+", body)
        return head, [part.strip(" .") for part in parts if part.strip(" .")]
    return description, []


def _datanode_gp(text: str) -> int | None:
    low = text.lower()
    if "datanode" not in low:
        return None
    if "rare" in low:
        return 4000
    if "uncommon" in low:
        return 1500
    return 500


def _match(fragment: str, by_name: dict[str, list[CatalogItem]]) -> tuple[CatalogItem | None, int]:
    text = re.sub(r"^\d+\s+", "", fragment.strip(" ."))
    permanent = text.lower().startswith("permanent")
    text = re.sub(r"(?i)^permanent\s+", "", text)
    own_days = None
    lead = re.match(r"(?i)^(\d+)\s*-?\s*day\s+(.*)$", text)
    if lead:
        own_days = int(lead.group(1))
        text = lead.group(2)
    hint = None
    stem = text
    for suffix, category in _SUFFIXES:
        if _norm(stem).endswith(suffix):
            hint = category
            stem = stem[:len(stem) - len(suffix)].strip(" -")
            break
    for candidate in (text, stem):
        found = by_name.get(_norm(candidate), [])
        if hint:
            typed = [item for item in found if item.category == hint]
            if typed:
                found = typed
        if found:
            found = [item for item in found if item.category != "Pack"] or found
            return min(found, key=lambda item: item.item_id), _length(own_days, permanent and own_days is None)
    return None, 5


def _text(path: Path) -> str:
    raw = path.read_bytes()
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        return raw.decode("utf-16")
    return raw.decode("utf-8", errors="replace")


@lru_cache(maxsize=1)
def _sources() -> tuple[dict[int, str], dict[str, str]]:
    names: dict[int, str] = {}
    if UNLOCKS_INI.is_file():
        for line in _text(UNLOCKS_INI).splitlines():
            if not line.startswith("PackUnlocks="):
                continue
            unlock = re.search(r"UnlockID=(\d+)", line)
            name = re.search(r'NameID="([^"]+)"', line)
            if unlock and name:
                names[int(unlock.group(1))] = name.group(1)
    descriptions: dict[str, str] = {}
    if UNLOCKS_INT.is_file():
        inside = False
        for line in _text(UNLOCKS_INT).splitlines():
            if line.startswith("["):
                inside = line.strip() == "[PackDesc]"
                continue
            if inside and "=" in line:
                key, value = line.split("=", 1)
                descriptions[key] = value
    return names, descriptions


def prizes_for(item_id: int, catalog: list[CatalogItem]) -> list[Prize]:
    """Equal-weight outcomes for one activation. Empty when this box has nothing we can grant."""
    if item_id in LOCKBOX_GP:
        return [Prize(gp=LOCKBOX_GP[item_id])]
    names, descriptions = _sources()
    description = descriptions.get(names.get(item_id, ""))
    if not description:
        return []
    preamble, fragments = _fragments(description)
    default_days = _days(preamble)
    by_name: dict[str, list[CatalogItem]] = {}
    for item in catalog:
        by_name.setdefault(_norm(item.name), []).append(item)
    prizes: list[Prize] = []
    for fragment in fragments:
        item, length = _match(fragment, by_name)
        if item is not None:
            if default_days is not None and length == 5 and not fragment.lower().startswith("permanent"):
                length = _length(default_days, False)
            prizes.append(Prize(item_id=item.item_id, length=length))
            continue
        gp = _datanode_gp(fragment)
        if gp:
            prizes.append(Prize(gp=gp))
    if not prizes and "datanode" in description.lower():
        prizes.append(Prize(gp=_datanode_gp(description) or 500))
    return prizes


def roll(item_id: int, catalog: list[CatalogItem]) -> Prize | None:
    choices = prizes_for(item_id, catalog)
    return random.choice(choices) if choices else None


def token_amount(name: str, category: str) -> int | None:
    """GP or XP credited when a token is activated. Premium-match and raffle tickets are not tokens of those two."""
    if category not in ("GPTokens", "XPTokens"):
        return None
    if category == "XPTokens" and "ultimate" in name.lower():
        return ULTIMATE_XP
    match = re.search(r"(\d[\d,]*)", name)
    return int(match.group(1).replace(",", "")) if match else None
