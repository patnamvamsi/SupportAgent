# 0030. The master key, wrapped by a cloud KMS

- **Status:** accepted (2026-12-03: the maintainer chose AWS first, extendable to Google Cloud and Azure)
- **Date:** 2026-12-03
- **Code PR:** WP-306 part 2
- **Spec sections changed:** tech-spec 03 §3 (where the master key comes from), 05 §1 (a new optional dependency), 13-wp WP-306; `docs/deploy/cloud.md`
- **Builds on:** 03 §3 (per-tenant data keys wrapped by the master key, crypto-shred), ADR-0027 §4 (credentials sealed in the vault), ADR-0028 (the audit signing key derives from the master key)

## Context

Everything the instance seals depends on the master key: the per-tenant data keys behind every event payload and alert, the credential vault (write credentials included), and the audit report signing key. Today the key is a 64-hex-character environment variable. On a cloud platform that means the plaintext key sits in a secret store, readable by anyone who can read that secret. A KMS keeps the key that matters inside the provider's hardware, grants it to one role, and logs every use.

## Decision

1. **Wrapped, not replaced.** The 32-byte master key stays the root of 03 §3. A deployment may keep it **wrapped**: `SA_MASTER_KEY_KMS=<provider>:<key>` names the KMS key, and `SA_MASTER_KEY_WRAPPED` holds the ciphertext (base64). `SA_MASTER_KEY_KMS_REGION` is optional. Setting both the raw key (`SA_MASTER_KEY_ENV`) and a wrapped key is refused, because which one is meant would be a guess. Without a KMS, nothing changes.
2. **Unwrapped once, at start.** `bootstrap.resolve_master_key()` asks the provider to unwrap the key once per process, checks it is 32 bytes, and keeps it in memory only. A failure stops startup with a `ConfigError` that names the key but never the ciphertext or the provider's error payload.
3. **AWS KMS first.** `Decrypt` names the key (`KeyId`), so KMS refuses a ciphertext made with any other key, and uses `SYMMETRIC_DEFAULT`. Credentials and region come the standard AWS ways: an IAM role, IRSA on EKS (the Helm chart's `serviceAccount.annotations`), or the usual variables. The instance needs only `kms:Decrypt` on that one key; the operator wraps the key once with `aws kms encrypt`.
4. **Providers extend by name.** `ports.kms.KeyUnwrapper` (`unwrap(ciphertext) -> bytes`) is the whole interface; `adapters/kms` maps the provider prefix to an implementation. `gcp` (Cloud KMS) and `azure` (Key Vault) are reserved names that say "not supported yet". Adding one is a class, an entry in `PROVIDERS`, and its SDK as an optional extra; nothing else changes.
5. **The dependency.** `boto3` is the optional `aws` extra, imported only in `adapters/kms/aws.py` (an import contract enforces it). The published image installs the extra, so a wrapped key works with the image as is. CI has it through the dev group, so botocore validates the `Decrypt` request against AWS's own API model, offline.

## Consequences

- **Better:** the plaintext master key needn't be stored anywhere; access to it is one IAM permission, logged by CloudTrail; rotating who may unwrap it is an IAM change.
- **Worse:** start depends on KMS being reachable (the instance won't start without its key, as today without the variable). The image grows by the AWS SDK (about 15 MB).
- **Not decided here:** re-wrapping the master key under a new KMS key is an operator's `aws kms re-encrypt`. Rotating the master key itself stays a crypto-shred-and-rebuild, as 03 §3 says.
- **Tests:** `test_kms_wrap_unwrap` (the contract: a ciphertext opens only with its key), `test_the_source_is_raw_or_wrapped_never_both`, `test_providers_extend_by_name`, `test_the_instance_unwraps_once_and_checks_the_length`, `test_the_request_is_what_aws_kms_accepts` (botocore's stubber).
