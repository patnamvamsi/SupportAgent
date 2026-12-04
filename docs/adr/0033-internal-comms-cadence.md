# 0033. Internal comms cadence: team updates through the T1 grant path

- **Status:** accepted (2026-12-04, the maintainer chose option B)
- **Date:** 2026-12-04
- **Backlog:** BL-033
- **Spec sections changed:** tech-spec 02 §1 (a route's `team_updates`) and §7 (the `comms.team_updates` job); `templates/comms/plans.yaml` (`team_updates:`)
- **Builds on:** ARCH §6.2 (the three authorization paths INV-01 enforces), §6.3 (plans are approved proposals, sends are outbox rows), ADR-0014 part 2 (conditioned grants), BL-053 (approval-only connectors)

## Context

A comms plan sends updates on a cadence without approving each one (ARCH §6.3): a person approves the plan once, and the database's third authorization path lets each send through if it matches the approved plan (`outbox` trigger, path 3). That path admits **customer** kinds only (`PLAN_SEND_KINDS = customer_comment, send_email_customer`), so v0.1 plans are customer plans. `PlanSpec` refuses `audience: internal`.

Teams also want the agent to keep **the team** current during a long incident: a work note every hour with the status, what changed and what's next. A work note is an internal kind. Today the only way to send one on a cadence would be through a plan, and the trigger won't let a plan authorize it.

INV-01 ("no external write without an approved authorization") is enforced by that trigger on both engines. Changing what it admits is a change to the core safety rule, so it is the maintainer's decision.

## Options

**A. Widen the trigger.** Add `work_note` to the plan path, for plans whose audience is `internal`.
- Each send is still checked against the approved plan: hash, template and kind.
- Cost: a migration that recreates the outbox trigger on both engines, and a change to INV-01's definition.
- An approved plan would then authorize an open-ended series of team notes.

**B. Use the T1 grant path (recommended).** An internal cadence is not a plan: on each slot, the cadence job proposes a `work_note` through the gate, like triage's work notes.
- The service's T1 setup grant for `work_note`, which an admin approved per service, covers it.
- **The trigger and INV-01 don't change.** The second path (an approved, unexpired, in-scope grant) already admits work notes.
- Everything that limits a grant limits the cadence:
  - revoking the setup grant stops it at once;
  - a case taken over by a person (`human_owned`) stops it, as it stops every agent write;
  - on an approval-only connector (BL-053) every update waits for a person, because no grant applies there.
- The text is a fixed template over allowlisted fields (status, last change, next step, the RCA outcome and ids), as customer plans are: never model text.

**C. Approve each update.** No plan and no grant: each update is a proposal a person approves.
- No safety change, but this is the approval-fatigue trap §6.3 exists to avoid. It stays the fallback on approval-only connectors.

## Decision

**B**, as follows.
- **Config.** `templates/comms/plans.yaml` gains `team_updates:`, each a template, a cadence (15 minutes or more) and its fields. A route names one with `team_updates:`, next to `comms:`, and an unknown name fails at startup.
- **Fields.** Case facts only: `service`, `classification`, `severity`, `status`, `rca_outcome`, `rca_cause` (the hypothesis id of the supported step), `open_minutes`, `next_update_eta`. They are checked against the template at load, as plan fields are. No model text.
- **The job.** `comms.team_updates`, every 60 s in assisted mode:
  - for each open case on such a route, a slot is due after each full cadence since the case opened;
  - only the latest due slot is proposed, so a worker that was down doesn't send a backlog;
  - each slot is proposed once: the proposal's payload carries `team_update: <name>:<slot>`, and a slot already proposed is skipped, whatever became of it.
- **The gate decides.** A `work_note` at the service's T1 scope, so:
  - the service's `work_note` grant covers it;
  - without one, a revoked one, or on an approval-only connector (BL-053), it waits for a person;
  - a resolved case, or one a person took over (`human_owned`), gets none.
- **Plans don't change.** `PlanSpec` keeps refusing `audience: internal`, and path 3 stays customer-only.

## Consequences

- **Better:** team updates on a cadence with no change to INV-01 or its trigger; every limit a work-note grant has already applies.
- **Worse:**
  - Internal cadence depends on the service's `work_note` setup grant: a service without it gets no internal updates, only proposals a person approves.
  - The audit report shows each update as a grant-authorized work note, not as a plan.
- **If A is chosen instead:** a migration recreating the trigger on both engines, INV-01's tests extended to the internal plan path, and ARCH §6.2 restating path 3.
- **Tests** (`tests/invariants/test_team_updates.py`, against the real gate and trigger):
  - `test_internal_cadence_uses_the_work_note_grant`: one update per slot under the grant, none before the first, the RCA cause in the text;
  - `test_internal_cadence_stops_on_takeover_and_revocation`;
  - `test_internal_cadence_waits_for_a_person_on_an_approval_only_connector`;
  - `test_resolved_cases_and_unrouted_cases_get_none`;
  - `test_plan_path_stays_customer_only`: the trigger refuses a plan-authorized work note;
  - the slot arithmetic and the load checks.
