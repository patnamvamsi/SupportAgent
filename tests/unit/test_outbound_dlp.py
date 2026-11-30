"""WP-207: outbound DLP blocks a customer-facing send that carries a secret.

Canonical test IDs from 12-wp §WP-207: ``test_dlp_blocks_secret_in_customer_body``,
``test_dlp_allows_clean_body``, ``test_dlp_event_counts_only``.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from supportagent.adapters.db.repos.outbox import OutboxRepo
from supportagent.adapters.fakes.servicenow import FakeServiceNow
from supportagent.app.handlers import HANDLERS
from supportagent.app.outbox import Authorization, OutboxExecutor
from supportagent.bootstrap import _outbound_dlp
from supportagent.domain.kinds import ActionKind
from supportagent.ports.tickets import NoteVisibility
from tests.property.test_inv04_outbox_crash import (
    CASE_ID,
    SYS_ID,
    TABLE,
    _scalar,
    _seed_auth,
    _seed_base,
    _spec,
    _trace,
)

pytestmark = pytest.mark.unit

#: A made-up access key, assembled so secret scanners see no literal.
SECRET = "AKIA" + "ABCDEFGHIJKLMNOP"


def _send(  # noqa: PLR0913, PLR0917 — the shared fixtures, then what to send
    db: Any, uow: Any, clock: Any, ids: Any, events: Any, kind: ActionKind, text: str
) -> tuple[Any, FakeServiceNow, Any]:
    _seed_base(db)
    payload = {"text": text}
    _seed_auth(db, approval_id="appr_dlp", kind=kind.value, payload=payload)
    sink = FakeServiceNow()
    executor = OutboxExecutor(
        uow=uow, repo=OutboxRepo(uow), clock=clock, ids=ids, events=events, sink=sink,
        handlers=HANDLERS, dlp=_outbound_dlp(),
    )  # fmt: skip
    spec = _spec(kind, payload)
    row = executor.enqueue(Authorization(approval_id="appr_dlp"), spec, CASE_ID, _trace())
    return executor.run_once(clock.now()), sink, row


def test_dlp_blocks_secret_in_customer_body(
    db: Any, uow: Any, clock: Any, ids: Any, events: Any
) -> None:
    result, sink, row = _send(
        db, uow, clock, ids, events, ActionKind.CUSTOMER_COMMENT, f"Use key {SECRET} to retry."
    )
    assert result.status == "failed"
    assert result.error is not None and result.error.startswith("outbound DLP blocked the send (")
    assert SECRET not in result.error
    assert sink.journal_entries(TABLE, SYS_ID, NoteVisibility.CUSTOMER) == [], "nothing sent"
    assert _scalar(db, "SELECT status FROM outbox WHERE id = :i", i=row.id) == "failed"


def test_dlp_allows_clean_body(db: Any, uow: Any, clock: Any, ids: Any, events: Any) -> None:
    result, sink, _ = _send(
        db, uow, clock, ids, events, ActionKind.CUSTOMER_COMMENT,
        "We restarted the feed; write to support@acme.test or call +61400000000 with questions.",
    )  # fmt: skip
    assert result.status == "sent", "contact details aren't secrets: the approver owns those"
    assert len(sink.journal_entries(TABLE, SYS_ID, NoteVisibility.CUSTOMER)) == 1


def test_internal_notes_are_not_scanned(
    db: Any, uow: Any, clock: Any, ids: Any, events: Any
) -> None:
    # An internal work note isn't customer-facing: outbound DLP doesn't apply.
    result, sink, _ = _send(db, uow, clock, ids, events, ActionKind.WORK_NOTE, f"rotated {SECRET}")
    assert result.status == "sent"
    assert len(sink.journal_entries(TABLE, SYS_ID, NoteVisibility.INTERNAL)) == 1


def test_dlp_event_counts_only(db: Any, uow: Any, clock: Any, ids: Any, events: Any) -> None:
    _send(db, uow, clock, ids, events, ActionKind.CUSTOMER_COMMENT, f"{SECRET} and {SECRET}")
    blocked = [e for e in events.appended if e.payload.get("phase") == "dlp_blocked"]
    (event,) = blocked
    assert event.status == "error"
    counts = event.payload["counts"]
    assert sum(counts.values()) == 2 and all(isinstance(v, int) for v in counts.values())
    assert SECRET not in json.dumps([e.payload for e in events.appended]), "never the value"
