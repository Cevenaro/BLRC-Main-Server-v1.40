"""In-memory social chat rooms, whispers, and admin broadcasts.

Wire formats were checked against BLR.exe v1.40:

- Chat (41) push parser `0xbeb760`: body must start with `T` and split into at least 3 colon
  tokens. Token 1 is the channel, token 2 is the sender, and tokens from index 3 are joined
  back with colons as the text. The sender is one of the listeners, so the handler does not
  also return a reply.
- Join (139) result parser `0xbeb880`: success is exactly `T:<id>:<name>` (3 tokens). `F` is a
  parsed failure. The send at `0xbdda90` waits for that reply.
- Leave (140) send `0xbdddd0` does not register a result waiter.
- Chat list (79) result parser `0xbeb970`: `T` plus at least one more token. The tail from
  token 1 (`count:Name:ID:...`) is what the channel list reads. Retail lists the caller's
  subscriptions, each `Name:ID` followed by a colon.
- Whisper (67) parser `0xbebdc0`: `T:<sender>:<text>` with later colons kept in the text.
  `F` is a parsed failure. The send at `0xbde4b0` does not wait, so a delivered whisper is
  pushed only to the target.
- Admin (83) parser `0xbebc90`: `T:<0|1>:<text>`. Token 1 is major when it is `1`. A body
  that does not start with `T` is dropped by the client.
"""
from __future__ import annotations

from ..net.tcp import Connection
from ..protocol import Message, MessageType
from .base import Context
from .game import on_social

CM_GLOBAL = 0
CM_LOBBY = 1
CM_TEAM = 2
CM_CLAN = 3
CM_PARTY = 4
CM_WHISPER = 5
CM_HELP = 6
CM_MAX = 7

# ProfileFlag.PF_Developer is bit 4. PWPlayerInfo copies Unlocks & 16 into IsDeveloper,
# and PWAdminMessage rejects a player who is not a developer. friend_xml uses the same bit.
DEVELOPER_BIT = 16
NAME_LIMIT = 32
ROOM_ID_LIMIT = 65535

_IGNORED_CHANNELS = frozenset({CM_LOBBY, CM_TEAM, CM_PARTY})


class ChatRoom:
    def __init__(self, room_id: int, name: str, persistent: bool) -> None:
        self.room_id = room_id
        self.name = name
        self.persistent = persistent
        self.listeners: dict[int, Connection] = {}


class ChatHub:
    """Global and Help stay up with nobody in them. Every other room closes when it empties."""

    def __init__(self) -> None:
        self.rooms: dict[int, ChatRoom] = {}
        self._order: dict[int, list[int]] = {}
        self._next = CM_MAX
        self.rooms[CM_GLOBAL] = ChatRoom(CM_GLOBAL, "Global", True)
        self.rooms[CM_HELP] = ChatRoom(CM_HELP, "Help", True)

    def room_by_name(self, name: str) -> ChatRoom | None:
        key = name.lower()
        for room in self.rooms.values():
            if room.name.lower() == key:
                return room
        return None

    def create(self, name: str) -> ChatRoom | None:
        room_id = self._allocate()
        if room_id is None:
            return None
        room = ChatRoom(room_id, name, False)
        self.rooms[room_id] = room
        return room

    def join(self, conn: Connection, room_id: int) -> ChatRoom | None:
        room = self.rooms.get(room_id)
        session = conn.session
        if room is None or session is None:
            return None
        uid = session.account.user_id
        room.listeners[uid] = conn
        order = self._order.setdefault(uid, [])
        if room_id not in order:
            order.append(room_id)
        return room

    def leave(self, conn: Connection, room_id: int) -> None:
        session = conn.session
        if session is None:
            return
        self._remove(session.account.user_id, room_id, conn)

    def drop_connection(self, conn: Connection) -> None:
        """Drops this socket only. A replacement Social login keeps the rooms it already joined."""
        if conn.session is None:
            for room in list(self.rooms.values()):
                for uid, listener in list(room.listeners.items()):
                    if listener is conn:
                        self._remove(uid, room.room_id, conn)
            return
        uid = conn.session.account.user_id
        for room in list(self.rooms.values()):
            if room.listeners.get(uid) is conn:
                self._remove(uid, room.room_id, conn)

    def subscriptions(self, conn: Connection) -> list[ChatRoom]:
        session = conn.session
        if session is None:
            return []
        uid = session.account.user_id
        rooms = []
        for room_id in self._order.get(uid, []):
            room = self.rooms.get(room_id)
            if room is not None and room.listeners.get(uid) is conn:
                rooms.append(room)
        return rooms

    def listeners(self, room_id: int) -> list[Connection]:
        room = self.rooms.get(room_id)
        if room is None:
            return []
        live = []
        for uid, conn in list(room.listeners.items()):
            if _attached(conn, uid):
                live.append(conn)
            else:
                self._remove(uid, room_id, conn)
        return live

    def _remove(self, uid: int, room_id: int, conn: Connection) -> None:
        room = self.rooms.get(room_id)
        if room is None or room.listeners.get(uid) is not conn:
            return
        del room.listeners[uid]
        order = self._order.get(uid)
        if order and room_id in order and uid not in room.listeners:
            order.remove(room_id)
            if not order:
                del self._order[uid]
        if not room.persistent and not room.listeners:
            del self.rooms[room_id]

    def _allocate(self) -> int | None:
        for _ in range(ROOM_ID_LIMIT):
            if self._next < CM_MAX or self._next > ROOM_ID_LIMIT:
                self._next = CM_MAX
            room_id = self._next
            self._next += 1
            if room_id not in self.rooms:
                return room_id
        return None


