# Next steps (as of 2026-11-30)

> **2026-11-20: v0.2 is re-scoped by [ADR-0022](adr/0022-v0-2-sre-on-live-signals.md).** 0.1.0 is released. Item 1.4's "first real system" is now the proving ground for v0.2: SRE on live signals (alert intake, an opt-in exporter stack, onboarding-proposed detectors, code-aware RCA, recovery runbooks), with every system-specific item kept as the deployment's data and every incident reproduced generically on System D. The work packages are WP-211 to WP-218 in [12-wp-v0.2.md](tech-spec/12-wp-v0.2.md), in that order. The sections below are the record of v0.1's path.


Where SupportAgent stands after ADR-0015 (onboarding and plugins), ADR-0016 (plugins are data) and ADR-0017 (the onboarding autopilot), and what comes next, in order.

## Where it stands

`supportagent onboard run --system system.yaml --workspace <dir>` takes any system through one loop:
1. reads it, read-only;
2. senses which plugins apply, from those installed and any catalogue;
3. installs what's available, each proved on its own lab here;
4. maps the system and its incident history;
5. asks for least-privilege, read-only access;
6. replays the history per incident class against the 70% bar;
7. fits the classifier's calibration;
8. names what nothing covers.

It ends with what's needed from a person, ranked by the incident weight each item holds back. Re-running continues where it stopped.

Three reference systems (Java/Oracle, data platform, Node/MongoDB/RabbitMQ) are its regression tests. They are synthetic.

**Status words.** A system is *deployed* when an instance runs against it and receives its signals; *onboarded* when onboarding has run end to end (graph, catalog, detectors, access) and a person has reviewed it; *ready* for an incident class when that class passes readiness (the lab bar, 0 false causes and shadow routing 75%, §1.3). A case on a class that isn't ready goes to the safe default.

**The proving ground (ADR-0022), as of 2026-11-30:** deployed and onboarded (self-onboarded, its catalog and facts reviewed, 4 detectors enabled); the first real alert, a stopped container run as a drill on 2026-11-27, opened the right case with a supported RCA. **Ready: 0 classes**, so routing stays at the safe default until people record outcomes (ADR-0024; about 16 confirmed per label at the 0.80 floor).

## 1. The path to a real system (in order)

### 1.1 Capture evidence from live tools (*delivered*, WP-E1, ADR-0018)

`onboard evidence` (and an `evidence` step in `onboard run`, before readiness) reads each past incident of a testable class as of its open time. It uses the probes RCA would plan, through the tool registry, so every read is a `tool_call` event.
- **Can read the past:** `logs.search` (Loki), `metrics.query` (Prometheus), `changes.recent` and `gha.recent_runs`. Each has `run_as_of`.
- **Point-in-time** (locks, sessions, pods, MCP-served capabilities): marked *not replayable*.
- **Aged out:**
  - older than `onboarding.retention_days` (logs 30, metrics 15, changes 90, CI 400 by default);
  - or the store's newest page doesn't reach back.

  Reported, never read as "nothing was wrong".
- **The replay rule:** an incident is replayed only when every read of its cause came back. Without the decisive evidence, the replay drifted to another hypothesis: a lock read only as the pool exhaustion it caused, six false causes in System A's lock class.
- A class with nothing replayable says why: *visible only live: prove it in shadow* (1.3), or *aged out*. It asks for evidence, not for a plugin.
- Done: fakes with history reach System A's fixture readiness exactly.

**Follow-ups:**
- Oracle history from AWR/ASH (`DBA_HIST_*`): **not pursued**. There is no Diagnostics Pack licence (maintainer, 2026-11-02), so Oracle lock and session evidence stays point-in-time: those classes are proven live, in shadow (1.3).
- An MCP binding that maps a time argument.

### 1.2 Bind approved credentials and verify they are read-only (*delivered*, WP-O5b, ADR-0019)

`supportagent onboard bind <id>` takes an approved request's credential from a hidden prompt or `--stdin`, never from a web page.
- **The probes:** the contract's verifier runs them with the credential. `verify_can` must work. Every `verify_cannot` must be refused. The probes never write: they read the system's own account of the credential's privileges, or make an operation that changes nothing.
- **The verdict:** proven read-only, the credential goes to the vault (`onboarding.credentials_vault`, sealed under the master key, never the database) and the request is `bound`. Otherwise nothing is stored and the request reopens with why. Anything that can't be told counts against the credential.
- **The record:** every probe is on the request and in the audit trail, redacted of the credential.
- **Use:** a bound `oracle_ro` credential serves the Oracle tools.
- **Keeping it true:** `onboard verify` re-runs every bound credential's probes; one that can write now is unbound and reopened.
- Done: fakes of Oracle, MongoDB and RabbitMQ, each with a read-only and a read-write account, bind the first and refuse the second.

