# ruff: noqa: F811
from __future__ import annotations

import json
import shutil
import time

import pytest
from conftest import child_asks

from agent.control import webhooks
from agent.execute.loop import turn
from agent.github import intake, repair, runner
from agent.github.client import GitHubUnreachable
from agent.kernel.tasks import load_task
from agent.runlock import task_lock
from test_github_intake import FakeGh, comment, gh_ctx, issue, sign, tasks  # noqa: F401
from test_github_repair import PASS, Ran, fake_fix, judge_says, opened, review, worktree  # noqa: F401
from test_github_safety import PollGh, assigned

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
FINAL = '<final>{"answer": "ok"}</final>'


def nth(n, actor="alice"):
    p = issue(actor=actor)
    p["issue"] = {**p["issue"], "number": n}
    return p


def told(ctx):
    return [json.loads(r[0])["text"] for r in ctx.conn.execute(
        "SELECT detail_json FROM notifications WHERE kind IN ('retry','github.trouble') ORDER BY created_at, rowid")]


def status(ctx, tid):
    return load_task(ctx.conn, tid).status.value


def start(ctx, n, gh=None):
    gh = gh or FakeGh({"alice": "write", "carol": "write"})
    return [intake.handle(ctx, gh, "issues", f"d{i}", nth(i)) for i in range(1, n + 1)], gh


def breaks(monkeypatch, bad):
    real, ran = turn._work, []

    def work(ctx, task, retry):
        ran.append(task.id)
        if task.id == bad:
            raise RuntimeError("the model file is broken")
        return real(ctx, task, retry)

    monkeypatch.setattr(turn, "_work", work)
    return ran


def test_a_task_that_always_fails_is_retried_up_to_the_limit_and_the_next_one_runs(gh_ctx, monkeypatch):
    (a, b), gh = start(gh_ctx, 2)
    gh_ctx.backends["cloud"].queue(FINAL)
    ran = breaks(monkeypatch, a["task_id"])
    runner.run_pending(gh_ctx, gh)
    assert status(gh_ctx, b["task_id"]) == "done", "the second task waits behind the first"
    runner.run_pending(gh_ctx, gh)
    assert ran.count(a["task_id"]) == 1, "a retry waits first"
    for _ in range(6):
        runner.run_pending(gh_ctx, gh, hurry=True)
    limit = gh_ctx.config.limits.max_retries
    assert ran.count(a["task_id"]) == limit + 1 and status(gh_ctx, a["task_id"]) == "failed"
    said = [t for t in told(gh_ctx) if "broken" in t]
    assert len(said) == limit + 1 and "retry 1 of 3" in said[0] and "not tried again" in said[-1]


def test_a_retry_comes_after_a_growing_wait(gh_ctx, monkeypatch):
    (a,), gh = start(gh_ctx, 1)
    ran = breaks(monkeypatch, a["task_id"])
    runner.run_pending(gh_ctx, gh)
    now = time.time() + runner.grown(1) + 1
    monkeypatch.setattr(runner.time, "time", lambda: now)
    runner.run_pending(gh_ctx, gh)
    assert len(ran) == 2


def test_a_plan_that_cannot_be_drafted_does_not_stop_the_next_one(gh_ctx, monkeypatch):
    from agent.plan import planner

    gh_ctx.config.github.mode = "plan"
    assert gh_ctx.config.github.policy.plan_first
    (a, b), gh = start(gh_ctx, 2)
    asked = []

    def draft(ctx, task):
        asked.append(task.id)
        if task.id == a["task_id"]:
            raise RuntimeError("no plan came back")

    monkeypatch.setattr(planner, "draft_plan", draft)
    for _ in range(6):
        runner.run_pending(gh_ctx, gh, hurry=True)
    assert asked.count(b["task_id"]) == 1 and asked.count(a["task_id"]) == gh_ctx.config.limits.max_retries + 1
    assert len([t for t in told(gh_ctx) if "no plan came back" in t]) == gh_ctx.config.limits.max_retries + 1


