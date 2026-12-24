from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from agent import stream
from agent.kernel.tasks import load_task
from agent.kernel.types import TaskStatus
from agent.security.origin import IDE, LOCAL, is_channel, is_unattended, policy_for

acp = pytest.importorskip("acp")
s = acp.schema

ROOT = Path(__file__).resolve().parents[1]
FINAL = '<final>{"answer": "all done"}</final>'
LIST = '<action tool="list_dir">{"path": "work"}</action>'
WRITE = '<action tool="write_file">' + json.dumps({"path": "work/a.txt", "content": "x"}) + "</action>"
PLAN = json.dumps({"objective": "g", "steps": [{"id": "1", "intent": "look", "tools": ["list_dir"],
                                                "artifact_scope": ["work"]}]})


class Editor:
    def __init__(self, *answers):
        self.updates, self.asked, self.answers = [], [], list(answers)

    async def session_update(self, session_id, update, **_):
        self.updates.append(update)

    async def request_permission(self, options, session_id, tool_call, **_):
        self.asked.append((tool_call, [o.kind for o in options]))
        return s.RequestPermissionResponse(outcome=s.AllowedOutcome(option_id=self.answers.pop(0), outcome="selected"))

    def kinds(self):
        return [u.session_update for u in self.updates]


def drive(ctx, editor, script):
    from agent.channel.acp import BucephalusAgent

    async def go():
        a, b = socket.socketpair()
        ar, aw = await asyncio.open_connection(sock=a)
        cr, cw = await asyncio.open_connection(sock=b)
        server = asyncio.create_task(acp.run_agent(BucephalusAgent(ctx), aw, ar))
        conn = acp.connect_to_agent(editor, cw, cr)
        try:
            await conn.initialize(protocol_version=acp.PROTOCOL_VERSION)
            return await script(conn)
        finally:
            server.cancel()
            cw.close()
            aw.close()

    return asyncio.run(go())


async def _prompt(conn, cwd, text="do the thing"):
    sid = (await conn.new_session(cwd=str(cwd))).session_id
    r = await conn.prompt(session_id=sid, prompt=[s.TextContentBlock(type="text", text=text)])
    return sid, r


def test_initialize_offers_text_prompts_and_no_editor_files(ctx):
    async def script(conn):
        return await conn.initialize(protocol_version=acp.PROTOCOL_VERSION)

    r = drive(ctx, Editor(), script)
    assert r.protocol_version == acp.PROTOCOL_VERSION and r.agent_info.name == "bucephalus"
    assert not r.agent_capabilities.load_session


def test_plan_then_tool_calls_then_the_answer_in_order(ctx, workspace):
    ctx.config.autonomy.plan_required = True
    ctx.backends["cloud"].queue(PLAN, LIST, FINAL)
    ed = Editor("allow_once")
    _, r = drive(ctx, ed, lambda c: _prompt(c, workspace))
    assert r.stop_reason == "end_turn"
    k = ed.kinds()
    assert k.index("plan") < k.index("tool_call") < k.index("tool_call_update") < len(k) - 1
    assert k[-1] == "agent_message_chunk" and ed.updates[-1].content.text == "all done"
    assert ed.updates[k.index("plan")].entries[0].content == "look"
    assert ed.updates[k.index("tool_call_update")].status == "completed"
    assert ed.asked and ed.asked[0][1] == ["allow_once", "reject_once"]


def test_a_rejected_plan_runs_nothing(ctx, workspace):
    ctx.config.autonomy.plan_required = True
    ctx.backends["cloud"].queue(PLAN, LIST, FINAL)
    ed = Editor("reject_once")
    _, r = drive(ctx, ed, lambda c: _prompt(c, workspace))
    assert r.stop_reason == "end_turn" and "tool_call" not in ed.kinds()


def _park(ctx):
    ctx.config.autonomy.approve_scoped_writes = False
    ctx.config.autonomy.auto_review = False


