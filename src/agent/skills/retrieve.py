from __future__ import annotations

from ..github.notify import plain
from ..kernel.search import find
from ..retries import notice
from .store import SkillIntegrityError

MAX_SKILLS_IN_PREFIX = 3


def retrieve(ctx, goal: str, k: int = MAX_SKILLS_IN_PREFIX, task_id: str | None = None) -> list[dict]:
    out = []
    for h in find(ctx.skills.conn, goal, layers=("skill",), limit=k):
        try:
            out.append(ctx.skills.load(h.id))
        except SkillIntegrityError as e:
            name = ctx.conn.execute("SELECT name FROM skills WHERE id=?", (h.id,)).fetchone()[0]
            notice(ctx, task_id, "skill.trouble", {"skill": h.id, "text": (
                f"The skill {plain(name, 80)!r} was left out and the task goes on without it: {e}. To use it again, "
                "restore its SKILL.md, or delete that file so that the copy in the database is used.")})
    return out
