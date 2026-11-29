"""Social (chat, friends, clans, player lookup) and super (server list) messages."""
from __future__ import annotations

import uuid
from xml.sax.saxutils import quoteattr

from ..net.tcp import Connection
from ..nodes import catalog
from ..nodes.playlist import playlist_properties
from ..protocol import Message, MessageType, compress
from ..storage.base import Friend, utcnow
from .base import Context
from .game import _target_id, _user_id, on_shared, on_social, on_super
from .inventory import _date
from .session import user_id_login


async def clan_tag(ctx: Context, user_id: int) -> str:
    """PWClanGetTag reply; parser 0xBEC2D0 needs exactly 3 fields: T|F:userId:tag."""
    membership = await ctx.storage.get_user_clan(user_id)
    return f"T:{user_id}:{membership[0].tag}" if membership else f"F:{user_id}:"


@on_social(MessageType.SetSocialInfo)
async def set_social_info(ctx: Context, conn: Connection, message: Message) -> None:
    """The client sends this on join (`7:?CS=<ip>;<port>`). It does not wait for a reply, and nothing here
    stores it: handling it only stops the 'unhandled SetSocialInfo' warning."""
    conn.log.debug(f"SetSocialInfo {message.text}")


@on_social(MessageType.Login)
async def social_login(ctx: Context, conn: Connection, message: Message) -> None:
    """Request userId:name:flag. Like PWSocialLogin, the clan tag is pushed after the login reply."""
    reply = await user_id_login(ctx, conn, message)
    await conn.send(MessageType.Login, reply)
    if reply == "T" and conn.session is not None:
        ctx.chat.join(conn, 0)
        tag = await clan_tag(ctx, conn.session.account.user_id)
        conn.log.debug(f"-> ClanGetTag push {tag}")
        await conn.send(MessageType.ClanGetTag, tag)


@on_social(MessageType.ClanGetTag)
async def get_clan_tag(ctx: Context, conn: Connection, message: Message) -> str:
    return await clan_tag(ctx, _target_id(conn, message))


@on_social(MessageType.GetClanInfo)
async def get_clan_info(ctx: Context, conn: Connection, message: Message) -> str | bytes:
    """Clan screen. No clan is `F`. A clan is compressed `T:` plus the PWClanInfo document."""
    user_id = conn.session.account.user_id if conn.session is not None else _target_id(conn, message)
    membership = await ctx.storage.get_user_clan(user_id)
    if membership is None:
        return "F"
    return compress(f"T:{await clan_info_xml(ctx, membership[0])}".encode())


CLAN_TOKEN = 74  # store item whose activation data is name;tag;motd (PWClanCreate)


def clan_params(text: str) -> tuple[str, str, str] | None:
    """`name;tag;motd`. The motd is optional. Name 3-32, tag 2-4 letters or digits."""
    parts = text.split(";")
    if len(parts) < 2:
        return None
    name, tag = parts[0].strip(), parts[1].strip()
    motd = parts[2].strip() if len(parts) > 2 else ""
    if not (3 <= len(name) <= 32) or any(c in name for c in ":;"):
        return None
    if not (2 <= len(tag) <= 4) or not tag.isalnum():
        return None
    return name, tag, motd[:255]


async def create_clan_for(ctx: Context, user_id: int, text: str) -> str:
    """Create the caller's clan. `T` on success. `F:<tag ok 0/1>:<name ok 0/1>` when the name or tag is rejected."""
    if await ctx.storage.get_user_clan(user_id) is not None:
        return "F:0:0"
    parsed = clan_params(text)
    if parsed is None:
        return "F:0:0"
    name, tag, motd = parsed
    name_taken, tag_taken = await ctx.storage.clan_conflicts(name, tag)
    if name_taken or tag_taken:
        return f"F:{0 if tag_taken else 1}:{0 if name_taken else 1}"
    await ctx.storage.create_clan(name, tag, user_id, motd)
    return "T"


