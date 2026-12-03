"""Jira Service Management as a ticket connector (ADR-0032).

``TicketSource`` and ``TicketSink`` over Jira's platform API (issues, search,
changelog, transitions) and the JSM API (request comments, which alone say
whether a comment is internal or public). The mapping is ADR-0032 §3-§7: the
issue id is the external id, the changelog is the audit history (checkpoint =
1-based position), comments are the journal, and a status changes only
through a transition that leads to it.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from supportagent.adapters.jira.errors import JiraError
from supportagent.adapters.jira.http import JiraHTTP
from supportagent.adapters.jira.semantics import JIRA_MANIFEST, JiraSemantics
from supportagent.domain.connector import ConnectorManifest
from supportagent.domain.model.external import ExternalRef
from supportagent.domain.model.ticket import ChangeRecord, TicketRecord
from supportagent.domain.onboarding import TicketHistory
from supportagent.ports.tickets import NoteVisibility, PollBatch, RecordType

SYSTEM = "jira"
_PAGE = 100
_FIELDS = (
    "summary,description,priority,status,assignee,creator,reporter,updated,created,"
    "issuetype,project"
)
#: The record's vocabulary, so core can name a field without knowing Jira (ADR-0032 §6).
_ALIASES = {
    "state": "status",
    "assigned_to": "assignee",
    "short_description": "summary",
    "priority": "priority",
}
_SETTABLE = frozenset({"status", "assignee", "priority", "summary", "labels"})
_NOTES = 2000  # the close notes kept per incident


def parse_ts(raw: str) -> datetime:
    """Jira's ``2026-10-20T09:00:00.000+0000`` as an aware UTC datetime."""
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            return datetime.strptime(raw, fmt).astimezone(UTC)
        except ValueError:
            continue
    return datetime.fromisoformat(raw).astimezone(UTC)


def _flat(raw: object) -> str:
    """A Jira timestamp as onboarding stores it: UTC ``%Y-%m-%d %H:%M:%S``; empty if none."""
    return parse_ts(str(raw)).strftime("%Y-%m-%d %H:%M:%S") if raw else ""


def adf_text(doc: object) -> str | None:
    """Atlassian Document Format flattened to plain text, paragraphs on their own lines."""
    if doc is None:
        return None
    if isinstance(doc, str):
        return doc
    lines: list[str] = []

    def walk(node: object, line: list[str]) -> None:
        if not isinstance(node, Mapping):
            return
        if node.get("type") == "text" and isinstance(node.get("text"), str):
            line.append(str(node["text"]))
        if node.get("type") == "hardBreak":
            lines.append("".join(line))
            line.clear()
        for child in node.get("content", []) or []:
            if isinstance(child, Mapping) and child.get("type") in {"paragraph", "heading"}:
                inner: list[str] = []
                walk(child, inner)
                lines.append("".join(inner))
            else:
                walk(child, line)

    top: list[str] = []
    walk(doc, top)
    if top:
        lines.append("".join(top))
    return "\n".join(lines)


def _account(value: object) -> str | None:
    if isinstance(value, Mapping) and value.get("accountId"):
        return str(value["accountId"])
    return None


def _visibility(comment: Mapping[str, Any]) -> NoteVisibility:
    return NoteVisibility.CUSTOMER if comment.get("public") else NoteVisibility.INTERNAL


def _name(value: object) -> str | None:
    return str(value["name"]) if isinstance(value, Mapping) and value.get("name") else None