def test_a_task_whose_record_does_not_verify_is_told_and_never_retried(gh_ctx, monkeypatch):
    from agent.kernel.integrity import IntegrityError

    (a, b), gh = start(gh_ctx, 2)
    gh_ctx.backends["cloud"].queue(FINAL)
    monkeypatch.setattr(turn, "resume", lambda conn, tid, *r: (_ for _ in ()).throw(IntegrityError("chain broken"))
                        if tid == a["task_id"] else None)
    for _ in range(3):
        runner.run_pending(gh_ctx, gh, hurry=True)
    assert status(gh_ctx, b["task_id"]) == "done"
    assert len([t for t in told(gh_ctx) if "chain broken" in t]) == 1


def test_a_repair_round_whose_check_breaks_is_tried_again(opened, monkeypatch):
    ctx, tid, gh = opened
    judge_says(ctx, PASS)
    intake.handle(ctx, gh, "pull_request_review_comment", "r1", review(tid))
    ran = fake_fix(monkeypatch)
    real, calls = repair.finish_round, []
    monkeypatch.setattr(repair, "finish_round", lambda *a: (calls.append(1), real(*a) if len(calls) > 1 else 1 / 0)[1])
    runner.run_pending(ctx, gh, run_isolated=lambda w, a, *, timeout_s: Ran(0, "ok"))
    assert repair.round_open(ctx.log, tid) and status(ctx, tid) == "failed"
    assert intake.handle(ctx, gh, "pull_request_review_comment", "r2", review(tid, "and this"))["action"] == "joined"
    runner.run_pending(ctx, gh, run_isolated=lambda w, a, *, timeout_s: Ran(0, "ok"), hurry=True)
    assert ran == [tid, tid] and not repair.round_open(ctx.log, tid)


def test_an_event_that_finds_the_queue_full_is_kept_and_started_later(gh_ctx):
    out, gh = start(gh_ctx, 8)
    assert [o["action"] for o in out] == ["task"] * 5 + ["kept"] * 3
    assert len([t for t in told(gh_ctx) if "kept" in t]) == 1, "said once"
    assert intake.handle(gh_ctx, gh, "issues", "d6", nth(6))["action"] == "duplicate"
    gh_ctx.conn.execute("UPDATE tasks SET status='done'")
    runner.run_pending(gh_ctx, gh)
    goals = [load_task(gh_ctx.conn, t).contract.goal for (t,) in tasks(gh_ctx)]
    assert [f"o/r#{n}," in " ".join(goals) for n in (6, 7, 8)] == [True] * 3 and len(goals) == 8
    runner.run_pending(gh_ctx, gh)
    assert len(tasks(gh_ctx)) == 8


def test_a_polled_event_is_kept_even_when_a_flood_pushes_it_off_the_list(gh_ctx):
    start(gh_ctx, 5)
    g = PollGh({"o/r": [[assigned(77, number=6)]]})
    p = runner.Poller(gh_ctx, g)
    p.once()
    g.pages["o/r"] = [[]]
    p.once()
    gh_ctx.conn.execute("UPDATE tasks SET status='done'")
    runner.run_pending(gh_ctx, g)
    assert len(tasks(gh_ctx)) == 6


def test_a_flood_takes_no_room_from_the_events_of_the_owner(gh_ctx):
    intake.allow(gh_ctx.conn, "carol", "trigger")
    _, gh = start(gh_ctx, 5)
    for i in range(30):
        intake.handle(gh_ctx, gh, "issue_comment", f"s{i}", comment("@bucephalus-bot do it", actor=f"stranger{i}"))
    assert gh_ctx.conn.execute("SELECT COUNT(*) FROM github_kept").fetchone()[0] == 0, "nothing of a stranger is kept"
    for i in range(intake.KEPT_EACH):
        assert intake.handle(gh_ctx, gh, "issues", f"c{i}", nth(100 + i, actor="carol"))["action"] == "kept"
    with pytest.raises(GitHubUnreachable, match="carol"):
        intake.handle(gh_ctx, gh, "issues", "c-more", nth(999, actor="carol"))
    assert intake.handle(gh_ctx, gh, "issues", "o1", nth(6))["action"] == "kept"


