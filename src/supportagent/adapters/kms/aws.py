"""AWS KMS unwraps the master key (ADR-0030).

``Decrypt`` with the key named in ``SA_MASTER_KEY_KMS`` (an id, ARN or alias):
naming it makes KMS refuse a ciphertext from any other key. Credentials and
the region come the usual AWS ways (an IAM role, IRSA, the standard
variables); the instance only needs ``kms:Decrypt`` on that one key.
``boto3`` is the optional ``aws`` extra, imported only here.
"""

from __future__ import annotations

from typing import Any, Protocol

from supportagent.domain.errors import ConfigError


class _Client(Protocol):
    def decrypt(self, **kwargs: Any) -> dict[str, Any]: ...  # noqa: ANN401


class AwsKmsUnwrapper:
    def __init__(
        self, *, key_id: str, region: str | None = None, client: _Client | None = None
    ) -> None:
        if not key_id:
            raise ConfigError("SA_MASTER_KEY_KMS: aws: needs a key id, ARN or alias")  # noqa: TRY003
        self._key_id = key_id
        self._region = region
        self._client = client

    def _kms(self) -> _Client:
        if self._client is None:
            try:
                import boto3  # noqa: PLC0415 — the optional aws extra
            except ImportError as exc:
                raise ConfigError(  # noqa: TRY003
                    "SA_MASTER_KEY_KMS=aws:… needs boto3: install supportagent[aws]"
                ) from exc
            self._client = boto3.client("kms", region_name=self._region)
        return self._client

    def unwrap(self, ciphertext: bytes) -> bytes:
        try:
            answer = self._kms().decrypt(
                CiphertextBlob=ciphertext,
                KeyId=self._key_id,
                EncryptionAlgorithm="SYMMETRIC_DEFAULT",
            )
        except ConfigError:
            raise
        except Exception as exc:  # noqa: BLE001 — botocore's errors, without the payload
            raise ConfigError(  # noqa: TRY003
                f"AWS KMS couldn't unwrap the master key with {self._key_id}: {type(exc).__name__}"
            ) from None
        plaintext = answer.get("Plaintext")
        if not isinstance(plaintext, bytes):
            raise ConfigError("AWS KMS answered without a plaintext key")  # noqa: TRY003
        return plaintext


__all__ = ["AwsKmsUnwrapper"]
