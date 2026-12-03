"""Jira Service Management, the second ticket connector (ADR-0032)."""

from __future__ import annotations

from supportagent.adapters.jira.connector import SYSTEM, JiraServiceManagement
from supportagent.adapters.jira.errors import JiraError
from supportagent.adapters.jira.http import JiraAuth, JiraHTTP, build_client
from supportagent.adapters.jira.semantics import JIRA_MANIFEST, JiraSemantics

__all__ = [
    "JIRA_MANIFEST",
    "SYSTEM",
    "JiraAuth",
    "JiraError",
    "JiraHTTP",
    "JiraSemantics",
    "JiraServiceManagement",
    "build_client",
]
