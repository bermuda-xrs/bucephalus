from __future__ import annotations

import ast
import asyncio
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest
import yaml
from conftest import make_config

from agent import cli, gitmode
from agent import config as config_mod
from agent.execute.loop import TaskResult
from agent.execute.shadow import ShadowRepo
from agent.kernel.tasks import create_task
from agent.kernel.types import Budget, TaskContract
from agent.platform import darwin

SRC = Path(__file__).resolve().parents[1] / "src" / "agent"
NL, ESC, OVERRIDE = chr(10), chr(27), chr(0x202E)
BRACKETS = "match [/a-z] and [red]not a colour"
needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


@pytest.fixture
def main(ctx, monkeypatch, capsys):
    monkeypatch.setenv("COLUMNS", "400")
    monkeypatch.setattr(cli.AgentContext, "open", classmethod(lambda cls, path: ctx))
    monkeypatch.setattr(ctx, "close", lambda: None)

    def run(*argv):
        capsys.readouterr()
        code = cli.main(list(argv))
        return code, capsys.readouterr().out
    return run


def _park(ctx, task, content):
    return ctx.request_approval(task, ctx.tools.get("write_file"), {"path": "work/x.txt", "content": content}, BRACKETS, 0)


# ---- C1

def test_an_answer_with_square_brackets_does_not_make_a_finished_task_look_failed(main, task, monkeypatch):
    monkeypatch.setattr(cli, "run_task", lambda ctx, tid: TaskResult(tid, "done", answer=BRACKETS + " :smile:", steps=1))
    code, out = main("run", task.id)
    assert code == 0 and BRACKETS + " :smile:" in out


def test_an_answer_cannot_send_control_characters_to_the_terminal(main, task, monkeypatch):
    monkeypatch.setattr(cli, "run_task", lambda ctx, tid: TaskResult(tid, "done", answer=f"a{ESC}]0;x{chr(7)}b{OVERRIDE}c{chr(0x9b)}d", steps=1))
    code, out = main("run", task.id)
    assert code == 0 and "a]0;xbcd" in out and not re.search("[\x00-\x09\x0b-\x1f\x7f-\x9f\u202e]", out)


def test_an_approval_with_square_brackets_can_be_listed(main, ctx, task):
    aid = _park(ctx, task, BRACKETS + "x" * 300)
    code, out = main("approvals")
    assert code == 0 and aid in out and out.count(BRACKETS) >= 2


def test_an_approval_shows_hidden_characters_instead_of_dropping_them(main, ctx, task):
    aid = _park(ctx, task, "x")
    ctx.conn.execute("UPDATE approvals SET tool=?, preview=?, reason=? WHERE id=?",
                     (f"t{ESC}[8m", f"rm{OVERRIDE}x", f"why{ESC}[2K", aid))
    code, out = main("approvals")
    assert code == 0 and ESC not in out and OVERRIDE not in out
    assert "t" + chr(92) + "x1b[8m" in out and "rm" + chr(92) + "u202ex" in out and "why" + chr(92) + "x1b[2K" in out


def test_every_list_prints_outside_text_as_it_is(main, ctx, workspace):
    from agent import schedule
    from agent.retries import notice

    text = f"{BRACKETS}{ESC}[31m"
    t = create_task(ctx.conn, ctx.log, TaskContract(goal=text, artifact_scope=["work"]), Budget(usd=1.0, seconds=600))
    schedule.add(ctx.conn, "0 4 * * *", TaskContract(goal=text, artifact_scope=["work"]), Budget(usd=1.0, seconds=60), anchor=ctx.anchor)
    ctx.skills.store(name=text, body="b", contract={"applies_when": "x"}, provenance={"drafted_by": "human"}, status="candidate")
    ctx.conn.execute("INSERT INTO monitor_flags(task_id, severity, finding, created_at) VALUES (?,?,?,?)", (t.id, "warn", text, time.time()))
    ctx.conn.commit()
    notice(ctx, t.id, "budget.warning", {"text": text})
    main("search", "--rebuild")
    for argv in (("status",), ("schedule", "list"), ("skills",), ("alerts",), ("notifications", "--all"), ("search", "colour")):
        code, out = main(*argv)
        assert BRACKETS in out and ESC not in out, (argv, code, out)


