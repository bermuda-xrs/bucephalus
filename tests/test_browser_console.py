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
    run.wait_for(timeout=5000)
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
    console.shows("Plan once, walk away", timeout=10)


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
    console.until("document.querySelector('.approval .hold').disabled", timeout=10)
    console.shows("could not be checked")
    assert page.get_by_role("button", name="Refuse").is_enabled()
    page.unroute_all()
    console.until("!document.querySelector('.approval .hold').disabled", timeout=10)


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
    console.until("!document.querySelector('.plan .btn.primary').disabled", timeout=10)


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
    page.evaluate("() => { openPane('map'); setTimeout(() => openPane('map'), 200); }")
    page.wait_for_timeout(1500)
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
