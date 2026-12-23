import re
import shutil
import subprocess
from pathlib import Path

import pytest

from agent.control import conversations
from agent.execute.loop import run_task

UI = (Path(__file__).resolve().parents[1] / "src" / "agent" / "control" / "ui.js").read_text(encoding="utf-8")
CARDS = ("renderItem", "stateCard", "planCard", "runCard", "answerCard")


def _function(name: str) -> str:
    return re.search(rf"^function {name}\(.*?^}}", UI, re.S | re.M).group(0)


@pytest.fixture
def finished(ctx, scripted):
    cid = conversations.create(ctx.conn)["id"]
    tid = conversations.add_message(ctx, cid, "say hello", ["work"], None, None)["task_id"]
    scripted("cloud", '<final>{"answer": "hello"}</final>')
    run_task(ctx, tid)
    return cid, tid


def _item(ctx, cid):
    return conversations.thread(ctx, cid)["items"][0]


def test_a_conversation_item_has_every_field_the_cards_read(ctx, finished):
    read = {f for name in CARDS for f in re.findall(r"\bit\.(\w+)", _function(name))}
    assert "pr" in read and read <= set(_item(ctx, finished[0]))


def test_a_loose_task_has_every_field_the_cards_read(ctx, finished):
    read = {f for name in CARDS for f in re.findall(r"\bit\.(\w+)", _function(name))}
    built = re.search(r"async function looseItem.*?return \{(.*?)\};", UI, re.S).group(1)
    assert read <= set(re.findall(r"(\w+)\s*[:,]", built + ","))


def test_a_pull_request_shows_in_the_conversation(ctx, finished):
    cid, tid = finished
    assert _item(ctx, cid)["pr"] == {"url": None, "committed": False, "offerable": False}
    ctx.log.append(tid, "git.committed", {"sha": "a" * 40})
    assert _item(ctx, cid)["pr"]["offerable"] is True
    ctx.log.append(tid, "pr.opened", {"url": "https://github.example/o/r/pull/8"})
    assert _item(ctx, cid)["pr"] == {"url": "https://github.example/o/r/pull/8", "committed": True, "offerable": False}


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_run_card_draws_a_real_conversation_item(ctx, finished):
    import json

    stubs = """
const S = {rewind: null, changes: null, answers: new Map()}, esc = String, statusWord = String, secs = String, args = () => "";
const trail = () => ({step: null, waiting: false, live: "", tools: []}), toolCard = () => "", changesBody = () => "",
      rewindBody = () => "", TERMINAL = s => ["done", "failed", "halted"].includes(s), answerCard = it => it.answer;
"""
    code = stubs + _function("runCard") + f"\nconsole.log(runCard({json.dumps(_item(ctx, finished[0]))}));"
    r = subprocess.run(["node", "-"], input=code, capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    assert "hello" in r.stdout
