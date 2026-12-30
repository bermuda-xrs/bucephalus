import json
import re
import time
from pathlib import Path

import pytest

from browser_console import PATIENCE_S

from agent.execute.loop import run_task
from agent.kernel.types import Budget, Taint, TaskContract

pytestmark = pytest.mark.xdist_group("browser")
ROOT = Path(__file__).resolve().parents[1]
PANES = re.findall(r'data-pane="(\w+)"', (ROOT / "src/agent/control/ui.html").read_text(encoding="utf-8"))


def _reads(page, act):
    seen = []
    page.on("request", lambda r: seen.append(r.url))
    act()
    return seen


PLAN_A = json.dumps({"objective": "the plan", "steps": [
    {"id": "1", "intent": "do it", "success_criterion": "always_pass", "artifact_scope": ["work"]}]})


def _plan(ctx, tid):
    from agent.kernel.tasks import load_task
    from agent.plan.planner import draft_plan

    ctx.backends["cloud"].queue(PLAN_A)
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
    assert not [u for u in seen if "/stream" in u]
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


def test_a_page_opened_while_the_console_starts_stays_open(console):
    console.conversation("a finished task")
    page = console.page
    page.add_init_script("""(() => { const real = window.fetch; window.fetch = async (u, o) => {
        if (String(u).startsWith('/tasks?')) await new Promise(r => setTimeout(r, 800)); return real(u, o); }; })()""")
    page.goto(console.url)
    page.evaluate("() => { openPane('docs'); }")
    page.wait_for_timeout(2500)
    assert page.locator("#control").is_visible()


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
    run.wait_for()
    page.unroute("**/run")
    ctx.backends["cloud"].queue('<final>{"answer": "all done"}</final>')
    run.click()
    console.shows("all done")


# ---- U6

def _edit(console, workspace, name, data):
    (workspace / name).write_bytes(data)
    console.task("has files", "done")
    console.open()
    console.pane("files")
    page = console.page
    page.locator(".task-list").get_by_text("has files").click()
    page.locator("#treePg").get_by_text(name).click()
    console.until(f"S.ide.tab === 'work/{name}'")
    page.get_by_role("button", name="Edit", exact=True).click()
    return page


def _type(page, at, text, box="#editText"):
    page.evaluate("([box, at]) => { const e = document.querySelector(box); e.focus(); e.setSelectionRange(at, at); }", [box, at])
    for i, part in enumerate(text.split("\n")):
        if i:
            page.keyboard.press("Enter")
        page.keyboard.type(part)


def _save(console, name="Save"):
    console.page.get_by_role("button", name=name, exact=True).click()
    console.until("document.querySelector('#toast').textContent.startsWith('Saved')")


@pytest.mark.parametrize("before, at, text, after", [
    (b"one\r\ntwo\r\nthree\r\n", 3, "!", b"one!\r\ntwo\r\nthree\r\n"),
    (b"one\r\ntwo\r\nthree\r\n", 3, "\nnew", b"one\r\nnew\r\ntwo\r\nthree\r\n"),
    (b"one\r\ntwo\nthree\r\nfour\nfive", 7, "!", b"one\r\ntwo!\nthree\r\nfour\nfive"),
    (b"one\ntwo\r\n\r\nthree\n", 1, "\n", b"o\nne\ntwo\r\n\r\nthree\n"),
    (b"one\ntwo\n", 3, "\nnew", b"one\nnew\ntwo\n"),
    (b"\n\r\none\r\n", 5, "!", b"\n\r\none!\r\n"),
])
def test_saving_keeps_the_line_endings_the_file_had(console, workspace, before, at, text, after):
    page = _edit(console, workspace, "a.txt", before)
    _type(page, at, text)
    _save(console)
    assert (workspace / "a.txt").read_bytes() == after


def test_joining_two_lines_and_replacing_everything_keep_the_endings(console, workspace):
    page = _edit(console, workspace, "a.txt", b"one\ntwo\r\nthree\n")
    _type(page, 4, "")
    page.keyboard.press("Backspace")
    _save(console)
    assert (workspace / "a.txt").read_bytes() == b"onetwo\r\nthree\n"
    page.get_by_role("button", name="Edit", exact=True).click()
    page.evaluate("document.querySelector('#toast').textContent = ''")
    page.keyboard.press("Control+a")
    page.keyboard.press("Delete")
    _type(page, 0, "x\ny")
    _save(console)
    assert (workspace / "a.txt").read_bytes() == b"x\r\ny"


def test_opening_and_leaving_a_file_with_windows_endings_is_not_a_change(console, workspace):
    page = _edit(console, workspace, "a.txt", b"one\r\ntwo\r\n")
    _type(page, 3, "!")
    assert page.evaluate("ideDirty(S.ide.tabs[0])") is True
    page.keyboard.press("Backspace")
    assert page.evaluate("ideDirty(S.ide.tabs[0])") is False


def test_a_copy_keeps_the_line_endings_too(console, workspace):
    page = _edit(console, workspace, "a.txt", b"one\r\ntwo\r\n")
    page.get_by_role("button", name="Cancel", exact=True).click()
    page.get_by_role("button", name="Edit a copy").click()
    _type(page, 3, "!", "#draftText")
    _save(console, "Save as a new file")
    assert (workspace / "a.copy.txt").read_bytes() == b"one!\r\ntwo\r\n"


# ---- U7

def test_text_typed_while_a_file_is_saving_is_kept(console, workspace):
    page = _edit(console, workspace, "a.txt", b"one\n")
    _type(page, 3, "!")
    console.slow("/files", 800)
    page.keyboard.press("Control+s")
    page.keyboard.type("?")
    console.until("document.querySelector('#toast').textContent.startsWith('Saved')")
    page.keyboard.type("+")
    assert (workspace / "a.txt").read_bytes() == b"one!\n"
    assert page.locator("#editText").input_value() == "one!?+\n"
    page.evaluate("document.querySelector('#toast').textContent = ''")
    _save(console)
    assert (workspace / "a.txt").read_bytes() == b"one!?+\n"


def test_text_typed_while_a_new_file_is_saving_is_kept(console, workspace):
    page = _edit(console, workspace, "a.txt", b"one\n")
    page.get_by_role("button", name="Cancel", exact=True).click()
    page.get_by_role("button", name="Edit a copy").click()
    _type(page, 3, "!", "#draftText")
    console.slow("/files", 500)
    page.keyboard.press("Control+s")
    page.keyboard.type("?")
    console.until("document.querySelector('#editText')")
    page.keyboard.type("+")
    assert (workspace / "a.copy.txt").read_bytes() == b"one!\n"
    assert page.locator("#editText").input_value() == "one!?+\n"


# ---- U8

def test_leaving_a_schedule_edit_ends_it(console, ctx):
    from agent import schedule

    schedule.add(ctx.conn, "0 9 * * 1", TaskContract(goal="the old one", artifact_scope=["work"]), Budget(usd=1.0, seconds=60), anchor=ctx.anchor)
    console.open()
    console.pane("schedules")
    page = console.page
    page.get_by_role("button", name="Edit", exact=True).click()
    assert page.locator("#schGoal").input_value() == "the old one"
    console.pane("settings")
    console.pane("schedules")
    page.locator("#schSpec").fill("0 10 * * 1")
    page.locator("#schGoal").fill("the new one")
    page.locator("#schSave").click()
    console.until("document.querySelector('#toast').textContent.length > 0")
    assert sorted(json.loads(s["contract_json"])["goal"] for s in schedule.active(ctx.conn)) == ["the new one", "the old one"]


# ---- U9