def _clan_guid(clan_id: int) -> str:
    return str(uuid.uuid5(uuid.UUID("6f1c5d2e-3b7a-4c1e-9a55-b1a140000074"), str(clan_id)))


async def _member_xml(ctx: Context, user_id: int, rank: int) -> str:
    profile = await ctx.storage.get_profile(user_id)
    online = ctx.sessions.get(user_id) is not None
    info = {"UN": profile.player_name if profile else "", "UID": user_id,
            "BD": profile.badge if profile else 0, "TD": profile.title if profile else 0,
            "XP": profile.experience if profile else 0,
            "GD": "true" if profile and profile.is_female else "false",
            "LS": _date(profile.last_seen) if profile else _date(utcnow())}
    status = {"UID": user_id, "RN": ctx.config.region_name if online else "",
              "SC": ONLINE_MAIN_MENU if online else OFFLINE, "PL": ""}
    return (f'<PWClanMemberInfo CP="{rank}" PID="{user_id}"><PI {_attrs(info)}>'
            f"<OS {_attrs(status)} /></PI></PWClanMemberInfo>")


async def clan_info_xml(ctx: Context, clan) -> str:
    """PWClanInfo. Each member carries PID (the account id) and the same PI block friends use."""
    members = await ctx.storage.list_clan_members(clan.clan_id)
    rows = [await _member_xml(ctx, user_id, rank) for user_id, rank in members]
    item = {"CID": _clan_guid(clan.clan_id), "CN": clan.name, "CT": clan.tag, "OID": clan.owner_id,
            "MOTD": clan.motd, "MC": len(members), "DF": _date(utcnow())}
    return (f'<?xml version="1.0"?><PWClanInfo><CI {_attrs(item)} />'
            f"<ML>{''.join(rows)}</ML></PWClanInfo>")


async def refresh_clan_status(ctx: Context, user_id: int, *, joined: bool) -> None:
    """Tell the open client. The menu label is redrawn from the clan cache, which is only rebuilt on
    login unless a join or a member update lands first. These pushes go out before the create/disband
    reply so that reply's own refresh reads the new cache."""
    session = ctx.sessions.get(user_id)
    if session is None:
        return
    if not joined:
        row = await _member_xml(ctx, user_id, 0)
        update = compress(
            f'T:2:<?xml version="1.0"?><ArrayOfPWClanMemberInfo>{row}</ArrayOfPWClanMemberInfo>'.encode())
        await session.push("Social", MessageType.ClanMemberUpdate, update)
        await session.push("Social", MessageType.ClanGetTag, f"F:{user_id}:")
        await session.push("Social", MessageType.GetClanInfo, "F")
        return
    membership = await ctx.storage.get_user_clan(user_id)
    if membership is None:
        return
    clan, rank = membership
    row = await _member_xml(ctx, user_id, rank)
    update = compress(
        f'T:0:<?xml version="1.0"?><ArrayOfPWClanMemberInfo>{row}</ArrayOfPWClanMemberInfo>'.encode())
    await session.push("Social", MessageType.ClanJoin, f"T:{clan.tag}")
    await session.push("Social", MessageType.ClanGetTag, await clan_tag(ctx, user_id))
    await session.push("Social", MessageType.GetClanInfo, compress(f"T:{await clan_info_xml(ctx, clan)}".encode()))
    await session.push("Social", MessageType.ClanMemberUpdate, update)


@on_social(MessageType.ClanValidateInfo)
async def validate_clan_info(ctx: Context, conn: Connection, message: Message) -> str:
    """`type:text` (0 tag, 1 name). Reply T:T:type when it is free, T:F:type when it is taken."""
    fields = message.fields
    if len(fields) >= 3 and fields[0].isdigit() and fields[1].isdigit():
        kind, text = int(fields[1]), fields[2]
    elif len(fields) >= 2 and fields[0].isdigit():
        kind, text = int(fields[0]), fields[1]
    else:
        return "T:F:0"
    if kind == 2 and ";" in text:
        name, tag = (part.strip() for part in text.split(";", 1))
    elif kind == 1:
        name, tag = text, ""
    else:
        name, tag = "", text
    name_taken, tag_taken = await ctx.storage.clan_conflicts(name, tag)
    taken = (name_taken or tag_taken) if kind == 2 else tag_taken if kind == 0 else name_taken
    return f"T:{'F' if taken else 'T'}:{kind}"


