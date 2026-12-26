from __future__ import annotations

import json
import time

from ... import plan_limit, retries
from ...kernel.asks import answers, consume, unusable
from ...kernel.events import sha256_hex
from ...kernel.receipts import execute_once, idempotency_key, run_epoch
from ...kernel.tasks import charge
from ...kernel.types import GateDecision, Taint, join_taint
from ...ledger.artifacts import project, write_artifact
from ...ledger.entries import LedgerEntry
from ...security.capabilities import call_taint, gate_tool_call, observe_call, rate_args, render_preview
from ...security.origin import is_unattended
from ...security.exposure import ToolNotExposed
from ...security.exposure import check as exposure_check
from ...tokens import count_tokens
from ..evidence import WRITERS
from .observe import _ceiling_half, _elision_hint, condense_observation
from .outcome import TaskPaused
from .protocol import ParsedAction


def _changes_something(ctx, parsed) -> bool:
    tool = ctx.tools.get("run_code" if parsed.kind == "code" else parsed.tool)
    return tool is not None and tool.side_effecting


HARNESS = {"plan_limit": plan_limit.answered}


def _refused(ctx, question: str, args: dict) -> LedgerEntry:
    tool = ctx.tools.get(question)
    preview = render_preview(tool, args) if tool else question
    return LedgerEntry.observation(
        f"A human DENIED {preview}. Do not attempt the same outcome "
        "by another route.",
        taint=Taint.TRUSTED, label="human")


def _refused_before(ctx, task) -> list[LedgerEntry]:
    # a run that parks saves what the model was told; one that ends in any other way leaves only the record
    saved = ctx.log.last(task.id, "task.park_seed")
    out = []
    for e in ctx.log.events(task.id, "approval.consumed", since_seq=saved["seq"] if saved else -1, match={"outcome": "denied"}):
        row = ctx.conn.execute("SELECT tool, args_json FROM approvals WHERE id=? AND asker='model'",
                               (e["payload"]["approval_id"],)).fetchone()
        if row is not None:
            out.append(_refused(ctx, row[0], json.loads(row[1])))
    return out


def _release_decided(ctx, task, save) -> list[LedgerEntry]:
    out = _refused_before(ctx, task)
    for a in answers(ctx.conn, task.id):
        entry = None
        if a.asker == "harness" and a.question not in HARNESS:
            continue
        if a.approved and (why := unusable(ctx.conn, a)):
            if consume(ctx.conn, a, "void"):
                retries.notice(ctx, task.id, "approval", {
                    "text": f"An approved action was not done: {why}. You are asked again if it is still needed"})
                out.append(LedgerEntry.observation(
                    f"A human approved an earlier action, but it was not done: {why}. If it is still needed, ask for it again.",
                    taint=Taint.TRUSTED, label="human"))
            continue
        if a.asker == "harness":
            outcome = HARNESS[a.question](ctx, task, a)
        elif not a.approved:
            entry, outcome = _refused(ctx, a.question, a.args), "denied"
        else:
            if (tool := ctx.tools.get(a.question)) and tool.side_effecting:
                save(a.step)
            entry, outcome = _perform_approved(ctx, task, a)
        if consume(ctx.conn, a, outcome) and entry is not None:
            out.append(entry)
    return out


def _perform_approved(ctx, task, a) -> tuple[LedgerEntry, str]:
    tool = ctx.tools.get(a.question)
    refusal = None
    if tool is None:
        refusal = f"{a.question} is no longer registered"
    else:
        try:
            exposure_check(ctx.tool_policy(task.id), a.question)
            d = gate_tool_call(ctx, task, tool, a.args, phase="execute")
            if d.verdict == "deny":
                refusal = d.reason
        except ToolNotExposed as e:
            refusal = str(e)
    if refusal is not None:
        return LedgerEntry.observation(f"A human approved {a.question}, but it is no longer permitted: {refusal}",
                                       taint=Taint.TRUSTED, label="human"), "void"
    entry, ran = _hooked_perform(ctx, task, tool, a.question, a.args, a.step, approval=a.id)
    return entry, "executed" if ran else "void"


