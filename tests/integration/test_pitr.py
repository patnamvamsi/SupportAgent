"""WP-208 (ARCH §8.1): a point-in-time restore of the SQLite system of record, tested.

Litestream replicates a SupportAgent database (migrated to head) to a file
replica while rows are written; then a corruption is injected. Restoring to a
moment before it gives back the good rows and none of the damage, and the
restored file passes SQLite's integrity check at the schema head. The restore
runbook's commands are checked against the pinned Litestream's own flags.

Needs the ``litestream`` binary (CI installs a pinned, checksummed release). It
is skipped without one, unless ``--require-litestream`` (CI), where its absence
fails.

Canonical test IDs from 12-wp §WP-208: ``test_pitr_restore_before_corruption``,
``test_restore_runbook_commands_valid``.
"""

from __future__ import annotations

import re
import shutil
import signal
import sqlite3
import subprocess
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from supportagent.bootstrap import run_migrations

pytestmark = pytest.mark.pitr

REPO = Path(__file__).resolve().parents[2]
RUNBOOK = REPO / "docs" / "ops" / "restore.md"
CONFIG = REPO / "docker" / "litestream.yml"


@pytest.fixture
def litestream(request: pytest.FixtureRequest) -> str:
    found = shutil.which("litestream")
    if found is None:
        if request.config.getoption("--require-litestream"):
            pytest.fail("litestream isn't installed, and this run requires it")
        pytest.skip("litestream isn't installed")
    return found


def _wait_for(check: Callable[[], bool], *, timeout_s: float = 20.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.2)
    pytest.fail("timed out waiting for litestream")


@pytest.fixture
def replicating(litestream: str, tmp_path: Path) -> Iterator[tuple[Path, Path]]:
    db, replica = tmp_path / "sa.db", tmp_path / "replica"
    run_migrations(f"sqlite:///{db}")
    with sqlite3.connect(db) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
    config = tmp_path / "litestream.yml"
    config.write_text(
        f"dbs:\n  - path: {db}\n    monitor-interval: 100ms\n    replicas:\n"
        f"      - type: file\n        path: {replica}\n        sync-interval: 100ms\n"
    )
    proc = subprocess.Popen(  # noqa: S603 — the pinned binary, our own config
        [litestream, "replicate", "-config", str(config)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        _wait_for((replica / "generations").is_dir)
        yield db, config
    finally:
        proc.send_signal(signal.SIGINT)  # a clean stop syncs what's left
        proc.wait(timeout=20)


def _users(db: Path) -> set[str]:
    with sqlite3.connect(db) as conn:
        return {str(r[0]) for r in conn.execute("SELECT id FROM users")}


def _write(db: Path, sql: str) -> None:
    with sqlite3.connect(db) as conn:
        conn.execute(sql)


def test_pitr_restore_before_corruption(
    litestream: str, replicating: tuple[Path, Path], tmp_path: Path
) -> None:
    db, config = replicating
    for uid in ("user_ada", "user_bob"):
        _write(db, f"INSERT INTO users (id, tenant_id, email, name, created_ts) "  # noqa: S608
                   f"VALUES ('{uid}', 'acme', '{uid}@acme.test', '{uid}', 1)")  # fmt: skip
    time.sleep(2.0)  # replicated
    # Litestream stamps WAL frames with the wall clock: the restore point must be one.
    before = datetime.now(UTC)  # noqa: TID251
    time.sleep(1.5)
    # The corruption: a bad change wipes the people and leaves an intruder.
    _write(db, "DELETE FROM users")
    _write(db, "INSERT INTO users (id, tenant_id, email, name, created_ts) "
               "VALUES ('intruder', 'acme', 'x@x.test', 'x', 1)")  # fmt: skip
    time.sleep(2.0)

    restored = tmp_path / "restored.db"
    stamp = before.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    done = subprocess.run(  # noqa: S603
        [litestream, "restore", "-config", str(config), "-timestamp", stamp,
         "-o", str(restored), str(db)],
        capture_output=True, text=True, timeout=60, check=False,
    )  # fmt: skip
    assert done.returncode == 0, done.stderr
    assert _users(restored) == {"user_ada", "user_bob"}, "the state before the corruption"
    with sqlite3.connect(restored) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        head = conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == head
    latest = tmp_path / "latest.db"
    subprocess.run(  # noqa: S603
        [litestream, "restore", "-config", str(config), "-o", str(latest), str(db)],
        capture_output=True, timeout=60, check=True,
    )  # fmt: skip
    assert _users(latest) == {"intruder"}, "without a timestamp, the damage comes back too"


def test_restore_runbook_commands_valid(litestream: str) -> None:
    """Every ``litestream`` command in the runbook uses flags the pinned binary has."""
    text = RUNBOOK.read_text()
    commands = [
        line.strip() for line in text.splitlines() if line.strip().startswith("litestream ")
    ]
    assert len(commands) >= 2, "the runbook restores the latest state and a point in time"
    for command in commands:
        sub = command.split()[1]
        usage = subprocess.run(  # noqa: S603
            [litestream, sub, "-h"], capture_output=True, text=True, timeout=30, check=False
        )
        flags = set(re.findall(r"^\s+(-[a-z-]+)", usage.stdout + usage.stderr, re.MULTILINE))
        used = set(re.findall(r"\s(-[a-z-]+)", command))
        assert used <= flags, f"{command!r}: {sorted(used - flags)} aren't {sub} flags"
    # The runbook's config file parses, with the replica settings from the environment.
    env = {"LITESTREAM_BUCKET": "b", "LITESTREAM_ENDPOINT": "http://127.0.0.1:1",
           "LITESTREAM_REGION": "r"}  # fmt: skip
    listed = subprocess.run(  # noqa: S603
        [litestream, "databases", "-config", str(CONFIG)],
        capture_output=True, text=True, timeout=30, check=False, env=env,
    )  # fmt: skip
    assert listed.returncode == 0 and "/data/sa.db" in listed.stdout, listed.stderr
