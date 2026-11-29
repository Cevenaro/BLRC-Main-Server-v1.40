"""Login on the item, super and social servers, keyed by the user id from auth.

Item login carries 18 fields: user id followed by machine info (PWLoginItemServer).

The login names the user by number only, and no proof of possession is known for the v1.40 client, so a user id is
not a credential. The only check available is the network address: the connection must come from the same address as
the Auth connection that created the session (`session_ip_check`).
"""
from __future__ import annotations

from .. import log
from ..net.tcp import Connection
from ..protocol import Message
from .base import Context


async def user_id_login(ctx: Context, conn: Connection, message: Message) -> str:
    fields = message.fields
    session = ctx.sessions.get(int(fields[0])) if fields and fields[0].isdigit() else None
    if session is None:
        conn.log.warning(f"login rejected, no auth session for '{fields[0] if fields else ''}'")
        return "F"
    if ctx.config.session_ip_check and conn.ip != session.ip:
        conn.log.warning(f"login rejected for {session.account.name}: connection from {conn.ip}, "
                         f"auth session from {session.ip}")
        return "F"
    old = session.connections.get(conn.role)
    if old is not None and old is not conn and not ctx.is_server(session.account):
        old.close()
    conn.bind(session)
    session.connections[conn.role] = conn
    log.good(conn.log, f"user {session.account.name} ({session.account.user_id}) logged in")
    return "T"
