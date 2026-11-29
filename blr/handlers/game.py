"""Item, super and social server messages.

Reply formats start from PWAPICommon v0.982 (Crash Data) and are checked against the v1.40
client's reply parsers (address noted per handler).
"""
from __future__ import annotations

from ..net.tcp import Connection
from ..protocol import Message, MessageType, compress
from ..storage.base import NameTaken, Profile, utcnow
from .base import Context, table
from .session import user_id_login

shared, on_shared = table()
item, on_item = table()
super_, on_super = table()
social, on_social = table()

SKILL_BYTES = 20


def _split(raw: bytes, count: int) -> tuple[list[str], bytes]:
    """Splits the first `count` ':'-separated text fields off a body, returning them and the remaining bytes."""
    parts = raw.split(b":", count)
    if len(parts) <= count:
        return [p.decode("utf-8", "replace") for p in parts], b""
    return [p.decode("utf-8", "replace") for p in parts[:count]], parts[count]


def _target_id(conn: Connection, message: Message) -> int:
    """The user a request names (first field), for lookups of public data such as another player's name or stats."""
    fields = message.fields
    if fields and fields[0].isdigit():
        return int(fields[0])
    return conn.session.account.user_id if conn.session else 0


def _user_id(conn: Connection, message: Message) -> int:
    """The user whose private data a request acts on. A player session always acts on itself (RoleHandler also
    refuses requests naming someone else); only a server account may name another player, to read what it needs to
    let that player spawn."""
    session = conn.session
    if session is not None and not conn.handler.ctx.is_server(session.account):
        return session.account.user_id
    return _target_id(conn, message)


def new_profile(ctx: Context, user_id: int) -> Profile:
    return Profile(user_id=user_id, skills=bytes(SKILL_BYTES), experience=ctx.config.starting_experience)


async def ensure_profile(ctx: Context, user_id: int) -> tuple[Profile, bool]:
    """The user's profile, created with the starting values when missing (atomically: concurrent first requests
    cannot overwrite each other's data)."""
    return await ctx.storage.get_or_create_profile(user_id, new_profile(ctx, user_id))


@on_shared(MessageType.Login)
async def login(ctx: Context, conn: Connection, message: Message) -> str:
    return await user_id_login(ctx, conn, message)


@on_item(MessageType.QueryProfile)
async def query_profile(ctx: Context, conn: Connection, message: Message) -> bytes:
    """Parser 0xBF08C0: >7 fields T:name:xp:True|False:unlocks:title:badge: then the raw profile blob.
    A blank name makes the client ask for one (first login)."""
    user_id = _user_id(conn, message)
    profile, created = await ensure_profile(ctx, user_id)
    if created:
        conn.log.info(f"created empty profile for {user_id}")
    head = (f"T:{profile.player_name}:{profile.experience}:{'True' if profile.is_female else 'False'}:"
            f"{profile.unlocks}:{profile.title}:{profile.badge}:")
    return compress(head.encode("utf-8") + profile.profile_data)


async def basic_profile_reply(ctx: Context, user_id: int) -> bytes | str:
    """Reply body of QueryBasicProfile (also what a node's join ticket carries for its game server)."""
    profile = await ctx.storage.get_profile(user_id)
    if profile is None:
        return f"F:{user_id}"
    return compress(f"T:{user_id}:{profile.player_name}:{profile.experience}:"
                    f"{'True' if profile.is_female else 'False'}:{profile.badge}:{profile.title}:"
                    f"{profile.last_seen.strftime('%Y-%m-%dT%H:%M:%S')}".encode("utf-8"))


@on_item(MessageType.QueryBasicProfile)
async def query_basic_profile(ctx: Context, conn: Connection, message: Message) -> bytes | str:
    """PWProfileQueryBasicReq: request userId; reply T:userId:name:xp:True|False:badge:title:lastSeen."""
    return await basic_profile_reply(ctx, _target_id(conn, message))


