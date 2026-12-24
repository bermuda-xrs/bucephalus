from __future__ import annotations

import asyncio
import json
import logging
import re

import pytest
from fastapi.testclient import TestClient

from agent.control import conversations
from agent.control.server import create_app

TEXTS = ["", "x" * 300, "\x00", "\ud800", "..", "a\nb", "-1", "9" * 30, "1e400", "nan"]
VALUES = [None, True, 0, -1, 2**70, float("inf"), float("nan"), [], {}, [[]], {"a": 1}, *TEXTS]
LIVE = ("/stream", "/tasks/{task_id}/stream")
GOOD = {"path": "work/a.txt", "phrase": "no", "spec": "0 9 * * *", "content_b64": "aGk=", "decision": "approve"}


@pytest.fixture
def app(ctx, workspace):
    return create_app(ctx)


@pytest.fixture
def api(app):
    return TestClient(app, base_url="http://127.0.0.1", raise_server_exceptions=False,
                      headers={"Authorization": "Bearer " + app.state.token})


def _sample(name, schema):
    kind = schema.get("type") or next((a.get("type") for a in schema.get("anyOf", []) if a.get("type") != "null"), "string")
    return GOOD.get(name, {"string": "work", "integer": 5, "number": 1, "boolean": True, "array": ["work"], "object": {}}[kind])


def _bodies(spec, op):
    if "requestBody" not in op:
        return [None]
    ref = op["requestBody"]["content"]["application/json"]["schema"]["$ref"].split("/")[-1]
    fields = spec["components"]["schemas"][ref]["properties"]
    whole = {k: _sample(k, s) for k, s in fields.items()}
    odd = [{**whole, k: v} for k, s in fields.items() for v in
           VALUES + ([[t] for t in TEXTS] if s.get("type") == "array" else [])]
    return [json.dumps(b).encode() for b in [whole, *odd]] + [b"", b"{", b"[]", b"null", b"\xff\xfe", b"[" * 100_000]


def _requests(spec, ids):
    from urllib.parse import quote

    for path, ops in spec["paths"].items():
        if path in LIVE:
            continue
        for method, op in ops.items():
            names = [p["name"] for p in op.get("parameters", []) if p["in"] == "path"]
            asked = [p["name"] for p in op.get("parameters", []) if p["in"] == "query"]

            def url(**odd):
                return re.sub(r"\{(\w+)\}", lambda m: quote(odd.get(m[1], ids.get(m[1], "nope")).encode("utf-8", "surrogatepass"), safe=""), path)

            bodies = _bodies(spec, op)
            for b in bodies:
                yield method, url(), b
            for n in names:
                for t in TEXTS[1:]:
                    yield method, url(**{n: t}), bodies[0]
            for n in asked:
                for t in TEXTS:
                    q = "&".join(f"{a}={quote((t if a == n else '1').encode('utf-8', 'surrogatepass'), safe='')}" for a in asked)
                    yield method, f"{url()}?{q}", bodies[0]


@pytest.mark.parametrize("part", range(3))
def test_broken_input_gets_a_clear_answer_from_every_route(ctx, app, api, task, monkeypatch, part):
    from agent.control.server import tasks as routes

    monkeypatch.setattr(routes, "run_task", lambda *a, **k: None)
    ids = {"task_id": task.id, "cid": conversations.create(ctx.conn, "x")["id"], "suite_id": ctx.userdata.create_suite("s", "").id}
    seen = {}
    for n, (method, url, body) in enumerate(_requests(app.openapi(), ids)):
        if n % 3 != part:
            continue
        r = api.request(method, url, content=body, headers={"Content-Type": "application/json"} if body is not None else {})
        if r.status_code == 500:
            seen.setdefault((method, url[:60]), (body or b"")[:200])
        elif r.status_code >= 400:
            assert isinstance(r.json()["detail"], str) and r.json()["detail"], (method, url, r.text[:200])
    assert not seen


def test_text_that_is_not_valid_unicode_is_refused_before_anything_changes(ctx, api, task):
    before = ctx.conn.execute("SELECT COUNT(*) FROM events").fetchone()
    r = api.post(f"/tasks/{task.id}/steer", content=b'{"correction": "\\ud800"}', headers={"Content-Type": "application/json"})
    assert r.status_code == 400 and "Unicode" in r.json()["detail"]
    assert ctx.conn.execute("SELECT COUNT(*) FROM events").fetchone() == before
    ok = api.post(f"/tasks/{task.id}/steer", content=b'{"correction": "\\ud83d\\ude00"}', headers={"Content-Type": "application/json"})
    assert ok.status_code == 200, "a pair of surrogates is one valid character"


