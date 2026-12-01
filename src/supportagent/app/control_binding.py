"""Binding the write credential, once it is proven to be exactly its scope (ADR-0027 §4).

ADR-0019 binds a read credential once its probes prove it read-only. A write
credential is bound the same way, against a fixed contract instead of a
plugin's: it must **do** what it is for and be **refused** everything else.

For containers the credential is the scoped socket proxy's URL. Its probes
(``adapters.control.docker_proxy``): it can read and restart the canary
container, and it is refused restarting an unlisted container, exec, listing
images, creating and deleting containers. Anything else, or a probe that can't be
told, and nothing is stored.

The credential lives in the vault under :data:`CONTROL_REQUEST`, never the
database; each bind, unbind and re-verification is an ``access_*`` audit event
with every probe's result, redacted of the credential. :meth:`reverify` runs the
probes again (the worker's ``onboard.verify``); a credential that can now do
more is taken out of the vault at once.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from supportagent.app.onboarding_audit import OnboardingAudit
from supportagent.domain.access_verify import ProbeResult, Verdict, judge, redact
from supportagent.domain.errors import DomainValidationError
from supportagent.ports.access import AccessVerifier
from supportagent.ports.clock import Clock
from supportagent.ports.credentials import CredentialStore, StoredCredential

#: The vault key of the container control credential.
CONTROL_REQUEST = "control:docker"
#: The vault keys of record credentials: ``control:records:<db>:<table>.<column>``.
RECORDS_PREFIX = "control:records:"
_SCOPE = "this credential's scope"


@dataclass(frozen=True, slots=True)
class ControlVerdict:
    bound: bool
    why: str | None
    probes: tuple[ProbeResult, ...]


class ControlBinding:
    def __init__(  # noqa: PLR0913 — the vault, the verifier, its contract and the ports
        self,
        *,
        store: CredentialStore,
        verifier: AccessVerifier,
        can: Sequence[str],
        cannot: Sequence[str],
        canary: str,
        audit: OnboardingAudit,
        clock: Clock,
        timeout_s: float = 30.0,
        request: str = CONTROL_REQUEST,
        access: str = "container_control",
    ) -> None:
        self._store = store
        self._verifier = verifier
        self._can = tuple(can)
        self._cannot = tuple(cannot)
        self._canary = canary
        self._audit = audit
        self._clock = clock
        self._timeout_s = timeout_s
        #: The vault key: ``control:docker``, or ``control:records:<db>:<table>.<column>``.
        self._request = request
        self._access = access

    def bind(self, secret: str, *, actor: str) -> ControlVerdict:
        if not secret.strip():
            raise DomainValidationError("an empty credential")  # noqa: TRY003
        found = self._verify(secret)
        self._record(actor, found)
        if found.bound:
            self._store.put(
                StoredCredential(
                    request=self._request,
                    plugin="core",
                    access=self._access,
                    target=self._canary,
                    backend=f"first_party:{self._verifier.name}",
                    bound_ts=int(self._clock.now().timestamp()),
                    secret=secret,
                )
            )
        return found

    def unbind(self, *, actor: str, why: str = "unbound by a person") -> bool:
        removed = self._store.remove(self._request)
        if removed:
            self._audit.record("access_unbound", actor=actor,
                               detail={"request": self._request, "why": why})  # fmt: skip
        return removed

    def reverify(self, *, actor: str = "system") -> ControlVerdict | None:
        """The bound credential's probes again; ``None`` if none is bound."""
        stored = self._store.get(self._request)
        if stored is None:
            return None
        found = self._verify(stored.secret)
        self._record(actor, found)
        if not found.bound:
            self.unbind(actor=actor, why=found.why or "its probes no longer pass")
        return found

    def credential(self) -> str | None:
        stored = self._store.get(self._request)
        return stored.secret if stored is not None else None

    def _verify(self, secret: str) -> ControlVerdict:
        try:
            raw = self._verifier.verify(
                secret, self._canary, can=self._can, cannot=self._cannot,
                timeout_s=self._timeout_s,
            )  # fmt: skip
        except ValueError as exc:
            return ControlVerdict(False, redact(f"the probes didn't run: {exc}", secret), ())
        probes = tuple(
            ProbeResult(r.kind, r.probe, r.outcome, redact(r.detail, secret)) for r in raw
        )
        verdict: Verdict = judge(probes, can=self._can, cannot=self._cannot, scope=_SCOPE)
        why = None if verdict.why is None else redact(verdict.why, secret)
        return ControlVerdict(verdict.bound, why, probes)

    def _record(self, actor: str, found: ControlVerdict) -> None:
        self._audit.record(
            "access_verified",
            actor=actor,
            status="ok" if found.bound else "error",
            detail={
                "request": self._request,
                "verifier": self._verifier.name,
                "bound": found.bound,
                "why": found.why,
                "probes": [
                    {"kind": p.kind, "probe": p.probe, "outcome": p.outcome, "detail": p.detail}
                    for p in found.probes
                ],
            },
        )


__all__ = ["CONTROL_REQUEST", "RECORDS_PREFIX", "ControlBinding", "ControlVerdict"]
