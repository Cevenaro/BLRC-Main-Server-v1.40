"""XXTEA as used by PWAPICommon v0.982 and BLR.exe v1.40 (key table index 0, 12 passes)."""
import struct

KEY = (0xFE9823DF, 0xDFAB9823, 0x433ABC66, 0x68732FFD)
PASSES = 12
DELTA = 0x9E3779B9
MASK = 0xFFFFFFFF


def _mx(y: int, z: int, s: int, p: int, e: int) -> int:
    return ((((z >> 5) ^ (y << 2)) + ((y >> 3) ^ (z << 4))) ^ ((s ^ y) + (KEY[(p & 3) ^ e] ^ z))) & MASK


def _to_words(data: bytes) -> list[int]:
    padded = data + b"\0" * (-len(data) % 4)
    return list(struct.unpack(f"<{len(padded) // 4}I", padded))


def _to_bytes(v: list[int]) -> bytes:
    return struct.pack(f"<{len(v)}I", *v)


def _encrypt_block(v: list[int]) -> None:
    n = len(v)
    if n <= 1:
        return
    rounds = 6 + 52 // n
    s = 0
    z = v[n - 1]
    while rounds > 0:
        s = (s + DELTA) & MASK
        e = (s >> 2) & 3
        for p in range(n - 1):
            y = v[p + 1]
            v[p] = (v[p] + _mx(y, z, s, p, e)) & MASK
            z = v[p]
        y = v[0]
        v[n - 1] = (v[n - 1] + _mx(y, z, s, n - 1, e)) & MASK
        z = v[n - 1]
        rounds -= 1


def _decrypt_block(v: list[int]) -> None:
    n = len(v)
    if n <= 1:
        return
    rounds = 6 + 52 // n
    s = (rounds * DELTA) & MASK
    y = v[0]
    while s != 0:
        e = (s >> 2) & 3
        for p in range(n - 1, 0, -1):
            z = v[p - 1]
            v[p] = (v[p] - _mx(y, z, s, p, e)) & MASK
            y = v[p]
        z = v[n - 1]
        v[0] = (v[0] - _mx(y, z, s, 0, e)) & MASK
        y = v[0]
        s = (s - DELTA) & MASK


def encrypt(data: bytes) -> tuple[bytes, int]:
    """Pads to a multiple of 4 and encrypts. Returns (ciphertext, padding bytes added)."""
    v = _to_words(data)
    for _ in range(PASSES):
        _encrypt_block(v)
    out = _to_bytes(v)
    return out, len(out) - len(data)


def decrypt(data: bytes) -> bytes:
    v = _to_words(data)
    for _ in range(PASSES):
        _decrypt_block(v)
    return _to_bytes(v)