@on_social(MessageType.ClanCreate)
async def clan_create(ctx: Context, conn: Connection, message: Message) -> str:
    """`userId:name;tag;motd`. Success is T, then a ClanGetTag push so the clan screen leaves the purchase box."""
    fields = message.fields
    if len(fields) < 2 or not fields[0].isdigit():
        return "F:0:0"
    result = await create_clan_for(ctx, int(fields[0]), fields[1])
    if result != "T":
        return result
    await refresh_clan_status(ctx, int(fields[0]), joined=True)
    from .inventory import push_retired_tokens, retire_clan_tokens
    retired = await retire_clan_tokens(ctx, int(fields[0]))
    await push_retired_tokens(ctx, int(fields[0]), retired)
    return "T"


@on_social(MessageType.ClanMOTD)
async def clan_motd(ctx: Context, conn: Connection, message: Message) -> str:
    """Body is the new message. Colons are part of the text, so the split fields are joined back.
    Reply T:<motd> (PWClanMOTD). Leader and officer only. Other members hear it as GetClanInfo."""
    user_id = conn.session.account.user_id if conn.session is not None else _target_id(conn, message)
    membership = await ctx.storage.get_user_clan(user_id)
    if membership is None or membership[1] not in (0, 1):
        return "F"
    clan, _rank = membership
    # The client sends userId:text on every keystroke (`1000:lola`). The id is not part of the message.
    parts = message.fields
    if parts and parts[0].isdigit() and int(parts[0]) == user_id:
        parts = parts[1:]
    motd = ":".join(parts).strip()[:255]
    await ctx.storage.set_clan_motd(clan.clan_id, motd)
    clan.motd = motd
    info = compress(f"T:{await clan_info_xml(ctx, clan)}".encode())
    for member_id, _rank in await ctx.storage.list_clan_members(clan.clan_id):
        session = ctx.sessions.get(member_id)
        if session is not None:
            await session.push("Social", MessageType.GetClanInfo, info)
    conn.log.info(f"clan {clan.tag} motd set by {user_id}")
    return f"T:{motd}"


@on_social(MessageType.ClanDisband)
async def clan_disband(ctx: Context, conn: Connection, message: Message) -> str:
    """The logged-in owner disbands their clan. Reply T, and every online member is told they have no tag."""
    user_id = conn.session.account.user_id if conn.session is not None else _target_id(conn, message)
    membership = await ctx.storage.get_user_clan(user_id)
    if membership is None or membership[0].owner_id != user_id:
        return "F"
    clan, rank = membership
    members = [uid for uid, _rank in await ctx.storage.list_clan_members(clan.clan_id)]
    await ctx.storage.delete_clan(clan.clan_id)
    from .inventory import push_retired_tokens, retire_clan_tokens
    retired = await retire_clan_tokens(ctx, user_id)
    for member_id in members:
        await refresh_clan_status(ctx, member_id, joined=False)
    await push_retired_tokens(ctx, user_id, retired)
    conn.log.info(f"disbanded clan {clan.tag} ({clan.clan_id}) rank {rank}")
    return "T"


class FriendState:
    Pending, Accepted, Denied = range(3)


class FriendAddResult:
    """PWFriendAddReq.EFriendAddResponse."""
    Success, UnknownPlayer, AlreadyPending, AlreadyFriend, AlreadyDenied, YourListFull, TheirListFull, \
        FriendYourself, UnknownError = range(9)
    names = ("EFAR_Success", "EFAR_UnknownPlayer", "EFAR_AlreadyPending", "EFAR_AlreadyFriend", "EFAR_AlreadyDenied",
             "EFAR_YourListFull", "EFAR_TheirListFull", "EFAR_FriendYourself", "EFAR_UnknownError")


