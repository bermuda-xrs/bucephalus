from __future__ import annotations

import asyncio
import json
import os

import acp
from acp import schema as s

from .. import __version__, stream
from ..control import conversations
from ..execute.loop import is_done, run_task
from ..github.pr import pr_state
from ..kernel.tasks import load_task, set_status
from ..kernel.types import TaskStatus
from ..plan.planner import approve_plan, draft_plan, reject_plan
from ..security.capabilities import within_scope
from ..security.origin import IDE
from ..shown import short

ALLOW, REJECT = "allow_once", "reject_once"
OPTIONS = [s.PermissionOption(option_id=ALLOW, name="Allow once", kind="allow_once"),
           s.PermissionOption(option_id=REJECT, name="Reject", kind="reject_once")]


def _text(t: str) -> s.TextContentBlock:
    return s.TextContentBlock(type="text", text=t)


def _read(prompt: list) -> tuple[str, str]:
    used, unused = [], []
    for b in prompt:
        kind = getattr(b, "type", "")
        if kind == "text":
            used.append(b.text)
        elif kind == "resource_link":
            used.append(" ".join(f"{b.name} ({b.uri})".split()))
        else:
            unused.append({"resource": "embedded file"}.get(kind, kind or "unknown part"))
    note = (f"These parts of your prompt were not used: {', '.join(dict.fromkeys(unused))}. "
            "Only text and links to files are read here.") if unused else ""
    return chr(10).join(used), note


def _update(e: dict):
    p = e["payload"]
    if e["type"] == "tool.intent":
        return s.ToolCallStart(session_update="tool_call", tool_call_id=p["key"], title=p.get("preview") or p["tool"],
                               name=p["tool"], status="in_progress")
    if e["type"] == "tool.receipt":
        return s.ToolCallProgress(session_update="tool_call_update", tool_call_id=p["key"],
                                  status="completed" if p.get("ok") else "failed")
    return None


def _answer(a) -> str:
    if isinstance(a, dict) and set(a) == {"answer"}:
        a = a["answer"]
    return a if isinstance(a, str) else json.dumps(a, indent=2, default=str)