def test_a_webhook_beyond_the_bound_is_answered_with_an_error_so_it_can_come_again(gh_ctx, monkeypatch):
    monkeypatch.setattr(intake, "KEPT_EACH", 0)
    _, gh = start(gh_ctx, 5)
    out = webhooks.create(gh_ctx, "gh", "github events", "work", kind="github")
    body = json.dumps(nth(6)).encode()
    hdr = {"x-github-event": "issues", "x-github-delivery": "w1", "x-hub-signature-256": sign(out["secret"], body)}
    with pytest.raises(webhooks.Refused) as e:
        webhooks.receive_github(gh_ctx, "gh", hdr, body, gh)
    assert e.value.status == 503
    gh_ctx.conn.execute("UPDATE tasks SET status='done'")
    assert webhooks.receive_github(gh_ctx, "gh", hdr, body, gh)["action"] == "task"


def test_a_kept_event_is_checked_again_and_one_that_fails_does_not_hold_the_others(gh_ctx, monkeypatch):
    intake.allow(gh_ctx.conn, "carol", "trigger")
    _, gh = start(gh_ctx, 5)
    for i, actor in ((6, "carol"), (7, "alice"), (8, "alice")):
        assert intake.handle(gh_ctx, gh, "issues", f"d{i}", nth(i, actor=actor))["action"] == "kept"
    intake.deny(gh_ctx.conn, "carol", "trigger")
    gh_ctx.conn.execute("UPDATE tasks SET status='done'")
    real = intake._new_task
    monkeypatch.setattr(intake, "_new_task", lambda ctx, ev, d, *a: (_ for _ in ()).throw(OSError("disk full"))
                        if d == "d7" else real(ctx, ev, d, *a))
    runner.run_pending(gh_ctx, gh)
    live = [t for (t,) in tasks(gh_ctx) if "o/r#8," in load_task(gh_ctx.conn, t).contract.goal]
    assert len(live) == 1 and len([t for t in told(gh_ctx) if "disk full" in t]) == 1
    assert [r[0] for r in gh_ctx.conn.execute("SELECT delivery_id FROM github_kept")] == ["d7"]
    monkeypatch.setattr(intake, "_new_task", real)
    runner.run_pending(gh_ctx, gh)
    assert len(tasks(gh_ctx)) == 6, "it waits before it is tried again"
    runner.run_pending(gh_ctx, gh, hurry=True)
    assert gh_ctx.conn.execute("SELECT COUNT(*) FROM github_kept").fetchone()[0] == 0


