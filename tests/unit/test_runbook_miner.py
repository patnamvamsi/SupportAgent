"""WP-217 (ADR-0027 §2, ARCH §10.1): runbooks distilled from real recurrences, then deployed.

Canonical test IDs from 12-wp §WP-217 that live here:
``test_miner_requires_n_recurrences``, ``test_distilled_runbook_passes_schema_and_cel_compile``,
``test_holdout_disjoint_check_enforced``, ``test_versions_row_written_on_deploy``,
``test_rollback_restores_previous_active``.
"""

from __future__ import annotations

import json
from datetime import date
from typing import Any

import pytest
import sqlalchemy as sa

from supportagent.adapters.cel.check import CelCheckCompiler
from supportagent.adapters.db.uow import SqlUnitOfWork
from supportagent.app.runbook_versions import RunbookVersions, parse_doc
from supportagent.domain.errors import ConfigError, DomainValidationError
from supportagent.domain.model.catalog import Catalog, ServiceEntry
from supportagent.domain.runbook_mine import Recurrence, draft_doc, mine

pytestmark = pytest.mark.unit

TENANT = "acme"
STEPS = (("service_stop", "consumer"), ("service_restart", "feed"), ("service_start", "consumer"))
CATALOG = Catalog(
    version="1",
    services=[
        ServiceEntry(name="feed", container="proj-feed-1"),
        ServiceEntry(name="consumer", container="proj-consumer-1"),
    ],
)
_LOGS_SCHEMA = {"type": "object", "properties": {"query": {"type": "string"},
                                                 "count": {"type": "integer"}}}  # fmt: skip
#: Each hypothesis's probe check, compiled for real (a broken one doesn't compile).
_PROBES = {
    "compose_stalled": 'result.query.contains("{service=") && result.count == 0',
    "broken_probe": "result.count ==",
}


def _compile(hypothesis: str) -> str | None:
    expr = _PROBES.get(hypothesis)
    if expr is None:
        return f"no pack probe with a compiled check for {hypothesis!r}"
    try:
        CelCheckCompiler().compile(expr, _LOGS_SCHEMA)
    except ConfigError as exc:
        return str(exc)
    return None


def _r(n: int, *, fp: str | None = None, **kw: Any) -> Recurrence:
    fields: dict[str, Any] = {
        "case_id": f"case_{n:02d}",
        "opened_ts": 1_000 * n,
        "fingerprint": fp or f"fp_{n}",
        "service": "feed",
        "hypothesis": "compose_stalled",
        "steps": STEPS,
        "confirmed_by": "alert_resolved",
    }
    return Recurrence(**(fields | kw))


def test_miner_requires_n_recurrences(db: Any, clock: Any, ids: Any) -> None:
    assert mine([_r(1), _r(2)]) == [], "two cases aren't a pattern"
    other = _r(3, steps=(("service_restart", "feed"),))
    assert mine([_r(1), _r(2), other]) == [], "a different recovery is a different group"
    (draft,) = mine([_r(n) for n in range(1, 4)])
    assert draft.training == ("case_01", "case_02", "case_03") and draft.holdout == ()
    assert not draft.deployable, "with no holdout yet, the next recurrence is the test"
    # Drills, false alarms and unconfirmed causes aren't recurrences.
    for n in range(1, 4):
        _seed(db, n, drill=n == 3)
    _seed(db, 4, false_alarm=True)
    _seed(db, 5, cause="wrong")
    versions = _versions(db, clock, ids)
    assert len(versions.recurrences()) == 2
    assert versions.mine() == []
    _seed(db, 6)
    assert len(versions.mine()) == 1
    assert versions.mine() == [], "the same draft is written once"


