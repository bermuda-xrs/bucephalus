# ruff: noqa: F811
from __future__ import annotations

import base64
import json
import os
import shutil
import sys
from datetime import datetime, timezone

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from rich.console import Console

from agent import keystore
from agent.execute.sandbox import run_sandboxed
from agent.github import app, client, runner
from agent.github.pr import pr_open, pr_push
from agent.gitmode import GitModeError
from test_pr_open import _committed, repo  # noqa: F401
from test_pr_push import gtask, watchers  # noqa: F401

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")

FAKE_GH = r'''
import json, os, sys
with open(os.environ["FAKE_GH_LOG"], "a", encoding="utf-8") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "token": os.environ.get("GH_TOKEN")}) + "\n")
if sys.argv[1] == "api":
    print("HTTP/2.0 200 OK\nContent-Type: application/json\n\n[]")
    sys.exit(0)
if sys.argv[1:3] == ["pr", "list"]:
    sys.exit(0)
print("https://github.example/o/r/pull/9")
'''


def _b64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


@pytest.fixture(scope="module")
def rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def github_app(ctx, rsa_key, monkeypatch):
    pem = rsa_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption()).decode()
    app.store_key(pem)
    ctx.config.github.app_id = 1234
    ctx.config.github.installation_id = 77
    now = {"t": 1_800_000_000.0}
    mints = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        n = len(mints) + 1
        mints.append({"url": str(request.url), "method": request.method, "body": body,
                      "auth": request.headers.get("authorization", "")})
        exp = datetime.fromtimestamp(now["t"] + 3600, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return httpx.Response(201, json={"token": f"ghs_minted{n}", "expires_at": exp,
                                         "repositories": [{"full_name": f"o/{r}"} for r in body["repositories"]]})

    monkeypatch.setattr(app, "TRANSPORT", httpx.MockTransport(handler))
    monkeypatch.setattr(app, "now", lambda: now["t"])
    app.forget()
    yield type("App", (), {"mints": mints, "now": now, "key": rsa_key})
    app.forget()


@pytest.fixture
def fake_gh(tmp_path, monkeypatch):
    fake = tmp_path / "fake_gh_app.py"
    fake.write_text(FAKE_GH, encoding="utf-8")
    log = tmp_path / "gh_app.log"
    monkeypatch.setenv("FAKE_GH_LOG", str(log))
    monkeypatch.setattr(client, "GH", (sys.executable, str(fake)))

    def calls():
        return [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []
    calls.client = client.Gh(exe=(sys.executable, str(fake)))
    return calls


def test_a_token_is_minted_for_exactly_the_tasks_repo_with_an_rs256_app_jwt(ctx, github_app):
    gh = ctx.config.github.policy.client(client.Gh(), "o/r", "t_1")
    assert gh.token() == "ghs_minted1"
    [m] = github_app.mints
    assert m["method"] == "POST" and m["url"] == "https://api.github.com/app/installations/77/access_tokens"
    assert m["body"]["repositories"] == ["r"]
    jwt = m["auth"].removeprefix("Bearer ")
    head, claims, sig = jwt.split(".")
    assert json.loads(_b64(head)) == {"alg": "RS256", "typ": "JWT"}
    c = json.loads(_b64(claims))
    assert c["iss"] == "1234" and c["exp"] - c["iat"] <= 600 and c["iat"] <= github_app.now["t"]
    github_app.key.public_key().verify(_b64(sig), f"{head}.{claims}".encode(), padding.PKCS1v15(), hashes.SHA256())


def test_tokens_are_cached_per_task_and_repo(ctx, github_app):
    policy = ctx.config.github.policy
    a = policy.client(client.Gh(), "o/r", "t_1")
    assert a.token() == a.token() == policy.client(client.Gh(), "o/r", "t_1").token()
    assert policy.client(client.Gh(), "o/r", "t_2").token() == "ghs_minted2"
    assert policy.client(client.Gh(), "o/other", "t_1").token() == "ghs_minted3"
    assert [m["body"]["repositories"] for m in github_app.mints] == [["r"], ["r"], ["other"]]


def test_an_expired_or_near_expiry_token_is_reminted_not_reused(ctx, github_app):
    gh = ctx.config.github.policy.client(client.Gh(), "o/r", "t_1")
    assert gh.token() == "ghs_minted1"
    github_app.now["t"] += 3600 - 60
    assert gh.token() == "ghs_minted2"
    github_app.now["t"] += 7200
    assert gh.token() == "ghs_minted3"


def test_a_token_for_more_than_the_asked_repo_is_refused(ctx, github_app, monkeypatch):
    monkeypatch.setattr(app, "TRANSPORT", httpx.MockTransport(lambda r: httpx.Response(201, json={
        "token": "ghs_wide", "expires_at": "2099-01-01T00:00:00Z", "repositories": [{"full_name": "o/r"},
                                                                                   {"full_name": "o/x"}]})))
    with pytest.raises(app.AppSetupError, match="o/r"):
        ctx.config.github.policy.client(client.Gh(), "o/r", "t_1").token()


@pytest.mark.parametrize("missing", ["key", "app_id", "installation_id"])
def test_a_missing_key_or_id_gives_a_setup_message_pointing_at_the_doc(ctx, github_app, missing):
    if missing == "key":
        keystore.remove(app.KEY)
    else:
        setattr(ctx.config.github, missing, None)
    with pytest.raises(app.AppSetupError, match=r"docs/GITHUB_APP\.md") as e:
        ctx.config.github.policy.client(client.Gh(), "o/r", "t_1")
    assert ("private key" if missing == "key" else missing) in str(e.value)
    assert github_app.mints == []


def test_github_refusing_the_mint_is_a_setup_message_without_the_jwt(ctx, github_app, monkeypatch):
    monkeypatch.setattr(app, "TRANSPORT", httpx.MockTransport(lambda r: httpx.Response(401, json={"message": "Bad"})))
    with pytest.raises(app.AppSetupError, match=r"401.*docs/GITHUB_APP\.md") as e:
        ctx.config.github.policy.client(client.Gh(), "o/r", "t_1").token()
    assert "Bearer" not in str(e.value) and "eyJ" not in str(e.value)


def test_poll_without_the_key_prints_the_setup_message_not_a_traceback(ctx, github_app, capsys):
    from agent.github import intake
    from agent.github.cli import cmd_github

    keystore.remove(app.KEY)
    ctx.config.git_mode = True
    intake.allow(ctx.conn, "o/r", "repo")
    console = Console(record=True, width=200)
    args = type("A", (), {"action": "poll", "name": "", "list": None})()
    assert cmd_github(ctx, args, console) == 2
    out = console.export_text()
    assert "docs/GITHUB_APP.md" in out and "Traceback" not in out


def test_no_app_configured_keeps_the_gh_login(ctx):
    gh = client.Gh()
    assert ctx.config.github.policy.client(gh, "o/r", "t_1") is gh and gh.token is None


def test_polling_and_its_api_calls_use_the_app_token(ctx, github_app, fake_gh):
    from agent.github import intake

    intake.allow(ctx.conn, "o/r", "repo")
    runner.Poller(ctx, fake_gh.client).once()
    [call] = fake_gh()
    assert call["argv"][:3] == ["api", "--include", "repos/o/r/events?per_page=100"] and call["token"] == "ghs_minted1"
    assert github_app.mints[0]["body"]["repositories"] == ["r"]


def test_a_github_task_push_uses_the_app_token_and_it_never_reaches_logs_or_the_sandbox(
        ctx, repo, github_app, fake_gh, watchers):
    root, remote = repo
    t = gtask(ctx)
    _committed(ctx, t, root)
    out = pr_push(ctx, t, fake_gh.client)
    assert out["url"] == "https://github.example/o/r/pull/9"
    assert {c["token"] for c in fake_gh()} == {"ghs_minted1"}
    assert github_app.mints[0]["body"]["repositories"] == ["r"]
    rows = ctx.conn.execute("SELECT payload_json FROM events").fetchall()
    assert not any("ghs_minted" in r[0] for r in rows)
    assert not any("ghs_minted" in v for v in os.environ.values())
    assert app.KEY not in keystore.scrubbed({app.KEY: "x", "PATH": "p"})
    r = run_sandboxed("import os\nprint(sorted(os.environ.items()))", timeout_s=60)
    seen = json.dumps(r, default=str)
    assert "PYTHONIOENCODING" in seen and "ghs_minted" not in seen and app.KEY not in seen


def test_an_attended_pr_keeps_the_gh_login_even_with_the_app_configured(ctx, task, repo, github_app, fake_gh):
    root, _ = repo
    _committed(ctx, task, root)
    pr_open(ctx, task, fake_gh.client)
    assert fake_gh() and all(c["token"] is None for c in fake_gh())
    assert github_app.mints == []


def test_a_github_task_push_without_the_key_is_refused_with_the_setup_message(ctx, repo, github_app, fake_gh, watchers):
    root, remote = repo
    keystore.remove(app.KEY)
    t = gtask(ctx)
    _committed(ctx, t, root)
    with pytest.raises(GitModeError, match=r"docs/GITHUB_APP\.md"):
        pr_push(ctx, t, fake_gh.client)
    assert fake_gh() == []


def test_app_key_stores_the_pem_and_app_forget_removes_it(ctx, rsa_key, tmp_path):
    from agent.github.cli import cmd_github

    pem = tmp_path / "app.pem"
    pem.write_bytes(rsa_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                                          serialization.NoEncryption()))
    console = Console(record=True, width=200)
    assert cmd_github(ctx, type("A", (), {"action": "app-key", "name": str(pem), "list": None})(), console) == 0
    assert keystore.get(app.KEY) and "BEGIN" not in keystore.get(app.KEY)
    assert cmd_github(ctx, type("A", (), {"action": "app-key", "name": str(tmp_path / "x"), "list": None})(),
                      console) == 1
    assert cmd_github(ctx, type("A", (), {"action": "app-forget", "name": "", "list": None})(), console) == 0
    assert keystore.get(app.KEY) is None


@pytest.mark.parametrize(("host", "gets"), [("github.com", True), ("evil.example", False),
                                            ("github.com.evil.example", False)])
def test_the_push_credential_helper_gives_the_token_only_to_github(tmp_path, host, gets):
    import subprocess

    env = {**os.environ, client.APP_TOKEN_ENV: "ghs_probe", "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}
    r = subprocess.run(["git", "-c", "credential.interactive=false", *client.APP_NET, "credential", "fill"],
                       input=f"protocol=https\nhost={host}\n\n", capture_output=True, text=True, env=env, cwd=tmp_path)
    assert ("password=ghs_probe" in r.stdout) is gets