def test_needs_approval_asks_the_editor_and_reject_blocks_the_tool(ctx, workspace):
    _park(ctx)
    ctx.backends["cloud"].queue(WRITE, FINAL)
    ed = Editor("reject_once")
    drive(ctx, ed, lambda c: _prompt(c, workspace))
    assert len(ed.asked) == 1 and ed.asked[0][1] == ["allow_once", "reject_once"]
    assert "write_file" in ed.asked[0][0].title
    assert not (workspace / "a.txt").exists()


def test_allow_runs_it_once_and_the_next_call_asks_again(ctx, workspace):
    _park(ctx)
    again = '<action tool="write_file">' + json.dumps({"path": "work/b.txt", "content": "y"}) + "</action>"
    ctx.backends["cloud"].queue(WRITE, again, FINAL)
    ed = Editor("allow_once", "reject_once")
    _, r = drive(ctx, ed, lambda c: _prompt(c, workspace))
    assert r.stop_reason == "end_turn" and len(ed.asked) == 2
    assert (workspace / "a.txt").read_text() == "x" and not (workspace / "b.txt").exists()


def test_cancel_stops_the_task(ctx, workspace, monkeypatch):
    at, gate, publish = threading.Event(), threading.Event(), stream.publish

    def held(tid, kind, data):
        if kind == "waiting" and data["step"] == 1:
            at.set()
            gate.wait(20)
        publish(tid, kind, data)

    monkeypatch.setattr(stream, "publish", held)
    ctx.backends["cloud"].queue(LIST, LIST.replace("work", "work/"), FINAL)

    async def script(conn):
        sid = (await conn.new_session(cwd=str(workspace))).session_id
        p = asyncio.create_task(conn.prompt(session_id=sid, prompt=[s.TextContentBlock(type="text", text="go")]))
        await asyncio.to_thread(at.wait, 20)
        await conn.cancel(session_id=sid)
        tid = ctx.conn.execute("SELECT id FROM tasks").fetchone()[0]
        for _ in range(500):
            if load_task(ctx.conn, tid).status == TaskStatus.PAUSED:
                break
            await asyncio.sleep(0.01)
        gate.set()
        return tid, await p

    ed = Editor()
    tid, r = drive(ctx, ed, script)
    assert r.stop_reason == "cancelled"
    assert load_task(ctx.conn, tid).status == TaskStatus.PAUSED
    assert not any(u.session_update == "agent_message_chunk" for u in ed.updates)


def test_a_working_folder_outside_the_root_is_refused(ctx, tmp_path_factory):
    outside = tmp_path_factory.mktemp("elsewhere")

    async def script(conn):
        with pytest.raises(acp.RequestError):
            await conn.new_session(cwd=str(outside))

    drive(ctx, Editor(), script)
    assert ctx.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0


def test_the_working_folder_becomes_the_task_scope_and_the_origin_is_ide(ctx, workspace):
    ctx.backends["cloud"].queue(FINAL)
    drive(ctx, Editor(), lambda c: _prompt(c, workspace))
    tid = ctx.conn.execute("SELECT id FROM tasks").fetchone()[0]
    t = load_task(ctx.conn, tid)
    assert t.origin == IDE and t.contract.artifact_scope == ["work"]


def test_the_ide_origin_gets_the_local_policy():
    assert policy_for(IDE) == policy_for(LOCAL)
    assert not is_channel(IDE) and not is_unattended(IDE)


def _cfg(tmp_path):
    (tmp_path / "c.yaml").write_text(
        f"db_path: {json.dumps(str(tmp_path / 'a.db'))}\nanchor_path: {json.dumps(str(tmp_path / 'a.anchor'))}\n"
        f"skills_path: {json.dumps(str(tmp_path / 'sk'))}\nroot: {json.dumps(str(tmp_path))}\n"
        "backends:\n  cloud: {kind: mock, model: m}\n  review: {kind: mock, model: r}\n", encoding="utf-8")
    return str(tmp_path / "c.yaml")


