"""Tool onboarding (WP-302, ADR-0029): a bound tool's identity, its eval cases, and the gate.

A binding (a capability served by an MCP server's tool) is enabled only when
its current hash has passing evals, a trust review and an admin's approval.
The hash covers everything that decides what the binding does, so a changed
registration starts over.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from supportagent.domain.hashing import JsonValue, payload_hash
from supportagent.domain.model.tool_eval import ToolEvalCase

#: At least this many eval cases, and at least one of them a failure mode.
MIN_CASES = 3


def binding_identity(  # noqa: PLR0913 — every field that decides what the binding does
    *,
    capability: str,
    server_url: str,
    tool: str,
    trust_class: str,
    tier: str,
    profile: str,
    args: Mapping[str, str | int | bool],
) -> dict[str, JsonValue]:
    """What a binding is, as hashed: change any of it and it needs the review again."""
    return {
        "capability": capability,
        "server_url": server_url,
        "tool": tool,
        "class": trust_class,
        "tier": tier,
        "profile": profile,
        "args": dict(sorted(args.items())),
    }


def binding_hash(identity: Mapping[str, JsonValue]) -> str:
    return payload_hash(dict(identity))


@dataclass(frozen=True, slots=True)
class CaseResult:
    id: str
    kind: str
    passed: bool
    detail: str


def judge(cases: Sequence[ToolEvalCase], results: Sequence[CaseResult]) -> tuple[bool, str]:
    """Whether a run is enough to enable the binding, and why not."""
    if len(cases) < MIN_CASES:
        return False, f"{len(cases)} eval case(s): at least {MIN_CASES} are needed"
    if not any(c.kind == "fails" for c in cases):
        return False, "no failure-mode case: at least one must expect the tool to fail"
    failed = [r.id for r in results if not r.passed]
    if failed:
        return False, f"failed: {', '.join(failed)}"
    return True, f"all {len(results)} cases passed"


@dataclass(frozen=True, slots=True)
class ReviewState:
    """A binding's review, for its current hash."""

    evals_passed: bool
    reviewed: bool
    approved: bool
    revoked: bool

    @property
    def enabled(self) -> bool:
        return self.evals_passed and self.reviewed and self.approved

    def waiting_for(self) -> str | None:
        """What the binding still needs, in order; ``None`` once it's enabled."""
        if not self.evals_passed:
            return "passing eval cases (supportagent tool eval)"
        if not self.reviewed:
            return "a trust review on /ui/tools"
        if not self.approved:
            again = " again (it was revoked)" if self.revoked else ""
            return f"an admin's approval on /ui/tools{again}"
        return None


__all__ = [
    "MIN_CASES",
    "CaseResult",
    "ReviewState",
    "ToolEvalCase",
    "binding_hash",
    "binding_identity",
    "judge",
]
