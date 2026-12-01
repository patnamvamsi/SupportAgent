"""WP-218 (ADR-0027 §4): the write credential is bound only for its exact scope.

Canonical test IDs from 12-wp §WP-218 that live here:
``test_write_credential_bound_only_for_exact_scope``.
"""

from __future__ import annotations

import re
from typing import Any

import httpx
import pytest

from supportagent.adapters.control.docker_proxy import (
    CAN,
    CANNOT,
    DockerProxyControl,
    DockerProxyVerifier,
)
from supportagent.adapters.fakes.events import RecordingEventSink
from supportagent.adapters.fakes.ids import SequentialIdGenerator
from supportagent.app.control_binding import CONTROL_REQUEST, ControlBinding
from supportagent.app.onboarding_audit import OnboardingAudit
from supportagent.domain.errors import ExternalServiceError
from supportagent.ports.credentials import StoredCredential

pytestmark = pytest.mark.unit

SECRET = "tok-" + "0123456789abcdef"
CRED = f"http://supportagent:{SECRET}@sa-control:2375"
LISTED = {"sa-control-canary", "proj-feed-1"}


def _proxy(*, allow_all: bool = False, token: str = SECRET) -> httpx.MockTransport:
    """The scoped proxy (docker/control/haproxy.cfg), or one that lets everything through."""
    listed = "|".join(sorted(LISTED))
    rules = [
        ("GET", re.compile(rf"^(/v[0-9.]+)?/containers/({listed})/json$")),
        ("POST", re.compile(rf"^(/v[0-9.]+)?/containers/({listed})/(restart|stop|start)$")),
    ]

    def handle(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("authorization", "")
        if auth != httpx.BasicAuth("supportagent", token)._auth_header:
            return httpx.Response(401)
        path = request.url.path
        if not allow_all and not any(m == request.method and r.match(path) for m, r in rules):
            return httpx.Response(403)
        # Docker behind it: a container it doesn't know is a 404.
        rest = path.split("/containers/", 1)[1] if "/containers/" in path else ""
        name = rest.split("/")[0].split("?")[0]
        if "/containers/" in path and name not in LISTED and name != "create":
            return httpx.Response(404)
        if path.endswith("/json") and "/containers/" in path:
            started = "2026-12-01T09:00:00.123456789Z"
            return httpx.Response(200, json={"State": {"Running": True, "StartedAt": started}})
        if path.endswith("/images/json"):
            return httpx.Response(200, json=[])
        return httpx.Response(204)

    return httpx.MockTransport(handle)


class _Vault:
    def __init__(self) -> None:
        self.items: dict[str, StoredCredential] = {}

    def put(self, credential: StoredCredential) -> None:
        self.items[credential.request] = credential

    def get(self, request: str) -> StoredCredential | None:
        return self.items.get(request)

    def remove(self, request: str) -> bool:
        return self.items.pop(request, None) is not None

    def all(self) -> list[StoredCredential]:
        return list(self.items.values())


def _binding(transport: httpx.BaseTransport, clock: Any) -> tuple[ControlBinding, _Vault, Any]:
    vault, events = _Vault(), RecordingEventSink()
    audit = OnboardingAudit(events=events, ids=SequentialIdGenerator(), clock=clock,
                            tenant_id="acme")  # fmt: skip
    binding = ControlBinding(
        store=vault, verifier=DockerProxyVerifier(transport=transport), can=CAN, cannot=CANNOT,
        canary="sa-control-canary", audit=audit, clock=clock,
    )  # fmt: skip
    return binding, vault, events


def test_write_credential_bound_only_for_exact_scope(clock: Any) -> None:
    binding, vault, events = _binding(_proxy(), clock)
    found = binding.bind(CRED, actor="ada")
    assert found.bound, found.why
    assert {p.outcome for p in found.probes if p.kind == "cannot"} == {"refused"}
    assert vault.get(CONTROL_REQUEST) is not None and binding.credential() == CRED

    too_broad, vault2, _ = _binding(_proxy(allow_all=True), clock)
    refused = too_broad.bind(CRED, actor="ada")
    assert not refused.bound and vault2.all() == []
    assert refused.why == (
        "it can restart an unlisted container, and this credential's scope can't: HTTP 404"
    ), "Docker answering 'not found' means the proxy let the call through"

    wrong, vault3, _ = _binding(_proxy(token="other"), clock)  # noqa: S106 — a wrong one  # noqa: S106 — a wrong token
    assert not wrong.bind(CRED, actor="ada").bound and vault3.all() == []
    assert SECRET not in repr([e.payload for e in events.appended]), "never the token"


def test_a_credential_that_widens_is_unbound_on_reverify(clock: Any) -> None:
    binding, vault, _ = _binding(_proxy(), clock)
    binding.bind(CRED, actor="ada")
    widened = ControlBinding(
        store=vault, verifier=DockerProxyVerifier(transport=_proxy(allow_all=True)), can=CAN,
        cannot=CANNOT, canary="sa-control-canary",
        audit=OnboardingAudit(events=RecordingEventSink(), ids=SequentialIdGenerator(),
                              clock=clock, tenant_id="acme"),
        clock=clock,
    )  # fmt: skip
    found = widened.reverify()
    assert found is not None and not found.bound
    assert vault.get(CONTROL_REQUEST) is None, "taken out of the vault at once"


def test_the_control_reads_state_and_refuses_what_the_proxy_refuses() -> None:
    control = DockerProxyControl(CRED, transport=_proxy())
    state = control.state("proj-feed-1")
    assert state.running and state.started_at == 1796115600
    control.act("proj-feed-1", "restart")
    with pytest.raises(ExternalServiceError, match="refused restart ledger-1"):
        control.act("ledger-1", "restart")