def channel_name(raw: str) -> str | None:
    """Room names are one colon-delimited token. Colons are stripped, then the name is trimmed."""
    name = raw.replace(":", "").strip()
    if not name or len(name) > NAME_LIMIT:
        return None
    return name


def on_social_disconnected(ctx: Context, conn: Connection) -> None:
    ctx.chat.drop_connection(conn)


def _attached(conn: Connection, uid: int) -> bool:
    session = conn.session
    if session is None or session.account.user_id != uid:
        return False
    if session.connections.get(conn.role) is not conn:
        return False
    return not conn.writer.is_closing()


async def _deliver(conn: Connection, msg_type: int, body: str) -> bool:
    try:
        await conn.send(msg_type, body)
    except Exception:
        conn.log.debug("chat push failed", exc_info=True)
        return False
    return True


async def _speaker(ctx: Context, conn: Connection) -> str:
    account = conn.session.account
    profile = await ctx.storage.get_profile(account.user_id)
    name = profile.player_name if profile is not None else ""
    name = name.replace(":", "").strip()
    if not name:
        name = account.name.replace(":", "").strip()
    return name or "player"


async def _may_admin(ctx: Context, conn: Connection) -> bool:
    account = conn.session.account
    if ctx.is_server(account):
        return True
    profile = await ctx.storage.get_profile(account.user_id)
    return profile is not None and bool(profile.unlocks & DEVELOPER_BIT)


async def _resolve_player(ctx: Context, ident: str) -> int | None:
    """A non-zero number is a user id (PWAdminMessage). Anything else is a player name."""
    ident = ident.strip()
    if not ident:
        return None
    if ident.isdigit() and int(ident) != 0:
        account = await ctx.storage.get_account_by_id(int(ident))
        return account.user_id if account is not None else None
    rows = await ctx.storage.find_profiles(ident, exact=True, limit=1)
    return rows[0].user_id if rows and rows[0].player_name else None


async def announce(ctx: Context, content: str, *, major: bool = False, user_id: int | None = None) -> int:
    """Pushes an admin line to every Social socket, or to one user. Returns how many were written."""
    body = f"T:{1 if major else 0}:{content}"
    if user_id is None:
        targets = [session.connections.get("Social") for session in ctx.sessions.all()]
    else:
        session = ctx.sessions.get(user_id)
        targets = [session.connections.get("Social")] if session is not None else []
    sent = 0
    for conn in targets:
        if conn is None or conn.writer.is_closing():
            continue
        if await _deliver(conn, MessageType.AdminMessage, body):
            sent += 1
        else:
            ctx.chat.drop_connection(conn)
    return sent


async def _clan_chat(ctx: Context, conn: Connection, body: str) -> None:
    membership = await ctx.storage.get_user_clan(conn.session.account.user_id)
    if membership is None:
        return
    clan, _rank = membership
    for member_id, _rank in await ctx.storage.list_clan_members(clan.clan_id):
        session = ctx.sessions.get(member_id)
        listener = session.connections.get("Social") if session is not None else None
        if listener is None or listener.writer.is_closing():
            continue
        if not await _deliver(listener, MessageType.Chat, body):
            ctx.chat.drop_connection(listener)


