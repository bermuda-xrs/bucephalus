from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field, FiniteFloat

from ...userdata.store import SuiteTask, ValidationError



class NewSuite(BaseModel):
    name: str
    description: str = ""


class TaskIn(BaseModel):
    key: str
    goal: str
    success_criterion: str = "expected_value"
    output_schema: dict = Field(default_factory=dict)
    artifact_scope: list[str] = Field(default_factory=lambda: ["work"])
    fixtures: dict[str, str] = Field(default_factory=dict)
    budget_usd: FiniteFloat | None = None
    budget_seconds: int | None = None
    catastrophic: bool = False


class ImportIn(BaseModel):
    folder: str = "bench/tasks"


class PolicyIn(BaseModel):
    body: str


class SkillFileIn(BaseModel):
    file_name: str
    text: str
    drafted_from_none: bool = False


class SkillIn(BaseModel):
    name: str
    body: str
    applies_when: str = ""


def register(app: FastAPI, ctx) -> None:
    def _verifiers() -> set[str]:
        return set(ctx.mesh.registry)

    @app.get("/suites")
    def list_suites() -> dict:
        return {"suites": ctx.userdata.list_suites(),
                "min_paired_trials": ctx.config.gate.min_paired_trials}

    @app.post("/suites")
    def create_suite(body: NewSuite) -> dict:
        try:
            s = ctx.userdata.create_suite(body.name, body.description)
        except ValidationError as e:
            raise HTTPException(400, str(e)) from None
        return {"id": s.id, "name": s.name}

    @app.get("/suites/{suite_id}")
    def get_suite(suite_id: str) -> dict:
        s = ctx.userdata.get_suite(suite_id)
        if s is None:
            raise HTTPException(404, "no such suite")
        return {
            "id": s.id, "name": s.name, "description": s.description,
            "n_tasks": len(s.tasks),
            "min_paired_trials": ctx.config.gate.min_paired_trials,
            "verifiers": sorted(_verifiers()),
            "tasks": [
                {"id": t.id, "key": t.task_key, "goal": t.goal,
                 "success_criterion": t.success_criterion,
                 "output_schema": t.output_schema,
                 "artifact_scope": t.artifact_scope, "fixtures": t.fixtures,
                 "budget_usd": t.budget_usd, "budget_seconds": t.budget_seconds,
                 "catastrophic": t.catastrophic}
                for t in s.tasks
            ],
        }

    @app.delete("/suites/{suite_id}")
    def delete_suite(suite_id: str) -> dict:
        if ctx.userdata.get_suite(suite_id) is None:
            raise HTTPException(404, "no such suite")
        ctx.userdata.delete_suite(suite_id)
        return {"deleted": suite_id}

    @app.post("/suites/{suite_id}/tasks")
    def upsert_task(suite_id: str, body: TaskIn) -> dict:
        t = SuiteTask(
            task_key=body.key, goal=body.goal,
            success_criterion=body.success_criterion,
            output_schema=body.output_schema, artifact_scope=body.artifact_scope,
            fixtures=body.fixtures, budget_usd=body.budget_usd,
            budget_seconds=body.budget_seconds, catastrophic=body.catastrophic,
        )
        try:
            saved = ctx.userdata.upsert_task(suite_id, t, _verifiers())
        except ValidationError as e:
            raise HTTPException(400, str(e)) from None
        return {"id": saved.id, "key": saved.task_key}

    @app.delete("/suites/{suite_id}/tasks/{task_id}")
    def delete_task(suite_id: str, task_id: str) -> dict:
        if not ctx.userdata.delete_task(suite_id, task_id):
            raise HTTPException(404, "no such task in this suite")
        return {"deleted": task_id}

    @app.post("/suites/{suite_id}/import")
    def import_tasks(suite_id: str, body: ImportIn) -> dict:
        s = ctx.userdata.get_suite(suite_id)
        if s is None:
            raise HTTPException(404, "no such suite")
        try:
            out = ctx.userdata.import_suite_from_dir(s.name, ctx.config.resolve(body.folder))
        except ValidationError as e:
            raise HTTPException(400, str(e)) from None
        return {"id": out.id, "n_tasks": len(out.tasks)}

    @app.get("/policy")
    def get_policy() -> dict:
        from ...plan.review import load_policy

        doc = ctx.userdata.get_document("policy", "default")
        return {
            "body": doc["body"] if doc else load_policy(ctx),
            "stored": doc is not None,
            "effective_source": "database" if doc else "file or default",
        }

    @app.put("/policy")
    def put_policy(body: PolicyIn) -> dict:
        try:
            ctx.userdata.set_policy(body.body)
        except ValidationError as e:
            raise HTTPException(400, str(e)) from None
        return {"saved": True,
                "history": ctx.userdata.document_history("policy", "default")}

    @app.get("/policy/history")
    def policy_history() -> dict:
        return {"history": ctx.userdata.document_history("policy", "default")}

    @app.get("/skills")
    def list_skills() -> dict:
        rows = ctx.conn.execute(
            "SELECT id,name,version,status FROM skills ORDER BY name,version"
        ).fetchall()
        return {"skills": [
            {"id": r[0], "name": r[1], "version": r[2], "status": r[3]} for r in rows
        ]}

    @app.get("/skills/{skill_id}")
    def get_skill(skill_id: str) -> dict:
        try:
            s = ctx.skills.load(skill_id, verify=False)
        except KeyError:
            raise HTTPException(404, "no such skill") from None
        return {k: s[k] for k in ("id", "name", "version", "body", "status", "contract")}

    @app.post("/skills")
    def add_skill(body: SkillIn) -> dict:
        try:
            sid = ctx.skills.store(
                name=body.name, body=body.body,
                contract={"applies_when": body.applies_when},
                provenance={"drafted_by": "human", "source": "ui"},
                status="candidate",
            )
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        return {"id": sid, "status": "candidate"}

    @app.post("/skills/import")
    def import_skill(body: SkillFileIn) -> dict:
        import hashlib

        from ...skills.store import import_external_skill, split_skill_file

        if not body.text.strip() or len(body.text.encode()) > 64 * 1024:
            raise HTTPException(400, "a skill file is 1 byte to 64 KB of text")
        fname = body.file_name.replace("\\", "/").rsplit("/", 1)[-1][:200] or "skill.md"
        try:
            meta, text = split_skill_file(body.text)
            extra = {"source_file": fname, "sha256": hashlib.sha256(body.text.encode()).hexdigest()}
            if body.drafted_from_none:
                extra["drafted_from"] = []
            sid = import_external_skill(ctx.skills, str(meta.get("name") or Path(fname).stem)[:120], text,
                                        f"file:{fname}", str(meta.get("description") or meta.get("applies_when") or "")[:500]
                                        or None, extra)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        return {"id": sid, "status": "candidate"}

    @app.get("/gate/{skill_id}")
    def gate_status(skill_id: str) -> dict:
        from ...skills.gate import evaluate_skill

        d = evaluate_skill(ctx, skill_id)
        return {"verdict": d.verdict, "reason": d.reason, "detail": d.detail}
