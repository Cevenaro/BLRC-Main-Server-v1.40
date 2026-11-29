"""Datagram side of the auth port (PWServerUDP).

The client's "LoginQueueServer" connection sends QueryServerAvailability / CheckLoginQueue here;
the login screen shows the region as Offline until this answers.
"""
from __future__ import annotations

import asyncio
from typing import Callable

from .. import log
from ..protocol import Message, decode_all, describe, encode


class _Protocol(asyncio.DatagramProtocol):
    def __init__(self, name: str, respond: Callable[[Message], str | None], log_messages: bool):
        self.name = name
        self.respond = respond
        self.log_messages = log_messages
        self.transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple) -> None:
        logger = log.get(f"{self.name} {addr[0]}:{addr[1]}")
        messages = decode_all(bytearray(data))
        if not messages:
            logger.warning(f"undecodable datagram ({len(data)} bytes): {data[:64].hex(' ')}")
        for message in messages:
            if self.log_messages:
                logger.debug(f"<- {describe(message.type)} {message.text}")
            reply = self.respond(message)
            if reply is None:
                logger.warning(f"unhandled {describe(message.type)}")
                continue
            assert self.transport is not None
            self.transport.sendto(encode(message.type, reply), addr)

    def error_received(self, exc: Exception) -> None:
        log.get(self.name).debug(f"udp error ignored: {exc}")


async def serve(name: str, host: str, port: int, respond: Callable[[Message], str | None], log_messages: bool):
    loop = asyncio.get_running_loop()
    transport, _ = await loop.create_datagram_endpoint(
        lambda: _Protocol(name, respond, log_messages), local_addr=(host, port))
    log.get(name).info(f"listening on udp {host}:{port}")
    return transport
