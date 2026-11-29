from __future__ import annotations

import asyncio
import itertools
from typing import TYPE_CHECKING

from .. import log
from ..protocol import FrameError, Message, decode_all, describe, encode

if TYPE_CHECKING:
    from ..handlers.base import RoleHandler
    from .session import Session

_ids = itertools.count(1)

SEND_TIMEOUT = 15            # seconds a write may stay blocked before the peer is dropped
INLINE_DECODE_LIMIT = 16384  # larger buffers are decoded in a worker thread (pure Python XXTEA is slow)


class Connection:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, role: str, handler: "RoleHandler"):
        self.id = next(_ids)
        self.role = role
        self.reader = reader
        self.writer = writer
        self.handler = handler
        peer = writer.get_extra_info("peername")
        self.ip = peer[0] if peer else ""
        self.remote = f"{peer[0]}:{peer[1]}" if peer else "?"
        self.session: Session | None = None
        self.handshaken = False
        self.pending: list[Message] = []      # received before Hello
        self.login_wait: list[Message] = []   # received before Login (the client pipelines a few requests)
        self.log = log.get(self.tag)

    @property
    def tag(self) -> str:
        who = self.session.account.name if self.session else self.remote
        return f"{self.role}#{self.id} {who}"

    def bind(self, session: "Session | None") -> None:
        self.session = session
        self.log = log.get(self.tag)

    async def send(self, msg_type: int, body: bytes | str) -> None:
        self.writer.write(encode(msg_type, body))
        try:
            await asyncio.wait_for(self.writer.drain(), SEND_TIMEOUT)
        except asyncio.TimeoutError:
            self.log.warning("write stalled, dropping connection")
            self.close()
            raise ConnectionError("write timeout") from None

    def close(self) -> None:
        self.writer.close()

    def _read_timeout(self) -> float:
        cfg = self.handler.ctx.config
        # An Auth connection may wait on the login screen for as long as the user takes to type.
        return cfg.idle_timeout if self.session is not None or self.role == "Auth" else cfg.login_timeout

    async def run(self) -> None:
        self.log.info("connected")
        buffer = bytearray()
        loop = asyncio.get_running_loop()
        try:
            while True:
                try:
                    chunk = await asyncio.wait_for(self.reader.read(4096), self._read_timeout())
                except asyncio.TimeoutError:
                    self.log.warning("no data, closing" + ("" if self.session else " (never logged in)"))
                    break
                if not chunk:
                    break
                buffer += chunk
                if len(buffer) > INLINE_DECODE_LIMIT:
                    messages = await loop.run_in_executor(None, decode_all, buffer)
                else:
                    messages = decode_all(buffer)
                for message in messages:
                    try:
                        await self.handler.handle(self, message)
                    except FrameError as ex:
                        self.log.warning(f"{describe(message.type)} rejected: {ex}")
                    except Exception:
                        self.log.exception(f"handler for {describe(message.type)} failed")
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            self.log.info("disconnected")
            try:
                self.handler.on_disconnected(self)
            finally:
                self.writer.close()


async def serve(role: str, host: str, port: int, handler: "RoleHandler") -> asyncio.base_events.Server:
    active = 0

    async def on_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal active
        if active >= handler.ctx.config.max_connections:
            log.get(role).warning("connection limit reached, refusing a connection")
            writer.close()
            return
        active += 1
        try:
            await Connection(reader, writer, role, handler).run()
        finally:
            active -= 1

    server = await asyncio.start_server(on_client, host, port)
    log.get(role).info(f"listening on tcp {host}:{port}")
    return server
