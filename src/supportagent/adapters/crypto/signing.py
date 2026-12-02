"""Ed25519 signatures for audit reports (WP-304, ADR-0028).

The signing key is derived from the master key (HKDF-SHA256 with its own
``info`` and the tenant), so the instance stores no extra secret and the same
key signs on every restart. Rotating the master key rotates the signing key:
reports signed before keep verifying against the public key an auditor kept.
"""

from __future__ import annotations

import base64
import hashlib

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from supportagent.domain.errors import ConfigError

_KEY = 32
_INFO = b"supportagent/audit-report/v1/"


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def key_id(public_key: str) -> str:
    """The first 16 hex digits of the public key's sha256."""
    return hashlib.sha256(base64.b64decode(public_key)).hexdigest()[:16]


class Ed25519ReportSigner:
    """``ports.signing.ReportSigner`` with a key derived from the master key."""

    algorithm = "Ed25519"

    def __init__(self, *, master_key: bytes, tenant_id: str) -> None:
        if len(master_key) != _KEY:
            raise ConfigError("audit signing: the master key must be 32 bytes")  # noqa: TRY003
        seed = HKDF(
            algorithm=hashes.SHA256(), length=_KEY, salt=None, info=_INFO + tenant_id.encode()
        ).derive(master_key)
        self._key = Ed25519PrivateKey.from_private_bytes(seed)
        raw = self._key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        self.public_key = _b64(raw)
        self.key_id = key_id(self.public_key)

    def sign(self, data: bytes) -> str:
        return _b64(self._key.sign(data))


def verify_signature(public_key: str, data: bytes, signature: str) -> bool:
    """Whether ``signature`` (base64) is ``public_key``'s over ``data``; malformed input is not."""
    try:
        key = Ed25519PublicKey.from_public_bytes(base64.b64decode(public_key, validate=True))
        key.verify(base64.b64decode(signature, validate=True), data)
    except (InvalidSignature, ValueError):
        return False
    return True


__all__ = ["Ed25519ReportSigner", "key_id", "verify_signature"]
