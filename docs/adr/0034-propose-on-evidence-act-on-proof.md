# 0034. Propose on evidence, act unattended on proof

- **Status:** accepted (2026-12-24, the maintainer)
- **Date:** 2026-12-24
- **Spec sections changed:** ARCH §5 (RCA's SOP steps), ADR-0014 (SOP auto mode), ADR-0024 (alerts-only readiness), ADR-0027 (recovery steps)
- **Builds on:** ADR-0014 (SOP steps through the gate; auto grants with conditions), ADR-0024 (readiness from recorded outcomes), ADR-0027 (recovery runbooks), WP-O6b (readiness gates routing and RCA)

## Context

Readiness (WP-O6b) is the agent's statistical proof that it handles a class of incident well:
- cause found in at least 75% of incidents;
- routed in at least 75%;
- a calibration row whose Wilson lower bound reaches `min_score`, which needs at least 10 confirmed outcomes per label (ADR-0002) and 16 at `min_score: 0.8`.

Until a class is proven, RCA withheld its SOP steps entirely, including the steps a person must approve anyway. On the proving ground (alerts-only, ADR-0022):
- the agent found the right cause, container down, on every drill;
- it couldn't even *ask* to start the container until the class had ten-plus confirmed outcomes.

A team would see the agent stay silent through 10–16 real incidents before it suggested the fix its own tools had confirmed. That bar suits acting unattended. It is the wrong bar for asking.

Readiness also counted an incident where the agent's model gave no answer (`llm-failure`, e.g. the model server was down) as a cause it failed to find. No RCA ran, so nothing about the agent's accuracy was measured.

## Decision

1. **Proposing needs evidence.** RCA lists a reviewed SOP's steps for a cause when:
   - the cause is **SUPPORTED** by the tools' checks, not the model's guess;
   - and an SOP or a deployed runbook names that cause. A person reviewed it for exactly that (ADR-0014, ADR-0027).

   Readiness no longer withholds the steps. Each step still goes through the gate.
2. **Acting unattended needs proof.** The artifact records `sop_proven`: whether readiness has proven the supported cause.
   - An SOP auto grant (ADR-0014 part 2) covers a step only when `sop_proven` holds. Until then the gate gets no evidence, so the step waits for a person, whatever grant exists.
   - Recovery steps on a system (ADR-0027) wait for a person in any case.
   - Customer-facing claims for an unproven cause stay unsendable, and routing stays gated by readiness, both unchanged.
3. **No answer is not measured.** In alerts-only readiness (ADR-0024), an outcome whose triage got no answer from the model (`llm-failure`) counts neither for nor against its class. The class lists those incidents (`no_answer`), and the readiness page shows them. A label with only such outcomes has no class yet.

## Consequences

- **Better:**
  - The first tool-confirmed occurrence of a cause with a reviewed runbook produces a proposal a person can approve. The team's approvals and rejections become the agent's track record.
  - The statistical floor applies where nobody checks each action: unattended steps and routing.
  - An outage of the agent's own model no longer lowers the measured accuracy of the classes it hit.
- **Worse:**
  - People may see proposals earlier, before the class is proven. Each needs a SUPPORTED cause and a reviewed runbook, so they are specific, and each is still approved or rejected by a person.
  - A model that often gives *unusable* answers (also `llm-failure`) is not measured by readiness either. Its failures stay visible in the trace, the stats and the readiness page's `no_answer` list.
- **Unchanged:** INV-01 and the outbox trigger; no grant covers a system step; `min_score` and the 10-observation minimum; readiness gating of routing and of customer claims.
- **Tests:**
  - `test_an_unproven_cause_is_proposed_but_never_sent_on_the_grant`: a real SOP auto grant, an unproven cause, a step waiting for a person and nothing sent;
  - `test_conditions_hold_so_the_step_is_sent_on_the_grant`: the proven path, unchanged;
  - `test_an_incident_the_model_gave_no_answer_on_is_not_measured`;
  - `test_rca_never_lets_a_claim_for_an_unproven_cause_be_sent`: claims still held, `sop_proven` false.
