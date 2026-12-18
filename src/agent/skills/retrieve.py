from __future__ import annotations

from ..kernel.search import find

MAX_SKILLS_IN_PREFIX = 3


def retrieve(ctx, goal: str, k: int = MAX_SKILLS_IN_PREFIX) -> list[dict]:
    return [ctx.skills.load(h.id) for h in find(ctx.skills.conn, goal, layers=("skill",), limit=k)]