class BucephalusAgent:
    def __init__(self, ctx):
        self.ctx = ctx
        self.client = None
        self.scope: dict[str, str] = {}
        self.running: dict[str, str] = {}
        self.cancelled: set[str] = set()

    def on_connect(self, conn) -> None:
        self.client = conn

    async def initialize(self, protocol_version: int, **_):
        return s.InitializeResponse(
            protocol_version=acp.PROTOCOL_VERSION,
            agent_capabilities=s.AgentCapabilities(load_session=False, prompt_capabilities=s.PromptCapabilities()),
            agent_info=s.Implementation(name="bucephalus", title="Bucephalus", version=__version__))

    async def new_session(self, cwd: str, **_):
        root = self.ctx.config.root
        ok, why = within_scope({"path": cwd}, ["."], root)
        if not ok or not os.path.isdir(cwd):
            raise acp.RequestError.invalid_params({"cwd": cwd, "why": why or "not a folder"})
        sid = conversations.create(self.ctx.conn, f"editor: {os.path.basename(cwd.rstrip('/' + chr(92)))}")["id"]
        self.scope[sid] = os.path.relpath(os.path.abspath(cwd), os.path.abspath(root)).replace(chr(92), "/")
        return s.NewSessionResponse(session_id=sid)

    async def cancel(self, session_id: str, **_) -> None:
        tid = self.running.get(session_id)
        if tid is None:
            return
        self.cancelled.add(session_id)
        task = load_task(self.ctx.conn, tid)
        if task.status in (TaskStatus.PENDING, TaskStatus.RUNNING):
            set_status(self.ctx.conn, self.ctx.log, task, TaskStatus.PAUSED, "human requested")

    async def _ask(self, sid: str, call_id: str, title: str, whole: str = "") -> bool | None:
        r = await self.client.request_permission(
            session_id=sid, options=OPTIONS,
            tool_call=s.ToolCallUpdate(tool_call_id=call_id, title=title, status="pending",
                                       content=[s.ContentToolCallContent(type="content", content=_text(whole))] if whole else None))
        if sid in self.cancelled or not isinstance(r.outcome, s.AllowedOutcome):
            return None
        return r.outcome.option_id == ALLOW

    async def prompt(self, prompt: list, session_id: str, **_):
        if session_id not in self.scope:
            raise acp.RequestError.invalid_params({"session_id": session_id})
        ctx, sid = self.ctx, session_id
        text, unused = _read(prompt)
        if unused or not text.strip():
            await self.client.session_update(session_id=sid, update=s.AgentMessageChunk(
                session_update="agent_message_chunk", content=_text(unused or "The prompt is empty, so nothing was started.")))
        if not text.strip():
            return s.PromptResponse(stop_reason="end_turn")
        tid = conversations.add_message(ctx, sid, text, [self.scope[sid]], None, None, origin=IDE)["task_id"]
        self.running[sid] = tid
        self.cancelled.discard(sid)
        loop, q, seen = asyncio.get_running_loop(), asyncio.Queue(), [-1]

        def put(u) -> None:
            loop.call_soon_threadsafe(q.put_nowait, u)

        def flush() -> None:
            for e in ctx.log.events(tid, since_seq=seen[0]):
                seen[0] = e["seq"]
                if (u := _update(e)) is not None:
                    put(u)

        def live(kind: str, data: dict) -> None:
            if kind == "token":
                put(s.AgentThoughtChunk(session_update="agent_thought_chunk", content=_text(data["text"])))
            elif kind in ("waiting", "step"):
                flush()

        async def pump() -> None:
            while (u := await q.get()) is not None:
                await self.client.session_update(session_id=sid, update=u)

        sender = asyncio.create_task(pump())

        async def end(reason: str, message: str | None = None):
            if message:
                put(s.AgentMessageChunk(session_update="agent_message_chunk", content=_text(message)))
            put(None)
            await sender
            return s.PromptResponse(stop_reason=reason)

        async def turn():
            task = load_task(ctx.conn, tid)
            if ctx.config.autonomy.plan_required:
                plan = await asyncio.to_thread(draft_plan, ctx, task)
                put(s.AgentPlanUpdate(session_update="plan", entries=[
                    s.PlanEntry(content=st.intent, priority="medium", status="pending") for st in plan.steps]))
                ok = await self._ask(sid, plan.id, f"Approve this plan ({len(plan.steps)} steps)")
                if ok is None:
                    return await end("cancelled")
                if not ok:
                    reject_plan(ctx, task, plan, "rejected in the editor")
                    return await end("end_turn", "plan rejected; nothing ran")
                approve_plan(ctx, task, plan)

            while True:
                unsubscribe = stream.subscribe(tid, live)
                try:
                    result = await asyncio.to_thread(run_task, ctx, tid)
                finally:
                    unsubscribe()
                flush()
                if sid in self.cancelled:
                    return await end("cancelled")
                if result.status != "paused" or not result.approval_id:
                    break
                ask = next((a for a in ctx.pending_approvals() if a["id"] == result.approval_id), None)
                if ask is None:
                    break
                ok = await self._ask(sid, ask["id"], short(f"{ask['tool']}: {ask['preview'].splitlines()[0]}", 200),
                                     f"{ask['preview']}\n\n{ask['reason']}")
                if ok is None:
                    return await end("cancelled")
                ctx.resolve_approval(ask["id"], ok)
            if result.status == "paused":
                return await end("end_turn", f"paused: {result.reason}")
            if is_done(result.status):
                offer = f"\n\nopen a draft PR: bucephalus pr {tid}" if pr_state(ctx.conn, tid).offerable else ""
                return await end("end_turn", _answer(result.answer) + offer)
            return await end("end_turn", f"{result.status}: {result.reason or _answer(result.answer)}")

        try:
            return await turn()
        except Exception as e:  # noqa: BLE001
            if sid in self.cancelled:
                return await end("cancelled")
            return await end("end_turn", f"the prompt failed: {type(e).__name__}: {e}")
        finally:
            sender.cancel()
            if self.running.get(sid) == tid:
                del self.running[sid]


def serve(ctx) -> None:
    asyncio.run(acp.run_agent(BucephalusAgent(ctx)))
