"""Signed hello. The node proves it holds the private key. The server assigns the tier."""
from __future__ import annotations

import hashlib

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

LABEL = b"blr-node-v5"
REMOTE_CONTROL_ORDERS = {
    "get_config", "configure_server", "set_servers", "reset_match", "restart_server", "kick", "tail_log",
}
COMMUNITY_ORDERS = set(REMOTE_CONTROL_ORDERS)


def code_for(public_hex: str) -> str:
    raw = bytes.fromhex(public_hex)
    if len(raw) != 32:
        raise ValueError("public key must be 32 bytes")
    Ed25519PublicKey.from_public_bytes(raw)
    return hashlib.sha256(raw).hexdigest()[:8].upper()


def control18_is_proof(text: str) -> bool:
    """Control message 18 is join proof only when it is a ticket this Main Server issued."""
    return False


def verify(public_hex: str, nonce: str, signature_hex: str) -> bool:
    try:
        key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_hex))
        key.verify(bytes.fromhex(signature_hex), LABEL + b"\n" + nonce.encode("utf-8"))
        return True
    except (InvalidSignature, ValueError):
        return False
