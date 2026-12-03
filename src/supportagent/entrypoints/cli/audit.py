"""``supportagent audit report|verify|key`` (WP-304, ADR-0028).

``report <trace-or-case>`` writes the signed audit report as JSON (to stdout,
or ``--out``). ``key`` prints this instance's public key and its id: give
them to an auditor once, out of band. ``verify <file> --public-key <key>``
checks a report against the key the auditor trusts (default: this
instance's). Exit codes: 0 ok, 1 a report that doesn't verify or a database
problem, 2 a config problem, 4 nothing found.
"""

from __future__ import annotations

import json
from pathlib import Path

import typer

from supportagent.bootstrap import (
    audit_public_key,
    audit_report,
    resolve_master_key,
    verify_audit_report,
)
from supportagent.config.loader import load_config_default
from supportagent.config.schema import AppConfig
from supportagent.domain.errors import ConfigError, ExternalServiceError, NotFound

app = typer.Typer(help="Signed audit reports (WP-304).", no_args_is_help=True)

_CONFIG_HELP = "Path to supportagent.yaml (02 §1)."


def _load(config: Path) -> tuple[AppConfig, bytes]:
    try:
        return load_config_default(config), resolve_master_key()
    except ConfigError as exc:
        typer.echo(f"config error: {exc}", err=True)
        raise typer.Exit(2) from exc


@app.command("report")
def report(
    ref: str = typer.Argument(help="A trace id or a case id."),
    out: Path | None = typer.Option(None, "--out", help="Write here instead of stdout."),  # noqa: B008
    config: Path = typer.Option("supportagent.yaml", "--config", help=_CONFIG_HELP),  # noqa: B008
) -> None:
    """The signed audit report of a trace's case: decisions, approvals, sends, versions."""
    app_config, master_key = _load(config)
    try:
        found = audit_report(app_config, master_key, ref)
    except NotFound as exc:
        typer.echo(f"not found: {exc}", err=True)
        raise typer.Exit(4) from exc
    except ExternalServiceError as exc:
        typer.echo(f"database error: {exc}", err=True)
        raise typer.Exit(1) from exc
    text = json.dumps(found, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    if out is None:
        typer.echo(text, nl=False)
    else:
        out.write_text(text, encoding="utf-8")
        typer.echo(f"wrote {out} (key {found['signature']['key_id']})")


@app.command("key")
def key(
    config: Path = typer.Option("supportagent.yaml", "--config", help=_CONFIG_HELP),  # noqa: B008
) -> None:
    """This instance's public key for audit reports, and its id."""
    app_config, master_key = _load(config)
    public, key_id = audit_public_key(app_config, master_key)
    typer.echo(f"Ed25519 {public} (key id {key_id})")


@app.command("verify")
def verify(
    path: Path = typer.Argument(help="The report's JSON file."),  # noqa: B008
    public_key: str | None = typer.Option(
        None, "--public-key", help="The key the auditor trusts (default: this instance's)."
    ),
    config: Path = typer.Option("supportagent.yaml", "--config", help=_CONFIG_HELP),  # noqa: B008
) -> None:
    """Whether a report was signed with the key and hasn't changed since."""
    try:
        found = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        typer.echo(f"can't read the report: {exc}", err=True)
        raise typer.Exit(2) from exc
    if public_key is None:
        app_config, master_key = _load(config)
        public_key = audit_public_key(app_config, master_key)[0]
    ok, why = verify_audit_report(found if isinstance(found, dict) else {}, public_key)
    typer.echo(("verified: " if ok else "NOT verified: ") + why)
    raise typer.Exit(0 if ok else 1)