@pytest.mark.parametrize("number", ["NaN", "Infinity", "1e400"])
def test_a_budget_that_is_not_a_number_makes_no_task(ctx, api, number):
    cid = conversations.create(ctx.conn, "x")["id"]
    for path, rest in (("/tasks", '"goal": "g"'), (f"/conversations/{cid}/messages", '"text": "g"'),
                       ("/schedules", '"goal": "g", "spec": "0 9 * * *"')):
        r = api.post(path, content=f'{{{rest}, "budget_usd": {number}}}', headers={"Content-Type": "application/json"})
        assert r.status_code == 422 and "budget_usd" in r.json()["detail"], r.text
    assert ctx.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0


def _raw(app, path, host, method="GET", query=b""):
    # straight to the app, as an older web server would pass it on: with the address header unchecked
    sent = []

    async def go():
        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "scheme": "http",
                 "path": path, "raw_path": path.encode(), "root_path": "", "query_string": query,
                 "headers": [(b"host", host.encode())], "client": ("127.0.0.1", 5000), "server": ("127.0.0.1", 8901)}

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(m):
            sent.append(m)

        await app(scope, receive, send)

    asyncio.run(go())
    return next(m["status"] for m in sent if m["type"] == "http.response.start")


HOSTS = ["127.0.0.1:80/ui.js?", "127.0.0.1:80/health?", "127.0.0.1/health#", "localhost:80/health?x=", "[::1]/health?",
         "127.0.0.1:x", "127.0.0.1:80@example.com", "[::1]evil", "localhost:", "127.0.0.1:123456"]


def _address_from_the_header(self):
    # how older versions of the web framework, which this project still allows, made up the address of a request
    from starlette.datastructures import URL

    return URL(f"http://{self.headers['host']}{self.scope['path']}")


@pytest.mark.parametrize("remote", ["", "1"])
def test_the_login_check_looks_at_the_path_the_server_really_uses(ctx, workspace, monkeypatch, remote):
    from starlette.requests import HTTPConnection

    monkeypatch.setattr(HTTPConnection, "url", property(_address_from_the_header))
    monkeypatch.setenv("BUCEPHALUS_ALLOW_REMOTE", remote)
    app = create_app(ctx)
    for host in HOSTS:
        for path in ("/tasks", "/approvals", "/system"):
            assert _raw(app, path, host) in (400, 401, 403), (host, path)
        if not remote:
            assert _raw(app, "/health", host) == 403, host
    for host in ("127.0.0.1", "127.0.0.1:8901", "localhost:8901", "[::1]:8901", "LOCALHOST"):
        assert _raw(app, "/health", host) == 200 and _raw(app, "/tasks", host) == 401


def test_the_token_is_not_taken_from_the_address(app, api):
    api.headers.pop("Authorization")
    r = api.get("/tasks", params={"token": app.state.token})
    assert r.status_code == 401 and "Authorization" in r.json()["detail"]
    assert app.state.token not in r.text
    assert api.get("/tasks", headers={"X-Bucephalus-Token": app.state.token}).status_code == 200


def test_a_token_in_an_old_link_does_not_reach_the_server_log(app, caplog):
    log = logging.getLogger("uvicorn.access")
    monkey = log.propagate
    log.propagate = True
    try:
        with caplog.at_level(logging.INFO, "uvicorn.access"):
            log.info('%s - "%s %s HTTP/%s" %d', "127.0.0.1:1", "GET", f"/tasks?a=1&token={app.state.token}&b=2", "1.1", 401)
    finally:
        log.propagate = monkey
    assert app.state.token not in caplog.text and "/tasks?a=1&token=" in caplog.text and "b=2" in caplog.text


def test_no_page_puts_the_token_in_an_address():
    from agent.control.server.console import CONTROL

    for name in ("ui.js", "ui.html"):
        assert not re.search(r"[?&]token=", (CONTROL / name).read_text(encoding="utf-8")), name


@pytest.mark.parametrize("broken", [b"{not json", b"[1, 2]", b"\xff\xfe\x00", b"[" * 100_000], ids=["no json", "a list", "no text", "too deep"])
def test_a_damaged_task_file_is_named_and_nothing_is_imported(ctx, api, workspace, broken):
    suite = ctx.userdata.create_suite("s", "")
    (workspace / "bad.json").write_bytes(broken)
    r = api.post(f"/suites/{suite.id}/import", json={"folder": str(workspace)})
    assert r.status_code == 400 and "bad.json" in r.json()["detail"], r.text
    assert ctx.userdata.get_suite(suite.id).tasks == []


def test_a_folder_that_the_system_cannot_look_up_is_not_a_directory(ctx, api, monkeypatch):
    from pathlib import Path

    suite = ctx.userdata.create_suite("s", "")
    monkeypatch.setattr(Path, "is_dir", lambda self: (_ for _ in ()).throw(OSError(36, "File name too long")))
    r = api.post(f"/suites/{suite.id}/import", json={"folder": "x" * 5000})
    assert r.status_code == 400 and "is not a directory" in r.json()["detail"], r.text
    assert len(r.json()["detail"]) < 400
