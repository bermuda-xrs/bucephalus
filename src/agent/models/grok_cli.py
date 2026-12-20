from __future__ import annotations

import json
import logging
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from .. import keystore
from ..config import BackendConfig
from ..kernel.types import ModelResponse, TokenUsage
from .base import BackendBase, BackendError, NotLoggedIn, PlanLimit
from .claude_cli import _pump, _spawn, remove
from .stall import StallWatch, injected_stall, next_call_index

log = logging.getLogger(__name__)

HIDDEN = re.compile(r"^(XAI_|GROK_CONFIG|GROK_CLI_CHAT_PROXY_BASE_URL$|GROK_AGENT$|ANTHROPIC_|OPENAI_|CLAUDE_CODE_"
                    r"|GH_|GITHUB_|COPILOT_)|_API_KEY$|_TOKEN$|SECRET|PASSWORD|CREDENTIAL", re.I)
ALWAYS = {"GROK_DISABLE_AUTOUPDATER": "1", "GROK_MEMORY": "0", "GROK_SUBAGENTS": "0", "GROK_WEB_FETCH": "0",
          "GROK_FEEDBACK_ENABLED": "0",
          **{f"GROK_{v}_{c}_ENABLED": "0" for v in ("CLAUDE", "CURSOR")
             for c in ("AGENTS", "HOOKS", "MCPS", "RULES", "SKILLS")}}
QUIET = {"GROK_TELEMETRY_ENABLED": "0", "GROK_TELEMETRY_TRACE_UPLOAD": "0"}
DENY = ("Bash", "Edit", "Write", "Read", "Grep", "WebFetch", "MCPTool")
LIMIT = re.compile(r"usage limit|rate.?limit|limit (reached|exceeded)|quota|too many requests|\b429\b", re.I)
AUTH = re.compile(r"authenticat|not logged in|log ?in|sign ?in|unauthori[sz]ed|\b401\b|expired", re.I)
INSTALL = ("the grok program was not found: install xAI's Grok Build CLI (https://docs.grok.com/build/overview), "
           "sign in with `grok login`, or set `command:` on this backend")
LOGIN = "not signed in to Grok: run `grok login` (or `grok login --device-auth` without a browser), then try again"
TOOLS = ("You cannot run tools yourself. To use one of the tools below, reply with only this JSON and nothing else: "
         + json.dumps({"kind": "action", "tool": "<name>", "args": {}}) + "\nTools: ")
SCHEMA = "Reply with only JSON that matches this schema: "


def find_grok(cfg: BackendConfig) -> list[str]:
    cmd = cfg.grok_cli.command
    if cmd:
        return [cmd] if isinstance(cmd, str) else list(cmd)
    if os.environ.get("BUCEPHALUS_NO_CLI_FALLBACK") == "1":
        raise BackendError(INSTALL)
    usual = [Path.home() / ".grok" / "bin" / "grok.exe", Path.home() / ".grok" / "bin" / "grok",
             Path.home() / ".local" / "bin" / "grok.exe", Path.home() / ".local" / "bin" / "grok",
             Path("/usr/local/bin/grok"), Path("/opt/homebrew/bin/grok")]
    hit = shutil.which("grok") or next((str(p) for p in usual if p.is_file()), None)
    if not hit:
        raise BackendError(INSTALL)
    return [hit]


def child_env(cfg: BackendConfig) -> dict[str, str]:
    env = {k: v for k, v in keystore.scrubbed(dict(os.environ)).items() if not HIDDEN.search(k)}
    gone = sorted(set(os.environ) - set(env))
    if gone:
        log.info("grok_cli: not passed to the child: %s", ", ".join(gone))
    env.update(ALWAYS)
    if not cfg.grok_cli.grok_telemetry:
        env.update(QUIET)
    if cfg.grok_cli.grok_home:
        env["GROK_HOME"] = cfg.grok_cli.grok_home
    return env


def build_argv(exe: list[str], cfg: BackendConfig, d: Path) -> list[str]:
    argv = [*exe, "--prompt-file", str(d / "prompt.md"), "--verbatim", "--output-format", "streaming-json",
            "--cwd", str(d), "--max-turns", "1", "--tools", "", "--no-subagents", "--no-plan",
            "--disable-web-search", "--no-auto-update"]
    for rule in DENY:
        argv += ["--deny", rule]
    if cfg.model.lower() not in ("", "auto"):
        argv += ["-m", cfg.model]
    if "effort" in cfg.model_fields_set:
        argv += ["--effort", cfg.effort]
    return argv


def prompt(prefix: str, tail: str, tools, schema) -> str:
    parts = [prefix, tail]
    if tools:
        parts.append(TOOLS + json.dumps([{"name": t["name"], "description": t.get("description", ""),
                                          "input_schema": t.get("input_schema") or t.get("parameters") or {}}
                                         for t in tools]))
    if schema:
        parts.append(SCHEMA + json.dumps(schema))
    return "\n\n".join(parts)


