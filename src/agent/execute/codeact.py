from __future__ import annotations

import json
import os
import time
from collections import Counter

from ..kernel.receipts import execute_once, idempotency_key, run_epoch
from ..kernel.types import Taint
from ..security.capabilities import COPIED_IN, gate_tool_call, observe_call, render_preview
from ..security.exposure import ToolNotExposed
from ..security.exposure import check as exposure_check
from ..security.taint import _strings
from .sandbox import TOOLCALL_MARKER, run_sandboxed


CALL_TOOL_PREAMBLE = f'''\
def _tool_caller():
    import json, sys
    mark, out, answers = {TOOLCALL_MARKER!r}, sys.stdout, sys.stdin

    def call_tool(name, **kwargs):
        """Round-trip a tool call to the parent process, which gates it."""
        out.write(mark + json.dumps({{"tool": name, "args": kwargs}}) + "\\n")
        out.flush()
        line = answers.readline()
        if not line:
            raise RuntimeError("parent closed the tool channel")
        reply = json.loads(line)
        if not reply.get("ok", False):
            raise RuntimeError("tool call denied: " + str(reply.get("error", "")))
        return reply.get("result")
    return call_tool


call_tool = _tool_caller()
del _tool_caller
'''


class ToolCallDenied(RuntimeError):
    pass


def _written_in(code: str) -> list[str]:
    todo, out = [compile(code, "<action>", "exec", dont_inherit=True)] if code else [], []
    while todo:
        c = todo.pop()
        if isinstance(c, str):
            out.append(" ".join(c.split()))
        else:
            todo += c if isinstance(c, (tuple, frozenset)) else getattr(c, "co_consts", ())
    return out


HANDED_ON = ("this program put together {names} itself, so it counts as text from outside. Print it, and make the call "
             "outside the program, as an <action> of its own, in your own words")


def make_tool_handler(ctx, task, step: int = 0, code: str = "", ends: float | None = None):
    from .loop.dispatch import _render_result, _time_left

    asked: Counter[str] = Counter()
    own = _written_in(code)

    def is_own(text: str) -> bool:
        text = " ".join(text.split())
        return any(text in t for t in own)

    def handed_on(spec, args) -> list[str]:
        # The program can read a file without a tool, and what it then hands over was never seen. Files in scope and the
        # sandbox are left out: there the program could write or run the same text without asking.
        if not spec.side_effecting or spec.name in (*COPIED_IN, "run_command"):
            return []
        names = []
        for k, v in args.items():
            if made := [t for t in _strings(v) if not is_own(t)]:
                names.append(k)
                ctx.taint_tracker(task.id).observe("\n".join(made), Taint.UNTRUSTED)
        return sorted(names)

    def run(spec, args) -> dict:
        limited = _time_left(ctx, task, spec.name, args)
        if ends is not None and "timeout_s" in limited:
            limited["timeout_s"] = max(1, min(limited["timeout_s"], int(ends - time.monotonic())))
        if spec.name == "run_code":
            inner = str(args.get("code", ""))
            return run_code_action(ctx, task, inner, timeout_s=limited["timeout_s"], own_words=inner if is_own(inner) else "")
        return spec.fn(ctx, task, **limited)

    def seen(spec, args, result) -> dict:
        taint = Taint.UNTRUSTED if "removed" in result else spec.output_taint
        return observe_call(ctx, task, spec.name, args, result, _render_result(result), taint)

    def handler(name: str, args: dict) -> dict:
        spec = ctx.tools.get(name)
        if spec is None:
            raise ToolCallDenied(f"no such tool {name!r}")
        try:
            exposure_check(ctx.tool_policy(task.id), name)
        except ToolNotExposed as e:
            raise ToolCallDenied(str(e)) from None

        made = handed_on(spec, args)
        decision = gate_tool_call(ctx, task, spec, args, phase=ctx.phase(task.id))
        if decision.verdict == "deny":
            hint = f": {HANDED_ON.format(names=', '.join(made))}" if set(made) & set(decision.detail.get("untrusted_args", ())) else ""
            raise ToolCallDenied(decision.reason + hint)
        if decision.verdict == "needs_approval":
            raise ToolCallDenied(
                f"{name} needs approval and cannot be approved from inside a "
                "sandboxed program. Issue it as a direct <action> instead."
            )

        if ctx.config.hooks.pre_tool:
            from .hooks import run_hooks

            allowed, why = run_hooks(ctx, task, "pre_tool", name, args=args)
            if not allowed:
                ctx.log.append(task.id, "hook.denied", {"tool": name, "step": step, "why": why[:300]})
                ctx.taint_tracker(task.id).observe(why, Taint.UNTRUSTED)
                raise ToolCallDenied(f"a hook configured by the user refused {name}: {why}")

        if spec.side_effecting:
            key = idempotency_key(task.id, step + run_epoch(ctx.conn, task.id), name, args)
            asked[key] += 1
            if asked[key] > 1:  # the same call later in the program is a new call, not a retry of the first
                key = idempotency_key(task.id, f"{key}#{asked[key]}", name, args)
            ctx.log.append(
                task.id,
                "tool.intent",
                {"tool": name, "step": step, "key": key, "via": "code",
                 "preview": render_preview(spec, args)},
            )
            result = execute_once(
                ctx.conn, key, name, args, lambda: run(spec, args)
            )
            ctx.log.append(
                task.id, "tool.receipt",
                {"tool": name, "key": key, "ok": bool(result.get("ok", True)),
                 "via": "code", **seen(spec, args, result)},
            )
        else:
            result = spec.fn(ctx, task, **args)
            seen(spec, args, result)

        if ctx.config.hooks.post_tool and isinstance(result, dict):
            from .hooks import run_hooks

            _, text = run_hooks(ctx, task, "post_tool", name, args=args, result=json.dumps(result, default=str)[:2000])
            if text:
                ctx.taint_tracker(task.id).observe(text, Taint.UNTRUSTED)
                result = {**result, "hook_output_untrusted": text}
        return result

    return handler