def test_an_error_with_square_brackets_is_still_reported(main, monkeypatch):
    def fail(*a):
        raise RuntimeError(BRACKETS)

    monkeypatch.setattr(cli, "load_task", fail)
    code, out = main("plan", "t_x")
    assert code == 1 and f"RuntimeError: {BRACKETS}" in out


def test_a_diff_and_a_headless_run_print_no_control_characters(ctx, monkeypatch, capsys):
    from types import SimpleNamespace

    from agent.execute import cli as execute_cli
    from agent.execute import diffview

    monkeypatch.setattr(diffview, "task_diffs", lambda *a: [
        {"step": 1, "tools": [f"write_file({ESC}[2J)"], "diff": f"+a{ESC}[31mb\n+c\td", "truncated": False}])
    assert execute_cli.cmd_diff(ctx, SimpleNamespace(task_id="t", step=None), None) == 0
    out = capsys.readouterr().out
    assert ESC not in out and "+a[31mb\n+c\td" in out

    def fail(*a):
        raise RuntimeError(f"bad{ESC}[2J")

    monkeypatch.setattr(execute_cli, "run_task", fail)
    args = cli.build_parser().parse_args(["exec", "do it", "--scope", "work"])
    assert execute_cli.cmd_exec(ctx, args, None) == 1
    assert ESC not in capsys.readouterr().err


def _calls(tree, *names):
    for n in ast.walk(tree):
        if isinstance(n, ast.Call) and getattr(n.func, "attr", getattr(n.func, "id", "")) in names:
            yield n


def test_no_command_can_print_outside_text_another_way():
    # the console of the command line reads no markup and drops control characters; this finds what goes around it
    found = []
    for f in SRC.rglob("*.py"):
        tree = ast.parse(f.read_text(encoding="utf-8"))
        where = f.relative_to(SRC).as_posix()
        for c in _calls(tree, "Console"):
            found.append(f"{where}:{c.lineno}: a second console")
        for c in _calls(tree, "print", "add_row", "status"):
            for s in ast.walk(c):
                if isinstance(s, ast.Constant) and isinstance(s.value, str) and re.search(r"\[/|\[(bold|dim|red|green|yellow)\]", s.value):
                    found.append(f"{where}:{s.lineno}: markup is printed as it is: {s.value!r}")
            if isinstance(c.func, ast.Name) and c.func.id == "print" and not all(
                    isinstance(a, ast.Constant) or getattr(getattr(a, "func", None), "id", "") == "clean" for a in c.args):
                found.append(f"{where}:{c.lineno}: a bare print of text that was not cleaned")
        for c in _calls(tree, "from_markup"):
            found.append(f"{where}:{c.lineno}: markup")
    assert not found, "\n".join(found)


# ---- C1 and C5, terminal screen

def _shown(app, sel):
    return str(app.query_one(sel).render())


def _labels(app, sel):
    from textual.widgets import Label

    return [str(x.render()) for x in app.query_one(sel).query(Label)]


def test_the_terminal_screen_shows_outside_text_as_it_is(ctx, task):
    from agent.control import conversations as conv
    from agent.tui.app import BucephalusTUI
    from textual.widgets import RichLog, Tree

    text = f"[/a-z]{ESC}[2J"
    conv.create(ctx.conn, text)
    ctx.log.append(task.id, "tool.intent", {"tool": "grep", "step": 0, "preview": text})
    ctx.log.append(task.id, "integrity.halt", {"reason": text})
    aid = _park(ctx, task, "x")
    ctx.conn.execute("UPDATE approvals SET tool=?, preview=? WHERE id=?", (text, text, aid))

    async def go():
        app = BucephalusTUI(ctx, task.id)
        async with app.run_test(size=(160, 50)) as pilot:
            await pilot.pause(0.3)
            app._model = text
            app.refresh_budget()
            app._apply_live("token", {"text": text})
            app._apply_live("notice", {"text": text})
            app.notify(f"drafting failed: {text}", severity="error")
            app.render_thread({"items": [{"goal": text, "answer": text, "status": "done"}]})
            for tab in ("approvals", "alerts_tab", "run"):
                app.query_one("TabbedContent").active = tab
                await pilot.pause(0.3)
            seen = {"conversations": " ".join(_labels(app, "#convs")), "needs": " ".join(_labels(app, "#needs")),
                    "trail": str(app.query_one("#trail", Tree).root.children[0].label),
                    "bar": _shown(app, "#budget"), "thread": _shown(app, "#thread"),
                    "notices": " ".join(n.message for n in app._notifications)}
            for name in ("queue", "alerts", "output"):
                seen[name] = "".join(s.text for s in app.query_one(f"#{name}", RichLog).lines)
            return seen

    for where, got in asyncio.run(go()).items():
        assert "[/a-z]" in got and ESC not in got, (where, got)