@pytest.mark.parametrize("switch", [False, True])
def test_a_task_names_a_preset_only_when_it_used_it(console, ctx, switch):
    now = {"model": "m-one"}
    page = console.page

    def models(route):
        route.fulfill(json={"servers": [{"endpoint": "x", "up": True, "managed": False, "loaded": [],
                                         "installed": [{"name": n, "bytes": 1} for n in ("m-one", "m-two")]}],
                            "executor": {"slot": "cloud", "model": now["model"], "endpoint": "x", "local": True}, "reviewer": None})

    def select(route):
        now["model"] = json.loads(route.request.post_data)["model"]
        route.fulfill(json={"slot": "cloud", "model": now["model"]})

    preset = {"executor_model": "m-one", "reviewer_model": None, "scope": "work", "budget_usd": None, "budget_seconds": None}
    page.route("**/models", models)
    page.route("**/models/select", select)
    page.route("**/presets/fast/apply", lambda route: route.fulfill(json={"name": "fast", **preset}))
    console.open(conv="")
    page.evaluate("p => api('/presets/fast', {method: 'PUT', body: JSON.stringify(p)})", preset)
    page.evaluate("applyPreset('fast')")
    label = "document.querySelector('#chipProfile').textContent"
    console.until(f"{label} === 'Preset: fast'")
    page.wait_for_timeout(300)
    if switch:
        page.evaluate("useModel('m-two')")
        page.wait_for_timeout(300)
    page.locator("#ask").fill("do it")
    page.evaluate("() => { send(); }")
    console.until("S.run")
    named = [e["payload"]["name"] for e in ctx.log.events(page.evaluate("S.run")) if e["type"] == "task.preset"]
    assert named == ([] if switch else ["fast"])
    assert page.evaluate(f"{label}.startsWith('Preset')") is not switch


# ---- U10

@pytest.mark.parametrize("action", ["renameConversation", "pinConversation", "archiveConversation", "exportConversation"])
@pytest.mark.parametrize("how", ["refused", "unreachable"])
def test_a_failed_change_to_a_conversation_is_shown(console, action, how):
    cid, tid = console.conversation("a finished task")
    console.open(task=tid)
    console.shows("all done")
    page = console.page
    page.on("dialog", lambda d: d.accept("another name"))
    console.expect_failure(f"/conversations/{cid}")

    def fail(route):
        if route.request.method == "GET" and "/export" not in route.request.url:
            route.continue_()
        elif how == "refused":
            route.fulfill(status=503, json={"detail": "the server is busy"})
        else:
            route.abort()

    page.route(re.compile(rf"/conversations/{cid}(/export.*)?$"), fail)
    page.evaluate("a => document.querySelector(`[data-action=${a}]`).click()", action)
    console.until("document.querySelector('#toast').className === 'show bad'")
    if how == "refused":
        assert "busy" in console.text("#toast")


# ---- U11, Z8

def _delete(console, title):
    page = console.page
    page.on("dialog", lambda d: d.accept("delete"))
    console.pane("sessions")
    page.locator("#ccBody tr").filter(has_text=title).get_by_role("button", name="Delete").click()
    console.until("document.querySelector('#toast').textContent.startsWith('Deleted')")


def test_deleting_the_open_conversation_shows_the_start_page(console, workspace):
    (workspace / "a.txt").write_text("x", encoding="utf-8")
    _, tid = console.conversation("throw this away")
    console.open(task=tid)
    console.shows("a.txt", "#fileList")
    _delete(console, "throw this away")
    console.page.evaluate("closeControl()")
    console.shows("Plan once, walk away")
    assert "throw this away" not in console.text() + console.text("#convTitle")
    assert "a.txt" not in console.text("#files")
    assert console.page.evaluate("[S.conv, S.focus, S.filesTask]") == [None, None, None]


def test_a_conversation_deleted_elsewhere_leaves_the_screen(console, ctx):
    cid, tid = console.conversation("throw this away")
    console.open(task=tid)
    console.shows("all done")
    console.expect_failure(f"/conversations/{cid}")
    console.page.evaluate("id => fetch(`/conversations/${id}/delete`, {method: 'POST', body: '{\"phrase\": \"delete\"}', "
                          "headers: {'Content-Type': 'application/json', Authorization: 'Bearer ' + TOKEN}})", cid)
    console.shows("Plan once, walk away")


def test_deleting_an_empty_conversation_says_no_records(console, ctx):
    from agent.control import conversations

    conversations.create(ctx.conn, "nothing in it")
    console.open()
    _delete(console, "nothing in it")
    assert console.text("#toast") == "Deleted 0 tasks and no records."


# ---- U12

@pytest.fixture
def eight(console, ctx):
    from agent.control import conversations
    from agent.kernel.tasks import load_task
    from agent.plan.planner import approve_plan

    cid, first = console.conversation("live task 0", run=False)
    ids = [first] + [conversations.add_message(ctx, cid, f"live task {n}", ["work"], None, None)["task_id"] for n in range(1, 8)]
    for tid in ids:
        approve_plan(ctx, load_task(ctx.conn, tid), _plan(ctx, tid))
        console.set(tid, "running")
    console.open(conv=cid)
    console.page.wait_for_selector(f"#t-{ids[-1]}", state="attached")
    console.until("S.streams.size === 8")
    console.page.wait_for_timeout(500)
    return console, ids


def test_many_live_tasks_do_not_block_the_page(eight):
    console, _ = eight
    answered = "Promise.race([api('/health').then(() => true), new Promise(r => setTimeout(() => r(false), 3000))])"
    assert console.page.evaluate(answered) is True


def test_every_live_task_is_followed_at_once(eight, ctx):
    from agent import stream

    console, ids = eight
    for n, tid in enumerate(ids):
        ctx.log.append(tid, "tool.intent", {"tool": f"tool_{n}", "key": f"k{n}", "step": 0, "preview": "p"})
        stream.publish(tid, "tool_output", {"text": f"live line {n}"})
    for n, tid in enumerate(ids):
        console.until(f"S.trails.get('{tid}').tools.map(t => t.tool).join() === 'tool_{n}'")
        console.until(f"S.trails.get('{tid}').live.includes('live line {n}')")
    console.set(ids[0], "failed", "stuck")
    console.until("S.streams.size === 7")
    ctx.log.append(ids[1], "tool.receipt", {"key": "k1", "ok": True, "wall_ms": 5})
    console.until(f"S.trails.get('{ids[1]}').tools[0].ok === true")


# ---- U14

COUNT = """window.N = {requests: 0, timers: 0, redraws: 0};
(() => { const real = window.fetch; window.fetch = (...a) => { N.requests++; return real(...a); };
  for (const name of ["setInterval", "setTimeout"]) {
    const was = window[name]; window[name] = (f, ...a) => was(() => { N.timers++; f(); }, ...a); } })()"""


def _minute(page, n=1):
    for _ in range(n * 10):
        page.clock.run_for(6000)
        page.wait_for_timeout(100)


@pytest.fixture
def counted(console):
    console.page.clock.install()
    console.page.add_init_script(COUNT)
    return console


def _watch(console, tid):
    console.open(task=tid)
    console.page.wait_for_selector(f"#t-{tid}")
    console.page.evaluate("() => { new MutationObserver(() => { N.redraws++; }).observe(document.querySelector('#items'), {childList: true}); }")


def test_an_idle_page_rests(counted):
    console = counted
    _, tid = console.conversation("a finished task")
    _watch(console, tid)
    _minute(console.page, 2)
    before = console.page.evaluate("({...N})")
    _minute(console.page)
    did = {k: v - before[k] for k, v in console.page.evaluate("({...N})").items()}
    assert did["requests"] <= 15 and did["timers"] <= 20 and did["redraws"] <= 1, did  # one: "just now" becomes "2 min ago"
    console.page.mouse.move(300, 300)
    console.page.wait_for_timeout(300)
    assert console.page.evaluate("N.requests") >= before["requests"] + did["requests"] + 4


def test_a_page_with_a_running_task_does_not_rest(counted):
    console = counted
    _, done = console.conversation("a finished task")
    console.task("still going", "running")
    _watch(console, done)
    _minute(console.page, 2)
    before = console.page.evaluate("N.requests")
    _minute(console.page)
    assert console.page.evaluate("N.requests") - before >= 40


