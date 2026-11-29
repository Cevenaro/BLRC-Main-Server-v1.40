"""PBKDF2-SHA256 hashes, compatible with the C# prototype's accounts.json (100k iterations, 16-byte salt, 32-byte key)."""
import asyncio
import base64
import hashlib
import hmac
import os

ITERATIONS = 100_000


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    return encode(salt, _derive(password, salt, ITERATIONS), ITERATIONS)


def verify(password: str, stored: str) -> bool:
    try:
        scheme, iterations, salt_b64, hash_b64 = stored.split("$")
    except ValueError:
        return False
    if scheme != "pbkdf2_sha256":
        return False
    expected = base64.b64decode(hash_b64)
    actual = _derive(password, base64.b64decode(salt_b64), int(iterations))
    return hmac.compare_digest(expected, actual)


def encode(salt: bytes, key: bytes, iterations: int = ITERATIONS) -> str:
    return f"pbkdf2_sha256${iterations}${base64.b64encode(salt).decode()}${base64.b64encode(key).decode()}"


def _derive(password: str, salt: bytes, iterations: int) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations, 32)


# PBKDF2 takes ~50 ms of CPU: run it in worker threads (hashlib releases the GIL) and cap how many run at once so a
# burst of logins cannot stall the event loop or starve the thread pool.
_slots = asyncio.Semaphore(2)


async def hash_password_async(password: str) -> str:
    async with _slots:
        return await asyncio.to_thread(hash_password, password)


async def verify_async(password: str, stored: str) -> bool:
    async with _slots:
        return await asyncio.to_thread(verify, password, stored)