**Follow-ups:**
- Verifiers for the other contracts (GitHub, Snowflake, Kafka, Airflow, Grafana and the rest). Until one exists, a contract is never bound.
- Starting an MCP server (MongoDB, RabbitMQ) with its bound credential: the installer's job (§3).
- ~~Run `onboard verify` on a schedule~~ (*done*): the worker's `onboard.verify` job runs every `onboarding.verify_interval_h` (default 24; `0` turns it off). It logs a warning for each credential it unbinds, and its `rows` count those.
- Meeting real systems: the verifiers are tested against faithful fakes only.

### 1.3 Shadow replay (*delivered*, WP-O6c, ADR-0020)

Readiness runs the lab harness: the real classifier and RCA, with tools from evidence. Shadow replay runs the same incidents through the real pipeline in shadow mode, so readiness also covers dedup, grouping, calibration, the severity cap and routing.
- **The gate:** a class the lab proved stays ready only when shadow routes 75% of its incidents with its label, each on its own case. The lab's baseline guards the lab's own verdict.
- **The finding:** all three reference systems measure 0% ready. Calibration needs about 16 correct classifications per label, and they hold 3 to 7 incidents per class. The floor stays (maintainer's decision).
- **Learning live:** every resolved live case calibrates its label. Status says how many more each label needs. On an alerts-only system (no tickets), a person resolves a case on its page with what it was; with no history, each recorded label is a readiness class (ADR-0024).
- **Proven live:** in shadow, RCA also runs on held-back cases with bound credentials. Its result stands in for evidence an incident never had, once the ticket resolves.
- **Catalog gaps:** services the catalog wouldn't route are reported as a configuration need.

**Follow-ups:**
- ~~Have onboarding propose the catalog from the graph~~ (*done*): `supportagent onboard catalog` drafts `catalog.proposed.yaml` for review. The paging integration is left to a person.
- Prove `onboard ingest --refresh` plus `onboard run` on a real system, on a schedule.
- Alert storms in the replay: the histories hold tickets only.

### 1.4 A first real system (*in progress*: the proving ground, ADR-0022)

Point `onboard run` at a real ServiceNow scope, Confluence spaces and repositories (see `docs/AWAITING-INPUT.md`). Expect:
- gaps the reference systems never showed;
- recordings to make with the real model;
- probably a plugin or two to write from `plugin new` scaffolds.

That run, not the fixtures, decides what comes after. Since 2026-11-20 the proving ground is that system; its status is above, and its work is v0.2 ([12-wp-v0.2.md](tech-spec/12-wp-v0.2.md)).

### 1.5 Transaction tracing (*delivered* on the reference systems, [ADR-0021](adr/0021-transaction-tracing.md))

Answer "where is business object X, and is that where it should be?" for one reviewed business flow on the real system. Triage answers "what is wrong with this system?"; this covers the stuck object on healthy systems, which raises no alert.
- **Flows as data:** onboarding drafts each flow's stages, the component per stage and the lookup that finds one ID at each stage. A person reviews it before it is used, because specs go stale.
- **Correlation verified:** each stage's lookup is checked against sample IDs. A stage that can't find them is a correlation gap ("unknown" at question time, never "missing").
- **Candidate flows:** onboarding ranks the business objects tickets ask about most, and whether their IDs appear in logs. The maintainer picks the first.
- **Logs and messages first:** a stage reads business records only where onboarding showed logs and messages can't establish it. Record reads use declared queries keyed by one ID, a field allow-list and an audit trail, and an admin enables each flow.
- **PII:** every stage result, logs included, goes through Presidio (local, optional install) and is pseudonymised consistently before the model sees it. If the analyser is missing, tracing fails closed. The lab seeds PII and gates on none reaching a model request.
- **The answer:** the actual timeline from tool results, the first deviation from the flow, RCA scoped to that component, then a short business-language summary, all cited. "Couldn't tell" names the missing stage.
- **Its own lab:** 20–30 labelled questions per flow, with zero wrong-stage claims.

Progress:
- ~~The PII layer~~ (*done*, WP-T1): `pii.engine: presidio` (`supportagent[pii]` plus a spaCy model). Field allow-list first, then consistent per-question placeholders, with the traced ID kept. Fails closed, nothing fetched from the network, and `doctor` has a `pii` check.
- ~~Flows and the tracer~~ (*done*, WP-T2): flow files in `tracing.flows_dir` (`supportagent flow list` / `validate`). `supportagent trace FLOW ID` gives the timeline and a verdict from tool results only, audited as a `trace` event. A flow that reads records is refused until it is listed in `tracing.record_flows`. 
- ~~The answer~~ (*done*, WP-T3): RCA runs on the component where the object stopped, and its causes are pseudonymised with the same placeholders. The model sees numbered facts only. Each sentence must cite facts and pass `check_trace`, and the template answer needs no model. An end-to-end test checks that no PII reaches a model request.
- ~~The lab~~ (*done*, WP-T4): `supportagent eval trace` runs each flow fixture's labelled scenarios (`evals/trace`; System C's shipment flow, 25 scenarios) through the real tracer and explainer. Gates: no wrong stopping stage, stuck objects found, every can't-tell naming its stage, no seeded PII in any model request, and the share of answers kept. Recorded live with Qwen; CI replays it. The judge doesn't count lateness after a stage that wasn't seen.
- ~~Candidate flows~~ (*done*, WP-T5): `supportagent onboard flows` ranks what tickets ask about by id and drafts an unreviewed flow per candidate, its stages in graph order. `supportagent flow verify FILE --sample ID…` finds the stages that can't see completed objects (correlation gaps).
- ~~The trace page~~ (*done*, WP-T6): `/ui/trace` traces with a reviewed flow as the signed-in user, under a new `trace` permission (analyst, approver, admin).
- ~~Reading records~~ (*done*): `records.query` runs a reviewed `SELECT` over a separate read-only connection (`tools.records`), with the id as a bound parameter. Flows use it for stages logs can't establish, and pack probes can use it to debug data anomalies (maintainer's decision, ADR-0021 §4).
- Fitted on the proving ground: the backtest flow (logs only) and the order flow (records) both verify and trace.