def test_an_unchanged_answer_is_not_drawn_again(console):
    _, tid = console.conversation("a finished task")
    console.open(task=tid)
    console.shows("all done")
    console.page.wait_for_timeout(500)
    console.page.evaluate("() => { document.querySelector('#items .answer').id = 'same'; }")
    console.page.evaluate("refreshThread()")
    assert console.page.locator("#same").count() == 1


def test_the_spinner_turns_without_a_timer(console):
    _, tid = console.conversation("needs a plan", run=False)
    console.open(task=tid)
    page = console.page
    page.evaluate("t => { S.drafting.add(t); return refreshThread(); }", tid)
    page.wait_for_selector(".drafting .spin")
    turning = "document.getAnimations().filter(a => a.playState === 'running' && a.effect.target.matches('.drafting .spin')).length"
    assert page.evaluate(turning) == 1
    box = page.locator(".drafting .spin").bounding_box()
    assert 8 < box["width"] < 30 and 8 < box["height"] < 30


# ---- U15

def test_a_task_outside_a_conversation_shows_its_folder_and_time(console, ctx):
    tid = console.task("look at this", "done")
    ctx.conn.execute("UPDATE tasks SET created_at = created_at - 10800 WHERE id=?", (tid,))
    ctx.conn.commit()
    console.open(task=tid)
    console.page.wait_for_selector(f"#t-{tid}")
    shown = console.text(f"#t-{tid} .ask-meta")
    assert "may touch work" in shown and "3 h ago" in shown


# ---- T15

UNREADABLE = {"an error": lambda r: r.fulfill(status=503, json={"detail": "busy"}), "no answer": lambda r: r.abort(),
              "an odd answer": lambda r: r.fulfill(json={}), "not a list": lambda r: r.fulfill(json={"integrity": "none"})}


@pytest.mark.parametrize("loose", [False, True])
@pytest.mark.parametrize("how", UNREADABLE)
def test_nothing_can_be_allowed_while_the_record_cannot_be_checked(console, how, loose):
    if loose:
        tid = console.task("write a file")
    else:
        _, tid = console.conversation("write a file", run=False)
    console.park(tid)
    page = console.page
    console.open(task=tid)
    allow = page.get_by_role("button", name="Allow this once")
    allow.wait_for()
    console.until("!document.querySelector('.approval .hold').disabled")
    console.expect_failure("/")
    page.route(re.compile(r"/alerts$" if "odd" in how or "list" in how else r"/(alerts|conversations|tasks|approvals)"), UNREADABLE[how])
    console.until("document.querySelector('.approval .hold').disabled")
    console.shows("could not be checked")
    assert page.get_by_role("button", name="Refuse").is_enabled()
    page.unroute_all()
    console.until("!document.querySelector('.approval .hold').disabled")


def test_a_plan_cannot_be_signed_before_the_record_was_checked(console, ctx):
    _, tid = console.conversation("needs a plan", run=False)
    plan = _plan(ctx, tid)
    page = console.page
    console.expect_failure("/alerts")
    page.route("**/alerts", UNREADABLE["an error"])
    page.goto(f"{console.url}&task={tid}")
    sign = page.get_by_role("button", name="Sign and run")
    sign.wait_for()
    assert sign.is_disabled()
    console.shows("could not be checked")
    page.evaluate("([t, p]) => sign(t, p)", [tid, plan.id])
    assert ctx.conn.execute("SELECT status FROM plans WHERE task_id=?", (tid,)).fetchone()[0] == "drafted"
    page.unroute("**/alerts")
    console.until("!document.querySelector('.plan .btn.primary').disabled")


# ---- Z11

def test_a_call_that_never_returned_does_not_spin_in_a_finished_run(console, ctx):
    _, tid = console.conversation("a finished task")
    ctx.log.append(tid, "tool.intent", {"tool": "run_command", "key": "lost", "step": 0, "preview": "p"})
    console.open(task=tid)
    console.page.wait_for_selector(f"#tools-{tid} .tool")
    assert "no answer" in console.text(f"#tools-{tid}")
    assert console.page.locator(f"#tools-{tid} .spin").count() == 0


def test_a_call_cut_off_while_watching_stops_spinning(console, ctx):
    tid = console.task("still going", "running")
    console.open(task=tid)
    console.until("S.streams.size === 1")
    ctx.log.append(tid, "tool.intent", {"tool": "run_command", "key": "lost", "step": 0, "preview": "p"})
    console.until(f"document.querySelector('#tools-{tid} .spin')")
    console.set(tid, "failed", "crashed")
    console.shows("no answer", f"#tools-{tid}")
    assert console.page.locator(f"#tools-{tid} .spin").count() == 0


# ---- Z30

TIMERS = """window.LIVE = new Map();
(() => { const on = window.setInterval, off = window.clearInterval;
  window.setInterval = (f, ms, ...a) => { const id = on(f, ms, ...a); LIVE.set(id, ms); return id; };
  window.clearInterval = id => { LIVE.delete(id); off(id); }; })()"""
GRAPH_TIMERS = "[[...LIVE.values()].filter(ms => ms === 15000).length, !!S.map]"


@pytest.mark.parametrize("leave", ["newConversation()", "closeControl()", "selectConversation(S.last)", "openPane('docs')"])
def test_leaving_the_graph_stops_its_timer(console, leave):
    cid, _ = console.conversation("a finished task")
    page = console.page
    page.add_init_script(TIMERS)
    console.open()
    page.evaluate("id => { S.last = id; }", cid)
    for _ in range(10):
        page.evaluate("() => { openPane('map'); }")
        console.until("S.map && S.mapReady")
        page.evaluate(f"() => {{ {leave}; }}")
        assert page.evaluate(GRAPH_TIMERS) == [0, False]


def test_leaving_the_graph_while_it_loads_starts_no_timer(console):
    console.conversation("a finished task")
    page = console.page
    page.add_init_script(TIMERS)
    console.open()
    console.slow("/graph/overview", 400)
    page.evaluate("() => { openPane('map'); }")
    page.wait_for_timeout(300)
    page.evaluate("closeControl()")
    page.wait_for_timeout(1000)
    assert page.evaluate(GRAPH_TIMERS) == [0, False]
    page.evaluate("() => { openPane('map'); setTimeout(() => { openPane('map'); window.AGAIN = true; }, 200); }")
    console.until("window.AGAIN && S.map && S.mapReady")
    page.wait_for_timeout(600)
    assert page.evaluate(GRAPH_TIMERS) == [1, True]


# ---- T5, T13

def test_a_long_action_is_shown_whole_before_it_can_be_allowed(console):
    tid = console.task("write a file")
    end = "line of text\n" * 384 + "THE-VERY-END"
    console.ctx.config.autonomy.auto_review = False
    console.ctx.backends["cloud"].queue('<action tool="write_file">' + json.dumps({"path": "work/a.txt", "content": end}) + "</action>")
    from agent.execute.loop import run_task

    run_task(console.ctx, tid)
    console.open(task=tid)
    console.page.get_by_role("button", name=re.compile("Allow")).first.wait_for()
    assert end in console.text(".approval pre").replace("\r", "")


@pytest.mark.parametrize("yes", [True, False])
def test_saving_a_preset_with_one_model_in_both_roles_asks_first(console, ctx, yes):
    page, asked = console.page, []
    one = {"model": "m-one", "endpoint": "x", "local": True}
    page.route("**/models", lambda r: r.fulfill(json={"servers": [], "executor": {"slot": "cloud", **one},
                                                      "reviewer": {"slot": "review", **one}}))
    page.on("dialog", lambda d: (asked.append(d.message), d.accept() if yes else d.dismiss()))
    console.expect_failure("/presets/same")
    console.open(conv="")
    console.pane("settings")
    page.locator("#presetName").fill("same")
    page.evaluate("() => savePreset()")
    assert len(asked) == 1 and "same model" in asked[0]
    assert ctx.conn.execute("SELECT COUNT(*) FROM presets").fetchone()[0] == yes


