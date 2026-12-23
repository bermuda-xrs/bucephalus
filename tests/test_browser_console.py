import json
import re
from pathlib import Path

import pytest

from agent.kernel.types import Budget, Taint, TaskContract

pytestmark = pytest.mark.xdist_group("browser")
ROOT = Path(__file__).resolve().parents[1]
PANES = re.findall(r'data-pane="(\w+)"', (ROOT / "src/agent/control/ui.html").read_text(encoding="utf-8"))


def _reads(page, act):
    seen = []
    page.on("request", lambda r: seen.append(r.url))
    act()
    return seen


def _plan(ctx, tid):
    from agent.kernel.tasks import load_task
    from agent.plan.planner import draft_plan

    ctx.backends["cloud"].queue(json.dumps({"objective": "the plan", "steps": [
        {"id": "1", "intent": "do it", "success_criterion": "always_pass", "artifact_scope": ["work"]}]}))
    return draft_plan(ctx, load_task(ctx.conn, tid))


# ---- every page and every kind of task opens

def test_every_page_in_the_menu_opens(console, ctx):
    from agent import retries, schedule

    _, tid = console.conversation("a finished task")
    waiting = console.task("write a file")
    console.park(waiting)
    schedule.add(ctx.conn, "0 9 * * 1", TaskContract(goal="weekly", artifact_scope=["work"]), Budget(usd=1.0, seconds=60), anchor=ctx.anchor)
    ctx.memory.write("memory", "the user likes short reports", Taint.USER)
    retries.tell(ctx, tid, "The task", 1, "it crashed")
    console.open()
    assert len(PANES) >= 20
    for name in dict.fromkeys(PANES):
        console.pane(name)
        shown = console.text("#ccBody")
        assert shown.strip() and not re.search(r"\bundefined\b|\bNaN\b|\[object ", shown), f"{name}: {shown[:800]}"


@pytest.mark.parametrize("loose", [False, True])
@pytest.mark.parametrize("status, word", [("done", "all done"), ("running", "Pause"), ("paused", "Resume"), ("failed", "Failed")])
def test_a_task_in_any_state_opens(console, status, word, loose):
    if loose:
        tid = console.task("look at this", status)
        word = "Done" if status == "done" else word
    else:
        _, tid = console.conversation("look at this", run=status == "done")
        if status != "done":
            console.set(tid, status)
    console.open(task=tid)
    console.page.wait_for_selector(f"#t-{tid}")
    console.shows("look at this")
    console.shows(word)


def test_a_parked_task_shows_its_question(console):
    _, tid = console.conversation("write a file", run=False)
    console.park(tid)
    console.open(task=tid)
    console.page.get_by_role("button", name=re.compile("Allow")).first.wait_for()


# ---- B1

def test_a_running_task_outside_a_conversation_is_not_reopened(console):
    tid = console.task("still going", "running")
    console.open(task=tid)
    console.page.wait_for_selector(f"#t-{tid}")
    console.pane("settings")
    seen = _reads(console.page, lambda: console.page.wait_for_timeout(5000))
    assert not [u for u in seen if u.endswith("/stream")]
    assert console.page.locator("#control").is_visible()


def test_a_task_outside_a_conversation_still_updates(console):
    tid = console.task("still going", "running")
    console.open(task=tid)
    console.page.wait_for_selector(f"#t-{tid}")
    console.page.wait_for_timeout(500)
    console.set(tid, "failed", "stuck")
    console.shows("Failed")


# ---- B2

@pytest.fixture
def edited(console, ctx, workspace):
    (workspace / "a.txt").write_text("before\n", encoding="utf-8")
    one, two = console.task("first task", "done"), console.task("second task", "done")
    console.open()
    console.pane("files")
    page = console.page
    page.locator(".task-list").get_by_text("first task").click()
    page.locator("#treePg").get_by_text("a.txt").click()
    console.until("S.ide.tab === 'work/a.txt'")
    page.evaluate("ideEdit('work/a.txt')")
    page.locator("#editText").fill("my unsaved work")
    return console, one, two


@pytest.mark.parametrize("leave", [False, True])
def test_unsaved_edits_are_asked_about_before_another_task_opens(edited, leave):
    console, one, two = edited
    asked = []
    console.page.on("dialog", lambda d: (asked.append(d.message), d.accept() if leave else d.dismiss()))
    console.page.locator(".task-list").get_by_text("second task").click()
    console.page.wait_for_timeout(300)
    assert len(asked) == 1 and "a.txt" in asked[0]
    assert console.page.evaluate("S.ide.task") == (two if leave else one)
    if not leave:
        assert console.page.locator("#editText").input_value() == "my unsaved work"


def test_closing_the_tab_asks_when_a_file_is_not_saved(edited):
    console, *_ = edited
    ask = "(() => { const e = new Event('beforeunload', {cancelable: true}); window.dispatchEvent(e); return e.defaultPrevented; })()"
    assert console.page.evaluate(ask) is True
    console.page.evaluate("S.ide.tabs[0].edit = undefined")
    assert console.page.evaluate(ask) is False