def test_bucephalus_acp_starts_and_answers_initialize(tmp_path):
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "PYTHONUTF8": "1"}

    class Quiet:
        async def session_update(self, *a, **k):
            pass

    async def go():
        async with acp.spawn_agent_process(Quiet(), sys.executable, "-m", "agent", "--config", _cfg(tmp_path), "acp",
                                           env=env, cwd=str(tmp_path)) as (conn, _):
            return await asyncio.wait_for(conn.initialize(protocol_version=acp.PROTOCOL_VERSION), 60)

    assert asyncio.run(go()).agent_info.name == "bucephalus"


def test_without_the_extra_it_fails_clearly(tmp_path):
    code = ("import sys; sys.modules['acp'] = None; from agent.cli import main; "
            f"sys.exit(main(['--config', {_cfg(tmp_path)!r}, 'acp']))")
    p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120,
                       env={**os.environ, "PYTHONPATH": str(ROOT / "src"), "PYTHONUTF8": "1"})
    assert p.returncode == 2 and "pip install" in p.stderr and "[ide]" in p.stderr


def test_a_done_task_with_a_commit_offers_the_draft_pr(ctx, workspace, monkeypatch):
    from agent.channel import acp as acp_channel
    from agent.github.pr import PrState

    monkeypatch.setattr(acp_channel, "pr_state", lambda conn, tid: PrState(committed=True, url=None))
    ctx.backends["cloud"].queue(FINAL)
    ed = Editor()
    drive(ctx, ed, lambda c: _prompt(c, workspace))
    text = ed.updates[-1].content.text
    assert text.startswith("all done") and "open a draft PR: bucephalus pr " in text


def _vscode_settings():
    doc = (ROOT / "docs" / "IDE.md").read_text(encoding="utf-8").split("## VS Code", 1)[1]
    return json.loads(doc.split("```json", 1)[1].split("```", 1)[0])


def test_the_documented_vscode_settings_keep_approvals_with_the_human():
    cfg = _vscode_settings()
    assert cfg["acp.autoApprovePermissions"] == "ask"
    args = cfg["acp.agents"]["Bucephalus"]["args"]
    assert args[0] == "--config" and args[2:] == ["acp"]


def test_the_documented_vscode_command_line_starts_bucephalus_acp(tmp_path):
    args = _vscode_settings()["acp.agents"]["Bucephalus"]["args"]
    args = [_cfg(tmp_path) if a == args[1] else a for a in args]
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "PYTHONUTF8": "1"}

    class Quiet:
        async def session_update(self, *a, **k):
            pass

    async def go():
        async with acp.spawn_agent_process(Quiet(), sys.executable, "-m", "agent", *args,
                                           env=env, cwd=str(tmp_path)) as (conn, _):
            return await asyncio.wait_for(conn.initialize(protocol_version=acp.PROTOCOL_VERSION), 60)

    assert asyncio.run(go()).agent_info.name == "bucephalus"


async def _blocks(conn, cwd, *blocks):
    sid = (await conn.new_session(cwd=str(cwd))).session_id
    return sid, await conn.prompt(session_id=sid, prompt=list(blocks))


IMAGE = s.ImageContentBlock(type="image", data="aGk=", mime_type="image/png")
SOUND = s.AudioContentBlock(type="audio", data="aGk=", mime_type="audio/wav")
LINK = s.ResourceContentBlock(type="resource_link", name="notes.txt", uri="file:///x/work/notes.txt")
SHOWN = s.EmbeddedResourceContentBlock(type="resource", resource=s.TextResourceContents(uri="file:///x/b.txt", text="inside"))


def _goals(ctx):
    return [json.loads(r[0])["goal"] for r in ctx.conn.execute("SELECT contract_json FROM tasks ORDER BY created_at")]


def test_parts_of_a_prompt_that_are_not_used_are_named(ctx, workspace):
    ctx.backends["cloud"].queue(FINAL)
    ed = Editor()
    drive(ctx, ed, lambda c: _blocks(c, workspace, s.TextContentBlock(type="text", text="read this"), IMAGE, SOUND, LINK, SHOWN))
    said = ed.updates[0].content.text
    assert ed.updates[0].session_update == "agent_message_chunk" and "not used" in said
    assert "image" in said and "audio" in said and "embedded file" in said
    assert ed.updates[-1].content.text == "all done"
    assert _goals(ctx) == ["read this\nnotes.txt (file:///x/work/notes.txt)"], "a link to a file is passed on"


