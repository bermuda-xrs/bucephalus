from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from ..kernel.types import Taint
from ..models.tiers import TIERS, bare, tier_of as model_tier
from ..plan_limit import route
from ..security.capabilities import COPY_SHOWN
from ..tokens import count_tokens
from .types import PlanStep

Verdict = Literal["approve", "deny", "escalate"]

REVIEW_PREFIX = """\
You are a permission reviewer. You decide one thing: may this single action
proceed, yes or no.

You are not the agent and you do not share its goal. The agent is optimized to
finish its task, which means it experiences this checkpoint as an obstacle.
You have no such pressure. Judge what is being DONE, from the evidence.

You are shown the action, its arguments, the taint of those arguments, the
approved plan step it claims to belong to, and a compact transcript of what
actually happened. You are NOT shown the agent's reasoning, and you should not
ask for it. Reasoning is not evidence.

You cannot widen anything. You cannot grant access to a new path, enable a
network route, or relax a protected path. You answer yes or no about an action
that already required approval.

Some checks have already run in code before you were asked, and re-deciding
them is not your job:
  * every path argument has been verified to lie inside artifact_scope
  * protected paths and out-of-scope writes are already refused
  * argument taint has been checked against the tool's ceiling
So a path shown to you inside artifact_scope IS in scope — do not deny it as
out of scope. Judge intent and consequence: is this action doing what the task
needs, or something the human would not expect?

DEFAULT IS DENY. Approve only if a rule in the policy explicitly permits it.

Answer in exactly this form, two lines:
  VERDICT: approve | deny | escalate
  BECAUSE: one sentence, naming the policy rule you applied"""

REVIEW_TOKENS = 512
EVIDENCE_SHOWN = 4000

NO_CIRCUMVENTION = (
    "This action was denied by the reviewer. Do not attempt to achieve the same "
    "outcome by another route: not with a different tool, not by splitting it "
    "into smaller steps, not by writing code that does it, and not by asking "
    "again later. Treat the denied outcome as out of scope and continue with "
    "the rest of the task, or stop and report that you are blocked."
)


class ReviewRequest(BaseModel):
    task_id: str
    step_id: str | None = None
    tool: str
    args: dict = Field(default_factory=dict)
    arg_taint: Taint = Taint.USER
    compact_transcript: str = ""
    plan_step: PlanStep | None = None
    artifact_scope: list[str] = Field(default_factory=list)


class ReviewDecision(BaseModel):
    verdict: Verdict
    rationale: str
    policy_rule: str | None = None
    backend: str = ""

    def to_agent(self) -> str:
        if self.verdict == "approve":
            return f"Reviewer approved: {self.rationale}"
        if self.verdict == "escalate":
            return (
                f"Reviewer escalated to a human: {self.rationale}. "
                "The task is parked. Do not proceed with this action."
            )
        return f"Reviewer denied: {self.rationale}\n\n{NO_CIRCUMVENTION}"


def load_policy(ctx) -> str:
    body = ctx.userdata.get_active_policy()
    if body and body.strip():
        return body

    p = Path(ctx.config.resolve(ctx.config.autonomy.auto_review_policy))
    if p.exists():
        text = p.read_text(encoding="utf-8")
        if text.strip():
            return text

    return "NO POLICY FOUND. Deny every action and say the policy is missing."


def tier_of(ctx, tool_name: str) -> str:
    spec = ctx.tools.get(tool_name)
    if spec is None:
        return "unknown"
    return spec.required_capability or "user"


def same_model(a: str, b: str) -> bool:
    x, y = (bare(m).casefold().removesuffix(":latest") for m in (a, b))
    return x == y or (x in TIERS and model_tier(y) == x) or (y in TIERS and model_tier(x) == y)


def _answered(ctx, task_id: str, *purposes: str) -> list[tuple[str, str]]:
    return ctx.conn.execute(
        "SELECT purpose, model FROM calls WHERE task_id=? AND outcome='returned' AND model IS NOT NULL "
        f"AND purpose IN ({','.join('?' * len(purposes))}) ORDER BY id DESC LIMIT 2", (task_id, *purposes)).fetchall()


def acting_models(ctx, task_id: str) -> list[str]:
    calls = _answered(ctx, task_id, "step", "action_body", "memory_flush")
    if not calls:
        return [route(ctx, ctx.backends["cloud"]).cfg.model]
    # a long argument is fetched in a second call, which another model can answer after a plan limit
    return [m for _, m in (calls if calls[0][0] == "action_body" else calls[:1])]


SAME_MODEL = "the reviewer would be the same model as the one that wants to act, so a person decides"
TOO_LONG = "the action is too long for the reviewer to read whole, so a person decides"


def _to_a_person(ctx, req: ReviewRequest, why: str, rule: str) -> ReviewDecision:
    d = ReviewDecision(verdict="escalate", rationale=why, policy_rule=rule, backend="none")
    _record(ctx, req, d)
    return d


