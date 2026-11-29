from __future__ import annotations

from ..config import Config
from .base import Account, CatalogItem, InventoryItem, Profile, Storage


def create(config: Config) -> Storage:
    db = config.database
    if db.backend == "mysql":
        from .mysql_store import MySqlStorage
        return MySqlStorage(db)
    if db.backend == "json":
        from .json_store import JsonStorage
        return JsonStorage(config.resolve(db.json_path))
    raise ValueError(f"unknown database backend '{db.backend}'")


__all__ = ["Account", "CatalogItem", "InventoryItem", "Profile", "Storage", "create"]
