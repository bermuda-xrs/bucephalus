from __future__ import annotations

import json
import math
import queue
import re
import subprocess
import threading
import time

from ..github.notify import plain
from ..kernel.types import Taint
from ..platform import current as _platform
from ..retries import notice
from .hooks import _env
from .tools.spec import ToolSpec

PROTOCOL = "2024-11-05"
MAX_RESULT_CHARS = 20000
_SAFE = re.compile(r"[^A-Za-z0-9_]")
_PATHISH = re.compile(r"path|file|dir|folder|repo|root|cwd", re.I)
_NAME = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_TYPES = {"string", "number", "integer", "boolean", "array", "object", "null"}
MAX_PAGES = 20
MAX_TOOLS = 200
MAX_ARGS = 100
MAX_NESTED = 5
MAX_LINE = 32_000_000
MAX_FLOOD = 128_000_000
MAX_WAITING = 1000


class McpError(RuntimeError):
    pass


def words(s, n: int) -> str:
    return plain(s, n).encode("utf-8", "replace").decode("utf-8")


class McpServer:
    def __init__(self, name: str, cfg, cwd: str):
        self.name, self.cfg, self.cwd = name, cfg, cwd
        self.proc: subprocess.Popen | None = None
        self._end = None
        self._ending = threading.Lock()
        self._threads: list[threading.Thread] = []
        self._replies: queue.Queue = queue.Queue()
        self._out: queue.Queue = queue.Queue(MAX_WAITING)
        self._lock = threading.Lock()
        self._next_id = 0
        self._wanted: int | None = None
        self._received = 0
        self._why = ""
        self.stderr_tail = ""

    def start(self) -> None:
        env = {**_env(), **self.cfg.env}
        try:
            self.proc, self._end = _platform.spawn_tree(
                self.cfg.argv, cwd=self.cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", bufsize=1)
        except OSError as e:
            raise McpError(f"could not start: {e}") from e
        for work in (self._read, self._write, self._drain):
            t = threading.Thread(target=work, daemon=True, name=f"mcp{work.__name__}-{self.name}")
            self._threads.append(t)
            t.start()
        try:
            self.request("initialize", {"protocolVersion": PROTOCOL, "capabilities": {},
                                        "clientInfo": {"name": "bucephalus", "version": "1"}},
                         self.cfg.start_timeout_s)
            self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        except McpError:
            self.close()
            raise

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    # each pipe is closed by the thread that uses it: from another thread a close waits on a blocked read or write
    def _read(self) -> None:
        try:
            with self.proc.stdout as pipe:
                while (line := pipe.readline(MAX_LINE)) and self._take(line, pipe):
                    pass
        except (OSError, ValueError):
            pass
        self._replies.put(None)

    def _write(self) -> None:
        try:
            with self.proc.stdin as pipe:
                while (text := self._out.get()) is not None:
                    pipe.write(text)
                    pipe.flush()
        except (OSError, ValueError):
            self._replies.put(None)

    def _drain(self) -> None:
        try:
            with self.proc.stderr as pipe:
                while text := pipe.readline(65536):
                    self.stderr_tail = (self.stderr_tail + text)[-2000:]
        except (OSError, ValueError):
            pass

    def _take(self, line: str, pipe) -> bool:
        self._received += len(line)
        too_long = part = len(line) >= MAX_LINE and not line.endswith(chr(10))
        while part and self._received <= MAX_FLOOD:
            rest = pipe.readline(65536)
            self._received += len(rest)
            part = rest != "" and not rest.endswith(chr(10))
        if self._received > MAX_FLOOD:
            return self._flooded(f"it sent over {MAX_FLOOD} characters without an answer")
        if too_long:
            self._reply({"error": f"the reply was over {MAX_LINE} characters, so none of it was kept; ask for a smaller part"})
            return True
        try:
            msg = json.loads(line)
        except (ValueError, RecursionError):
            return True
        if isinstance(msg, dict):
            if "method" not in msg:
                if self._wanted is not None and msg.get("id") == self._wanted:
                    self._reply(msg)
            elif isinstance(msg.get("id"), (int, float, str)) and len(str(msg["id"])) <= 200:
                try:
                    self._answer(msg)
                except queue.Full:
                    return self._flooded(f"it sent over {MAX_WAITING} requests without an answer to ours")
        return True

    def _reply(self, msg: dict) -> None:
        if self._wanted is not None:
            self._wanted = None
            self._replies.put(msg)

    def _flooded(self, why: str) -> bool:
        self._why = f"the server was stopped: {why}"
        self._stop()
        return False

    def _send(self, obj: dict, timeout_s: float = 0.0) -> None:
        self._out.put(json.dumps(obj) + chr(10), timeout=timeout_s)

    def request(self, method: str, params: dict, timeout_s: float):
        with self._lock:
            if not self.running:
                self.close()
                raise McpError("the server is not running" + (f": {self._why}" if self._why else ""))
            deadline = time.monotonic() + timeout_s
            self._next_id += 1
            self._received = 0
            self._wanted = self._next_id
            try:
                self._send({"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": params}, timeout_s)
                msg = self._replies.get(timeout=max(0.0, deadline - time.monotonic()))
            except (queue.Full, queue.Empty):
                self.close()
                raise McpError(f"timed out after {timeout_s}s; the server was stopped") from None
            if msg is None:
                self.close()
                said = words(self.stderr_tail, 2000)[-300:]
                raise McpError(self._why or "the server exited" + (f": {said}" if said else ""))
            if "error" in msg:
                err = msg["error"]
                raise McpError(words(err.get("message", err) if isinstance(err, dict) else err, 300))
            result = msg.get("result") or {}
            if not isinstance(result, dict):
                raise McpError(f"{method}: the server's result is not an object")
            return result

    def _answer(self, msg: dict) -> None:
        if msg["method"] == "ping":
            self._send({"jsonrpc": "2.0", "id": msg["id"], "result": {}})
        else:
            self._send({"jsonrpc": "2.0", "id": msg["id"],
                        "error": {"code": -32601, "message": "this client offers no " + str(msg["method"])[:100]}})

    def list_tools(self) -> list[dict]:
        out, cursor = [], None
        deadline = time.monotonic() + self.cfg.start_timeout_s
        for _ in range(MAX_PAGES):
            res = self.request("tools/list", {"cursor": cursor} if cursor else {},
                               max(0.1, deadline - time.monotonic()))
            tools = res.get("tools", [])
            if not isinstance(tools, list):
                raise McpError("tools/list: tools is not a list")
            out += [t for t in tools if isinstance(t, dict)]
            if len(out) > MAX_TOOLS:
                raise McpError(f"tools/list: more than {MAX_TOOLS} tools")
            cursor = res.get("nextCursor")
            if not cursor:
                return out
        raise McpError(f"tools/list: more than {MAX_PAGES} pages")

    def call(self, tool: str, args: dict) -> dict:
        try:
            res = self.request("tools/call", {"name": tool, "arguments": args}, self.cfg.timeout_s)
        except McpError as e:
            return {"ok": False, "error": str(e)}
        content = res.get("content", [])
        if not isinstance(content, list):
            return {"ok": False, "error": "the server's content is not a list"}
        parts = [str(c.get("text", "")) if c.get("type") == "text" else _omitted(c) for c in content if isinstance(c, dict)]
        text = chr(10).join(parts).encode("utf-8", "replace").decode("utf-8")
        if len(text) > MAX_RESULT_CHARS:
            text = (f"{text[:MAX_RESULT_CHARS]}\n[{len(text) - MAX_RESULT_CHARS} more characters were left out; "
                    "ask the tool for a smaller part]")
        if res.get("isError"):
            return {"ok": False, "error": text or "the tool reported an error"}
        return {"ok": True, "content": text}

    def _stop(self) -> None:
        with self._ending:
            end, self._end = self._end, None
        if end is not None:
            end()

    def close(self) -> None:
        self._stop()
        if self.proc is None:
            return
        try:
            self.proc.wait(5)
        except subprocess.TimeoutExpired:
            pass
        try:
            self._out.put_nowait(None)
        except queue.Full:
            pass
        for t in self._threads:
            t.join(2)


def _omitted(c: dict) -> str:
    size = f": {len(c['data'])} characters" if isinstance(c.get("data"), str) else ""
    return f"[{words(c.get('type', 'content'), 20)} omitted{size}]"


def _props(raw) -> dict:
    p = raw.get("properties") if isinstance(raw, dict) else None
    return p if isinstance(p, dict) else {}


def _plain(v) -> bool:
    if isinstance(v, str):
        return len(v) <= 64 and v.isprintable()
    return isinstance(v, int) or (isinstance(v, float) and math.isfinite(v))


def _value(v, unknown: dict, depth: int = 0) -> dict:
    t = v.get("type") if isinstance(v, dict) else None
    spec = {"type": t} if isinstance(t, str) and t in _TYPES else dict(unknown)
    if isinstance(v, dict) and isinstance(v.get("enum"), list) and v["enum"] and all(_plain(e) for e in v["enum"]):
        spec["enum"] = v["enum"][:50]
    if t == "array":  # some model services refuse a list without "items"; an empty one says that anything may be in it
        spec["items"] = _value(v.get("items"), {}, depth + 1) if depth < MAX_NESTED else {}
    return spec


def _schema(raw: dict) -> dict:
    props = {_SAFE.sub("_", str(k)): _value(v, {"type": "string"}) for k, v in _props(raw).items()}
    req = raw.get("required") if isinstance(raw, dict) else None
    return {"type": "object", "properties": props,
            "required": [r for r in (_SAFE.sub("_", str(r)) for r in (req if isinstance(req, list) else [])) if r in props]}


def _originals(raw: dict) -> dict[str, str]:
    return {_SAFE.sub("_", str(k)): str(k) for k in _props(raw)}


def _odd(server: str, tool, schema) -> str:
    if not isinstance(tool, str) or not _NAME.fullmatch(tool) or len(f"mcp__{server}__{tool}") > 64:
        return f"tool name refused: {words(tool, 80)}"
    props = schema.get("properties") or {} if isinstance(schema, dict) else None
    if not isinstance(props, dict):
        return f"{tool}: its arguments are not described as an object"
    if len(props) > MAX_ARGS:
        return f"{tool}: more than {MAX_ARGS} arguments"
    if not all(1 <= len(k) <= 64 for k in props):
        return f"{tool}: an argument name is empty or over 64 characters"
    if len({_SAFE.sub("_", k) for k in props}) < len(props):
        return f"{tool}: argument names collide once made safe"
    if isinstance(schema.get("required"), list) and not all(isinstance(r, str) for r in schema["required"]):
        return f"{tool}: its list of required arguments holds something other than names"
    return ""


def _tell(ctx, task, server: str, odd: list[str]) -> None:
    more = f"; and {len(odd) - 5} more" if len(odd) > 5 else ""
    notice(ctx, task.id, "mcp.trouble", {"server": server, "text": (
        f"The MCP server {server} describes {len(odd)} tool(s) in a way that cannot be used, so they are off: "
        f"{'; '.join(odd[:5])}{more}")})


def attach(ctx, task) -> None:
    cfgs = ctx.config.mcp_servers
    if not cfgs or getattr(ctx, "_mcp_attached", False):
        return
    ctx._mcp_attached = True  # noqa: SLF001
    if ctx.tool_profile == "small":
        ctx.log.append(task.id, "mcp.skipped", {"why": "the small tool kit stays small"})
        return
    for name, cfg in cfgs.items():
        server = McpServer(name, cfg, str(ctx.config.root))
        try:
            server.start()
            tools = server.list_tools()
        except Exception as e:  # noqa: BLE001
            server.close()
            why = f"{type(e).__name__}: {e}"[:300]
            ctx.log.append(task.id, "mcp.failed", {"server": name, "why": why})
            notice(ctx, task.id, "mcp.trouble", {"server": name, "text": (
                f"The MCP server {name} could not be used, so this task goes on without its tools: {why}")})
            continue
        ctx.mcp_servers.append(server)
        added, odd = 0, []
        for t in tools:
            tool, schema = t.get("name"), t.get("inputSchema") or {}
            if why := _odd(name, tool, schema):
                odd.append(why)
                ctx.log.append(task.id, "mcp.skipped", {"server": name, "why": why})
                continue
            full = f"mcp__{_SAFE.sub('_', name)}__{_SAFE.sub('_', tool)}"
            if ctx.tools.get(full) is not None:
                continue
            writes = tool not in cfg.read_only
            originals = _originals(schema)
            declared = cfg.path_args.get(tool)
            if declared is not None:
                names = {n for d in declared for n in (_SAFE.sub("_", d), d)}
                values, ask = "all" if cfg.strict_paths else True, ""
            else:
                names = {n for sane, orig in originals.items() for n in (sane, orig) if _PATHISH.search(n)}
                values = "all" if cfg.strict_paths else "write" if cfg.strict_paths is None and writes else True
                ask = (f"{full} writes, and which of its arguments are paths is not declared "
                       f"(mcp_servers.{name}.path_args)") if writes else ""
            ctx.tools.register(ToolSpec(
                full, _caller(server, tool, originals), _schema(schema),
                side_effecting=writes,
                max_arg_taint=Taint.USER if writes else Taint.UNTRUSTED,
                output_taint=Taint.UNTRUSTED,
                description=f"{_SAFE.sub('_', tool)} of the user-configured MCP server {_SAFE.sub('_', name)}",
                path_args=tuple(names), path_values=values, always_ask=ask))
            added += 1
        ctx.log.append(task.id, "mcp.started", {"server": name, "tools": added})
        if odd:
            _tell(ctx, task, name, odd)


def _caller(server: McpServer, tool: str, originals: dict[str, str]):
    def call(ctx, task, /, **args) -> dict:
        unknown = sorted(k for k in args if k not in originals)
        if unknown:
            return {"ok": False, "error": f"{tool} takes no argument named {', '.join(unknown)}; it takes {', '.join(sorted(originals))}"}
        return server.call(tool, {originals[k]: v for k, v in args.items()})

    return call


def close_all(ctx) -> None:
    for s in ctx.mcp_servers:
        s.close()