class JiraServiceManagement:
    """``Connector`` for a JSM site: read, write, its manifest and semantics."""

    def __init__(
        self,
        *,
        http: JiraHTTP,
        projects: Sequence[str],
        issue_types: Sequence[str] = ("Incident", "[System] Incident"),
        service_field: str | None = None,
        semantics: JiraSemantics | None = None,
    ) -> None:
        self._http = http
        self._projects = list(projects)
        self._types = list(issue_types)
        self._service_field = service_field
        self._semantics = semantics or JiraSemantics()
        self._zone: ZoneInfo | None = None

    @property
    def manifest(self) -> ConnectorManifest:
        return JIRA_MANIFEST

    @property
    def semantics(self) -> JiraSemantics:
        return self._semantics

    # -- reading ---------------------------------------------------------------------------

    def poll(
        self, record_type: RecordType, since: datetime, limit: int, offset: int = 0
    ) -> PollBatch:
        if record_type is not RecordType.INCIDENT:
            return PollBatch(records=[], next_cursor=since)
        wanted = offset + limit
        picked: list[TicketRecord] = []
        for issue in self._search(self._jql(since)):
            record = self._to_record(issue)
            if record.updated_at < since:
                continue  # JQL compares to the minute; the contract is to the second
            picked.append(record)
            if len(picked) >= wanted:
                break
        page = picked[offset:wanted]
        cursor = max((r.updated_at for r in page), default=since)
        return PollBatch(records=page, next_cursor=cursor)

    def record(self, record_type: RecordType, external_id: str) -> TicketRecord | None:
        if record_type is not RecordType.INCIDENT:
            return None
        issue = self._http.request(
            "GET",
            f"/rest/api/3/issue/{external_id}",
            params={"fields": self._fields(), "expand": "changelog"},
            missing_ok=True,
        )
        return None if issue is None else self._to_record(issue)

    def history(
        self,
        record_type: RecordType,
        external_id: str,
        after_mod_count: int,
        since: datetime | None = None,
    ) -> Sequence[ChangeRecord]:
        changes: list[ChangeRecord] = []
        for position, entry in enumerate(self._changelog(external_id), start=1):
            if position <= after_mod_count:
                continue
            user = _account(entry.get("author")) or "unknown"
            ts = parse_ts(str(entry["created"]))
            for item in entry.get("items", []) or []:
                changes.append(
                    ChangeRecord(
                        source="audit",
                        user=user,
                        ts=ts,
                        fieldname=str(item.get("field") or "") or None,
                        oldvalue=item.get("fromString"),
                        newvalue=item.get("toString"),
                        checkpoint=position,
                    )
                )
        for comment in self._comments(external_id):
            created = parse_ts(str(comment["created"]["iso8601"]))
            if since is not None and created < since:
                continue
            changes.append(
                ChangeRecord(
                    source="journal",
                    user=_account(comment.get("author")) or "unknown",
                    ts=created,
                    fieldname=_visibility(comment).value,
                    newvalue=str(comment.get("body") or ""),
                    entry_id=str(comment["id"]),
                )
            )
        changes.sort(key=lambda c: c.ts)
        return changes

    # -- writing ---------------------------------------------------------------------------

    def append_journal(
        self, record_type: RecordType, external_id: str, visibility: NoteVisibility, text: str
    ) -> ExternalRef:
        self._incident_only(record_type)
        made = self._http.request(
            "POST",
            f"/rest/servicedeskapi/request/{external_id}/comment",
            json={"body": text, "public": visibility is NoteVisibility.CUSTOMER},
        )
        return ExternalRef(system=SYSTEM, ref=f"{external_id}/comment/{made['id']}")

    def update_fields(
        self, record_type: RecordType, external_id: str, fields: Mapping[str, str]
    ) -> ExternalRef:
        self._incident_only(record_type)
        wanted = {_ALIASES.get(k, k): v for k, v in fields.items()}
        unknown = sorted(set(wanted) - _SETTABLE)
        if unknown:
            raise JiraError(f"can't set {', '.join(unknown)} on a Jira issue", retryable=False)  # noqa: TRY003
        current = self.record(record_type, external_id)
        if current is None:
            raise JiraError(f"no issue {external_id}", retryable=False)  # noqa: TRY003
        now = {
            "status": current.state,
            "assignee": current.assigned_to,
            "priority": current.priority,
            "summary": current.short_description,
        }
        edits: dict[str, object] = {}
        for name, value in wanted.items():
            if name == "status" or (name in now and now[name] == value):
                continue
            if name == "assignee":
                edits[name] = {"accountId": value}
            elif name == "priority":
                edits[name] = {"name": value}
            elif name == "labels":
                edits[name] = [label for label in value.split(",") if label]
            else:
                edits[name] = value
        if edits:
            self._http.request("PUT", f"/rest/api/3/issue/{external_id}", json={"fields": edits})
        status = wanted.get("status")
        if status is not None and status != current.state:
            self._transition(external_id, status)
        return ExternalRef(system=SYSTEM, ref=external_id)

    def find_marker(
        self, record_type: RecordType, external_id: str, marker: str
    ) -> ExternalRef | None:
        self._incident_only(record_type)
        for comment in self._comments(external_id):
            lines = [line for line in str(comment.get("body") or "").splitlines() if line.strip()]
            if lines and lines[-1].strip() == marker:
                return ExternalRef(system=SYSTEM, ref=f"{external_id}/comment/{comment['id']}")
        return None

    def export_history(
        self, *, history_months: int, max_incidents: int, now: datetime
    ) -> TicketHistory:
        """Onboarding's import (ADR-0032): incidents created in the window, as flat records.

        The records use the shape onboarding stores for any ticket system:
        ``number``, ``opened_at`` and ``resolved_at`` (UTC, ``%Y-%m-%d
        %H:%M:%S``), ``priority`` as ``1``-``4`` from the severity mapping,
        ``cmdb_ci`` the service's name, the summary and description, and
        ``close_notes`` the resolution with the last comment. JSM has no
        problems, changes or CMDB here.
        """
        since = now - timedelta(days=30 * history_months)
        local = since.astimezone(self._user_zone()).replace(second=0, microsecond=0)
        quoted = ", ".join(f'"{p}"' for p in self._projects)
        types = ", ".join(f'"{t}"' for t in self._types)
        jql = (
            f"project in ({quoted}) AND issuetype in ({types}) "
            f'AND created >= "{local:%Y/%m/%d %H:%M}" ORDER BY created ASC, id ASC'
        )
        extra = ["resolutiondate", "resolution", "comment"]
        records: list[dict[str, str]] = []
        truncated = False
        for issue in self._search(jql, extra=extra):
            if len(records) >= max_incidents:
                truncated = True
                break
            records.append(self._history_record(issue))
        return TicketHistory(incidents=records, truncated=truncated)

    def _history_record(self, issue: Mapping[str, Any]) -> dict[str, str]:
        fields: Mapping[str, Any] = issue.get("fields", {}) or {}
        severity = self._semantics.severity_for(_name(fields.get("priority")))
        _, service = self._service(fields)
        comments = (fields.get("comment") or {}).get("comments", []) or []
        last = adf_text(comments[-1].get("body")) if comments else None
        resolution = _name(fields.get("resolution"))
        notes = " ".join(
            part
            for part in (f"Resolution: {resolution}." if resolution else "", last or "")
            if part
        )
        out = {
            "number": str(issue.get("key") or issue["id"]),
            "opened_at": _flat(fields.get("created")),
            "resolved_at": _flat(fields.get("resolutiondate")),
            "priority": severity.value.removeprefix("P") if severity is not None else "",
            "cmdb_ci": service or "",
            "short_description": str(fields.get("summary") or ""),
            "description": adf_text(fields.get("description")) or "",
            "close_notes": notes[:_NOTES],
            "state": _name(fields.get("status")) or "",
        }
        return {k: v for k, v in out.items() if v}

    def ping(self) -> list[str]:
        """``doctor``: problems reaching the site as the account, or reading each project."""
        problems: list[str] = []
        me = self._http.request("GET", "/rest/api/3/myself") or {}
        if not me.get("accountId"):
            problems.append("the credentials don't name an account")
        for project in self._projects:
            found = self._http.request("GET", f"/rest/api/3/project/{project}", missing_ok=True)
            if found is None:
                problems.append(f"project {project} isn't readable by this account")
        return problems

    # -- helpers ---------------------------------------------------------------------------

    def _incident_only(self, record_type: RecordType) -> None:
        if record_type is not RecordType.INCIDENT:
            raise JiraError(f"Jira has no {record_type.value} records", retryable=False)  # noqa: TRY003

    def _fields(self) -> str:
        return _FIELDS + (f",{self._service_field}" if self._service_field else "")

    def _jql(self, since: datetime) -> str:
        """ADR-0032 §5: to the minute, in the searching user's time zone, then by id."""
        local = since.astimezone(self._user_zone()).replace(second=0, microsecond=0)
        quoted = ", ".join(f'"{p}"' for p in self._projects)
        types = ", ".join(f'"{t}"' for t in self._types)
        return (
            f"project in ({quoted}) AND issuetype in ({types}) "
            f'AND updated >= "{local:%Y/%m/%d %H:%M}" ORDER BY updated ASC, id ASC'
        )

    def _user_zone(self) -> ZoneInfo:
        if self._zone is None:
            me = self._http.request("GET", "/rest/api/3/myself") or {}
            try:
                self._zone = ZoneInfo(str(me.get("timeZone") or "UTC"))
            except ZoneInfoNotFoundError:
                self._zone = ZoneInfo("UTC")
        return self._zone

    def _search(self, jql: str, *, extra: Sequence[str] = ()) -> Iterator[Mapping[str, Any]]:
        token: str | None = None
        while True:
            body: dict[str, object] = {
                "jql": jql,
                "fields": [*self._fields().split(","), *extra],
                "expand": "changelog",
                "maxResults": _PAGE,
            }
            if token:
                body["nextPageToken"] = token
            page = self._http.request("POST", "/rest/api/3/search/jql", json=body) or {}
            yield from page.get("issues", []) or []
            token = page.get("nextPageToken")
            if not token or page.get("isLast", True):
                return

    def _changelog(self, external_id: str) -> list[Mapping[str, Any]]:
        out: list[Mapping[str, Any]] = []
        start = 0
        while True:
            page = self._http.request(
                "GET",
                f"/rest/api/3/issue/{external_id}/changelog",
                params={"startAt": start, "maxResults": _PAGE},
                missing_ok=True,
            )
            if not page:
                return out
            values = page.get("values", []) or []
            out.extend(values)
            start += len(values)
            if page.get("isLast", True) or not values:
                return sorted(out, key=lambda e: (parse_ts(str(e["created"])), str(e["id"])))

    def _comments(self, external_id: str) -> list[Mapping[str, Any]]:
        out: list[Mapping[str, Any]] = []
        start = 0
        while True:
            page = self._http.request(
                "GET",
                f"/rest/servicedeskapi/request/{external_id}/comment",
                params={"start": start, "limit": _PAGE},
                missing_ok=True,
            )
            if not page:
                return out
            values = page.get("values", []) or []
            out.extend(values)
            start += len(values)
            if page.get("isLastPage", True) or not values:
                return out

    def _transition(self, external_id: str, status: str) -> None:
        listed = self._http.request("GET", f"/rest/api/3/issue/{external_id}/transitions") or {}
        for transition in listed.get("transitions", []) or []:
            if _name(transition.get("to")) == status:
                self._http.request(
                    "POST",
                    f"/rest/api/3/issue/{external_id}/transitions",
                    json={"transition": {"id": transition["id"]}},
                )
                return
        raise JiraError(  # noqa: TRY003
            f"no transition from this issue's status leads to {status!r}", retryable=False
        )

    def _to_record(self, issue: Mapping[str, Any]) -> TicketRecord:
        fields: Mapping[str, Any] = issue.get("fields", {}) or {}
        histories = (issue.get("changelog") or {}).get("histories", []) or []
        total = (issue.get("changelog") or {}).get("total", len(histories))
        newest = max(histories, key=lambda h: parse_ts(str(h["created"])), default=None)
        reporter = _account(fields.get("reporter"))
        service_id, service_name = self._service(fields)
        return TicketRecord(
            table=RecordType.INCIDENT.value,
            external_id=str(issue["id"]),
            number=str(issue.get("key") or "") or None,
            short_description=fields.get("summary"),
            description=adf_text(fields.get("description")),
            priority=_name(fields.get("priority")),
            state=_name(fields.get("status")),
            assigned_to=_account(fields.get("assignee")),
            cmdb_ci=service_id,
            cmdb_ci_name=service_name,
            created_by=_account(fields.get("creator")),
            caller_id=reporter,
            updated_at=parse_ts(str(fields["updated"])),
            updated_by=(_account(newest.get("author")) if newest else None)
            or reporter
            or "unknown",
            revision=int(total),
        )

    def _service(self, fields: Mapping[str, Any]) -> tuple[str | None, str | None]:
        """The configured service field: a value, an option, or a list of either."""
        if not self._service_field:
            return None, None
        raw = fields.get(self._service_field)
        if isinstance(raw, list):
            raw = raw[0] if raw else None
        if isinstance(raw, Mapping):
            name = raw.get("name") or raw.get("value") or raw.get("label")
            ident = raw.get("id") or raw.get("objectId") or name
            return (str(ident) if ident else None), (str(name) if name else None)
        if isinstance(raw, str) and raw:
            return raw, raw
        return None, None


__all__ = ["SYSTEM", "JiraServiceManagement", "adf_text", "parse_ts"]