A flow is usable once its lab passes; the calibration floor doesn't apply. The generic parts (the flow model, candidate flows, the PII layer, the lab) were built on the reference systems first.

## 2. Operating what was added: control, monitoring, observability (WP-A6)

The onboarding work ships its outputs: the status page, readiness, gaps and drift. It ships almost none of the operational instrumentation the rest of the product has. Nothing it adds emits events, `doctor` checks none of it, and its policies have no switches. Before a real system relies on it:

### 2.1 Observe: events and an audit trail (*delivered*, WP-A6a)

Delivered as one new event kind, `onboarding`, whose `payload.action` names the event (the log goes from 20 kinds to 21, migration 0020). Access and graph decisions are written in the same transaction as the decision. The onboarding page shows the recent activity. `drift_found` and `plugin_disabled` land with the switches (2.3).


Add event kinds, written to the append-only event log like every other decision (INV-03), and shown on the case or onboarding timeline:

| Event | Why |
|---|---|
| `onboarding_step` (step, state, digest, detail) | what each run did, and when it was blocked |
| `plugin_installed` (id, version, catalogue, sha256, lab result, who or `auto`) | supply chain: who brought which code-free plugin in, from where, and how it did here |
| `access_decided` (request, decision, who) | access decisions today live only on the request row |
| `graph_fact_decided` (fact, decision, who) | the same for the SME review |
| `readiness_assessed` (ready share, per-class status, model) | how readiness moved over time |
| `calibration_fitted` (labels, n, model, in use or ignored) | which table triage scores against |
| `drift_found` (findings) | changes waiting to be re-onboarded |

### 2.2 Check: `doctor` (*delivered*, WP-A6c)

A new `onboarding` check:
- **Plugins:** it fails if the plugin index doesn't load, a pin doesn't verify (`tree_sha256` included) or an embedded pack is missing. It names the disabled plugins and warns on a catalogue that doesn't load.
- **Declared capabilities with no backend:** a capability a plugin declares, which a pack some service selects checks, with no `tools.bindings` entry is named. Otherwise the check silently never runs (for example `rabbitmq.queues` for a service whose stack is `rabbitmq`). Binding is a deployment fact, so this lives in `doctor`, not the offline gaps step.
- **Readiness freshness:** when the report was made, and a warning when the plugins changed since. The report now stores the index digest. Model and history changes still show on the onboarding page, not here.
- **Calibration in use:** whether triage uses the fitted table or the configured artifact, and why:
  - the switch;
  - nothing fitted yet;
  - edited counts;
  - the fitted table's model differs from triage's.
