"""Auth server (US / AU port 9000, TCP + UDP)."""
from __future__ import annotations

import time
from collections import deque
from enum import IntEnum

from .. import log, passwords
from ..net.session import Session
from ..net.tcp import Connection
from ..protocol import Message, MessageType
from ..storage.base import utcnow
from .base import Context, table

handlers, on = table()


class LoginStatus(IntEnum):
    """EOnlineServerConnectionStatus."""
    NotConnected = 0
    Connected = 1
    UnknownError = 2
    ServiceFailure = 3
    ServiceUnavailable = 4
    UpdateRequired = 5
    ServerMaintenance = 6
    DuplicateLogin = 7
    InvalidUser = 8
    Banned = 9


def login_reply(ok: bool, status: LoginStatus, user_id: int = 0, user_type: int = 0, online: int = 0, name: str = "") -> str:
    """BLR.exe v1.40 (0xBEFBA0) requires exactly 6 fields:
    T/F : user type : status : user id (int64) : players online : player name.
    Fields 1 and 4 are read as ints; their meaning is inferred from PWLoginRequest v0.982.
    """
    return f"{'T' if ok else 'F'}:{user_type}:{int(status)}:{user_id}:{online}:{name.replace(':', '')}"


_failures: dict[str, deque[float]] = {}


def _throttled(ctx: Context, ip: str) -> bool:
    """True when this address already failed login_attempts times within login_window seconds."""
    attempts = _failures.get(ip)
    if not attempts:
        return False
    cutoff = time.monotonic() - ctx.config.login_window
    while attempts and attempts[0] < cutoff:
        attempts.popleft()
    if not attempts:
        del _failures[ip]
        return False
    return len(attempts) >= ctx.config.login_attempts


def _record_failure(ip: str) -> None:
    _failures.setdefault(ip, deque()).append(time.monotonic())


def _field(fields: list[str], i: int) -> str:
    return fields[i] if i < len(fields) else ""


@on(MessageType.Login)
async def login(ctx: Context, conn: Connection, message: Message) -> str:
    # BLR.exe v1.40 sends: account : password : token : version : steamId : language
    # (password is "TKN" when logging in with a token instead).
    fields = message.fields
    account_name = _field(fields, 0).strip()
    password = _field(fields, 1)
    token = _field(fields, 2)
    version = _field(fields, 3)
    steam_id = int(_field(fields, 4)) if _field(fields, 4).isdigit() else 0
    language = _field(fields, 5)
    conn.log.info(f"login attempt account='{account_name}' version='{version}' steam={steam_id} "
                  f"lang='{language}' token={'yes' if token else 'no'} fields={len(fields)}")

    def fail(status: LoginStatus, reason: str) -> str:
        conn.log.warning(f"login failed for '{account_name}': {status.name} ({reason})")
        return login_reply(False, status)

    required = ctx.config.required_client_version
    if required and version != required:
        return fail(LoginStatus.UpdateRequired, f"client version {version}")
    if not account_name:
        return fail(LoginStatus.InvalidUser, "no account name")
    if password == "TKN":
        return fail(LoginStatus.InvalidUser, "token login is not supported")
    if _throttled(ctx, conn.ip):
        return fail(LoginStatus.InvalidUser, f"too many failed logins from {conn.ip}")

    account = await ctx.storage.get_account(account_name)
    created = False
    if account is None:
        if not ctx.config.auto_register:
            _record_failure(conn.ip)
            return fail(LoginStatus.InvalidUser, "unknown account")
        account = await ctx.storage.create_account(account_name, await passwords.hash_password_async(password),
                                                   steam_id)
        created = True
    elif account.banned:
        return fail(LoginStatus.Banned, "account is banned")
    elif not await passwords.verify_async(password, account.pass_hash):
        _record_failure(conn.ip)
        return fail(LoginStatus.InvalidUser, "wrong password")

    account.last_login = utcnow()
    if steam_id:
        account.steam_id = steam_id
    await ctx.storage.update_account(account)

    # A connection that logs in again without a Logout leaves its old identity behind: end it.
    if conn.session is not None and conn.session.account.user_id != account.user_id:
        _end_session(ctx, conn.session, keep=conn)
    existing = ctx.sessions.get(account.user_id)
    if existing is not None and existing.auth_connection is not conn and not ctx.is_server(account):
        # Game server accounts may be logged in several times (one per BLR.exe instance); players only once.
        conn.log.warning(f"{account.name} was already online, dropping old session")
        _end_session(ctx, existing)

    session = Session(account=account, auth_connection=conn, language=language)
    ctx.sessions.add(session)
    conn.bind(session)
    log.good(conn.log, f"{'registered and logged in' if created else 'logged in'} as user {account.user_id}")
    profile = await ctx.storage.get_profile(account.user_id)
    return login_reply(True, LoginStatus.Connected, account.user_id, account.user_type, len(ctx.sessions),
                       profile.player_name if profile else "")


@on(MessageType.Logout)
async def logout(ctx: Context, conn: Connection, message: Message) -> str:
    if conn.session is not None:
        conn.log.info("logged out")
        _end_session(ctx, conn.session, keep=conn)
        conn.bind(None)
    return "T"


def respond_udp(message: Message) -> str | None:
    """Replies for the datagram (LoginQueueServer) side of the auth port; also used over TCP."""
    if message.type == MessageType.Hello:
        return "T"
    if message.type == MessageType.QueryServerAvailability:
        # availability (0 unreachable, 1 maintenance, 2 full, 3 online) : queue size : wait; parser 0xbefee0
        # accepts either 2 or 4 fields.
        return "T:3:0:0"
    if message.type == MessageType.CheckLoginQueue:
        return "T:0:0:0"  # position : players in queue : wait time
    return None


@on(MessageType.QueryServerAvailability)
async def availability(ctx: Context, conn: Connection, message: Message) -> str | None:
    return respond_udp(message)


@on(MessageType.CheckLoginQueue)
async def login_queue(ctx: Context, conn: Connection, message: Message) -> str | None:
    return respond_udp(message)


def _end_session(ctx: Context, session: Session, keep: Connection | None = None) -> None:
    """Removes the session and closes every connection that acts for it. Server accounts only lose the registry
    entry (and their Auth socket): their other BLR.exe instances hold independent sockets."""
    ctx.sessions.remove(session)
    if not ctx.is_server(session.account):
        session.revoke(keep=keep)
    elif session.auth_connection is not keep:
        session.auth_connection.close()


def on_disconnected(ctx: Context, conn: Connection) -> None:
    if conn.session is not None and conn.session.auth_connection is conn:
        _end_session(ctx, conn.session, keep=conn)
