from __future__ import annotations

import json
import sys
import time
from pathlib import Path

from ..kernel.tasks import create_task
from ..kernel.types import Budget, TaskContract
from ..plan.planner import approve_plan, draft_plan
from ..shown import clean, json_line
from .loop import is_done, run_task


def cmd_say(ctx, args, console) -> int:
    from .say import SayError, say

    try:
        say(ctx, args.task_id, " ".join(args.text))
    except SayError as e:
        console.print(str(e), style="red")
        return 1
    console.print("sent: it reaches the task at its next step")
    return 0


def cmd_steer(ctx, args, console) -> int:
    from ..kernel.tasks import steer

    child = steer(ctx.conn, ctx.log, args.task_id, args.correction)
    console.print(f"forked into {child.id}; parent paused, history intact")
    console.print(f"next: bucephalus run {child.id}")
    return 0


def _without_checkpoints(ctx, task_id: str, otherwise: str) -> str:
    from .rewind import skipped_checkpoints

    skipped = skipped_checkpoints(ctx, task_id)
    return f"this task has no checkpoints: they could not be made ({skipped[-1]['why']})" if skipped else otherwise


def cmd_diff(ctx, args, console) -> int:
    from .diffview import task_diffs

    got = task_diffs(ctx, args.task_id, args.step)
    for d in got:
        print(clean(f"step {d['step']}: {'; '.join(d['tools']) or '(no call recorded)'}"))
        print(clean(d["diff"] or "  (no file changed)"))
        if d["truncated"]:
            print("  [cut at 50000 characters]")
    if not got:
        console.print(_without_checkpoints(ctx, args.task_id, "no checkpoints: this task changed nothing, or checkpoints were off"), markup=False)
    return 0


def cmd_rewind(ctx, args, console) -> int:
    from .rewind import RewindError, list_checkpoints, rewind, undo

    if args.list:
        cps = list_checkpoints(ctx, args.task_id)
        for c in cps:
            when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(c["at"]))
            console.print(f"--at {c['event']}  step {c['step']}  {when}  {(c['sha'] or '-')[:10]}  {c['entries']} ledger entries")
        if not cps:
            console.print(_without_checkpoints(ctx, args.task_id, "this task has no checkpoints"), markup=False)
        return 0 if cps else 1
    try:
        out = undo(ctx, args.task_id) if args.undo else rewind(ctx, args.task_id, args.step, args.what, args.at)
    except RewindError as e:
        console.print(str(e), style="red")
        return 1
    if args.undo:
        console.print("files put back as they were before the last rewind"
                      + ("; to get back what was there until now, run rewind --undo again" if out["undo"] else ""))
    else:
        console.print(f"rewound {args.task_id} to step {out['step']} ({out['what']}); "
                      f"paused, continue with: bucephalus run {args.task_id}")
    if out["kept"]:
        console.print(f"left as they are, because they could not be saved or replaced: {', '.join(out['kept'])}", markup=False)
    if out["missing"]:
        console.print(f"not brought back, because the checkpoint could not hold them: {', '.join(out['missing'])}", markup=False)
    return 0


EXIT_PLAN_REQUIRED, EXIT_PARKED = 3, 4