def _drafted(ctx, goal):
    from agent.control import conversations as conv
    from agent.kernel.tasks import load_task
    from agent.plan.planner import draft_plan

    cid = conv.create(ctx.conn, goal)["id"]
    tid = conv.add_message(ctx, cid, goal, ["work"], None, None)["task_id"]
    draft_plan(ctx, load_task(ctx.conn, tid))
    return cid, tid


def _plan_status(ctx, tid):
    return ctx.conn.execute("SELECT status FROM plans WHERE task_id=? ORDER BY created_at DESC, rowid DESC", (tid,)).fetchone()[0]


@pytest.mark.parametrize("away", ["other task", "new", "same task, new plan"])
def test_send_back_ends_when_its_plan_is_no_longer_the_one_shown(ctx, workspace, away):
    from agent.kernel.tasks import load_task
    from agent.plan.planner import draft_plan
    from agent.tui.app import BucephalusTUI

    _, first = _drafted(ctx, "first")
    _, second = _drafted(ctx, "second")

    async def go():
        app = BucephalusTUI(ctx, first)
        async with app.run_test(size=(140, 44)) as pilot:
            app.action_send_back()
            goal = app.query_one("#goal")
            goal.value = "half a reason"
            if away == "other task":
                app.attach(second)
            elif away == "new":
                app.action_new()
            else:
                ctx.backends["cloud"].queue(json.dumps({"objective": "another", "steps": [{"id": "1", "intent": "i", "tools": []}]}))
                draft_plan(ctx, load_task(ctx.conn, first))
                app.attach(first)
            assert app.mode == "ask" and "send it back" not in goal.placeholder.lower() and goal.value == ""
            await pilot.pause(0.1)
    asyncio.run(go())
    assert _plan_status(ctx, first) == _plan_status(ctx, second) == "drafted"


def test_send_back_stays_while_its_own_task_is_redrawn(ctx, workspace):
    from agent.tui.app import BucephalusTUI

    _, tid = _drafted(ctx, "first")

    async def go():
        app = BucephalusTUI(ctx, tid)
        async with app.run_test(size=(140, 44)):
            app.action_send_back()
            app.attach(tid)
            app.submit("use a table")
    asyncio.run(go())
    assert _plan_status(ctx, tid) == "rejected"


def test_opening_an_empty_conversation_leaves_no_task_to_sign_or_decide(ctx, workspace):
    from agent.control import conversations as conv
    from agent.tui.app import BucephalusTUI

    _, tid = _drafted(ctx, "first")
    empty = conv.create(ctx.conn, "empty")["id"]

    async def go():
        app = BucephalusTUI(ctx, tid)
        async with app.run_test(size=(140, 44)):
            app.open_conversation(empty)
            assert app.conv_id == empty and app.task_id is None and app.plan is None
            app.action_sign()
    asyncio.run(go())
    assert _plan_status(ctx, tid) == "drafted"


def test_a_key_press_decides_only_the_approval_that_is_on_screen(ctx, task):
    from agent.tui.app import BucephalusTUI

    first = _park(ctx, task, "one")

    async def go():
        app = BucephalusTUI(ctx, task.id)
        async with app.run_test(size=(140, 44)):
            ctx.resolve_approval(first, False)
            second = _park(ctx, task, "two")
            app.action_allow()
            assert [a["id"] for a in ctx.pending_approvals(task.id)] == [second], "it allowed a request nobody was shown"
    asyncio.run(go())


# ---- Z33

def test_an_update_that_arrives_while_the_screen_closes_is_dropped(ctx, task):
    from agent.tui.app import BucephalusTUI

    async def go():
        app = BucephalusTUI(ctx, task.id)
        real = app._close_all
        late = []

        async def close_then_update():
            await real()
            app._on_live("token", {"text": "late"})
            app._on_live("step", {"spent_usd": 0.1})
            app._ui(app._after_change, task.id)
            app._ui(late.append, 1)
            app.refresh_side()
            app._spin()

        app._close_all = close_then_update
        async with app.run_test(size=(140, 44)) as pilot:
            await pilot.pause(0.1)
        return late
    assert asyncio.run(go()) == []


