# Backlog

Known gaps, deferred deliverables and follow-ups found while reviewing the merged work packages. Each item names the WP it came from and the WP that should pick it up. When an item is done, delete its row and reference the backlog ID in the PR.

**Priority:** **P1** fix before the code path is wired into a running service (WP-011 / WP-016); **P2** fix within v0.0; **P3** later or opportunistic.

## Outbox and executor

| ID | P | Item | From | Pick up in |
|---|---|---|---|---|
| BL-057 | P3 | **Verify and roll back on its own** (long-term; maintainer 2026-11-29: keep on the pathway, don't start soon). The bar a skeptical SRE sets before an agent touches prod: prove the cause (deploy, log lines, the metric that moved), fix with scoped permissions, verify recovery and roll back if the fix didn't work, never cause a second incident. Today the first two are covered by design (cited exhibits and entailment; DB-enforced approvals, credentials proven to their scope) and the agent writes nothing to prod. Open: WP-218's per-step verification check and declared revert; then a revert that runs on a failed check under the same approval as the fix (approve fix + revert together), which goes past ADR-0022 §6's "never on its own judgement" and needs its own ADR; blast-radius limits; a failed check halts the runbook and hands it to a person. Also on this path: deploy correlation needs CI access, code-aware RCA (WP-216), live log browsing from the UI (needs an ADR) | conversation review 2026-11-29 | after WP-218; not scheduled |
| BL-058 | P2 | **Onboarding names each service's container.** A recovery step acts on the catalog service's `container` (ADR-0027 §4), which a person adds to the catalog by hand today (the proving ground and System D both do). The docker-compose plugin knows it: `container_name:`, or `<project>-<service>-1`. Carry it through the graph into the drafted catalog entry, for review like the rest. | v0.2 exit demo, 2026-12-02 | v0.2.x |

## LLM boundary

| ID | P | Item | From | Pick up in |
|---|---|---|---|---|

## ServiceNow and sync

| ID | P | Item | From | Pick up in |
|---|---|---|---|---|

## Wiring, tenancy, housekeeping

| ID | P | Item | From | Pick up in |
|---|---|---|---|---|
| BL-023 | P2 | **WP-012 DoD, staging leg:** login against one real IdP in staging. The Authlib/joserfc adapter is covered by a mock IdP (discovery, PKCE, nonce, iss/aud/exp, signature, key rotation); a real IdP run needs staging. | WP-012 | before WP-016 |
| BL-026 | P3 | The admin UI's forms are plain HTML posts, and HTMX is not loaded. When in-place updates are wanted (e.g. the TTL countdown), self-host `htmx.min.js` under `/static` so CSP stays `script-src 'self'`. | WP-013 | any; *since ADR-0025* the UI ships same-origin JavaScript (`graph3d.js`, `ui.js`, vendored three.js) served from `/static`, so the vendoring path exists |
| BL-033 | P2 | **Internal comms plans.** The trigger's plan path (ARCH §6.2 path 3) authorizes customer kinds only, so v0.1 plans are customer plans (`servicenow_comment` → `customer_comment`). An internal cadence would post work notes, which need the T1 grant path or a widened trigger (ADR). | WP-102 | when an internal cadence is wanted |
| BL-036 | P3 | **Case-memory text index.** BM25 is computed in the application over the tenant's resolved cases (identical on both engines, fine for a v0.1 corpus). Past a few thousand cases, pre-filter with SQLite FTS5 / a Postgres `tsvector` GIN index, keeping the in-app scorer for the final ranking. Also: `resolved_by` edges (case → resolution action) aren't derived yet, so `graph_similarity` uses `similar` edges only; the v0.2 cross-encoder reranker is not started. | WP-108 | when the corpus grows / v0.2 |
| BL-037 | P1 | **The v0.1 holdout.** The quality harness is built (WP-104), but the 150-250-case holdout (>= 60 P1/P2, >= 10 per routed label, `source:` required, split by time and signature in `evals/splits.yaml`) must come from the design partner's corpus. Tag those cases `holdout`. Also: a nightly live quality run needs a model key and a config in CI secrets; citation faithfulness joins the report with RCA claims (WP-110). | WP-104 | when partner data arrives |
| BL-038 | P1 | **The one v0.1 change source** (ARCH §7, CAP §6 item 7): exactly one of Argo CD, Terraform Cloud runs, Consul, or ServiceNow change requests, whichever the design partner already has. Until it lands, `recent_change_push` can be at best INCONCLUSIVE (ARCH §5.5). Needs the partner's answer. | WP-107 | when the partner chooses |
| BL-039 | P1 | **Citation-faithfulness pairs from real incidents.** `eval entail` gates the checker on 27 curated pairs from the lab's tool worlds (faithfulness >= 0.95, zero false supports; BL-039 PR). Still open: pairs curated from the partner's incidents (with BL-037). Also: a runbook's `comms_if_supported` (internal) is recorded on the artifact but drafts nothing until internal comms plans exist (BL-033). | WP-110 | with BL-037 |
| BL-040 | P2 | **Who is on call in `enrich_page`.** The RCA page enrichment (`enrich_page_rca_v1`, BL-040 PR) carries the outcome, the cause, the hypotheses checked and the SOP steps awaiting approval. Still open: who is on call (`oncall.who`), as an allowlisted field, never LLM free text. | WP-112 | opportunistic |
| BL-041 | P1 | **Assisted treatment/control split** (ARCH §8.4, C22). v0.1 assisted mode (ADR-0008) applies to every catalog service. The assisted-delta value number needs a treatment set (assisted) and a control set (human-only) agreed with the partner, and `stats` reporting the delta with confidence intervals. | ADR-0008 | v0.2 |
| BL-049 | P3 | **MCP `stdio` servers.** The WP-M06 client speaks streamable HTTP only (ADR-0012). Many MCP servers are stdio-only: add a `command:` registration that runs one privilege-restricted subprocess per server (ARCH §20 secrets row), with the same declared-tools and read-only rules, contract-tested against the SDK's stdio server. | WP-M06 | when a partner's server is stdio-only |
| BL-052 | P3 | **Hybrid retrieval and a persisted index.** `knowledge.search` is BM25 over chunks built at startup. Add a local embedding model (hybrid scoring) once a doc corpus shows BM25 misses in the lab's recall gate, and persist chunks with a re-index job when sources grow past a few thousand chunks. | WP-M08 | when recall or startup time needs it |
| BL-053 | P3 | **Approval-only mode for limited connectors.** A connector without `history` (no takeover detection) runs shadow-only today (ADR-0013). Add a mode where every write needs a per-action human approval: no grant-covered sends, no comms cadence. That is the degradation ADR-0011 §3 sketched. | WP-M07 | when a customer's incident system lacks change history |
| BL-054 | P2 | **SOP auto mode: the remaining conditions.** Auto mode shipped (BL-054 PR, ADR-0014 part 2). Still open: a minimum calibrated score as a grant condition (waits for ADR-0003 calibration) and time windows. | ADR-0014 part 2, ADR-0003 thresholds | after calibration |
| BL-055 | P3 | **LLM distillation of unstructured docs.** `runbook new --doc` reads the doc's `hypotheses:` front matter (or Confluence `hypothesis-` labels). For prose-only docs, add a `distill` slot that maps doc text to ordered pack hypothesis ids (taxonomy ids only, like `propose_hypotheses`), with recorded lab cases scoring it against analyst-labelled docs. The output stays a reviewed draft. | WP-M08 distillation | when teams have prose-only runbooks |
| BL-056 | P2 | **Transaction tracing** (ADR-0021, accepted). For one reviewed business flow, chosen from candidates onboarding proposes: stages with the component and a declared one-ID lookup each; correlation verified against sample IDs (gaps are needs); logs and messages first, business-record reads only where they can't establish a stage, through declared queries with a field allow-list and audit; PII pseudonymised by Presidio on every stage result, failing closed; the answer is the actual timeline, the first deviation, RCA scoped to that component and a cited business-language summary; a per-flow lab with zero wrong-stage claims. Read-only: no routing, no proposals. | roadmap 1.4 (a real system) for fitting a flow | generic parts now; the first flow on the real system |
