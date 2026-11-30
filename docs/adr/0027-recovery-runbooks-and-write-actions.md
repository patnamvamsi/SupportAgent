# 0027. Recovery runbooks from resolved cases, and the first write actions

- **Status:** proposed (2026-11-30). It needs the maintainer's answers to the open questions below before WP-217 and WP-218 start.
- **Date:** 2026-11-30
- **Code PR:** WP-217 (runbooks), WP-218 (acting), each in its own PR once accepted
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

### 2. Distilling a runbook

- **The miner:** at least **N** resolved cases (proposed: 3) with the same confirmed cause (hypothesis) and the same ordered step kinds produce a **draft** SOP runbook.
  - Drills count, and stay flagged (ADR-0024).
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
| Approvals | one (proposed) | two people (the old WP-206), with the same approver twice rejected |

The gate, INV-01, the outbox and the hash check stay as they are. Each step is one proposal, and the bytes executed are the bytes approved.

### 4. A credential narrowed to its scope

- **Containers:** the agent never gets the raw Docker socket. A **socket proxy** on the host allows only `POST /containers/{id}/(restart|stop|start)`, for containers carrying a label the operator sets per service. Everything else is denied: exec, create, delete, images, volumes, networks.
- **Binding probes (ADR-0019, extended from "proven read-only" to "proven exactly this scope"):**
  - can restart a labelled test container;
  - cannot restart an unlabelled one;
  - cannot exec;
  - cannot list images.
- **Records:** a separate database role with `UPDATE` on the named columns of one table, and nothing else, proven the same way.

## Open questions for the maintainer

1. **The socket proxy on the proving ground's host.** Is a Docker socket proxy (for example `tecnativa/docker-socket-proxy`, MIT, pinned) acceptable there, with labelled containers only? Without it, container actions can't be scoped, and WP-218 stops at dry runs.
2. **Risk levels.** Should `service_stop` need two approvers like `record_update`? (Stopping a consumer is how the 16 Nov recovery began.)
3. **The recurrence threshold.** Is N = 3 right, and should drills count toward it?
4. **Suggested steps.** Should the agent pre-fill observed steps (always confirmed by a person), or should people enter every step themselves?

## Consequences

- **Better:** the v0.2 exit demo becomes reachable: a recovery runbook proposed with its dry run, approved, carried out and verified. Every step stays gated, scoped and revertible.
- **Worse:** the first writes to a live system. The new credential and proxy are new attack surface on the host, mitigated by labels, deny-by-default and binding probes.
- **New tests (from 12-wp):**
  - WP-217: `test_runbook_step_dry_run_before_approval`, `test_runbook_verification_runs_after_each_step`, `test_miner_requires_n_recurrences`, `test_distilled_runbook_passes_schema_and_cel_compile`, `test_holdout_disjoint_check_enforced`, `test_versions_row_written_on_deploy`, `test_rollback_restores_previous_active`;
  - WP-218: `test_write_credential_bound_only_for_exact_scope`, `test_action_refused_without_approval_or_grant`, `test_two_person_required_for_high_risk`, `test_same_approver_twice_rejected`, `test_two_person_both_engines`.
