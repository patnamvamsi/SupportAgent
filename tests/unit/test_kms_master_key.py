"""ADR-0030 (WP-306 part 2): the master key, wrapped by a cloud KMS.

Canonical test ID from 13-wp §WP-306: ``test_kms_wrap_unwrap`` (contract).
"""

from __future__ import annotations

import base64
from typing import Any

import pytest

from supportagent import bootstrap
from supportagent.adapters.kms import PROVIDERS, unwrapper_for
from supportagent.adapters.kms.aws import AwsKmsUnwrapper
from supportagent.config.loader import WrappedMasterKey, load_master_key_source
from supportagent.domain.errors import ConfigError

pytestmark = pytest.mark.unit

KEY = bytes(range(32))
ARN = "arn:aws:kms:eu-west-1:111122223333:key/1234abcd-12ab-34cd-56ef-1234567890ab"


class FakeKms:
    """KMS's Encrypt/Decrypt contract: a ciphertext only opens with the key that made it."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def encrypt(self, key_id: str, plaintext: bytes) -> bytes:
        return key_id.encode() + b"|" + plaintext[::-1]

    def decrypt(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        key_id, _, body = kwargs["CiphertextBlob"].partition(b"|")
        if key_id.decode() != kwargs["KeyId"]:
            raise RuntimeError("IncorrectKeyException")  # what botocore raises, in kind
        return {"KeyId": kwargs["KeyId"], "Plaintext": body[::-1]}


def test_kms_wrap_unwrap() -> None:
    kms = FakeKms()
    wrapped = kms.encrypt(ARN, KEY)
    assert AwsKmsUnwrapper(key_id=ARN, client=kms).unwrap(wrapped) == KEY
    (call,) = kms.calls
    assert call["KeyId"] == ARN, "naming the key makes KMS refuse another key's ciphertext"
    assert call["EncryptionAlgorithm"] == "SYMMETRIC_DEFAULT"
    other = AwsKmsUnwrapper(key_id="alias/other", client=kms)
    with pytest.raises(ConfigError, match="couldn't unwrap the master key with alias/other"):
        other.unwrap(wrapped)


def test_the_source_is_raw_or_wrapped_never_both() -> None:
    assert load_master_key_source({"SA_MASTER_KEY_ENV": KEY.hex()}) == KEY
    blob = base64.b64encode(b"cipher").decode()
    wrapped = load_master_key_source(
        {
            "SA_MASTER_KEY_KMS": "aws:alias/supportagent",
            "SA_MASTER_KEY_WRAPPED": blob,
            "SA_MASTER_KEY_KMS_REGION": "eu-west-1",
        }
    )
    assert wrapped == WrappedMasterKey("aws", "alias/supportagent", b"cipher", "eu-west-1")
    with pytest.raises(ConfigError, match="not both"):
        load_master_key_source(
            {
                "SA_MASTER_KEY_ENV": KEY.hex(),
                "SA_MASTER_KEY_KMS": "aws:k",
                "SA_MASTER_KEY_WRAPPED": blob,
            }
        )
    with pytest.raises(ConfigError, match="<provider>:<key>"):
        load_master_key_source({"SA_MASTER_KEY_KMS": "alias/x", "SA_MASTER_KEY_WRAPPED": blob})
    with pytest.raises(ConfigError, match="SA_MASTER_KEY_WRAPPED"):
        load_master_key_source({"SA_MASTER_KEY_KMS": "aws:alias/x"})


def test_providers_extend_by_name() -> None:
    assert set(PROVIDERS) == {"aws"}
    for planned in ("gcp", "azure"):
        with pytest.raises(ConfigError, match="isn't supported yet"):
            unwrapper_for(planned, "projects/p/keys/k")
    with pytest.raises(ConfigError, match="unknown provider"):
        unwrapper_for("vault", "k")


def test_the_instance_unwraps_once_and_checks_the_length(monkeypatch: pytest.MonkeyPatch) -> None:
    kms = FakeKms()
    blob = base64.b64encode(kms.encrypt(ARN, KEY)).decode()
    monkeypatch.setitem(
        PROVIDERS, "aws", lambda key_ref, region: AwsKmsUnwrapper(key_id=key_ref, client=kms)
    )
    monkeypatch.setattr(bootstrap, "_UNWRAPPED", {})
    env = {"SA_MASTER_KEY_KMS": f"aws:{ARN}", "SA_MASTER_KEY_WRAPPED": blob}
    monkeypatch.setattr(
        bootstrap, "load_master_key_source_default", lambda: load_master_key_source(env)
    )
    assert bootstrap.resolve_master_key() == KEY
    assert bootstrap.resolve_master_key() == KEY
    assert len(kms.calls) == 1, "unwrapped once per process"

    short = base64.b64encode(kms.encrypt(ARN, b"short")).decode()
    env["SA_MASTER_KEY_WRAPPED"] = short
    with pytest.raises(ConfigError, match="exactly 32 bytes"):
        bootstrap.resolve_master_key()


def test_the_request_is_what_aws_kms_accepts() -> None:
    """botocore validates the call against KMS's own API model, offline."""
    boto3 = pytest.importorskip("boto3")
    from botocore.stub import Stubber  # noqa: PLC0415

    client = boto3.client(
        "kms",
        region_name="eu-west-1",
        aws_access_key_id="x",
        aws_secret_access_key="y",  # noqa: S106 — a fake
    )
    with Stubber(client) as stub:
        stub.add_response(
            "decrypt",
            {"KeyId": ARN, "Plaintext": KEY, "EncryptionAlgorithm": "SYMMETRIC_DEFAULT"},
            {"CiphertextBlob": b"blob", "KeyId": ARN, "EncryptionAlgorithm": "SYMMETRIC_DEFAULT"},
        )
        assert AwsKmsUnwrapper(key_id=ARN, client=client).unwrap(b"blob") == KEY
        stub.add_client_error("decrypt", service_error_code="AccessDeniedException")
        with pytest.raises(ConfigError, match="ClientError"):
            AwsKmsUnwrapper(key_id=ARN, client=client).unwrap(b"blob")