@on_item(MessageType.WriteProfile)
async def write_profile(ctx: Context, conn: Connection, message: Message) -> str:
    """PWWriteProfileReq: userId:title:badge: then the blob. Generic T/F parser 0xBCBD60."""
    (uid, title, badge), blob = _split(message.raw, 3)
    if not uid.isdigit():
        return "F"
    profile, _ = await ensure_profile(ctx, int(uid))
    fields = {"profile_data": blob, "last_seen": utcnow()}
    if title.lstrip("-").isdigit():
        fields["title"] = int(title)
    if badge.lstrip("-").isdigit():
        fields["badge"] = int(badge)
    await ctx.storage.update_profile(int(uid), **fields)
    conn.log.info(f"profile blob saved for {uid}: {len(blob)} bytes, title={fields.get('title', profile.title)} "
                  f"badge={fields.get('badge', profile.badge)}")
    return "T"


@on_item(MessageType.QuerySkills)
async def query_skills(ctx: Context, conn: Connection, message: Message) -> bytes:
    """Parser 0xBF1130: T:userId: followed by exactly 20 bytes of skill data."""
    user_id = _user_id(conn, message)
    profile, _ = await ensure_profile(ctx, user_id)
    skills = (profile.skills or b"")[:SKILL_BYTES].ljust(SKILL_BYTES, b"\0")
    return f"T:{user_id}:".encode() + skills


@on_item(MessageType.UpdateSkills)
async def update_skills(ctx: Context, conn: Connection, message: Message) -> str:
    """PWUpdateSkillsReq: userId: then the skill bytes. Generic T/F parser."""
    (uid,), blob = _split(message.raw, 1)
    if not uid.isdigit():
        return "F"
    await ensure_profile(ctx, int(uid))
    await ctx.storage.update_profile(int(uid), skills=blob[:SKILL_BYTES].ljust(SKILL_BYTES, b"\0"))
    return "T"


class ProfileFlag:
    """PWAPICommon ProfileFlag: bit index into the profile's unlocks field."""
    CreatedCharacter, TrainingComplete, InitialLoginComplete = 0, 1, 2


NAME_INVALID_CHARS = set("'\"<>:,|")
NAME_VALID, NAME_INVALID_CHARS_REASON, NAME_IN_USE = 0, 1, 2


async def _name_problem(ctx: Context, user_id: int, name: str) -> int:
    """PWValidatePlayerName.EInvalidReason."""
    if not name.strip() or len(name) > 32 or any(c in NAME_INVALID_CHARS or not c.isprintable() for c in name):
        return NAME_INVALID_CHARS_REASON
    if await ctx.storage.player_name_taken(name, user_id):
        return NAME_IN_USE
    return NAME_VALID


@on_item(MessageType.PlayerNameValidate)
async def validate_name(ctx: Context, conn: Connection, message: Message) -> str:
    """Request userId:name. Parser 0xBF01E0 (after T/F): userId:reason."""
    uid, _, name = message.text.partition(":")
    reason = await _name_problem(ctx, int(uid) if uid.isdigit() else 0, name)
    conn.log.info(f"validate name '{name}': {reason}")
    return f"{'T' if reason == NAME_VALID else 'F'}:{uid}:{reason}"


async def _set_name(ctx: Context, conn: Connection, uid: str, name: str, gender: str | None = None) -> bool:
    if not uid.isdigit() or await _name_problem(ctx, int(uid), name) != NAME_VALID:
        conn.log.warning(f"name '{name}' rejected for {uid}")
        return False
    await ensure_profile(ctx, int(uid))
    fields: dict = {"player_name": name}
    if gender is not None:
        # PWCreateCharacter: name, gender, then PF_CreatedCharacter so the client stops showing Register Agent.
        fields["is_female"] = gender.lower() in ("t", "true", "1")
        fields["unlocks_or"] = 1 << ProfileFlag.CreatedCharacter
    try:
        await ctx.storage.update_profile(int(uid), **fields)  # the unique name index decides races
    except NameTaken:
        conn.log.warning(f"name '{name}' taken meanwhile for {uid}")
        return False
    conn.log.info(f"player name for {uid} set to '{name}'" + (f", female={fields['is_female']}" if gender else ""))
    return True