def cmd_exec(ctx, args, console) -> int:
    from .. import stream
    from ..control.events import to_client_event

    jsonl = args.output_format == "stream-json"
    task = None
    seen = [-1]

    def emit(obj: dict) -> None:
        if jsonl:
            sys.stdout.write(json_line(obj) + chr(10))
            sys.stdout.flush()

    def flush() -> None:
        for e in ctx.log.events(task.id, since_seq=seen[0]):
            seen[0] = e["seq"]
            ce = to_client_event(e)
            if ce:
                emit({"type": ce["event"], "seq": ce["seq"], "data": ce["data"]})

    def on_live(kind: str, data: dict) -> None:
        emit({"type": f"live.{kind}", "data": data})
        if kind == "notice" and not jsonl:
            print(clean(data["text"]), file=sys.stderr)
        if kind in ("waiting", "step"):
            flush()

    def done(status: str, code: int, answer=None, **extra) -> int:
        flush()
        if isinstance(answer, dict) and set(answer) == {"answer"}:
            answer = answer["answer"]
        text = answer if isinstance(answer, str) else (json.dumps(answer, indent=2) if answer is not None else "")
        emit({"type": "result", "task_id": task.id, "status": status, "exit_code": code,
              "answer": answer, **extra})
        if not jsonl:
            if text:
                print(clean(text))
            if code:
                print(clean(status + "".join(f" {k}={v}" for k, v in extra.items() if v)), file=sys.stderr)
        return code

    try:
        task = create_task(
            ctx.conn, ctx.log,
            TaskContract(goal=args.goal, success_criterion=args.criterion, artifact_scope=args.scope or []),
            Budget(usd=ctx.config.limits.default_task_budget_usd if args.usd is None else args.usd,
                   seconds=args.seconds or ctx.config.limits.default_task_budget_seconds))
        emit({"type": "task.created", "task_id": task.id})
        if ctx.config.autonomy.plan_required:
            plan = draft_plan(ctx, task)
            flush()
            if not args.approve_plan:
                return done("plan_required", EXIT_PLAN_REQUIRED, plan_id=plan.id,
                            next=f"bucephalus approve {task.id} {plan.id} && bucephalus run {task.id}")
            approve_plan(ctx, task, plan)
            print(clean("approved this plan (--approve-plan):" + chr(10) + plan.render()), file=sys.stderr)
            flush()
        unsubscribe = stream.subscribe(task.id, on_live)
        try:
            result = run_task(ctx, task.id)
        finally:
            unsubscribe()
        if result.status == "paused":
            allow = f"bucephalus approvals --decide {result.approval_id} --yes && " if result.approval_id else ""
            return done("paused", EXIT_PARKED, approval_id=result.approval_id, reason=result.reason,
                        next=f"{allow}bucephalus run {task.id}")
        ok = is_done(result.status)
        return done(result.status, 0 if ok else 2, result.answer, steps=result.steps)
    except Exception as e:  # noqa: BLE001
        if task is None:
            emit({"type": "error", "error": f"{type(e).__name__}: {e}"})
        else:
            emit({"type": "error", "task_id": task.id, "error": f"{type(e).__name__}: {e}"})
        print(clean(f"{type(e).__name__}: {e}"), file=sys.stderr)
        return 1


def cmd_isolation_setup(ctx, args, console) -> int:
    from .isolate import IsolationUnavailable, setup

    try:
        image = setup(Path(args.rootfs))
    except IsolationUnavailable as e:
        console.print(str(e), style="red")
        return 1
    console.print(f"base image ready: {image}")
    return 0


def register(sub) -> None:
    sy = sub.add_parser("say", help="tell a running task something; it arrives as your words at its next step")
    sy.add_argument("task_id")
    sy.add_argument("text", nargs="+")
    sy.set_defaults(fn=cmd_say)

    st = sub.add_parser("steer", help="correct a running task (forks; never mutates)")
    st.add_argument("task_id")
    st.add_argument("correction")
    st.set_defaults(fn=cmd_steer)

    ex = sub.add_parser("exec", help="run one task headless (exit 0 done, 2 not done, 3 plan needed, 4 parked)")
    ex.add_argument("goal")
    ex.add_argument("--scope", nargs="*")
    ex.add_argument("--criterion", default="always_pass")
    ex.add_argument("--usd", type=float)
    ex.add_argument("--seconds", type=int)
    ex.add_argument("--output-format", choices=["text", "stream-json"], default="text")
    ex.add_argument("--approve-plan", action="store_true",
                    help="your approval of the plan it drafts; without it exec stops at the plan")
    ex.set_defaults(fn=cmd_exec)

    df = sub.add_parser("diff", help="what each step of a task changed, from its checkpoints")
    df.add_argument("task_id")
    df.add_argument("--step", type=int)
    df.set_defaults(fn=cmd_diff)

    rw = sub.add_parser("rewind", help="put a task's files, conversation or both back to a step")
    rw.add_argument("task_id")
    rw.add_argument("--list", action="store_true", help="list the checkpoints")
    which = rw.add_mutually_exclusive_group()
    which.add_argument("--step", type=int, help="default: the latest checkpoint")
    which.add_argument("--at", type=int, metavar="NUMBER", help="the checkpoint with this number in --list")
    rw.add_argument("--what", choices=["code", "conversation", "both"], default="both")
    rw.add_argument("--undo", action="store_true", help="put the files back as before the last rewind")
    rw.set_defaults(fn=cmd_rewind)

    iso = sub.add_parser("isolation", help="a throwaway WSL2 distro per run, for code Bucephalus did not write")
    isub = iso.add_subparsers(dest="isolation_cmd", required=True)
    iss = isub.add_parser("setup", help="build the base image once from an Alpine minirootfs you downloaded")
    iss.add_argument("rootfs", help="alpine-minirootfs-<version>-x86_64.tar.gz")
    iss.set_defaults(fn=cmd_isolation_setup)
