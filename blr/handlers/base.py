from __future__ import annotations

from dataclasses import dataclass, field
from typing import Awaitable, Callable

from ..config import Config
from ..net.session import SessionRegistry
from ..nodes.registry import Registry
from ..net.tcp import Connection
from ..protocol import Message, MessageType, describe
from ..storage import Storage
from ..storage.base import Account

HANDSHAKE = b"B7r!"

Reply = str | bytes | None
HandlerFunc = Callable[["Context", Connection, Message], Awaitable[Reply]]

# Messages a connection may send before it has logged in. Everything else needs a session.
PRE_LOGIN = frozenset({MessageType.Hello, MessageType.Heartbeat, MessageType.Login, MessageType.Logout,
                       MessageType.QueryServerAvailability, MessageType.CheckLoginQueue})

# Messages whose first field is the acting user's id and which read or change that user's private data. A normal
# session may only name itself.
OWN_DATA = frozenset({
    MessageType.QueryProfile, MessageType.WriteProfile, MessageType.QuerySkills, MessageType.UpdateSkills,
    MessageType.PlayerNameValidate, MessageType.ChangeName, MessageType.CreateCharacter, MessageType.GenderChange,
    MessageType.ToggleProfileFlag, MessageType.QueryAllFunds, MessageType.GPQuery, MessageType.ZPQuery,
    MessageType.QueryInventory, MessageType.PurchaseItem, MessageType.ActivateItem, MessageType.InventoryRenew,
    MessageType.InventoryDestroy, MessageType.QueryStoreUser, MessageType.MailQueryUser, MessageType.MailCreate,
    MessageType.MailMarkRead, MessageType.MailDestroy, MessageType.MailReceiveItems, MessageType.FriendQuery,
    MessageType.FriendAdd, MessageType.FriendRespond, MessageType.FriendRemove,
})

# Reads a game server (a server account) may make for any player: the data it needs to let someone spawn.
SERVER_READS = frozenset({MessageType.QueryInventory, MessageType.QueryProfile, MessageType.QuerySkills,
                          MessageType.QueryAllFunds})

# Messages that only a game server ever sent in the PW protocol (match reports, XP and currency grants). Refused
# unless `allow_server_messages` is on and the caller is a server account.
SERVER_ONLY = frozenset({MessageType.WriteStats, MessageType.AddExperience, MessageType.GPAdd, MessageType.GPRemove,
                         MessageType.ZPAdd, MessageType.ZPRemove})

LOGIN_WAIT_LIMIT = 16   # requests held while waiting for the Login that the client sends right behind them
PENDING_LIMIT = 32      # requests held while waiting for Hello


@dataclass
class Context:
    config: Config
    storage: Storage
    sessions: SessionRegistry
    nodes: Registry = field(default_factory=Registry)
    # One chat router per process. Filled in __post_init__ so this module does not import the handlers.
    chat: object = None

    def __post_init__(self) -> None:
        if self.chat is None:
            from .chat import ChatHub
            self.chat = ChatHub()

    def is_server(self, account: Account) -> bool:
        return account.name.lower() in self.config.server_accounts


def request_user(message: Message) -> int | None:
    """The user id in a request's first field, None when it is not a plain non-negative number."""
    head = message.raw.split(b":", 1)[0]
    return int(head) if head.isdigit() and len(head) < 19 else None


