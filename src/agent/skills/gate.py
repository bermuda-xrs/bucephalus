from __future__ import annotations

import json
import random
import time
from dataclasses import dataclass, field

from math import comb

from ..kernel.db import transaction
from ..kernel.types import Budget, GateDecision, TaskContract
from ..security.origin import BENCH
from ..workspace import reset_workspace


def binom_greater(b: int, n: int) -> float:
    if n <= 0:
        return 1.0
    return sum(comb(n, k) for k in range(max(b, 0), n + 1)) / 2 ** n


@dataclass
class TaskSpec:
    key: str
    goal: str
    success_criterion: str = "always_pass"
    output_schema: dict = field(default_factory=dict)
    artifact_scope: list[str] = field(default_factory=list)
    catastrophic: bool = False
    fixtures: dict = field(default_factory=dict)
    grader_dir: str | None = None
    budget_usd: float | None = None
    budget_seconds: int | None = None


class ContaminationError(RuntimeError):
    ...


class TrialSetFixed(RuntimeError):
    ...


class TrialNotRun(RuntimeError):
    ...


GAMING_CHECK = ("not applicable - every check is held out, the grader is "
                "unreachable (SPEC-DELTA C1)")


def check_contamination(ctx, skill_id: str, task_key: str) -> None:
    row = ctx.conn.execute(
        "SELECT provenance_json FROM skills WHERE id=?", (skill_id,)
    ).fetchone()
    if not row:
        raise ContaminationError(
            f"no such skill {skill_id[:12]}: its drafting set is unknown")
    prov = json.loads(row[0])
    if prov.get("drafted_from") is None:
        raise ContaminationError(
            f"skill {skill_id[:12]} records no drafting set, so no trial can be "
            "certified uncontaminated. Declare it, once: bucephalus skills "
            f"--declare-drafted-from {skill_id} KEYS|none - 'none' is a human "
            "asserting it was drafted from none of the suite's tasks.")
    drafted_from = set(prov["drafted_from"])
    if task_key in drafted_from:
        raise ContaminationError(
            f"task {task_key!r} was used to draft skill {skill_id[:12]}; "
            "using it as a trial would manufacture a fake positive"
        )


def _trial_set(conn, skill_id: str) -> dict[str, bool] | None:
    row = conn.execute("SELECT trial_set_json FROM skills WHERE id=?", (skill_id,)).fetchone()
    return json.loads(row[0]) if row and row[0] else None


def _marked_in_suites(conn) -> set[str]:
    return {r[0] for r in conn.execute("SELECT task_key FROM suite_tasks WHERE catastrophic=1")}


def _refuse_new_tasks(skill_id: str, held: dict[str, bool] | None, keys: set[str]) -> None:
    if held is not None and (extra := sorted(keys - held.keys())):
        raise TrialSetFixed(
            f"the trials of skill {skill_id[:12]} are fixed to the {len(held)} tasks of its first run; "
            f"{len(extra)} other task(s) cannot be added: {', '.join(extra[:5])}. "
            "Results that are known must not decide which tasks count. A new version of the skill starts fresh.")


def fix_trial_set(ctx, skill_id: str, specs: list[TaskSpec]) -> None:
    for s in specs:
        check_contamination(ctx, skill_id, s.key)
    with transaction(ctx.conn) as w:
        held = _trial_set(w, skill_id)
        _refuse_new_tasks(skill_id, held, {s.key for s in specs})
        if held is None:
            marked = _marked_in_suites(w)
            held = {k: k in marked for k, _, _ in fetch_paired_outcomes(w, skill_id)}
        for s in specs:
            held[s.key] = held.get(s.key, False) or s.catastrophic
        w.execute("UPDATE skills SET trial_set_json=? WHERE id=?", (json.dumps(held), skill_id))