def execute_action(ctx, task, parsed: ParsedAction, step: int, plan=None) -> LedgerEntry:
    tool_name = "run_code" if parsed.kind == "code" else parsed.tool
    args = parsed.args
    tool = ctx.tools.get(tool_name)
    if tool is None:
        return LedgerEntry.observation(
            f"no such tool {tool_name!r}. Available: {', '.join(ctx.tools.names())}",
            taint=Taint.TRUSTED,
            label="registry",
        )

    try:
        exposure_check(ctx.tool_policy(task.id), tool_name)
    except ToolNotExposed as e:
        ctx.log.append(task.id, "tool.not_exposed",
                       {"tool": tool_name, "step": step,
                        "policy": ctx.tool_policy(task.id).describe()})
        return LedgerEntry.observation(
            f"REFUSED: {e}", taint=Taint.TRUSTED, label="exposure")

    decision = gate_tool_call(ctx, task, tool, args, phase=ctx.phase(task.id))

    if decision.verdict == "deny":
        ctx.log.append(
            task.id, "human.denied", {"tool": tool_name, "reason": decision.reason,
                                      "preview": render_preview(tool, args), **decision.detail}
        )
        return LedgerEntry.observation(
            f"DENIED by the capability gate: {decision.reason}\n"
            "This is a rule, not a judgment call, and it will not change if you "
            "rephrase. Do not attempt the same outcome by another route.",
            taint=Taint.TRUSTED,
            label="gate",
        )

    if decision.verdict == "needs_approval":
        decision = _adjudicate(ctx, task, tool, args, decision, step, plan)
        if decision.verdict == "deny":
            return LedgerEntry.observation(
                decision.reason, taint=Taint.TRUSTED, label="review"
            )

    return _hooked_perform(ctx, task, tool, tool_name, args, step)[0]


def _hooked_perform(ctx, task, tool, tool_name: str, args: dict, step: int, approval: str | None = None) -> tuple[LedgerEntry, bool]:
    from ..hooks import run_hooks

    if ctx.config.hooks.pre_tool:
        allowed, why = run_hooks(ctx, task, "pre_tool", tool_name, args=args)
        if not allowed:
            ctx.log.append(task.id, "hook.denied", {"tool": tool_name, "step": step, "why": why[:300]})
            ctx.taint_tracker(task.id).observe(why, Taint.UNTRUSTED)
            return LedgerEntry.observation(
                f"hook refused {tool_name} (a check the user configured): {why}" + chr(10)
                + "This is a rule, not a judgment call.", taint=Taint.UNTRUSTED, label="hook"), False

    obs = _perform(ctx, task, tool, tool_name, args, step, approval)
    if ctx.config.hooks.post_tool:
        _, text = run_hooks(ctx, task, "post_tool", tool_name, args=args, result=obs.content[:2000])
        if text:
            ctx.taint_tracker(task.id).observe(text, Taint.UNTRUSTED)
            obs.content += chr(10) + chr(10) + "<hook_output taint=untrusted>" + chr(10) + text + chr(10) + "</hook_output>"
            obs.taint = join_taint(obs.taint, Taint.UNTRUSTED)
            obs.n_tokens = count_tokens(obs.content)
    return obs, True


def _file_bytes(ctx, args: dict):
    from ..tools.files import _resolve

    try:
        return _resolve(ctx, str(args["path"])).read_bytes()
    except (OSError, KeyError):
        return None


def _time_left(ctx, task, tool_name: str, args: dict) -> dict:
    if tool_name not in ("run_code", "run_command"):
        return args
    charge(ctx.conn, ctx.log, task)
    asked = int(args.get("timeout_s", 30 if tool_name == "run_code" else 60))
    return {**args, "timeout_s": max(1, min(asked, int(task.budget.remaining_seconds())))}


