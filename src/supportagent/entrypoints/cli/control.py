"""``supportagent control bind|verify|unbind`` (ADR-0027 §4, WP-218).

The write credential is the scoped socket proxy's URL with its user and token
(``http://supportagent:<token>@sa-control:2375``). ``bind`` proves it can read and
restart the canary container and is refused everything else, then stores it in
the vault; nothing is stored otherwise. It is read from a hidden prompt or
``--stdin``, never echoed. Exit codes: 0 bound (or still bound), 1 refused (or
unbound by ``verify``), 2 a config or input problem.
"""

from __future__ import annotations

import sys
from pathlib import Path

import typer

from supportagent.app.control_binding import ControlVerdict
from supportagent.bootstrap import control_command, record_control_command
from supportagent.config.loader import load_config_default
from supportagent.domain.errors import ConfigError, DomainValidationError

app = typer.Typer(help="Container control's write credential (ADR-0027).", no_args_is_help=True)

_CONFIG = typer.Option(Path("supportagent.yaml"), "--config", help="supportagent.yaml (vault).")
_BY = typer.Option("cli", "--by", help="Who is doing this, for the audit trail.")


def _print(found: ControlVerdict) -> None:
    for p in found.probes:
        typer.echo(f"  {p.kind:<6} {p.probe:<32} {p.outcome}{f': {p.detail}' if p.detail else ''}")


@app.command("bind")
def bind(
    config: Path = _CONFIG,
    stdin: bool = typer.Option(False, "--stdin", help="Read the credential from standard input."),
    by: str = _BY,
) -> None:
    """Prove the proxy credential is exactly its scope, then bind it."""
    secret = (
        sys.stdin.readline().strip()
        if stdin
        else typer.prompt("proxy URL with user and token", hide_input=True).strip()
    )
    try:
        found = control_command(load_config_default(config), lambda b: b.bind(secret, actor=by))
    except (ConfigError, DomainValidationError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(2) from exc
    _print(found)
    if found.bound:
        typer.echo("bound: the credential can restart, stop and start the listed containers only")
        return
    typer.echo(f"refused, nothing stored: {found.why}", err=True)
    raise typer.Exit(1)


@app.command("verify")
def verify(config: Path = _CONFIG, by: str = typer.Option("system", "--by")) -> None:
    """Run the bound credential's probes again; unbind it if they no longer pass."""
    try:
        found = control_command(load_config_default(config), lambda b: b.reverify(actor=by))
    except ConfigError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(2) from exc
    if found is None:
        typer.echo("no control credential is bound")
        return
    _print(found)
    if not found.bound:
        typer.echo(f"unbound: {found.why}", err=True)
        raise typer.Exit(1)
    typer.echo("still bound")


@app.command("unbind")
def unbind(config: Path = _CONFIG, by: str = _BY) -> None:
    """Take the control credential out of the vault."""
    try:
        removed = control_command(load_config_default(config), lambda b: b.unbind(actor=by))
    except ConfigError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(2) from exc
    typer.echo("unbound" if removed else "no control credential was bound")


_DATABASE = typer.Option(..., "--database", help="A catalog database name (tools.records).")
_TABLE = typer.Option(..., "--table", help="The table, schema-qualified or not.")
_COLUMN = typer.Option(..., "--column", help="The one column the role may update.")
_KEY = typer.Option(..., "--key", help="The key column a step's row id matches.")


@app.command("bind-record")
def bind_record(  # noqa: PLR0913, PLR0917 — the column, then the usual options
    database: str = _DATABASE,
    table: str = _TABLE,
    column: str = _COLUMN,
    key: str = _KEY,
    config: Path = _CONFIG,
    stdin: bool = typer.Option(False, "--stdin", help="Read the DSN from standard input."),
    by: str = _BY,
) -> None:
    """Prove a Postgres role may update exactly one column of one table, then bind it."""
    secret = (
        sys.stdin.readline().strip()
        if stdin
        else typer.prompt("the role's DSN", hide_input=True).strip()
    )
    try:
        found = record_control_command(
            load_config_default(config), lambda b: b.bind(secret, actor=by),
            database=database, table=table, column=column, key=key,
        )  # fmt: skip
    except (ConfigError, DomainValidationError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(2) from exc
    _print(found)
    if found.bound:
        typer.echo(f"bound: {database} {table}.{column}, keyed by {key}, and nothing else")
        return
    typer.echo(f"refused, nothing stored: {found.why}", err=True)
    raise typer.Exit(1)


@app.command("unbind-record")
def unbind_record(  # noqa: PLR0913, PLR0917 — the column, then the usual options
    database: str = _DATABASE,
    table: str = _TABLE,
    column: str = _COLUMN,
    key: str = _KEY,
    config: Path = _CONFIG,
    by: str = _BY,
) -> None:
    """Take a record credential out of the vault."""
    try:
        removed = record_control_command(
            load_config_default(config), lambda b: b.unbind(actor=by),
            database=database, table=table, column=column, key=key,
        )  # fmt: skip
    except ConfigError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(2) from exc
    typer.echo("unbound" if removed else "no credential was bound for that column")
