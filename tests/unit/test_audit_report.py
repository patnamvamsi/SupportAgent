"""WP-304 (ADR-0028): any trace → a signed audit report of its case.

A recovery runbook runs end to end (proposed with its dry run, approved,
carried out, verified), with an RCA artifact, a recorded outcome, a control
credential's verification and a model call on the case's trace. The report
must name every decision and who made it, carry no secret, and verify only
against the instance's key and only unchanged.

Canonical test IDs from 13-wp §WP-304: ``test_audit_report_complete_for_trace``,
``test_audit_report_signature_verifies``, ``test_audit_report_no_secrets``.
"""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest
import sqlalchemy as sa

from supportagent.adapters.crypto.signing import Ed25519ReportSigner, verify_signature
from supportagent.adapters.db.repos.events import SqlEventSink
from supportagent.adapters.llm.detectors import outbound_detectors
from supportagent.adapters.llm.redact import Redactor
from supportagent.app.audit_report import AuditReportService
from supportagent.app.onboarding_audit import OnboardingAudit
from supportagent.domain.audit_report import check
from supportagent.domain.errors import NotFound
from supportagent.domain.events import EventKind
from supportagent.domain.model.event import Event
from tests.unit.test_runbook_steps import CASE, TENANT, TRACE, World, _matches

pytestmark = pytest.mark.unit

SECRET = "AKIA" + "ABCDEFGHIJKLMNOP"
VERSIONS = {"taxonomy": "1.1.0", "packs": "common@1.0.0", "calibration": "smoke:m:abc"}


def _redact(text: str) -> tuple[str, dict[str, int]]:
    found = Redactor(detectors=outbound_detectors()).redact(text)
    return found.text, found.counts_by_class


def _service(uow: Any, sink: Any, clock: Any, master_key: bytes) -> AuditReportService:
    return AuditReportService(
        uow=uow,
        events=sink,
        signer=Ed25519ReportSigner(master_key=master_key, tenant_id=TENANT),
        redact=_redact,
        clock=clock,
        tenant_id=TENANT,
    )


@pytest.fixture
def report(  # noqa: PLR0913, PLR0917 — the fixtures a full case needs
    db: Any, uow: Any, clock: Any, ids: Any, aead: Any, master_key: bytes
) -> Any:
    sink = SqlEventSink(uow=uow, cipher=aead)
    world = World(db, uow, clock, ids, sink)
    decision = {"outcome": "safe_default", "reason": "class-not-ready", "versions": VERSIONS}
    with db.begin() as conn:
        conn.execute(
            sa.text("UPDATE cases SET decision_json = :d WHERE id = :c"),
            {"d": json.dumps(decision), "c": CASE},
        )
        artifact = {"outcome": "SUPPORTED", "plan": "runbook:compose", "reason": "checks held",
                    "supported_by": "compose_stalled", "hypotheses": ["compose_stalled"],
                    "evidence": [{"step": "s1", "ok": True}],
                    "claims": [{"text": "the feed stopped", "cites": ["F1"]}]}  # fmt: skip
        conn.execute(
            sa.text(
                "INSERT INTO rca_artifacts (id, tenant_id, case_id, outcome, artifact_json, "
                "created_ts) VALUES ('rca_1', :t, :c, 'SUPPORTED', :a, 2)"
            ),
            {"t": TENANT, "c": CASE, "a": json.dumps(artifact)},
        )
        outcome = {"label": "runtime/stalled", "note": f"rotated key {SECRET}"}
        conn.execute(
            sa.text(
                "INSERT INTO feedback (id, tenant_id, case_id, kind, payload, ts) "
                "VALUES ('fb_1', :t, :c, 'outcome', :p, 3)"
            ),
            {"t": TENANT, "c": CASE, "p": json.dumps(outcome)},
        )
    with uow:
        llm = {"v": 1, "slot": "classify", "model": "m", "resolved_model": "m-served",
               "prompt_version": "v3", "rendered_prompt_hash": "h"}  # fmt: skip
        sink.append(
            Event(
                id="evt_llm",
                tenant_id=TENANT,
                trace_id=TRACE,
                span_id="classify",
                parent_span_id=None,
                kind=EventKind.LLM,
                actor="agent",
                model="m-served",
                payload=llm,
                ts=clock.now(),
            )
        )
        OnboardingAudit(events=sink, ids=ids, clock=clock, tenant_id=TENANT).record(
            "access_verified",
            actor="user_ada",
            detail={"request": "control:docker", "verifier": "docker_proxy", "bound": True,
                    "why": None, "probes": [{"kind": "cannot", "probe": "exec",
                                             "outcome": "refused", "detail": "HTTP 403"}]},
        )  # fmt: skip
        uow.commit()

    world.runbooks.start(CASE, TRACE, _matches(world.sop), "rca_1")
    assert world.approve_and_run().status == "sent"
    assert world.runbooks.advance() == 1
    with db.begin() as conn:  # a second approver's signature, as a two-person kind records
        conn.execute(
            sa.text(
                "INSERT INTO approval_signatures (id, tenant_id, proposal_id, approver_id, "
                "payload_hash, signed_ts) SELECT 'sig_bob', tenant_id, id, 'user_bob', "
                "payload_hash, 4 FROM proposals WHERE action_kind = 'service_restart' "
                "ORDER BY created_at_ts, id LIMIT 1"
            )
        )
    return _service(uow, sink, clock, master_key), master_key


