from __future__ import annotations

import threading

from rich.text import Text
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.widgets import (
    Button,
    Footer,
    Header,
    Input,
    Label,
    ListItem,
    ListView,
    RichLog,
    Static,
    TabbedContent,
    TabPane,
    Tree,
)

from .. import stream as bus
from ..kernel.asks import owner
from ..shown import clean, short, visible
from .model import ALERT_ROLE, RunState
from .theme import banner_text, load, supports_glyphs


GOAL_HINT = "what should it do? Enter drafts a plan; nothing runs until you sign"
JOIN_S = 30  # ponytail: closing waits this long for a step in flight; a longer one is left to the daemon thread


class UiCall(Message):
    def __init__(self, fn, args: tuple, kw: dict):
        super().__init__()
        self.fn, self.args, self.kw = fn, args, kw


class Shown(Text):
    def append(self, text, style=None):
        return super().append(clean(text), style)


class BucephalusTUI(App):
    waits = True
    TITLE = "Bucephalus"
    COMMAND_PALETTE_BINDING = "ctrl+k"
    CSS = """
    Screen { layout: vertical; }
    #banner { height: auto; color: $accent; }
    #side { width: 32; border-right: solid $panel-lighten-2; }
    #side Label.head { color: $text-muted; padding: 1 1 0 1; }
    #needs { height: auto; max-height: 12; }
    #main { width: 1fr; }
    #main TabbedContent { height: 1fr; }
    #thread { height: auto; padding: 0 1; }
    #plan { height: auto; padding: 0 1; border: round $accent; margin: 0 1; }
    #output { height: 12; border: round $panel-lighten-2; margin: 0 1; }
    #trail { height: auto; max-height: 14; margin: 0 1; }
    #ask { height: 3; }
    #goal { width: 1fr; }
    #budget { height: 1; background: $panel; }
    #alerts { color: red; text-style: bold; }
    """

    BINDINGS = [("q", "quit", "quit"), ("s", "sign", "sign and run"),
                ("b", "send_back", "send back"), ("a", "allow", "allow once"),
                ("d", "deny", "refuse"), ("n", "new", "new conversation")]

    def __init__(self, ctx, task_id: str | None = None):
        super().__init__()
        self.ctx = ctx
        self.task_id = task_id
        self.conv_id: str | None = None
        self.plan = None
        self.mode = "ask"
        self._back: tuple[str, str] | None = None  # the task and the plan that "send back" was started for
        self.state = RunState()
        self.glyphs = supports_glyphs()
        self.theme_data = load(ctx.config.ui.theme, ctx.config.root)
        self._unsubscribe = None
        self._side: dict[str, list] = {}
        self._threads: list[tuple[threading.Thread, str | None]] = []
        self._asked: list[str] = []  # the approvals on screen: a key press answers only one of these
        self._ticks: list = []
        self._tick = 0
        self._model = self._executor_model()

    @property
    def _gone(self) -> bool:
        return not self.is_running  # Textual clears it before it takes the widgets away; on_unmount runs after that

    def notify(self, message, **kw) -> None:
        super().notify(clean(message), **{"markup": False, **kw})

    def _executor_model(self) -> str:
        b = self.ctx.backends.get("cloud") or next(iter(self.ctx.backends.values()), None)
        return b.cfg.model if b else "?"

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static(banner_text(self.theme_data, self.ctx.config.root,
                                 self.glyphs), id="banner", markup=False)
        with Horizontal():
            with Vertical(id="side"):
                yield Label("Needs you", classes="head")
                yield ListView(id="needs")
                yield Label("Conversations  (n: new)", classes="head")
                yield ListView(id="convs")
            with Vertical(id="main"):
                with TabbedContent(initial="run"):
                    with TabPane("thread", id="run"):
                        with VerticalScroll():
                            yield Static("", id="thread")
                            yield Static("", id="plan")
                            yield RichLog(id="output", wrap=True, markup=False)
                            yield Tree("tool trail", id="trail")
                    with TabPane("approvals", id="approvals"):
                        yield RichLog(id="queue", wrap=True, min_width=1, markup=False)
                    with TabPane("!! alerts", id="alerts_tab"):
                        yield RichLog(id="alerts", markup=False)
                with Horizontal(id="ask"):
                    yield Input(placeholder=GOAL_HINT, id="goal")
                    yield Button("Draft a plan", id="start", variant="primary")
        yield Static("", id="budget", markup=False)
        yield Footer()

    def on_mount(self) -> None:
        self._ticks = [self.set_interval(0.12, self._spin), self.set_interval(5.0, self.refresh_side)]
        self.refresh_side()
        self.refresh_budget()
        self.query_one("#plan", Static).display = False
        self.query_one("#goal", Input).focus()
        if self.task_id:
            self.attach(self.task_id)

    def refresh_side(self) -> None:
        if self._gone:
            return
        from ..control import conversations as conv

        rows = {"#needs": [(f"wants {a['tool']}: parked", f"task:{a['task_id']}") for a in self.ctx.pending_approvals()],
                "#convs": [(short(c["title"], 28) + (f" ({c['needs_you']} for you)" if c["needs_you"] else ""), f"conv:{c['id']}")
                           for c in conv.listing(self.ctx.conn)]}
        for sel, items in rows.items():
            if self._side.get(sel) == items:
                continue  # rebuilding an unchanged list loses the highlight and the scroll position
            self._side[sel] = items
            view = self.query_one(sel, ListView)
            view.clear()
            for label, name in items:
                view.append(ListItem(Label(clean(label), markup=False), name=name))

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        kind, _, ident = (event.item.name or "").partition(":")
        if kind == "conv":
            self.open_conversation(ident)
        elif kind == "task":
            self.attach(ident)

    def open_conversation(self, cid: str) -> None:
        from ..control import conversations as conv

        self.conv_id = cid
        th = conv.thread(self.ctx, cid)
        items = th["items"]
        if items:
            self.attach(items[-1]["task_id"])
        else:
            self._no_task()
        self.render_thread(th)

    def render_thread(self, th: dict | None = None) -> None:
        from ..control import conversations as conv

        if th is None and self.conv_id:
            th = conv.thread(self.ctx, self.conv_id)
        t = Shown()
        for it in (th or {}).get("items", []):
            t.append("you  ", style="bold")
            t.append(it["goal"] + "\n")
            if it.get("answer"):
                t.append("  answer  ", style="bold green")
                t.append(it["answer"] + "\n")
            elif it["status"] not in ("pending",):
                t.append(f"  {it['status']}\n", style="dim")
        self.query_one("#thread", Static).update(t)

    def attach(self, task_id: str) -> None:
        from ..plan.planner import load_plan

        self.task_id = task_id
        self.state = RunState()
        for e in self.ctx.log.events(task_id):
            self.state.apply_event(e)
        for kind, data in bus.backlog(task_id):
            self.state.apply_live(kind, data)
        plan = load_plan(self.ctx, task_id)
        row = self.ctx.conn.execute(
            "SELECT status FROM plans WHERE task_id=? ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (task_id,)).fetchone()
        self.plan = plan if row and row[0] == "drafted" else None
        if self.mode == "sendback" and (self.plan is None or (task_id, self.plan.id) != self._back):
            self._end_send_back()
        self.show_plan(plan, row[0] if row else None)
        self.redraw()

        if self._unsubscribe is not None:
            self._unsubscribe()
        self._unsubscribe = bus.subscribe(task_id, self._on_live)

    def _on_live(self, kind: str, data: dict) -> None:
        self._ui(self._apply_live, kind, data)

    def _apply_live(self, kind: str, data: dict) -> None:
        self.state.apply_live(kind, data)
        if kind in ("token", "tool_output"):
            self.query_one("#output", RichLog).write(clean(data.get("text", "")))
        elif kind == "notice":
            self.notify(data["text"], severity="warning")
        else:
            self.refresh_budget()

    def redraw(self) -> None:
        out = self.query_one("#output", RichLog)
        out.clear()
        if self.state.text():
            out.write(clean(self.state.text()))

        tree = self.query_one("#trail", Tree)
        tree.clear()
        tree.root.expand()
        parent = tree.root
        for call in self.state.trail:
            node = (parent if call.depth else tree.root).add_leaf(Text(clean(" ".join(call.render(self.glyphs).splitlines()))))
            if not call.depth:
                parent = node if node.allow_expand else tree.root
        tree.root.label = f"tool trail  ({len(self.state.trail)} calls)"

        queue = self.query_one("#queue", RichLog)
        queue.clear()
        pending = self.ctx.pending_approvals(self.task_id)
        self._asked = [a["id"] for a in pending]
        for a in pending:
            queue.write(visible(f"{a['id']}  {a['tool']}  {a['preview']}   (a: allow once, d: refuse)"))

        alerts = self.query_one("#alerts", RichLog)
        alerts.clear()
        for al in self.state.alerts:
            assert al["role"] == ALERT_ROLE
            alerts.write(clean(f"!! {al['event']}  {al['data']}"))
        self.refresh_budget()

    def show_plan(self, plan, status: str | None) -> None:
        panel = self.query_one("#plan", Static)
        if plan is None:
            panel.display = False
            return
        t = Shown()
        head = {"drafted": "Plan for your signature  (s: sign and run, b: send back)",
                "approved": "Signed plan", "rejected": "Sent back"}.get(status or "", "Plan")
        t.append(head + "\n", style="bold")
        t.append(plan.objective + "\n\n", style="bold")
        for label, xs in (("settle first", plan.open_questions),
                          ("it will stop and ask", plan.human_approvals_expected),
                          ("unknown", plan.unknowns)):
            for x in xs:
                t.append(f"  ? {label}: {x}\n", style="yellow")
        for i, s in enumerate(plan.steps, 1):
            mark = "!" if not s.reversible else " "
            t.append(f" {mark}{i:>2}. {s.intent}", style="bold" if not s.reversible else "")
            t.append(f"   [{', '.join(s.tools) or 'no tools'}]\n", style="dim")
            if not s.reversible:
                t.append("       can't be undone once it runs\n", style="bold")
        if not plan.steps:
            t.append("  (no steps)\n", style="dim")
        t.append(f"\n  plan {plan.id[:16]}...", style="dim")
        panel.update(t)
        panel.display = True

    def _spin(self) -> None:
        if self.state.waiting and not self._gone:
            self._tick += 1
            self.refresh_budget()

    def refresh_budget(self) -> None:
        from ..control.panels import context_meter

        bars = self.query("#budget")
        if self._gone or not bars:
            return

        b = self.state.budget
        bar_w = 16
        filled = min(bar_w, int(b.fraction() * bar_w))
        glyph = "█" if self.glyphs else "#"
        empty = "░" if self.glyphs else "."
        frames = self.theme_data["spinner"]
        spin = frames[self._tick % len(frames)] + " " if self.state.waiting else ""
        n_alerts = len(self.state.alerts)
        flag = f"   !! {n_alerts} INTEGRITY ALERT(S)" if n_alerts else ""
        m = context_meter(self.ctx, self.task_id)
        cf = min(bar_w, int(bar_w * m["used"] / max(1, m["ceiling"])))
        bars.first(Static).update(clean(
            f"{spin}{self._model}   ctx [{glyph * cf}{empty * (bar_w - cf)}] "
            f"{m['used'] // 1000}k/{m['ceiling'] // 1000}k ceiling ({m['window'] // 1000}k window)"
            f"   budget [{glyph * filled}{empty * (bar_w - filled)}] {b.render()}"
            f"   status={self.state.status}{flag}"))

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "start":
            self.submit(self.query_one("#goal", Input).value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.submit(event.value)

    def submit(self, text: str) -> None:
        text = text.strip()
        goal = self.query_one("#goal", Input)
        goal.value = ""
        if not text:
            return
        if self.mode == "sendback":
            self._send_back(text)
            return
        self.ask(text)

    def ask(self, text: str) -> None:
        from ..control import conversations as conv

        if self.conv_id is None:
            self.conv_id = conv.create(self.ctx.conn, "")["id"]
        m = conv.add_message(self.ctx, self.conv_id, text, ["work"], None, None)
        self.attach(m["task_id"])
        self.render_thread()
        self.query_one("#plan", Static).update(Text("Drafting a plan. It reads, and changes nothing.",
                                                    style="dim"))
        self.query_one("#plan", Static).display = True
        self.query_one("#trail", Tree).focus()
        tid = m["task_id"]
        self._spawn(self._draft, tid, "tui-plan")

    def _draft(self, tid: str) -> None:
        from ..kernel.tasks import load_task
        from ..plan.planner import draft_plan

        try:
            draft_plan(self.ctx, load_task(self.ctx.conn, tid))
        except Exception as e:  # noqa: BLE001
            self._ui(self.notify, f"drafting failed: {e}", severity="error")
        self._ui(self._after_change, tid)

    def _after_change(self, tid: str) -> None:
        if tid == self.task_id:
            self.attach(tid)
        self.render_thread()
        self.refresh_side()

    def action_sign(self) -> None:
        from ..kernel.tasks import load_task
        from ..plan.planner import approve_plan

        if self.plan is None or self.task_id is None:
            self.notify("No drafted plan to sign.")
            return
        task = load_task(self.ctx.conn, self.task_id)
        try:
            approve_plan(self.ctx, task, self.plan, [])
        except ValueError as e:
            self.notify(str(e), severity="error")
            return
        self.plan = None
        if self.mode == "sendback":
            self._end_send_back()
        self.notify("Signed. It's running.")
        self._run(task.id)

    def action_send_back(self) -> None:
        if self.plan is None:
            self.notify("No drafted plan to send back.")
            return
        self.mode, self._back = "sendback", (self.task_id, self.plan.id)
        goal = self.query_one("#goal", Input)
        goal.placeholder = "Why send it back? Enter records it with the plan"
        goal.focus()

    def _end_send_back(self) -> None:
        self.mode, self._back = "ask", None
        goal = self.query_one("#goal", Input)
        goal.value, goal.placeholder = "", GOAL_HINT

    def _send_back(self, why: str) -> None:
        from ..kernel.tasks import load_task
        from ..plan.planner import reject_plan

        self._end_send_back()
        try:
            reject_plan(self.ctx, load_task(self.ctx.conn, self.task_id), self.plan, why)
        except ValueError as e:
            self.notify(str(e), severity="error")
            self.attach(self.task_id)
            return
        self.notify("Sent back. Write a new message to draft again.")
        self.attach(self.task_id)

    def action_allow(self) -> None:
        self._decide(True)

    def action_deny(self) -> None:
        self._decide(False)

    def _decide(self, approve: bool) -> None:
        pending = self.ctx.pending_approvals(self.task_id) if self.task_id else []
        if not pending:
            self.notify("Nothing on this task is waiting. Open the one under Needs you.")
            return
        a = next((x for x in pending if x["id"] in self._asked), None)
        if a is None:
            self.redraw()
            self.notify("The request changed. Read the new one under approvals, then press the key again.")
            return
        if (r := self.ctx.resolve_approval(a["id"], approve))["already_decided"]:
            self.notify(f"Already {r['decision']}. Your answer was not used.")
            self.attach(a["task_id"])
            return
        self.notify("Allowed once. It carries on." if approve else "Refused. It carries on without it.")
        tid = owner(self.ctx.conn, a["task_id"])
        self.attach(tid)
        self._resume(tid)

    def _resume(self, tid: str) -> None:
        from ..kernel.tasks import load_task

        if (self.ctx.config.autonomy.plan_required
                and self.ctx.approved_plan(load_task(self.ctx.conn, tid)) is None):
            self.notify("Decided. It has no signed plan, so it does not resume from here.")
            return
        self._run(tid)

    def _no_task(self) -> None:
        if self.mode == "sendback":
            self._end_send_back()
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        self.task_id = None
        self.plan = None
        self.state = RunState()
        self.query_one("#plan", Static).display = False
        self.redraw()

    def action_new(self) -> None:
        self.conv_id = None
        self.query_one("#thread", Static).update("")
        self._no_task()
        self.query_one("#goal", Input).focus()

    def _run(self, tid: str) -> None:
        def work() -> None:
            from ..execute.loop import run_task
            try:
                r = run_task(self.ctx, tid)
                if r.status in ("already_done", "refused"):
                    bus.publish(tid, "token", {"text": f"{chr(10)}{r.reason}{chr(10)}"})
            except Exception as e:  # noqa: BLE001
                bus.publish(tid, "token",
                            {"text": f"{chr(10)}[{type(e).__name__}] {e}{chr(10)}"})
            self._ui(self._after_change, tid)

        self._spawn(work, None, "tui-run", runs=tid)

    def _ui(self, fn, *args, **kw) -> None:
        # post_message is thread-safe and never blocks: call_from_thread waits on the loop, which a closing app holds
        self.post_message(UiCall(fn, args, kw))

    def on_ui_call(self, m: UiCall) -> None:
        if not self._gone:
            m.fn(*m.args, **m.kw)

    def _spawn(self, target, arg, name: str, runs: str | None = None) -> None:
        t = threading.Thread(target=target, args=() if arg is None else (arg,), daemon=True, name=name)
        self._threads = [x for x in self._threads if x[0].is_alive()] + [(t, runs)]
        t.start()

    def on_unmount(self) -> None:
        from ..kernel.tasks import pause

        for timer in self._ticks:
            timer.stop()
        if self._unsubscribe is not None:
            self._unsubscribe()
        for t, tid in self._threads:
            if tid and t.is_alive():
                pause(self.ctx.conn, tid)
        if self.waits:
            self.wait_for_steps()

    def wait_for_steps(self) -> None:
        try:
            for t, _ in self._threads:
                t.join(JOIN_S)  # the caller closes the database next; a write still in flight would crash it
        except KeyboardInterrupt:
            pass


def run(ctx, task_id: str | None = None) -> None:
    app = BucephalusTUI(ctx, task_id)
    app.waits = False  # here, after the screen is given back, so the person can read why
    try:
        app.run()
    finally:
        if any(t.is_alive() for t, _ in app._threads):
            print(clean(f"A task is still working. Closing waits up to {JOIN_S} seconds for it. Ctrl+C again stops at once."), flush=True)
        app.wait_for_steps()
