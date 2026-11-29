"""Inventory and store (item server).

The client reads these XML documents with a TinyXML-style reader that only checks attribute names
(inventory 0xCFBFFF: root IC, then each child's UID/ID/GID/USE/PD/XD/AC/AID/PT/SID/PTD/ATD;
store 0xCFACC0: root RT, then child elements named "SI" with IG/QL/ID/POD/LD/XD/prices/AT/MO/HD/DC).
The armory part lists come from the store; inventory items link to store items through SID == IG.
Dates are read as six integers after replacing '-' and 'T' with ':' (0xCED1D0).
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from xml.sax.saxutils import quoteattr

from ..net.tcp import Connection
from ..protocol import Message, MessageType, compress
from ..storage.base import CatalogItem, InventoryItem, Outcome, StoreItem, Transaction, utcnow
from .base import Context
from .game import _user_id, on_item
from .packs import Prize, roll, token_amount

STORE_NAMESPACE = uuid.UUID("6f1c5d2e-3b7a-4c1e-9a55-b1a140000001")
INSTANCE_NAMESPACE = uuid.UUID("6f1c5d2e-3b7a-4c1e-9a55-b1a140000000")
EMPTY_GUID = "00000000-0000-0000-0000-000000000000"
PERMANENT = 5  # EPurchaseLength.EPL_Perm
START = datetime(2013, 12, 20)
NEVER = START + timedelta(days=365 * 50)

# EPurchaseLength index -> rental days (None = permanent).
DAYS = (1, 3, 7, 30, 90, None)
# Purchase dialog quantities (FoxGame.int PurchaseAmountLabels). The listed price is for one unit.
PURCHASE_COUNTS = (1, 5, 10, 25, 50)
# Prices for items without store_prices rows: EPurchaseLength index -> (GP, ZP).
DEFAULT_PRICES = ((50, 5), (120, 12), (250, 25), (600, 60), (1200, 120), (3000, 300))
# Store price attributes per EPurchaseLength, GP then ZP (PWAPICommon StoreItem).
PRICE_ATTRS = (("OGP", "TGP", "SGP", "TTGP", "DGP", "PMP"), ("OZP", "TZP", "SZP", "TTZP", "NZP", "PZP"))
NOT_SOLD = -1
# Unlock 70 is the extra loadout slot. Two slots are free. The next three copies are Loadout 3, 4 and 5.
# The GP for each copy is store_prices currency 0, lengths 0, 1 and 2. Those lengths are not offered as rentals.
# EAT_None (5), not a rental: a rental allows only one active copy, and the client then refuses the next buy.
LOADOUT_ITEM = 70
LOADOUT_OWN_MAX = 3
LOADOUT_GP = (12500, 25000, 50000)
LOADOUT_ACTIVATION = 5


class PurchaseResult:
    """EPurchaseResult."""
    Success, InsufficientFunds, InvalidItem, InvalidLength, MaxOwned, InventoryCapped, NeedsItem, \
        NoLongerAvailable, QuantityNotAvailable, UnknownError = range(10)

# Never given to a new account. Mini Mart categories are sold (see MART_CATEGORIES) but not granted.
EXCLUDED_CATEGORIES = {
    "Pack", "Key", "Lockbox", "Comic", "Postage", "Empty", "AI", "Pawn_BL2", "Claw",
    "XPBoost", "GPBoost", "CPBoost", "ConsumableBoost", "XPTokens", "GPTokens", "PMTokens", "TKTokens",
    "DialogPackPlayer", "DialogPackAnnouncer", "DefaultWeaponPresets",
}
# Chance tab is UT_Pack. Boosts tab is UT_XPBoost / UT_CPBoost / UT_GPBoost. Misc is tokens, keys,
# lockboxes, postage and the clan token. Dialog packs stay on the profile screen, not here.
MART_CATEGORIES = {
    "Pack", "Key", "Lockbox", "Postage",
    "XPBoost", "GPBoost", "CPBoost", "ConsumableBoost",
    "XPTokens", "GPTokens", "PMTokens", "TKTokens",
}
# Bought into the inventory unactivated. Activate (EAT_Consume, sent as AT 3) opens or redeems them.
HELD_CATEGORIES = {"Pack", "Lockbox", "GPTokens", "XPTokens"}
CONSUME_CATEGORIES = {"Pack", "Lockbox"}
# FoxUI ActivationTypeInfo: rental (0) and apply (1) have a time label and are sold by length.
# Consume, stackable, input and none are one price each. Tokens are stackable even with no store row.
TIMED_ACTIVATION = {0, 1}
EACH_CATEGORIES = CONSUME_CATEGORIES | {"GPTokens", "XPTokens", "PMTokens", "TKTokens"}


def sold_each(category: str, activation: int) -> bool:
    return category in EACH_CATEGORIES or activation not in TIMED_ACTIVATION


def _unit_prices(source: dict[tuple[int, int], int]) -> dict[tuple[int, int], int]:
    """The one price of an item, published as the permanent length so the client offers no rental duration."""
    out = {}
    for currency in (0, 1):
        for length in range(len(DAYS) - 1, -1, -1):
            price = source.get((currency, length))
            if price is not None and price >= 0:
                out[(currency, PERMANENT)] = price
                break
    return out


def _date(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%S")


def _attrs(values: dict) -> str:
    return " ".join(f"{k}={quoteattr(str(v))}" for k, v in values.items())


def store_guid(item_id: int) -> str:
    return str(uuid.uuid5(STORE_NAMESPACE, str(item_id)))


async def grantable(ctx: Context) -> list[CatalogItem]:
    return [i for i in await ctx.storage.list_catalog()
            if i.category not in EXCLUDED_CATEGORIES]


async def sellable(ctx: Context) -> list[CatalogItem]:
    """Store rows. Mini Mart categories are included; the rest of EXCLUDED_CATEGORIES stays off the shelf."""
    withheld = EXCLUDED_CATEGORIES - MART_CATEGORIES
    return [i for i in await ctx.storage.list_catalog()
            if i.category not in withheld]


@dataclass
class StoreEntry:
    item: CatalogItem
    meta: StoreItem
    # (currency, EPurchaseLength) -> price after discount; missing = not sold.
    prices: dict[tuple[int, int], int]

    def price(self, currency: int, length: int) -> int:
        return self.prices.get((currency, length), NOT_SOLD)


async def store_entries(ctx: Context) -> list[StoreEntry]:
    metas = {s.item_id: s for s in await ctx.storage.list_store_items()}
    priced: dict[int, dict[tuple[int, int], int]] = {}
    for p in await ctx.storage.list_store_prices():
        priced.setdefault(p.item_id, {})[(p.currency, p.length)] = p.price
    defaults = {(c, length): pair[c] for length, pair in enumerate(DEFAULT_PRICES) for c in (0, 1)}
    entries = []
    for item in await sellable(ctx):
        meta = metas.get(item.item_id) or StoreItem(item_id=item.item_id)
        if item.item_id in ONSLAUGHT_NPC_AVATARS:
            meta = replace(meta, hidden=True)
        # An item with price rows uses exactly those; one without any uses the default tiers. A negative price is an
        # explicit "not sold" (store.sql seeds thousands of them, the manager writes one per locked cell), so locking
        # every offer of an item does not bring the defaults back, and a discount can never turn it into a price.
        source = priced.get(item.item_id, defaults)
        if item.item_id == 74 or sold_each(item.category, meta.activation_type):
            source = _unit_prices(source)
        prices = {} if meta.hidden else {
            k: int(round(v * meta.discount)) for k, v in source.items() if v >= 0}
        entries.append(StoreEntry(item, meta, prices))
    if not any(e.item.item_id == 74 for e in entries):
        # Clan registration is a store row (item 74) but it is missing from catalog_items, so the
        # store list and PurchaseItem would otherwise not know it.
        meta = metas.get(74) or StoreItem(item_id=74, activation_type=2, max_owned=1, tags="Utility, Clan")
        source = _unit_prices(priced.get(74, defaults))
        prices = {} if meta.hidden else {k: int(round(v * meta.discount)) for k, v in source.items() if v >= 0}
        entries.append(StoreEntry(CatalogItem(74, "Clan Registration", "Utility"), meta, prices))
    return _with_loadout(entries, metas, priced)


def loadout_prices(priced: dict[int, dict[tuple[int, int], int]]) -> tuple[int, int, int]:
    """The three GP prices. A missing or locked cell keeps the default for that slot."""
    rows = priced.get(LOADOUT_ITEM, {})
    out = []
    for index, default in enumerate(LOADOUT_GP):
        price = rows.get((0, index), default)
        out.append(default if price is None or price < 0 else int(price))
    return tuple(out)


def _with_loadout(entries: list[StoreEntry], metas: dict[int, StoreItem],
                  priced: dict[int, dict[tuple[int, int], int]]) -> list[StoreEntry]:
    """Item 70 is one permanent GP offer. The tier rows stay in the database and are not sent as rental lengths."""
    meta = replace(metas.get(LOADOUT_ITEM) or StoreItem(item_id=LOADOUT_ITEM, tags="Utility, Profile"),
                   max_owned=LOADOUT_OWN_MAX, activation_type=LOADOUT_ACTIVATION)
    name = next((e.item.name for e in entries if e.item.item_id == LOADOUT_ITEM), "Loadout Slot")
    offer = StoreEntry(CatalogItem(LOADOUT_ITEM, name, "Utility"), meta,
                       {(0, PERMANENT): loadout_prices(priced)[0]})
    replaced = False
    out = []
    for entry in entries:
        if entry.item.item_id != LOADOUT_ITEM:
            out.append(entry)
        elif not replaced:
            out.append(offer)
            replaced = True
    if not replaced:
        out.append(offer)
    return out


async def owned_loadouts(ctx: Context, user_id: int) -> int:
    now = utcnow()
    return sum(1 for item in await ctx.storage.list_inventory(user_id)
               if item.item_id == LOADOUT_ITEM and not item.removed and item.expires > now)


async def loadout_store(ctx: Context, user_id: int, entries: list[StoreEntry]) -> list[StoreEntry]:
    """The price on the login store is the next slot. All three owned, the offer is left off."""
    priced: dict[int, dict[tuple[int, int], int]] = {}
    for row in await ctx.storage.list_store_prices():
        priced.setdefault(row.item_id, {})[(row.currency, row.length)] = row.price
    prices = loadout_prices(priced)
    owned = await owned_loadouts(ctx, user_id)
    out = []
    for entry in entries:
        if entry.item.item_id != LOADOUT_ITEM:
            out.append(entry)
            continue
        if owned >= LOADOUT_OWN_MAX:
            continue
        out.append(replace(entry, prices={(0, PERMANENT): prices[owned]},
                           meta=replace(entry.meta, max_owned=LOADOUT_OWN_MAX, activation_type=LOADOUT_ACTIVATION)))
    return out


def _inventory_row(item: InventoryItem, tag: str = "II") -> str:
    return f"<{tag} " + _attrs({
        "UID": item.user_id, "ID": item.item_id, "IN": -1, "GID": item.instance_id, "SID": item.store_id,
        "USE": item.uses if item.uses > 1 else -1, "AC": "true" if item.activated else "false",
        "PD": _date(item.purchased),
        "XD": _date(item.expires), "AID": EMPTY_GUID, "ATD": _date(item.activated_at or item.purchased),
        "PTD": item.duration, "PT": item.purchase_type,
    }) + " />"


def granted(user_id: int, item: CatalogItem) -> InventoryItem:
    return InventoryItem(instance_id=str(uuid.uuid5(INSTANCE_NAMESPACE, f"{user_id}:{item.item_id}")),
                         user_id=user_id, item_id=item.item_id, store_id=store_guid(item.item_id),
                         duration=PERMANENT, purchased=START, expires=NEVER, activated=True, activated_at=START)


def inventory_xml(items: list[InventoryItem], capacity: int = 800) -> str:
    rows = "".join(_inventory_row(i) for i in items)
    return f'<?xml version="1.0"?><PWInventory IC="{max(capacity, len(items) + 200)}">{rows}</PWInventory>'


# Localized [StoreTags] tree in FoxMenuUI.int read by ParseTagsFromXML (0xCF3FA0) inside <PWStoreInfo>.
# FoxStoreUITagListWidget (Default__FoxStoreUITagListWidget: bApplyChildTags=True, bHideEmpty=True) expands
# a selected parent tag into its children and FoxStoreUIItemListWidget (bInclusiveTagFilter=True) matches
# any item whose PWOfferItem tags (<SO> in OfferQuery=46, parsed at 0xCFBA00) intersect that tag set.
STORE_TAG_TREE: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Featured", ()),
    ("New", ()),
    ("Sale", ()),
    ("Weapons", (
        "Primary", "Receiver", "Barrel", "Muzzle", "Scope", "Magazine",
        "Stock", "WeaponAmmo", "WeaponCamo", "WeaponTag",
    )),
    ("Armor", (
        "Head", "Chest", "Legs", "Gear", "TacGear", "DepotItem", "Hero", "BodyCamo",
    )),
    ("Emblem", ()),
    ("Emote", ()),
    ("Avatar", ()),
    ("Trophy", ()),
    ("Boost", ()),
    ("Pack", ()),
    ("Token", ()),
)

CATEGORY_STORE_TAG: dict[str, str] = {
    "PrimaryPreset": "Primary", "SecondaryPreset": "Primary", "DefaultWeaponPresets": "Primary",
    "Receiver": "Receiver", "Barrel": "Barrel", "Muzzle": "Muzzle", "Scope": "Scope",
    "Magazine": "Magazine", "Stock": "Stock", "Attachment": "WeaponAmmo",
    "WeaponCamo": "WeaponCamo", "Hangers": "WeaponTag",
    "Helmet": "Head", "UpperBody": "Chest", "LowerBody": "Legs",
    "Thrown": "Gear", "Dropped": "Gear", "Melee": "Gear",
    "Weapon_HEFragGrenade": "Gear", "Claw": "Gear", "Weapon_Hammer": "Gear",
    "Tactical": "TacGear", "Tactical Cloak": "TacGear", "Tactical Heal": "TacGear",
    "Tactical Repair": "TacGear", "Tactical Ammo": "TacGear", "Tactical Revive": "TacGear",
    "Tactical Barricade": "TacGear", "Barricade": "TacGear",
    "Depot": "DepotItem", "Avatar": "Hero", "BodyCamo": "BodyCamo",
    "EmblemIcon": "Emblem", "EmblemAlpha": "Emblem", "EmblemColor": "Emblem",
    "EmblemShape": "Emblem", "EmblemBackground": "Emblem", "Title": "Emblem",
    "Taunt": "Emote", "DialogPackPlayer": "Avatar", "DialogPackAnnouncer": "Avatar",
    "Badge": "Trophy",
    "XPBoost": "Boost", "GPBoost": "Boost", "CPBoost": "Boost", "ConsumableBoost": "Boost",
    "Pack": "Pack", "Key": "Pack", "Lockbox": "Pack", "Postage": "Pack",
    "GPTokens": "Token", "XPTokens": "Token", "PMTokens": "Token", "TKTokens": "Token", "Empty": "Token",
}
_SPECIAL_STORE_TAGS = frozenset({"Featured", "New", "Sale"})


def _store_tags_xml() -> str:
    parts = []
    for parent, children in STORE_TAG_TREE:
        if children:
            inner = "".join(f"<ST {_attrs({'TN': child})} />" for child in children)
            parts.append(f"<ST {_attrs({'TN': parent})}>{inner}</ST>")
        else:
            parts.append(f"<ST {_attrs({'TN': parent})} />")
    return "".join(parts)


def _entry_offer_tags(e: StoreEntry) -> list[str]:
    if e.meta.hidden or e.item.item_id in ONSLAUGHT_NPC_AVATARS or not e.prices:
        return []
    tags: list[str] = []
    leaf = CATEGORY_STORE_TAG.get(e.item.category)
    if leaf:
        tags.append(leaf)
    meta_tags = {t.strip() for t in e.meta.tags.split(",") if t.strip()}
    for special in ("Featured", "New", "Sale"):
        if special in meta_tags and special not in tags:
            tags.append(special)
    if e.meta.discount < 1.0 and "Sale" not in tags:
        tags.append("Sale")
    return tags


def store_xml(entries: list[StoreEntry]) -> str:
    rows = []
    for index, e in enumerate(entries):
        prices = {attr: e.price(currency, length)
                  for currency, attrs in enumerate(PRICE_ATTRS) for length, attr in enumerate(attrs)}
        hidden = e.meta.hidden or e.item.item_id in ONSLAUGHT_NPC_AVATARS
        rows.append("<SI " + _attrs({
            "IG": store_guid(e.item.item_id), "QL": -1, "ID": e.item.item_id,
            "POD": _date(START), "LD": _date(e.meta.live_at or START), "XD": _date(e.meta.expire_at or NEVER),
            **prices, "AT": 2 if e.item.item_id == 74 else 3 if e.item.category in CONSUME_CATEGORIES else e.meta.activation_type,
            "MO": e.meta.max_owned,
            "HD": "true" if hidden else "false", "DC": 1, "SI": index,
        }) + " />")
    return f'<?xml version="1.0"?><PWStoreInfo RT="{_date(NEVER)}">{"".join(rows)}{_store_tags_xml()}</PWStoreInfo>'


def offers_xml(entries: list[StoreEntry]) -> str:
    """OfferQuery (46) XML read by ParseOffersFromXML (0xCFBA00): <SO OG IG TN LD XD DC SI />."""
    rows = []
    for e in entries:
        ig = store_guid(e.item.item_id)
        ld = _date(e.meta.live_at or START)
        xd = _date(e.meta.expire_at or NEVER)
        for tag in _entry_offer_tags(e):
            og = str(uuid.uuid5(STORE_NAMESPACE, f"offer:{e.item.item_id}:{tag}"))
            rows.append("<SO " + _attrs({
                "OG": og, "IG": ig, "TN": tag, "LD": ld, "XD": xd, "DC": 1, "SI": -1,
            }) + " />")
    return f'<?xml version="1.0"?><ArrayOfPWOfferItem>{"".join(rows)}</ArrayOfPWOfferItem>'


def is_default(meta: StoreItem) -> bool:
    """Starter items every account owns (store tag 'Default', e.g. the standard receivers, parts and armour)."""
    return "Default" in (t.strip() for t in meta.tags.split(","))


# FoxLoadout.ini TheDefault* points at these exact ids: emblem layers, the bow taunt, and the two dialog packs.
# The default assault rifle and pistol presets live in DefaultWeaponPresets (10100, 10600), which is excluded
# from the full grant, so they are listed here. Every other stock part is the store tag "Default".
# Do not grant a whole category: PrimaryPreset / Avatar / Emblem* include the DLC kits and every icon.
STARTER_IDS = {64027, 64762, 64677, 64753, 64742, 64752, 360, 63000, 63050, 10100, 10600}

# Onslaught NPC bodies registered as avatar types (Avatar_012 through Avatar_018, plus Ghost).
# FoxUnlockInfo's compiled HiddenUnlocks lists 50011-50017; the cooked ini replaces that array and drops
# them, and the store was sending HD=false, so the hero grid showed every one. They are not the 11 agents.
ONSLAUGHT_NPC_AVATARS = set(range(50011, 50019))


async def starter_ids(ctx: Context, catalog: list[CatalogItem]) -> set[int]:
    ids = {s.item_id for s in await ctx.storage.list_store_items() if is_default(s)} | STARTER_IDS
    return ids


async def retire_clan_tokens(ctx: Context, user_id: int) -> list[InventoryItem]:
    """Drop live clan-registration tokens. max_owned is 1, so a used token blocks the next purchase."""
    owned = [i for i in await ctx.storage.list_inventory(user_id) if i.item_id == 74 and not i.removed]
    for item in owned:
        item.removed = True
        await ctx.storage.update_inventory(item)
    return owned


async def push_retired_tokens(ctx: Context, user_id: int, items: list[InventoryItem]) -> None:
    session = ctx.sessions.get(user_id)
    if session is None:
        return
    for item in items:
        await session.push("Item", MessageType.InventoryDestroy, f"T:{item.instance_id}")


async def user_inventory(ctx: Context, user_id: int) -> list[InventoryItem]:
    """Stored items plus granted ones (every item with grant_all_items, otherwise the default starter items) not
    already held. A destroyed grant stays as a removed row."""
    stored = await ctx.storage.list_inventory(user_id)
    live = [i for i in stored if not i.removed]
    held = {i.item_id for i in live}
    removed = {i.instance_id for i in stored if i.removed}
    catalog = await ctx.storage.list_catalog()
    disabled = await _disabled_dlc_ids(ctx)
    if ctx.config.grant_all_items:
        candidates = [c for c in catalog
                      if c.category not in EXCLUDED_CATEGORIES and c.item_id != LOADOUT_ITEM
                      and c.item_id not in disabled]
    else:
        defaults = await starter_ids(ctx, catalog)
        candidates = [c for c in catalog if c.item_id in defaults and c.item_id not in disabled]
    grants = [g for g in (granted(user_id, c) for c in candidates if c.item_id not in held)
              if g.instance_id not in removed]
    return live + grants


class TransactionType:
    """ETransactionType."""
    PurchaseZP, PurchaseGP, Activate, Apply, RenewZP, RenewGP, Destroy, Gift = range(8)


async def log_transaction(ctx: Context, user_id: int, kind: int, item: InventoryItem, amount: int = 0,
                          recipient_id: int = 0) -> None:
    await ctx.storage.add_transaction(Transaction(user_id=user_id, type=kind, item_id=item.item_id,
                                                  instance_id=item.instance_id, duration=item.duration,
                                                  amount=amount, recipient_id=recipient_id))


async def inventory_reply(ctx: Context, user_id: int) -> tuple[bytes, int]:
    """Reply body of QueryInventory (also carried by a node's join ticket) and the item count."""
    items = await user_inventory(ctx, user_id)
    return compress(f"T:{user_id}:{inventory_xml(items)}".encode()), len(items)


@on_item(MessageType.QueryInventory)
async def query_inventory(ctx: Context, conn: Connection, message: Message) -> bytes:
    """Request userId:T. Parser 0xBF0D60: T:userId:<xml>."""
    user_id = _user_id(conn, message)
    body, count = await inventory_reply(ctx, user_id)
    conn.log.info(f"inventory for {user_id}: {count} items")
    return body


@on_item(MessageType.PurchaseItem)
async def purchase(ctx: Context, conn: Connection, message: Message) -> str | None:
    """PWPurchaseItemReq: userId:storeGuid:count:length:location:currency:type[:...].
    Reply T|F:<EPurchaseResult>:<new instance guid> (parser 0xBF0310 reads 2 fields after T/F)."""
    fields = message.fields
    if len(fields) < 7 or not fields[0].isdigit():
        return f"F:{PurchaseResult.UnknownError}:{EMPTY_GUID}"
    user_id, store_id = int(fields[0]), fields[1].lower()
    count = int(fields[2]) if fields[2].isdigit() else 1
    length = int(fields[3]) if fields[3].isdigit() else -1
    currency = 1 if fields[5] == "1" else 0  # ECurrencyType: 0 GP, 1 ZP

    def fail(result: int, why: str) -> str:
        conn.log.warning(f"purchase of {store_id} failed: {why}")
        return f"F:{result}:{EMPTY_GUID}"

    entry = next((e for e in await store_entries(ctx) if store_guid(e.item.item_id) == store_id), None)
    if entry is None:
        return fail(PurchaseResult.InvalidItem, "unknown store item")
    item = entry.item
    if entry.meta.hidden:
        return fail(PurchaseResult.NoLongerAvailable, f"{item.item_id} is hidden")
    # The dialog length is ignored. The price is the next of the three slots, and a fourth copy is refused.
    if item.item_id == LOADOUT_ITEM:
        if currency != 0:
            return fail(PurchaseResult.InvalidLength, "loadout slots are bought with GP")
        if count != 1:
            return fail(PurchaseResult.QuantityNotAvailable, f"quantity {count}")
        priced: dict[int, dict[tuple[int, int], int]] = {}
        for row in await ctx.storage.list_store_prices():
            priced.setdefault(row.item_id, {})[(row.currency, row.length)] = row.price
        owned = await owned_loadouts(ctx, user_id)
        if owned >= LOADOUT_OWN_MAX:
            return fail(PurchaseResult.MaxOwned, "all three loadout slots are owned")
        unit = loadout_prices(priced)[owned]
        length = PERMANENT
        entry = replace(entry, meta=replace(entry.meta, max_owned=LOADOUT_OWN_MAX))
    else:
        unit = entry.price(currency, length)
    if not 0 <= length < len(DAYS) or unit == NOT_SOLD:
        return fail(PurchaseResult.InvalidLength, f"{item.item_id} not sold for length {length} currency {currency}")
    # A rental is one length. An item is x1, x5, x10, x25 or x50 of its single price.
    if sold_each(item.category, entry.meta.activation_type):
        if count not in PURCHASE_COUNTS:
            return fail(PurchaseResult.QuantityNotAvailable, f"quantity {count}")
    elif count != 1:
        return fail(PurchaseResult.QuantityNotAvailable, f"quantity {count}")
    now = utcnow()
    if (entry.meta.live_at and entry.meta.live_at > now) or (entry.meta.expire_at and entry.meta.expire_at <= now):
        return fail(PurchaseResult.NoLongerAvailable, f"{item.item_id} is outside its sale window")
    if len(await ctx.storage.list_inventory(user_id)) >= ctx.config.max_inventory:
        return fail(PurchaseResult.InventoryCapped, f"inventory holds {ctx.config.max_inventory} items")
    # Granted items (starter categories such as Avatar, or everything when grant_all_items) are already owned.
    # max_owned only counts stored rows, so a hero the account was given free could still be bought.
    catalog = await ctx.storage.list_catalog()
    granted_ids = ({c.item_id for c in await grantable(ctx)} if ctx.config.grant_all_items
                   else await starter_ids(ctx, catalog))
    if item.item_id != LOADOUT_ITEM and item.item_id in granted_ids:
        return fail(PurchaseResult.MaxOwned, f"{item.item_id} is already granted")
    if item.item_id == 74 and await ctx.storage.get_user_clan(user_id) is None:
        retired = await retire_clan_tokens(ctx, user_id)
        await push_retired_tokens(ctx, user_id, retired)

    days = DAYS[length]
    cost = unit * count
    # EPurchaseType: 0 into the inventory (activated later, which starts a rental), 1 bought and activated now.
    # A pack, lockbox, token, or the clan registration is held unactivated. A permanent length would
    # otherwise mark it activated, and the client then refuses the real activate as "maximum number active".
    purchase_type = int(fields[6]) if fields[6].isdigit() else 1
    held = item.category in HELD_CATEGORIES or item.item_id == 74
    active = False if held else purchase_type != 0 or days is None
    bought = InventoryItem(instance_id=str(uuid.uuid4()), user_id=user_id, item_id=item.item_id, store_id=store_id,
                           purchase_type=purchase_type, duration=PERMANENT if held else length, purchased=now,
                           expires=NEVER if held or days is None or not active else now + timedelta(days=days),
                           activated=active, activated_at=now if active else None, uses=count)
    receipt = Transaction(user_id=user_id, type=TransactionType.PurchaseZP if currency == 1 else
                          TransactionType.PurchaseGP, item_id=bought.item_id, instance_id=bought.instance_id,
                          duration=bought.duration, amount=cost)
    # Funds check, debit, inventory row and ledger row are one atomic unit (see Storage.purchase_item).
    outcome, (gp, zp) = await ctx.storage.purchase_item(user_id, bought, currency, cost, entry.meta.max_owned,
                                                       (ctx.config.starting_gp, ctx.config.starting_zp), receipt)
    if outcome == Outcome.MAX_OWNED:
        return fail(PurchaseResult.MaxOwned, f"already owns max {entry.meta.max_owned}")
    if outcome != Outcome.OK:
        return fail(PurchaseResult.InsufficientFunds, f"needs {cost}")
    conn.log.info(f"purchased {item.name} ({item.item_id}) for {cost} {'ZP' if currency == 1 else 'GP'}, "
                  f"length {length}, type {purchase_type}; balance {gp} GP / {zp} ZP")
    # Push the new item first, then the reply: the client merges pushed items into its inventory
    # cache when the purchase completes, so the push has to be there already or the armory stays on PURCHASE.
    await conn.send(MessageType.InventoryUpdated, inventory_update(user_id, [bought]))
    await _push_funds(conn, user_id, gp, zp)
    if item.item_id == LOADOUT_ITEM:
        # The dialog reads the store cached at login. Send the next price before the client asks again.
        await conn.send(MessageType.QueryStoreUser, compress(
            f"T:{store_xml(await loadout_store(ctx, user_id, await store_entries(ctx)))}".encode()))
    await conn.send(MessageType.PurchaseItem, f"T:{PurchaseResult.Success}:{bought.instance_id}")
    return None


async def _push_funds(conn: Connection, user_id: int, gp: int, zp: int) -> None:
    """Unsolicited QueryAllFunds reply (T:userId:ZP:GP) so the client's wallet follows a purchase. The client never
    re-queries funds after PurchaseItem (12 Nov test: header stayed at the pre-purchase GP). Confirmed in-game (12 Nov): the client accepts this reply without having
    asked and the header updates at once."""
    await conn.send(MessageType.QueryAllFunds, f"T:{user_id}:{zp}:{gp}")


@on_item(MessageType.QueryStoreUser)
async def query_store(ctx: Context, conn: Connection, message: Message) -> None:
    """Request userId:userType:filter. Parser 0xBDABB0 keeps everything after 'T:'."""
    entries = await loadout_store(ctx, _user_id(conn, message), await store_entries(ctx))
    conn.log.info(f"store: {len(entries)} items")
    await conn.send(MessageType.QueryStoreUser, compress(f"T:{store_xml(entries)}".encode()))
    await conn.send(MessageType.OfferQuery, compress(f"T:{offers_xml(entries)}".encode()))


async def _drop(ctx: Context, item: InventoryItem) -> None:
    """Mark a consumable used. The inventory icon stays until the next login, which is also when the
    client reads the new GP, XP, or prize."""
    item.removed = True
    await ctx.storage.update_inventory(item)


def _prize_item(user_id: int, prize: Prize, now: datetime) -> InventoryItem:
    days = DAYS[prize.length] if prize.length < len(DAYS) else None
    return InventoryItem(instance_id=str(uuid.uuid4()), user_id=user_id, item_id=prize.item_id,
                         store_id=store_guid(prize.item_id), duration=prize.length, purchased=now,
                         expires=NEVER if days is None else now + timedelta(days=days),
                         activated=True, activated_at=now)


async def _open_container(ctx: Context, conn: Connection, user_id: int, item: InventoryItem,
                          catalog: list[CatalogItem]) -> None:
    """Consume a pack or lockbox and grant one rolled prize."""
    times = max(1, min(item.uses, 50))
    prizes = [p for p in (roll(item.item_id, catalog) for _ in range(times)) if p is not None]
    if not prizes:
        conn.log.info(f"open {item.item_id}: no prize")
        await conn.send(MessageType.ActivateItem, f"F:{PurchaseResult.InvalidItem}")
        return
    now = utcnow()
    gp = 0
    for prize in prizes:
        if prize.item_id:
            await ctx.storage.add_inventory(_prize_item(user_id, prize, now))
        gp += prize.gp
    if gp:
        await ctx.storage.adjust_funds(user_id, gp, 0, (ctx.config.starting_gp, ctx.config.starting_zp))
    await _drop(ctx, item)
    conn.log.info(f"opened {item.item_id} x{times} gp {gp} (shows on next login)")
    await conn.send(MessageType.ActivateItem, f"T:{PurchaseResult.Success}")


async def _redeem_token(ctx: Context, conn: Connection, user_id: int, item: InventoryItem,
                        info: CatalogItem) -> None:
    amount = token_amount(info.name, info.category)
    if amount:
        amount *= max(1, item.uses)
    if not amount:
        await conn.send(MessageType.ActivateItem, f"F:{PurchaseResult.InvalidItem}")
        return
    if info.category == "GPTokens":
        await ctx.storage.adjust_funds(user_id, amount, 0, (ctx.config.starting_gp, ctx.config.starting_zp))
        conn.log.info(f"redeemed {item.item_id} for {amount} GP (shows on next login)")
    else:
        await ctx.storage.add_experience(user_id, amount)
        conn.log.info(f"redeemed {item.item_id} for {amount} XP (shows on next login)")
    await _drop(ctx, item)
    await conn.send(MessageType.ActivateItem, f"T:{PurchaseResult.Success}")


@on_item(MessageType.ActivateItem)
async def activate_item(ctx: Context, conn: Connection, message: Message) -> None:
    """PWActivateItemReq: userId:instanceGuid[:data]. Parser 0xBF0EF0 (after T/F): one field, the EPurchaseResult.
    Like the original, the activated item is then pushed with InventoryUpdated (T:userId:<item list xml>)."""
    fields = message.fields
    if len(fields) < 2 or not fields[0].isdigit():
        await conn.send(MessageType.ActivateItem, f"F:{PurchaseResult.UnknownError}")
        return
    user_id, instance_id = int(fields[0]), fields[1].lower()
    # The icon stays in this session after a consumable is used. A second click must not pay again
    # and must not say the item is invalid.
    stored = next((i for i in await ctx.storage.list_inventory(user_id)
                   if i.instance_id.lower() == instance_id), None)
    if stored is not None and stored.removed:
        await conn.send(MessageType.ActivateItem, f"T:{PurchaseResult.Success}")
        return
    item = await _owned_item(ctx, user_id, instance_id)
    if item is None:
        conn.log.warning(f"activate: unknown instance {instance_id}")
        await conn.send(MessageType.ActivateItem, f"F:{PurchaseResult.InvalidItem}")
        return

    # Item 74 is the clan registration token. Its activation data is name;tag;motd and that is what
    # actually creates the clan (PWActivateItemReq hands item 74 to PWClanCreate).
    if item.item_id == 74 and len(fields) >= 3 and fields[2]:
        from .social import create_clan_for, refresh_clan_status
        created = await create_clan_for(ctx, user_id, ":".join(fields[2:]))
        if created != "T":
            conn.log.info(f"clan registration refused: {created}")
            await conn.send(MessageType.ActivateItem, f"F:{PurchaseResult.InvalidItem}")
            return
        await refresh_clan_status(ctx, user_id, joined=True)
        item.removed = True
        await ctx.storage.update_inventory(item)
        await conn.send(MessageType.InventoryDestroy, f"T:{item.instance_id}")
        await conn.send(MessageType.ActivateItem, f"T:{PurchaseResult.Success}")
        return

    catalog = {c.item_id: c for c in await ctx.storage.list_catalog()}
    category = catalog[item.item_id].category if item.item_id in catalog else ""
    if category in ("GPTokens", "XPTokens"):
        await _redeem_token(ctx, conn, user_id, item, catalog[item.item_id])
        return
    if category in CONSUME_CATEGORIES:
        await _open_container(ctx, conn, user_id, item, list(catalog.values()))
        return

    # The client also "activates" items it already holds (starter and permanent items): that is a successful no-op.
    # Only an item that has not been activated yet starts its rental, once; repeating the request cannot extend it.
    if not item.activated:
        now = utcnow()
        expires = (now + timedelta(days=DAYS[item.duration])
                   if item.duration < len(DAYS) and DAYS[item.duration] is not None else None)
        receipt = Transaction(user_id=user_id, type=TransactionType.Activate, item_id=item.item_id,
                              instance_id=item.instance_id, duration=item.duration)
        if await ctx.storage.activate_item(user_id, item.instance_id, now, expires, receipt):
            item.activated, item.activated_at = True, now
            if expires is not None:
                item.expires = expires
            conn.log.info(f"activated item {item.item_id} ({instance_id})")
        else:  # lost a race with another activation: report what is stored now
            item = await _owned_item(ctx, user_id, instance_id) or item

    await conn.send(MessageType.InventoryUpdated, inventory_update(user_id, [item]))
    await conn.send(MessageType.ActivateItem, f"T:{PurchaseResult.Success}")


def inventory_update(user_id: int, items: list[InventoryItem]) -> bytes:
    """InventoryUpdated push: T:userId:<ArrayOfPWInventoryItem>."""
    rows = "".join(_inventory_row(i, "PWInventoryItem") for i in items)
    return compress(f'T:{user_id}:<?xml version="1.0"?><ArrayOfPWInventoryItem>{rows}</ArrayOfPWInventoryItem>'
                    .encode())


async def _owned_item(ctx: Context, user_id: int, instance_id: str) -> InventoryItem | None:
    return next((i for i in await user_inventory(ctx, user_id) if i.instance_id.lower() == instance_id.lower()), None)


@on_item(MessageType.InventoryRenew)
async def renew_item(ctx: Context, conn: Connection, message: Message) -> str | None:
    """PWInvRenewReq: userId:instanceGuid:length:location:currency. Reply T|F:<EPurchaseResult>:<guid>
    (same parser as PurchaseItem). Extends from the current expiry, or from now when already expired."""
    fields = message.fields
    if len(fields) < 5 or not fields[0].isdigit() or not fields[2].isdigit():
        return f"F:{PurchaseResult.UnknownError}:{EMPTY_GUID}"
    user_id, instance_id, length = int(fields[0]), fields[1], int(fields[2])
    currency = 1 if fields[4] == "1" else 0
    for _ in range(3):
        item = await _owned_item(ctx, user_id, instance_id)
        entry = next((e for e in await store_entries(ctx) if item and e.item.item_id == item.item_id), None)
        if item is None or entry is None:
            return f"F:{PurchaseResult.InvalidItem}:{instance_id}"
        if not 0 <= length < len(DAYS) or entry.price(currency, length) == NOT_SOLD:
            return f"F:{PurchaseResult.InvalidLength}:{instance_id}"
        cost = entry.price(currency, length)

        now = utcnow()
        expected = item.expires
        item.duration = length
        item.expires = NEVER if DAYS[length] is None else max(expected, now) + timedelta(days=DAYS[length])
        receipt = Transaction(user_id=user_id, type=TransactionType.RenewZP if currency else TransactionType.RenewGP,
                              item_id=item.item_id, instance_id=item.instance_id, duration=item.duration,
                              amount=cost)
        # Debit, inventory update and ledger row are one atomic unit; STALE means the item changed since it was read
        # (a concurrent renewal), so the expiry is recomputed from the stored value.
        outcome, funds = await ctx.storage.renew_item(user_id, item, expected, currency, cost,
                                                       (ctx.config.starting_gp, ctx.config.starting_zp), receipt)
        if outcome == Outcome.STALE:
            continue
        if outcome != Outcome.OK:
            return f"F:{PurchaseResult.InsufficientFunds}:{instance_id}"
        break
    else:
        return f"F:{PurchaseResult.UnknownError}:{instance_id}"
    conn.log.info(f"renewed {item.item_id} ({instance_id}) for {cost} {'ZP' if currency else 'GP'} "
                  f"until {_date(item.expires)}")
    await conn.send(MessageType.InventoryUpdated, inventory_update(user_id, [item]))
    await _push_funds(conn, user_id, *funds)
    await conn.send(MessageType.InventoryRenew, f"T:{PurchaseResult.Success}:{item.instance_id}")
    return None


@on_item(MessageType.InventoryDestroy)
async def destroy_item(ctx: Context, conn: Connection, message: Message) -> str:
    """PWInvDestroyReq: userId:instanceGuid. Parser 0xBF04D0: T|F:<guid>."""
    fields = message.fields
    if len(fields) < 2 or not fields[0].isdigit():
        return f"F:{EMPTY_GUID}"
    user_id, instance_id = int(fields[0]), fields[1]
    item = await _owned_item(ctx, user_id, instance_id)
    if item is None:
        return f"F:{instance_id}"
    item.removed = True
    await ctx.storage.update_inventory(item)
    await log_transaction(ctx, user_id, TransactionType.Destroy, item)
    # The armory drops the row only when InventoryUpdated shows the same instance now owned by the
    # admin account (-666). The T:guid reply alone leaves it on screen until the next login.
    gone = InventoryItem(**{**item.__dict__, "user_id": -666, "removed": False})
    await conn.send(MessageType.InventoryUpdated, inventory_update(user_id, [gone]))
    conn.log.info(f"destroyed {item.item_id} ({instance_id})")
    return f"T:{item.instance_id}"


@on_item(MessageType.OfferQuery)
async def query_offers(ctx: Context, conn: Connection, message: Message) -> bytes:
    user_id = conn.session.user_id if conn.session else 0
    entries = await store_entries(ctx)
    if user_id:
        entries = await loadout_store(ctx, user_id, entries)
    return compress(f"T:{offers_xml(entries)}".encode())

