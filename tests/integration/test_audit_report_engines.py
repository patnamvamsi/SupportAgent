"""WP-304 on both engines: the audit report's queries (UNIONs over the outbox) on Postgres too.

The unit module runs on SQLite; CI's integration legs run these on each engine.
"""

from __future__ import annotations

import pytest

from tests.unit.test_audit_report import (  # noqa: F401 — the fixture, and the tests to collect
    report,
    test_audit_report_complete_for_trace,
    test_audit_report_signature_verifies,
)

pytestmark = pytest.mark.integration
