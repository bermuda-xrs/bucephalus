from __future__ import annotations

import copy
import json
import re
from typing import Any

from ...config import fill_ratio
from ... import plan_limit, retries
from ...cost import BudgetStop, _spent, spend_view
from ...models.base import PlanLimit
from ...kernel.events import canonical, sha256_hex
from ...kernel.integrity import IntegrityError, checkpoint, resume
from ...models.ollama import ModelStall
from ...platform import current
from ...kernel.tasks import charge, load_task, set_status
from ...kernel.types import Taint, TaskStatus, TokenUsage
from ...ledger.compact import enforce_ceiling
from ...ledger.entries import LedgerEntry, render_tail, sum_tokens
from ...ledger.prefix import PrefixBuilder, PrefixGuard, system_contract
from ...security.origin import is_channel
from ...skills.store import SkillSetChanged
from ...tokens import Calibration, calibration, count_tokens
from ..say import take as take_messages
from ..tools.spec import say
from ... import stream
from .checks import (EVALUATOR_RETURN, MAX_PAGE_HOLDS, MAX_STOP_BLOCKS, MAX_VERIFY_CONTINUATIONS, READ_FIRST_NOTE,
                     REPEAT_NOTE, UNREAD_PAGES_NOTE, _evaluate, _evaluated, _final_withheld, _first_hold,
                     _must_verify_first, _named, _observed, _page_holds, _stop_blocks, _unread_pages, _verifier,
                     _verify_continuations)
from .dispatch import _changes_something, _release_decided, execute_action
from .notes import (STUCK_HALT, _any_change_since, _changed_since, _error_of, _last_receipt_seq, _stuck_patterns,
                    _update_carry, _update_progress, _warn_if_stuck, _with_checklist)
from .outcome import TaskPaused, TaskResult, _final_sweep, _verify, finish, is_done, not_started, set_paused
from .protocol import (ParsedAction, _canonical, _envelope, _fetch_body, _needs_body, _tool_list, _was_cut,
                       parse_action)
from .session import _checkpoint, _restore_park_seed, _session_boundary, _write_park_seed


def _verified_state(ctx, task_id: str) -> dict:
    head = ctx.log.head(task_id)
    anchored = ctx.anchor.latest_chain(task_id)
    state = "none" if not anchored else ("matched" if anchored == head else "behind")
    return {"head": head[:16] if head else None, "anchor": state}


def run_task(ctx, task_id: str, due=None) -> TaskResult:
    from ...plan.board import by_hand, is_board, run_board, try_again
    from ...runlock import task_lock

    with task_lock(ctx, task_id):
        if due is not None and not due():
            return TaskResult(task_id, "not_due")
        task, started = load_task(ctx.conn, task_id), False
        if (refused := not_started(ctx, task)) is not None:
            return refused
        try:
            board = is_board(ctx, task_id)
            retry = retries.failed_before(ctx, task, board)
            if board and retry is not None and retry.n <= retry.limit and (stuck := try_again(ctx, task_id)):
                return TaskResult(task_id, "retry_limit", reason=retries.refuse(ctx, task, retry, stuck))
            if retry is not None and not retries.begin(ctx, task, retry):
                return TaskResult(task_id, "retry_limit", reason=retries.shown(ctx, task_id)[-1])
            if board:
                started = True
                return run_board(ctx, task_id)
            with by_hand(ctx, task):
                started = True
                return _run_task(ctx, task_id, retry)
        except IntegrityError:
            if not started:  # a run that started has set its own end
                _halt(ctx, task)
            raise


def open_run(ctx, task) -> None:
    try:
        resume(ctx.conn, task.id, ctx.log, ctx.anchor)
    except IntegrityError:
        _halt(ctx, task)
        raise
    ctx.log.append(task.id, "integrity.verified", _verified_state(ctx, task.id))
    set_status(ctx.conn, ctx.log, task, TaskStatus.RUNNING)
    checkpoint(ctx.log, ctx.anchor, task.id)


def _halt(ctx, task) -> None:
    set_status(ctx.conn, ctx.log, task, TaskStatus.FAILED, "integrity_halt")


def _run_task(ctx, task_id: str, retry: retries.Retry | None = None) -> TaskResult:
    task = load_task(ctx.conn, task_id)
    task.charged_to = current.awake_seconds()
    try:
        return _work(ctx, task, retry)
    except Exception as e:
        # the ways out below can fail too, and a task nobody runs must not stay "running"
        if load_task(ctx.conn, task.id).status == TaskStatus.RUNNING:
            ctx.log.append(task.id, "task.crashed", {"error": f"{type(e).__name__}: {e}"})
            charge(ctx.conn, ctx.log, task)
            set_status(ctx.conn, ctx.log, task, TaskStatus.FAILED,
                       "integrity_halt" if isinstance(e, IntegrityError) else "crashed")
        raise


