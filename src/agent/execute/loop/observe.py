from __future__ import annotations


from ...config import fill_ratio
from ...kernel.types import Taint
from ...ledger.artifacts import project
from ...ledger.semantic_cache import cached_op
from ...security.taint import QUARANTINE_PREFIX
from ...tokens import count_tokens


COMPRESS_PREFIX = """\
You compress tool output. You have no tools and you cannot act.

Keep, character for character: file paths, error messages, identifiers,
version numbers, line numbers, and hashes. Drop everything that does not bear
on the question. Do not paraphrase an error. Do not invent anything.

Output the kept material only. No preamble."""


PAGE_MAX_TOKENS = 4000


def _ceiling_half(ctx) -> int:
    return int(ctx.window_for("cloud") * fill_ratio(ctx.config, ctx) * 0.5)


def _inline_cap(ctx) -> int:
    b = ctx.backends.get("cloud")
    cap = b.cfg.inline_observation_tokens if b else 400
    return max(200, min(cap, _ceiling_half(ctx)))


def page_tokens(ctx) -> int:
    return max(200, min(PAGE_MAX_TOKENS, int(_ceiling_half(ctx) * 0.8)))


def _elision_hint(ctx) -> str:
    return " or search for the lines you need" if "search" in ctx.tools.names() else ""


def condense_observation(ctx, task, text: str, taint: Taint, aid: str) -> tuple[str, str | None]:
    n = count_tokens(text)
    if n <= ctx.config.compress_observations_over_tokens:
        return project(ctx.conn, aid, mode="summary", max_tokens=_inline_cap(ctx), hint=_elision_hint(ctx)), None

    backend = ctx.router.choose("compress_tool_output", task)
    if backend.cfg.trust_tier != "local":
        return project(ctx.conn, aid, mode="summary", max_tokens=_inline_cap(ctx), hint=_elision_hint(ctx)), None

    quarantined = taint == Taint.UNTRUSTED
    prefix = QUARANTINE_PREFIX if quarantined else COMPRESS_PREFIX
    question = f"What in this output bears on: {task.contract.goal}"

    op = f"condense:{'quarantine' if quarantined else 'compress'}:{backend.name}:{backend.cfg.model}:{question}"

    def _summarize() -> dict:
        resp = ctx.call_model(
            task, backend, "compress_tool_output",
            prefix=prefix,
            tail=f"<question>{question}</question>\n<data>\n{text[:60000]}\n</data>",
            tools=None,
            max_tokens=512,
            temperature=0.0,
        )
        return {"text": resp.text}

    try:
        if ctx.config.mechanisms.semantic_cache:
            value, hit = cached_op(ctx.conn, op, text, taint, _summarize)
        else:
            value, hit = _summarize(), False
        summary = value.get("text", "")
    except Exception as e:  # noqa: BLE001
        ctx.log.append(
            task.id, "model.returned",
            {"backend": backend.name, "purpose": "compress_tool_output",
             "error": f"{type(e).__name__}"},
        )
        return project(ctx.conn, aid, mode="summary", max_tokens=_inline_cap(ctx), hint=_elision_hint(ctx)), None

    note = "quarantined summary" if quarantined else "compressed"
    if hit:
        note += ", cached"
    body = (
        f"[{note} by {backend.name}; {n:,} tokens of raw output kept in "
        f'artifact {aid} · expand("{aid}")]\n{summary.strip()}'
    )
    return body, backend.name