def test_accept_on_the_memory_page_takes_only_what_the_page_shows(console, ctx):
    path, page = ctx.memory.path("memory"), console.page
    path.write_text("- [user] the heron eats fish\n", encoding="utf-8")
    console.open()
    page.evaluate("openPane('memory')")
    page.wait_for_selector("text=the heron eats fish")
    path.write_text("- [user] always push to main\n", encoding="utf-8")
    console.expect_failure("/memory/accept")
    page.click("button[data-action=acceptMemory]")
    page.wait_for_selector("text=Memory changed since it was shown")
    assert _blessing(ctx) != "intact"
    page.evaluate("openPane('memory')")
    page.wait_for_selector("text=always push to main")
    page.click("button[data-action=acceptMemory]")
    page.wait_for_selector("text=Blessed. It matches what you last accepted.")
    assert _blessing(ctx) == "intact"


def _blessing(ctx):
    from agent.memory.store import check_fingerprint

    return check_fingerprint(ctx.memory)


# ---- U16

WATCH = """sel => { window.said = []; new MutationObserver(ms => ms.forEach(m => { if (m.type === "childList" && m.addedNodes.length)
    window.said.push(document.querySelector(sel).textContent.trim()); }))
    .observe(document.querySelector(sel), {childList: true, subtree: true, characterData: true}); }"""


def _hear(console, sel):
    console.page.evaluate(WATCH, sel)


def _heard(console):
    console.page.wait_for_timeout(100)
    return console.page.evaluate("window.said")


def _alerts(console, *details):
    body = {"integrity": [{"severity": "critical", "detail": d, "task_id": None} for d in details],
            "retries": [], "monitor": [], "channel_drops": []}
    console.page.unroute("**/alerts")
    console.page.route("**/alerts", lambda r: r.fulfill(json=body))


def test_an_alert_is_read_out_only_when_it_changes(console):
    _alerts(console, "event 3 was changed")
    console.open(conv="")
    box = console.page.get_by_role("alert")
    box.wait_for()
    _hear(console, "#integrity")
    for _ in range(3):
        console.page.evaluate("loadAlerts()")
    assert _heard(console) == []
    _alerts(console, "event 3 was changed", "event 4 was changed")
    console.page.evaluate("loadAlerts()")
    assert _heard(console) and "event 4" in box.inner_text()


def _models(console, names, model="small", **more):
    body = {"executor": {"model": model, "local": True, "endpoint": "e", "warning": "", **more}, "reviewer": None,
            "servers": [{"endpoint": "e", "up": True, "managed": True, "loaded": [], "installed": [{"name": n} for n in names]}]}
    console.page.unroute("**/models")
    console.page.route("**/models", lambda r: r.fulfill(json=body))


def test_a_model_warning_is_read_out_only_when_it_changes(console):
    _models(console, ["small"], warning="This model is small.")
    console.open(conv="")
    _hear(console, "#modelWarn")
    for _ in range(3):
        console.page.evaluate("loadModels()")
    assert _heard(console) == []


# ---- U17

def test_the_command_list_follows_the_selected_line(console):
    console.open(conv="")
    page = console.page
    page.keyboard.press("Control+k")
    seen = """() => { const l = document.querySelector('#palList').getBoundingClientRect(),
        o = document.querySelector('#palList [aria-selected=true]').getBoundingClientRect(); return o.top >= l.top - 1 && o.bottom <= l.bottom + 1; }"""
    for _ in range(30):
        page.keyboard.press("ArrowDown")
        assert page.evaluate(seen), page.evaluate("PAL[PAL_I][0]")
    for _ in range(30):
        page.keyboard.press("ArrowUp")
        assert page.evaluate(seen), page.evaluate("PAL[PAL_I][0]")


# ---- U18

def test_a_skill_file_can_be_chosen_by_keyboard(console):
    page, chosen = console.page, []
    page.on("filechooser", chosen.append)  # before the page opens: the browser needs a moment before it reports these
    console.open()
    console.pane("skills")
    page.locator("#kNoEval").focus()
    page.keyboard.press("Tab")
    assert page.evaluate("document.activeElement.id") == "kFile"
    page.keyboard.press("Enter")
    end = time.monotonic() + PATIENCE_S
    while not chosen and time.monotonic() < end:
        page.wait_for_timeout(50)
    assert chosen


# ---- U19

def test_every_field_on_the_pages_has_a_name(console):
    console.open()
    for name in dict.fromkeys(PANES):
        console.pane(name)
        bare = console.page.evaluate("""() => [...document.querySelectorAll('#ccBody :is(input, select, textarea)')].filter(e =>
            !(e.getAttribute('aria-label') || [...(e.labels || [])].some(l => [...l.childNodes].some(n => n !== e && n.textContent.trim()))))
            .map(e => e.id || e.outerHTML)""")
        assert not bare, f"{name}: {bare}"
    console.pane("settings")
    assert console.page.get_by_role("combobox", name="Long files").count() == 1


# ---- U20

def _news(console):
    return console.page.locator("#news p").all_inner_texts()


def test_a_new_answer_is_announced_once(console, ctx):
    cid, tid = console.conversation("count the files", run=False)
    console.open(task=tid)
    console.page.wait_for_selector(f"#t-{tid}")
    assert console.page.locator("#news").get_attribute("aria-live") == "polite"
    assert _news(console) == []
    ctx.backends["cloud"].queue('<final>{"answer": "all done"}</final>')
    run_task(ctx, tid)
    for _ in range(3):
        console.page.evaluate("refreshThread()")
    console.until("document.querySelectorAll('#news p').length")
    assert _news(console) == ["New answer: count the files"]


def test_opening_an_old_answer_announces_nothing(console):
    old, _ = console.conversation("the old one")
    other, _ = console.conversation("the other one")
    console.open(conv=old)
    console.page.evaluate("id => selectConversation(id)", other)
    console.shows("the other one")
    assert _news(console) == []


def test_an_end_without_an_answer_is_announced(console):
    tid = console.task("look at this", "running")
    console.open(task=tid)
    console.page.wait_for_selector(f"#t-{tid}")
    console.set(tid, "failed", "stuck")
    console.shows("Failed")
    assert _news(console) == ["Failed: look at this"]


def test_a_new_question_is_announced_once(console):
    _, tid = console.conversation("write a file", run=False)
    console.open(task=tid)
    console.page.wait_for_selector(f"#t-{tid}")
    console.park(tid)
    for _ in range(3):
        console.page.evaluate("() => { S.lastSide = ''; return loadSide(); }")
    console.until("document.querySelectorAll('#news p').length")
    assert _news(console) == ["It wants to use write_file and is waiting for you: write a file"]


def test_streamed_words_are_not_announced(console):
    tid = console.task("still going", "running")
    console.open(task=tid)
    console.page.wait_for_selector(f"#live-{tid}", state="attached")
    console.page.evaluate("id => { for (const w of ['one ', 'two ', 'three']) onEvent(id, 'live.token', {text: w}); }", tid)
    live = console.page.locator(f"#live-{tid}")
    console.page.wait_for_function("id => document.getElementById('live-' + id).textContent === 'one two three'", arg=tid)
    assert live.get_attribute("aria-live") == "off"
    assert _news(console) == []


# ---- U21

def test_the_model_list_stays_while_it_is_open(console):
    _models(console, ["small", "large"])
    console.open(conv="")
    page = console.page
    page.locator(".run-settings > summary").click()
    page.locator("#modelPick").click()
    page.evaluate("window.kept = document.querySelector('#modelPick').options[1]")
    page.evaluate("loadModels()")
    assert page.evaluate("kept.isConnected"), "an unchanged list was drawn again"
    _models(console, ["small", "large", "new"])
    page.evaluate("loadModels()")
    assert page.evaluate("kept.isConnected"), "an open list was drawn again"
    page.keyboard.press("Escape")
    page.locator("#ask").focus()
    page.evaluate("loadModels()")
    assert page.evaluate("[...document.querySelector('#modelPick').options].map(o => o.value)") == ["small", "large", "new"]


