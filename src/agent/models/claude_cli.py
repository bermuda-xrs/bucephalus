from __future__ import annotations

import json
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
from contextlib import suppress
from pathlib import Path

from ..config import BackendConfig
from ..cost import price
from ..frozen import interpreter_argv
from ..kernel.types import ModelResponse, TokenUsage
from . import base, inert_mcp, tiers
from .anthropic import _tokens_for
from .base import CUT, TOO_LONG, BackendBase, BackendError, Billing, NotLoggedIn, PlanLimit, Retryable
from .stall import StallWatch, injected_stall, next_call_index

ALWAYS = {"DISABLE_AUTOUPDATER": "1", "DISABLE_FEEDBACK_COMMAND": "1"}
QUIET = {"CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_TELEMETRY": "1", "DISABLE_ERROR_REPORTING": "1"}
MODELS = {"opus": ("opus[1m]", 1_000_000), "sonnet": ("sonnet[1m]", 1_000_000),
          "fable": ("fable[1m]", 1_000_000), "haiku": ("haiku", 1_000_000)}
# the program's own sign-in, shell and network settings; every other CLAUDE_CODE_ name can change who is billed
NEEDED = frozenset({"CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_GIT_BASH_PATH", "CLAUDE_CODE_CLIENT_CERT", "CLAUDE_CODE_CLIENT_KEY",
                    "CLAUDE_CODE_CLIENT_KEY_PASSPHRASE", "CLAUDE_CODE_CERT_STORE", "CLAUDE_CODE_PROXY_RESOLVES_HOSTS"})
TOOL_PREFIX = "mcp__bucephalus__"
HARD = {"rate_limit": PlanLimit, "billing_error": Billing, "authentication_failed": NotLoggedIn}
RETRYABLE = {"overloaded", "server_error"}
STATUS = {429: "rate_limit", 402: "billing_error", 401: "authentication_failed",
          529: "overloaded", 500: "server_error", 503: "server_error"}
PLAN_HIT = re.compile(r"^You've hit your \S+ limit")
INSTALL = ("the claude program was not found: install Claude Code (https://claude.com/claude-code), "
           "sign in with `claude auth login`, or set `command:` on this backend")
LOGIN = "not signed in to Claude: run `claude auth login`, then try again"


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
    env = base.child_env("claude_cli", keep=NEEDED)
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