def usage_of(u: dict | None) -> TokenUsage:
    u = u or {}
    return TokenUsage(input_tokens=u.get("input_tokens", 0) or 0, output_tokens=u.get("output_tokens", 0) or 0,
                      cache_read_tokens=u.get("cache_read_input_tokens", 0) or 0,
                      cache_write_tokens=u.get("cache_creation_input_tokens", 0) or 0)


def typed(message: str, backend: str) -> BackendError:
    if LIMIT.search(message):
        log.warning("grok_cli: plan limit: %s", message)
        return PlanLimit(f"Grok plan stopped the call (usage limit); this is a hard stop and is not retried: {message}",
                         backend)
    if AUTH.search(message):
        return NotLoggedIn(f"{LOGIN} ({message})")
    return BackendError(f"the grok CLI failed: {message}")


class GrokCliBackend(BackendBase):
    account = "Grok"
    login_command = "grok login"

    def login(self) -> dict | None:
        return None

    def complete(self, prefix, tail, tools=None, max_tokens=4096, temperature=0.0,
                 schema=None, on_chunk=None) -> ModelResponse:
        t0 = time.time()
        watch = StallWatch(f"grok_cli|{self.cfg.model}")
        injected = injected_stall(next_call_index(), watch.baseline)
        if injected is not None:
            raise injected
        exe = find_grok(self.cfg)
        d = Path(tempfile.mkdtemp(prefix="bucephalus-grok-")).resolve()
        kill = None
        try:
            (d / "prompt.md").write_text(prompt(prefix, tail, tools, schema), encoding="utf-8")
            try:
                proc, kill = _spawn(build_argv(exe, self.cfg, d), child_env(self.cfg), d)
            except FileNotFoundError as e:
                raise BackendError(INSTALL) from e
            proc.stdin.close()
            lines: queue.Queue = queue.Queue()
            errs: list[str] = []
            threading.Thread(target=_pump, args=(proc.stdout, lines.put), daemon=True).start()
            err_pump = threading.Thread(target=_pump, args=(proc.stderr, lambda s: s and errs.append(s)), daemon=True)
            err_pump.start()
            return self._read(proc, lines, errs, err_pump, watch, on_chunk, t0)
        finally:
            if kill is not None:
                kill()
            remove(d)

    def _read(self, proc, lines, errs, err_pump, watch, on_chunk, t0) -> ModelResponse:
        idle = self.cfg.grok_cli.read_idle_s
        parts: list[str] = []
        summed = TokenUsage()
        final, failure = None, None
        while True:
            try:
                line = lines.get(timeout=idle)
            except queue.Empty:
                raise watch.timeout_as_stall("the grok CLI", TimeoutError(f"no output for {idle:g}s"), t0) from None
            if line is None:
                break
            if not line.strip():
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                ev = None
            if not isinstance(ev, dict):
                raise BackendError(f"the grok CLI wrote a line that is not a JSON object: {line[:200]!r}")
            kind = ev.get("type")
            if kind == "text":
                piece = str(ev.get("data") or "")
                if piece:
                    parts.append(piece)
                    if on_chunk is not None:
                        on_chunk(piece)
                    watch.count(piece)
                    watch.judge()
            elif kind == "usage":
                u, s = usage_of(ev.get("usage")), summed
                summed = TokenUsage(input_tokens=s.input_tokens + u.input_tokens,
                                    output_tokens=s.output_tokens + u.output_tokens,
                                    cache_read_tokens=s.cache_read_tokens + u.cache_read_tokens,
                                    cache_write_tokens=s.cache_write_tokens + u.cache_write_tokens)
            elif kind == "error" and failure is None:
                failure = str(ev.get("message") or "unknown error")
            elif kind == "end":
                final = ev
                break
        if failure is not None:
            raise typed(failure, self.name)
        if final is None:
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                pass
            err_pump.join(timeout=5)
            raise BackendError(f"the grok CLI ended (exit {proc.returncode}) without an end event: "
                               f"{''.join(errs)[-400:].strip()}")
        if final.get("stopReason") == "refusal":
            raise BackendError("model declined the request (grok CLI)")
        usage = usage_of(final["usage"]) if isinstance(final.get("usage"), dict) else summed
        watch.finish(usage.output_tokens)
        text = "".join(parts)
        model = next(iter(final.get("modelUsage") or {}), None) or self.cfg.model
        raw = {"stop_reason": final.get("stopReason"), "model": model,
               "content": [{"type": "text", "text": text}] if text else [],
               "list_price_usd": final.get("total_cost_usd"), "billing": "plan", "num_turns": final.get("num_turns")}
        return self._response(text, usage, t0, raw)