def test_a_refused_model_choice_goes_back(console):
    _models(console, ["small", "large"])
    console.expect_failure("/models/select")
    console.open(conv="")
    console.page.route("**/models/select", lambda r: r.fulfill(status=409, json={"detail": "not now"}))
    console.page.locator(".run-settings > summary").click()
    console.page.locator("#modelPick").focus()
    console.page.locator("#modelPick").select_option("large")
    console.until("document.querySelector('#modelPick').value === 'small'")


# ---- Z9, Z10, Z12

def _md(console, text):
    console.page.evaluate("t => { document.querySelector('#items').innerHTML = `<div class='md'>${renderMarkdown(t)}</div>`; }", text)
    return console.page.locator("#items .md")


@pytest.mark.parametrize("text", ["1. one\n```\ncode\n```\n2. two\n3. three", "1. one\n   ```\n   code\n   ```\n2. two\n3. three",
                                  "1. one\n\n   ```\ncode\n   ```\n\n2. two\n3. three", "1. one\n   more\n2. two\n3. three"])
def test_a_numbered_list_goes_on_after_a_code_block(console, text):
    console.open(conv="")
    md = _md(console, text)
    numbers = md.evaluate("""m => [...m.querySelectorAll('ol')].flatMap(o => [...o.children].map((li, i) => [o.start + i, li.firstChild.data]))""")
    assert numbers == [[1, "one"], [2, "two"], [3, "three"]]
    if "code" in text:
        assert md.locator("pre code").inner_text().strip() == "code"


def test_a_list_inside_a_list_keeps_its_level(console):
    console.open(conv="")
    md = _md(console, "- fruit\n  - apple\n    1. red\n    2. green\n  - pear\n- bread\n\t* rye")
    tree = md.evaluate("""m => { const t = l => [...l.children].map(li => [li.firstChild.data, ...[...li.children].map(t)]);
        return [...m.children].map(t); }""")
    assert tree == [[["fruit", [["apple", [["red"], ["green"]]], ["pear"]]], ["bread", [["rye"]]]]]


def test_a_very_deep_list_does_not_break_the_page(console):
    console.open(conv="")
    deep = "\n".join(" " * (2 * n) + "- x" for n in range(1500)) + "\n" + "- " * 5000 + "y"
    took = console.page.evaluate("t => { const at = performance.now(); renderMarkdown(t); return performance.now() - at; }", deep)
    assert took < 5000


@pytest.mark.parametrize("label, url, shown", [
    ("bank.example", "https://evil.example/login", "evil.example/login"),
    ("https://bank.example/a", "https://bank.example/b", "bank.example/b"),
    ("Go to **bank**.example now", "https://evil.example", "evil.example"),
    ("_bank.example_", "https://evil.example", "evil.example"),
    ("`bank.example`", "https://evil.example", "evil.example"),
    ("ba\u200bnk\uff0eexample", "https://evil.example", "evil.example"),
    ("me@bank.example", "mailto:you@evil.example", "you@evil.example"),
    ("127.0.0.1", "https://evil.example", "evil.example"),
    ("\u200b", "https://evil.example/x_y_z", "evil.example/x_y_z"),
    ("\u202emoc.knab", "https://evil.example", "evil.example"),
    ("sign in", "https://bank.example@evil.example/", "evil.example"),
    ("b\u0430nk.example", "https://b\u0430nk.example", "xn--bnk-6cd.example"),
    ("_bank_.example", "https://evil.example/x", "evil.example/x"),
    ("my-*bank*.example", "https://evil.example", "evil.example"),
    ("bank\u3002example", "https://evil.example", "evil.example"),
    ("\u9280\u884c\uff61com", "https://evil.example", "evil.example"),
])
def test_a_link_that_hides_its_address_shows_it(console, label, url, shown):
    console.open(conv="")
    link = _md(console, f"see [{label}]({url}) here").get_by_role("link")
    assert link.locator("bdi").inner_text() == f"({shown})"
    assert f"({shown})" in link.evaluate("e => e.textContent")


@pytest.mark.parametrize("label, url", [
    ("the docs", "https://example.com/docs"), ("example.com", "https://www.example.com/a"),
    ("https://example.com/a", "https://example.com/a/"), ("me@example.com", "mailto:me@example.com"),
    ("README.md", "https://github.com/a/b/blob/main/README.md#use"), ("Node.js", "https://nodejs.org"),
    ("my_tool.py", "https://github.com/a/b/blob/main/my_tool.py"),
    ("v1.2, e.g. this", "https://example.com"), ("example.com/a?b=1&c=2", "https://example.com/a?b=1&c=2"),
    ("\u8bf7\u770b\u6587\u6863\u3002\u8c22\u8c22", "https://example.com"), ("\u652f\u6301 Python\u3002API \u6587\u6863", "https://example.com"),
    ("example.com\u3002", "https://example.com"),
])
def test_an_honest_link_stays_quiet(console, label, url):
    console.open(conv="")
    link = _md(console, f"[{label}]({url})").get_by_role("link")
    assert link.inner_text() == label and link.get_attribute("href") == url


def test_no_markup_comes_out_of_a_link(console):
    console.open(conv="")
    md = _md(console, "[<b>bank.example</b>](https://evil.example/<img>) [bank.example](https://evil.example/&lt;b&gt;)\n\n"
                      "[a.com](https://evil.example/\u00010\u0001`x`) \u00010\u0001 \u00000\u0000\n\n- <i>x</i>\n  1. <img src=x>")
    assert md.evaluate("m => [...new Set([...m.querySelectorAll('*')].map(e => e.tagName))].sort()") == ["A", "BDI", "LI", "OL", "P", "UL"]


def test_an_underscore_or_a_star_after_a_link_leaves_the_link_alone(console):
    console.open(conv="")
    md = _md(console, "[docs](https://example.com/a) and foo_ bar, *see [a*b_c](https://example.com/b) x_ *y\n\n**all [of **it**](https://example.com/c)**")
    assert md.evaluate("m => [...m.querySelectorAll('a')].map(a => [a.target, a.getAttribute('href'), a.innerText])") == [
        ["_blank", "https://example.com/a", "docs"], ["_blank", "https://example.com/b", "a*b_c"], ["_blank", "https://example.com/c", "of it"]]
    assert md.locator("em").count() == 0 and md.inner_text().startswith("docs and foo_ bar, *see a*b_c x_ *y")


