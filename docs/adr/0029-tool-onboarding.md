# 0029. A bound tool runs only once it is reviewed, evaluated and approved

- **Status:** accepted (2026-12-02, under the v0.3 plan the maintainer approved; tech-spec 1.3.0)
- **Date:** 2026-12-02
- **Code PR:** WP-302
- **Spec sections changed:** CAPABILITIES §4.4 (onboarding a new tool), tech-spec 02 §1 (`tools.bindings.<capability>.evals`), §3 (`/ui/tools`), §4 (`supportagent tool eval`), 03 (`tool_reviews`, migration 0030); 13-wp WP-302
- **Builds on:** ADR-0012 (the MCP client: declared tools only, read-only registrations), ADR-0019 (a credential is bound only once its probes prove its scope), ADR-0017 (onboarding's audit trail)

## Context

A capability bound to an MCP server's tool (`tools.bindings`) replaces the first-party adapter as soon as the config loads. The config is reviewed, and an MCP registration is read-only (class `read`, tier T0). But nothing checks that the tool answers the way RCA's checks expect, that it fails cleanly, or that a person looked at what it can reach. CAPABILITIES §4.4 asks for more from v0.3: propose → trust review → at least 3 eval cases including failure modes → gate → human approval → enable.

## Decision

1. **The unit is a binding** (capability → server tool). Its identity is a hash of everything that decides what it does: the capability, the server's URL, the tool, the class and tier, the profile and the fixed arguments. Change any of these, and the binding is a new one that needs the whole review again.
2. **Off until approved.** A binding whose current hash isn't approved isn't registered: the capability falls back to its first-party adapter when one is configured, or is unavailable. `doctor` names each binding waiting, and what it waits for.
3. **Eval cases, at least 3, at least one failure mode.** `tools.bindings.<capability>.evals` names a directory of YAML cases. Each case gives a service (the fields `$service.*` arguments bind from), the argument template, and what must happen:
   - `works`: the call succeeds and the result matches the capability's declared schema (and names the keys it must have);
   - `fails`: the call is refused or errors as a `ToolError` (an unknown target, a bad argument), never a crash or a result.

   `supportagent tool eval <capability>` runs them against the live server, through the same registry RCA uses (schema check and audit event included), and records the report with the binding's hash. Evals pass only when all of them pass.
4. **Trust review.** An admin records on `/ui/tools` what the tool can reach and why that's acceptable, as a note. This is a judgement no test makes.
5. **Approval.** An admin approves a binding only once its evals passed and its review is recorded, both for the current hash. The approver may be the reviewer: approval is the gate, review is the record. Revoking takes it out of the registry at the next build.
6. **Audit.** Each eval, review, approval and revocation is an `onboarding` event (ADR-0017's trail) with the binding's hash and who did it. WP-304's report doesn't cover it: it belongs to the deployment, not a case.
7. **Where.** Approvals live in `tool_reviews` (migration 0030), one row per binding hash. Builds without a database (labs, evals) don't check approvals, because they bind no real server.

## Consequences

- **Better:** a tool that answers off-schema, or doesn't fail cleanly, is caught before RCA reads it. A person's judgement of what the tool reaches is on record. A changed registration can't keep an old approval.
- **Worse:** **after upgrading, a deployment that already binds a capability to an MCP tool loses that binding** until someone writes its eval cases, runs them, reviews it and approves it. The capability falls back to its first-party adapter, if one is configured. The release notes must say so.
- **Not decided here:** state-changing MCP tools stay refused at load (ADR-0012). This gate is what they would need first, with the action gate on top.
- **Tests:** `test_tool_enable_requires_eval_cases`, `test_tool_enable_requires_admin_approval`, `test_a_changed_binding_needs_review_again`, `test_an_unapproved_binding_falls_back_to_first_party`.
