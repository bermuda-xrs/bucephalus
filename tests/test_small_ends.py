from __future__ import annotations

import json
import shutil
import subprocess
import threading

import pytest

from agent.execute.loop.outcome import TaskResult, git_commit
from agent.execute.tools.outward import tool_append_to_outbox
from agent.github.repair import finish_round
from agent.kernel.integrity import _only_writer

PASS = json.dumps({"verdict": "pass", "reasons": [{"check": "always_pass", "why": "ok"}]})

def _log(ctx, kind):
    return ctx.config.resolve_state("runs") / ("promotions.jsonl" if kind == "promo" else "outbox.log")


def _parent_write(ctx, task, kind, marker):
    if kind == "promo":
        ctx.record_promotion("skill-parent", {"name": marker})
    else:
        tool_append_to_outbox(ctx, task, "to", marker)


@pytest.mark.parametrize("kind", ["promo", "outbox"])
def test_a_line_waits_while_another_program_writes_its_own(ctx, task, kind):
    log = _log(ctx, kind)
    log.parent.mkdir(parents=True, exist_ok=True)
    mine = threading.Thread(target=_parent_write, args=(ctx, task, kind, "SECOND"), daemon=True)
    with _only_writer(log.with_name(log.name + ".lock")), log.open("a", encoding="utf-8") as f:
        f.write("FIR")
        f.flush()
        mine.start()
        mine.join(1)
        assert mine.is_alive()
        f.write("ST\n")
    mine.join(30)
    first, second = log.read_text(encoding="utf-8").splitlines()
    assert first == "FIRST" and "SECOND" in second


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
