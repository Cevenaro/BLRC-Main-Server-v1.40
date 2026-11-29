"""Loads the generated catalog (sql/items.sql) and store data (sql/store.sql) into empty storage on startup."""
from __future__ import annotations

import re
from pathlib import Path

from .. import log
from .base import CatalogItem, Storage, StoreItem, StorePrice

SQL_DIR = Path(__file__).resolve().parents[2] / "sql"
logger = log.get("Seed")

_STR = r"'((?:[^'\\]|''|\\.)*)'"
_ITEM = re.compile(rf"INSERT INTO catalog_items \(item_id, name, category\) VALUES \((-?\d+), {_STR}, {_STR}\);")
_STORE = re.compile(r"INSERT INTO store_items \(item_id, activation_type, max_owned, hidden, unlock_level, discount, "
                    rf"tags, rarity\) VALUES \((-?\d+), (\d+), (-?\d+), (\d), (\d+), ([\d.]+), {_STR}, (\d+)\);")
_PRICE = re.compile(r"INSERT INTO store_prices \(item_id, currency, purchase_length, price\) VALUES "
                    r"\((-?\d+), (\d), (\d), (-?\d+)\);")


def _unquote(s: str) -> str:
    return s.replace("''", "'").replace("\\\\", "\\")


def read_catalog(path: Path = SQL_DIR / "items.sql",
                 runtime_path: Path = SQL_DIR / "runtime_items.sql") -> list[CatalogItem]:
    """items.sql (cooked packages and config.bin) merged with runtime_items.sql (dumped from the running client),
    whose display names and Depot category win and which adds the DLC items the cooked files don't list."""
    items: dict[int, CatalogItem] = {}
    for p in (path, runtime_path):
        text = p.read_text(encoding="utf-8") if p.is_file() else ""
        for i, n, c in _ITEM.findall(text):
            item_id = int(i)
            if item_id in items:
                items[item_id].name = _unquote(n)
                if _unquote(c) == "Depot":
                    items[item_id].category = "Depot"
            else:
                items[item_id] = CatalogItem(item_id, _unquote(n), _unquote(c))
    return sorted(items.values(), key=lambda c: c.item_id)


def read_store(path: Path = SQL_DIR / "store.sql") -> tuple[list[StoreItem], list[StorePrice]]:
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    items = [StoreItem(int(i), int(at), int(mo), hd == "1", int(lvl), float(dc), _unquote(tags), int(rar))
             for i, at, mo, hd, lvl, dc, tags, rar in _STORE.findall(text)]
    prices = [StorePrice(int(i), int(c), int(length), int(p)) for i, c, length, p in _PRICE.findall(text)]
    return items, prices


async def seed_if_empty(storage: Storage) -> None:
    if not await storage.list_catalog():
        items = read_catalog()
        if items:
            await storage.replace_catalog(items)
            logger.info(f"seeded catalog with {len(items)} items from items.sql")
    if not await storage.list_store_items() and not await storage.list_store_prices():
        items, prices = read_store()
        if items or prices:
            await storage.replace_store(items, prices)
            logger.info(f"seeded store with {len(items)} items and {len(prices)} prices from store.sql")
