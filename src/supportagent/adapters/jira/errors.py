"""Jira Service Management errors (ADR-0032)."""

from __future__ import annotations

from supportagent.domain.errors import ExternalServiceError


class JiraError(ExternalServiceError):
    """A Jira or JSM API call failed; ``retryable`` says whether trying again can help."""


__all__ = ["JiraError"]