- **Routing:** `enforce` or `report`.

### 2.3 Control: switches (*delivered*, WP-A6b)

Delivered:
- `onboarding.routing` and `onboarding.calibration`;
- `plugin disable` / `enable`, kept in the index and audited;
- `onboard watch --every-hours N` (`--once` for cron) instead of a worker job. A cycle calls the model and can take minutes, so it runs as its own process and never stalls triage. Drift findings are audited (`drift_found`) and shown on the onboarding page.


| Setting | Default | What it does |
|---|---|---|
| `onboarding.routing` | `enforce` | `report` keeps measuring readiness but stops it gating triage and claims, for an incident or a first week |
| `onboarding.calibration` | `fitted` | `artifact` ignores the fitted table |
| `plugins.auto_install` | `none` | exists; documented as the supply-chain switch |
| `plugin disable <id>` / `enable` | | takes a plugin out of detection and packs without uninstalling it; recorded as an event |
| A scheduled `onboard run` | off | a worker job (daily, configurable) so drift is found without a person, raising a need when it finds something |

### 2.4 Monitor: `/ui/stats` and the onboarding page (*delivered*, WP-A6c)

- `/ui/stats` has a *Readiness and calibration* section:
  - RCA claims tagged `not_ready` (supported by evidence, held back by readiness), over cases with an RCA;
  - cases routed safe as `class-not-ready`;
  - the calibration in use, and why.
- The onboarding page shows the ready share over the recent assessments (from the audit trail), above the activity table.
- There is no Prometheus endpoint in the product today (it observes others, not itself). If the deployment wants one, the counters above are the first to expose.

## 3. Smaller follow-ups (any order)

- ~~Git catalogues~~ (*done*): `plugins.catalogs` accepts `{git, ref, path}`. The ref must be a full commit id. The commit is fetched shallowly and read-only into `plugins.cache_dir`, checked against the pin, and stripped of `.git`. `supportagent plugin fetch` fetches it, or onboarding does when it senses; `doctor` never fetches.
- ~~Live discovery declared by plugins~~ (*done*): `provides.discovery` maps a live capability's result onto the graph as data. The six core mappings moved into the kubernetes, oracle, kafka, snowflake and airflow plugins, and the three reference systems' structured facts are identical before and after.
- ~~Fix two flaky tests~~ (*done*, #102 and its follow-up). Both came from one bug: a CEL check that ran out of its 50 ms budget read as "didn't hold". That happened whenever another thread held the interpreter lock, such as the MCP server in the canary test. The canary's clean run then missed a cause, and SOP auto mode's positive check went missing. Now the budget is 1 s, and a timeout is a step that didn't run. `test_sop_auto_db` pins that a check that couldn't be evaluated never sends on a grant.
- ~~Knowledge for System B's stack~~ (*done*): the kafka, snowflake, spark, data-quality and streamlit plugins are evaluated, data only (declared capabilities served by MCP), with packs and labs (13 of 16 lab scenarios pass, no false causes) and System B's evidence. With a perfect classifier its causes hold 98% of the incident weight in the lab. With Qwen, six classes are lab-ready and, like A and C, held back in shadow by calibration. A failed job is the core `batch/failure` label (the plugins' duplicate `job/failure` is gone). Airflow is still a skeleton: none of System B's causes is an Airflow one.
- The installer:
  - ~~catalogues and onboarding~~ (*done*): the wizard's optional *Onboard this system* writes `local/system.yaml` and `plugins.catalogs`, and `./install.sh` runs `onboard run` as its last step (`./install.sh onboard` again).
  - Still open: start each MCP server a plugin needs with its bound credential (ADR-0019 §5). It waits for a real system to name the servers: the reference plugins' images are placeholders, and each server takes its credential its own way, which the plugin manifest would have to declare.

## Suggested order

1.1 and 1.2 (delivered), which together unblock a real system; then 2 (control and observability, delivered); then 1.3 (delivered); then 1.4 on a real system as soon as one is available; then 1.5 (transaction tracing) on that system. Section 3 fits around them.
