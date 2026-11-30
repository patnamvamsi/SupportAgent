# Quickstart

> **On a laptop?** `./install.sh` does all of this for you: it asks the questions, writes the config and secrets, and runs SupportAgent, Postgres and a Keycloak sign-in in Docker. See the [README](../README.md#install-on-your-laptop). This page covers a hand-built deployment with your own identity provider and database.

From a clean checkout to a running shadow deployment against your ServiceNow instance. Shadow mode **never writes to ServiceNow**: the agent reads tickets, triages them, and records what it *would* have done.

## 1. Install

```bash
uv sync
supportagent --version
```

## 2. Configure

Copy the examples and edit them for your tenant: instance URL, integration user, catalog services, routing.

```bash
cp supportagent.example.yaml supportagent.yaml
cp catalog/services.example.yaml catalog/services.yaml
```

Secrets are never in the file. Each `*_env` key names an environment variable:

```bash
export SUPPORTAGENT_DB_URL=sqlite:///data/sa.db
export SA_MASTER_KEY_ENV=$(python -c "import secrets; print(secrets.token_hex(32))")
export SN_CLIENT_ID=... SN_CLIENT_SECRET=...
export OIDC_CLIENT_ID=... OIDC_CLIENT_SECRET=...
export SA_SESSION_SECRET=$(python -c "import secrets; print(secrets.token_urlsafe(48))")
export ANTHROPIC_API_KEY=...
export PAGERDUTY_TOKEN=...      # paging: attach-only (enrich_page, page lookups); or comment out paging:
```

### The identity provider client

Register SupportAgent as a confidential OIDC client using the authorization-code flow with PKCE (S256). Allow two URLs: `<base>/auth/callback` as the **redirect URI**, and `<base>/ui/login` as the **post-logout redirect URI**. Sign out sends the browser to the provider's `end_session_endpoint`, so the provider's session ends too. A provider that refuses the second URL shows its own error page after sign-out, but the user is still signed out of SupportAgent. Installs made with `./install.sh` before this change need the post-logout URL added in the Keycloak admin console: open the `supportagent` client and add it under *Valid post logout redirect URIs*.

### The ServiceNow integration user

Create a dedicated user (for example `svc_supportagent`) with the `itil` role, and nothing broader: `doctor` warns about `admin`, `security_admin` or any role it can't read. Sync also reads each changed record's history, so the user needs **read access to `sys_audit` and `sys_journal_field`**. ServiceNow restricts both tables by default. Create a role (for example `x_supportagent_history`), add a read ACL for it on each table (`sys_audit` and `sys_journal_field`, both the table and its fields), and grant it to the user. `doctor` fails `servicenow.history_access` until this is done.

### Read-only evidence for RCA (optional)

Each tool is registered only when its `tools:` section is configured, and each needs read access only:

| Tool | Grant |
|---|---|
| `postgres.*` | a Postgres role with `pg_monitor` (no table privileges); one `dsn_env` per database, listed in the service's catalog `databases:` |
| `metrics.query` | a Prometheus read token, if your Prometheus needs one |
| `k8s.pod_status`, rollouts in `changes.recent` | a service account with `get`/`list` on `pods` and `replicasets` in the service's namespace |
| `changes.recent` (deploys) | the GitHub token already used by `gha.recent_runs` |

The Postgres tools run fixed `SELECT`s over the `pg_stat_*` views in a read-only session with a statement timeout; no SQL comes from a runbook or a ticket.

## 3. Database and checks

```bash
supportagent migrate
supportagent doctor --setup --discover-automation
```

`doctor` checks the config, the database, ServiceNow read access and journal visibility, paging integrations, the LLM and your identity provider, and never writes to ServiceNow. `--setup` requests the default T1 grants; approve them at `/ui/setup`. `--discover-automation` lists the non-interactive users that assign tickets; confirm or reject each one there too.

## 4. Calibrate

```bash
supportagent eval run --suite smoke
supportagent eval run --suite smoke --live --write-calibration --config supportagent.yaml
```

The first run is offline (a scripted LLM) and checks the wiring. The second calls your model and writes `evals/artifacts/calibration.json`.

## 5. Run

```bash
supportagent run --host 0.0.0.0 --port 8000
```

`run` starts the admin UI and API **and** the worker, which polls ServiceNow and drains webhooks. In a split deployment, run `supportagent serve` and `supportagent worker` separately. Sign in at `http://localhost:8000/ui/login`: the first person to sign in becomes admin.

## 6. Watch the shadow run

```bash
supportagent stats --mode shadow --window 30d
supportagent shadow import exports/last-50-incidents.jsonl
```

`/ui/stats` shows triage agreement with its Wilson lower bound, the promotion gate (CAP §4.7) and approval fatigue. `shadow import` replays a history export, which is how the provisional thresholds get set (ADR-0003). Promotion to assisted mode is your decision: set `mode: assisted` once the gate passes and every automation-actor candidate is decided in `/ui/setup`. The worker then sends approved and grant-covered actions (ADR-0008). Before you switch, set `calibration.min_score` to 0.80 (prov.): a floor of 0 routes every label, calibrated or not. The gate counts agreement over cases; the floor is per label, the Wilson lower bound of that label's accuracy with at least 10 observations ([CAP §4.7](spec/CAPABILITIES.md#47-shadow-mode--trust-ramp-c16)).