def _work(ctx, task, retry: retries.Retry | None) -> TaskResult:
    open_run(ctx, task)

    entries: list[LedgerEntry] = []
    best_answer: Any = None
    best_score: float = -1.0
    score_history: list[float] = []
    failed: dict[str, int] = {}  # answer text -> last receipt seq when it failed
    seen: dict[str, int] = {}
    history: list[dict] = []
    warned: set = set()

    try:
        from ..mcp import attach
        from ...plan.board import LeaseLost, keep_lease
        from ...plan.planner import observe_survey

        _check_window(ctx, task)
        stable = ctx.config.mechanisms.prefix_stability
        guard = PrefixGuard() if stable else None
        skills = ctx.freeze_skills(task)
        memory = ctx.freeze_memory(task.id)
        notes = ctx.freeze_project_notes(task)
        exe = ctx.backends.get("cloud")
        cal = calibration(ctx.conn, "cloud", exe.cfg.model) if exe else Calibration()
        ctx.log.append(task.id, "tokens.calibration",
                       {"backend": "cloud", "model": exe.cfg.model if exe else None,
                        "n": cal.n, "slope": round(cal.slope, 4),
                        "intercept": round(cal.intercept, 1), "fitted": cal.fitted})
        observe_survey(ctx, task)
        entries.extend(ctx.seed_entries(task))
        plan = ctx.approved_plan(task)
        attach(ctx, task)
        if plan is not None:
            from ...plan.planner import verify_plan_pin

            plan = verify_plan_pin(ctx, task)
        entries.extend(_restore_park_seed(ctx, task, entries))
        if retry is not None:
            entries.extend(retries.entries(ctx, task, retry))
        entries.extend(_release_decided(ctx, task, lambda step: _checkpoint(ctx, task, step, entries, only_if_changed=True)))

        for step in range(ctx.config.limits.max_steps):
            entries.extend(take_messages(ctx, task, step))
            exe = ctx.backends.get("cloud")
            if exe is not None and exe.cfg.on("stuck_patterns"):
                _stuck_patterns(ctx, task, entries, history, warned, step)
            charge(ctx.conn, ctx.log, task)
            if task.budget.exhausted():
                return _final_sweep(ctx, task, "budget_exhausted",
                                    best_answer, step)
            if load_task(ctx.conn, task.id).status == TaskStatus.PAUSED:
                raise TaskPaused(None, "human requested")
            keep_lease(ctx, task)

            if plan is not None:
                from ...plan.planner import verify_plan_pin

                plan = verify_plan_pin(ctx, task)

            if not stable:
                skills = ctx.freeze_skills(task)
                memory = ctx._snapshot_memory(task.id)  # noqa: SLF001
            builder = PrefixBuilder(
                system_contract(ctx.code_as_action, compact=_compact(ctx)),
                skills,
                json.loads(task.contract.model_dump_json()),
                tool_manual=say(ctx, ctx.tools.manual()),
                memory=memory,
                project_notes=notes,
            )
            if guard is not None:
                guard.check(builder, task.id)
            prefix = builder.build()

            window = ctx.window_for("cloud")
            action = enforce_ceiling(
                *cal.apply(count_tokens(prefix), sum_tokens(entries)),
                window,
                fill_ratio(ctx.config, ctx),
            )
            if ctx.config.compaction_probe_step == step and action != "compact":
                ctx.log.append(task.id, "compaction.skipped",
                               {"where": "probe", "step": step,
                                "real_action": action,
                                "prefix_tokens": count_tokens(prefix),
                                "tail_tokens": sum_tokens(entries),
                                "reason": "synthetic boundary forced here; the "
                                          "real ceiling was not crossed"})
                action = "compact"
            if action == "compact" and not ctx.config.mechanisms.compaction:
                ctx.log.append(task.id, "compaction.skipped",
                               {"where": "session_boundary", "step": step,
                                "prefix_tokens": count_tokens(prefix),
                                "tail_tokens": sum_tokens(entries),
                                "window": window,
                                "fill_ratio": fill_ratio(ctx.config, ctx),
                                "reason": "compaction ablated (G1 arm)"})
            elif action == "compact":
                entries = _session_boundary(ctx, task, entries, window, step, plan, memory, builder, prefix)
            elif action == "delegate":
                entries = ctx.handle_overflow_by_delegation(task, entries)

            tail = render_tail(entries)
            backend = ctx.router.choose("step", task, step)

            tail, step_schema = _envelope(ctx, backend, tail, _final_withheld(ctx, task, backend, step),
                                          observed=_observed(ctx, task))
            ctx.log.append(
                task.id,
                "model.called",
                {
                    "backend": backend.name,
                    "purpose": "step",
                    "step": step,
                    "prefix_fp": builder.fingerprint(),
                    "est_input_tokens": count_tokens(prefix) + count_tokens(tail),
                },
            )

            stream.publish(task.id, "waiting", {"step": step,
                                                "backend": backend.name})
            payer = _within_money(ctx, task, backend, count_tokens(prefix) + count_tokens(tail))
            resp = ctx.call_model(
                task, payer, "step",
                prefix=prefix,
                tail=tail,
                tools=_tool_list(ctx, backend),
                max_tokens=payer.default_max_tokens(),
                temperature=0.0,
                schema=step_schema,
                on_chunk=stream.token_sink(task.id),
            )
            stream.publish(task.id, "step", {
                "step": step, "backend": backend.name,
                "output_tokens": resp.usage.output_tokens,
                **spend_view(ctx.conn, task.id),
                "spent_seconds": round(task.budget.spent_seconds, 1),
                "budget_usd": task.budget.usd,
                "budget_seconds": task.budget.seconds,
            })
            ctx.log.append(
                task.id,
                "model.returned",
                {"backend": backend.name, "output_tokens": resp.usage.output_tokens},
            )

            parsed = _lost_call(ctx, resp) or _canonical(ctx, backend, parse_action(resp.text), resp.text)
            if _needs_body(ctx, backend, parsed):
                payer = _within_money(ctx, task, backend, count_tokens(prefix) + count_tokens(tail))
                parsed = _fetch_body(ctx, task, payer, prefix, tail, parsed, step)
            if parsed.thought or parsed.carry:
                ctx.log.append(task.id, "model.thought", {"step": step, "thought": parsed.thought, "carry": parsed.carry})
            if parsed.carry and backend.cfg.requires_carry:
                _update_carry(ctx, task, entries, parsed.carry)
            history.append({"key": sha256_hex(canonical({"k": parsed.kind, "t": parsed.tool, "a": parsed.args})),
                            "tool": parsed.tool, "ran": False, "error": None})

            repeats = 0
            if ctx.config.mechanisms.stuck_detection and parsed.kind != "final":
                key = sha256_hex(canonical({"k": parsed.kind, "t": parsed.tool, "a": parsed.args,
                                            "r": parsed.raw if parsed.kind == "none" else ""}))
                seen[key] = repeats = seen.get(key, 0) + 1
                if repeats >= STUCK_HALT:
                    ctx.log.append(task.id, "stuck.detected",
                                   {"step": step, "kind": parsed.kind, "tool": parsed.tool, "repeats": repeats})
                    return _final_sweep(ctx, task, "stuck", best_answer, step + 1)

            if parsed.kind == "final" and backend.cfg.requires_observation and not _observed(ctx, task):
                ctx.log.append(task.id, "read_first.held", {"step": step})
                entries.append(LedgerEntry.observation(READ_FIRST_NOTE, taint=Taint.TRUSTED, label="read-first"))
                continue

            if parsed.kind == "final" and (note := _first_hold(ctx, task, backend, step)) is not None:
                entries.append(LedgerEntry.observation(say(ctx, note), taint=Taint.TRUSTED, label="first-hold"))
                continue

            if parsed.kind == "final" and backend.cfg.requires_all_pages and _page_holds(ctx, task) < MAX_PAGE_HOLDS:
                unread = _unread_pages(ctx, task)
                if unread:
                    n = _page_holds(ctx, task) + 1
                    ctx.log.append(task.id, "pages.unread_held",
                                   {"step": step, "n": n, "unread": {k: v[1] for k, v in unread.items()}})
                    entries.append(LedgerEntry.observation(
                        say(ctx, UNREAD_PAGES_NOTE.format(unread=_named(unread), left=MAX_PAGE_HOLDS - n)),
                        taint=Taint.TRUSTED, label="unread-pages"))
                    continue

            if parsed.kind == "final" and _must_verify_first(ctx, task):
                n = _verify_continuations(ctx, task) + 1
                ctx.log.append(task.id, "verify.continued", {"step": step, "n": n})
                entries.append(LedgerEntry.observation(say(ctx,
                    "You changed files but have not run a test, lint or the program since. Run one now "
                    "with " + _verifier(ctx) + ", or answer again if none applies (" + str(MAX_VERIFY_CONTINUATIONS - n)
                    + " reminder(s) left)."), taint=Taint.TRUSTED, label="verify-before-stop"))
                continue

            if parsed.kind == "final" and ctx.config.hooks.stop and _stop_blocks(ctx, task) < MAX_STOP_BLOCKS:
                from ..hooks import run_hooks

                answer = parsed.payload if isinstance(parsed.payload, str) else json.dumps(parsed.payload)
                held, why = run_hooks(ctx, task, "stop", answer=answer)
                if not held:
                    ctx.log.append(task.id, "hook.stop_blocked", {"step": step, "why": why[:300]})
                    ctx.taint_tracker(task.id).observe(why, Taint.UNTRUSTED)
                    entries.append(LedgerEntry.observation(
                        "A stop hook configured by the user held your answer back:" + chr(10) + why
                        + chr(10) + "Deal with that, then answer again.", taint=Taint.UNTRUSTED, label="hook"))
                    continue

            if parsed.kind == "final" and backend.cfg.evaluator_pass and not _evaluated(ctx, task):
                why = _evaluate(ctx, task, backend, parsed, step)
                if why:
                    ctx.taint_tracker(task.id).observe(why, Taint.UNTRUSTED)
                    entries.append(LedgerEntry.observation(EVALUATOR_RETURN.format(why=why), taint=Taint.UNTRUSTED,
                                                           label="evaluator"))
                    continue

            if parsed.kind == "final":
                result = parsed.payload
                artifact_text = (
                    result if isinstance(result, str) else json.dumps(result, indent=2)
                )
                ok, report = _verify(ctx, task, artifact_text)
                if ok:
                    return finish(ctx, task, "done", answer=result, steps=step + 1)

                note = ""
                if backend.cfg.on("repeat_note"):
                    same = failed.get(artifact_text)
                    if same is not None and not _any_change_since(ctx, task, same):
                        note = chr(10) + REPEAT_NOTE
                    failed[artifact_text] = _last_receipt_seq(ctx, task)

                if report.score > best_score:
                    best_score, best_answer = report.score, result
                score_history.append(best_score)

                if len(score_history) >= 3 and (
                    max(score_history[-3:]) - min(score_history[-3:]) < 1e-9
                ):
                    return finish(ctx, task, "plateau", answer=best_answer,
                                  steps=step + 1)

                # a check can quote a page or a program's output; under a held-out grader the words are only ours
                taint = Taint.TRUSTED if ctx.config.grader_held_out else Taint.UNTRUSTED
                feedback = ctx.mesh.feedback_for_model(report)
                ctx.taint_tracker(task.id).observe(feedback, taint)
                entries.append(LedgerEntry.observation(feedback + note, taint=taint, label="verifier"))

                if plan is not None:
                    from ...plan.deviation import on_deviation, running_step

                    at = running_step(ctx, task, plan)
                    dev = on_deviation(ctx, task, plan, at.id if at else "1", report.observation)
                    if dev.action == "park_for_replan":
                        _write_park_seed(ctx, task, entries)
                        return finish(ctx, task, "needs_replan", answer=best_answer,
                                      steps=step + 1)
                continue

            if parsed.kind == "none":
                entries.append(
                    LedgerEntry.observation(
                        parsed.error, taint=Taint.TRUSTED, label="parser"
                    )
                )
                _warn_if_stuck(ctx, task, entries, step, repeats, parsed)
                continue

            if _changes_something(ctx, parsed):
                _checkpoint(ctx, task, step, entries)
            seq0 = _last_receipt_seq(ctx, task)
            obs = execute_action(ctx, task, parsed, step, plan)
            entries.append(obs)
            history[-1].update(ran=True, error=_error_of(obs))
            if backend.cfg.progress_file and step >= 2:
                _update_progress(ctx, task, entries, step)
            if _changed_since(ctx, task, seq0):
                seen.clear()
            else:
                _warn_if_stuck(ctx, task, entries, step, repeats, parsed)
            if parsed.tool == "update_plan" and ctx.log.has(task.id, "tool.receipt", since=seq0, match={"ok": True}):
                entries = _with_checklist(ctx, task, entries, parsed.args)

        return _final_sweep(ctx, task, "max_steps", best_answer,
                            ctx.config.limits.max_steps)

    except IntegrityError:
        charge(ctx.conn, ctx.log, task)
        set_status(ctx.conn, ctx.log, task, TaskStatus.FAILED, "integrity_halt")
        raise

    except SkillSetChanged:
        charge(ctx.conn, ctx.log, task)
        set_status(ctx.conn, ctx.log, task, TaskStatus.FAILED, "skill_set_changed")
        raise

    except BudgetStop as e:
        ctx.log.append(task.id, "budget.stopped", {"error": str(e)})
        try:
            return _final_sweep(ctx, task, "budget_exhausted", best_answer, 0)
        except BudgetStop:
            return finish(ctx, task, "budget_exhausted", answer=best_answer)

    except TaskPaused as p:
        return _park(ctx, task, entries, p)

    except LeaseLost as e:
        charge(ctx.conn, ctx.log, task)
        set_status(ctx.conn, ctx.log, task, TaskStatus.HALTED, "lease_lost")
        return TaskResult(task.id, "lease_lost", reason=str(e))

    except PlanLimit as e:
        return _park(ctx, task, entries,
                     TaskPaused(plan_limit.ask_switch(ctx, task, e.backend, str(e)), f"plan limit on {e.backend}"))

    except ModelStall as e:
        ctx.log.append(task.id, "task.model_stalled",
                       {"error": f"{type(e).__name__}: {e}",
                        "observed_tok_s": e.observed_rate,
                        "median_tok_s": e.median_rate})

        swept = _final_sweep(ctx, task, "model_stalled", best_answer, 0)
        if is_done(swept.status):
            return swept

        raise

    except Exception as e:  # noqa: BLE001
        ctx.log.append(task.id, "task.crashed",
                       {"error": f"{type(e).__name__}: {e}"})
        return _final_sweep(ctx, task, "crashed", best_answer, 0)


