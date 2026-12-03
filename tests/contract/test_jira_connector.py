"""ADR-0032: what's particular to the Jira Service Management connector.

The shared ticket contract suites run against it too (``sn_env[jira]``); these
pin Jira's own behaviour: the retry policy, JQL's minute granularity in the
searching user's time zone, token paging under the contract's offsets,
comment visibility, transitions, and the fields it refuses.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from supportagent.adapters.jira import JIRA_MANIFEST, JiraError
from supportagent.adapters.jira.connector import adf_text
from supportagent.adapters.servicenow.mapping import record_to_alert
from supportagent.domain.severity import Severity
from supportagent.ports.tickets import NoteVisibility, RecordType
from tests.builders import T0
from tests.contract.conftest import jira_stack


def _seed(fake: Any, issue_id: str, at: datetime, **fields: Any) -> None:
    fake.seed_record(RecordType.INCIDENT, issue_id, updated_at=at, **fields)


def test_429_retry_after_then_5xx_backoff_then_gives_up() -> None:
    stack = jira_stack()
    fake, jira = stack["fake"], stack["connector"]
    _seed(fake, "10001", T0, number="SUP-1")
    fake.queued += [httpx.Response(429, headers={"Retry-After": "3"}), httpx.Response(503)]
    assert jira.record(RecordType.INCIDENT, "10001") is not None
    assert stack["sleeps"] == [3.0, 1.0], "Retry-After first, then 0.5 x 2^1"
    fake.queued += [httpx.Response(500)] * 5
    with pytest.raises(JiraError) as err:
        jira.record(RecordType.INCIDENT, "10001")
    assert err.value.retryable
    fake.queued.append(httpx.Response(403))
    with pytest.raises(JiraError) as denied:
        jira.record(RecordType.INCIDENT, "10001")
    assert not denied.value.retryable, "a 4xx other than 429 fails fast"


def test_poll_is_exact_to_the_second_in_the_users_zone() -> None:
    """JQL compares to the minute in the user's zone; the contract is to the second."""
    stack = jira_stack(time_zone="America/New_York")  # behind UTC: a naive UTC query misses
    fake, jira = stack["fake"], stack["connector"]
    since = datetime(2026, 10, 20, 9, 0, 30, tzinfo=UTC)
    _seed(fake, "1", since - timedelta(seconds=20), number="SUP-1")  # same minute, before
    _seed(fake, "2", since, number="SUP-2")
    _seed(fake, "3", since + timedelta(minutes=2), number="SUP-3")
    batch = jira.poll(RecordType.INCIDENT, since=since, limit=10)
    assert [r.external_id for r in batch.records] == ["2", "3"]
    assert batch.next_cursor == since + timedelta(minutes=2)
    (search,) = [p for m, p in fake.requests if p.endswith("/search/jql")][:1]
    assert search
    assert jira.poll(RecordType.ALERT, since=since, limit=10).records == [], "no alert records"


def test_offsets_page_through_token_pages() -> None:
    stack = jira_stack()
    fake, jira = stack["fake"], stack["connector"]
    for n in range(7):
        _seed(fake, f"{20 + n}", T0, number=f"SUP-{n}")
    ids: list[str] = []
    offset = 0
    while True:
        batch = jira.poll(RecordType.INCIDENT, since=T0, limit=3, offset=offset)
        ids += [r.external_id for r in batch.records]
        if len(batch.records) < 3:
            break
        offset += 3
    assert ids == [f"{20 + n}" for n in range(7)], "the fake pages 2 at a time underneath"


def test_record_maps_jira_fields_and_the_service() -> None:
    stack = jira_stack()
    fake, jira = stack["fake"], stack["connector"]
    _seed(
        fake,
        "30",
        T0,
        number="SUP-30",
        short_description="Checkout errors",
        description="500s on /pay\nsince 09:00",
        priority="Highest",
        state="In Progress",
        cmdb_ci="svc-7",
        cmdb_ci_name="payments-api",
        caller_id="acct-ada",
        created_by="acct-bob",
        updated_by="acct-eve",
        revision=3,
    )
    rec = jira.record(RecordType.INCIDENT, "30")
    assert rec is not None
    assert (rec.number, rec.short_description, rec.priority, rec.state) == (
        "SUP-30",
        "Checkout errors",
        "Highest",
        "In Progress",
    )
    assert rec.description == "500s on /pay\nsince 09:00", "ADF flattened"
    assert (rec.cmdb_ci, rec.cmdb_ci_name) == ("svc-7", "payments-api")
    assert (rec.caller_id, rec.created_by, rec.updated_by, rec.revision) == (
        "acct-ada",
        "acct-bob",
        "acct-eve",
        3,
    )
    assert record_to_alert("acme", rec, received_at=T0).resource == "payments-api"
    assert jira.semantics.severity_for(rec.priority) is Severity.P1
    assert jira.semantics.priority_raised("Medium", "High")
    assert jira.manifest == JIRA_MANIFEST and jira.manifest.name == "jira"
    assert jira.record(RecordType.INCIDENT, "nope") is None


def test_comments_carry_their_visibility() -> None:
    stack = jira_stack()
    fake, jira = stack["fake"], stack["connector"]
    _seed(fake, "40", T0, number="SUP-40")
    jira.append_journal(RecordType.INCIDENT, "40", NoteVisibility.INTERNAL, "for the team\n[sa:k1]")
    jira.append_journal(RecordType.INCIDENT, "40", NoteVisibility.CUSTOMER, "we're on it\n[sa:k2]")
    assert [c["public"] for c in fake.comments["40"]] == [False, True]
    journal = [c for c in jira.history(RecordType.INCIDENT, "40", 1_000) if c.source == "journal"]
    assert [c.fieldname for c in journal] == ["internal", "customer"]
    with pytest.raises(JiraError):
        jira.append_journal(RecordType.ALERT, "40", NoteVisibility.INTERNAL, "x")


def test_status_moves_only_by_a_transition_and_unknown_fields_are_refused() -> None:
    stack = jira_stack()
    fake, jira = stack["fake"], stack["connector"]
    _seed(fake, "50", T0, number="SUP-50", state="Open", priority="Low")
    jira.update_fields(RecordType.INCIDENT, "50", {"status": "Resolved", "priority": "High"})
    assert (fake.field("50", "status"), fake.field("50", "priority")) == ("Resolved", "High")
    assert ("POST", "/rest/api/3/issue/50/transitions") in fake.requests
    with pytest.raises(JiraError, match="no transition"):
        jira.update_fields(RecordType.INCIDENT, "50", {"status": "Escalated to Mars"})
    with pytest.raises(JiraError, match="can't set"):
        jira.update_fields(RecordType.INCIDENT, "50", {"customfield_9": "x"})


def test_adf_flattening() -> None:
    doc = {
        "type": "doc",
        "content": [
            {
                "type": "paragraph",
                "content": [
                    {"type": "text", "text": "a"},
                    {"type": "hardBreak"},
                    {"type": "text", "text": "b"},
                ],
            },
            {"type": "heading", "content": [{"type": "text", "text": "c"}]},
        ],
    }
    assert adf_text(doc) == "a\nb\nc"
    assert adf_text(None) is None and adf_text("plain") == "plain"