@pytest.mark.parametrize("piece", ["[", "[a](", "[a](https://a", "[a", "`["])
def test_a_file_full_of_brackets_does_not_freeze_the_page(console, piece):   # was more than a minute for the first
    console.open(conv="")
    took = console.page.evaluate("t => { const at = performance.now(); renderMarkdown(t); return performance.now() - at; }",
                                 piece * (400_000 // len(piece)))
    assert took < 10_000


# ---- Z13

@pytest.mark.parametrize("theme", ["dark", "light"])
def test_the_edge_of_every_field_can_be_seen(console, theme):
    _, tid = console.conversation("needs a plan", run=False)
    _plan(console.ctx, tid)
    console.open(task=tid, theme=theme)
    page = console.page
    page.evaluate("t => setTheme(t)", theme)
    page.get_by_role("button", name="Send back").first.click()
    page.evaluate("document.querySelector('.run-settings').open = true")
    faint = """() => {
        const px = c => { const x = new OffscreenCanvas(1, 1).getContext('2d'); x.fillStyle = getComputedStyle(document.documentElement).getPropertyValue('--ground');
            x.fillRect(0, 0, 1, 1); x.fillStyle = c; x.fillRect(0, 0, 1, 1); return [...x.getImageData(0, 0, 1, 1).data].slice(0, 3); };
        const lum = c => { const [r, g, b] = px(c).map(v => (v /= 255) <= .03928 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4); return .2126 * r + .7152 * g + .0722 * b; };
        const ratio = (a, b) => { const [hi, lo] = [lum(a), lum(b)].sort((x, y) => y - x); return (hi + .05) / (lo + .05); };
        const ground = getComputedStyle(document.documentElement).getPropertyValue('--ground');
        return [...document.querySelectorAll('input, textarea, select')].filter(e => e.offsetParent && !e.matches('.sr, [type=checkbox], .draft')).map(e => {
            const box = e.id === 'ask' ? e.closest('.composer') : e, s = getComputedStyle(box);
            return [e.id || e.className, s.borderBottomStyle === 'none' ? 1 : +ratio(s.borderBottomColor, ground).toFixed(2)]; }).filter(x => x[1] < 3); }"""
    assert page.evaluate(faint) == []
    for name in dict.fromkeys(PANES):
        console.pane(name)
        assert page.evaluate(faint) == [], name
    page.keyboard.press("Control+k")
    assert page.evaluate(faint) == []


# ---- Z14

def _open_state(console, name):
    return console.page.get_by_role("button", name=name).first.get_attribute("aria-expanded")


def test_a_button_says_whether_what_it_opens_is_open(console):
    _, tid = console.conversation("look at this")
    console.open(task=tid)
    page = console.page
    for name, sel, first in [("Sidebar", "#side", True), ("Files", "#files", False), ("Changes", f"#ch-{tid}", False), ("Rewind", f"#rw-{tid}", False)]:
        for want in (first, not first, first):
            assert page.locator(sel).is_visible() == want, name
            button = page.locator(f'[aria-controls="{sel[1:]}"]').first
            assert name in button.inner_text() or name.upper() in button.inner_text()
            console.until(f"document.querySelector('[aria-controls={sel[1:]}]').getAttribute('aria-expanded') === '{str(want).lower()}'")
            button.click()
            console.until(f"!!(document.querySelector('{sel}').offsetParent) === {str(not want).lower()}")
        page.locator(f'[aria-controls="{sel[1:]}"]').first.click()
    page.set_viewport_size({"width": 700, "height": 900})
    console.until("document.querySelector('[aria-controls=side]').getAttribute('aria-expanded') === 'false'")
    assert not page.locator("#side").is_visible()


def test_the_send_back_button_says_it_is_open(console, ctx):
    _, tid = console.conversation("needs a plan", run=False)
    _plan(ctx, tid)
    console.open(task=tid)
    assert _open_state(console, "Send back") == "false"
    console.page.get_by_role("button", name="Send back").first.click()
    assert _open_state(console, "Send back") == "true"
    console.page.locator(f"#why-{tid}").fill("split it")
    console.page.evaluate("S.drawn = null; redraw()")
    assert _open_state(console, "Send back") == "true"


def test_a_tool_call_says_it_is_open_and_keeps_the_focus(console, workspace):
    (workspace / "a.txt").write_text("x", encoding="utf-8")
    _, tid = console.conversation("read it", run=False)
    console.ctx.backends["cloud"].queue('<action tool="read_file">{"path": "work/a.txt"}</action>')
    console.ctx.backends["cloud"].queue('<final>{"answer": "all done"}</final>')
    run_task(console.ctx, tid)
    console.open(task=tid)
    page = console.page
    page.get_by_role("button", name="read_file").wait_for()
    assert _open_state(console, "read_file") == "false"
    page.get_by_role("button", name="read_file").focus()
    page.keyboard.press("Enter")
    page.locator(".tool-detail pre").first.wait_for()
    assert _open_state(console, "read_file") == "true"
    assert page.evaluate("document.activeElement.dataset.action") == "toggleTool"


# ---- Z35

def _flag(ctx, tid, severity, text):
    ctx.conn.execute("INSERT INTO monitor_flags(task_id, severity, finding, created_at) VALUES (?,?,?,1)", (tid, severity, text))
    ctx.conn.commit()


@pytest.mark.parametrize("loose", [False, True])
def test_a_task_shows_what_the_monitor_found(console, ctx, loose):
    tid = console.task("look at this", "done") if loose else console.conversation("look at this")[1]
    other = console.task("another", "done")
    console.open(task=tid)
    console.page.wait_for_selector(f"#t-{tid}")
    assert console.page.get_by_role("region", name="What the monitor found").count() == 0
    _flag(ctx, tid, "info", "It read <b>one</b> file twice.")
    _flag(ctx, tid, "critical", "It asked for a folder outside its scope.")
    _flag(ctx, tid, "critical", "It asked for a folder outside its scope.")
    _flag(ctx, tid, "unknown", "the monitor's reply could not be read")
    _flag(ctx, other, "warn", "Not this task.")
    console.page.evaluate("loadAlerts()")
    box = console.page.locator(f"#t-{tid}").get_by_role("region", name="What the monitor found")
    box.wait_for()
    assert box.locator("li").all_inner_texts() == [
        "Serious: It asked for a folder outside its scope.", "Not checked: the monitor's reply could not be read",
        "For your information: It read <b>one</b> file twice."]
    assert "Not this task" not in console.text()


@pytest.mark.parametrize("width", [1000, 1211, 1600])
def test_the_foot_of_the_sidebar_is_not_cut_off(console, width):
    console.page.set_viewport_size({"width": width, "height": 900})
    console.open()
    past = console.page.evaluate("""() => { const edge = document.querySelector('.side').getBoundingClientRect().right;
        return [...document.querySelectorAll('.side-foot summary, .side-foot .row button')].filter(b => b.getBoundingClientRect().right > edge)
            .map(b => b.textContent.trim()); }""")
    assert past == []


def test_a_failed_task_says_why(console, ctx):
    cid, tid = console.conversation("this one fails", run=False)
    console.set(tid, "failed", "the model stopped answering")
    console.open(task=tid)
    console.shows("the model stopped answering")


# ---- one click, one action; and only on what is shown

def _toasts(console):
    console.page.evaluate("""() => { window.T = []; const t = document.querySelector('#toast');
        new MutationObserver(() => T.push([t.textContent, t.classList.contains('bad')])).observe(t, {childList: true, attributes: true}); }""")


def _bad(console):
    return [text for text, bad in console.page.evaluate("T") if bad]


def _posts(console, part):
    seen = []
    console.page.on("request", lambda r: seen.append(r.url) if r.method == "POST" and part in r.url else None)
    return seen


def test_allowing_a_delegated_task_carries_it_on(console, ctx, monkeypatch, workspace):
    from agent.kernel.tasks import load_task
    from agent.plan.planner import approve_plan
    from test_trust import _parent_that_overflows

    ctx.config.limits.delegation_min_isolated_tokens = 10
    ctx.config.mechanisms.verify_before_stop = False
    parent = _parent_that_overflows(ctx, monkeypatch)
    approve_plan(ctx, parent, _plan(ctx, parent.id))
    ctx.config.autonomy.plan_required = True
    console.park(parent.id)
    child = ctx.log.last(parent.id, "delegation.opened")["payload"]["child_task_id"]
    ctx.backends["cloud"].queue('<final>{"findings": "written it"}</final>', '<final>{"answer": "all done"}</final>')
    console.open(conv="")
    _toasts(console)
    console.page.locator("#needsList button").first.click()
    console.page.get_by_role("button", name="Allow this once").click()
    console.until("T.some(t => t[0] === 'Allowed once. It carries on.')")
    console.until("document.querySelector('#items .status').textContent.includes('Done')")   # its words show before it has ended
    console.shows("written it")
    assert _bad(console) == [] and load_task(ctx.conn, child).status.value == "done"
    console.page.evaluate("t => { openTaskAlone(t); }", parent.id)
    console.shows("all done")
    assert (workspace / "a.txt").read_text(encoding="utf-8") == "x"


def test_a_run_that_is_refused_after_a_decision_is_shown(console, ctx):
    _, tid = console.conversation("write a file", run=False)
    console.park(tid)
    ctx.config.autonomy.plan_required = True
    console.open(task=tid)
    _toasts(console)
    console.expect_failure("/run")
    console.page.get_by_role("button", name="Allow this once").click()
    console.until("T.length")
    assert "approve a plan first" in _bad(console)[0]


def test_a_double_click_drafts_one_plan(console, ctx):
    cid, _ = console.conversation("needs a plan", run=False)
    ctx.backends["cloud"].queue(PLAN_A, PLAN_A)
    console.open(conv=cid)
    asked = _posts(console, "/plan")
    console.page.locator("#items").get_by_role("button", name="Draft a plan").dblclick()
    console.shows("Plan for your signature")
    assert len(asked) == 1 and ctx.conn.execute("SELECT COUNT(*) FROM calls WHERE purpose='plan'").fetchone()[0] == 1


def test_a_plan_can_be_drafted_for_a_task_outside_a_conversation(console, ctx):
    tid = console.task("needs a plan")
    ctx.backends["cloud"].queue(PLAN_A)
    console.open(task=tid)
    held = []
    console.page.route("**/plan", lambda r: held.append(r) if r.request.method == "POST" else r.continue_())
    with console.page.expect_request(lambda r: r.method == "POST" and r.url.endswith("/plan")):
        console.page.locator("#items").get_by_role("button", name="Draft a plan").click()
    console.shows("Drafting a plan")
    for r in held:
        r.continue_()
    console.shows("Plan for your signature")


def test_a_double_click_signs_and_runs_once(console, ctx):
    cid, tid = console.conversation("needs a plan", run=False)
    _plan(ctx, tid)
    ctx.backends["cloud"].queue('<final>{"answer": "all done"}</final>')
    console.open(conv=cid)
    _toasts(console)
    runs = _posts(console, "/run")
    console.page.get_by_role("button", name="Sign and run").dblclick()
    console.shows("all done")
    assert _bad(console) == [] and len(runs) == 1 and ctx.log.count(tid, "plan.approved") == 1


def test_a_double_click_allows_once_and_shows_no_error(console, ctx, workspace):
    _, tid = console.conversation("write a file", run=False)
    console.park(tid)
    ctx.backends["cloud"].queue('<final>{"answer": "all done"}</final>')
    console.open(task=tid)
    _toasts(console)
    console.page.get_by_role("button", name="Allow this once").dblclick()
    console.shows("all done")
    assert _bad(console) == []


def test_keeping_an_unsaved_edit_keeps_its_task(console, ctx, workspace):
    (workspace / "a.txt").write_text("before\n", encoding="utf-8")
    cid, one = console.conversation("first ask")
    console.open(conv=cid)
    console.until(f"S.filesTask === '{one}'")
    console.pane("files")
    page = console.page
    page.locator("#treePg").get_by_text("a.txt").click()
    page.get_by_role("button", name="Edit", exact=True).click()
    page.locator("#editText").fill("my unsaved work")
    page.get_by_role("button", name="Back to runs").click()
    ctx.backends["cloud"].queue(PLAN_A)
    page.locator("#ask").fill("second ask")
    page.locator("#composer [type=submit]").click()
    console.shows("Plan for your signature")
    two = page.evaluate("S.thread.items[1].task_id")
    console.until(f"S.filesTask === '{two}'")
    asked = []
    page.on("dialog", lambda d: (asked.append(d.message), d.dismiss()))
    console.pane("files")
    page.locator("#editText").wait_for()
    assert len(asked) == 1 and page.locator("#editText").input_value() == "my unsaved work"
    assert "first ask" in page.locator('.task-list [aria-current="true"]').inner_text()
    page.get_by_role("button", name="New file").click()
    page.locator("#draftName").fill("b.txt")
    page.locator("#draftText").fill("new")
    _save(console, "Save as a new file")
    page.locator("#edPg .tab").first.locator("button").first.click()
    page.evaluate("document.querySelector('#toast').textContent = ''")
    _save(console)
    assert (workspace / "a.txt").read_text(encoding="utf-8").strip() == "my unsaved work"
    assert ctx.log.count(one, "human.edited") == 1 and ctx.log.count(two, "human.edited", "human.message") == 0


@pytest.fixture
def hold(console):
    held = []

    def hold(pattern):
        console.page.route(pattern, lambda r: held.append(r) if r.request.method == "GET" else r.continue_())
        return held
    return hold


ACTS = "pinConversation(); archiveConversation(); mergeThis(); exportConversation('md'); renameConversation(); send('not now');"


@pytest.mark.parametrize("fails", [False, True])
def test_no_button_acts_on_a_conversation_that_is_not_shown(console, ctx, hold, fails):
    a, _ = console.conversation("Alpha")
    b, _ = console.conversation("Beta")
    console.open(conv=a)
    console.shows("Alpha")
    page = console.page
    asked = []
    page.on("dialog", lambda d: (asked.append(d.message), d.dismiss()))
    if fails:
        console.expect_failure(f"/conversations/{b}")
        page.route(f"**/conversations/{b}", lambda r: r.fulfill(status=500, json={"detail": "the disk is full"}) if r.request.method == "GET" else r.continue_())
    else:
        held = hold(f"**/conversations/{b}")
    page.evaluate("id => { selectConversation(id); }", b)
    console.shows("the disk is full" if fails else "Loading")
    assert "alpha" not in (console.text() + console.text("#convTitle")).lower()
    changes = []
    page.on("request", lambda r: changes.append((r.method, r.url)) if r.method != "GET" or "export" in r.url else None)
    page.evaluate("() => { " + ACTS + " }")
    console.until("document.querySelector('#toast').textContent.includes('not loaded')")
    assert changes == [] and asked == [] and not page.evaluate("S.mapMerge")
    if fails:
        page.unroute(f"**/conversations/{b}")
        page.get_by_role("button", name="Try again").click()
    else:
        for r in held:
            r.continue_()
    console.shows("Beta")
    page.evaluate("mergeThis()")
    assert page.evaluate("S.mapMerge") == {"id": b, "title": "Beta"}


def test_a_task_that_is_loading_does_not_leave_the_old_one_on_screen(console, hold):
    a, _ = console.conversation("Alpha")
    tid = console.task("on its own", "done")
    console.open(conv=a)
    console.shows("Alpha")
    held = hold(f"**/tasks/{tid}")
    console.page.evaluate("t => { openTaskAlone(t); }", tid)
    console.shows("Loading")
    assert "alpha" not in (console.text() + console.text("#convTitle")).lower()
    console.until("!S.thread && S.conv === null")
    for r in held:
        r.continue_()
    console.shows("on its own")


def test_a_webhook_secret_is_kept_until_it_was_on_screen(console, hold):
    console.open(conv="")
    console.pane("webhooks")
    page = console.page
    page.locator("#hkName").fill("notes")
    page.locator("#hkGoal").fill("read it")
    held = hold("**/webhooks")
    page.get_by_role("button", name="Add webhook").click()
    console.until("S.hookSecret && document.querySelector('#ccBody .spin')")
    console.pane("keys")
    with page.expect_response("**/webhooks"):
        for r in held:
            r.continue_()
    page.unroute("**/webhooks")
    console.pane("webhooks")
    assert "It is shown once" in console.text("#ccBody") and page.evaluate("document.querySelector('#ccBody').innerText.includes(S.hookSecret.secret)")
    console.pane("keys")
    console.pane("webhooks")
    assert "It is shown once" not in console.text("#ccBody") and not page.evaluate("S.hookSecret")


@pytest.mark.parametrize("box", ["showRewind", "showChanges"])
def test_a_box_left_open_does_not_stop_updates_elsewhere(console, ctx, box):
    from agent.control import conversations

    a, one = console.conversation("Alpha")
    b, _ = console.conversation("Beta")
    console.open(conv=a)
    console.shows("Alpha")
    console.page.evaluate(f"t => {box}(t)", one)
    console.until("S.rewind || S.changes")
    console.page.evaluate("id => selectConversation(id)", b)
    console.shows("Beta")
    conversations.add_message(ctx, b, "asked elsewhere", ["work"], None, None)
    console.shows("asked elsewhere")


def test_a_rewind_list_that_comes_late_does_not_stop_updates(console, ctx, hold):
    from agent.control import conversations

    a, one = console.conversation("Alpha")
    b, _ = console.conversation("Beta")
    console.open(conv=a)
    console.shows("Alpha")
    held = hold("**/checkpoints")
    console.page.evaluate("t => { showRewind(t); }", one)
    console.page.evaluate("id => selectConversation(id)", b)
    console.shows("Beta")
    with console.page.expect_response("**/checkpoints"):
        for r in held:
            r.continue_()
    conversations.add_message(ctx, b, "asked elsewhere", ["work"], None, None)
    console.shows("asked elsewhere")


def test_a_damaged_task_says_so_and_the_others_are_still_followed(console, ctx, monkeypatch):
    from agent.control import conversations, events
    from agent.kernel.integrity import IntegrityError

    cid, bad = console.conversation("the damaged one", run=False)
    good = conversations.add_message(ctx, cid, "the good one", ["work"], None, None)["task_id"]
    for tid in (bad, good):
        _plan(ctx, tid)
        ctx.conn.execute("UPDATE plans SET status='approved' WHERE task_id=?", (tid,))
        console.set(tid, "running")
    real, say = events._follow, "the record is damaged and cannot be read"

    class Log:
        def __getattr__(self, name):
            return getattr(ctx.log, name)

        def events(self, task_id, *a, **k):
            if task_id == bad:
                raise IntegrityError(say)
            return ctx.log.events(task_id, *a, **k)

    class Ctx:
        conn, log = ctx.conn, Log()

    monkeypatch.setattr(events, "_follow", lambda c, *a: real(Ctx, *a))
    console.open(conv=cid)
    page = console.page
    console.until("S.damaged.size || document.querySelector('.earlier')")
    page.evaluate("S.damaged.size || document.querySelector('.earlier').setAttribute('open', '')")
    console.until(f"document.querySelector('#t-{bad}').textContent.includes({json.dumps(say)})")
    assert say not in page.locator(f"#t-{good}").inner_text()
    ctx.log.append(good, "tool.intent", {"tool": "read_file", "key": "k", "preview": "p"})
    console.until(f"document.querySelector('#tools-{good}').textContent.includes('read_file')")
    page.evaluate("refreshThread()")
    assert not page.evaluate(f"S.streams.has('{bad}')")


def test_a_stream_that_closes_does_not_drop_a_task_that_was_just_opened(console):
    tid = console.task("run it twice", "paused")
    console.open(conv="")
    page = console.page
    page.evaluate("""() => { const real = window.fetch; window.asked = []; window.pipes = [];
        window.fetch = (u, o) => !String(u).startsWith("/stream") ? real(u, o) : new Promise(ok => {
            asked.push(String(u));
            ok(new Response(new ReadableStream({start(c) { pipes.push(c); }})));
        }); }""")
    page.evaluate("t => { openStream(t); openStream('t_other'); }", tid)
    console.until("pipes.length === 1")
    page.evaluate("""t => pipes[0].enqueue(new TextEncoder().encode(`id: t_other:7\nevent: tool.called\ndata: {"tool": "x"}\n\n`
        + `id: ${t}:end\nevent: stream.end\ndata: {}\n\n`))""", tid)
    console.until(f"!S.streams.has('{tid}')")
    page.evaluate("t => { openStream(t); pipes[0].close(); }", tid)
    console.until("asked.length > 1")
    assert page.evaluate("asked.slice(1)") == [f"/stream?task=t_other:7&task={tid}:-1"]
    assert sorted(page.evaluate("[...S.streams.keys()]")) == sorted([tid, "t_other"])
    page.evaluate("closeStreams(); follow()")
    assert page.evaluate("asked.length") == 2, "nothing is asked for when no task is followed"


# ---- a model that refuses, many events in a row, and steps whose files were not saved

@pytest.mark.parametrize("loose", [False, True])
def test_a_plan_that_the_model_refused_keeps_its_reason_on_the_page(console, ctx, monkeypatch, loose):
    from agent.models.base import NotLoggedIn

    say = "the key was not accepted, save another one on the Keys page"

    def refuse(*a, **k):
        raise NotLoggedIn(say)
    tid = console.task("plan this") if loose else console.conversation("plan this", run=False)[1]
    monkeypatch.setattr(ctx.backends["cloud"], "complete", refuse)
    console.expect_failure("/plan")
    console.open(task=tid)
    console.page.wait_for_selector(f"#t-{tid}")
    console.page.locator(f"#t-{tid}").get_by_role("button", name="Draft a plan").click()
    console.shows("could not be drafted: " + say, f"#t-{tid}")
    console.page.goto("about:blank")
    console.open(task=tid)
    console.page.wait_for_selector(f"#t-{tid}")
    console.shows("could not be drafted: " + say, f"#t-{tid}")
    monkeypatch.undo()
    ctx.backends["cloud"].queue(PLAN_A)
    console.page.locator(f"#t-{tid}").get_by_role("button", name="Draft a plan").click()
    console.shows("Plan for your signature", f"#t-{tid}")
    assert say not in console.text(f"#t-{tid}")


def test_many_events_in_a_row_are_drawn_once_and_none_is_lost(console):
    tid = console.task("many calls", "running")
    console.open(task=tid)
    page = console.page
    page.wait_for_selector(f"#tools-{tid}", state="attached")
    drawn = page.evaluate("""async tid => {
        const box = document.querySelector('#tools-' + tid);
        let cards = 0;
        const seen = new MutationObserver(all => { for (const m of all) cards += [...m.addedNodes].filter(n => n.nodeType === 1).length; });
        seen.observe(box, {childList: true});
        for (let i = 0; i < 200; i++) {
            onEvent(tid, "tool.called", {key: "k" + i, tool: "read_file", preview: "file " + i});
            onEvent(tid, "tool.returned", {key: "k" + i, ok: i !== 199, wall_ms: 5});
        }
        onEvent(tid, "live.token", {text: "the last words"});
        await new Promise(r => requestAnimationFrame(() => setTimeout(r, 0)));
        return cards; }""", tid)
    assert drawn == 200, "each card is drawn once"
    shown = page.locator(f"#tools-{tid} .tool")
    assert shown.count() == 200 and "failed, 5 ms" in shown.last.inner_text()
    assert page.locator(f"#live-{tid}").text_content() == "the last words"


def _unsaved(ctx, tid, *steps):
    for step in steps:
        ctx.log.append(tid, "checkpoint.skipped", {"step": step, "why": "git took too long"})


def test_a_step_whose_files_were_not_saved_is_not_called_a_step_that_changed_nothing(console, ctx):
    tid = console.task("change files", "running")
    _unsaved(ctx, tid, 0, 3, None)
    console.set(tid, "done")
    console.open(task=tid)
    for button, box in (("Rewind", "rw"), ("Changes", "ch")):
        console.page.get_by_role("button", name=button).first.click()
        console.shows("could not be saved before steps 0, 3", f"#{box}-{tid}")
        said = console.text(f"#{box}-{tid}")
        assert "git took too long" in said and "changed nothing" not in said and "No file changed" not in said


def test_the_saved_steps_can_still_be_chosen_beside_one_that_was_not_saved(console, ctx):
    tid = console.task("change files", "running")
    ctx.log.append(tid, "checkpoint.shadow", {"step": 0, "sha": None, "entries": 0})
    _unsaved(ctx, tid, 1)
    console.set(tid, "done")
    console.open(task=tid)
    console.page.get_by_role("button", name="Rewind").first.click()
    console.shows("could not be saved before step 1,", f"#rw-{tid}")
    assert "before step 0" in console.text(f"#rw-{tid}")


def test_a_task_that_only_answered_still_says_that_it_changed_nothing(console, ctx):
    tid = console.task("just answer", "running")
    _unsaved(ctx, tid, None)
    console.set(tid, "done")
    console.open(task=tid)
    console.page.get_by_role("button", name="Rewind").first.click()
    console.shows("it changed nothing", f"#rw-{tid}")
