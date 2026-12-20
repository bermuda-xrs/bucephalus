from __future__ import annotations

import json
import logging
import os
import queue
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from .. import keystore
from ..config import BackendConfig
from ..frozen import interpreter_argv
from ..kernel.types import ModelResponse, TokenUsage
from . import inert_mcp
from .base import BackendBase, BackendError, Billing, NotLoggedIn, PlanLimit
from .stall import StallWatch, injected_stall, next_call_index

log = logging.getLogger(__name__)

ALWAYS = {"DISABLE_AUTOUPDATER": "1", "DISABLE_FEEDBACK_COMMAND": "1"}
QUIET = {"CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_TELEMETRY": "1", "DISABLE_ERROR_REPORTING": "1"}
MODELS = {"opus": ("opus[1m]", 1_000_000), "sonnet": ("sonnet[1m]", 1_000_000),
          "fable": ("fable[1m]", 1_000_000), "haiku": ("haiku", 1_000_000)}
TOOL_PREFIX = "mcp__bucephalus__"
HARD = {"rate_limit": PlanLimit, "billing_error": Billing, "authentication_failed": NotLoggedIn}
RETRYABLE = {"overloaded", "server_error"}
STATUS = {429: "rate_limit", 402: "billing_error", 401: "authentication_failed",
          529: "overloaded", 500: "server_error", 503: "server_error"}
RETRY_AFTER_S = 2.0
INSTALL = ("the claude program was not found: install Claude Code (https://claude.com/claude-code), "
           "sign in with `claude auth login`, or set `command:` on this backend")
LOGIN = "not signed in to Claude: run `claude auth login`, then try again"


class Overloaded(BackendError):
    def __init__(self, msg: str, streamed: bool):
        super().__init__(msg)
        self.streamed = streamed


def find_claude(cfg: BackendConfig) -> list[str]:
    cmd = cfg.claude_cli.command
    if cmd:
        return [cmd] if isinstance(cmd, str) else list(cmd)
    if os.environ.get("BUCEPHALUS_NO_CLI_FALLBACK") == "1":
        raise BackendError(INSTALL)
    usual = [Path.home() / ".local" / "bin" / "claude.exe", Path.home() / ".local" / "bin" / "claude",
             Path(os.environ.get("APPDATA", "~")) / "npm" / "claude.cmd",
             Path("/usr/local/bin/claude"), Path("/opt/homebrew/bin/claude")]
    hit = shutil.which("claude") or next((str(p) for p in usual if p.is_file()), None)
    if not hit:
        raise BackendError(INSTALL)
    return [hit]


def child_env(cfg: BackendConfig) -> dict[str, str]:
    env = keystore.scrubbed(dict(os.environ))
    gone = sorted(set(os.environ) - set(env))
    if gone:
        log.info("claude_cli: not passed to the child: %s", ", ".join(gone))
    env.update(ALWAYS)
    if not cfg.claude_cli.claude_telemetry:
        env.update(QUIET)
    if cfg.claude_cli.config_dir:
        env["CLAUDE_CONFIG_DIR"] = cfg.claude_cli.config_dir
    return env


def build_argv(exe: list[str], route: str, d: Path, effort: str) -> list[str]:
    return [*exe, "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
            "--include-partial-messages", "--max-turns", "1", "--model", route, "--effort", effort,
            "--system-prompt-file", str(d / "system.md"), "--setting-sources", "",
            "--settings", str(d / "settings.json"), "--tools", "", "--disable-slash-commands",
            "--strict-mcp-config", "--mcp-config", str(d / "mcp.json"),
            "--permission-mode", "dontAsk", "--no-session-persistence"]


def _spawn(argv: list[str], env: dict, cwd: Path):
    from ..platform import current

    return current.spawn_tree(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              env=env, cwd=str(cwd))


def _pump(stream, sink) -> None:
    for line in iter(stream.readline, b""):
        sink(line.decode("utf-8", "replace"))
    sink(None)


