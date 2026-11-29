"""CDP Secret API key -> short-lived EdDSA bearer, one per facilitator endpoint.

Coinbase's x402 facilitator (`https://api.cdp.coinbase.com/platform/v2/x402`)
authenticates every call with a JWT that is **bound to the request**
(`uris: ["POST host/path"]`), so a single static token cannot serve verify,
settle and supported at once. This module holds one signer and exposes the
`AuthProvider` shape the x402 SDK expects (`get_auth_headers()` returning one
header dict per endpoint), which mints a fresh token per call.

The key never leaves this process: it is read from a 0600 file (the deployment
mounts it as a Secret) or from two env vars, and nothing here logs the key id,
the private key or the token.

Verified shape (2026-11-29) against the live facilitator: a key signed this way
returns HTTP 200 from `GET /platform/v2/x402/supported`, whose `kinds` include
`eip155:8453` + the `bazaar` extension.
"""

from __future__ import annotations

import base64
import json
import os
import random
import time
from dataclasses import dataclass, field

HOST = "api.cdp.coinbase.com"
BASE_PATH = "/platform/v2/x402"
BASE_URL = f"https://{HOST}{BASE_PATH}"

#: Claims lifetime. CDP accepts short windows; 120 s leaves room for clock skew.
JWT_TTL_SECONDS = 120

DEFAULT_KEY_FILE = "/var/run/secrets/kiseki/cdp-key.json"


class CDPKeyError(RuntimeError):
    """The CDP key is missing, unreadable, or world-readable."""


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


@dataclass(frozen=True)
class CDPKey:
    key_id: str
    private_b64: str


def load_key(path: str | None = None) -> CDPKey:
    """Read the key from a 0600 JSON file, or from the two env vars.

    File first: a mounted Secret is the deployment path and, unlike env, it can
    be proven unreadable by other users at the filesystem level.
    """
    path = path or os.environ.get("X402_CDP_KEY_FILE", DEFAULT_KEY_FILE)
    if os.path.exists(path):
        mode = os.stat(path).st_mode
        if mode & 0o077:
            raise CDPKeyError("CDP key file is group/world accessible")
        try:
            data = json.load(open(path, encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise CDPKeyError("CDP key file is not readable JSON") from exc
        key_id = data.get("id") or data.get("apiKeyId") or data.get("keyId")
        private = data.get("privateKey") or data.get("secret") or data.get("apiKeySecret")
    else:
        key_id = os.environ.get("X402_CDP_KEY_ID", "")
        private = os.environ.get("X402_CDP_PRIVATE_KEY", "")
    if not key_id or not private:
        raise CDPKeyError("CDP key id/private key not configured")
    return CDPKey(str(key_id), str(private))


def _seed(private_b64: str) -> bytes:
    try:
        raw = base64.b64decode(private_b64, validate=True)
    except ValueError as exc:
        raise CDPKeyError("CDP private key is not valid base64") from exc
    if len(raw) < 32:
        raise CDPKeyError("CDP private key too short")
    return raw[:32]


def build_jwt(key: CDPKey, method: str, path: str, *, now: int | None = None) -> str:
    """A single-request token. `path` is absolute (starts with /platform/v2/x402)."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    issued = int(time.time()) if now is None else int(now)
    nonce = "".join(random.choice("0123456789") for _ in range(16))
    header = {"alg": "EdDSA", "typ": "JWT", "kid": key.key_id, "nonce": nonce}
    claims = {
        "sub": key.key_id,
        "iss": "cdp",
        "nbf": issued,
        "exp": issued + JWT_TTL_SECONDS,
        "uris": [f"{method.upper()} {HOST}{path}"],
    }
    head = _b64url(json.dumps(header, separators=(",", ":")).encode())
    payload = _b64url(json.dumps(claims, separators=(",", ":")).encode())
    signing_input = f"{head}.{payload}".encode()
    signature = Ed25519PrivateKey.from_private_bytes(_seed(key.private_b64)).sign(signing_input)
    return f"{head}.{payload}.{_b64url(signature)}"


@dataclass
class AuthHeaders:
    """One header dict per facilitator endpoint (the x402 SDK's shape)."""

    verify: dict[str, str] = field(default_factory=dict)
    settle: dict[str, str] = field(default_factory=dict)
    supported: dict[str, str] = field(default_factory=dict)
    bazaar: dict[str, str] = field(default_factory=dict)


class CDPAuthProvider:
    """Mints a per-endpoint token on demand — the x402 `AuthProvider` protocol."""

    def __init__(self, key: CDPKey | None = None) -> None:
        self._key = key or load_key()

    def _bearer(self, method: str, suffix: str) -> dict[str, str]:
        return {"Authorization": "Bearer " + build_jwt(self._key, method, BASE_PATH + suffix)}

    def get_auth_headers(self) -> AuthHeaders:
        return AuthHeaders(
            verify=self._bearer("POST", "/verify"),
            settle=self._bearer("POST", "/settle"),
            supported=self._bearer("GET", "/supported"),
            bazaar=self._bearer("GET", "/discovery/resources"),
        )
