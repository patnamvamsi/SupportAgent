"""A minimal MCP server over stdio for the BL-049 tests (no SDK, standard library only).

Tools: ``echo`` (returns its arguments), ``env`` (the environment variable names it
sees), ``sleep`` (never answers), ``die`` (exits), ``noisy`` (stray output first).
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

TOOLS = ["echo", "env", "sleep", "die", "noisy"]


def reply(request_id: object, result: object) -> None:
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": request_id, "result": result}) + "\n")
    sys.stdout.flush()


def text(payload: object) -> dict[str, object]:
    return {"content": [{"type": "text", "text": json.dumps(payload)}]}


for line in sys.stdin:
    message = json.loads(line)
    method, request_id = message.get("method"), message.get("id")
    if request_id is None:
        continue  # a notification
    if method == "initialize":
        reply(request_id, {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}})
    elif method == "tools/list":
        listed = [
            {"name": n, "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": True}}
            for n in TOOLS
        ]
        reply(request_id, {"tools": listed})
    elif method == "tools/call":
        name, args = message["params"]["name"], message["params"].get("arguments", {})
        if name == "echo":
            reply(request_id, text({"args": args, "pid": os.getpid()}))
        elif name == "env":
            # The process under test reports what it was given: reading it is the point.
            names = sorted(os.environ)  # noqa: TID251
            reply(request_id, text({"names": names, "cwd": str(Path.cwd())}))
        elif name == "sleep":
            continue
        elif name == "die":
            sys.exit(3)
        elif name == "noisy":
            sys.stdout.write("starting up...\n")
            sys.stdout.write(
                json.dumps({"jsonrpc": "2.0", "method": "notifications/progress"}) + "\n"
            )
            reply(request_id, text({"ok": True}))