MAX_FRIENDS = 100
ONLINE_MAIN_MENU = 3  # SocialStatus.EOnlineContext.EOT_MainMenu
OFFLINE = 0


def _attrs(values: dict) -> str:
    return " ".join(f"{k}={quoteattr(str(v))}" for k, v in values.items())


async def friend_xml(ctx: Context, friend: Friend, viewer: int | None = None) -> str:
    """One PWFriendItem. OW is who sent a pending request: the sender's own list says awaiting response,
    and the other player's list can accept because OW is not them."""
    show = friend.friend_id
    owner = friend.owner_id
    if viewer is not None and viewer == friend.friend_id and viewer != friend.owner_id:
        show = friend.owner_id
    profile = await ctx.storage.get_profile(show)
    online = ctx.sessions.get(show) is not None
    info = {"UN": profile.player_name if profile else "", "UID": show,
            "BD": profile.badge if profile else 0, "TD": profile.title if profile else 0,
            "XP": profile.experience if profile else 0,
            "GD": "true" if profile and profile.is_female else "false",
            "LS": _date(profile.last_seen) if profile else _date(friend.added)}
    status = {"UID": show, "RN": ctx.config.region_name if online else "",
              "SC": ONLINE_MAIN_MENU if online else OFFLINE, "PL": ""}
    item = {"UID": friend.unique_id, "OW": owner, "FID": show, "AT": _date(friend.added),
            "FS": friend.state}
    developer = "true" if profile and profile.unlocks & 16 else "false"
    return (f"<PWFriendItem {_attrs(item)}><PI {_attrs(info)}><OS {_attrs(status)} />"
            f"<IsDeveloper>{developer}</IsDeveloper></PI></PWFriendItem>")


def _visible_rows(rows: list[Friend], viewer: int) -> list[Friend]:
    """One row per other player. Two pending rows (the old mirror) are shown as an incoming request."""
    chosen: list[Friend] = []
    seen: set[int] = set()
    for row in rows:
        other = row.friend_id if row.owner_id == viewer else row.owner_id
        if other == viewer or other in seen:
            continue
        seen.add(other)
        group = [r for r in rows if {r.owner_id, r.friend_id} == {viewer, other}]
        if len(group) > 1 and all(r.state == FriendState.Pending for r in group):
            incoming = next((r for r in group if r.owner_id != viewer), group[0])
            chosen.append(incoming)
        else:
            accepted = next((r for r in group if r.state == FriendState.Accepted), None)
            chosen.append(accepted or group[0])
    return chosen


async def friend_list_xml(ctx: Context, friends: list[Friend], viewer: int | None = None) -> str:
    rows = _visible_rows(friends, viewer) if viewer is not None else friends
    body = [await friend_xml(ctx, f, viewer) for f in rows]
    return f'<?xml version="1.0"?><ArrayOfPWFriendItem>{"".join(body)}</ArrayOfPWFriendItem>'


async def _push_update(ctx: Context, owner_id: int, friends: list[Friend]) -> None:
    session = ctx.sessions.get(owner_id)
    if session is not None:
        await session.push("Social", MessageType.FriendUpdate,
                           compress(f"T:{await friend_list_xml(ctx, friends, owner_id)}".encode()))


@on_social(MessageType.FriendQuery)
async def friends(ctx: Context, conn: Connection, message: Message) -> bytes:
    """PWFriendQueryReq: userId. Parser 0xBD8B90 keeps everything after 'T:' (List<PWFriendItem> XML)."""
    user_id = _user_id(conn, message)
    rows = await ctx.storage.list_friendship(user_id)
    return compress(f"T:{await friend_list_xml(ctx, rows, user_id)}".encode())