@on_item(MessageType.ChangeName)
async def change_name(ctx: Context, conn: Connection, message: Message) -> str:
    """Request userId:name. Parser 0xBF0410: T:<name>."""
    uid, _, name = message.text.partition(":")
    return f"T:{name}" if await _set_name(ctx, conn, uid, name) else "F"


@on_item(MessageType.CreateCharacter)
async def create_character(ctx: Context, conn: Connection, message: Message) -> str:
    """Request userId:name:gender. Parser 0xBF1300 (after T/F): name:gender, female when gender == 'T'."""
    fields = message.fields
    if len(fields) < 3:
        return "F"
    uid, name, gender = fields[0], fields[1], fields[2]
    return f"T:{name}:{gender}" if await _set_name(ctx, conn, uid, name, gender) else "F"


@on_item(MessageType.GenderChange)
async def gender_change(ctx: Context, conn: Connection, message: Message) -> str:
    """Request userId:gender. Generic T/F parser 0xBCBD60."""
    fields = message.fields
    if len(fields) < 2 or not fields[0].isdigit():
        return "F"
    await ensure_profile(ctx, int(fields[0]))
    await ctx.storage.update_profile(int(fields[0]), is_female=fields[1].lower() in ("t", "true", "1"))
    return "T"


@on_item(MessageType.ToggleProfileFlag)
async def toggle_profile_flag(ctx: Context, conn: Connection, message: Message) -> str:
    """Request userId:flag. Parser 0xBF00D0 (after T/F): userId:flag. Flags are bits of the profile's unlocks
    field (SP_Account_Set_Unlock_Bit), e.g. tutorials seen."""
    fields = message.fields
    if len(fields) < 2 or not fields[0].isdigit() or not fields[1].isdigit() or int(fields[1]) >= 31:
        return "F"
    await ensure_profile(ctx, int(fields[0]))
    await ctx.storage.update_profile(int(fields[0]), unlocks_or=1 << int(fields[1]))
    return f"T:{fields[0]}:{fields[1]}"


@on_item(MessageType.ClientLog)
async def client_log(ctx: Context, conn: Connection, message: Message) -> str:
    """UI telemetry such as 'userId:ButtonClick ButtonID=...'."""
    conn.log.info(f"client: {message.text.partition(':')[2]}")
    return "T"


@on_item(MessageType.ReadFile)
async def read_file(ctx: Context, conn: Connection, message: Message) -> bytes:
    """Parser 0xBF1400: T:<file>:<data>. The client asks for FoxMenuUI.INT, FoxGame.INT, Unlocks.INT,
    FoxUnlocks.ini and DefaultPublisher.INT (server-side patches); files in data/files/ are served as-is."""
    fields = message.fields
    name = fields[1] if len(fields) > 1 else ""
    path = ctx.config.resolve("data/files") / name
    data = path.read_bytes() if name and "/" not in name and "\\" not in name and path.is_file() else b""
    if data:
        conn.log.info(f"serving {name} ({len(data)} bytes)")
    return compress(f"T:{name}:".encode() + data)


@on_item(MessageType.QueryAllFunds)
async def query_funds(ctx: Context, conn: Connection, message: Message) -> str:
    """Parser 0xBF05A0: exactly 4 fields T:userId:ZP:GP (PWQueryAllFundReq)."""
    user_id = _user_id(conn, message)
    funds = await ctx.storage.get_funds(user_id)
    if funds is None:
        funds = await ctx.storage.adjust_funds(user_id, 0, 0, (ctx.config.starting_gp, ctx.config.starting_zp))
    gp, zp = funds
    return f"T:{user_id}:{zp}:{gp}"
