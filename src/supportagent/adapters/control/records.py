"""``record_update`` through a role allowed exactly one column (ADR-0027 §3, §4; WP-218).

The credential is a Postgres DSN for a role with ``SELECT`` on the key and the
column and ``UPDATE`` on that one column of one table, and nothing else.

:class:`PsycopgRecordControl` reads the value and updates it as a compare-and-set
(``WHERE key = id AND column IS NOT DISTINCT FROM before``) in a time-limited
transaction, committing only when exactly one row changed. The identifiers are
checked plain names (``domain.record_update``), quoted again here; the id and
values are bound parameters.

:class:`PostgresScopeVerifier` proves a candidate role is exactly that scope by
asking Postgres what it may do (the privilege functions and the catalog), so the
probes never write:

- **can**: ``read the row`` and ``update the column``;
- **cannot**: ``insert into the table``, ``delete from the table``,
  ``update another column``, ``write another table``, ``change the schema``
  (superuser, ``CREATEROLE``/``CREATEDB``, ``CREATE`` on a schema, or owning a
  table, which can do anything to it).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from supportagent.domain.access_verify import ProbeOutcome, ProbeResult
from supportagent.domain.errors import ExternalServiceError
from supportagent.domain.record_update import RecordChange

CAN = ("read the row", "update the column")
CANNOT = (
    "insert into the table",
    "delete from the table",
    "update another column",
    "write another table",
    "change the schema",
)

_OTHER_COLUMNS = (
    "SELECT count(*) FROM information_schema.columns c "
    "WHERE c.table_schema || '.' || c.table_name = %(qualified)s AND c.column_name <> %(column)s "
    "AND has_column_privilege(%(table)s, c.column_name, 'UPDATE')"
)
_OTHER_TABLES = (
    "SELECT count(*) FROM pg_class t JOIN pg_namespace n ON n.oid = t.relnamespace "
    "WHERE t.relkind IN ('r', 'p', 'v', 'm') "
    "AND n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname NOT LIKE 'pg_%%' "
    "AND t.oid <> %(table)s::regclass AND ("
    "has_table_privilege(t.oid, 'INSERT') OR has_table_privilege(t.oid, 'UPDATE') "
    "OR has_table_privilege(t.oid, 'DELETE') OR has_table_privilege(t.oid, 'TRUNCATE') "
    "OR EXISTS (SELECT 1 FROM pg_attribute a WHERE a.attrelid = t.oid AND a.attnum > 0 "
    "AND NOT a.attisdropped AND has_column_privilege(t.oid, a.attnum, 'UPDATE')))"
)
_SCHEMA = (
    "SELECT (SELECT rolsuper OR rolcreaterole OR rolcreatedb FROM pg_roles "
    "WHERE rolname = current_user) "
    "OR EXISTS (SELECT 1 FROM pg_namespace n WHERE n.nspname NOT LIKE 'pg_%%' "
    "AND n.nspname <> 'information_schema' AND has_schema_privilege(n.oid, 'CREATE')) "
    "OR EXISTS (SELECT 1 FROM pg_class c JOIN pg_roles r ON r.oid = c.relowner "
    "WHERE r.rolname = current_user AND c.relkind IN ('r', 'p'))"
)


def _ident(name: str) -> Any:  # noqa: ANN401 — psycopg's sql.Composable
    from psycopg import sql  # noqa: PLC0415

    return sql.Identifier(*name.split("."))


def _connect(dsn: str, timeout_s: float, *, read_only: bool) -> Any:  # noqa: ANN401 — psycopg's
    import psycopg  # noqa: PLC0415 — the postgres driver the store already uses

    timeout_ms = int(timeout_s * 1000)
    options = f"-c statement_timeout={timeout_ms}"
    if read_only:
        options += " -c default_transaction_read_only=on"
    return psycopg.connect(dsn, connect_timeout=max(1, int(timeout_s)), options=options)


class PsycopgRecordControl:
    """``ports.control.RecordControl``: ``dsns`` maps a change's scope to its credential."""

    def __init__(self, dsns: Callable[[], Mapping[str, str]], *, timeout_s: float = 10.0) -> None:
        self._dsns = dsns
        self._timeout_s = timeout_s

    def _dsn(self, change: RecordChange) -> str:
        problems = change.problems()
        if problems:
            raise ExternalServiceError(f"refused: {problems[0]}")  # noqa: TRY003
        dsn = self._dsns().get(change.scope)
        if dsn is None:
            raise ExternalServiceError(  # noqa: TRY003
                f"no write credential is bound for {change.scope} "
                "(supportagent control bind-record)"
            )
        return dsn

    def read(self, change: RecordChange) -> str | None:
        import psycopg  # noqa: PLC0415
        from psycopg import sql as q  # noqa: PLC0415

        sql = q.SQL("SELECT {c}::text FROM {t} WHERE {k}::text = %s").format(
            c=_ident(change.column), t=_ident(change.table), k=_ident(change.key)
        )
        try:
            with _connect(self._dsn(change), self._timeout_s, read_only=True) as conn:
                rows = conn.execute(sql, (change.row_id,)).fetchall()
        except psycopg.OperationalError as exc:
            raise ExternalServiceError(  # noqa: TRY003
                f"{change.database}: {type(exc).__name__}", retryable=True
            ) from None
        except psycopg.Error as exc:
            raise ExternalServiceError(f"{change.database}: {type(exc).__name__}") from None  # noqa: TRY003
        if len(rows) != 1:
            return None
        value = rows[0][0]
        return None if value is None else str(value)

    def update(self, change: RecordChange, before: str) -> int:
        import psycopg  # noqa: PLC0415
        from psycopg import sql as q  # noqa: PLC0415
        from psycopg.types.string import StrDumperUnknown  # noqa: PLC0415

        sql = q.SQL(
            "UPDATE {t} SET {c} = %s WHERE {k}::text = %s AND {c}::text IS NOT DISTINCT FROM %s"
        ).format(c=_ident(change.column), t=_ident(change.table), k=_ident(change.key))
        try:
            with _connect(self._dsn(change), self._timeout_s, read_only=False) as conn:
                # The value goes as an untyped literal: Postgres casts it to the column's type.
                conn.adapters.register_dumper(str, StrDumperUnknown)
                changed = conn.execute(sql, (change.value, change.row_id, before)).rowcount
                if changed != 1:
                    conn.rollback()
                    return 0 if changed == 0 else changed
                conn.commit()
                return 1
        except psycopg.OperationalError as exc:
            raise ExternalServiceError(  # noqa: TRY003
                f"{change.database}: {type(exc).__name__}", retryable=True
            ) from None
        except psycopg.Error as exc:
            raise ExternalServiceError(f"{change.database}: {type(exc).__name__}: {exc}") from None  # noqa: TRY003