class RoleHandler:
    """One PW server role (auth, item, super, social).

    Handlers return the reply body, which is sent back with the request's message type;
    returning None sends nothing. Mirrors PWConnectionTCPServer: messages that arrive before the
    Hello handshake are queued. Messages other than PRE_LOGIN ones need a logged-in session (the client sends a
    few requests right before its Login, so they are queued until it arrives) and are checked by `_authorize`.
    """

    def __init__(self, name: str, ctx: Context, *tables: dict[int, HandlerFunc]):
        self.name = name
        self.ctx = ctx
        self.table: dict[int, HandlerFunc] = {}
        for t in tables:
            self.table.update(t)
        self.on_disconnect_hooks: list[Callable[[Context, Connection], None]] = []

    async def handle(self, conn: Connection, message: Message) -> None:
        if self.ctx.config.log_messages:
            conn.log.debug(f"<- {describe(message.type)} {preview(message, self.name)}")

        if message.type == MessageType.Hello:
            if message.raw != HANDSHAKE:
                conn.log.warning("unexpected handshake payload, accepting anyway")
            conn.handshaken = True
            await conn.send(MessageType.Hello, "T")
            queued, conn.pending = conn.pending, []
            for m in queued:
                await self._dispatch(conn, m)
            return

        if not conn.handshaken:
            if len(conn.pending) >= PENDING_LIMIT:
                conn.log.warning("too many messages before handshake, closing")
                conn.close()
                return
            conn.log.warning(f"{describe(message.type)} before handshake, queued")
            conn.pending.append(message)
            return

        await self._dispatch(conn, message)

    def _authorize(self, conn: Connection, message: Message) -> bool:
        """True when the logged-in session may send this message."""
        session = conn.session
        assert session is not None
        server = self.ctx.is_server(session.account)
        kind = message.kind
        if kind in SERVER_ONLY:
            return server and self.ctx.config.allow_server_messages
        if kind in OWN_DATA:
            uid = request_user(message)
            if uid is None or uid == session.account.user_id:
                return True
            return server and kind in SERVER_READS
        return True

    async def _dispatch(self, conn: Connection, message: Message) -> None:
        if message.type == MessageType.Heartbeat:
            return
        func = self.table.get(message.type)
        if func is None:
            conn.log.warning(f"unhandled {describe(message.type)}: {preview(message, self.name)}")
            return
        if message.type not in PRE_LOGIN:
            if conn.session is None:
                if len(conn.login_wait) < LOGIN_WAIT_LIMIT:
                    conn.log.debug(f"{describe(message.type)} before login, queued")
                    conn.login_wait.append(message)
                else:
                    conn.log.warning(f"DENY {describe(message.type)}: not logged in")
                    await conn.send(message.type, "F")
                return
            if not self._authorize(conn, message):
                conn.log.warning(f"DENY {describe(message.type)} for {conn.session.account.name} "
                                 f"({conn.session.account.user_id}): {preview(message, self.name, 80)}")
                await conn.send(message.type, "F")
                return
        reply = await func(self.ctx, conn, message)
        if reply is not None:
            if self.ctx.config.log_messages:
                shown = reply if isinstance(reply, str) else f"<{len(reply)} bytes>"
                conn.log.debug(f"-> {describe(message.type)} {shown[:300]}")
            await conn.send(message.type, reply)
        if message.type == MessageType.Login and conn.session is not None and conn.login_wait:
            queued, conn.login_wait = conn.login_wait, []
            for m in queued:
                await self._dispatch(conn, m)
        elif message.type == MessageType.Login and conn.session is None:
            conn.login_wait.clear()

    def on_disconnected(self, conn: Connection) -> None:
        session = conn.session
        if session is not None and session.connections.get(conn.role) is conn:
            del session.connections[conn.role]
        for hook in self.on_disconnect_hooks:
            hook(self.ctx, conn)


def table() -> tuple[dict[int, HandlerFunc], Callable[[MessageType], Callable[[HandlerFunc], HandlerFunc]]]:
    """Creates a dispatch table and its registration decorator."""
    entries: dict[int, HandlerFunc] = {}

    def on(msg_type: MessageType) -> Callable[[HandlerFunc], HandlerFunc]:
        def register(func: HandlerFunc) -> HandlerFunc:
            entries[int(msg_type)] = func
            return func
        return register

    return entries, on


def preview(message: Message, role: str = "", limit: int = 300) -> str:
    """Log text of a message. Credentials are masked by schema: an Auth Login is account:password:token:..., so
    fields 1 and 2 are hidden whatever the account name looks like."""
    raw = message.raw
    if message.type == MessageType.Login and role == "Auth":
        fields = message.text.split(":")
        for i in (1, 2):
            if i < len(fields) and fields[i]:
                fields[i] = "*" * len(fields[i])
        text = ":".join(fields)
    else:
        text = raw.decode("utf-8", "replace")
    text = "".join(c if c.isprintable() else "." for c in text)
    return text if len(text) <= limit else text[:limit] + f"... ({len(raw)} bytes)"