def test_distilled_runbook_passes_schema_and_cel_compile(db: Any, clock: Any, ids: Any) -> None:
    (draft,) = mine([_r(n, confirmed_by="check:compose_stalled") for n in range(1, 5)])
    doc = draft_doc(draft, today=date(2026, 12, 1))
    matter = parse_doc(doc)
    assert matter.sop is not None
    assert [(s.kind.value, s.target) for s in matter.sop.steps] == list(STEPS)
    assert matter.sop.steps[-1].verify == "check:compose_stalled"
    versions = _versions(db, clock, ids)
    assert versions.validate(doc) == []
    broken = doc.replace("check:compose_stalled", "check:broken_probe")
    (problem,) = versions.validate(broken)
    assert "not valid CEL" in problem
    unknown = doc.replace('"target": "feed"', '"target": "ledger"')
    assert any("isn't a catalog service" in p for p in versions.validate(unknown))
    assert "front matter" in versions.validate("no front matter")[0]


def test_holdout_disjoint_check_enforced() -> None:
    clean = mine([_r(n) for n in range(1, 5)])[0]
    assert clean.holdout == ("case_04",) and clean.disjoint and clean.deployable
    twin = mine([*(_r(n) for n in range(1, 4)), _r(4, fp="fp_2")])[0]
    assert not twin.deployable
    assert twin.why_not == ("holdout cases share a training case's signature: case_04",)
    early = mine([_r(1), _r(2), _r(3, opened_ts=9_000), _r(4, opened_ts=9_000)])[0]
    assert any("not after every training case" in w for w in early.why_not)


def test_versions_row_written_on_deploy(db: Any, clock: Any, ids: Any) -> None:
    for n in range(1, 5):
        _seed(db, n)
    versions = _versions(db, clock, ids)
    (version_id,) = versions.mine()
    (draft,) = versions.versions()
    assert (draft.active, draft.approved_by, draft.disjoint) == (False, None, True)
    assert versions.active() == [], "a draft isn't live"
    deployed = versions.deploy(version_id, "user_ada")
    assert (deployed.active, deployed.approved_by) == (True, "user_ada")
    assert deployed.report["training"] == ["case_01", "case_02", "case_03"]
    assert deployed.report["holdout"] == ["case_04"]
    ((meta, sop),) = versions.active()
    assert meta.doc_id == draft.artifact and sop.when == ("compose_stalled",)


def test_a_draft_that_fails_its_holdout_check_cant_be_deployed(
    db: Any, clock: Any, ids: Any
) -> None:
    for n in range(1, 4):
        _seed(db, n)
    _seed(db, 4, fp="fp_1")
    versions = _versions(db, clock, ids)
    (version_id,) = versions.mine()
    with pytest.raises(DomainValidationError, match="holdout check"):
        versions.deploy(version_id, "user_ada")
    with db.connect() as conn, pytest.raises(sa.exc.IntegrityError):
        conn.execute(sa.text("UPDATE versions SET active = 1"))  # the CHECK holds the line too


def test_rollback_restores_previous_active(db: Any, clock: Any, ids: Any) -> None:
    for n in range(1, 5):
        _seed(db, n)
    versions = _versions(db, clock, ids)
    (first,) = versions.mine()
    versions.deploy(first, "user_ada")
    clock.advance(86_400)  # the next day's draft: a newer case joins the same group
    _seed(db, 5)
    (second,) = versions.mine()
    clock.advance(60)
    versions.deploy(second, "user_ada")
    assert [v.id for v in versions.versions() if v.active] == [second]
    artifact = versions.versions()[0].artifact
    restored = versions.rollback(artifact)
    assert restored is not None and restored.id == first
    assert [v.id for v in versions.versions() if v.active] == [first]
    assert versions.rollback(artifact) is None, "nothing deployed before the first"
    assert [v for v in versions.versions() if v.active] == []


# --- seeding ------------------------------------------------------------------


def _versions(db: Any, clock: Any, ids: Any) -> RunbookVersions:
    return RunbookVersions(uow=SqlUnitOfWork(db), catalog=CATALOG, compile_check=_compile,
                           clock=clock, ids=ids, tenant_id=TENANT)  # fmt: skip


