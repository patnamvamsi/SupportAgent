"""What a person did to recover a case, recorded with its outcome (ADR-0027 §1, WP-217).

An alerts-only system has no ticket and no work notes, so the recovery is
recorded on the case page with the outcome (ADR-0024). Each step is picked from
the known recovery kinds and a catalog service, never typed as free text:

- *restart*, *stop* or *start* a catalog service's container.

The agent may **suggest** steps it observed while the case was open, a
container that (re)started in cAdvisor's ``container_start_time_seconds``. A
suggestion is only a pre-filled row: it counts once the person submits it, and
the agent never records one on its own (ADR-0024's rule).

How recovery was **confirmed** is recorded too: the alert resolving, or a named
check (one of the case's pack probes) coming back healthy. It becomes the
distilled step's verification (§2).
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

#: The recovery kinds a person can record, with the label the form shows.
#: Their values are the action kinds WP-218 executes (ADR-0027 §3).
RECOVERY_KINDS: Mapping[str, str] = {
    "service_restart": "restarted",
    "service_stop": "stopped",
    "service_start": "started",
}
#: A recovery longer than this is recorded in the notes of the person's own tools.
MAX_RECOVERY_STEPS = 5

Confirmation = Literal["alert_resolved", "check"]


@dataclass(frozen=True, slots=True)
class RecoveryStep:
    """One step: a kind applied to a catalog service."""

    kind: str
    target: str
    #: The agent suggested it (a person still confirmed it by submitting).
    observed: bool = False

    def as_dict(self) -> dict[str, object]:
        return {"kind": self.kind, "target": self.target, "observed": self.observed}


@dataclass(frozen=True, slots=True)
class Recovery:
    steps: tuple[RecoveryStep, ...]
    confirmed_by: Confirmation | None
    #: The probe that came back healthy, when ``confirmed_by == "check"``.
    check: str | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "steps": [s.as_dict() for s in self.steps],
            "confirmed_by": self.confirmed_by,
            "check": self.check,
        }


NO_RECOVERY = Recovery(steps=(), confirmed_by=None)


@dataclass(frozen=True, slots=True)
class RecoveryOptions:
    """What a case's recovery rows may name: catalog services, and its packs' checks."""

    #: The case's service first, then its neighbours, then the rest of the catalog.
    targets: tuple[str, ...]
    #: Hypothesis ids whose probe can be named as the check that came back healthy.
    checks: tuple[str, ...]


def recovery_from(  # noqa: PLR0913 — the picked rows, and what they may name
    kinds: Sequence[str],
    targets: Sequence[str],
    observed: Collection[int],
    *,
    confirmed_by: str,
    check: str,
    services: Collection[str],
    checks: Collection[str],
) -> Recovery:
    """The rows a person submitted, validated; blank rows are skipped.

    ``kinds[i]`` and ``targets[i]`` are one row; ``observed`` holds the indexes of
    rows the agent pre-filled. A kind or service that isn't known, or a check the
    case's packs don't have, is refused with why.
    """
    steps: list[RecoveryStep] = []
    for i, (kind, target) in enumerate(zip(kinds, targets, strict=False)):
        if not kind and not target:
            continue
        if kind not in RECOVERY_KINDS:
            raise ValueError(f"step {i + 1}: pick what was done")  # noqa: TRY003
        if target not in services:
            raise ValueError(f"step {i + 1}: {target!r} isn't a catalog service")  # noqa: TRY003
        steps.append(RecoveryStep(kind, target, observed=i in observed))
    if len(steps) > MAX_RECOVERY_STEPS:
        raise ValueError(f"at most {MAX_RECOVERY_STEPS} recovery steps")  # noqa: TRY003
    if confirmed_by == "check":
        if check not in checks:
            raise ValueError(f"{check!r} isn't a check of this case's packs")  # noqa: TRY003
        return Recovery(tuple(steps), "check", check)
    if confirmed_by == "alert_resolved":
        return Recovery(tuple(steps), "alert_resolved")
    if steps:
        raise ValueError("say how you knew it had recovered")  # noqa: TRY003
    return NO_RECOVERY


def observed_starts(
    series: Iterable[Mapping[str, object]], *, opened_ts: int, until_ts: int
) -> list[RecoveryStep]:
    """Suggested steps: each service whose container started while the case was open.

    ``series`` are ``max by (service) (container_start_time_seconds)`` samples:
    ``{"labels": {"service": ...}, "value": <start time>}``. A start inside
    ``[opened_ts, until_ts]`` is suggested as a restart, oldest first; the person
    can change the kind (it may have been a start after a stop).
    """
    found: list[tuple[float, str]] = []
    for item in series:
        labels = item.get("labels")
        service = labels.get("service") if isinstance(labels, Mapping) else None
        try:
            started = float(str(item.get("value")))
        except ValueError:
            continue
        if isinstance(service, str) and service and opened_ts <= started <= until_ts:
            found.append((started, service))
    return [
        RecoveryStep("service_restart", service, observed=True)
        for _, service in sorted(found)[:MAX_RECOVERY_STEPS]
    ]


__all__ = [
    "MAX_RECOVERY_STEPS",
    "NO_RECOVERY",
    "RECOVERY_KINDS",
    "Confirmation",
    "Recovery",
    "RecoveryOptions",
    "RecoveryStep",
    "observed_starts",
    "recovery_from",
]
