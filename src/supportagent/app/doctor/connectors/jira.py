"""Jira Service Management's doctor checks (ADR-0032)."""

from __future__ import annotations

from supportagent.app.doctor.base import CheckResult, ConnectorDoctor, DoctorContext
from supportagent.domain.errors import ExternalServiceError


class JiraReachableCheck:
    """The site answers as the integration account, and every configured project is readable."""

    name = "jira.reachable"

    def run(self, ctx: DoctorContext) -> CheckResult:
        jira = ctx.config.jira
        if jira is None or ctx.ticket_ping is None:
            return CheckResult(self.name, "fail", "jira is the connector but isn't configured")
        try:
            problems = list(ctx.ticket_ping())
        except ExternalServiceError as exc:
            return CheckResult(self.name, "fail", f"Jira didn't answer: {exc}")
        if problems:
            return CheckResult(self.name, "fail", "; ".join(problems))
        return CheckResult(
            self.name, "pass", f"reachable; projects {', '.join(jira.projects)} readable"
        )


class JiraServiceFieldCheck:
    """``warn`` without a service field: cases then resolve services from labels alone."""

    name = "jira.service_field"

    def run(self, ctx: DoctorContext) -> CheckResult:
        jira = ctx.config.jira
        if jira is not None and jira.service_field:
            return CheckResult(self.name, "pass", f"services come from {jira.service_field}")
        return CheckResult(
            self.name,
            "warn",
            "no jira.service_field: a case can't name its catalog service from the issue",
        )


JIRA_DOCTOR = ConnectorDoctor(
    name="jira",
    checks=(JiraReachableCheck(), JiraServiceFieldCheck()),
    # The agent writes as one account (jira.integration_account_id); there are no
    # other automation actors to discover the way ServiceNow's business rules are.
    discover_automation=lambda ctx: [],
)

__all__ = ["JIRA_DOCTOR", "JiraReachableCheck", "JiraServiceFieldCheck"]
