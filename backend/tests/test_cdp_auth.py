"""CDP facilitator auth (#477) — a path-bound EdDSA JWT, nothing else.

The gate is only as good as this module: a token that is not bound to the exact
method+URI is rejected by CDP, and a key file that is group/world readable must
be refused before any request is made. Both are pinned here; no network.
"""

from __future__ import annotations

import base64
import json
import os

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)

from app import cdp_auth


def _keypair() -> tuple[bytes, bytes]:
    """A CDP-shaped key: 32-byte seed followed by the 32-byte public key."""
    private = Ed25519PrivateKey.generate()
    seed = private.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
    public = private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return seed + public, public


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode()


def _write_key(tmp_path, *, mode=0o600) -> tuple[str, bytes]:
    blob, public = _keypair()
    path = tmp_path / "cdp-key.json"
    path.write_text(json.dumps({"id": "test-key-id", "privateKey": _b64(blob)}))
    os.chmod(path, mode)
    return str(path), public


def test_jwt_is_path_bound_and_verifiable(tmp_path):
    path, public = _write_key(tmp_path)
    key = cdp_auth.load_key(path)
    token = cdp_auth.build_jwt(key, "POST", "/platform/v2/x402/verify", now=1_800_000_000)

    head, payload, signature = token.split(".")
    header = json.loads(base64.urlsafe_b64decode(head + "=="))
    claims = json.loads(base64.urlsafe_b64decode(payload + "=="))
    assert header["alg"] == "EdDSA"
    assert header["kid"] == "test-key-id"
    assert len(header["nonce"]) == 16
    assert claims["sub"] == "test-key-id"
    assert claims["iss"] == "cdp"
    assert claims["uris"] == ["POST api.cdp.coinbase.com/platform/v2/x402/verify"]
    assert claims["exp"] - claims["nbf"] == cdp_auth.JWT_TTL_SECONDS

    import base64 as b64

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    Ed25519PublicKey.from_public_bytes(public).verify(
        b64.urlsafe_b64decode(signature + "=="), f"{head}.{payload}".encode()
    )


def test_auth_provider_gives_each_endpoint_its_own_uri(tmp_path):
    path, _ = _write_key(tmp_path)
    provider = cdp_auth.CDPAuthProvider(cdp_auth.load_key(path))
    headers = provider.get_auth_headers()

    def uri_of(header: dict[str, str]) -> str:
        token = header["Authorization"].removeprefix("Bearer ")
        payload = token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(payload + "=="))["uris"][0]

    assert uri_of(headers.verify).endswith("/platform/v2/x402/verify")
    assert uri_of(headers.settle).endswith("/platform/v2/x402/settle")
    assert uri_of(headers.supported).endswith("/platform/v2/x402/supported")
    assert uri_of(headers.verify) != uri_of(headers.settle)


def test_group_readable_key_is_refused(tmp_path):
    path, _ = _write_key(tmp_path, mode=0o644)
    with pytest.raises(cdp_auth.CDPKeyError, match="group/world"):
        cdp_auth.load_key(path)


def test_missing_key_and_env_fallback(tmp_path, monkeypatch):
    monkeypatch.delenv("X402_CDP_KEY_ID", raising=False)
    monkeypatch.delenv("X402_CDP_PRIVATE_KEY", raising=False)
    with pytest.raises(cdp_auth.CDPKeyError):
        cdp_auth.load_key(str(tmp_path / "absent.json"))

    blob, _ = _keypair()
    monkeypatch.setenv("X402_CDP_KEY_ID", "env-key")
    monkeypatch.setenv("X402_CDP_PRIVATE_KEY", _b64(blob))
    key = cdp_auth.load_key(str(tmp_path / "absent.json"))
    assert key.key_id == "env-key"