# ---- U1

def test_a_slow_conversation_does_not_replace_the_one_opened_after_it(console):
    slow, _ = console.conversation("the slow one")
    fast, _ = console.conversation("the fast one")
    console.open(conv="")
    console.slow(f"/conversations/{slow}", 1500)
    console.page.evaluate("([a, b]) => { selectConversation(a); selectConversation(b); }", [slow, fast])
    console.page.wait_for_timeout(2500)
    assert "the fast one" in console.text() and "the slow one" not in console.text()
    assert console.page.evaluate("S.conv") == fast


def test_a_slow_task_does_not_take_over_a_page_opened_after_it(console):
    slow, fast = console.task("the slow one", "done"), console.task("the fast one", "done")
    console.open(conv="")
    console.slow(f"/tasks/{slow}", 600)
    console.page.evaluate("([a, b]) => { openTaskOf(a); openTaskOf(b); }", [slow, fast])
    console.page.wait_for_timeout(2500)
    assert "the fast one" in console.text() and "the slow one" not in console.text()


def test_a_slow_page_does_not_replace_the_one_opened_after_it(console):
    console.open()
    console.slow("/keys", 1000)
    console.page.evaluate("() => { openPane('keys'); openPane('docs'); }")
    console.page.wait_for_timeout(400)
    want = console.page.locator("#ccBody h3").first.inner_text()
    console.page.wait_for_timeout(1500)
    assert console.page.locator("#ccBody h3").first.inner_text() == want != "Keys"


def test_opening_files_while_the_side_panel_loads(console, workspace):
    (workspace / "a.txt").write_text("x", encoding="utf-8")
    tid = console.task("has files", "done")
    console.open(conv="")
    console.slow(f"/tasks/{tid}/files", 500)
    console.page.evaluate("t => openTaskAlone(t)", tid)
    console.page.wait_for_timeout(200)
    console.page.evaluate("openPane('files')")
    console.page.wait_for_timeout(1200)
    assert console.page.locator("#treePg").is_visible()


# ---- U2

def test_sending_twice_makes_one_task(console, ctx):
    console.open(conv="")
    console.slow("/messages", 500)
    console.page.locator("#ask").fill("only once")
    console.page.evaluate("() => { send(); send(); }")
    console.page.wait_for_timeout(1500)
    assert ctx.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 1


def test_text_typed_while_a_message_is_sent_is_kept(console):
    console.open(conv="")
    console.slow("/messages", 800)
    ask = console.page.locator("#ask")
    ask.fill("the first request")
    console.page.evaluate("() => { send(); }")
    ask.press("End")
    ask.press_sequentially(" and one more")
    console.page.wait_for_timeout(1500)
    assert ask.input_value() == "and one more"


# ---- U3

def test_a_comment_being_typed_survives_a_refresh(console, ctx):
    _, tid = console.conversation("needs a plan", run=False)
    _plan(ctx, tid)
    console.open(task=tid)
    page = console.page
    page.get_by_role("button", name="Send back").first.click()
    page.locator(f"#why-{tid}").press_sequentially("please split")
    page.evaluate("refreshThread()")
    page.wait_for_timeout(500)
    page.keyboard.type(" step 1")
    assert page.locator(f"#why-{tid}").input_value() == "please split step 1"


# ---- U4, U13

def test_allowing_what_was_already_refused_says_refused(console, ctx):
    _, tid = console.conversation("write a file", run=False)
    aid = console.park(tid)
    console.open(task=tid)
    page = console.page
    page.get_by_role("button", name=re.compile("Allow")).first.wait_for()
    ctx.resolve_approval(aid, False)
    page.evaluate("([a, t]) => decide(a, 'approve', t)", [aid, tid])
    console.until("document.querySelector('#toast').textContent.length > 0")
    assert "already refused" in console.text("#toast").lower()


def test_a_task_outside_a_conversation_updates_after_allow(console, ctx, workspace):
    tid = console.task("write a file")
    aid = console.park(tid)
    ctx.backends["cloud"].queue('<final>{"answer": "all done"}</final>')
    console.open(task=tid)
    console.page.get_by_role("button", name=re.compile("Allow")).first.wait_for()
    console.page.evaluate("([a, t]) => decide(a, 'approve', t)", [aid, tid])
    console.shows("all done")
    assert (workspace / "a.txt").read_text(encoding="utf-8") == "x"


# ---- U5

def test_a_signed_plan_that_did_not_start_can_be_run(console, ctx):
    _, tid = console.conversation("needs a plan", run=False)
    plan = _plan(ctx, tid)
    console.open(task=tid)
    page = console.page
    console.expect_failure("/run")
    page.route("**/run", lambda route: route.fulfill(status=503, json={"detail": "the server is busy"}))
    page.evaluate("([t, p]) => sign(t, p)", [tid, plan.id])
    run = page.get_by_role("button", name="Run", exact=True)
    run.wait_for(timeout=5000)
    page.unroute("**/run")
    ctx.backends["cloud"].queue('<final>{"answer": "all done"}</final>')
    run.click()
    console.shows("all done")
