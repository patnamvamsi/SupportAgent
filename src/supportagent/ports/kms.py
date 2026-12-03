"""The master key, wrapped by a cloud KMS (ADR-0030, WP-306).

A deployment may keep its master key wrapped: the KMS holds the key that
encrypts it, so the plaintext key never sits in an environment variable or a
secret store. At start the instance asks the KMS to unwrap it, once.
"""

from __future__ import annotations

from typing import Protocol


class KeyUnwrapper(Protocol):
    def unwrap(self, ciphertext: bytes) -> bytes:
        """The plaintext key; raises ``ConfigError`` when the KMS refuses or can't be reached."""
        ...


__all__ = ["KeyUnwrapper"]
