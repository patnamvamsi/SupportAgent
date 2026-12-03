"""Cloud KMS providers that unwrap the master key (ADR-0030).

``unwrapper_for(provider, key_ref)`` names the provider by the prefix of
``SA_MASTER_KEY_KMS`` (``aws:<key id, ARN or alias>``). AWS KMS is built in.
Google Cloud KMS and Azure Key Vault are reserved names: each is a class with
``unwrap(ciphertext) -> bytes`` added to ``PROVIDERS``, with its SDK as an
optional extra, and nothing else changes.
"""

from __future__ import annotations

from collections.abc import Callable

from supportagent.adapters.kms.aws import AwsKmsUnwrapper
from supportagent.domain.errors import ConfigError
from supportagent.ports.kms import KeyUnwrapper

#: provider -> a factory from the key reference (and an optional region) to an unwrapper.
PROVIDERS: dict[str, Callable[[str, str | None], KeyUnwrapper]] = {
    "aws": lambda key_ref, region: AwsKmsUnwrapper(key_id=key_ref, region=region),
}
#: Named for the future so a typo isn't mistaken for them (ADR-0030).
PLANNED = frozenset({"gcp", "azure"})


def unwrapper_for(provider: str, key_ref: str, region: str | None = None) -> KeyUnwrapper:
    factory = PROVIDERS.get(provider)
    if factory is not None:
        return factory(key_ref, region)
    if provider in PLANNED:
        raise ConfigError(  # noqa: TRY003
            f"SA_MASTER_KEY_KMS: {provider} isn't supported yet (ADR-0030); use aws, or a raw key"
        )
    raise ConfigError(  # noqa: TRY003
        f"SA_MASTER_KEY_KMS: unknown provider {provider!r} (expected aws:<key id or alias>)"
    )


__all__ = ["PLANNED", "PROVIDERS", "unwrapper_for"]