def test_audit_report_complete_for_trace(report: Any) -> None:
    service, _ = report
    found = service.report(TRACE)
    assert found["case"]["id"] == CASE and found["subject"]["traces"] == [TRACE]
    assert found["decision"]["reason"] == "class-not-ready"
    assert found["versions"]["decision"] == VERSIONS, "what decided it"
    assert found["versions"]["models"] == [
        {"slot": "classify", "model": "m", "served": "m-served", "prompt": "v3"}
    ]
    (rca,) = found["rca"]
    assert (rca["outcome"], rca["supported_by"]) == ("SUPPORTED", "compose_stalled")
    assert rca["claims"] == [{"text": "the feed stopped", "cites": ["F1"]}]

    first, second = found["proposals"]
    assert first["kind"] == "service_restart"
    assert first["payload"]["dry_run"]["container"] == "proj-consumer-1", "what was approved"
    (approval,) = first["approvals"]
    assert approval["approver"] == "user_ada" and approval["payload_hash"] == first["payload_hash"]
    assert [s["approver"] for s in first["signatures"]] == ["user_bob"]
    assert first["runbook_step"]["status"] == "verified"
    (send,) = first["sends"]
    assert send["status"] == "done" and send["payload_hash"] == first["payload_hash"]
    assert send["authorization"] == {"approval": send["authorization"]["approval"]}
    assert second["status"] == "pending_approval" and second["sends"] == []
    assert found["versions"]["runbooks"] == [
        {"sop": "sop-feed", "sop_hash": first["runbook_step"]["sop_hash"]}
    ]

    kinds = {line["kind"] for line in found["timeline"]}
    assert {"llm", "gate", "send"} <= kinds, kinds
    assert all("summary" in line and "payload" not in line for line in found["timeline"])
    assert found["outcomes"][0]["outcome"]["label"] == "runtime/stalled"
    (control,) = found["control"]
    assert (control["action"], control["bound"]) == ("access_verified", True)
    assert control["probes"][0]["outcome"] == "refused"

    by_case = service.report(CASE)
    assert by_case["proposals"] == found["proposals"], "the case id names the same report"
    with pytest.raises(NotFound):
        service.report("trace_nothing")


def test_audit_report_signature_verifies(report: Any, uow: Any, clock: Any, aead: Any) -> None:
    service, master_key = report
    found = service.report(TRACE)
    signer = Ed25519ReportSigner(master_key=master_key, tenant_id=TENANT)
    assert found["signature"]["key_id"] == signer.key_id
    ok, why = check(found, signer.public_key, verify_signature)
    assert ok, why
    again = json.loads(json.dumps(found))  # as an auditor reads the file
    assert check(again, signer.public_key, verify_signature)[0]

    changed = copy.deepcopy(found)
    changed["proposals"][0]["approvals"][0]["approver"] = "user_eve"
    assert check(changed, signer.public_key, verify_signature) == (
        False,
        "the signature doesn't match: the report was changed or forged",
    )
    other = Ed25519ReportSigner(master_key=b"other" * 6 + b"xx", tenant_id=TENANT)
    assert not check(found, other.public_key, verify_signature)[0], "only the trusted key"
    forged = copy.deepcopy(found) | {"signature": dict(found["signature"]) | {
        "public_key": other.public_key}}  # fmt: skip
    assert not check(forged, signer.public_key, verify_signature)[0]
    tenant_b = Ed25519ReportSigner(master_key=master_key, tenant_id="other")
    assert tenant_b.public_key != signer.public_key, "each tenant signs with its own key"


def test_audit_report_no_secrets(report: Any) -> None:
    service, _ = report
    found = service.report(TRACE)
    text = json.dumps(found)
    assert SECRET not in text
    assert found["redacted"].get("aws_access_key", 0) >= 1, found["redacted"]
    assert "<AWS_ACCESS_KEY_1>" in found["outcomes"][0]["outcome"]["note"]


def test_an_admin_downloads_the_report_and_the_cli_verifies_it(  # noqa: PLR0913, PLR0917
    report: Any, db: Any, clock: Any, ids: Any, master_key: bytes, tmp_path: Any
) -> None:
    from typer.testing import CliRunner  # noqa: PLC0415

    from supportagent.adapters.fakes.oidc import FakeOIDC  # noqa: PLC0415
    from supportagent.entrypoints.cli.main import app  # noqa: PLC0415
    from tests.unit.api_support import ADA, BOB, login, logout, make_client  # noqa: PLC0415

    oidc = FakeOIDC()
    http = make_client(db, clock, ids, master_key, oidc)
    login(http, oidc, ADA)  # the first sign-in is the admin
    assert "Signed audit report" in http.get(f"/ui/cases/{CASE}").text
    got = http.get(f"/api/v1/traces/{TRACE}/audit")
    assert got.status_code == 200, got.text[:300]
    assert got.headers["content-disposition"] == f'attachment; filename="audit-{TRACE}.json"'
    path = tmp_path / "audit.json"
    path.write_text(got.text)
    logout(http)
    login(http, oidc, BOB)
    assert http.get(f"/api/v1/traces/{TRACE}/audit").status_code == 403, "admins only"

    key = Ed25519ReportSigner(master_key=master_key, tenant_id=TENANT).public_key
    runner = CliRunner()
    ok = runner.invoke(app, ["audit", "verify", str(path), "--public-key", key])
    assert ok.exit_code == 0 and "verified: the signature matches" in ok.output, ok.output
    path.write_text(got.text.replace("user_ada", "user_eve"))
    bad = runner.invoke(app, ["audit", "verify", str(path), "--public-key", key])
    assert bad.exit_code == 1 and "NOT verified" in bad.output, bad.output
