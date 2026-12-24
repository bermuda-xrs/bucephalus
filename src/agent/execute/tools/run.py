from __future__ import annotations

import ast
import json
import operator

from ...kernel.types import Taint
from .spec import _STR, ToolSpec, _s, reader


MAX_PARALLEL_CALLS = 12


def tool_run_code(ctx, task, code: str, timeout_s: int = 30) -> dict:
    from ..codeact import run_code_action

    return run_code_action(ctx, task, code, timeout_s=timeout_s)


RUN_CODE = ToolSpec(
    "run_code",
    tool_run_code,
    _s(code=_STR),
    side_effecting=True,
    max_arg_taint=Taint.USER,
    output_taint=Taint.UNTRUSTED,
    description="run a short python program in the sandbox",
)


def _ruff(ctx, task) -> list[str] | None:
    from ...assure.verifiers import _ruff_config
    from .. import diagnostics

    writable = [ctx.config.resolve(s).resolve() for s in task.contract.artifact_scope]
    exe = diagnostics.ruff_command(writable)
    if exe is None:
        return None
    config = _ruff_config(writable) if writable else None  # the same settings as the ruff check
    return [*exe, *(["--config", str(config)] if config else ["--isolated"])]


def tool_run_command(ctx, task, command: str, timeout_s: int = 60) -> dict:
    from ..command import CommandRefused, to_program
    from ..codeact import run_code_action

    try:
        code, verification, starts_ruff = to_program(command, ruff=_ruff(ctx, task))
    except CommandRefused as e:
        return {"ok": False, "error": str(e)}
    from ... import stream

    tid = task.id if task is not None else None
    sink = (lambda text: stream.publish(tid, "tool_output", {"text": text, "tool": "run_command"})) if tid else None
    out = run_code_action(ctx, task, code, timeout_s=min(int(timeout_s), 300), live_tools=False, on_output=sink,
                          starts_ruff=starts_ruff)
    out.update(verification=verification)
    return out


RUN_COMMAND = ToolSpec(
    "run_command",
    tool_run_command,
    {"type": "object", "properties": {"command": _STR, "timeout_s": {"type": "integer"}},
     "required": ["command"]},
    side_effecting=True,
    max_arg_taint=Taint.USER,
    output_taint=Taint.UNTRUSTED,
    description="run `python FILE`, `python -m MODULE`, `pytest` or `ruff` in the sandbox",
)


def tool_parallel(ctx, task, calls: list | None = None, step: int = 0) -> dict:
    from concurrent.futures import ThreadPoolExecutor

    from ...security.exposure import UNRESTRICTED, ToolNotExposed
    from ...security.exposure import check as exposure_check

    calls = list(calls or [])
    if not calls:
        return {"ok": False, "error": "parallel needs a non-empty `calls` list"}
    width = max(1, ctx.config.limits.max_parallel_tools)
    if len(calls) > MAX_PARALLEL_CALLS:
        return {"ok": False,
                "error": (f"{len(calls)} calls exceeds the cap of "
                          f"{MAX_PARALLEL_CALLS}; a batch that large puts more "
                          "into context than the ledger discipline allows")}

    from ...security.capabilities import gate_tool_call

    policy = ctx.tool_policy(task.id) if task is not None else UNRESTRICTED
    planned = []
    for i, c in enumerate(calls):
        if not isinstance(c, dict) or not c.get("tool"):
            return {"ok": False, "error": f"call {i} has no `tool`"}
        name = c["tool"]
        args = c.get("args") or {}
        if name == "parallel":
            return {"ok": False,
                    "error": "parallel may not nest; one level is the win"}
        spec = ctx.tools.get(name)
        if spec is None:
            return {"ok": False, "error": f"call {i}: no such tool {name!r}"}
        if spec.side_effecting:
            return {"ok": False, "error": (
                f"call {i}: {name} is side-effecting and may not run in a "
                "batch. Idempotency receipts assume ordered execution.")}
        try:
            exposure_check(policy, name)
        except ToolNotExposed as e:
            if task is not None:
                ctx.log.append(task.id, "tool.not_exposed",
                               {"tool": name, "step": step, "in_batch": True})
            return {"ok": False, "denied": name, "error": str(e),
                    "applied": False}
        decision = gate_tool_call(ctx, task, spec, args, phase=ctx.phase(task.id))
        if decision.verdict != "allow":
            if task is not None:
                ctx.log.append(task.id, "human.denied",
                               {"tool": name, "reason": decision.reason,
                                "in_batch": True})
            return {"ok": False, "denied": name, "error": (
                f"DENIED by the capability gate: {decision.reason}. The whole "
                "batch was refused; nothing ran."), "applied": False}
        if task is not None and ctx.config.hooks.pre_tool:
            from ..hooks import run_hooks

            allowed, why = run_hooks(ctx, task, "pre_tool", name, args=args)
            if not allowed:
                ctx.log.append(task.id, "hook.denied", {"tool": name, "step": step, "why": why[:300], "in_batch": True})
                return {"ok": False, "denied": name, "error": (
                    f"hook refused {name} (a check the user configured): {why}. The whole batch was refused; "
                    "nothing ran."), "applied": False}
        planned.append((name, args, spec))

    def _one(item):
        name, args, spec = item
        try:
            out = {"tool": name, "args": args, "result": spec.fn(ctx, task, **args)}
        except Exception as e:  # noqa: BLE001
            out = {"tool": name, "args": args,
                   "result": {"ok": False, "error": f"{type(e).__name__}: {e}"}}
        if task is not None and ctx.config.hooks.post_tool:
            from ..hooks import run_hooks

            _, text = run_hooks(ctx, task, "post_tool", name, args=args, result=json.dumps(out["result"], default=str)[:2000])
            if text:
                out["hook_output_untrusted"] = text
        return out

    if width == 1 or len(planned) == 1:
        results = [_one(x) for x in planned]
    else:
        with ThreadPoolExecutor(max_workers=min(width, len(planned))) as pool:
            results = list(pool.map(_one, planned))

    return {"ok": True, "n": len(results), "width": width,
            "results": results, "applied": True}