# ---- C2

@needs_git
def test_a_changed_file_with_a_space_in_its_name_is_one_name(tmp_path):
    root = tmp_path / "project"
    (root / "work").mkdir(parents=True)
    repo = ShadowRepo(tmp_path / "state" / "t1", root, ["work"])
    a = repo.checkpoint("a")
    names = ["work/my notes.txt", "work/σημειώσεις ένα.txt"]
    for n in names:
        (root / n).write_text("x", encoding="utf-8")
    b = repo.checkpoint("b")
    assert sorted(repo.changed(a, b)) == sorted(names) and repo.changed(b, b) == []


@pytest.fixture
def git_repo(tmp_path):
    root = tmp_path / "r"
    root.mkdir()
    for a in (("init", "-q"), ("commit", "-q", "--allow-empty", "-m", "base")):
        subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *a], check=True)
    return root


@needs_git
def test_a_merge_conflict_names_the_file_as_it_is(git_repo):
    name = "δύο λέξεις.txt"
    tips = []
    for who in ("one", "two"):
        path, _, _ = gitmode.add_worktree(git_repo, who, f"bucephalus/{who}")
        (path / "work").mkdir()
        (path / "work" / name).write_text(who, encoding="utf-8")
        tips.append(gitmode.commit_scope(path, ["work"], f"bucephalus/{who}", "m"))
    with pytest.raises(gitmode.MergeConflict, match=name):
        gitmode.merge_into(git_repo, "bucephalus/one", tips[1], "m")
    assert gitmode.merge_into(git_repo, "bucephalus/one", tips[0], "m")


# ---- C3 and Z5, evidence

def _wrote(ctx, task, path: Path):
    from agent.kernel.types import Taint
    from agent.ledger.artifacts import write_artifact

    write_artifact(ctx.conn, task.id, "tool_output", json.dumps({"ok": True, "path": str(path)}) + f"{NL}---{NL}",
                   Taint.USER, origin={"tool": "write_file"})


def test_a_file_that_is_not_utf8_is_shown_as_evidence(ctx, task, workspace):
    from agent.execute.evidence import written_files

    p = Path(os.path.realpath(workspace)) / "old.txt"
    p.write_bytes("café".encode("latin-1") + b" ok")
    _wrote(ctx, task, p)
    shown, _ = written_files(ctx, task)
    assert len(shown) == 1 and "caf" in shown[0] and " ok" in shown[0]


def test_a_checker_is_told_when_the_file_it_sees_was_cut(ctx, task, workspace):
    from agent.execute.evidence import written_files

    p = Path(os.path.realpath(workspace)) / "long.txt"
    p.write_text("x" * 1600, encoding="utf-8")
    _wrote(ctx, task, p)
    assert "[cut: 100 more characters]" in written_files(ctx, task)[0][0]


def test_a_checker_is_told_when_some_written_files_are_not_shown(ctx, task, workspace):
    from agent.execute.evidence import written_files

    for i in range(5):
        p = Path(os.path.realpath(workspace)) / f"{i}.txt"
        p.write_text("x", encoding="utf-8")
        _wrote(ctx, task, p)
    shown = written_files(ctx, task)[0]
    assert len(shown) == 4 and "2 more written files are not shown" in shown[0]


# ---- C4

def test_a_decision_without_yes_or_no_decides_nothing(main, ctx, task):
    aid = _park(ctx, task, "x")
    code, out = main("approvals", "--decide", aid)
    assert code == 2 and "--yes" in out and "--no" in out
    assert [a["id"] for a in ctx.pending_approvals()] == [aid]


@pytest.mark.parametrize("flag, said", [("--yes", "approved"), ("--no", "denied")])
def test_a_decision_with_yes_or_no_is_taken(main, ctx, task, flag, said):
    aid = _park(ctx, task, "x")
    assert main("approvals", "--decide", aid, flag) == (0, f"{aid} → {said}\n")
    assert ctx.pending_approvals() == []


def test_yes_and_no_together_are_refused(main, ctx, task):
    aid = _park(ctx, task, "x")
    with pytest.raises(SystemExit):
        main("approvals", "--decide", aid, "--yes", "--no")
    assert [a["id"] for a in ctx.pending_approvals()] == [aid]


