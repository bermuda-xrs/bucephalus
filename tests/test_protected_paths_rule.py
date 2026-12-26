import itertools
import sys
from pathlib import PurePosixPath, PureWindowsPath

import pytest

from agent.kernel.types import Budget, TaskContract
from agent.kernel.tasks import create_task
from agent.security import capabilities as cap

NAMES = ("Work", "work", "WORK", "anchor", "Anchor.", "skills_store", "runs", "RUNS", "runs ", "agent.db", "agent.db-wal",
         "Agent.DB", ".env", ".ENV", "policy.md", "straße", "STRASSE", "İx", "i̇x", "K", "k", "ſ", "s", "a.txt")
STATE = ("runs", "agent.db", "agent.db-wal", "deep/er/state", "straße", "İx", "K", "s", "Work/.git")


def within(p, root):
    try:
        p.relative_to(root)
        return True
    except ValueError:
        return p == root


def spelled_out(p, state):
    if {x.lower() for x in p.parts} & set(cap.PROTECTED_DIRS) or p.name.lower() in cap.PROTECTED_FILES:
        return True
    low = type(p)(str(p).casefold())
    pairs = [(a, b) for s in state for a, b in ((p, s), (low, type(s)(str(s).casefold())))]
    return any(within(a, b) or within(b, a) for a, b in pairs)


@pytest.mark.parametrize("flavour, roots", [(PureWindowsPath, ("C:/r", "c:/R", "D:/r", "//host/share/r", "C:/")),
                                            (PurePosixPath, ("/r", "/R", "/other", "/"))])
def test_a_path_is_protected_exactly_when_the_rule_says_so(flavour, roots):
    state = tuple(flavour(roots[0], s) for s in STATE)
    answers = [0, 0]
    for root in roots:
        for deep in range(3):
            for names in itertools.product(NAMES, repeat=deep):
                p = flavour(root, *names)
                want = spelled_out(p, state)
                answers[want] += 1
                assert cap._protected_at(p, state) == want, p
    assert min(answers) > 100, answers


def test_the_work_for_a_file_does_not_grow_with_the_number_of_protected_paths(ctx, workspace):
    task = create_task(ctx.conn, ctx.log, TaskContract(goal="g", artifact_scope=["work"]), Budget(usd=1, seconds=60))
    state = cap.task_state_paths(ctx, task)

    def calls(state) -> int:
        n = [0]
        cap.is_protected("work/warm.txt", ctx.config.root, state)

        def count(frame, event, arg):
            n[0] += event == "call"

        sys.setprofile(count)
        try:
            for i in range(20):
                assert not cap.is_protected(f"work/f{i}.txt", ctx.config.root, state)
        finally:
            sys.setprofile(None)
        return n[0]

    more = tuple(type(state[0])(ctx.config.root, f"kept{i}") for i in range(100))
    assert calls(state + more) < calls(state) + 20 * 5 * len(more)
