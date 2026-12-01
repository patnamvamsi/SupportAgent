# 0027. Recovery runbooks from resolved cases, and the first write actions

- **Status:** accepted (2026-12-01), with the maintainer's answers to the open questions (below)
- **Date:** 2026-11-30
- **Code PR:** WP-217 #223, #224, #225; WP-218 #226 (containers, two-person rule) and part 2 (`record_update`); WP-208 #227
- **Spec sections changed (when accepted):** ARCHITECTURE.md §6.2 (new action kinds and their properties), §12.2 (the kind enum), §8.3 (recovery steps on the outcome), §20; tech-spec 03 (runbook versions)
- **Builds on:** ADR-0014 (SOPs propose; auto mode is a conditioned grant), ADR-0019 (a credential bound only once proven), ADR-0022 §6 (the go-ahead: steps run on approval or an approved conditioned grant), ADR-0024 (a person records a ticketless case's outcome)

## Context

ADR-0022 §6 decided *that* a resolved case's recovery steps become an SOP runbook, and that the agent runs a step only on approval or under a conditioned grant. Three things it left open:

1. **Where the steps come from.** An alerts-only system has no ticket and no work notes. Today the outcome form (ADR-0024) records the label, severity, whether the RCA's cause was right, and whether it was a drill. It doesn't record what the person did.
2. **What the first write actions are, exactly,** and what each must declare: dry run, idempotency key, preconditions, verification and revert.
3. **How a write credential is narrowed to exactly its scope.** For containers, the obvious credential is the Docker socket, which is root on the host. It can't be narrowed by itself.

## Proposal

### 1. Recording recovery steps (WP-217)

- The case page's outcome form gains an optional, ordered list: **what you did to recover**. Each step is picked from the known recovery kinds and their targets, not typed as free text:
  - *restart*, *stop* or *start* a catalog service's container;
  - *update one record*: a reviewed query, keyed by one id.
- **Suggestions, confirmed by a person.** The agent pre-fills steps it observed while the case was open, for example a container restart seen in cAdvisor (`container_start_time_seconds`). A step counts only once the person confirms it, and the agent never records one on its own (ADR-0024's rule).
- **How recovery was confirmed:** the alert resolving, or a named check (a probe from the case's pack) coming back healthy. This becomes the step's verification.
- **A false alarm** is an outcome too: nothing was wrong. It has no label or severity, so it calibrates nothing and gives the shadow record no label. `/ui/stats` counts it as noise per alert rule, with flaps.

### 2. Distilling a runbook

- **The miner:** at least **N = 3** resolved cases with the same confirmed cause (hypothesis) and the same ordered step kinds produce a **draft** SOP runbook.
  - Drills don't count toward N: a runbook is earned by real incidents. (They still calibrate labels, ADR-0024.)
  - The draft is written in ADR-0014's format, extended with the recovery kinds below.
- **Each step in the draft declares:**
  - its preconditions (e.g. "the container is running" before a restart);
  - its verification (the check from §1);
  - its revert (start ↔ stop; none for restart; the previous value for a record update).
- **The gates:**
  - the draft must pass the schema and compile its CEL checks;
  - its proving cases must be disjoint in time and signature from the holdout (C13, ARCH §10.1);
  - a person reviews and approves it.
- **Versions:** each deploy writes a `versions` row, and rollback restores the previous active version.

### 3. The first write actions (WP-218)

Four new action kinds: `service_restart`, `service_stop`, `service_start` and `record_update`. All are internal; none is customer-facing.

| Property | `service_*` | `record_update` |
|---|---|---|
| Dry run, shown before approval | the target container's current state (from cAdvisor) and the exact operation | the row as it is now, and the change |
| Idempotency key | case, step, runbook version | case, step, row id |
| Preconditions, checked when it runs | the container's state matches the dry run | the row still matches the dry run |
| Verification, after it runs | the step's check (e.g. the stream's progress metric moves) | the row reads back as changed |
| Revert | stop ↔ start; restart: none | the previous value |
| Approvals | restart and start: one. **Stop: two people** | two people (the old WP-206) |

A two-person kind needs two different approvers: the same approver twice is rejected.

The gate, INV-01, the outbox and the hash check stay as they are. Each step is one proposal, and the bytes executed are the bytes approved.

### 4. A credential narrowed to its scope

- **Containers:** the agent never gets the raw Docker socket. A **socket proxy** on the host allows only `POST /containers/{name}/(restart|stop|start)` and `GET /containers/{name}/json`, for the containers the operator lists by name. Everything else is denied: exec, create, delete, images, volumes, networks, and every container not on the list.
- **Binding probes (ADR-0019, extended from "proven read-only" to "proven exactly this scope"):**
  - can restart a listed test container (a canary the proxy's own stack runs);
  - cannot restart an unlisted one;
  - cannot exec;
  - cannot list images.
- **Records:** a separate database role with `UPDATE` on the named columns of one table, and nothing else, proven the same way.

## Decided with the maintainer (2026-12-01)

1. **The socket proxy.** A Docker socket proxy on the proving ground's host is acceptable, allowing only restart, start and stop on the containers the operator lists. The list is by container name, not by a label: setting a label means recreating each container, and the proxy can check a name in the request path. `tecnativa/docker-socket-proxy` can only allow or deny whole API sections, not one container, so the proxy is the official `haproxy` image (pinned) with a reviewed allow-list.
2. **Risk levels.** `service_stop` needs two approvers, like `record_update`. Restart and start need one.
3. **The recurrence threshold.** N = 3, and drills don't count toward it.
4. **Suggested steps.** The agent pre-fills the steps it observed, and a person confirms each one by submitting it.
5. **Alerts only (implementation note, 2026-12-01).** A deployment with no ticket connector can run `mode: assisted`. Its triage is recorded as in shadow, since there is no ticket to act on, and the only proposals are RCA's recovery runbook steps. Comms plans are refused, and the executor's ticket sink refuses every write. The proving ground sends alerts only, so this is what §7 of ADR-0022 needs.
6. **Held cases (2026-12-01).** In assisted mode, RCA also runs on a case triage held for a label that isn't proven yet (`class-not-ready`, `low-calibrated-score`, `unconfirmed-high-severity`), as shadow mode already did. From such a case only its recovery runbook starts: a step is proposed only when the probes SUPPORT its cause, and a person approves each one after its dry run. No note step, page note or auto grant applies. A new system's labels start uncalibrated, so without this no runbook could run until 16 outcomes had confirmed the label.

## Consequences

- **Better:** the v0.2 exit demo becomes reachable: a recovery runbook proposed with its dry run, approved, carried out and verified. Every step stays gated, scoped and revertible.
- **Worse:** the first writes to a live system. The new credential and proxy are new attack surface on the host, mitigated by labels, deny-by-default and binding probes.
- **New tests (from 12-wp):**
  - WP-217: `test_runbook_step_dry_run_before_approval`, `test_runbook_verification_runs_after_each_step`, `test_miner_requires_n_recurrences`, `test_distilled_runbook_passes_schema_and_cel_compile`, `test_holdout_disjoint_check_enforced`, `test_versions_row_written_on_deploy`, `test_rollback_restores_previous_active`;
  - WP-218: `test_write_credential_bound_only_for_exact_scope`, `test_action_refused_without_approval_or_grant`, `test_two_person_required_for_high_risk`, `test_same_approver_twice_rejected`, `test_two_person_both_engines`.
