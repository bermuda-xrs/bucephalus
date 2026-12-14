from __future__ import annotations

import json
import sys

REFUSAL = "refused: Bucephalus runs its tools itself"


def reply(msg: dict, tools: list[dict]) -> dict | None:
    if "id" not in msg:
        return None
    method, out = msg.get("method"), {"jsonrpc": "2.0", "id": msg["id"]}
    if method == "initialize":
        out["result"] = {"protocolVersion": (msg.get("params") or {}).get("protocolVersion", "2025-06-18"),
                         "capabilities": {"tools": {}}, "serverInfo": {"name": "bucephalus", "version": "1"}}
    elif method == "tools/list":
        out["result"] = {"tools": [{"name": t["name"], "description": t.get("description", ""),
                                    "inputSchema": t.get("input_schema") or {"type": "object"}} for t in tools]}
    elif method == "tools/call":
        out["result"] = {"content": [{"type": "text", "text": REFUSAL}], "isError": True}
    elif method == "ping":
        out["result"] = {}
    else:
        out["error"] = {"code": -32601, "message": f"unknown method {method}"}
    return out


def main(tools_path: str) -> None:
    with open(tools_path, encoding="utf-8") as fh:
        tools = json.load(fh)
    for line in sys.stdin:
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        out = reply(msg, tools) if isinstance(msg, dict) else None
        if out is not None:
            sys.stdout.write(json.dumps(out) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main(sys.argv[1])
