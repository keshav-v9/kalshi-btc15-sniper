import base64
import os

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa

from sniper.clients.auth import Signer, load_private_key, presign_text, sign_text


def test_presign_strips_query():
    assert presign_text(1700000000000, "get", "/trade-api/v2/portfolio/orders?limit=5") == (
        "1700000000000GET/trade-api/v2/portfolio/orders"
    )


def test_ed25519_signature_verifies():
    key = ed25519.Ed25519PrivateKey.generate()
    s = Signer("kid", key, now_ms=lambda: 1700000000123)
    h = s.headers("POST", "/trade-api/v2/portfolio/events/orders?x=1")
    assert h["KALSHI-ACCESS-TIMESTAMP"] == "1700000000123"
    key.public_key().verify(
        base64.b64decode(h["KALSHI-ACCESS-SIGNATURE"]),
        b"1700000000123POST/trade-api/v2/portfolio/events/orders",
    )


def test_ed25519_is_deterministic_known_vector():
    # RFC 8032 test 1 secret key: signatures are deterministic, so this pins the exact bytes.
    seed = bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
    key = ed25519.Ed25519PrivateKey.from_private_bytes(seed)
    assert sign_text(key, "") == base64.b64encode(
        bytes.fromhex(
            "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
            "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"
        )
    ).decode()


def test_rsa_pss_signature_verifies():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    sig = sign_text(key, "1GET/trade-api/ws/v2")
    key.public_key().verify(
        base64.b64decode(sig),
        b"1GET/trade-api/ws/v2",
        padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
        hashes.SHA256(),
    )


def test_key_file_must_be_private(tmp_path):
    key = ed25519.Ed25519PrivateKey.generate()
    p = tmp_path / "k.pem"
    p.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    os.chmod(p, 0o644)
    with pytest.raises(PermissionError):
        load_private_key(p)
    os.chmod(p, 0o600)
    assert isinstance(load_private_key(p), ed25519.Ed25519PrivateKey)


def test_signer_repr_hides_key():
    s = Signer("abcdef123", ed25519.Ed25519PrivateKey.generate(), now_ms=lambda: 0)
    assert "abcdef123" not in repr(s)
