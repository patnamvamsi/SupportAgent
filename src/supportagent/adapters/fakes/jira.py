"""A fake Jira Service Management site, over httpx (ADR-0032).

It serves the calls the connector makes, with Jira's JSON shapes: ``/myself``,
``/search/jql`` (the connector's JQL only: projects, issue types, ``updated
>=`` to the minute in the user's zone, ordered by updated then id, token
paging), issues with their changelog, ``/changelog``, ``/transitions`` and
JSM request comments. ``seed_record``, ``seed_audit`` and ``seed_journal``
take the same arguments as the ServiceNow fakes, so the ticket contract suites
run against both connectors.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from supportagent.ports.tickets import RecordType

_JQL_SINCE = re.compile(r'(updated|created) >= "(\d{4})/(\d{2})/(\d{2}) (\d{2}):(\d{2})"')
_JQL_IN = re.compile(r"(project|issuetype) in \(([^)]*)\)")
#: The statuses every fake issue can move to (each target has a transition).
WORKFLOW = ("0", "1", "2", "Open", "In Progress", "Resolved", "Closed", "Done", "Canceled")


def _ts(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000+0000")


class FakeJiraHTTP:
    """In-memory JSM: issues, changelogs and comments, behind Jira's REST paths."""

    def __init__(self, *, time_zone: str = "UTC", project: str = "SUP", page_size: int = 2) -> None:
        self.time_zone = time_zone
        self.project = project
        self.page_size = page_size
        self.issues: dict[str, dict[str, Any]] = {}
        self.changelog: dict[str, list[dict[str, Any]]] = {}
        self.comments: dict[str, list[dict[str, Any]]] = {}
        self.write_count = 0
        self.queued: list[httpx.Response] = []
        self.requests: list[tuple[str, str]] = []
        self._ids = 0

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    # -- seeding (the ServiceNow fakes' arguments) -------------------------------------------

    def seed_record(  # noqa: PLR0913 — the ServiceNow fakes' signature
        self,
        table: RecordType,
        external_id: str,
        *,
        number: str | None = None,
        short_description: str | None = None,
        description: str | None = None,
        priority: str | None = None,
        state: str | None = None,
        cmdb_ci: str | None = None,
        cmdb_ci_name: str | None = None,
        caller_id: str | None = None,
        alert_source: str | None = None,
        updated_at: datetime,
        updated_by: str = "u1",
        revision: int = 1,
        created_by: str | None = None,
    ) -> None:
        del alert_source
        if table is not RecordType.INCIDENT:
            return
        service = (
            [{"id": cmdb_ci, "name": cmdb_ci_name or cmdb_ci}] if cmdb_ci or cmdb_ci_name else []
        )
        self.issues[external_id] = {
            "id": external_id,
            "key": number or f"{self.project}-{external_id}",
            "fields": {
                "summary": short_description,
                "description": _adf(description),
                "priority": {"name": priority} if priority else None,
                "status": {"name": state or "Open"},
                "assignee": None,
                "creator": {"accountId": created_by} if created_by else None,
                "reporter": {"accountId": caller_id} if caller_id else None,
                "updated": _ts(updated_at),
                "created": _ts(updated_at),
                "issuetype": {"name": "Incident"},
                "project": {"key": self.project},
                "customfield_service": service,
            },
        }
        if external_id not in self.changelog:
            self.changelog[external_id] = [
                self._entry(updated_by, updated_at, "updated", None, None) for _ in range(revision)
            ]

    def seed_audit(  # noqa: PLR0913 — the ServiceNow fakes' signature
        self,
        table: RecordType,
        external_id: str,
        *,
        user: str,
        ts: datetime,
        fieldname: str | None = None,
        oldvalue: str | None = None,
        newvalue: str | None = None,
        checkpoint: int | None = None,
    ) -> None:
        del table, checkpoint  # the position in the changelog is the checkpoint
        self.changelog.setdefault(external_id, []).append(
            self._entry(user, ts, fieldname, oldvalue, newvalue)
        )

    def seed_journal(  # noqa: PLR0913 — the ServiceNow fakes' signature
        self,
        table: RecordType,
        external_id: str,
        *,
        user: str,
        ts: datetime,
        element: str,
        value: str,
    ) -> None:
        del table
        self.comments.setdefault(external_id, []).append(
            self._comment(value, public=element == "comments", user=user, at=ts)
        )

    def field(self, external_id: str, name: str) -> Any:  # noqa: ANN401 — a Jira value
        """A field as people see it: ``state`` and ``status`` read the status name."""
        fields = self.issues[external_id]["fields"]
        value = fields.get({"state": "status", "assigned_to": "assignee"}.get(name, name))
        if isinstance(value, Mapping):
            return value.get("name") or value.get("accountId")
        return value

    # -- the HTTP surface ----------------------------------------------------------------

    def _handle(self, request: httpx.Request) -> httpx.Response:  # noqa: PLR0911 — one per route
        self.requests.append((request.method, request.url.path))
        if self.queued:
            return self.queued.pop(0)
        path, method = request.url.path, request.method
        body = json.loads(request.content) if request.content else {}
        if path == "/rest/api/3/myself":
            return httpx.Response(200, json={"accountId": "sa-bot", "timeZone": self.time_zone})
        if path.startswith("/rest/api/3/project/"):
            key = path.rsplit("/", 1)[-1]
            if key != self.project:
                return httpx.Response(404, json={"errorMessages": ["No project"]})
            return httpx.Response(200, json={"key": key})
        if path == "/rest/api/3/search/jql" and method == "POST":
            return self._search(body)
        match = re.fullmatch(r"/rest/api/3/issue/([^/]+)(/changelog|/transitions)?", path)
        if match:
            issue_id, tail = match.group(1), match.group(2)
            if issue_id not in self.issues and not (
                tail == "/changelog" and issue_id in self.changelog
            ):
                return httpx.Response(404, json={"errorMessages": ["Issue does not exist"]})
            if tail == "/changelog":
                return self._changelog_page(issue_id, request.url.params)
            if tail == "/transitions":
                return self._transitions(issue_id, method, body)
            if method == "PUT":
                return self._edit(issue_id, body)
            return httpx.Response(200, json=self._issue(issue_id))
        match = re.fullmatch(r"/rest/servicedeskapi/request/([^/]+)/comment", path)
        if match:
            return self._comment_route(match.group(1), method, body, request.url.params)
        return httpx.Response(404, json={"errorMessages": [f"no route {method} {path}"]})

    def _search(self, body: Mapping[str, Any]) -> httpx.Response:
        jql = str(body["jql"])
        since = _JQL_SINCE.search(jql)
        floor = None
        by = "updated"
        if since:
            by = since.group(1)
            year, month, day, hour, minute = (int(g) for g in since.groups()[1:])
            floor = datetime(year, month, day, hour, minute, tzinfo=ZoneInfo(self.time_zone))
        filters = {kind: re.findall(r'"([^"]+)"', values) for kind, values in _JQL_IN.findall(jql)}
        found = []
        for issue_id in self.issues:
            issue = self._issue(issue_id)
            fields = issue["fields"]
            updated = datetime.strptime(fields[by], "%Y-%m-%dT%H:%M:%S.%f%z")
            if floor is not None and updated < floor:
                continue
            if "project" in filters and fields["project"]["key"] not in filters["project"]:
                continue
            if "issuetype" in filters and fields["issuetype"]["name"] not in filters["issuetype"]:
                continue
            found.append((updated, issue_id, issue))
        found.sort(key=lambda t: (t[0], t[1]))
        start = int(body.get("nextPageToken") or 0)
        size = min(int(body.get("maxResults", 50)), self.page_size)
        page = [issue for _, _, issue in found[start : start + size]]
        more = start + size < len(found)
        return httpx.Response(
            200,
            json={"issues": page, "isLast": not more}
            | ({"nextPageToken": str(start + size)} if more else {}),
        )

    def _issue(self, issue_id: str) -> dict[str, Any]:
        histories = self.changelog.get(issue_id, [])
        return self.issues[issue_id] | {
            "changelog": {"histories": histories, "total": len(histories)}
        }

    def _changelog_page(self, issue_id: str, params: httpx.QueryParams) -> httpx.Response:
        start = int(params.get("startAt", 0))
        values = self.changelog.get(issue_id, [])[start : start + self.page_size]
        last = start + len(values) >= len(self.changelog.get(issue_id, []))
        return httpx.Response(200, json={"values": values, "isLast": last})

    def _transitions(self, issue_id: str, method: str, body: Mapping[str, Any]) -> httpx.Response:
        current = self.issues[issue_id]["fields"]["status"]["name"]
        listed: list[dict[str, Any]] = [
            {"id": f"t{n}", "name": f"to {s}", "to": {"name": s}}
            for n, s in enumerate(WORKFLOW)
            if s != current
        ]
        if method == "GET":
            return httpx.Response(200, json={"transitions": listed})
        chosen = next((t for t in listed if t["id"] == body["transition"]["id"]), None)
        if chosen is None:
            return httpx.Response(400, json={"errorMessages": ["transition not valid"]})
        self.issues[issue_id]["fields"]["status"] = {"name": chosen["to"]["name"]}
        self.write_count += 1
        return httpx.Response(204)

    def _edit(self, issue_id: str, body: Mapping[str, Any]) -> httpx.Response:
        self.issues[issue_id]["fields"].update(body.get("fields", {}))
        self.write_count += 1
        return httpx.Response(204)

    def _comment_route(
        self, issue_id: str, method: str, body: Mapping[str, Any], params: httpx.QueryParams
    ) -> httpx.Response:
        if issue_id not in self.issues and issue_id not in self.comments:
            return httpx.Response(404, json={"errorMessage": "request not found"})
        if method == "POST":
            made = self._comment(str(body["body"]), public=bool(body.get("public")), user="sa-bot")
            self.comments.setdefault(issue_id, []).append(made)
            return httpx.Response(201, json=made)
        start = int(params.get("start", 0))
        values = self.comments.get(issue_id, [])[start : start + self.page_size]
        last = start + len(values) >= len(self.comments.get(issue_id, []))
        return httpx.Response(200, json={"values": values, "isLastPage": last})

    def _entry(
        self, user: str, at: datetime, field: str | None, old: str | None, new: str | None
    ) -> dict[str, Any]:
        self._ids += 1
        return {
            "id": str(self._ids),
            "author": {"accountId": user},
            "created": _ts(at),
            "items": [{"field": field, "fromString": old, "toString": new}],
        }

    def _comment(
        self, text: str, *, public: bool, user: str, at: datetime | None = None
    ) -> dict[str, Any]:
        self._ids += 1
        when = at or datetime(2026, 10, 20, 9, tzinfo=UTC)
        return {
            "id": str(self._ids),
            "body": text,
            "public": public,
            "author": {"accountId": user},
            "created": {"iso8601": when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S+0000")},
        }


def _adf(text: str | None) -> dict[str, Any] | None:
    if text is None:
        return None
    paragraphs = [
        {"type": "paragraph", "content": [{"type": "text", "text": line}]}
        for line in text.split("\n")
    ]
    return {"type": "doc", "version": 1, "content": paragraphs}


__all__ = ["WORKFLOW", "FakeJiraHTTP"]
