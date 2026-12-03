# 0031. v1.0's headline is a trustworthy agent; the measured value delta moves to 1.x

- **Status:** accepted (2026-12-03, the maintainer's choice of the recommended option)
- **Date:** 2026-12-03
- **Spec sections changed:** ROADMAP §3 (v1.0 exit), CAPABILITIES §5 (release map), tech-spec 13-wp (release goal, WP-307, WP-308, WP-309); `docs/AWAITING-INPUT.md`
- **Builds on:** ARCH §8.4 (value baselines, counterfactual vs assisted delta, never mixed), ADR-0022 §8 (the assisted split moved to v0.3, waiting on a partner)

## Context

v1.0's planned headline was the assisted treatment-vs-control delta in MTTA, time-to-first-customer-update and MTTR, with confidence intervals (C22, ARCH §8.4). That needs a design partner: a team with enough incidents across comparable services to run a treatment arm and a control arm over the same weeks. There is none yet. The proving ground has one operator and a few incidents a month, so its confidence intervals would be too wide to mean anything, and it has no control arm.

Everything else v0.3 planned that needs no partner is delivered: signed audit reports (ADR-0028), the full injection canary suite, gated tool onboarding (ADR-0029), tenant isolation, the Helm chart and a KMS-wrapped master key (ADR-0030). These, with the invariants that have held since v0.0, are what makes it safe to let an agent act.

## Decision

1. **v1.0's headline is "safe to let an agent act".** Its exit criteria:
   - INV-01..06 green on both engines, the injection canary matrix green, and every SQL statement tenant-scoped (the static check);
   - **the exit demo**, on the proving ground in assisted mode:
     - a real incident goes from the alert to triage, RCA, an approved and verified runbook step, and the recorded outcome;
     - its **signed audit report verifies offline** against the instance's published key (`supportagent audit verify --public-key`);
     - the same scenario runs on System D in CI;
   - installable by the Helm chart or Compose, with the master key in AWS KMS documented;
   - a second ticket adapter, **Jira Service Management** (WP-307), passing the ticket contract suites.
2. **Supporting evidence, labelled as such.** The v1.0 release notes report the shadow counterfactual (ARCH §8.4) from the proving ground and System D:
   - alert → first proposal time (median, with n);
   - triage agreement with the recorded outcomes;
   - the share of RCA causes people confirmed as the real one.

   Each figure is reported with its count, and **never as the value number**. In shadow mode the MTTA/MTTR delta is zero by construction.
3. **The value delta moves to a 1.x milestone, "the value story".** WP-309 (the treatment/control split) and WP-301 (prompt evolution, still optional, still gated on the partner's holdout, BL-037) start when a design partner agrees to run it. Until then they are not scheduled.
4. **The design partner stays sought**, recorded in `AWAITING-INPUT.md`, as the trigger for that milestone rather than a blocker of v1.0.

## Consequences

- **Better:** v1.0 can ship on what is built and tested, and it makes a claim the product can prove today: every action is approved, authorized by the database, verified, and accountable in a signed record.
- **Worse:** v1.0 doesn't say "faster". The pitch leans on safety and auditability until a partner's numbers arrive, and the proxy numbers must be presented carefully, because they are not the value delta.
- **Unchanged:** ARCH §8.4's rule that counterfactual and assisted numbers are separate outputs, never mixed, and that a before/after comparison is only context.