@on_social(MessageType.FriendAdd)
async def add_friend(ctx: Context, conn: Connection, message: Message) -> bytes | str:
    """PWFriendAddReq: userId:friendId:friendName:message. Success replies T:EFAR_Success:<PWFriendItem> and sends
    the mirrored request to the other player; failures reply T:<EFriendAddResponse>."""
    f = message.fields
    if len(f) < 4 or not f[0].isdigit():
        return f"F:{FriendAddResult.UnknownError}"
    user_id = int(f[0])
    target = await ctx.storage.get_profile(int(f[1])) if f[1].isdigit() and f[1] != "0" else None
    if target is None and f[2]:
        found = await ctx.storage.find_profiles(f[2], exact=True, limit=1)
        target = found[0] if found else None

    mine = await ctx.storage.list_friends(user_id)
    existing = next((x for x in mine if target and x.friend_id == target.user_id), None)
    if target is None:
        result = FriendAddResult.UnknownPlayer
    elif target.user_id == user_id:
        result = FriendAddResult.FriendYourself
    elif existing is not None:
        result = {FriendState.Pending: FriendAddResult.AlreadyPending, FriendState.Accepted:
                  FriendAddResult.AlreadyFriend}.get(existing.state, FriendAddResult.AlreadyDenied)
    elif len(mine) >= MAX_FRIENDS:
        result = FriendAddResult.YourListFull
    elif len(await ctx.storage.list_friends(target.user_id)) >= MAX_FRIENDS:
        result = FriendAddResult.TheirListFull
    else:
        result = FriendAddResult.Success
    if result != FriendAddResult.Success:
        conn.log.info(f"friend add {user_id} -> {f[1]}/{f[2]}: {FriendAddResult.names[result]}")
        return f"T:{result}"

    now = utcnow()
    # One row, owned by the sender. The other player is shown that same row with OW = the sender,
    # which is what puts Accept on their list instead of Awaiting response.
    my_side = Friend(user_id, target.user_id, str(uuid.uuid4()), FriendState.Pending, now)
    await ctx.storage.save_friend(my_side)
    conn.log.info(f"friend request {user_id} -> {target.user_id}")
    session = ctx.sessions.get(target.user_id)
    if session is not None:
        await session.push("Social", MessageType.FriendAdd,
                           compress(f"T:{FriendAddResult.names[0]}:{await friend_xml(ctx, my_side, target.user_id)}".encode()))
    return compress(f"T:{FriendAddResult.names[0]}:{await friend_xml(ctx, my_side, user_id)}".encode())


@on_social(MessageType.FriendRespond)
async def respond_friend(ctx: Context, conn: Connection, message: Message) -> str:
    """PWFriendRespondReq: userId:friendId:accepted(0|1); reply T|F, then FriendUpdate is pushed to both players.
    A declined request is removed from both lists."""
    f = message.fields
    if len(f) < 3 or not f[0].isdigit() or not f[1].isdigit():
        return "F"
    user_id, friend_id, accepted = int(f[0]), int(f[1]), f[2] not in ("0", "F", "False", "false")
    pair = [r for r in await ctx.storage.list_friendship(user_id)
            if {r.owner_id, r.friend_id} == {user_id, friend_id}]
    if not pair:
        return "F"
    if accepted:
        keep = pair[0]
        keep.state = FriendState.Accepted
        await ctx.storage.save_friend(keep)
        for extra in pair[1:]:
            await ctx.storage.delete_friend(extra.owner_id, extra.friend_id)
        conn.log.info(f"friend {user_id} <-> {friend_id} accepted")
    else:
        for row in pair:
            await ctx.storage.delete_friend(row.owner_id, row.friend_id)
        conn.log.info(f"friend {user_id} <-> {friend_id} declined")
    await _push_update(ctx, user_id, await ctx.storage.list_friendship(user_id))
    await _push_update(ctx, friend_id, await ctx.storage.list_friendship(friend_id))
    return "T"