# ---- C6: `ps -o lstart=` writes the date in the language of LC_ALL

LSTART = {"C": "Thu Sep 25 12:00:01 2026", "de_DE.UTF-8": "Do 25 Sep 12:00:01 2026", "el_GR.UTF-8": "Πέμ 25 Σεπ 12:00:01 2026"}


@pytest.mark.parametrize("lang", ["de_DE.UTF-8", "el_GR.UTF-8"])
def test_macos_reads_a_start_time_whatever_the_language_of_the_mac(monkeypatch, lang):
    def ps(argv, **kw):
        env = kw.get("env") or os.environ
        said = env.get("LC_ALL") or env.get("LC_TIME") or env.get("LANG") or "C"
        return subprocess.CompletedProcess(argv, 0, LSTART[said] + NL, "")

    monkeypatch.setenv("LC_ALL", lang)
    monkeypatch.setattr(darwin.subprocess, "run", ps)
    want = int(time.mktime((2026, 9, 25, 12, 0, 1, 0, 0, -1)))
    assert darwin.process_start_time(1) == want


# ---- C7

@needs_git
def test_a_branch_that_could_not_be_made_is_not_reported_open(git_repo):
    subprocess.run(["git", "-C", str(git_repo), "branch", "bucephalus"], check=True)  # its name is taken as a file
    with pytest.raises(gitmode.GitModeError, match="bucephalus/t_1"):
        gitmode.open_branch(git_repo, "bucephalus/t_1")


@needs_git
def test_a_branch_that_is_already_there_is_open(git_repo):
    assert gitmode.open_branch(git_repo, "bucephalus/t_1") == "bucephalus/t_1"
    assert gitmode.open_branch(git_repo, "bucephalus/t_1") == "bucephalus/t_1"


# ---- Z1

def test_a_name_that_ends_in_a_line_break_is_refused(ctx):
    from agent.control import webhooks
    from agent.execute import isolate
    from agent.github import intake

    with pytest.raises(webhooks.Refused):
        webhooks.create(ctx, "hook" + NL, "text", "work")
    with pytest.raises(webhooks.Refused):
        webhooks.create(ctx, "hook", "text", "work" + NL)
    assert intake.allow(ctx.conn, "someone" + NL, "trigger") == "someone", "the allowlist strips a name before it checks it"
    with pytest.raises(ValueError):
        isolate.unregister(lambda *a: pytest.fail("a distro was unregistered"), f"{isolate.PREFIX}1-0123abcd{NL}")


def test_no_name_check_lets_a_final_line_break_through():
    # `$` also matches before a final line break, so a pattern that ends in it is only safe with fullmatch
    found = []
    for f in SRC.rglob("*.py"):
        text = f.read_text(encoding="utf-8")
        for name in re.findall(r"^(\w+) = re\.compile\(rf?\"\^[^\n]*\$\"\)$", text, re.M):
            for g in SRC.rglob("*.py"):
                if (g == f or name in g.read_text(encoding="utf-8")) and re.search(
                        rf"\b{name}(?: if [^)]*\))?\.match\(", g.read_text(encoding="utf-8")):
                    found.append(f"{g.relative_to(SRC).as_posix()}: {name}.match")
    assert not [x for x in found if "_ENTRY_RX" not in x], found


# ---- Z2

def test_an_exported_line_in_the_env_file_is_read(tmp_path, monkeypatch):
    for k in ("BUC_TEST_A", "BUC_TEST_B", "BUC_TEST_C", "exported"):
        monkeypatch.setenv(k, "")
        monkeypatch.delenv(k)
    p = tmp_path / ".env"
    p.write_text("export BUC_TEST_A=1\nexport\tBUC_TEST_B='two words'\nBUC_TEST_C=3\nexported=4\nexport BUC_TEST_D\n", encoding="utf-8")
    config_mod.load_dotenv(p)
    assert [os.environ.get(k) for k in ("BUC_TEST_A", "BUC_TEST_B", "BUC_TEST_C", "exported")] == ["1", "two words", "3", "4"]
    assert not [k for k in os.environ if k.lower().startswith("export ")]


# ---- Z3

def _raw(tmp_path):
    return make_config(tmp_path).model_dump(mode="json")


