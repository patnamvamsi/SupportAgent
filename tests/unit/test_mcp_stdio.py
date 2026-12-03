"""BL-049: MCP servers over stdio, as restricted subprocesses.

The server is ``tests/data/mcp/stdio_server.py`` (standard library only), run
with this interpreter.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from supportagent.adapters.tools.mcp import verify_server
from supportagent.adapters.tools.mcp_stdio import McpStdioClient
from supportagent.config.schema import McpServer
from supportagent.domain.errors import ToolError
from supportagent.domain.tiers import TrustClass

pytestmark = pytest.mark.unit

SERVER = Path(__file__).resolve().parents[1] / "data" / "mcp" / "stdio_server.py"
ALL = frozenset({"echo", "env", "sleep", "die", "noisy"})


@pytest.fixture
def client() -> Iterator[McpStdioClient]:
    found = McpStdioClient(
        server="local",
        command=[sys.executable, "-I", str(SERVER)],
        declared=ALL,
        env={"LOCAL_TOKEN": "t-fake"},
    )
    yield found
    found.close()


def _data(reply: Any) -> Any:
    return json.loads(reply.text)


def test_lists_and_calls_over_stdio(client: McpStdioClient) -> None:
    assert {t.name for t in client.list_tools(timeout_s=10)} == ALL
    assert _data(client.call_tool("echo", {"q": "up"}, timeout_s=10))["args"] == {"q": "up"}
    assert verify_server(client, TrustClass.READ, timeout_s=10) == []
    noisy = client.call_tool("noisy", {}, timeout_s=10)
    assert _data(noisy) == {"ok": True}, "stray output and notifications are skipped"


def test_undeclared_tools_are_refused_before_the_process_hears_of_them() -> None:
    narrow = McpStdioClient(
        server="local", command=[sys.executable, "-I", str(SERVER)], declared=frozenset({"echo"})
    )
    try:
        with pytest.raises(ToolError, match="not declared"):
            narrow.call_tool("env", {}, timeout_s=10)
    finally:
        narrow.close()


def test_the_subprocess_sees_only_what_it_is_given(client: McpStdioClient) -> None:
    seen = _data(client.call_tool("env", {}, timeout_s=10))
    allowed = {"PATH", "LANG", "HOME", "LOCAL_TOKEN"}
    extra = set(seen["names"]) - allowed - {"LC_CTYPE", "__CF_USER_TEXT_ENCODING", "PWD"}
    assert not extra, f"the instance's environment leaked: {sorted(extra)}"
    assert "LOCAL_TOKEN" in seen["names"]
    assert "sa-mcp-" in seen["cwd"], "a private working directory"


def test_a_dead_server_is_started_again_once(client: McpStdioClient) -> None:
    first = _data(client.call_tool("echo", {}, timeout_s=10))["pid"]
    with pytest.raises(ToolError):
        client.call_tool("die", {}, timeout_s=10)
    second = _data(client.call_tool("echo", {}, timeout_s=10))["pid"]
    assert second != first, "a new process answered"


def test_a_silent_server_times_out(client: McpStdioClient) -> None:
    with pytest.raises(ToolError, match="no reply") as err:
        client.call_tool("sleep", {}, timeout_s=0.5)
    assert err.value.retryable


def test_a_missing_command_fails_cleanly() -> None:
    gone = McpStdioClient(
        server="local", command=["/nonexistent/mcp-server"], declared=frozenset({"echo"})
    )
    with pytest.raises(ToolError, match="can't start"):
        gone.call_tool("echo", {}, timeout_s=5)


def test_config_takes_a_url_or_a_command() -> None:
    stdio = McpServer.model_validate(
        {"command": ["mcp-grafana"], "pass_env": ["GRAFANA_TOKEN"], "tools": ["x"]}
    )
    assert stdio.url is None and stdio.command == ["mcp-grafana"]
    for bad in (
        {"tools": ["x"]},
        {"url": "http://m:8000/mcp", "command": ["x"], "tools": ["x"]},
        {"url": "http://m:8000/mcp", "pass_env": ["A"], "tools": ["x"]},
    ):
        with pytest.raises(ValueError, match=r"exactly one|pass_env"):
            McpServer.model_validate(bad)


def test_the_loader_passes_only_named_variables() -> None:
    from supportagent.bootstrap import binding_identities  # noqa: PLC0415
    from supportagent.config.loader import _resolve_secrets  # noqa: PLC0415
    from supportagent.domain.errors import ConfigError  # noqa: PLC0415
    from tests.unit.test_mcp_binding import _config  # noqa: PLC0415

    raw = {
        "tools": {
            "mcp_servers": {
                "local": {"command": ["mcp-x"], "pass_env": ["A_TOKEN"], "tools": ["echo"]}
            }
        }
    }
    resolved = _resolve_secrets(raw, {"A_TOKEN": "a-fake", "OTHER": "b"})
    assert resolved["tools"]["mcp_servers"]["local"]["env"] == {"A_TOKEN": "a-fake"}
    with pytest.raises(ConfigError, match="A_TOKEN"):
        _resolve_secrets(raw, {})

    config = _config(
        {
            "mcp_servers": {"local": {"command": [sys.executable, str(SERVER)], "tools": ["echo"]}},
            "bindings": {"metrics.query": {"mcp": "local", "tool": "echo"}},
        }
    )
    identity = binding_identities(config)["metrics.query"]
    assert str(identity["server_url"]).startswith("stdio:"), "the command is part of the review"