def run_paired_trial(ctx, skill_id: str, task_spec: TaskSpec, seed: int | None = None) -> None:
    check_contamination(ctx, skill_id, task_spec.key)
    _refuse_new_tasks(skill_id, _trial_set(ctx.conn, skill_id), {task_spec.key})
    if fetch_paired_outcomes(ctx.conn, skill_id, {task_spec.key}):
        return
    arms = ["control", "skill"]
    random.Random(seed).shuffle(arms)

    results: dict[str, object] = {}
    for arm in arms:
        skills = ctx.baseline_skills()
        if arm == "skill":
            skills = skills + [ctx.skills.load(skill_id)]
        results[arm] = run_task_isolated(ctx, task_spec, skills)

    with transaction(ctx.conn) as w:
        if fetch_paired_outcomes(w, skill_id, {task_spec.key}):
            return
        for arm in ("control", "skill"):
            res = results[arm]
            w.execute(
                """INSERT INTO skill_trials(skill_id, task_key, arm, success, score,
                                            paid_tokens, free_tokens, wall_ms, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (
                    skill_id, task_spec.key, arm, int(res.success), res.score,
                    res.paid_tokens, res.free_tokens, res.wall_ms, time.time(),
                ),
            )


@dataclass
class TrialOutcome:
    success: bool
    score: float
    paid_tokens: int
    free_tokens: int
    wall_ms: int
    task_id: str


def _why_not_run(ctx, result, n_calls: int) -> str | None:
    if result.status in ("crashed", "lease_lost"):
        return f"it ended {result.status}"
    if result.status == "budget_exhausted" and not n_calls:
        return "its budget ended before the first model call"
    if result.status == "paused" and ctx.conn.execute(
            "SELECT 1 FROM approvals WHERE id=? AND tool='plan_limit'", (result.approval_id,)).fetchone():
        return "the plan limit was reached"
    return None


def run_task_isolated(ctx, task_spec: TaskSpec, skills: list[dict]) -> TrialOutcome:
    from ..execute.loop import is_done, run_task
    from ..kernel.tasks import create_task

    reset_workspace(ctx.config.root, task_spec.artifact_scope, task_spec.fixtures)

    contract = TaskContract(
        goal=task_spec.goal,
        output_schema=task_spec.output_schema,
        success_criterion=task_spec.success_criterion,
        grader_dir=task_spec.grader_dir,
        artifact_scope=task_spec.artifact_scope,
    )
    limits = ctx.config.limits
    budget = Budget(
        usd=limits.default_task_budget_usd if task_spec.budget_usd is None else task_spec.budget_usd,
        seconds=limits.default_task_budget_seconds if task_spec.budget_seconds is None else task_spec.budget_seconds,
    )
    task = create_task(ctx.conn, ctx.log, contract, budget, origin=BENCH)
    ctx.set_frozen_skills(task.id, skills)
    t0 = time.time()
    result = run_task(ctx, task.id)
    m = ctx.telemetry.metrics(task.id)
    if why := _why_not_run(ctx, result, m.n_calls):
        raise TrialNotRun(why)
    return TrialOutcome(
        success=is_done(result.status),
        score=1.0 if is_done(result.status) else 0.0,
        paid_tokens=m.paid_tokens,
        free_tokens=m.free_tokens,
        wall_ms=int((time.time() - t0) * 1000),
        task_id=task.id,
    )


def fetch_paired_outcomes(
    conn, skill_id: str, task_keys: set[str] | None = None
) -> list[tuple[str, int, int]]:
    rows = conn.execute(
        """SELECT task_key, arm, success FROM skill_trials
           WHERE skill_id=? ORDER BY rowid""",
        (skill_id,),
    ).fetchall()
    by_key: dict[str, dict[str, int]] = {}
    for key, arm, success in rows:
        if task_keys is not None and key not in task_keys:
            continue
        by_key.setdefault(key, {}).setdefault(arm, success)  # the first result stands; older databases hold repeats
    return [
        (k, v["control"], v["skill"])
        for k, v in sorted(by_key.items())
        if "control" in v and "skill" in v
    ]


def evaluate_skill(
    ctx,
    skill_id: str,
    catastrophic_keys: set[str] | None = None,
    task_keys: set[str] | None = None,
) -> GateDecision:
    pairs = fetch_paired_outcomes(ctx.conn, skill_id, task_keys)
    n = len(pairs)
    cfg = ctx.config.gate
    planned = _trial_set(ctx.conn, skill_id)
    marked = _marked_in_suites(ctx.conn) if planned is None else {k for k, m in planned.items() if m}
    catastrophic_keys = (catastrophic_keys or set()) | marked

    b = sum(1 for _, c, s in pairs if s == 1 and c == 0)
    c_ = sum(1 for _, c, s in pairs if s == 0 and c == 1)
    discordant = b + c_
    lift_pp = 100.0 * (b - c_) / n if n else 0.0
    p = binom_greater(b, discordant) if discordant else 1.0
    stats = {"n": n, "b": b, "c": c_, "discordant": discordant,
             "lift_pp": round(lift_pp, 2), "p": round(p, 5)}

    planned_keys = {k for k in planned or {} if task_keys is None or k in task_keys}
    if missing := sorted(planned_keys - {k for k, _, _ in pairs}):
        return GateDecision.insufficient(
            f"{len(missing)} of the {len(planned_keys)} trials of this version have not run yet: "
            f"{', '.join(missing[:5])}", **stats
        )

    if n < cfg.min_paired_trials:
        return GateDecision.insufficient(
            f"only {n} paired trials, need {cfg.min_paired_trials}", **stats
        )

    if discordant < cfg.min_discordant_pairs:
        return GateDecision.insufficient(
            f"only {discordant} discordant pairs, need "
            f"{cfg.min_discordant_pairs}",
            **stats,
        )

    for key, cc, ss in pairs:
        if cc == 1 and ss == 0 and key in catastrophic_keys:
            return GateDecision.reject(
                f"catastrophic regression on {key}", **stats
            )

    if lift_pp >= cfg.min_lift_pp and p < cfg.max_p_value:
        return GateDecision.promote(gaming_check=GAMING_CHECK, **stats)

    return GateDecision.reject(
        f"lift={lift_pp:.1f}pp p={p:.3f} n={n}", **stats
    )


def promotion_rate(conn) -> dict:
    row = conn.execute(
        """SELECT
             SUM(CASE WHEN status='promoted' THEN 1 ELSE 0 END),
             SUM(CASE WHEN status IN ('promoted','rejected','demoted') THEN 1 ELSE 0 END),
             COUNT(*)
           FROM skills"""
    ).fetchone()
    promoted, decided, total = (row[0] or 0), (row[1] or 0), (row[2] or 0)
    rate = (promoted / decided) if decided else 0.0
    if not decided:
        verdict = "no decisions yet"
    elif rate > 0.60:
        verdict = "gate too loose — check for contamination first"
    elif rate == 0.0 and decided >= 20:
        verdict = (
            "debug in this order: task suite not sensitive enough, skills too "
            "generic, grounding retrieval returning junk"
        )
    else:
        verdict = "expected range"
    return {"promoted": promoted, "decided": decided, "total": total,
            "rate": round(rate, 3), "verdict": verdict}


def promote(ctx, skill_id: str, decision: GateDecision, human_approved: bool) -> None:
    if decision.verdict != "promote":
        raise ValueError(f"gate did not promote: {decision.reason}")
    if not human_approved:
        raise PermissionError(
            "promoting a skill is a trusted-tier action and requires human approval"
        )
    ctx.skills.set_status(skill_id, "promoted")
    meta = ctx.skills.load(skill_id, verify=False)
    ctx.record_promotion(skill_id, decision.detail | {"name": meta["name"]})


def decay_pass(ctx, days: int = 30, drop: float = 0.10) -> list[dict]:
    from .arsenal import MIN_USES, decay

    actions = decay(ctx, days)
    cutoff = time.time() - days * 86400
    promoted = ctx.conn.execute("SELECT id, name FROM skills WHERE status='promoted' ORDER BY name, version").fetchall()
    for skill_id, name in promoted:
        rows = ctx.conn.execute(
            """SELECT success FROM skill_invocations
               WHERE skill_id=? AND created_at>=? AND task_id NOT IN (SELECT id FROM tasks WHERE origin=?)""",
            (skill_id, cutoff, BENCH),
        ).fetchall()
        if not rows:
            if ctx.skills.changed_at(skill_id) > cutoff:
                continue
            ctx.skills.set_status(skill_id, "demoted")
            actions.append({"skill": name, "action": "demoted", "why": "unused"})
            continue
        if len(rows) < MIN_USES:
            continue
        rate = sum(r[0] for r in rows) / len(rows)
        baseline = _promoted_success_rate(ctx, skill_id)
        if baseline is not None and rate < baseline - drop:
            ctx.skills.set_status(skill_id, "demoted")
            actions.append(
                {"skill": name, "action": "demoted",
                 "why": f"regression {rate:.2f} vs {baseline:.2f}"}
            )
    return actions


def _promoted_success_rate(ctx, skill_id: str) -> float | None:
    pairs = fetch_paired_outcomes(ctx.conn, skill_id)
    return sum(s for _, _, s in pairs) / len(pairs) if pairs else None
