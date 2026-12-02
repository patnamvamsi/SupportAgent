"""Signing audit reports (WP-304, ADR-0028): a key the instance holds, a public half to share."""

from __future__ import annotations

from typing import Protocol


class ReportSigner(Protocol):
    #: The algorithm's name as the report records it (``Ed25519``).
    algorithm: str
    #: The public key, base64; an auditor gets it from the instance's operator.
    public_key: str
    #: A short fingerprint of the public key, so a report says which key signed it.
    key_id: str

    def sign(self, data: bytes) -> str:
        """The signature over ``data``, base64."""
        ...


__all__ = ["ReportSigner"]