@on_social(MessageType.FriendRemove)
async def remove_friend(ctx: Context, conn: Connection, message: Message) -> str:
    """PWFriendRemoveReq: userId:friendId. Parser 0xBEC600: T:<friendId>; the other player gets FriendRemove
    T:<userId> pushed."""
    f = message.fields
    if len(f) < 2 or not f[0].isdigit() or not f[1].isdigit():
        return "F"
    user_id, friend_id = int(f[0]), int(f[1])
    await ctx.storage.delete_friend(user_id, friend_id)
    await ctx.storage.delete_friend(friend_id, user_id)
    session = ctx.sessions.get(friend_id)
    if session is not None:
        await session.push("Social", MessageType.FriendRemove, f"T:{user_id}")
    conn.log.info(f"friend {user_id} removed {friend_id}")
    return f"T:{friend_id}"


@on_shared(MessageType.QueryAccountIdByPlayerName)
async def account_id_by_name(ctx: Context, conn: Connection, message: Message) -> str:
    """PWQueryAccountIDByPlayerName: playerName. Parser 0xBEB6E0: T:<userId> or F."""
    found = await ctx.storage.find_profiles(message.text, exact=True, limit=1)
    return f"T:{found[0].user_id}" if found else "F"


def _search_query(body: str) -> tuple[str, bool]:
    """`Name:True|False`. True limits partial matches to people who are online. A leading user id is also accepted."""
    text = body.strip()
    if text.endswith(":True") or text.endswith(":False"):
        name, flag = text.rsplit(":", 1)
        return name.strip(), flag == "True"
    head, sep, tail = text.partition(":")
    if sep and head.isdigit():
        return tail.strip(), False
    return text, False


def _search_pair(name: str, user_id: int) -> str:
    """Parser 0xBEB4B0 splits each field on '.' and keeps it only when that yields a name and an id."""
    clean = "".join(c for c in name if c not in ".:")
    return f"{clean}.{user_id}"


@on_shared(MessageType.PlayerSearch)
async def player_search(ctx: Context, conn: Connection, message: Message) -> str:
    """PWPlayerSearch. Reply T:<exact Name.Id or empty>:<online Name.Id>.... An empty search is F.
    The client text is an exact player, or online players with a similar name."""
    text, online_only = _search_query(message.text)
    if not text:
        return "F"
    exact_rows = await ctx.storage.find_profiles(text, exact=True, limit=1)
    exact = exact_rows[0] if exact_rows and exact_rows[0].player_name else None
    if exact is None:
        account = await ctx.storage.get_account(text)
        if account is not None:
            profile = await ctx.storage.get_profile(account.user_id)
            if profile is not None and profile.player_name:
                exact = profile
    online = {s.account.user_id for s in ctx.sessions.all()}
    partial = [_search_pair(p.player_name, p.user_id)
               for p in await ctx.storage.find_profiles(text, exact=False, limit=20)
               if p.player_name and (not online_only or p.user_id in online)
               and (exact is None or p.user_id != exact.user_id)]
    if exact is None and not partial:
        return "F"
    exact_field = _search_pair(exact.player_name, exact.user_id) if exact else ""
    return ":".join(["T", exact_field, *partial])


import re

_SPOOF_TAG = re.compile(r"^\s*(?:\[(?:official|community)\]\s*)+", re.IGNORECASE)


def _clean(value: str) -> str:
    """Server list fields are ':' separated and properties ',' / '=' separated."""
    return "".join(c for c in value if c not in ":,=")


def _strip_tier_tag(name: str) -> str:
    """Strips any node-supplied [OFFICIAL] / [COMMUNITY] prefix so the Main Server tag is authoritative."""
    cleaned = _SPOOF_TAG.sub("", name or "").strip()
    return cleaned or "BLR Server"


