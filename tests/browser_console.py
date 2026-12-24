import json
import os
import re
import threading
import time

import pytest

from agent.control import conversations
from agent.execute.loop import run_task
from agent.kernel.tasks import create_task, load_task, set_status
from agent.kernel.types import Budget, TaskContract, TaskStatus

CHANNELS = ("chrome", "msedge")
NONE_YET = re.compile(r"/background$|/tasks/[^/]+/plan$")  # the page asks for these and takes a 404 as "none"
PATIENCE_S = 25.0  # how long to wait before giving up: a busy or battery-saving computer can be ten times slower
REQUIRED = os.environ.get("BUCEPHALUS_BROWSER") == "1"  # CI sets it, so a missing browser fails there instead of skipping


def _missing(why):
    if REQUIRED:
        pytest.fail(why)
    pytest.skip(why)


@pytest.fixture(scope="module")  # not session: Playwright holds an event loop that later asyncio tests trip on
def chromium():
    try:
        from playwright.sync_api import Error, sync_playwright
    except ImportError:
        _missing("playwright is not installed: pip install '.[browser]'")
    with sync_playwright() as p:
        for channel in CHANNELS:
            try:
                b = p.chromium.launch(channel=channel)
                break
            except Error:
                continue
        else:
            _missing("neither Chrome nor Edge is installed")
        yield b
        b.close()


class Console:
    def __init__(self, ctx, page, url, token):
        self.ctx, self.page, self.url, self.token = ctx, page, url, token
        self.errors, self.expected = [], []
        page.on("pageerror", lambda e: self.errors.append(f"page error: {e}"))
        page.on("response", self._response)

    def _response(self, r):
        if r.status >= 400 and not (r.status == 404 and NONE_YET.search(r.url)) and not any(x in r.url for x in self.expected):
            self.errors.append(f"{r.status} {r.request.method} {r.url}")

    def expect_failure(self, *parts):
        self.expected += parts

    def open(self, **where):
        self.page.goto(self.url + "".join(f"&{k}={v}" for k, v in where.items()))
        self.until("document.querySelector('#health').hidden && document.querySelector('#modelPick').options.length")
        self.until("S.unsafe !== 'unknown'")  # until the page has checked the record, it refuses to sign and to allow

    def until(self, js, timeout=PATIENCE_S):
        # polls from here: Playwright's own wait needs eval, which the console's security policy forbids
        end = time.monotonic() + timeout
        while not self.page.evaluate(js):
            assert time.monotonic() < end, f"never became true: {js}\n{self.text('body')[:1500]}"
            self.page.wait_for_timeout(50)

    def shows(self, text, sel="#items", timeout=PATIENCE_S):
        self.until(f"document.querySelector({json.dumps(sel)}).innerText.toLowerCase().includes({json.dumps(text.lower())})", timeout)

    def slow(self, part, ms):
        self.page.evaluate("""([part, ms]) => { const real = window.fetch;
            window.fetch = async (u, o) => { if (String(u).includes(part)) await new Promise(r => setTimeout(r, ms)); return real(u, o); }; }""",
                           [part, ms])

    def task(self, goal, status=None):
        t = create_task(self.ctx.conn, self.ctx.log, TaskContract(goal=goal, artifact_scope=["work"]), Budget(usd=1.0, seconds=600))
        if status:
            self.set(t.id, status)
        return t.id

    def set(self, tid, status, reason=""):
        set_status(self.ctx.conn, self.ctx.log, load_task(self.ctx.conn, tid), TaskStatus(status), reason)

    def conversation(self, goal, run=True):
        cid = conversations.create(self.ctx.conn, goal)["id"]
        tid = conversations.add_message(self.ctx, cid, goal, ["work"], None, None)["task_id"]
        if run:
            self.ctx.backends["cloud"].queue('<final>{"answer": "all done"}</final>')
            run_task(self.ctx, tid)
        return cid, tid

    def park(self, tid, path="work/a.txt"):
        self.ctx.config.autonomy.auto_review = False
        self.ctx.backends["cloud"].queue('<action tool="write_file">' + json.dumps({"path": path, "content": "x"}) + "</action>")
        return run_task(self.ctx, tid).approval_id

    def pick(self, text):
        self.page.locator("#convList").get_by_text(text, exact=False).first.click()

    def pane(self, name):
        self.page.evaluate("name => openPane(name)", name)
        self.until("!document.querySelector('#ccBody .spin')")

    def text(self, sel="#items"):
        return self.page.locator(sel).inner_text()


@pytest.fixture
def console(chromium, ctx):
    import uvicorn

    from agent.control.server.app import console_url, create_app

    ctx.config.autonomy.plan_required = False
    app = create_app(ctx)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="critical", timeout_graceful_shutdown=1))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    deadline = time.monotonic() + 20
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    port = server.servers[0].sockets[0].getsockname()[1]
    tab = chromium.new_context(viewport={"width": 1600, "height": 1000})
    page = tab.new_page()
    c = Console(ctx, page, console_url(port, app.state.token), app.state.token)
    yield c
    tab.close()
    server.should_exit = True
    th.join(10)
    assert not c.errors, "the console reported errors:\n  " + "\n  ".join(dict.fromkeys(c.errors))
