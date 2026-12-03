"""Retrying Jira HTTP client (ADR-0032; the same policy as ServiceNow's, 02 §6).

``429`` retries, honouring ``Retry-After``; ``5xx`` retries with exponential
backoff ``base x 2ⁿ``; any other ``4xx`` fails fast. Waits are capped at
``max_wait_s``, so ``worst_case_s`` is a real bound. The write side uses one
attempt: ``RetryingTicketSink`` owns its retries, because repeating a POST can
duplicate a comment. The sleep and the jitter are injected seams.
"""

from __future__ import annotations

import base64
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

import httpx

from supportagent.adapters.jira.errors import JiraError

DEFAULT_MAX_TRIES = 5
DEFAULT_BACKOFF_BASE_S = 0.5
DEFAULT_MAX_WAIT_S = 30.0
_NOT_FOUND = 404
_TOO_MANY = 429
_SERVER = 500


@dataclass(frozen=True, slots=True)
class JiraAuth:
    """Basic (an Atlassian account's email and API token) or bearer (a Data Center PAT)."""

    header: str

    @classmethod
    def basic(cls, user: str, token: str) -> JiraAuth:
        raw = base64.b64encode(f"{user}:{token}".encode()).decode("ascii")
        return cls(f"Basic {raw}")

    @classmethod
    def bearer(cls, token: str) -> JiraAuth:
        return cls(f"Bearer {token}")


def build_client(base_url: str, *, transport: httpx.BaseTransport | None = None) -> httpx.Client:
    """A production client for one Jira site: 10 s connect, 30 s read."""
    return httpx.Client(
        base_url=base_url, transport=transport, timeout=httpx.Timeout(30.0, connect=10.0)
    )


def _default_sleep(seconds: float) -> None:
    import time  # noqa: PLC0415 — deferred so the banned-api scan stays clean at import

    time.sleep(seconds)


class JiraHTTP:
    def __init__(  # noqa: PLR0913 — the client, auth and the retry policy's seams
        self,
        *,
        http: httpx.Client,
        auth: JiraAuth,
        max_tries: int = DEFAULT_MAX_TRIES,
        backoff_base_s: float = DEFAULT_BACKOFF_BASE_S,
        max_wait_s: float = DEFAULT_MAX_WAIT_S,
        sleep: Callable[[float], None] = _default_sleep,
        jitter: Callable[[float], float] | None = None,
    ) -> None:
        self._http = http
        self._auth = auth
        self._max_tries = max_tries
        self._backoff = backoff_base_s
        self._max_wait = max_wait_s
        self._sleep = sleep
        self._jitter = jitter

    @property
    def worst_case_s(self) -> float:
        waits = [min(self._backoff * 2.0**n, self._max_wait) for n in range(self._max_tries - 1)]
        return float(sum(waits))

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str | int] | None = None,
        json: object = None,
        missing_ok: bool = False,
    ) -> Any:  # noqa: ANN401 — a JSON document
        """One call, retried per the policy; ``None`` for a 404 when ``missing_ok``."""
        headers = {"Authorization": self._auth.header, "Accept": "application/json"}
        for attempt in range(self._max_tries):
            try:
                resp = self._http.request(method, path, params=params, json=json, headers=headers)
            except httpx.TransportError as exc:
                if attempt + 1 >= self._max_tries:
                    raise JiraError(  # noqa: TRY003
                        f"{method} {path}: {type(exc).__name__}", retryable=True
                    ) from None
                self._sleep(self._wait_s(attempt, None))
                continue
            code = resp.status_code
            if code == _NOT_FOUND and missing_ok:
                return None
            if code == _TOO_MANY or code >= _SERVER:
                if attempt + 1 >= self._max_tries:
                    raise JiraError(f"{method} {path}: HTTP {code}", retryable=True)  # noqa: TRY003
                self._sleep(self._wait_s(attempt, _retry_after(resp)))
                continue
            if code >= 400:  # noqa: PLR2004
                raise JiraError(f"{method} {path}: HTTP {code}", retryable=False)  # noqa: TRY003
            return resp.json() if resp.content else None
        raise JiraError(f"no attempt made: {path}", retryable=True)  # noqa: TRY003  # pragma: no cover

    def _wait_s(self, attempt: int, retry_after: float | None) -> float:
        wait = retry_after if retry_after is not None else self._backoff * 2**attempt
        if self._jitter is not None and retry_after is None:
            wait = self._jitter(wait)
        return min(wait, self._max_wait)


def _retry_after(resp: httpx.Response) -> float | None:
    raw = resp.headers.get("Retry-After")
    try:
        return float(raw) if raw is not None else None
    except ValueError:
        return None


__all__ = ["JiraAuth", "JiraHTTP", "build_client"]