@on_social(MessageType.Chat)
async def chat(ctx: Context, conn: Connection, message: Message) -> None:
    """PWChat. `<channel>:<text>` with any later colons left in the text."""
    if conn.session is None:
        return None
    channel_text, sep, content = message.text.partition(":")
    if sep != ":" or content == "":
        return None
    try:
        channel_id = int(channel_text)
    except ValueError:
        return None
    if channel_id in _IGNORED_CHANNELS:
        return None
    body = f"T:{channel_id}:{await _speaker(ctx, conn)}:{content}"
    if channel_id == CM_CLAN:
        await _clan_chat(ctx, conn, body)
        return None
    for listener in ctx.chat.listeners(channel_id):
        if not await _deliver(listener, MessageType.Chat, body):
            ctx.chat.drop_connection(listener)
    return None


@on_social(MessageType.JoinChatChannel)
async def join_channel(ctx: Context, conn: Connection, message: Message) -> str:
    """PWJoinChatChannel. `-1:<name>` finds or creates a room; any other id joins that room."""
    if conn.session is None:
        return "F"
    channel_text, sep, raw_name = message.text.partition(":")
    if sep != ":":
        return "F"
    try:
        channel_id = int(channel_text)
    except ValueError:
        return "F"
    hub: ChatHub = ctx.chat
    if channel_id == -1:
        name = channel_name(raw_name)
        if name is None:
            return "F"
        room = hub.room_by_name(name)
        if room is None:
            room = hub.create(name)
        if room is None:
            return "F"
    else:
        room = hub.rooms.get(channel_id)
        if room is None:
            return "F"
    hub.join(conn, room.room_id)
    return f"T:{room.room_id}:{room.name}"


@on_social(MessageType.LeaveChatChannel)
async def leave_channel(ctx: Context, conn: Connection, message: Message) -> None:
    """PWLeaveChatChannel. The client does not wait for a reply."""
    if conn.session is None:
        return None
    try:
        channel_id = int(message.text)
    except ValueError:
        return None
    ctx.chat.leave(conn, channel_id)
    return None


@on_social(MessageType.ChatList)
async def chat_list(ctx: Context, conn: Connection, message: Message) -> str:
    """PWChatList. Subscriptions only, in join order: `T:<count>:<name>:<id>:...`."""
    rooms = ctx.chat.subscriptions(conn)
    body = ":".join(f"{room.name}:{room.room_id}" for room in rooms)
    if rooms:
        body += ":"
    return f"T:{len(rooms)}:{body}"


@on_social(MessageType.PlayerWhisper)
async def whisper(ctx: Context, conn: Connection, message: Message) -> str | None:
    """PWPlayerWhisper. Online targets are pushed the line. The sender is not echoed."""
    if conn.session is None:
        return "F"
    target_name, sep, content = message.text.partition(":")
    if sep != ":" or target_name == "" or content == "":
        return "F"
    rows = await ctx.storage.find_profiles(target_name, exact=True, limit=1)
    profile = rows[0] if rows and rows[0].player_name else None
    session = ctx.sessions.get(profile.user_id) if profile is not None else None
    listener = session.connections.get("Social") if session is not None else None
    if listener is None or listener.writer.is_closing():
        return "F"
    if not await _deliver(listener, MessageType.PlayerWhisper, f"T:{await _speaker(ctx, conn)}:{content}"):
        ctx.chat.drop_connection(listener)
        return "F"
    return None


@on_social(MessageType.AdminMessage)
async def admin_message(ctx: Context, conn: Connection, message: Message) -> str | None:
    """PWAdminMessage. Players need the developer bit or a server account. No ack on success."""
    if conn.session is None or not await _may_admin(ctx, conn):
        return "F"
    parts = message.text.split(":", 3)
    if len(parts) < 4 or parts[0] not in ("0", "1") or parts[1] not in ("0", "1") or parts[3] == "":
        return "F"
    major = parts[1] == "1"
    if parts[0] == "0":
        await announce(ctx, parts[3], major=major)
        return None
    uid = await _resolve_player(ctx, parts[2])
    if uid is None:
        return "F"
    sent = await announce(ctx, parts[3], major=major, user_id=uid)
    return None if sent else "F"