def test_a_crash_after_a_kept_event_was_started_starts_it_only_once(gh_ctx, monkeypatch):
    _, gh = start(gh_ctx, 6)
    gh_ctx.conn.execute("UPDATE tasks SET status='done'")
    real = intake._forget_kept
    monkeypatch.setattr(intake, "_forget_kept", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        intake.start_kept(gh_ctx, gh)
    monkeypatch.setattr(intake, "_forget_kept", real)
    intake.start_kept(gh_ctx, gh)
    assert len(tasks(gh_ctx)) == 6
    assert gh_ctx.conn.execute("SELECT COUNT(*) FROM github_kept").fetchone()[0] == 0


def test_the_task_names_every_comment_that_joined_the_round(opened):
    ctx, tid, gh = opened
    for n in (1, 2, 3):
        intake.handle(ctx, gh, "pull_request_review_comment", f"r{n}", review(tid, f"point {n}"))
    t = load_task(ctx.conn, tid)
    for n in (1, 2, 3):
        assert t.contract.goal.count(f"{intake.INBOX}/r{n}.json") == 1
        assert (worktree(ctx, tid) / "work" / intake.INBOX / f"r{n}.json").is_file()
        assert f"point {n}" not in t.contract.goal
    assert t.status.value == "pending" and repair.rounds(ctx.log, tid) == 1


def test_a_comment_joins_its_waiting_round_also_when_the_queue_is_full(opened):
    ctx, tid, gh = opened
    intake.handle(ctx, gh, "pull_request_review_comment", "r1", review(tid))
    start(ctx, 4, gh)
    assert intake.handle(ctx, gh, "pull_request_review_comment", "r2", review(tid, "two"))["action"] == "joined"


def test_a_comment_that_arrives_as_the_round_starts_is_kept_for_the_next_one(opened, monkeypatch):
    ctx, tid, gh = opened
    judge_says(ctx, PASS)
    fake_fix(monkeypatch)
    intake.handle(ctx, gh, "pull_request_review_comment", "r1", review(tid))
    with task_lock(ctx, tid):
        assert intake.handle(ctx, gh, "pull_request_review_comment", "r2", review(tid, "late"))["action"] == "kept"
    ctx.config.github.mode = "auto"
    runner.run_pending(ctx, gh, run_isolated=lambda w, a, *, timeout_s: Ran(0, "ok"))
    assert "r2.json" in load_task(ctx.conn, tid).contract.goal


@pytest.mark.parametrize("depth", [0, 1, 2])
def test_a_github_task_goes_on_when_its_question_or_that_of_its_child_is_answered(gh_ctx, monkeypatch, depth):
    from agent.execute import loop

    [out], gh = start(gh_ctx, 1)
    aid, ran = child_asks(gh_ctx, out["task_id"], depth), []
    monkeypatch.setattr(loop, "run_task", lambda ctx, tid, **k: ran.append(tid) or loop.TaskResult(tid, "done"))
    runner.run_pending(gh_ctx, gh)
    assert ran == [], "nobody has answered yet"
    gh_ctx.resolve_approval(aid, True)
    runner.run_pending(gh_ctx, gh)
    assert ran == [out["task_id"]]


def test_an_answered_task_that_cannot_go_on_is_retried_within_the_limit_not_for_ever(gh_ctx, monkeypatch):
    from agent.execute import loop

    [out], gh = start(gh_ctx, 1)
    gh_ctx.config.limits.max_retries = 2
    gh_ctx.resolve_approval(child_asks(gh_ctx, out["task_id"], 0), True)
    monkeypatch.setattr(loop, "run_task", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    for _ in range(2):
        runner.run_pending(gh_ctx, gh)
    assert status(gh_ctx, out["task_id"]) == "failed" and told(gh_ctx) == [], "it waits before it is tried again"


def test_a_comment_that_arrives_as_the_task_ends_is_kept(opened, monkeypatch):
    ctx, tid, gh = opened
    real = repair.task_lock
    ctx.conn.execute("UPDATE tasks SET status='running' WHERE id=?", (tid,))

    def lock(*a):
        ctx.conn.execute("UPDATE tasks SET status='done' WHERE id=?", (tid,))
        return real(*a)

    monkeypatch.setattr(repair, "task_lock", lock)
    assert intake.handle(ctx, gh, "pull_request_review_comment", "r1", review(tid))["action"] == "kept"
    assert intake.start_kept(ctx, gh)[0]["action"] == "reopened"


def held(ctx):
    return [r[0] for r in ctx.conn.execute("SELECT delivery_id FROM github_kept")]


def test_a_comment_that_arrives_during_a_round_is_kept_for_the_next_one(opened, monkeypatch):
    ctx, tid, gh = opened
    judge_says(ctx, PASS)
    fake_fix(monkeypatch)
    ctx.config.github.mode = "auto"
    intake.handle(ctx, gh, "pull_request_review_comment", "r1", review(tid))
    ctx.conn.execute("UPDATE tasks SET status='running' WHERE id=?", (tid,))
    with task_lock(ctx, tid):
        assert intake.handle(ctx, gh, "pull_request_review_comment", "r2", review(tid, "late"))["action"] == "kept"
        asked = len(gh.calls)
        assert intake.start_kept(ctx, gh) == [] and held(ctx) == ["r2"]
        assert len(gh.calls) == asked, "GitHub is not asked again while the round runs"
    assert len([t for t in told(ctx) if "kept" in t]) == 1
    ctx.conn.execute("UPDATE tasks SET status='pending' WHERE id=?", (tid,))
    iso = lambda w, a, *, timeout_s: Ran(0, "ok")  # noqa: E731
    fake_fix(monkeypatch, text="first\n")
    ctx.conn.execute("UPDATE github_kept SET next_at=?", (time.time() + 60,))
    runner.run_pending(ctx, gh, run_isolated=iso)
    ctx.conn.execute("UPDATE github_kept SET next_at=0")
    fake_fix(monkeypatch, text="second\n")
    runner.run_pending(ctx, gh, run_isolated=iso)
    assert "r2.json" in load_task(ctx.conn, tid).contract.goal and repair.rounds(ctx.log, tid) == 2 and held(ctx) == []


def test_a_comment_during_a_round_that_waits_for_an_answer_is_kept(opened):
    ctx, tid, gh = opened
    intake.handle(ctx, gh, "pull_request_review_comment", "r1", review(tid))
    aid = child_asks(ctx, tid, 0)
    assert intake.handle(ctx, gh, "pull_request_review_comment", "r2", review(tid, "late"))["action"] == "kept"
    intake.start_kept(ctx, gh)
    assert held(ctx) == ["r2"]
    ctx.resolve_approval(aid, True)
    ctx.conn.execute("UPDATE tasks SET status='done' WHERE id=?", (tid,))
    assert intake.start_kept(ctx, gh)[0]["action"] == "reopened" and held(ctx) == []


def test_a_flood_of_comments_during_a_round_stays_within_the_limit_of_its_sender(opened, monkeypatch):
    monkeypatch.setattr(intake, "KEPT_EACH", 1)
    ctx, tid, gh = opened
    child_asks(ctx, tid, 0)
    assert intake.handle(ctx, gh, "pull_request_review_comment", "r1", review(tid))["action"] == "kept"
    with pytest.raises(GitHubUnreachable, match="alice"):
        intake.handle(ctx, gh, "pull_request_review_comment", "r2", review(tid, "two"))


def test_a_comment_for_a_task_that_a_correction_replaced_is_dropped_and_told(opened):
    from agent.kernel.tasks import set_status
    from agent.kernel.types import TaskStatus

    ctx, tid, gh = opened
    set_status(ctx.conn, ctx.log, load_task(ctx.conn, tid), TaskStatus.PAUSED, "superseded by steer")
    out = intake.handle(ctx, gh, "pull_request_review_comment", "r1", review(tid))
    assert out["action"] == "dropped" and "correct" in out["why"]


def left_running(ctx, n=1):
    made, gh = start(ctx, n)
    for m in made:
        ctx.conn.execute("UPDATE tasks SET status='running' WHERE id=?", (m["task_id"],))
    ctx.conn.commit()
    return [m["task_id"] for m in made], gh


def test_a_task_that_ran_when_the_program_stopped_is_taken_up_again_once(gh_ctx):
    [tid], gh = left_running(gh_ctx)
    gh_ctx.backends["cloud"].queue(FINAL)
    with task_lock(gh_ctx, tid):
        assert runner.run_pending(gh_ctx, gh) == [] and status(gh_ctx, tid) == "running", "another program still runs it"
        assert told(gh_ctx) == []
    [out] = runner.run_pending(gh_ctx, gh)
    assert out["task_id"] == tid and status(gh_ctx, tid) == "done"
    assert [t for t in told(gh_ctx) if "retry 1 of" in t and "program stopped" in t]
    assert runner.run_pending(gh_ctx, gh) == []


def test_a_left_task_that_the_other_program_ends_meanwhile_is_not_run_again(gh_ctx, monkeypatch):
    from agent.execute import loop

    [tid], gh = left_running(gh_ctx)
    real = loop.run_task

    def late(ctx, t, **k):
        ctx.conn.execute("UPDATE tasks SET status='failed' WHERE id=?", (t,))
        return real(ctx, t, **k)

    monkeypatch.setattr(loop, "run_task", late)
    assert runner.run_pending(gh_ctx, gh) == [] and status(gh_ctx, tid) == "failed" and told(gh_ctx) == []


@pytest.mark.parametrize("mode", ["auto", "plan"])
def test_a_left_task_without_retries_ends_and_the_user_is_told(gh_ctx, mode):
    [tid], gh = left_running(gh_ctx)
    gh_ctx.config.github.mode = mode
    gh_ctx.config.limits.max_retries = 0
    with task_lock(gh_ctx, tid):
        assert runner.run_pending(gh_ctx, gh) == [] and status(gh_ctx, tid) == "running"
    runner.run_pending(gh_ctx, gh)
    assert status(gh_ctx, tid) == "failed" and any("limits.max_retries" in t for t in told(gh_ctx))
    assert runner.run_pending(gh_ctx, gh, hurry=True) == []