MIN_ANSWER = 4096  # thinking is spent from the same allowance, so less would give cut or empty answers


def _within_money(ctx, task, backend, prompt_tokens: int):
    # only a task from outside: one of the user's own may end a little over its budget rather than with a cut answer
    b = plan_limit.route(ctx, backend)
    if not is_channel(ctx.task_origin(task.id)) or b.cfg.billing != "api" or b.price.estimated or not b.price.output:
        return backend
    spent, cap = _spent(ctx, task.id)
    prompt = b.price.of(TokenUsage(input_tokens=prompt_tokens))
    per_token = (b.price.of(TokenUsage(input_tokens=prompt_tokens, output_tokens=1_000_000)) - prompt) / 1e6
    room = max(MIN_ANSWER, int((cap - spent - prompt) / per_token))
    if room >= b.cfg.max_output_tokens:
        return backend
    # a backend asks for its own max_output_tokens, whatever the call says
    b = copy.copy(b)
    b.cfg = b.cfg.model_copy(update={"max_output_tokens": room})
    return b


CALL_CUT = ("Your reply reached the output limit before its tool call{tool} was complete. Nothing was written or run. Send a "
            "smaller call: a short first part of a long text or program now, then add the rest with further calls.")
CALL_BROKEN = ("The arguments of your tool call{tool} did not arrive whole. Nothing was written or run. Send the call again "
               "with complete arguments.")
