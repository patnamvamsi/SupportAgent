# 0033. Internal comms cadence: team updates through the T1 grant path

- **Status:** proposed (2026-12-04), for the maintainer's decision
- **Date:** 2026-12-04
- **Backlog:** BL-033
- **Spec sections changed (when accepted):** ARCH §6.3 (internal plans), tech-spec 02 §1 (route `comms` for internal templates), `domain/comms.py` (`PlanSpec` accepts `internal`)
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

## Proposal

**B.**
- A route's `comms` may name an **internal template**, with a cadence and allowlisted fields.
- The cadence job (`comms.cadence`) proposes one `work_note` per slot through the gate. Its idempotency key is `plan-less|case|template|slot`, so a re-run in the same slot sends nothing.
- It stops when the case resolves, is taken over, or its grant is revoked.
- `PlanSpec` keeps refusing `audience: internal`. Internal updates never become plans, so path 3 stays customer-only.

## Consequences

- **Better:** team updates on a cadence with no change to INV-01 or its trigger; every limit a work-note grant has already applies.
- **Worse:**
  - Internal cadence depends on the service's `work_note` setup grant: a service without it gets no internal updates, only proposals a person approves.
  - The audit report shows each update as a grant-authorized work note, not as a plan.
- **If A is chosen instead:** a migration recreating the trigger on both engines, INV-01's tests extended to the internal plan path, and ARCH §6.2 restating path 3.
- **Tests (B):**
  - `test_internal_cadence_uses_the_work_note_grant`;
  - `test_internal_cadence_stops_on_takeover_and_revocation`;
  - `test_internal_cadence_waits_for_a_person_on_an_approval_only_connector`;
  - `test_plan_path_stays_customer_only` (the trigger refuses a plan-authorized work note).