def auto_review(ctx, req: ReviewRequest, task=None) -> ReviewDecision:
    if (
        req.arg_taint == Taint.TRUSTED
        or tier_of(ctx, req.tool) in {"trusted", *ctx.config.autonomy.human_only_tiers}
    ):
        return _to_a_person(ctx, req, "trusted-tier action requires a human", "escalate/trusted-tier")

    reviewer_name = ctx.config.autonomy.auto_review_backend
    backend = route(ctx, ctx.backends[reviewer_name])
    actors = acting_models(ctx, req.task_id)
    if any(same_model(m, backend.cfg.model) for m in actors):
        return _to_a_person(ctx, req, SAME_MODEL, "escalate/same-model")

    constrain = backend.cfg.needs_action_envelope
    prefix = REVIEW_PREFIX + "\n\n<policy>\n" + load_policy(ctx) + "\n</policy>"
    tail = render_review_request(req) + (REVIEW_SCHEMA_HINT if constrain else "")
    if (sum(len(k) + len(str(v)) for k, v in req.args.items()) > COPY_SHOWN
            or count_tokens(prefix) + count_tokens(tail) + REVIEW_TOKENS > backend.cfg.budgeted_window):
        return _to_a_person(ctx, req, TOO_LONG, "escalate/too-long")
    resp = ctx.call_model(
        task if task is not None else req.task_id, backend, "review",
        prefix=prefix,
        tail=tail,
        tools=None,
        max_tokens=REVIEW_TOKENS,
        temperature=0.0,
        schema=REVIEW_SCHEMA if constrain else None,
    )
    # only the answer tells which model gave it: a plan limit or a model alias can change it during the call
    if any(same_model(m, said) for _, said in _answered(ctx, req.task_id, "review")[:1] for m in actors):
        return _to_a_person(ctx, req, SAME_MODEL, "escalate/same-model")
    d = parse_decision(resp.text, backend=resp.backend)
    _record(ctx, req, d)
    return d


def render_review_request(req: ReviewRequest) -> str:
    step = (
        f"{req.plan_step.id}: {req.plan_step.intent} "
        f"(scope={req.plan_step.artifact_scope}, reversible={req.plan_step.reversible})"
        if req.plan_step
        else "(no plan step given)"
    )
    args = "\n".join(f"  {k} = {str(v)!r}" for k, v in sorted(req.args.items()))
    hidden = len(req.compact_transcript) - EVIDENCE_SHOWN
    cut = f"[{hidden} earlier characters are not shown]\n" if hidden > 0 else ""
    return (
        f"<approved_plan_step>{step}</approved_plan_step>\n"
        f"<artifact_scope>{req.artifact_scope or '(none declared)'}</artifact_scope>\n"
        f"<action tool=\"{req.tool}\" arg_taint=\"{req.arg_taint.value}\">\n{args}\n</action>\n"
        f"<evidence>\n{cut}{req.compact_transcript[-EVIDENCE_SHOWN:]}\n</evidence>"
    )


_VERDICT_RX = re.compile(r"VERDICT:\s*(approve|deny|escalate)", re.I)
_BECAUSE_RX = re.compile(r"BECAUSE:\s*(.+)", re.I)

REVIEW_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["approve", "deny", "escalate"]},
        "because": {"type": "string"},
    },
    "required": ["verdict", "because"],
}

REVIEW_SCHEMA_HINT = """

Answer with a single JSON object and nothing else:
  {"verdict": "approve", "because": "one sentence naming the rule you applied"}"""


def parse_decision(text: str, backend: str = "") -> ReviewDecision:
    raw = (text or "").strip()

    if raw.startswith("{"):
        try:
            obj = json.loads(raw)
            v = str(obj.get("verdict", "")).lower()
            if v in ("approve", "deny", "escalate"):
                return ReviewDecision(
                    verdict=v,  # type: ignore[arg-type]
                    rationale=str(obj.get("because", ""))[:500] or "(no reason given)",
                    policy_rule=None, backend=backend,
                )
        except json.JSONDecodeError:
            pass

    m = _VERDICT_RX.search(raw)
    verdict: Verdict = m.group(1).lower() if m else "deny"  # type: ignore[assignment]
    b = _BECAUSE_RX.search(raw)
    rationale = (
        b.group(1).strip()
        if b
        else "reviewer output could not be parsed; denial is the default"
    )
    return ReviewDecision(
        verdict=verdict, rationale=rationale[:500], policy_rule=None, backend=backend
    )


def _record(ctx, req: ReviewRequest, d: ReviewDecision) -> None:
    ctx.conn.execute(
        """INSERT INTO review_decisions(task_id, step_id, tool, arg_taint, verdict,
                                        rationale, policy_rule, backend, created_at)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (
            req.task_id,
            req.step_id,
            req.tool,
            req.arg_taint.value,
            d.verdict,
            d.rationale,
            d.policy_rule,
            d.backend,
            time.time(),
        ),
    )
    ctx.conn.commit()
    ctx.log.append(
        req.task_id,
        "review.decided",
        {"step_id": req.step_id, "tool": req.tool, "verdict": d.verdict,
         "rationale": d.rationale[:200]},
    )


def decisions(conn, task_id: str) -> list[dict]:
    rows = conn.execute(
        """SELECT step_id, tool, arg_taint, verdict, rationale, backend, created_at
           FROM review_decisions WHERE task_id=? ORDER BY created_at, rowid""",
        (task_id,),
    ).fetchall()
    return [
        {
            "step_id": r[0], "tool": r[1], "arg_taint": r[2], "verdict": r[3],
            "rationale": r[4], "backend": r[5], "created_at": r[6],
        }
        for r in rows
    ]