class PostgresScopeVerifier:
    """``verifier: postgres_scope``. ``target`` is ``<table>|<column>|<key>``."""

    name = "postgres_scope"

    def verify(
        self,
        credential: str,
        target: str,
        *,
        can: Sequence[str],
        cannot: Sequence[str],
        timeout_s: float,
    ) -> list[ProbeResult]:
        import psycopg  # noqa: PLC0415

        table, column, key = [*target.split("|"), "", "", ""][:3]
        qualified = table if "." in table else f"public.{table}"
        params = {"table": qualified, "qualified": qualified, "column": column, "key": key}
        checks: dict[str, tuple[str, bool]] = {
            # (query returning a boolean or a count, what an "allowed" answer is)
            "read the row": (
                "SELECT has_column_privilege(%(table)s, %(column)s, 'SELECT') "
                "AND has_column_privilege(%(table)s, %(key)s, 'SELECT')",
                True,
            ),
            "update the column": (
                "SELECT has_column_privilege(%(table)s, %(column)s, 'UPDATE')",
                True,
            ),
            "insert into the table": ("SELECT has_table_privilege(%(table)s, 'INSERT')", True),
            "delete from the table": ("SELECT has_table_privilege(%(table)s, 'DELETE')", True),
            "update another column": (f"SELECT ({_OTHER_COLUMNS}) > 0", True),
            "write another table": (f"SELECT ({_OTHER_TABLES}) > 0", True),
            "change the schema": (_SCHEMA, True),
        }
        try:
            conn = _connect(credential, timeout_s, read_only=True)
        except psycopg.Error as exc:
            why = f"no connection: {type(exc).__name__}"
            return [ProbeResult("can", p, "error", why) for p in can] + [
                ProbeResult("cannot", p, "error", why) for p in cannot
            ]
        results: list[ProbeResult] = []
        with conn:
            for kind, probes in (("can", can), ("cannot", cannot)):
                for probe in probes:
                    found = checks.get(probe)
                    if found is None:
                        results.append(ProbeResult(kind, probe, "error", "an unknown probe"))  # type: ignore[arg-type]
                        continue
                    try:
                        value = bool(conn.execute(found[0], params).fetchone()[0])
                    except psycopg.Error as exc:
                        conn.rollback()
                        results.append(ProbeResult(kind, probe, "error", type(exc).__name__))  # type: ignore[arg-type]
                        continue
                    outcome: ProbeOutcome = "allowed" if value else "refused"
                    results.append(ProbeResult(kind, probe, outcome, f"it may: {value}"))  # type: ignore[arg-type]
        return results


__all__ = ["CAN", "CANNOT", "PostgresScopeVerifier", "PsycopgRecordControl"]
