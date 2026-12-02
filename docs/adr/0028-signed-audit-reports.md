# 0028. Signed audit reports

- **Status:** accepted (2026-12-02, with the v0.3 plan the maintainer approved; tech-spec 1.3.0)
- **Date:** 2026-12-02
- **Code PR:** WP-304
- **Spec sections changed:** tech-spec 02 §2 (`/api/v1/traces/{id}/audit`) and §4 (`supportagent audit`); 13-wp WP-304
- **Builds on:** INV-03 (the append-only event log), ADR-0027 (runbook steps, two-person rule, control credentials), ADR-0017 (onboarding's audit trail)

## Context

v1.0 promises "a full audit report generated from any trace" (ROADMAP Phase 12). Everything it needs is already recorded: the event log (INV-03), the gate's tables (proposals, approvals, signatures, grants, outbox), runbook steps, RCA artifacts, outcomes, and onboarding's audit trail of control credentials. What was missing is one document that puts them together for a person outside the team, and a way for that person to know it wasn't edited. Two gaps in the record too: an `llm` event named the model but not the prompt version, and a triage decision didn't say which taxonomy, packs and calibration it was made with.

## Decision

1. **Scope: a case, reached from any of its traces.** A trace belongs to the case that opened it, or to one of the case's proposals, approvals or sends. The report covers every trace of that case. A case id works too. A trace with no case (onboarding's, say) gives its events only.
2. **Contents:**
   - the case and its triage decision;
   - the timeline: every event, as one summary line (never decrypted payloads, which can hold customer text);
   - each RCA artifact: outcome, plan, checks and cited claims;
   - each proposal:
     - its payload and hash;
     - its approvals and two-person signatures;
     - the runbook step it carried out;
     - each send with the authorization the database required (an approval, a grant with its granter and conditions, or a comms plan);
   - the recorded outcomes;
   - every bind, verification and unbind of a control credential, with its probes;
   - the versions:
     - model pinned and served, and the prompt version, per slot;
     - the decision's taxonomy, hypotheses, rules, packs and calibration;
     - each runbook's SOP hash.
3. **Versions are recorded from now on.** `llm` events carry `prompt_version`, and the triage decision (event and `decision_json`) carries `versions`. Earlier traces say "not recorded" rather than guessing.
4. **No secrets.** Before signing, every string goes through the outbound detectors (secrets and card numbers), and the report lists what was redacted, as counts by class.
5. **Signature: Ed25519 over the canonical JSON** (01 §7.1) of the report without its `signature` block. The key is derived from the master key with HKDF-SHA256 (`info` = `supportagent/audit-report/v1/` + tenant id), so the instance stores no new secret, and each tenant signs with its own key. The report carries the public key and its id (the first 16 hex digits of its sha256). These say which key signed it; they don't make it trusted. An auditor gets the public key once, out of band (`supportagent audit key`), and verifies against that (`supportagent audit verify --public-key`). Rotating the master key rotates the signing key. Reports signed before still verify against the old public key.
6. **Format version 1** (`report_version`). A verifier refuses a version it doesn't know.
7. **Who:** admins, through the CLI and `/api/v1/traces/{id}/audit` (linked from the case page). The report is read-only and writes nothing.

## Consequences

- **Better:** an approval, a send, a step on a system or a credential's scope can be shown to a person outside the team, with proof the document wasn't edited after it was generated.
- **Worse:** one more derived key tied to the master key; losing the master key also loses the ability to sign new reports (old ones still verify). The report is only as complete as the record: what happened before versions were recorded is marked so.
- **Not decided here:** a timestamping authority or a transparency log for the signatures; a KMS-held signing key (WP-306's KMS adapter can take it over).
- **Tests:** `test_audit_report_complete_for_trace`, `test_audit_report_signature_verifies`, `test_audit_report_no_secrets` (both engines through the integration legs), `test_an_admin_downloads_the_report_and_the_cli_verifies_it`.