def run_code_action(
    ctx, task, code: str, timeout_s: int = 30, step: int = 0, live_tools: bool = True, on_output=None,
    starts_ruff: bool = False, own_words: str | None = None,
) -> dict:
    scope = [(str(ctx.config.resolve(s)), s.replace("\\", "/").strip("/"))
             for s in task.contract.artifact_scope]
    try:
        compile(code, "<action>", "exec")
    except SyntaxError as e:
        return {
            "ok": False,
            "malformed_action": True,
            "returncode": None,
            "stdout": "",
            "stderr": "",
            "error": (
                f"Your `code` field is not valid Python: {e.msg} at line "
                f"{e.lineno}. Nothing was executed.\n"
                f"  offending line: {(e.text or '').strip()!r}\n"
                "The `code` field must contain ONLY the Python program. Do "
                "not put a closing brace after the last statement - the JSON "
                "object's own brace goes outside the string, and the decoder "
                "adds it for you."
            ),
        }

    from ..skills.arsenal import ImportRefused, import_preamble, record_use

    try:
        arsenal, used = import_preamble(ctx, task, code)
    except ImportRefused as e:
        return {"ok": False, "returncode": None, "stdout": "", "stderr": "",
                "error": f"{e}. Nothing was executed."}

    handler = make_tool_handler(ctx, task, step, code if own_words is None else own_words,
                                time.monotonic() + timeout_s) if live_tools else None
    from ..security.capabilities import task_state_paths

    result = run_sandboxed(
        code,
        allowed_paths=scope,
        timeout_s=timeout_s,
        preamble=CALL_TOOL_PREAMBLE + arsenal,
        tool_handler=handler,
        protected_paths=[str(p) for p in task_state_paths(ctx, task)],
        on_output=on_output,
        allow_programs=starts_ruff,
        copy=starts_ruff,
        protected_names=True,
    )
    result["ok"] = result["returncode"] == 0
    if used:
        record_use(ctx, used, result["ok"])
    touched = result.get("touched")
    if touched:
        root = os.path.realpath(str(ctx.config.root))
        for e in touched["entries"]:
            p = e["path"]
            if p == root or p.startswith(root + os.sep):
                e["path"] = os.path.relpath(p, root).replace(os.sep, "/")
    return result
