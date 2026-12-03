"""MCP over stdio (BL-049): a registered server run as a restricted subprocess.

Many MCP servers speak only stdio. The client runs one subprocess per server
and speaks newline-delimited JSON-RPC 2.0 over its stdin and stdout. The
registration contract is the HTTP client's (``mcp.McpClient``): declared tools
only, read-only registrations, the review gate (ADR-0029), size-capped
replies that a profile parses into the capability's shape.

The subprocess is held to what it needs (ARCH §20, the secrets row):

- ``command`` is an argument list, never a shell;
- its environment is ``PATH``, ``LANG`` and a private ``HOME``, plus only the
  variables the registration names (``pass_env``), which the config loader
  resolved from the instance's own;
- it starts in a private temporary directory, in its own session, with every
  other file descriptor closed and its stderr discarded;
- it gets resource limits: address space (``memory_mb``), open files and no
  core dumps.

A request waits ``timeout_s`` for its reply; a process that died is started
again once, then the call fails.
"""

from __future__ import annotations

import atexit
import json
import os
import queue
import subprocess  # nosec B404 — fixed argv from reviewed config, never a shell
import tempfile
import threading
import weakref
from collections.abc import Mapping, Sequence
from typing import IO, Any

from supportagent.adapters.tools.mcp import PROTOCOL_VERSION, McpClient
from supportagent.domain.errors import ToolError

_MAX_LINE_BYTES = 1_000_000
_CLIENT_INFO = {"name": "supportagent", "version": "0.1"}
_OPEN_FILES = 256
#: Every client with a process, so none outlives the instance (each runs in its own
#: session, so the parent's exit alone wouldn't reach it).
_LIVE: weakref.WeakSet[McpStdioClient] = weakref.WeakSet()


@atexit.register
def _stop_all() -> None:
    for client in list(_LIVE):
        client.close()


def _limits(memory_mb: int) -> None:
    """In the child, before exec: address space, open files, no core dumps (POSIX)."""
    import resource  # noqa: PLC0415 — POSIX only, imported in the child

    memory = memory_mb * 1024 * 1024
    for limit, value in (
        (resource.RLIMIT_AS, memory),
        (resource.RLIMIT_NOFILE, _OPEN_FILES),
        (resource.RLIMIT_CORE, 0),
    ):
        try:
            resource.setrlimit(limit, (value, value))
        except (ValueError, OSError):  # a platform without it (macOS's RLIMIT_AS): the rest hold
            continue


class McpStdioClient(McpClient):
    """One MCP server as a subprocess. Thread-safe; started lazily, restarted once."""

    def __init__(
        self,
        *,
        server: str,
        command: Sequence[str],
        declared: frozenset[str],
        env: Mapping[str, str] | None = None,
        memory_mb: int = 512,
    ) -> None:
        if not command:
            raise ToolError(f"mcp {server}: an empty command")  # noqa: TRY003
        super().__init__(server=server, declared=declared)
        self._command = list(command)
        self._env = dict(env or {})
        self._memory_mb = memory_mb
        self._proc: subprocess.Popen[bytes] | None = None
        self._lines: queue.Queue[bytes | None] = queue.Queue()
        self._home: tempfile.TemporaryDirectory[str] | None = None

    def close(self) -> None:
        with self._lock:
            self._stop()

    # -- the transport ---------------------------------------------------------------

    def _call(self, method: str, params: Mapping[str, object], timeout_s: float) -> dict[str, Any]:
        with self._lock:
            for attempt in range(2):
                try:
                    if not self._ready:
                        self._start(timeout_s)
                    return self._rpc(method, params, timeout_s)
                except _ProcessGoneError:
                    self._stop()
                    if attempt:
                        raise ToolError(  # noqa: TRY003
                            f"mcp {self.server}: the server process exited", retryable=True
                        ) from None
            raise ToolError(f"mcp {self.server}: unreachable")  # noqa: TRY003 # pragma: no cover

    def _start(self, timeout_s: float) -> None:
        self._home = tempfile.TemporaryDirectory(prefix="sa-mcp-")
        env = {
            "PATH": os.defpath,
            "LANG": "C.UTF-8",
            "HOME": self._home.name,
            **self._env,
        }
        memory = self._memory_mb
        try:
            self._proc = subprocess.Popen(  # noqa: S603 # nosec B603 — argv list, no shell
                self._command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=env,
                cwd=self._home.name,
                close_fds=True,
                start_new_session=True,
                preexec_fn=lambda: _limits(memory),  # noqa: PLW1509 — set before exec, no threads
            )
        except OSError as exc:
            raise ToolError(  # noqa: TRY003
                f"mcp {self.server}: can't start {self._command[0]!r}: {type(exc).__name__}"
            ) from None
        _LIVE.add(self)
        self._lines = queue.Queue()
        stdout = self._proc.stdout
        if stdout is not None:
            threading.Thread(target=_pump, args=(stdout, self._lines), daemon=True).start()
        params = {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": _CLIENT_INFO,
        }
        self._rpc("initialize", params, timeout_s)
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self._ready = True

    def _stop(self) -> None:
        proc, self._proc, self._ready = self._proc, None, False
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        if self._home is not None:
            self._home.cleanup()
            self._home = None

    def _rpc(self, method: str, params: Mapping[str, object], timeout_s: float) -> dict[str, Any]:
        self._next_id += 1
        request_id = self._next_id
        self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": dict(params)})
        while True:
            try:
                line = self._lines.get(timeout=timeout_s)
            except queue.Empty:
                raise ToolError(  # noqa: TRY003
                    f"mcp {self.server}: no reply to {method} in {timeout_s:g} s", retryable=True
                ) from None
            if line is None:
                raise _ProcessGoneError
            if len(line) > _MAX_LINE_BYTES:
                raise ToolError(f"mcp {self.server}: reply over {_MAX_LINE_BYTES} bytes")  # noqa: TRY003
            try:
                message = json.loads(line)
            except ValueError:
                continue  # a server's stray output: not JSON-RPC, not ours
            if not isinstance(message, dict) or message.get("id") != request_id:
                continue  # a notification, or a reply to another request
            error = message.get("error")
            if isinstance(error, dict):
                raise ToolError(  # noqa: TRY003
                    f"mcp {self.server}: {method} failed: {str(error.get('message', error))[:200]}"
                )
            result = message.get("result")
            if not isinstance(result, dict):
                raise ToolError(f"mcp {self.server}: {method} returned no result")  # noqa: TRY003
            return result

    def _send(self, message: Mapping[str, object]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            raise _ProcessGoneError
        try:
            proc.stdin.write(json.dumps(message, separators=(",", ":")).encode() + b"\n")
            proc.stdin.flush()
        except (BrokenPipeError, OSError):
            raise _ProcessGoneError from None


class _ProcessGoneError(Exception):
    """The server process exited or closed its pipes."""


def _pump(stream: IO[bytes], into: queue.Queue[bytes | None]) -> None:
    """The child's stdout, one line at a time; ``None`` when it closes."""
    for line in iter(lambda: stream.readline(_MAX_LINE_BYTES + 1), b""):
        if line.strip():
            into.put(line)
    into.put(None)


__all__ = ["McpStdioClient"]
