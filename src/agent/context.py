from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

from .assure.mesh import VerificationMesh
from .config import Config, load_config, load_dotenv
from .execute.tools import apply_profile, default_registry
from .execute.tools.spec import ToolRegistry
from .instrument.telemetry import Telemetry
from .kernel.db import open_db
from .kernel.events import EventLog, sha256_hex
from .kernel.integrity import Anchor
from .cost import Price
from .kernel.types import ModelResponse, Taint, TokenUsage
from .ledger.entries import LedgerEntry
from .models.registry import (build_backends, cache_reporting_backend_names,
                              cloud_backend_names)
from .router.router import Router
from .security.taint import TaintTracker
from .skills.store import SkillStore
from .userdata.store import UserStore
from .who import local_user, plain


MAX_PROJECT_NOTES = 8000


class AgentContext:
    def __init__(
        self,
        config: Config,
        conn: sqlite3.Connection | None = None,
        backends: dict | None = None,
        tools: ToolRegistry | None = None,
    ):
        self.config = config
        self.conn = conn or open_db(config.resolve_state(config.db_path))
        self.log = EventLog(self.conn)
        self.anchor = Anchor(config.resolve_state(config.anchor_path))
        self.backends = backends if backends is not None else build_backends(config)
        self.tools = tools or default_registry()
        executor = self.backends.get("cloud")
        self.tool_profile = executor.cfg.tool_profile if executor else "full"
        self.tools = apply_profile(self.tools, self.tool_profile)
        if executor is not None and executor.cfg.edit_style == "hashline":
            from .execute.tools.files import EDIT_LINES

            self.tools.register(EDIT_LINES)
        if executor is not None and executor.cfg.on("calc_tool"):
            from .execute.tools.run import CALC

            self.tools.register(CALC)
        if not config.mechanisms.code_as_action:
            self.tools = self.tools.without("run_code")
        self.skills = SkillStore(self.conn, config.resolve(config.skills_path))
        self.userdata = UserStore(self.conn)
        from .memory.store import MemoryStore
        from .paths import user_data_dir

        self.memory = MemoryStore(user_data_dir() / "memory")
        from .kernel.removal import finish_removals
        from .kernel.search import sync_memory

        sync_memory(self.conn, self.memory)
        finish_removals(config, self.conn)
        self._memory_frozen: dict[str, dict] = {}
        self._notes_frozen: dict[str, str] = {}
        self._announced: set[tuple[str, str | None]] = set()
        self.mcp_servers: list = []
        self.telemetry = Telemetry(self.conn, cloud_backend_names(config),
                                   cache_reporting_backend_names(config))
        self.mesh = VerificationMesh(self)
        self.router = Router(self)

        self.planning: set[str] = set()
        self.plan_switch: dict[str, str] = {}
        self.web_fetcher = None
        self.web_searcher = None

        self._tool_policy: dict[str, object] = {}
        self._origin: dict[str, str] = {}
        self._taint: dict[str, TaintTracker] = {}
        self._frozen_skills: dict[str, list[dict]] = {}

    @classmethod
    def open(cls, config_path: str | Path = "config.yaml",
             profile: str | None = None) -> "AgentContext":
        load_dotenv(Path(config_path).parent / ".env")
        return cls(load_config(config_path, profile=profile))

    def close(self) -> None:
        from .execute.mcp import close_all

        close_all(self)
        try:
            self.conn.close()
        except Exception:  # noqa: BLE001
            pass

    def active_local_tier(self) -> str | None:
        tier = self.config.active_local_tier
        if not tier or tier not in self.backends:
            return None
        return tier

    def phase(self, task_id: str) -> str:
        return "plan" if task_id in self.planning else "execute"

    def window_for(self, backend_name: str) -> int:
        b = self.backends.get(backend_name)
        return b.cfg.budgeted_window if b else 200000

    def call_model(self, task, backend, purpose: str, escalated: bool = False,
                   retry: int = 0, **kwargs) -> ModelResponse:
        from . import cost as ledger
        from . import plan_limit, retries
        from .instrument.telemetry import abort_call, begin_call, complete_call
        from .models.base import PlanLimit, Retryable
        from .models.stall import used_by_failed
        from .profiles import refuse_cloud_model
        from .tokens import count_tokens

        b = plan_limit.route(self, self.backends[backend] if isinstance(backend, str) else backend)
        task_id = task if isinstance(task, str) else task.id
        ledger.check_before(self, task_id, b)
        est = count_tokens(kwargs.get("prefix") or "") + count_tokens(kwargs.get("tail") or "")
        cid = begin_call(self.conn, task_id, b.name, purpose, escalated=escalated,
                         thinking=b.cfg.thinking, model=b.cfg.model, est_input_tokens=est, billing=b.cfg.billing)
        t0 = time.time()
        try:
            refuse_cloud_model(self.config.profile, b.cfg)
            resp = b.complete(**kwargs)
        except BaseException as e:
            stopped = "interrupted" if isinstance(e, (KeyboardInterrupt, SystemExit)) else "error"
            usage, exact = used_by_failed(e, est) or (None, True)
            cost = b.price.of(usage) if usage else None
            abort_call(self.conn, cid, int((time.time() - t0) * 1000), getattr(e, "outcome", stopped), usage, cost,
                       price_flag="tier_max" if usage and b.price.estimated else None if exact else "tokens_estimated")
            if usage:
                self._charge(task, b, cost)
            if isinstance(e, Retryable) and (limit := self.config.limits.max_retries):
                stopped = retry >= limit
                retries.tell(self, task_id, f"A {purpose} call to {b.name}", retry + (not stopped), str(e), stopped=stopped)
                if stopped:
                    raise
                time.sleep(retries.wait_s(retry + 1, e.after))
                kwargs["tail"] = (kwargs.get("tail") or "") + retries.model_note(retry + 1, limit, str(e))
                return self.call_model(task, b, purpose, escalated=escalated, retry=retry + 1, **kwargs)
            if not isinstance(e, PlanLimit):
                raise
            to = plan_limit.failover(self, task_id, b, e)
            return self.call_model(task, to, purpose, escalated=escalated, **kwargs)
        guessed = resp.unreported_output is not None and b.price != Price()
        if guessed:
            resp.usage = TokenUsage(input_tokens=est, output_tokens=resp.unreported_output)
        cost = b.price.of(resp.usage)
        served = (resp.raw or {}).get("model")
        complete_call(self.conn, cid, resp.usage, cost, resp.wall_ms, model=served,
                      price_flag="tier_max" if b.price.estimated else "tokens_estimated" if guessed else None)
        if getattr(b, "tier", None) and (b.name, served) not in self._announced:
            self._announced.add((b.name, served))
            self.log.append(task_id, "model.resolved", {"backend": b.name, "tier": b.tier, "model": served})
        self._charge(task, b, cost)
        return resp

    def _charge(self, task, b, cost: float) -> None:
        from . import cost as ledger

        if b.cfg.billing != "api":
            return
        if not isinstance(task, str):
            self.log.append(task.id, "task.budget_spent", {"usd": round(cost, 8)})
        ledger.check_after(self, task if isinstance(task, str) else task.id)

    def freeze_project_notes(self, task) -> str:
        if task.id not in self._notes_frozen:
            self._notes_frozen[task.id] = self._load_project_notes(task)
        return self._notes_frozen[task.id]

    def _load_project_notes(self, task) -> str:
        from .security.capabilities import within_scope

        path = Path(self.config.root) / "AGENTS.md"
        if not self.config.mechanisms.agents_md or not path.is_file():
            return ""
        why = ""
        if path.is_symlink() or path.stat().st_nlink > 1:
            why = "a symlink or hard link: it may be a file the task can write"
        elif within_scope({"path": "AGENTS.md"}, task.contract.artifact_scope, self.config.root)[0]:
            why = "inside artifact_scope: the task can write it, so it is not an instruction"
        if why:
            self.log.append(task.id, "agents_md.skipped", {"why": why})
            return ""
        raw = path.read_bytes()
        whole = raw.decode("utf-8", errors="replace")
        cut = len(whole) > MAX_PROJECT_NOTES
        self.log.append(task.id, "agents_md.loaded", {"bytes": len(raw), "sha256": sha256_hex(whole), "truncated": cut})
        return whole[:MAX_PROJECT_NOTES] + chr(10) + "[truncated]" if cut else whole

    def freeze_memory(self, task_id: str) -> dict:
        if task_id not in self._memory_frozen:
            from .kernel import sessions

            open_row = sessions.current(self.conn, task_id)
            if open_row is not None:
                self._memory_frozen[task_id] = json.loads(open_row["memory_json"])
            else:
                snap = self._snapshot_memory(task_id)
                sessions.open_session(self.conn, self.log, task_id, snap,
                                      detail={"long_files": self.config.long_files})
                self._memory_frozen[task_id] = snap
        return self._memory_frozen[task_id]

    def _snapshot_memory(self, task_id: str) -> dict:
        from .memory.store import INTACT, read_settled, tier1_snapshot
        from .runlock import RunLockBusy

        isolated = bool(self.config.isolate_retrieval)
        try:
            state, texts = read_settled(self.memory)
        except (RunLockBusy, OSError) as e:
            self.log.append(task_id, "memory.busy",
                            {"why": str(e), "action": "memory was not read; task continues without persistent memory"})
            return tier1_snapshot(self.memory, isolated=True)
        if state != INTACT:
            self.log.append(task_id, "memory.tampered",
                            {"state": state,
                             "recorded_present": (self.memory.root / ".fingerprint").exists(),
                             "current": self.memory.fingerprint(texts),
                             "action": "tier 1 refused; task continues "
                                       "without persistent memory"})
            isolated = True
        return tier1_snapshot(self.memory, isolated, texts)

    def rotate_session(self, task_id: str, seed_artifact: str | None,
                       detail: dict, keep: dict | None = None) -> dict:
        from .kernel import sessions

        self.freeze_memory(task_id)
        parent = sessions.current(self.conn, task_id)
        sessions.close(self.conn, self.log, parent["id"], "boundary")
        snap = self._snapshot_memory(task_id)
        changed = snap != json.loads(parent["memory_json"])
        snap = snap if keep is None else keep
        child = sessions.open_session(
            self.conn, self.log, task_id, snap, parent_id=parent["id"],
            reason="boundary", seed_artifact=seed_artifact,
            detail={**detail, "memory_changed": changed})
        self._memory_frozen[task_id] = snap
        return {"parent": parent["id"], "child": child,
                "memory_changed": changed, "memory": snap}

    def end_session(self, task_id: str, reason: str) -> None:
        from .kernel import sessions

        row = sessions.current(self.conn, task_id)
        if row is not None:
            sessions.close(self.conn, self.log, row["id"], reason)
        self._memory_frozen.pop(task_id, None)

    def task_origin(self, task_id: str) -> str:
        if task_id not in self._origin:
            row = self.conn.execute(
                "SELECT origin FROM tasks WHERE id=?", (task_id,)
            ).fetchone()
            self._origin[task_id] = (row[0] if row and row[0] else "local")
        return self._origin[task_id]

    @property
    def code_as_action(self) -> bool:
        return self.config.mechanisms.code_as_action and self.tool_profile != "small"

    def tool_policy(self, task_id: str):
        from .security.origin import policy_for

        floor = policy_for(self.task_origin(task_id))
        extra = self._recorded_policy(task_id)
        if extra is None:
            return floor
        return extra.narrowed_by(floor.denied, floor.reason, floor.denied_prefixes)

    def _recorded_policy(self, task_id: str):
        from .security.exposure import ToolPolicy

        if task_id not in self._tool_policy and (row := self.log.last(task_id, "tools.restricted")):
            self._tool_policy[task_id] = ToolPolicy.of(row["payload"])
        return self._tool_policy.get(task_id)

    def restrict_tools(self, task_id: str, policy) -> None:
        from .security.exposure import ToolNotExposed

        current = self._recorded_policy(task_id)
        lifted = current.lifted_by(policy) if current is not None else []
        if lifted:
            raise ToolNotExposed(
                f"refusing to widen the tool policy for {task_id}: "
                f"{lifted} would "
                "become available again. Policies may only narrow."
            )
        if policy != current:
            self.log.append(task_id, "tools.restricted", policy.describe())
        self._tool_policy[task_id] = policy

    def taint_tracker(self, task_id: str) -> TaintTracker:
        if task_id not in self._taint:
            from .kernel.scope import run_root
            from .security.capabilities import learn_call
            from .security.origin import is_channel

            tracker = TaintTracker()
            contract = self._contract(task_id)
            if is_channel(self.task_origin(task_id)):
                tracker.observe(contract.get("goal", ""), Taint.UNTRUSTED)
            else:
                # only the goal you typed: a child's goal is written by the harness and can quote what a model or a judge said
                tracker.own(self._contract(run_root(self.conn, task_id)).get("goal", ""))
            for e in self.log.events(task_id, "human.message"):
                tracker.own(e["payload"]["text"])
            receipts = {p.get("key"): p for e in self.log.events(task_id, "tool.receipt") if (p := e["payload"])}
            for content, taint, key in self.log.select(
                "a.content, coalesce(json_extract(e.payload_json, '$.taint'), a.taint), json_extract(e.payload_json, '$.key')",
                "e JOIN artifacts a ON a.id = json_extract(e.payload_json, '$.id') "
                "WHERE e.task_id = ? AND e.type = 'artifact.written' ORDER BY e.seq",
                (task_id,),
            ):
                r = receipts.pop(key, {}) if key else {}
                try:
                    result = json.loads(content) if r else {}
                except ValueError:
                    result = {}
                learn_call(self, contract.get("artifact_scope") or [], tracker, r.get("tool", ""), result, content,
                           Taint(taint), r.get("paths", ()), r.get("failed_paths", ()))
            for r in receipts.values():
                tracker.trust_named(r.get("paths", ()))
            if not self.config.grader_held_out:
                for e in self.log.events(task_id, "verify.failed"):
                    tracker.observe(str(e["payload"].get("detail", "")), Taint.UNTRUSTED)
            self._taint[task_id] = tracker
        return self._taint[task_id]

    def _contract(self, task_id: str) -> dict:
        row = self.conn.execute("SELECT contract_json FROM tasks WHERE id=?", (task_id,)).fetchone()
        return json.loads(row[0]) if row else {}

    def baseline_skills(self) -> list[dict]:
        return self.skills.promoted()

    def set_frozen_skills(self, task_id: str, skills: list[dict]) -> None:
        self._frozen_skills[task_id] = list(skills)
        self._record_frozen_skills(task_id, skills, source="assigned")

    def _record_frozen_skills(self, task_id: str, skills: list[dict],
                              source: str) -> None:
        self.log.append(task_id, "skills.frozen", {
            "source": source,
            "skills": [{"id": s.get("id", ""), "name": s["name"],
                        "version": s["version"]} for s in skills],
        })

    def _recorded_skills(self, task_id: str) -> list[dict] | None:
        from .skills.store import SkillIntegrityError, SkillSetChanged

        row = self.log.last(task_id, "skills.frozen")
        if row is None:
            return None
        out = []
        for ref in row["payload"]["skills"]:
            try:
                s = self.skills.load(ref["id"], verify=True)
            except (KeyError, SkillIntegrityError) as e:
                raise SkillSetChanged(
                    f"task {task_id} was frozen with {ref['name']} "
                    f"v{ref['version']} ({ref['id'][:12]}); {e}") from e
            out.append(s)
        return out

    def freeze_skills(self, task) -> list[dict]:
        if task.id in self._frozen_skills:
            chosen = self._frozen_skills[task.id]
        else:
            recorded = self._recorded_skills(task.id)
            if recorded is not None:
                chosen = recorded
            else:
                from .skills.retrieve import retrieve

                chosen = retrieve(self, task.contract.goal, task_id=task.id)
                self._record_frozen_skills(task.id, chosen, source="retrieved")
            self._frozen_skills[task.id] = chosen
        for s in chosen:
            self.log.append(
                task.id,
                "skill.loaded",
                {"skill_id": s.get("id", ""), "name": s["name"], "version": s["version"]},
            )
        return chosen

    def record_skill_invocations(self, task_id: str, success: bool) -> None:
        for s in self._frozen_skills.get(task_id, []):
            sid = s.get("id")
            if sid:
                self.skills.record_invocation(sid, task_id, success)

    def record_promotion(self, skill_id: str, detail: dict) -> None:
        from .kernel.integrity import _only_writer

        path = self.config.resolve_state("runs") / "promotions.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps({"skill_id": skill_id, "at": time.time(), **detail}) + "\n"
        with _only_writer(path.with_name(path.name + ".lock")), path.open("a", encoding="utf-8") as f:
            f.write(line)

    def seed_entries(self, task) -> list[LedgerEntry]:
        entries = [
            LedgerEntry.note(
                f"Objective: {task.contract.goal}\n"
                f"Success criterion: {task.contract.success_criterion}\n"
                f"Scope: {', '.join(task.contract.artifact_scope) or '(none declared)'}",
                pinned=True,
            )
        ]
        plan = self.approved_plan(task)
        if plan is not None:
            entries.append(
                LedgerEntry.note("Approved plan:\n" + plan.render(), pinned=True)
            )
        past = self._conversation_history(task.id)
        if past:
            aid, text = past
            entries.append(LedgerEntry.observation(text, artifact_id=aid, taint=Taint.UNTRUSTED,
                                                   label="conversation"))
        return entries

    def _conversation_history(self, task_id: str) -> tuple[str, str] | None:
        from .control.conversations import history
        from .ledger.artifacts import write_artifact

        row = next(iter(self.log.select(
            "a.id, a.content", "e JOIN artifacts a ON a.id = json_extract(e.payload_json, '$.artifact') "
            "WHERE e.task_id=? AND e.type='conversation.history' LIMIT 1", (task_id,))), None)
        if row:
            return row[0], row[1]
        text, n = history(self.conn, task_id)
        if not n:
            return None
        aid = write_artifact(self.conn, task_id, "conversation", text, Taint.UNTRUSTED,
                             {"source": "conversation"})
        self.log.append(task_id, "artifact.written",
                        {"id": aid, "kind": "conversation", "taint": Taint.UNTRUSTED.value})
        self.log.append(task_id, "conversation.history", {"artifact": aid, "exchanges": n})
        self.taint_tracker(task_id).observe(text, Taint.UNTRUSTED)
        return aid, text

    def approved_plan(self, task):
        from .plan.planner import load_plan

        return load_plan(self, task.id, status="approved")

    def handle_overflow_by_delegation(self, task, entries: list[LedgerEntry]) -> list[LedgerEntry]:
        from .delegate.contracts import SubtaskPlan, may_delegate
        from .kernel.types import Budget
        from .ledger.artifacts import remember
        from .ledger.compact import compact

        def keep(e: LedgerEntry) -> str:
            return remember(self.conn, task.id, e)

        bulky = [e for e in entries if e.kind == "observation" and not e.pinned]
        isolated = sum(e.n_tokens for e in bulky)
        sub = SubtaskPlan(
            goal=(f"Extract only what bears on: {task.contract.goal}\n\nThe material to extract from is stored under these ids. "
                  "Read each one with expand(id):\n" + "\n".join(dict.fromkeys(map(keep, bulky)))),
            estimated_irrelevant_tokens=isolated,
            output_schema={"type": "object", "required": ["findings"], "properties": {"findings": {"type": "string"}}},
            success_criterion="json_schema",
            budget=Budget(usd=task.budget.usd,
                          seconds=int(task.budget.remaining_seconds() * 0.3)),
            is_tightly_coupled=len(bulky) <= 2,
            artifact_scope=task.contract.artifact_scope,
        )
        ok, why = may_delegate(self, task, sub)
        if not ok:
            if not self.config.mechanisms.compaction:
                self.log.append(task.id, "compaction.skipped",
                                {"where": "delegation_refused", "why": why,
                                 "n_entries": len(entries),
                                 "reason": "compaction ablated (G1 arm)"})
                return entries
            target = int(self.window_for("cloud") * 0.18)
            out = compact(entries, target_tokens=target, remember=keep)
            out.append(
                LedgerEntry.note(
                    f"Context exceeded the fill ratio; delegation was refused "
                    f"({why}), so older entries were tombstoned. Pull any back "
                    f"with expand(id).",
                )
            )
            return out

        from .delegate.contracts import run_delegated
        from .execute.loop.outcome import TaskPaused

        last = self.log.last(task.id, "delegation.paused", "delegation.closed", "task.rewound")
        waiting = last["payload"]["child_task_id"] if last and last["type"] == "delegation.paused" else None
        result = run_delegated(self, task, sub, child_id=waiting)
        if result.status in ("paused", "lease_lost"):
            self.log.append(task.id, "delegation.paused", {"child_task_id": result.child_task_id, "status": result.status})
            raise TaskPaused(result.approval_id, f"its child task {result.child_task_id} is waiting: {result.reason or result.status}")
        kept = compact(entries, target_tokens=0, remember=keep)
        kept.append(LedgerEntry.observation(result.render(), taint=result.taint, label="delegate"))
        return kept

    def compact_transcript(self, task_id: str, limit: int = 40) -> str:
        rows = self.log.select(
            "type, payload_json",
            "WHERE task_id=? AND type IN ('tool.intent','tool.receipt','verify.failed','verify.passed',"
            "'human.denied','deviation.detected','artifact.written') ORDER BY seq DESC LIMIT ?",
            (task_id, limit),
        )
        held_out = bool(self.config.grader_held_out)
        lines = []
        for t, p in reversed(rows):
            payload = json.loads(p)
            payload.pop("paths", None)
            payload.pop("failed_paths", None)
            if t.startswith("verify."):
                payload.pop("detail", None)
                if held_out:
                    payload.pop("score", None)
            line = json.dumps(payload)
            lines.append(f"{t}: {line[:300]}" + (f" [cut: {len(line) - 300} more characters]" if len(line) > 300 else ""))
        return "\n".join(lines)

    def request_approval(self, task, tool, args: dict, reason: str, step: int, preview: str | None = None) -> str:
        from .security.capabilities import whole_preview

        from .kernel.asks import ask

        preview = preview or whole_preview(tool, args)
        same = self.conn.execute("SELECT id FROM approvals WHERE task_id=? AND tool=? AND args_json=? AND preview=? AND reason=? "
                                 "AND status='pending' AND asker='model'",
                                 (task.id, tool.name, json.dumps(args, default=str), preview, reason)).fetchone()
        return same[0] if same else ask(self.conn, task.id, tool.name, args, preview, reason, step=step)

    def pending_approvals(self, task_id: str | None = None) -> list[dict]:
        q = """SELECT id, task_id, step_id, tool, preview, reason, created_at
               FROM approvals WHERE status='pending'"""
        args: tuple = ()
        if task_id:
            q += " AND task_id=?"
            args = (task_id,)
        return [
            {"id": r[0], "task_id": r[1], "step_id": r[2], "tool": r[3],
             "preview": r[4], "reason": r[5], "created_at": r[6]}
            for r in self.conn.execute(q + " ORDER BY created_at, rowid", args).fetchall()
        ]

    def resolve_approval(self, approval_id: str, approve: bool, by: str | None = None) -> dict:
        from .kernel.asks import decide
        from .kernel.integrity import checkpoint

        row = self.conn.execute("SELECT task_id FROM approvals WHERE id=?", (approval_id,)).fetchone()
        if row is None:
            raise KeyError(approval_id)
        task_id = row[0]
        earlier = decide(self.conn, approval_id, approve, plain(by) if by else local_user(self.config))
        if earlier is not None:
            return {"approval_id": approval_id, "task_id": task_id,
                    "approved": earlier == "approved", "already_decided": True,
                    "decision": earlier}

        checkpoint(self.log, self.anchor, task_id)
        return {"approval_id": approval_id, "task_id": task_id,
                "approved": approve, "already_decided": False}