PARALLEL = reader(
    "parallel", tool_parallel,
    {"type": "object",
     "properties": {"calls": {"type": "array", "items": {
         "type": "object",
         "properties": {"tool": _STR, "args": {"type": "object"}},
         "required": ["tool"]}}},
     "required": ["calls"]},
    description="run several read-only tools at once")


_CALC_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
             ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod, ast.Pow: operator.pow}


def _calc(node):
    if isinstance(node, ast.Constant) and type(node.value) in (int, float):
        return node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        v = _calc(node.operand)
        return -v if isinstance(node.op, ast.USub) else v
    if isinstance(node, ast.BinOp) and type(node.op) in _CALC_OPS:
        a, b = _calc(node.left), _calc(node.right)
        if isinstance(node.op, ast.Pow) and (abs(b) > 1000 or (isinstance(a, int) and a.bit_length() * abs(b) > 100_000)):
            raise ValueError("that power is too large")
        return _CALC_OPS[type(node.op)](a, b)
    raise ValueError("only numbers, parentheses and + - * / // % ** are allowed")


def tool_calc(ctx, task, expression: str) -> dict:
    if len(expression) > 2000:
        return {"ok": False, "error": "the expression is over 2000 characters"}
    try:
        return {"ok": True, "expression": expression, "value": _calc(ast.parse(expression, mode="eval").body)}
    except (SyntaxError, ValueError, ArithmeticError, RecursionError) as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


CALC = ToolSpec(
    "calc", tool_calc, {"type": "object", "properties": {"expression": {"type": "string"}}, "required": ["expression"]},
    side_effecting=False, max_arg_taint=Taint.UNTRUSTED, output_taint=Taint.UNTRUSTED,
    description="exact arithmetic: numbers, parentheses and + - * / // % **, for example (1250 * 3) / 7")


_STATUS_MARK = {"todo": "[ ]", "doing": "[~]", "done": "[x]"}


def render_checklist(items: list) -> str:
    return chr(10).join(f"{_STATUS_MARK[i['status']]} {i['text']}" for i in items)


def tool_update_plan(ctx, task, items: list) -> dict:
    if not isinstance(items, list) or not items:
        return {"ok": False, "error": "items must be a non-empty list of {text, status}"}
    clean = []
    for i in items:
        if not isinstance(i, dict) or not isinstance(i.get("text"), str) or i.get("status") not in _STATUS_MARK:
            return {"ok": False, "error": "each item is {\"text\": str, \"status\": todo|doing|done}"}
        clean.append({"text": i["text"][:200], "status": i["status"]})
    return {"ok": True, "checklist": render_checklist(clean[:30])}


UPDATE_PLAN = reader(
    "update_plan", tool_update_plan,
    {"type": "object",
     "properties": {"items": {"type": "array", "items": {
         "type": "object",
         "properties": {"text": _STR, "status": {"type": "string", "enum": ["todo", "doing", "done"]}},
         "required": ["text", "status"]}}},
     "required": ["items"]},
    description="keep your own working checklist; the approved plan is not changed")


SPECS = (RUN_CODE, RUN_COMMAND, PARALLEL, UPDATE_PLAN,)
