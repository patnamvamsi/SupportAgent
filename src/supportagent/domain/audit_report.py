"""The audit report's form (WP-304, ADR-0028): plain JSON, redacted, then signed.

Pure helpers the report service and ``audit verify`` share: what is signed
(the canonical JSON of the report without its ``signature``), how every
string is redacted before signing, and how a report is checked against a
public key an auditor trusts.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping

from supportagent.domain.hashing import JsonValue, canonical_json

#: The report format; a reader refuses a version it doesn't know.
REPORT_VERSION = 1

#: ``(text) -> (redacted text, counts by class)``.
Redact = Callable[[str], tuple[str, Mapping[str, int]]]
#: ``(public key, data, signature) -> valid``.
Verify = Callable[[str, bytes, str], bool]


def plain(value: object) -> JsonValue:
    """``value`` as canonical-JSON-safe data: a float becomes its text, a tuple a list."""
    if isinstance(value, bool) or value is None or isinstance(value, (int, str)):
        return value
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, Mapping):
        return {str(k): plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    return str(value)


def redact_strings(value: JsonValue, redact: Redact, counts: dict[str, int]) -> JsonValue:
    """Every string in ``value`` through ``redact``; ``counts`` adds up what was found."""
    if isinstance(value, str):
        text, found = redact(value)
        for cls, n in found.items():
            counts[cls] = counts.get(cls, 0) + n
        return text
    if isinstance(value, dict):
        return {k: redact_strings(v, redact, counts) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_strings(v, redact, counts) for v in value]
    return value


def signed_bytes(report: Mapping[str, object]) -> bytes:
    """What the signature covers: the report without ``signature``, canonical JSON."""
    body = {k: v for k, v in report.items() if k != "signature"}
    return canonical_json(body).encode("utf-8")


def check(report: Mapping[str, object], public_key: str, verify: Verify) -> tuple[bool, str]:
    """Whether ``report`` was signed by ``public_key`` and not changed since, and why not."""
    if report.get("report_version") != REPORT_VERSION:
        return False, f"unknown report version {report.get('report_version')!r}"
    signature = report.get("signature")
    value = signature.get("value") if isinstance(signature, Mapping) else None
    if not isinstance(signature, Mapping) or not isinstance(value, str):
        return False, "the report has no signature"
    if signature.get("public_key") != public_key:
        return False, "signed with another key than the one given"
    try:
        data = signed_bytes(report)
    except (TypeError, ValueError) as exc:
        return False, f"the report isn't canonical JSON: {exc}"
    if not verify(public_key, data, value):
        return False, "the signature doesn't match: the report was changed or forged"
    return True, "the signature matches"


__all__ = ["REPORT_VERSION", "Redact", "Verify", "check", "plain", "redact_strings", "signed_bytes"]
