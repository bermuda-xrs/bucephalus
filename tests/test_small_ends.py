from __future__ import annotations

import json
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from agent.execute.loop.outcome import TaskResult, git_commit
from agent.execute.tools.outward import tool_append_to_outbox
from agent.github.repair import finish_round

SRC = str(Path(__file__).resolve().parents[1] / "src")
PASS = json.dumps({"verdict": "pass", "reasons": [{"check": "always_pass", "why": "ok"}]})

CHILD = r"""
import io, sys
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, sys.argv[1])
kind, root, marker = sys.argv[2], Path(sys.argv[3]), sys.argv[4]
orig = io.TextIOWrapper.write

def write(self, s):
    if isinstance(s, str) and marker in s and len(s) > 8:
        orig(self, s[:8])
        self.flush()
        print("writing", flush=True)
        sys.stdin.readline()
        orig(self, s[8:])
        return len(s)
    return orig(self, s)

io.TextIOWrapper.write = write
ctx = SimpleNamespace(config=SimpleNamespace(resolve_state=lambda name: root / name))
try:
    if kind == "promo":
        from agent.context import AgentContext
        AgentContext.record_promotion(ctx, "skill-child", {"name": marker})
    else:
        from agent.execute.tools.outward import tool_append_to_outbox
        tool_append_to_outbox(ctx, SimpleNamespace(id="t-child"), "to", marker)
except Exception as e:
    print("error", type(e).__name__, e, flush=True)
    raise
"""


def _log(ctx, kind):
    return ctx.config.resolve_state("runs") / ("promotions.jsonl" if kind == "promo" else "outbox.log")


def _parent_write(ctx, task, kind, marker):
    if kind == "promo":
        ctx.record_promotion("skill-parent", {"name": marker})
    else:
        tool_append_to_outbox(ctx, task, "to", marker)


@pytest.mark.parametrize("kind", ["promo", "outbox"])
def test_two_programs_that_write_at_once_leave_whole_lines(ctx, task, kind):
    child_mark, parent_mark = "CHILD-LINE-MARKER", "PARENT-LINE-MARKER"
    root = ctx.config.state_dir or ctx.config.root
    kid = subprocess.Popen(
        [sys.executable, "-c", CHILD, SRC, kind, str(root), child_mark],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    got = kid.stdout.readline().strip()
    assert got == "writing", (got, kid.stderr.read() if kid.poll() is not None else "")
    err = []

    def write_parent():
        try:
            _parent_write(ctx, task, kind, parent_mark)
            err.append(None)
        except Exception as e:
            err.append(e)

    mine = threading.Thread(target=write_parent)
    mine.start()
    mine.join(1)
    assert mine.is_alive(), "two programs were inside the log at the same time"
    kid.communicate("go\n")
    mine.join(60)
    assert not mine.is_alive() and err == [None]
    lines = [ln for ln in _log(ctx, kind).read_text(encoding="utf-8").splitlines() if ln]
    assert len(lines) == 2
    joined = "\n".join(lines)
    assert child_mark in joined and parent_mark in joined
    for ln in lines:
        assert (child_mark in ln) ^ (parent_mark in ln)
        if kind == "promo":
            json.loads(ln)


def _repo(ctx, workspace):
    root = workspace.parent
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@example.invalid")
    _git(root, "config", "user.name", "t")
    (workspace / "base.txt").write_text("base\n", encoding="utf-8")
    _git(root, "add", "work/base.txt")
    _git(root, "commit", "-q", "-m", "base")
    ctx.config.git_mode = True
    return root


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_only_a_repair_round_leaves_out_the_commit_that_changes_nothing(ctx, task, workspace):
    root = _repo(ctx, workspace)
    assert git_commit(ctx, task, empty=False) is None
    assert "bucephalus/" not in _git(root, "branch", "--list")
    assert not ctx.log.has(task.id, "git.committed", "git.skipped")
    assert git_commit(ctx, task) and "bucephalus/" in _git(root, "branch", "--list")


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_a_repair_round_that_changes_no_file_is_nothing_to_commit(ctx, task, workspace):
    root = _repo(ctx, workspace)
    ctx.log.append(task.id, "github.repair", {
        "round": 1, "kind": "comment", "delivery": "d", "actor": "alice", "branch": f"bucephalus/{task.id}",
    })
    ctx.backends["cloud"].queue(PASS)
    head = _git(root, "rev-parse", "HEAD")
    got = finish_round(ctx, task, TaskResult(task.id, "done", answer="ok"), None)
    assert got == {"round": 1, "repair": "nothing to commit"}
    assert _git(root, "rev-parse", "HEAD") == head
    assert "bucephalus/" not in _git(root, "branch", "--list")
    row = json.loads(ctx.conn.execute(
        "SELECT payload_json FROM events WHERE task_id=? AND type='github.repaired'", (task.id,),
    ).fetchone()[0])
    assert row["result"] == "nothing to commit" and row["sha"] is None
    assert not ctx.log.has(task.id, "git.committed")
    assert not ctx.log.has(task.id, "git.skipped")
    note = json.loads(ctx.conn.execute(
        "SELECT detail_json FROM notifications WHERE kind='github.repair' AND task_id=?", (task.id,),
    ).fetchone()[0])
    assert "nothing to commit" in note["result"]


def _git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=True).stdout.strip()