_RCA = {
    "outcome": "SUPPORTED",
    "supported_by": "silent",
    "evidence": [{"step": "silent", "hypothesis": "compose_stalled", "ok": True, "ran": True}],
}


def _seed(  # noqa: PLR0913 — one case's outcome fields
    db: Any,
    n: int,
    *,
    fp: str | None = None,
    drill: bool = False,
    false_alarm: bool = False,
    cause: str = "right",
) -> None:
    case_id = f"case_{n:02d}"
    outcome = {
        "source": "case",
        "classification": "runtime/stalled",
        "cause": cause,
        "drill": drill,
        "false_alarm": false_alarm,
        "recovery": {
            "steps": [{"kind": k, "target": t, "observed": False} for k, t in STEPS],
            "confirmed_by": "alert_resolved",
            "check": None,
        },
    }
    with db.begin() as conn:
        if n == 1 or not conn.execute(sa.text("SELECT 1 FROM users WHERE id = 'user_ada'")).first():
            conn.execute(
                sa.text(
                    "INSERT INTO users (id, tenant_id, email, name, created_ts) "
                    "VALUES ('user_ada', :t, 'ada@acme.test', 'Ada', 1)"
                ),
                {"t": TENANT},
            )
        conn.execute(
            sa.text(
                "INSERT INTO cases (id, tenant_id, fingerprint, origin, status, opened_ts, "
                "last_alert_ts, trace_id, service, resolved_ts) VALUES (:id, :t, :fp, 'alert', "
                "'resolved', :ts, :ts, :tr, 'feed', :ts)"
            ),
            {"id": case_id, "t": TENANT, "fp": fp or f"fp_{n}", "ts": 1_000 * n, "tr": f"tr_{n}"},
        )
        conn.execute(
            sa.text(
                "INSERT INTO feedback (id, tenant_id, case_id, kind, payload, ts) "
                "VALUES (:id, :t, :c, 'outcome', :p, :ts)"
            ),
            {"id": f"fb_{n}", "t": TENANT, "c": case_id, "p": json.dumps(outcome), "ts": n},
        )
        conn.execute(
            sa.text(
                "INSERT INTO rca_artifacts (id, tenant_id, case_id, outcome, artifact_json, "
                "created_ts) VALUES (:id, :t, :c, 'SUPPORTED', :a, 0)"
            ),
            {"id": f"rca_{n}", "t": TENANT, "c": case_id, "a": json.dumps(_RCA)},
        )


def test_an_admin_deploys_and_rolls_back_from_the_page(
    db: Any, clock: Any, ids: Any, master_key: bytes
) -> None:
    from supportagent.adapters.fakes.oidc import FakeOIDC  # noqa: PLC0415
    from tests.unit.api_support import ADA, login, make_client  # noqa: PLC0415

    for n in range(1, 5):
        _seed(db, n)
    versions = _versions(db, clock, ids)
    (version_id,) = versions.mine()
    oidc = FakeOIDC()
    http = make_client(db, clock, ids, master_key, oidc, runbook_versions=lambda: versions)
    login(http, oidc, ADA)
    page = http.get("/ui/runbooks").text
    assert "trained on case_01, case_02, case_03" in page and ">Deploy<" in page
    form = {"csrf_token": http.cookies["sa_csrf"]}
    done = http.post(f"/ui/runbooks/{version_id}/deploy", data=form, follow_redirects=False)
    assert done.status_code == 303, done.text[:300]
    (live,) = [v for v in versions.versions() if v.active]
    assert live.approved_by is not None, "deployed by the signed-in person"
    assert "Roll back" in http.get("/ui/runbooks").text
    back = http.post(f"/ui/runbooks/{version_id}/rollback", data=form, follow_redirects=False)
    assert back.status_code == 303 and not any(v.active for v in versions.versions())
