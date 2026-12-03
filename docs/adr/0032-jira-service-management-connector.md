# 0032. Jira Service Management as the second ticket connector

- **Status:** accepted (2026-12-03, the maintainer's choice of Jira Service Management for WP-307)
- **Date:** 2026-12-03
- **Code PR:** WP-307 (part 1: the connector and its contract suites; part 2: config, wiring, doctor, installer)
- **Spec sections changed:** tech-spec 02 §1 (`jira:`) and §6 (the connector mapping), 13-wp WP-307
- **Builds on:** WP-M07 (the connector contract: `TicketSource`, `TicketSink`, manifest, semantics), ADR-0031 (v1.0 ships with a second ticket adapter)

## Context

ServiceNow is the only ticket connector. Jira Service Management (JSM) is the system mid-size engineering and IT teams use most often in its place. The connector contract (WP-M07) was written to be vendor-neutral: core code never names a vendor field, and the contract suites (`tests/contract`) pin behaviour, not ServiceNow detail. A second connector proves that, and it widens who can adopt SupportAgent.

## Decision

1. **The REST APIs, nothing else.** JSM Cloud through `httpx`, with no new dependency:
   - Jira's platform API (`/rest/api/3`) for issues, search, changelog, transitions and the current user;
   - the JSM API (`/rest/servicedeskapi`) for request comments, because only it says whether a comment is internal or public.

   Auth is an Atlassian account's email and API token (basic), or a bearer token for Data Center, from `*_env` like every secret. Retries mirror ServiceNow's (02 §6):
   - `429` honours `Retry-After`;
   - `5xx` backs off exponentially;
   - any other `4xx` fails fast;
   - writes make one attempt, and `RetryingTicketSink` owns their retries.
2. **Which issues.** `RecordType.INCIDENT` is the issues of the configured projects and issue types (default `Incident` and JSM's `[System] Incident`). JSM has no separate alert record, so `RecordType.ALERT` polls nothing and reads `None`.
3. **The record.** `TicketRecord` fields map as follows:

   | `TicketRecord` | Jira |
   |---|---|
   | `external_id` | the issue's **id**, stable even if the issue moves projects |
   | `number` | its key |
   | `short_description` | the summary |
   | `description` | the description, Atlassian Document Format flattened to text |
   | `priority` | the priority's name |
   | `state` | the status name |
   | `assigned_to` | the assignee's account id |
   | `created_by` | the creator |
   | `caller_id` | the reporter |
   | `cmdb_ci` and `cmdb_ci_name` | the configured *service field* (a custom field, e.g. JSM's affected services), the catalog name a case resolves its service from |
   | `updated_at` | `updated` |
   | `updated_by` | the author of the newest changelog entry, else the reporter |
   | `revision` | the number of changelog entries |
4. **History.** The changelog's items become `audit` changes. Each `checkpoint` is the entry's 1-based position, so `after_mod_count` means "after the first n entries", as `sys_mod_count` does. Request comments become `journal` changes, and `since` filters them by `created`. Their `fieldname` is the visibility (`internal` or `customer`); core never reads it.
5. **Polling.** JQL compares `updated` to the minute, in the searching user's time zone. So the adapter:
   - reads that zone once from `/myself`;
   - asks for `updated >= <since, floored to the minute, in that zone>`, ordered `updated ASC, id ASC`;
   - drops anything earlier than `since` itself;
   - pages on with `nextPageToken`;
   - takes the contract's `offset` from that same ordered stream, so same-second ties page correctly.
6. **Writing:**
   - **Notes:** an internal note is a JSM comment with `public: false`, and a customer note one with `public: true`. Each stores the `[sa:<key>]` marker as its last line, and `find_marker` reads the comments back (INV-04).
   - **Fields:** `update_fields` reads first and writes only what differs: `priority` by name, `assignee` by account id, `summary`, `labels`. A `status` change goes through the transition that leads to that status. A status with no such transition is refused, never forced.
7. **Semantics.**
   - `state_field`, `assignee_field` and `priority_field` are `status`, `assignee` and `priority`, the names the changelog uses.
   - The resolved states are configurable. The default is `Resolved`, `Closed`, `Done` and `Canceled`.
   - Severity comes from the priority name, configurable. The default is Highest→P1, High→P2, Medium→P3, Low→P4 and Lowest→P4.
8. **Contract suites.** The ticket contract suites run against the Jira connector over a fake JSM HTTP surface, as they do against ServiceNow. The tests that pin ServiceNow-only detail (sys_id reference objects, its retry stack) stay ServiceNow-only, and Jira's retry policy gets its own tests.

## Consequences

- **Better:** teams on JSM can run SupportAgent in shadow and assisted modes, and the connector contract is proven against a second system.
- **Worse:**
  - JQL's minute granularity means each poll re-reads up to a minute of changes, which the cursor and dedupe already absorb.
  - Status changes depend on the workflow's transitions.
  - **Update (2026-12-03): history import delivered.** The system manifest's `sources.jira: {projects, history}` reads the projects' incidents created in the window, in the record shape onboarding stores for any ticket system: priority as `1`–`4` from the severity mapping, the service field's name as the CI, and the resolution with the last comment as close notes. JSM has no problems, changes or CMDB to import.
- **Not decided here:** Jira Data Center specifics beyond bearer auth, and JSM's Assets (CMDB) beyond a configured service field.