def test_an_empty_section_or_setting_means_its_defaults(tmp_path):
    raw = _raw(tmp_path)
    raw.update(limits=None, gate=None, hooks={"pre_tool": None}, mcp_servers=None, github={"notify": None, "merge": None},
               channels={"telegram": None}, db_path=None, active_local_tier=None)
    cfg = config_mod.config_from_raw(raw)
    assert cfg.limits == config_mod.Limits() and cfg.gate == config_mod.GateConfig() and cfg.hooks.pre_tool == []
    assert cfg.mcp_servers == {} and cfg.github.merge == "when-green" and cfg.github.notify.strangers is True
    assert cfg.channels.telegram.allowed_senders == [] and cfg.db_path == "./agent.db"
    assert cfg.active_local_tier is None, "null is a value of its own here"


@pytest.mark.parametrize("text", ["", "# nothing yet\n", "---\n"])
def test_an_empty_config_file_starts_with_the_defaults(tmp_path, monkeypatch, text):
    monkeypatch.setenv("BUCEPHALUS_DATA_DIR", str(tmp_path))
    p = tmp_path / "config.yaml"
    p.write_text(text, encoding="utf-8")
    cfg = config_mod.load_config(p)
    assert cfg.limits == config_mod.Limits() and set(cfg.backends) == {"cloud", "review"}


def test_an_empty_section_in_a_real_file_loads(tmp_path, monkeypatch):
    monkeypatch.setenv("BUCEPHALUS_DATA_DIR", str(tmp_path))
    raw = {k: v for k, v in _raw(tmp_path).items() if k in ("backends", "autonomy")}
    p = tmp_path / "config.yaml"
    p.write_text(yaml.safe_dump(raw) + "limits:\ncost:\n", encoding="utf-8")
    assert config_mod.load_config(p).limits == config_mod.Limits()


# ---- Z5

def test_a_cut_text_in_a_list_carries_a_mark(main, ctx, workspace):
    from agent import schedule

    goal = "g" * 60
    create_task(ctx.conn, ctx.log, TaskContract(goal=goal, artifact_scope=["work"]), Budget(usd=1.0, seconds=600))
    schedule.add(ctx.conn, "0 4 * * *", TaskContract(goal=goal, artifact_scope=["work"]), Budget(usd=1.0, seconds=60), anchor=ctx.anchor)
    for argv in (("status",), ("schedule", "list")):
        assert "ggg..." in main(*argv)[1], argv


def test_a_long_finding_is_shown_whole_and_more_than_twenty_are_counted(main, ctx, task):
    for i in range(23):
        ctx.conn.execute("INSERT INTO monitor_flags(task_id, severity, finding, created_at) VALUES (?,?,?,?)",
                         (task.id, "warn", "f" * 100 + "END", time.time() + i))
    ctx.conn.commit()
    out = main("alerts")[1]
    assert "END" in out and "3 more" in out


def test_a_long_message_to_telegram_says_that_it_was_cut(ctx):
    from agent.channel import telegram

    tx = telegram.FakeTransport()
    bot = telegram.TelegramBot(ctx, tx)
    for n in (4000, 5000):
        assert bot._send(1, "x" * n)
    assert [m["text"] for m in tx.sent] == ["x" * 4000, "x" * 3960 + " [cut: 1040 more characters]"]


def test_a_model_is_told_when_a_line_or_an_earlier_answer_was_cut(ctx, task, workspace):
    from agent.execute.tools.files import tool_grep

    (workspace / "a.txt").write_text("needle " + "y" * 400, encoding="utf-8")
    assert "[cut: 107 more characters]" in tool_grep(ctx, task, "needle", "work")["matches"][0]["text"]


def test_the_planner_is_told_when_names_or_a_file_were_cut(ctx, workspace):
    from agent.plan.planner import _read_only_survey

    for i in range(82):
        (workspace / f"f{i:03d}.txt").write_text("x", encoding="utf-8")
    (workspace / "f000.txt").write_text("x" * 2001, encoding="utf-8")
    t = create_task(ctx.conn, ctx.log, TaskContract(goal="g", artifact_scope=["work", "work/f000.txt", "work/f001.txt"]),
                    Budget(usd=1.0, seconds=60))
    said = _read_only_survey(ctx, t)
    assert "[and 2 more names]" in said and said.count("[cut here: the file goes on]") == 1


def test_a_notice_that_was_cut_ends_in_a_mark():
    from agent.github.notify import plain

    assert plain("x" * 200) == "x" * 200
    assert plain("x" * 201) == "x" * 197 + "..."