def _perform(ctx, task, tool, tool_name: str, args: dict, step: int, approval: str | None = None) -> LedgerEntry:
    key = idempotency_key(task.id, approval or step + run_epoch(ctx.conn, task.id), tool_name, args)
    intent = {"tool": tool_name, "step": step, "key": key,
              "preview": render_preview(tool, args)}
    if tool_name == "run_code":
        intent.update(_code_record(ctx, task, str(args.get("code", ""))))
    ctx.log.append(task.id, "tool.intent", intent)

    t0 = time.time()
    before = _file_bytes(ctx, args) if tool_name in WRITERS else None
    try:
        limited = _time_left(ctx, task, tool_name, args)
        if tool_name == "run_code":
            from ..codeact import run_code_action

            result = execute_once(
                ctx.conn, key, tool_name, args,
                lambda: run_code_action(ctx, task, args.get("code", ""), timeout_s=limited["timeout_s"], step=step))
        elif tool.side_effecting:
            result = execute_once(
                ctx.conn, key, tool_name, args, lambda: tool.fn(ctx, task, **limited)
            )
        else:
            result = tool.fn(ctx, task, **args)
    except TypeError as e:
        return LedgerEntry.observation(
            f"{tool_name} rejected those arguments: {e}", taint=Taint.TRUSTED, label="tool"
        )
    except Exception as e:  # noqa: BLE001
        result = {"ok": False, "error": f"{type(e).__name__}: {e}"}

    if (tool_name in WRITERS and ctx.config.mechanisms.diagnostics
            and isinstance(result, dict) and result.get("ok") and result.get("path")):
        from ..diagnostics import diagnose

        exe = ctx.backends.get("cloud")
        found = diagnose(result["path"], escapes=bool(exe and exe.cfg.on("escape_check")),
                         writable=[ctx.config.resolve(s) for s in task.contract.artifact_scope])
        if found:
            result["diagnostics"] = found
    touched = result.pop("touched", None) if isinstance(result, dict) else None
    try:
        text = _render_result(result)
    except (TypeError, ValueError, RecursionError) as e:
        result = {"ok": False, "error": f"the call ended, but its result cannot be written out: {e}"}
        text = _render_result(result)
    receipt = {"tool": tool_name, "key": key, "ok": bool(result.get("ok", True)),
               "wall_ms": int((time.time() - t0) * 1000)}
    if isinstance(result, dict):
        changed = bool(result.get("changed_files")) or (
            tool_name in WRITERS and bool(result.get("ok")) and _file_bytes(ctx, args) != before)
        if changed:
            receipt["changed"] = True
        if (tool_name == "run_command" and result.get("verification")) or (tool_name == "run_code" and receipt["ok"]):
            receipt["verify"] = True
    if tool_name == "run_code":
        receipt.update(_touched_record(touched))
        receipt["limits"] = list(result.get("notes") or []) if isinstance(result, dict) else []
    taint = tool.output_taint
    if isinstance(result, dict) and "removed" in result:  # write_diff quotes the old file
        taint = Taint.UNTRUSTED
    receipt.update(observe_call(ctx, task, tool_name, args, result, text, taint))
    ctx.log.append(task.id, "tool.receipt", receipt)

    origin = {"tool": tool_name,
              "args": {k: str(v)[:200] for k, v in args.items()}}
    if isinstance(result, dict) and isinstance(result.get("provenance"), dict):
        origin["provenance"] = result["provenance"]
    aid = write_artifact(
        ctx.conn, task.id, "tool_output", text, taint, origin,
    )
    ctx.log.append(task.id, "artifact.written",
                   {"id": aid, "kind": "tool_output", "taint": taint.value, "key": key})

    if tool_name == "read_file" and isinstance(result, dict) and result.get("pages"):
        rendered, via = project(ctx.conn, aid, mode="summary", max_tokens=_ceiling_half(ctx), hint=_elision_hint(ctx)), None
    else:
        rendered, via = condense_observation(ctx, task, text, taint, aid)
        if via:
            ctx.taint_tracker(task.id).observe(rendered, taint)
    label = f"{tool_name} via {via}" if via else tool_name
    return LedgerEntry.observation(rendered, artifact_id=aid, taint=taint, label=label)


def _code_record(ctx, task, code: str) -> dict:
    taint = ctx.taint_tracker(task.id).args_taint({"code": code})
    aid = write_artifact(ctx.conn, task.id, "code", code, taint,
                         {"tool": "run_code", "role": "source"})
    return {"code_sha256": sha256_hex(code), "code_artifact": aid,
            "code_chars": len(code)}


def _touched_record(touched: dict | None) -> dict:
    if touched is None:
        return {"code_touched": None}
    return {"code_touched": touched["entries"],
            "code_touched_dropped": touched["dropped"],
            "code_denied": touched["denied"]}


def _adjudicate(ctx, task, tool, args, decision: GateDecision, step: int, plan,
                park: bool = True) -> GateDecision:
    from ...plan.deviation import running_step
    from ...plan.review import ReviewRequest, auto_review, tier_of

    arg_taint = call_taint(tool, rate_args(ctx, task, tool, args))
    tier = tier_of(ctx, tool.name)
    human_only = tier == "trusted" or tier in ctx.config.autonomy.human_only_tiers or bool(tool.always_ask or decision.detail.get("copied"))

    if is_unattended(task.origin):
        ctx.log.append(task.id, "review.skipped",
                       {"tool": tool.name, "step": step, "origin": task.origin,
                        "reason": f"{task.origin} task: nobody is watching, so "
                                  "it parks for a human"})
    elif ctx.config.autonomy.auto_review and not human_only:
        ctx.log.append(
            task.id,
            "review.requested",
            {"tool": tool.name, "step": step, "arg_taint": arg_taint.value},
        )
        req = ReviewRequest(
            task_id=task.id,
            step_id=str(step),
            tool=tool.name,
            args=args,
            arg_taint=arg_taint,
            compact_transcript=ctx.compact_transcript(task.id),
            plan_step=running_step(ctx, task, plan, tool.name, args),
            artifact_scope=list(task.contract.artifact_scope),
        )
        d = auto_review(ctx, req, task=task)
        if d.verdict == "approve":
            return GateDecision.allow_(d.rationale)
        if d.verdict == "deny":
            return GateDecision.deny(d.to_agent())
        if d.backend == "none":
            decision.reason += f"; {d.rationale}"

    if not park:
        return GateDecision.deny(
            f"{tool.name} needs a human, and this call cannot wait for one")
    approval_id = ctx.request_approval(task, tool, args, decision.reason, step, decision.preview)
    raise TaskPaused(approval_id, f"approval required for {tool.name}")


def _render_result(result: dict) -> str:
    if "content" in result and isinstance(result["content"], str):
        head = {k: v for k, v in result.items() if k != "content"}
        return f"{json.dumps(head)}\n---\n{result['content']}"
    return json.dumps(result, indent=2, default=str)
