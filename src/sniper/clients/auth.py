"""Kalshi request signing.

Signature = base64(sign(timestamp_ms + METHOD + path_without_query)).
Ed25519 keys sign the text directly; RSA keys use RSA-PSS/SHA-256 with
MGF1(SHA-256) and salt length = digest length. The key type is detected from
the parsed key, not the PEM header (both can start with BEGIN PRIVATE KEY).

The private key is read from KALSHI_KEY_PATH only. It is never logged.
"""

from __future__ import annotations

import base64
import os
from collections.abc import Callable
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey

PrivateKey = Ed25519PrivateKey | RSAPrivateKey


def load_private_key(path: str | Path) -> PrivateKey:
    p = Path(path)
    mode = p.stat().st_mode & 0o777
    if mode & 0o077:
        raise PermissionError(f"private key {p} must be chmod 600 (is {oct(mode)})")
    key = serialization.load_pem_private_key(p.read_bytes(), password=None)
    if not isinstance(key, Ed25519PrivateKey | RSAPrivateKey):
        raise TypeError(f"unsupported key type {type(key).__name__}")
    return key


def sign_text(key: PrivateKey, text: str) -> str:
    msg = text.encode()
    if isinstance(key, Ed25519PrivateKey):
        sig = key.sign(msg)
    else:
        sig = key.sign(
            msg,
            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
            hashes.SHA256(),
        )
    return base64.b64encode(sig).decode()


def presign_text(ts_ms: int, method: str, path: str) -> str:
    """The exact text Kalshi verifies. Query strings are stripped (the classic bug)."""
    return f"{ts_ms}{method.upper()}{path.split('?', 1)[0]}"


class Signer:
    """Produces auth headers. ``now_ms`` is injectable so tests are deterministic."""

    def __init__(self, key_id: str, key: PrivateKey, now_ms: Callable[[], int]) -> None:
        self.key_id = key_id
        self._key = key
        self._now_ms = now_ms

    @classmethod
    def from_env(cls, now_ms: Callable[[], int]) -> Signer:
        key_id = os.environ.get("KALSHI_KEY_ID")
        key_path = os.environ.get("KALSHI_KEY_PATH")
        if not key_id or not key_path:
            raise RuntimeError("KALSHI_KEY_ID and KALSHI_KEY_PATH must be set in the environment")
        return cls(key_id, load_private_key(key_path), now_ms)

    def headers(self, method: str, path: str) -> dict[str, str]:
        ts = self._now_ms()
        return {
            "KALSHI-ACCESS-KEY": self.key_id,
            "KALSHI-ACCESS-TIMESTAMP": str(ts),
            "KALSHI-ACCESS-SIGNATURE": sign_text(self._key, presign_text(ts, method, path)),
        }

    def __repr__(self) -> str:  # never leak key material through logs
        return f"Signer(key_id={self.key_id[:4]}…)"