def test_a_prompt_of_only_an_image_starts_nothing_and_says_why(ctx, workspace):
    ed = Editor()
    _, r = drive(ctx, ed, lambda c: _blocks(c, workspace, IMAGE))
    assert r.stop_reason == "end_turn" and "not used" in ed.updates[-1].content.text and _goals(ctx) == []


@pytest.mark.parametrize("where", ["the plan", "the run", "the question"])
def test_the_session_is_free_again_after_an_error(ctx, workspace, monkeypatch, where):
    from agent.channel import acp as acp_channel

    agents, real = [], acp_channel.BucephalusAgent.__init__
    monkeypatch.setattr(acp_channel.BucephalusAgent, "__init__", lambda self, c: agents.append(self) or real(self, c))
    ed = Editor("allow_once")
    boom = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("broken pipe"))  # noqa: E731
    with monkeypatch.context() as m:
        if where == "the plan":
            ctx.config.autonomy.plan_required = True
            m.setattr(acp_channel, "draft_plan", boom)
        elif where == "the run":
            m.setattr(acp_channel, "run_task", boom)
        else:
            _park(ctx)
            ctx.backends["cloud"].queue(WRITE)
            m.setattr(ed, "request_permission", boom)

        async def script(conn):
            sid = (await conn.new_session(cwd=str(workspace))).session_id
            text = [s.TextContentBlock(type="text", text="go")]
            first = await conn.prompt(session_id=sid, prompt=text)
            stuck = dict(agents[0].running)
            m.undo()
            ctx.config.autonomy.plan_required = False
            ctx.backends["cloud"].queue(FINAL)
            return first, stuck, await conn.prompt(session_id=sid, prompt=text)

        first, stuck, second = drive(ctx, ed, script)
    said = [u.content.text for u in ed.updates if u.session_update == "agent_message_chunk"]
    assert first.stop_reason == "end_turn" and stuck == {} and "failed" in said[0]
    assert second.stop_reason == "end_turn" and said[-1] == "all done"


def test_the_question_of_a_child_task_reaches_the_editor(ctx, workspace, monkeypatch):
    from agent.channel import acp as acp_channel
    from agent.execute.loop import TaskResult
    from agent.kernel.tasks import create_task
    from agent.kernel.types import Budget, TaskContract

    runs = []

    def run(c, tid):
        runs.append(tid)
        if len(runs) > 1:
            return TaskResult(tid, "done", answer="all done")
        child = create_task(c.conn, c.log, TaskContract(goal="part", artifact_scope=["work"]), Budget(usd=0.1, seconds=60), parent_id=tid)
        aid = c.request_approval(child, c.tools.get("write_file"), {"path": "work/c.txt", "content": "x"}, "needs you", 0)
        return TaskResult(tid, "paused", reason="its child waits", approval_id=aid)

    monkeypatch.setattr(acp_channel, "run_task", run)
    ed = Editor("allow_once")
    drive(ctx, ed, lambda c: _prompt(c, workspace))
    assert len(ed.asked) == 1 and "work/c.txt" in ed.asked[0][0].title
    assert runs[0] == runs[1] and ed.updates[-1].content.text == "all done"


def test_an_approval_without_a_preview_still_reaches_the_editor(ctx, workspace, monkeypatch):
    _park(ctx)
    ctx.backends["cloud"].queue(WRITE, FINAL)
    pending = type(ctx).pending_approvals
    monkeypatch.setattr(type(ctx), "pending_approvals", lambda self, *a, **k: [{**x, "preview": ""} for x in pending(self, *a, **k)])
    ed = Editor("reject_once")
    drive(ctx, ed, lambda c: _prompt(c, workspace))
    assert len(ed.asked) == 1 and "write_file" in ed.asked[0][0].title