# Non-mutated FoxGameSettingsCommon.SetToDefaults() baseline. OnlineSubsystemPW (0xBF7A29) instantiates
# FoxGameSettingsCommon via StaticConstructObject without calling SetToDefaults(), leaving every property 0;
# without MT=97945 (GetDefaultMutatorSetting) and PST/TST/PMX=-1, bPBDisabled is True and Community servers
# display ~15 bogus mutator warnings ("NoPersonalTickets", "Health: 0%", "GoalScore: 0", etc.).
_DEFAULT_SERVER_SETTINGS = (
    "MT=97945,NS=1,PST=-1,TST=-1,PMX=-1,GSM=1,HM=1,STM=1,"
    "XPMult=1,GPMult=1,CPMult=1,AXM=1,AGP=1,ACP=1"
)


@on_super(MessageType.QueryServers)
async def servers(ctx: Context, conn: Connection, message: Message) -> bytes:
    """Request '*'. Reply parser 0xBF68E0: T then per server id:host:port:players:max:password:owner:properties,
    where properties are k=v pairs (Default__FoxGameSettingsCommon.PropertyMappings names) and MapIndex / GameIndex
    index the client's map and game mode providers.

    Official vs Community is determined strictly by `s.link.node.tier` on this Main Server:
    - Official (`tier == "official"`): `ST=0` (Trophy icon / Official filter) + `ServerPrefix=[OFFICIAL]`
    - Community (`tier != "official"`): `ST=2` (Star icon / Custom filter) + `ServerPrefix=[COMMUNITY]`
    """
    entries = []
    for s in ctx.nodes.servers():
        if s.row.state != "running" or not s.host:
            continue
        game_map, mode = catalog.find_map(s.row.map), catalog.find_mode(s.row.game_mode)
        name = _clean(_strip_tier_tag(s.row.name))
        owner = _clean(s.link.node.name)
        is_official = getattr(s.link.node, "tier", "community") == "official"
        server_type = 0 if is_official else 2
        prefix = "[OFFICIAL]" if is_official else "[COMMUNITY]"
        map_ids = [found.index for item in (s.maps or ([s.row.map] if s.row.map else []))
                   if (found := catalog.find_map(item))]
        mode_ids = [found.index for item in (s.modes or ([s.row.game_mode] if s.row.game_mode else []))
                    if (found := catalog.find_mode(item))]
        if not map_ids and game_map:
            map_ids = [game_map.index]
        if not mode_ids and mode:
            mode_ids = [mode.index]
        game_state = int(s.flow.get("game_status") or 0)
        remaining = s.flow.get("remaining_time")
        if remaining is not None and game_state in (2, 3):
            extra = f",GameState={game_state},TimeRemaining={max(0, int(remaining))}"
        elif game_state in (1, 4):
            extra = f",GameState={game_state}"
        else:
            extra = ""
        props = (f"MapIndex={game_map.index if game_map else 0},GameIndex={mode.index if mode else 1},"
                 f"ST={server_type},ServerPrefix={prefix},"
                 f"ServerName={name},ServerID={s.row.server_id},OwnerName={owner},"
                 f"MaxPlayers={s.row.max_players},{_DEFAULT_SERVER_SETTINGS}{extra},"
                 f"{playlist_properties(map_ids, mode_ids)}")
        entries.append(f"{s.row.server_id}:{s.host}:{s.row.port}:{s.row.players}:{s.row.max_players}:"
                       f"{'true' if s.row.has_password else 'false'}:{owner}:{props}")
    return compress(":".join(["T", *entries]).encode("utf-8"))


@on_super(MessageType.PremiumServerQuery)
async def premium_servers(ctx: Context, conn: Connection, message: Message) -> bytes:
    """PWPremiumServerQueryUserReq: ownerId. Replies the owner's List<PremiumMatchItem>; private servers are not
    supported, so always empty."""
    return compress(b'T:<?xml version="1.0"?><ArrayOfPremiumMatchItem />')


# Chat, whisper, and admin handlers share this module's social table.
from . import chat as _chat  # noqa: E402,F401
