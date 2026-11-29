"""Wire format: "<<" + XXTEA('<' pad type '>' + XXTEA(body)) + ">>".

Bodies starting with "ZX" + int32 length are zlib compressed (MessageSerializer.Compress).
"""
from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass

from . import xxtea
from .types import MessageType

OPEN = 0x3C
CLOSE = 0x3E
HEADER = b"<<"
FOOTER = b">>"
COMPRESS_THRESHOLD = 100
# Limits for untrusted input. The largest real bodies are inventory/store XML (tens of KB, 8x inflated at most).
MAX_FRAME = 1 << 20           # bytes buffered while waiting for a complete frame
MAX_INFLATED = 8 << 20        # inflated size of a ZX body
MAX_FOOTER_CANDIDATES = 32    # ">>" positions tried per frame (">>" can occur inside ciphertext)


class FrameError(ValueError):
    """A body that violates the wire limits (bad or oversized ZX length)."""


@dataclass(frozen=True)
class Message:
    type: int
    body: bytes

    @property
    def kind(self) -> MessageType | None:
        try:
            return MessageType(self.type)
        except ValueError:
            return None

    @property
    def raw(self) -> bytes:
        return decompress(self.body)

    @property
    def text(self) -> str:
        return self.raw.decode("utf-8", "replace")

    @property
    def fields(self) -> list[str]:
        return self.text.split(":")


def encode(msg_type: int, body: bytes | str) -> bytes:
    if isinstance(body, str):
        body = body.encode("utf-8")
    if not body:
        body = b"\x01"
    enc_body, padding = xxtea.encrypt(body)
    inner, _ = xxtea.encrypt(bytes((OPEN, padding, int(msg_type) & 0xFF, CLOSE)) + enc_body)
    return HEADER + inner + FOOTER


def _try_frame(data: bytes) -> Message | None:
    if len(data) == 4 and data[0] == OPEN and data[3] == CLOSE and data[2] != 0xFF:
        # Empty body (e.g. QueryServerAvailability pings): a single 4-byte block is too short for XXTEA,
        # so the client sends the header in the clear.
        return Message(data[2], b"")
    if len(data) < 8 or len(data) % 4:
        return None
    inner = xxtea.decrypt(data)
    # Padding is 0-3 (the reference PWConnectionBase requires < 4).
    if inner[0] != OPEN or inner[3] != CLOSE or inner[1] > 3 or inner[2] == 0xFF:
        return None
    padding = inner[1]
    body = xxtea.decrypt(inner[4:])
    if padding > len(body):
        return None
    return Message(inner[2], body[: len(body) - padding])


def decode_all(buffer: bytearray) -> list[Message]:
    """Extracts every complete message from buffer, removing consumed bytes in place.

    Mirrors PWConnectionBase.ProcessData: a ">>" inside encrypted data is skipped by trying the next footer.
    """
    messages: list[Message] = []
    while True:
        header = buffer.find(HEADER)
        if header < 0:
            if len(buffer) > 1:
                del buffer[: len(buffer) - 1]
            return messages
        if header > 0:
            del buffer[:header]

        footer = buffer.find(FOOTER, 2)
        decoded = False
        tried = 0
        first_tried = -1
        while footer >= 0 and tried < MAX_FOOTER_CANDIDATES:
            if footer - 2 > MAX_FRAME:
                break
            message = _try_frame(bytes(buffer[2:footer]))
            if message is not None:
                messages.append(message)
                del buffer[: footer + 2]
                decoded = True
                break
            tried += 1
            if first_tried < 0:
                first_tried = footer
            footer = buffer.find(FOOTER, footer + 1)

        if decoded:
            continue
        # Nothing validated. Either the frame is still incomplete (wait for more bytes) or the data is garbage.
        # Garbage is skipped by resynchronising on the next header: a "<<" after the first failed candidate footer
        # means the first frame is lost (every footer in the buffer was tried, so a complete valid frame would
        # have been found); too many failed candidates or an oversized frame discards the header.
        next_header = buffer.find(HEADER, first_tried + 2) if first_tried >= 0 else -1
        if next_header > 0:
            del buffer[:next_header]
            continue
        if tried >= MAX_FOOTER_CANDIDATES or len(buffer) > MAX_FRAME:
            del buffer[:2]
            continue
        return messages


def compress(data: bytes) -> bytes:
    if len(data) <= COMPRESS_THRESHOLD:
        return data
    packed = zlib.compress(data)
    if len(packed) >= len(data):
        return data
    return b"ZX" + struct.pack("<i", len(data)) + packed


def decompress(body: bytes) -> bytes:
    if len(body) <= 6 or body[:2] != b"ZX":
        return body
    size = struct.unpack_from("<i", body, 2)[0]
    if size < 0 or size > MAX_INFLATED:
        raise FrameError(f"bad inflated size {size}")
    inflater = zlib.decompressobj()
    try:
        # Stop at the advertised size (plus one byte to notice a longer stream) so a small body cannot expand
        # beyond it; the client's length is only used as a bound, extra bytes are cut as before.
        out = inflater.decompress(body[6:], size + 1)
    except zlib.error:
        return body
    return out[:size]
