from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ..storage.base import Account, utcnow

if TYPE_CHECKING:
    from .tcp import Connection


@dataclass
class Session:
    account: Account
    auth_connection: "Connection"
    language: str = ""
    started: object = field(default_factory=utcnow)
    # Role name (Item, Super, Social) -> the user's connection to that server, for pushed messages.
    connections: dict[str, "Connection"] = field(default_factory=dict)

    @property
    def ip(self) -> str:
        """Address the Auth connection came from; the Item/Super/Social logins must come from the same one."""
        return self.auth_connection.ip

    async def push(self, role: str, msg_type: int, body: bytes | str) -> bool:
        conn = self.connections.get(role)
        if conn is None:
            return False
        await conn.send(msg_type, body)
        return True

    def revoke(self, keep: "Connection | None" = None) -> None:
        """Ends the session's authority: every role connection (and the Auth one unless `keep`) is detached from
        the session and closed, so no socket keeps acting as this user after logout, replacement or a ban."""
        conns = [self.auth_connection, *self.connections.values()]
        self.connections.clear()
        for conn in conns:
            if conn is keep:
                continue
            if conn.session is self:
                conn.bind(None)
            conn.close()


class SessionRegistry:
    def __init__(self) -> None:
        self._by_user: dict[int, Session] = {}

    def __len__(self) -> int:
        return len(self._by_user)

    def get(self, user_id: int) -> Session | None:
        return self._by_user.get(user_id)

    def all(self) -> list[Session]:
        return list(self._by_user.values())

    def add(self, session: Session) -> None:
        self._by_user[session.account.user_id] = session

    def remove(self, session: Session) -> None:
        if self._by_user.get(session.account.user_id) is session:
            del self._by_user[session.account.user_id]

    def kick(self, user_id: int) -> bool:
        """Removes and revokes a user's session (ban, password change)."""
        session = self.get(user_id)
        if session is None:
            return False
        self.remove(session)
        session.revoke()
        return True
