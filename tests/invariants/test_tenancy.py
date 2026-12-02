"""WP-305: tenants don't see each other's rows, keys or credentials.

Canonical test IDs from 13-wp §WP-305 that live here:
``test_every_repository_query_tenant_scoped``, ``test_cross_tenant_read_denied``,
``test_tenant_crypto_shred``, ``test_control_credentials_never_cross_tenants``.
"""

from __future__ import annotations

import ast
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from cryptography.exceptions import InvalidTag

from supportagent.adapters.crypto.aead import Aead
from supportagent.adapters.crypto.vault import FileCredentialVault
from supportagent.adapters.db.repos.cases import CaseRepo
from supportagent.adapters.fakes.clock import FrozenClock
from supportagent.app.graph import GraphBuild
from supportagent.app.graph_review import GraphReview
from supportagent.domain.errors import ConfigError
from supportagent.domain.graph import NodeFact, build
from supportagent.ports.credentials import StoredCredential

SRC = Path(__file__).resolve().parents[2] / "src" / "supportagent"
_TEXT_SCOPED = re.compile(r"tenant_id\s*(=|IN\b)", re.I)
_CORE_SCOPED = re.compile(r"tenant_id\s*==")
_READ_OR_WRITE = re.compile(r"^\s*(SELECT|UPDATE|DELETE)\b|\bUNION\s+SELECT\b", re.I)

#: Statements that read or write across tenants on purpose, by (file, function).
ACROSS_TENANTS: dict[tuple[str, str], str] = {
    ("adapters/db/probe.py", "current_revision"): "Alembic's own table has no tenant",
    ("app/gate.py", "expire_due"): "the worker expires every tenant's stale proposals",
    ("app/setup.py", "login"): "a session names its user, and the row names the tenant",
    ("adapters/db/repos/leases.py", "release"): "leases are process locks, not tenant data",
    ("adapters/db/repos/outbox.py", "claim_next"): "the worker claims every tenant's sends",
    ("adapters/db/repos/outbox.py", "_update_claimed"): "fenced by the claim's own timestamp",
    ("adapters/db/repos/webhooks.py", "claim"): "expired nonces are deleted for everyone",
}


def _statements() -> list[tuple[str, str, int, str, bool]]:
    """Every SQL statement in src: (file, function, line, text, is_core)."""
    found: list[tuple[str, str, int, str, bool]] = []
    for path in sorted(SRC.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        rel = path.relative_to(SRC).as_posix()
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(fn):
                if not isinstance(node, ast.Call):
                    continue
                name = getattr(node.func, "attr", getattr(node.func, "id", ""))
                if name == "text" and node.args:
                    sql = " ".join(
                        n.value
                        for n in ast.walk(node.args[0])
                        if isinstance(n, ast.Constant) and isinstance(n.value, str)
                    )
                    if _READ_OR_WRITE.search(sql):
                        found.append((rel, fn.name, node.lineno, sql, False))
                elif (
                    name in {"select", "update", "delete"}
                    and getattr(getattr(node.func, "value", None), "id", "") == "sa"
                ):
                    stmt = next(
                        (
                            s
                            for s in ast.walk(fn)
                            if isinstance(s, ast.stmt)
                            and not isinstance(s, ast.FunctionDef)
                            and s.lineno <= node.lineno <= (s.end_lineno or s.lineno)
                            and not isinstance(s, (ast.With, ast.If, ast.For, ast.Try))
                        ),
                        None,
                    )
                    text = ast.get_source_segment(source, stmt) if stmt else ""
                    found.append((rel, fn.name, node.lineno, text or "", True))
    return found


def test_every_repository_query_tenant_scoped() -> None:
    statements = _statements()
    assert len(statements) > 100, "the scan found the code's SQL"
    unscoped = []
    for rel, fn, line, sql, core in statements:
        scoped = (_CORE_SCOPED if core else _TEXT_SCOPED).search(sql)
        if not scoped and (rel, fn) not in ACROSS_TENANTS:
            unscoped.append(f"{rel}:{line} ({fn}): {' '.join(sql.split())[:90]}")
    assert not unscoped, "statements without a tenant filter:\n" + "\n".join(unscoped)
    used = {(rel, fn) for rel, fn, *_ in statements}
    assert set(ACROSS_TENANTS) <= used, "an allowlisted function no longer exists"


def _facts(tenant: str, graph_review_db: Any, clock: FrozenClock) -> GraphReview:
    return GraphReview(uow=graph_review_db, clock=clock, tenant_id=tenant)


def test_cross_tenant_read_denied(db: Any, uow: Any) -> None:
    """Two tenants with the same fact keep two rows; one's review never touches the other's."""
    clock = FrozenClock(start=datetime(2026, 12, 2, tzinfo=UTC))
    graph = build([NodeFact("service:api", "Service", "git:repo/compose.yaml", 1, "test")])
    built = GraphBuild(graph=graph)
    acme, beta = _facts("acme", uow, clock), _facts("beta", uow, clock)
    acme.save(built, {})
    beta.save(built, {})
    (mine,) = acme.facts()
    (theirs,) = beta.facts()
    assert mine.id == theirs.id, "the same fact hashes to the same id in each tenant"
    acme.decide([mine.id], "confirmed", actor="ada")
    assert acme.facts()[0].status == "confirmed"
    assert beta.facts()[0].status == "proposed", "acme's review didn't reach beta's row"

    with uow:
        uow.connection.execute(
            sa.text(
                "INSERT INTO cases (id, tenant_id, fingerprint, origin, status, opened_ts, "
                "last_alert_ts, trace_id) VALUES ('case_a', 'acme', 'fp', 'alert', 'open', 1, 1, "
                "'tr_a')"
            )
        )
        uow.commit()
    with uow:
        repo = CaseRepo(uow)
        assert repo.get("case_a", tenant_id="acme") is not None
        assert repo.get("case_a", tenant_id="beta") is None, "another tenant's case isn't found"


def test_tenant_crypto_shred(db: Any, uow: Any, aead: Aead) -> None:
    """Shredding one tenant's key leaves every other tenant readable."""
    with uow:
        gone = aead.encrypt("acme", b"acme's payload")
        kept = aead.encrypt("beta", b"beta's payload")
        uow.commit()
    with uow:
        aead.shred("acme")
        uow.commit()
    with uow, pytest.raises(InvalidTag):
        aead.decrypt("acme", gone)
    with uow:
        assert aead.decrypt("beta", kept) == b"beta's payload"


def test_control_credentials_never_cross_tenants(tmp_path: Path) -> None:
    """A vault opened as another tenant can't read, or be fooled by, this tenant's entries."""
    key = b"test" * 8
    path = tmp_path / "credentials.vault"
    acme = FileCredentialVault(path, master_key=key, tenant_id="acme")
    acme.put(
        StoredCredential(
            request="control:docker",
            plugin="control",
            access="write",
            target="sa-control",
            backend="first_party:docker_proxy",
            bound_ts=1,
            secret="http://supportagent:token@sa-control:2375",  # noqa: S106 — a fake
        )
    )
    assert acme.get("control:docker") is not None
    beta = FileCredentialVault(path, master_key=key, tenant_id="beta")
    try:
        found = beta.get("control:docker")
    except (ConfigError, InvalidTag, ValueError):  # refusing to open it is as good
        found = None
    assert found is None, "beta can't read acme's control credential"
