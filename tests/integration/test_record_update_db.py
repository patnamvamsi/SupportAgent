"""WP-218 part 2 (ADR-0027 §3, §4): ``record_update`` against a real Postgres (``--db=postgres``).

A role granted ``UPDATE`` on one column of one table is bound; a role that may
also insert, or update the whole table, is refused, by asking Postgres what each
may do (no probe writes). The update is a compare-and-set on the value the
approvers saw, the value is cast by Postgres to the column's type, and a hostile
id finds nothing.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url

from supportagent.adapters.control.records import (
    CAN,
    CANNOT,
    PostgresScopeVerifier,
    PsycopgRecordControl,
)
from supportagent.app.handlers import RecordHandler
from supportagent.domain.access_verify import judge
from supportagent.domain.errors import DomainValidationError
from supportagent.domain.record_update import RecordChange, record_dry_run

pytestmark = pytest.mark.integration

TARGET = "wp_watermarks|last_ts|id"
#: A throwaway role password inside a throwaway test container.
PASSWORD = "wm-" + "test"


@pytest.fixture
def roles(db: Any) -> Iterator[dict[str, str]]:
    if db.dialect.name != "postgresql":
        pytest.skip("record_update needs --db=postgres")
    statements = [
        "DROP TABLE IF EXISTS wp_watermarks, wp_other",
        "CREATE TABLE wp_watermarks (id text PRIMARY KEY, last_ts bigint, note text)",
        "CREATE TABLE wp_other (id text)",
        "INSERT INTO wp_watermarks VALUES ('feed', 100, 'x'), ('other', 5, 'y')",
    ]
    for role in ("wp_narrow", "wp_wide"):
        statements += [
            f"DROP ROLE IF EXISTS {role}",
            f"CREATE ROLE {role} LOGIN PASSWORD '{PASSWORD}'",
        ]
    statements += [
        "GRANT SELECT (id, last_ts), UPDATE (last_ts) ON wp_watermarks TO wp_narrow",
        "GRANT SELECT, INSERT, UPDATE ON wp_watermarks TO wp_wide",
    ]
    with db.begin() as conn:
        for sql in statements:
            conn.execute(text(sql))
    url = make_url(db.url.render_as_string(hide_password=False))
    dsns = {
        role: url.set(drivername="postgresql", username=role, password=PASSWORD).render_as_string(
            hide_password=False
        )
        for role in ("wp_narrow", "wp_wide")
    }
    yield dsns
    with db.begin() as conn:
        conn.execute(text("DROP TABLE wp_watermarks, wp_other"))
        for role in ("wp_narrow", "wp_wide"):
            conn.execute(text(f"DROP ROLE {role}"))


def test_a_role_is_bound_only_for_its_one_column(roles: dict[str, str]) -> None:
    verifier = PostgresScopeVerifier()
    narrow = verifier.verify(roles["wp_narrow"], TARGET, can=CAN, cannot=CANNOT, timeout_s=10)
    assert judge(narrow, can=CAN, cannot=CANNOT).bound, narrow
    wide = verifier.verify(roles["wp_wide"], TARGET, can=CAN, cannot=CANNOT, timeout_s=10)
    verdict = judge(wide, can=CAN, cannot=CANNOT, scope="this credential's scope")
    assert not verdict.bound
    assert (
        verdict.why
        == "it can insert into the table, and this credential's scope can't: it may: True"
    )


def test_the_update_is_a_compare_and_set(roles: dict[str, str]) -> None:
    change = RecordChange("app", "wp_watermarks", "id", "feed", "last_ts", "200")
    control = PsycopgRecordControl(lambda: {change.scope: roles["wp_narrow"]}, timeout_s=10)
    assert control.read(change) == "100"
    assert control.update(change, "999") == 0, "not the value the approvers saw: nothing changes"
    assert control.read(change) == "100"
    handler = RecordHandler(control)
    payload = {"dry_run": record_dry_run(change, "100")}
    assert handler.reconcile(payload) is None
    ref = handler.execute(payload, "key")
    assert ref.as_text() == "records:app:wp_watermarks.last_ts:feed:updated"
    assert control.read(change) == "200", "Postgres cast the value to bigint"
    assert handler.reconcile(payload) is not None, "a retried claim sees it done"
    with pytest.raises(DomainValidationError):
        handler.execute(payload, "key")  # the value is 200 now, not the 100 approved
    hostile = RecordChange("app", "wp_watermarks", "id", "x' OR '1'='1", "last_ts", "1")
    assert control.read(hostile) is None
    assert control.update(hostile, "100") == 0
