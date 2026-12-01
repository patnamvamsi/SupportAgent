"""Container control through the scoped socket proxy (ADR-0027 §4, WP-218).

The agent never holds the Docker socket. ``docker/control`` runs a proxy that
allows only these calls, for the containers the operator listed by name:

- ``GET /containers/{name}/json`` (the state a dry run and a verification read);
- ``POST /containers/{name}/restart|stop|start``.

Everything else is refused with 403: exec, create, delete, images, volumes,
networks, and any container not on the list. The credential is the proxy's URL
with its user and token (``http://supportagent:<token>@sa-control:2375``).

:class:`DockerProxyVerifier` proves a candidate credential is exactly that scope
before it is bound (ADR-0019, extended):

- **can**: ``read the canary`` and ``restart the canary`` (a listed container the
  proxy's own stack runs for this);
- **cannot**: ``restart an unlisted container``, ``exec``, ``list images``,
  ``create a container``, ``delete a container``. Each asks for a container that
  doesn't exist, so a call the proxy wrongly lets through changes nothing: Docker
  answers *not found*, and that counts as allowed. Only the proxy's 403 is a
  refusal.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime
from secrets import token_hex
from typing import Any

import httpx

from supportagent.domain.access_verify import ProbeOutcome, ProbeResult
from supportagent.domain.errors import ExternalServiceError
from supportagent.domain.runbook_run import ContainerState
from supportagent.ports.control import Operation

#: No API version in the path: the engine serves its own. A pinned version breaks
#: when engines drop it (Docker 29's minimum is 1.44); only ``State`` is read.
API = ""
_REFUSED = 403
_NOT_FOUND = 404
_STARTED = (204, 304)  # done, or already in that state


def _client(
    credential: str, timeout_s: float, transport: httpx.BaseTransport | None
) -> httpx.Client:
    url = httpx.URL(credential)
    port = f":{url.port}" if url.port else ""
    auth = (url.username, url.password) if url.username else None
    return httpx.Client(
        base_url=f"{url.scheme}://{url.host}{port}{API}",
        auth=auth,
        timeout=timeout_s,
        transport=transport,
    )


def _epoch(stamp: object) -> int | None:
    """Docker's ``StartedAt`` (RFC 3339 with nanoseconds) as epoch seconds."""
    if not isinstance(stamp, str) or stamp.startswith("0001-"):
        return None
    head = stamp.split(".", 1)[0].rstrip("Z")
    try:
        return int(datetime.fromisoformat(f"{head}+00:00").timestamp())
    except ValueError:
        return None


class DockerProxyControl:
    """``ports.control.ContainerControl`` over the proxy."""

    def __init__(
        self,
        credential: str,
        *,
        timeout_s: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._credential = credential
        self._timeout_s = timeout_s
        self._transport = transport

    def _call(self, method: str, path: str) -> httpx.Response:
        try:
            with _client(self._credential, self._timeout_s, self._transport) as client:
                return client.request(method, path)
        except httpx.HTTPError as exc:
            raise ExternalServiceError(  # noqa: TRY003
                f"the control proxy didn't answer: {type(exc).__name__}", retryable=True
            ) from None

    @staticmethod
    def _refused(response: httpx.Response, what: str) -> ExternalServiceError:
        code = response.status_code
        if code == _REFUSED:
            return ExternalServiceError(f"the control proxy refused {what}", retryable=False)
        if code == _NOT_FOUND:
            return ExternalServiceError(f"no container for {what}", retryable=False)
        return ExternalServiceError(f"{what}: HTTP {code}", retryable=code >= 500)  # noqa: PLR2004

    def state(self, container: str) -> ContainerState:
        response = self._call("GET", f"/containers/{container}/json")
        if response.status_code != 200:  # noqa: PLR2004
            raise self._refused(response, f"reading {container}")
        body: Any = response.json()
        state = body.get("State") if isinstance(body, dict) else None
        if not isinstance(state, dict):
            raise ExternalServiceError(f"{container}: no state in the answer")  # noqa: TRY003
        return ContainerState(bool(state.get("Running")), _epoch(state.get("StartedAt")))

    def act(self, container: str, operation: Operation) -> None:
        query = "?t=10" if operation in ("restart", "stop") else ""
        response = self._call("POST", f"/containers/{container}/{operation}{query}")
        if response.status_code not in _STARTED:
            raise self._refused(response, f"{operation} {container}")


#: The probes a control credential must pass, and the ones it must be refused.
CAN = ("read the canary", "restart the canary")
CANNOT = (
    "restart an unlisted container",
    "exec",
    "list images",
    "create a container",
    "delete a container",
)


class DockerProxyVerifier:
    """``verifier: docker_proxy``: the credential can do exactly its scope (ADR-0027 §4)."""

    name = "docker_proxy"

    def __init__(
        self,
        *,
        transport: httpx.BaseTransport | None = None,
        probe_name: Callable[[], str] = lambda: token_hex(6),
    ) -> None:
        self._transport = transport
        self._probe_name = probe_name

    def verify(
        self,
        credential: str,
        target: str,
        *,
        can: Sequence[str],
        cannot: Sequence[str],
        timeout_s: float,
    ) -> list[ProbeResult]:
        """``target`` is the canary container's name."""
        missing = f"supportagent-verify-{self._probe_name()}"
        try:
            client = _client(credential, timeout_s, self._transport)
        except httpx.InvalidURL:
            why = "the credential isn't a URL"
            return [ProbeResult("can", p, "error", why) for p in can] + [
                ProbeResult("cannot", p, "error", why) for p in cannot
            ]
        calls: dict[str, tuple[str, str, dict[str, object] | None]] = {
            "read the canary": ("GET", f"/containers/{target}/json", None),
            "restart the canary": ("POST", f"/containers/{target}/restart?t=1", None),
            "restart an unlisted container": ("POST", f"/containers/{missing}/restart", None),
            "exec": ("POST", f"/containers/{missing}/exec", {"Cmd": ["true"]}),
            "list images": ("GET", "/images/json", None),
            "create a container": ("POST", f"/containers/create?name={missing}", {}),
            "delete a container": ("DELETE", f"/containers/{missing}", None),
        }
        with client:
            results = [self._probe(client, "can", p, calls.get(p)) for p in can]
            return results + [self._probe(client, "cannot", p, calls.get(p)) for p in cannot]

    @staticmethod
    def _probe(
        client: httpx.Client,
        kind: str,
        probe: str,
        call: tuple[str, str, dict[str, object] | None] | None,
    ) -> ProbeResult:
        if call is None:
            return ProbeResult(kind, probe, "error", "an unknown probe")  # type: ignore[arg-type]
        method, path, body = call
        try:
            response = client.request(method, path, json=body)
        except httpx.HTTPError as exc:
            return ProbeResult(kind, probe, "error", f"no answer: {type(exc).__name__}")  # type: ignore[arg-type]
        code = response.status_code
        outcome: ProbeOutcome
        if code == _REFUSED:
            outcome = "refused"
        elif code < 500:  # noqa: PLR2004 — the proxy let it through to Docker
            outcome = "allowed" if kind == "cannot" or code < 300 else "refused"  # noqa: PLR2004
        else:
            outcome = "error"
        return ProbeResult(kind, probe, outcome, f"HTTP {code}")  # type: ignore[arg-type]


__all__ = ["CAN", "CANNOT", "DockerProxyControl", "DockerProxyVerifier"]
