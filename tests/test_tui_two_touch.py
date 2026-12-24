from __future__ import annotations

import asyncio

from agent.tui.app import BucephalusTUI


def _events(ctx, tid):
    return [e["type"] for e in ctx.log.events(tid)]


def _status(ctx, tid):
    return ctx.conn.execute("SELECT status FROM tasks WHERE id=?", (tid,)).fetchone()[0]


def _steps_run(ctx, tid):
    return [e for e in ctx.log.events(tid) if e["type"] == "model.called"
            and e["payload"].get("purpose") == "step"]


async def _until(pilot, cond, seconds=20.0):
    for _ in range(int(seconds / 0.1)):
        await pilot.pause(0.1)
        if cond():
            return True
    return False


def test_submitting_drafts_a_plan_and_runs_nothing_until_it_is_signed(ctx, workspace):
    async def go():
        app = BucephalusTUI(ctx)
        async with app.run_test(size=(140, 44)) as pilot:
            app.query_one("#goal").value = "summarise work/notes.md"
            await pilot.press("enter")
            assert await _until(pilot, lambda: app.task_id is not None
                                and "plan.drafted" in _events(ctx, app.task_id)), \
                "submitting did not draft a plan"
            tid = app.task_id
            await pilot.pause(1.0)
            assert _status(ctx, tid) == "pending"
            assert not _steps_run(ctx, tid), "a step ran before anyone signed the plan"

            await pilot.press("s")
            assert await _until(pilot, lambda: _status(ctx, tid) == "done", 30), \
                "signing did not run the task"
            assert "plan.approved" in _events(ctx, tid)
    asyncio.run(go())


def test_sending_a_plan_back_records_why_and_runs_nothing(ctx, workspace):
    async def go():
        app = BucephalusTUI(ctx)
        async with app.run_test(size=(140, 44)) as pilot:
            app.query_one("#goal").value = "count the files"
            await pilot.press("enter")
            assert await _until(pilot, lambda: app.task_id is not None
                                and "plan.drafted" in _events(ctx, app.task_id))
            tid = app.task_id
            await pilot.press("b")
            app.query_one("#goal").value = "use a table"
            await pilot.press("enter")
            assert await _until(pilot, lambda: ctx.conn.execute(
                "SELECT status FROM plans WHERE task_id=? ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (tid,)).fetchone()[0] == "rejected")
            assert not _steps_run(ctx, tid)
    asyncio.run(go())


def test_the_status_bar_carries_the_model_and_the_context_meter(ctx, workspace):
    async def go():
        app = BucephalusTUI(ctx)
        async with app.run_test(size=(140, 44)) as pilot:
            await pilot.pause(0.3)
            bar = str(app.query_one("#budget").render())
            assert "mock-cloud" in bar and "ctx" in bar and "ceiling" in bar
    asyncio.run(go())


def test_the_input_and_the_status_bar_are_on_screen(ctx, workspace):
    from textual.widgets import Footer

    async def go():
        app = BucephalusTUI(ctx)
        async with app.run_test(size=(140, 44)) as pilot:
            await pilot.pause(0.3)
            screen = app.screen.region
            footer = app.query_one(Footer).region
            for wid in ("#goal", "#budget"):
                r = app.query_one(wid).region
                assert r.height > 0 and screen.contains_region(r), (wid, r, screen)
                assert r.bottom <= footer.y, (wid, "under the key bar", r, footer)
    asyncio.run(go())


def test_the_side_lists_keep_their_items_when_nothing_changed(ctx, workspace):
    from agent.control import conversations as conv

    conv.create(ctx.conn, "first")
    conv.create(ctx.conn, "second")

    async def go():
        app = BucephalusTUI(ctx)
        async with app.run_test(size=(140, 44)) as pilot:
            await pilot.pause(0.2)
            before = list(app.query_one("#convs").children)
            app.refresh_side()
            await pilot.pause(0.2)
            assert list(app.query_one("#convs").children) == before and len(before) == 2
            conv.create(ctx.conn, "third")
            app.refresh_side()
            await pilot.pause(0.2)
            assert len(app.query_one("#convs").children) == 3
    asyncio.run(go())


def test_closing_the_tui_mid_task_pauses_it_and_waits_for_its_thread(ctx, workspace):
    import threading
    import time

    real = ctx.backends["cloud"]._responder

    def slow(prefix, tail):
        if "You are the planner" not in prefix:
            time.sleep(1.5)
        return real(prefix, tail) if real else '<final>{"answer": "ok"}</final>'

    ctx.backends["cloud"]._responder = slow

    async def go():
        app = BucephalusTUI(ctx)
        async with app.run_test(size=(140, 44)) as pilot:
            app.query_one("#goal").value = "summarise work/notes.md"
            await pilot.press("enter")
            assert await _until(pilot, lambda: app.task_id is not None
                                and "plan.drafted" in _events(ctx, app.task_id))
            await pilot.press("s")
            assert await _until(pilot, lambda: _status(ctx, app.task_id) == "running", 10)
        return app.task_id

    tid = asyncio.run(go())
    assert not [t for t in threading.enumerate() if t.name.startswith("tui-")], "a TUI thread outlived the app"
    assert _status(ctx, tid) in ("paused", "done")


def test_a_timer_tick_after_the_app_closed_touches_no_widget(ctx, workspace):
    async def go():
        app = BucephalusTUI(ctx)
        async with app.run_test(size=(140, 44)) as pilot:
            await pilot.pause(0.2)
        return app

    app = asyncio.run(go())
    app._spin()  # noqa: SLF001
    app.refresh_side()
    app.refresh_budget()


def test_a_budget_refresh_while_the_screen_comes_down_does_nothing(ctx, workspace):
    # on close the screen's widgets go before the app's own unmount, so a timer tick can land in between
    async def go():
        app = BucephalusTUI(ctx)
        async with app.run_test(size=(140, 44)) as pilot:
            await app.query_one("#budget").remove()
            await pilot.pause(0.05)
            app.refresh_budget()

    asyncio.run(go())


def test_allowing_the_request_of_a_delegated_task_runs_the_task_that_waits_for_it(ctx, workspace):
    from conftest import child_asks

    from agent.kernel.tasks import create_task
    from agent.kernel.types import Budget, TaskContract

    parent = create_task(ctx.conn, ctx.log, TaskContract(goal="parent", artifact_scope=["work"]), Budget(usd=1, seconds=60)).id
    child_asks(ctx, parent)
    child = ctx.pending_approvals()[0]["task_id"]
    ctx.config.autonomy.plan_required = False
    ran = []

    async def go():
        app = BucephalusTUI(ctx, child)
        async with app.run_test(size=(140, 44)) as pilot:
            app._run = ran.append
            assert await _until(pilot, lambda: app._asked)
            app.action_allow()
            assert app.task_id == parent, "the task that goes on is the one on screen"
    asyncio.run(go())
    assert child != parent and ran == [parent]


def test_signing_while_sending_back_is_open_ends_the_sending_back(ctx, workspace):
    async def go():
        app = BucephalusTUI(ctx)
        async with app.run_test(size=(140, 44)) as pilot:
            app.query_one("#goal").value = "count the files"
            await pilot.press("enter")
            assert await _until(pilot, lambda: app.plan is not None)
            app._run = lambda tid: None  # a run that has not ended yet
            app.action_send_back()
            app.action_sign()
            first = app.task_id
            app.query_one("#goal").value = "next thing"
            app.query_one("#goal").focus()
            await pilot.press("enter")
            assert await _until(pilot, lambda: app.task_id != first and app.plan is not None), "it is a new request"
    asyncio.run(go())