_CALL_RX = re.compile(r'<action\s+tool="|<code>|"kind"\s*:\s*"(?:action|code)"')


def _lost_call(ctx, resp) -> ParsedAction | None:
    parsed = parse_action(resp.text)
    if not resp.lost_call and not (parsed.kind == "none" and _was_cut(resp) and _CALL_RX.search(resp.text)):
        return None
    tool = f" to {parsed.tool}" if parsed.tool else ""
    # the same raw text each time, so that a model whose every call is cut is stopped as stuck
    return ParsedAction("none", raw=f"lost call{tool}",
                        error=say(ctx, (CALL_BROKEN if resp.lost_call == "broken" else CALL_CUT).format(tool=tool)))


def _park(ctx, task, entries, p: TaskPaused) -> TaskResult:
    charge(ctx.conn, ctx.log, task)
    _write_park_seed(ctx, task, entries)
    reason = set_paused(ctx, task, p.reason)
    checkpoint(ctx.log, ctx.anchor, task.id)
    return TaskResult(task.id, "paused", reason=reason, approval_id=p.approval_id)


def _compact(ctx) -> bool:
    b = ctx.backends.get("cloud")
    return bool(b and b.cfg.on("compact_prompt"))


def _check_window(ctx, task) -> None:
    from ...models import local

    b = ctx.backends.get("cloud")
    endpoint = local.server_of(b.cfg) if b else None
    if not endpoint:
        return
    st = local.status(endpoint)
    if not st.get("up"):
        return
    warn = local.window_warning(st.get("loaded") or [], b.cfg.model, b.cfg.budgeted_window)
    if warn:
        ctx.log.append(task.id, "model.window_short", warn)