def _send(pipe, data: bytes) -> None:
    # a program that is gone breaks the pipe; what it said before that is the error to show
    with suppress(OSError, ValueError):
        pipe.write(data)
    with suppress(OSError, ValueError):
        pipe.close()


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

    def _files(self, d: Path, prefix, tools, max_tokens, schema, tail="") -> None:
        thinking = tiers.thinking_param(tiers.Resolved(self.route), self.cfg.thinking, self.cfg.effort)
        extra: dict = {"max_tokens": _tokens_for(self.cfg, max_tokens, thinking, prefix, tail)}
        if schema:
            takes = tiers.accepts_effort(tiers.Resolved(self.route), self.cfg.effort)
            extra["output_config"] = {**({"effort": self.cfg.effort} if takes else {}),
                                      "format": {"type": "json_schema", "schema": schema}}
        mcp = [*interpreter_argv(), inert_mcp.__file__, str(d / "tools.json")]
        for fname, body in (("system.md", prefix),
                            ("settings.json", json.dumps({"env": {"CLAUDE_CODE_EXTRA_BODY": json.dumps(extra)}})),
                            ("tools.json", json.dumps(tools or [])),
                            ("mcp.json", json.dumps({"mcpServers": {"bucephalus": {
                                "type": "stdio", "command": mcp[0], "args": mcp[1:]}}}))):
            (d / fname).write_text(body, encoding="utf-8")

    def complete(self, prefix, tail, tools=None, max_tokens=4096, temperature=0.0,
                 schema=None, on_chunk=None) -> ModelResponse:
        t0 = time.time()
        watch = StallWatch(f"claude_cli|{self.route}")
        injected = injected_stall(next_call_index(), watch.baseline)
        if injected is not None:
            raise injected
        exe = find_claude(self.cfg)
        d = Path(tempfile.mkdtemp(prefix="bucephalus-claude-")).resolve()
        kill = None
        try:
            self._files(d, prefix, tools, max_tokens, schema, tail)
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
            watch.sent = True
            # a program that stops reading blocks this write; the silence limit in _read ends the call
            threading.Thread(target=_send, args=(proc.stdin, (json.dumps(frame) + "\n").encode("utf-8")), daemon=True).start()
            return self._read(proc, lines, errs, watch, on_chunk, t0)
        except BaseException as e:
            watch.bill(e)
            raise
        finally:
            if kill is not None:
                kill()
            remove(d)

    def _stop_if_hard(self, err: str | None, said: str = "") -> None:
        if err == "rate_limit" and TOO_LONG.search(said):
            raise BackendError(f"the claude CLI refused the size of the context: {said[:300]}")
        if err in HARD:
            msg = LOGIN if err == "authentication_failed" else (f"Claude plan stopped the call ({err}); "
                                                                "this is a hard stop and is not retried")
            raise PlanLimit(msg, self.name) if HARD[err] is PlanLimit else HARD[err](msg)

    def _read(self, proc, lines, errs, watch, on_chunk, t0) -> ModelResponse:
        parts: list[str] = []
        blocks: list[dict] = []
        calls: dict[str, dict] = {}
        result, err, stop, served, cut = None, None, None, "", False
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
                cut = cut or delta.get("stop_reason") in CUT
                piece = delta.get("text") if delta.get("type") == "text_delta" else ""
                if piece:
                    parts.append(piece)
                    watch.count(piece)
                    if on_chunk is not None:
                        on_chunk(piece)
                    watch.judge()
            elif kind == "assistant":
                msg = ev.get("message") or {}
                err = ev.get("error") or err
                stop = msg.get("stop_reason") or stop
                cut = cut or stop in CUT
                served = str(msg.get("model") or served)
                for b in msg.get("content") or []:
                    if isinstance(b, dict) and b.get("type") == "tool_use":
                        name = str(b.get("name", ""))
                        calls[b.get("id") or str(len(calls))] = {
                            "type": "tool_use", "id": b.get("id"), "input": b.get("input") or {},
                            "name": name[len(TOOL_PREFIX):] if name.startswith(TOOL_PREFIX) else name}
                    elif isinstance(b, dict) and b.get("type") == "text":
                        blocks.append(b)
            elif kind == "system" and ev.get("subtype") == "api_retry":  # the CLI would retry by itself, unseen
                err = str(ev.get("error") or "unknown")
                if err not in HARD:
                    raise (BackendError if parts else Retryable)(f"the claude CLI reported {err}")
                self._stop_if_hard(err)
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
            if u := result.get("usage"):
                watch.report(TokenUsage(input_tokens=u.get("input_tokens", 0) or 0, output_tokens=u.get("output_tokens", 0) or 0,
                                        cache_read_tokens=u.get("cache_read_input_tokens", 0) or 0,
                                        cache_write_tokens=u.get("cache_creation_input_tokens", 0) or 0))
        said = str((result or {}).get("result") or "")
        self._stop_if_hard(err, said or "".join(str(b.get("text", "")) for b in blocks))
        if err in RETRYABLE:
            raise (BackendError if parts else Retryable)(f"the claude CLI reported {err}")
        if result is None:
            raise BackendError(f"the claude CLI ended (exit {proc.returncode}) without a result: {tail}")
        if stop == "refusal":
            raise BackendError("model declined the request (claude CLI)")
        if result.get("is_error") and not calls:
            if "/login" in said or "auth login" in said:
                raise NotLoggedIn(LOGIN)
            if PLAN_HIT.match(said):
                raise PlanLimit("Claude plan stopped the call (rate_limit); "
                                "this is a hard stop and is not retried: " + said[:300], self.name)
            raise BackendError(f"the claude CLI failed ({result.get('subtype')}): {said[:300] or tail}")
        watch.finish()
        if tiers.tier_of(tiers.bare(served)):
            self.price = price(self.cfg.model_copy(update={"model": served}))
        text = "".join(parts) or "".join(str(b.get("text", "")) for b in blocks) or said
        cut = cut or stop in CUT
        first = next(iter(calls.values()), None)
        if first is not None:
            text = json.dumps({"kind": "action", "tool": first["name"], "args": first["input"]})
        raw = {"stop_reason": "max_tokens" if cut else "tool_use" if first else stop, "model": self.route,
               "content": [*([{"type": "text", "text": "".join(parts)}] if parts else []), *calls.values()],
               "list_price_usd": result.get("total_cost_usd"), "billing": "plan",
               "num_turns": result.get("num_turns")}
        return self._response(text, watch.usage or TokenUsage(), t0, raw, lost_call="cut" if first and cut else "")