def remove(d: Path) -> None:
    for _ in range(50):
        shutil.rmtree(d, ignore_errors=True)
        if not d.exists():
            return
        time.sleep(0.1)


def auth_status(cfg: BackendConfig) -> dict:
    from ..platform import current

    try:
        out = subprocess.run([*find_claude(cfg), "auth", "status", "--json"], env=child_env(cfg),  # noqa: S603
                             capture_output=True, text=True, timeout=30, **current.background_popen_flags())
        d = json.loads(out.stdout)
    except (BackendError, OSError, ValueError, subprocess.SubprocessError):
        return {"logged_in": False, "plan": None}
    return {"logged_in": bool(d.get("loggedIn")), "plan": d.get("subscriptionType") or d.get("planTier")}


class ClaudeCliBackend(BackendBase):
    account = "Claude"
    login_command = "claude auth login"

    def __init__(self, name: str, cfg: BackendConfig):
        self.route, window = MODELS.get(cfg.model, (cfg.model, 200_000))
        if "context_window" not in cfg.model_fields_set:
            cfg = cfg.model_copy(update={"context_window": window})
        super().__init__(name, cfg)

    def login_status(self) -> dict:
        return auth_status(self.cfg)

    def complete(self, prefix, tail, tools=None, max_tokens=4096, temperature=0.0,
                 schema=None, on_chunk=None) -> ModelResponse:
        for attempt in (0, 1):
            try:
                return self._once(prefix, tail, tools, max_tokens, temperature, schema, on_chunk)
            except Overloaded as e:
                if attempt or e.streamed:
                    raise
                time.sleep(RETRY_AFTER_S)
        raise AssertionError("unreachable")

    def _files(self, d: Path, prefix, tools, max_tokens, temperature, schema) -> None:
        extra: dict = {"max_tokens": max(max_tokens, self.cfg.max_output_tokens)}
        if self.cfg.accepts_temperature:
            extra["temperature"] = temperature
        if schema:
            extra["output_config"] = {"effort": self.cfg.effort, "format": {"type": "json_schema", "schema": schema}}
        mcp = [*interpreter_argv(), inert_mcp.__file__, str(d / "tools.json")]
        for fname, body in (("system.md", prefix),
                            ("settings.json", json.dumps({"env": {"CLAUDE_CODE_EXTRA_BODY": json.dumps(extra)}})),
                            ("tools.json", json.dumps(tools or [])),
                            ("mcp.json", json.dumps({"mcpServers": {"bucephalus": {
                                "type": "stdio", "command": mcp[0], "args": mcp[1:]}}}))):
            (d / fname).write_text(body, encoding="utf-8")

    def _once(self, prefix, tail, tools, max_tokens, temperature, schema, on_chunk) -> ModelResponse:
        t0 = time.time()
        watch = StallWatch(f"claude_cli|{self.route}")
        injected = injected_stall(next_call_index(), watch.baseline)
        if injected is not None:
            raise injected
        exe = find_claude(self.cfg)
        d = Path(tempfile.mkdtemp(prefix="bucephalus-claude-")).resolve()
        kill = None
        try:
            self._files(d, prefix, tools, max_tokens, temperature, schema)
            try:
                proc, kill = _spawn(build_argv(exe, self.route, d, self.cfg.effort),
                                    child_env(self.cfg), d)
            except FileNotFoundError as e:
                raise BackendError(INSTALL) from e
            lines: queue.Queue = queue.Queue()
            errs: list[str] = []
            threading.Thread(target=_pump, args=(proc.stdout, lines.put), daemon=True).start()
            threading.Thread(target=_pump, args=(proc.stderr, lambda s: s and errs.append(s)), daemon=True).start()
            frame = {"type": "user", "message": {"role": "user", "content": tail}}
            proc.stdin.write((json.dumps(frame) + "\n").encode("utf-8"))
            proc.stdin.close()
            return self._read(proc, lines, errs, watch, on_chunk, t0)
        finally:
            if kill is not None:
                kill()
            remove(d)

    def _read(self, proc, lines, errs, watch, on_chunk, t0) -> ModelResponse:
        parts: list[str] = []
        blocks: list[dict] = []
        calls: dict[str, dict] = {}
        result, err, stop = None, None, None
        while True:
            try:
                line = lines.get(timeout=self.cfg.claude_cli.read_idle_s)
            except queue.Empty:
                raise watch.timeout_as_stall("the claude CLI", TimeoutError(
                    f"no output for {self.cfg.claude_cli.read_idle_s:g}s"), t0) from None
            if line is None:
                break
            if not line.strip():
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                ev = None
            if not isinstance(ev, dict):
                raise BackendError(f"the claude CLI wrote a line that is not a JSON object: {line[:200]!r}")
            kind = ev.get("type")
            if kind == "stream_event":
                delta = (ev.get("event") or {}).get("delta") or {}
                piece = delta.get("text") if delta.get("type") == "text_delta" else ""
                if piece:
                    parts.append(piece)
                    if on_chunk is not None:
                        on_chunk(piece)
                    watch.count(piece)
                    watch.judge()
            elif kind == "assistant":
                msg = ev.get("message") or {}
                err = ev.get("error") or err
                stop = msg.get("stop_reason") or stop
                for b in msg.get("content") or []:
                    if isinstance(b, dict) and b.get("type") == "tool_use":
                        name = str(b.get("name", ""))
                        calls[b.get("id") or str(len(calls))] = {
                            "type": "tool_use", "id": b.get("id"), "input": b.get("input") or {},
                            "name": name[len(TOOL_PREFIX):] if name.startswith(TOOL_PREFIX) else name}
                    elif isinstance(b, dict) and b.get("type") == "text":
                        blocks.append(b)
            elif kind == "result":
                result = ev
                break
        if result is None:
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                pass
        tail = "".join(errs)[-400:].strip()
        if result is not None:
            err = err or STATUS.get(result.get("api_error_status"))
            stop = result.get("stop_reason") or stop
        if err in HARD:
            msg = LOGIN if err == "authentication_failed" else (f"Claude plan stopped the call ({err}); "
                                                                "this is a hard stop and is not retried")
            raise PlanLimit(msg, self.name) if HARD[err] is PlanLimit else HARD[err](msg)
        if err in RETRYABLE:
            raise Overloaded(f"the claude CLI reported {err}", streamed=bool(parts))
        if result is None:
            raise BackendError(f"the claude CLI ended (exit {proc.returncode}) without a result: {tail}")
        if stop == "refusal":
            raise BackendError("model declined the request (claude CLI)")
        said = str(result.get("result") or "")
        if result.get("is_error") and not calls:
            if "/login" in said or "auth login" in said:
                raise NotLoggedIn(LOGIN)
            raise BackendError(f"the claude CLI failed ({result.get('subtype')}): {said[:300] or tail}")
        u = result.get("usage") or {}
        usage = TokenUsage(input_tokens=u.get("input_tokens", 0) or 0, output_tokens=u.get("output_tokens", 0) or 0,
                           cache_read_tokens=u.get("cache_read_input_tokens", 0) or 0,
                           cache_write_tokens=u.get("cache_creation_input_tokens", 0) or 0)
        watch.finish(usage.output_tokens)
        text = "".join(parts) or "".join(str(b.get("text", "")) for b in blocks) or said
        first = next(iter(calls.values()), None)
        if first is not None:
            text = json.dumps({"kind": "action", "tool": first["name"], "args": first["input"]})
        raw = {"stop_reason": "tool_use" if first else stop, "model": self.route,
               "content": [*([{"type": "text", "text": "".join(parts)}] if parts else []), *calls.values()],
               "list_price_usd": result.get("total_cost_usd"), "billing": "plan",
               "num_turns": result.get("num_turns")}
        return self._response(text, usage, t0, raw)
