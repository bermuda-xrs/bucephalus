from __future__ import annotations

import copy
import json
import os
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ..gitmode import GitModeError, git
from ..keystore import scrubbed

GH = ("gh",)
SAFE = ("-c", "core.sshCommand=ssh", "-c", "protocol.ext.allow=never")
NET = ("-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential", *SAFE)
APP_TOKEN_ENV = "BUCEPHALUS_GH_APP_TOKEN"
APP_NET = ("-c", "credential.helper=", "-c", "credential.https://github.com.helper=!f() { test \"$1\" = get && printf "
           f"'username=x-access-token\\npassword=%s\\n' \"${APP_TOKEN_ENV}\"; }}; f",
           "-c", "url.https://github.com/.insteadOf=git@github.com:",
           "-c", "url.https://github.com/.insteadOf=ssh://git@github.com/", *SAFE)
NO_GH = "the gh program was not found; install it from https://cli.github.com and run `gh auth login`"

MAX_PAGES = 40


@dataclass
class Resp:
    status: int
    headers: dict = field(default_factory=dict)
    data: Any = None

    @property
    def error(self) -> str:
        return str(self.data.get("error") or "") if self.status == 0 and isinstance(self.data, dict) else ""

    @property
    def more(self) -> bool:
        return self.status == 200 and 'rel="next"' in self.headers.get("link", "")


def read_pages(client, path: str, headers: dict | None = None) -> list[Resp]:
    out = [client.api(path, headers)]
    while out[-1].more and len(out) < MAX_PAGES:
        out.append(client.api(f"{path}{'&' if '?' in path else '?'}page={len(out) + 1}"))
    return out


def limited(r: Resp) -> bool:
    return r.status == 429 or r.status == 403 and (
        "retry-after" in r.headers or r.headers.get("x-ratelimit-remaining") == "0")


class GitHubUnreachable(GitModeError):
    pass


def pr_view(gh, url: str, fields: str) -> dict:
    try:
        v = json.loads(gh.run("pr", "view", url, "--json", fields).stdout or "null")
    except ValueError:
        return {}
    return v if isinstance(v, dict) else {}


def ours(pr: dict) -> bool:
    return pr.get("isCrossRepository") is False


def remote_repo(where, remote: str = "origin") -> str:
    try:
        r = git(where, "config", "--get", f"remote.{remote}.url", check=False)
    except (GitModeError, OSError, subprocess.SubprocessError):
        return ""
    m = re.search(r"github\.com[:/]([^/\s]+/[^/\s]+?)(?:\.git)?/?$", r.stdout.strip())
    return m.group(1).lower() if m else ""


class Gh:
    def __init__(self, cwd: str | None = None, exe: tuple[str, ...] | None = None,
                 token: Callable[[], str] | None = None):
        self.cwd = cwd
        self.exe = exe
        self.token = token
        self.repo = ""

    def _with(self, **changed) -> Gh:
        gh = copy.copy(self)
        vars(gh).update(changed)
        return gh

    def at(self, cwd: str) -> Gh:
        return self._with(cwd=cwd)

    def with_token(self, token: Callable[[], str]) -> Gh:
        return self._with(token=token)

    def named(self, repo: str) -> Gh:
        return self._with(repo=repo)

    def env(self) -> dict | None:
        env = None if self.token is None else {**scrubbed(dict(os.environ)), "GH_TOKEN": self.token()}
        return {**(env or os.environ), "GH_REPO": self.repo} if self.repo else env

    def git_net(self) -> tuple[tuple[str, ...], dict | None]:
        return (NET, None) if self.token is None else (APP_NET, {APP_TOKEN_ENV: self.token()})

    @property
    def argv(self) -> tuple[str, ...]:
        return self.exe or GH

    def run(self, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess:
        return subprocess.run([*self.argv, *args], cwd=self.cwd, input=stdin, capture_output=True, text=True,  # noqa: S603
                              encoding="utf-8", errors="replace", timeout=120, env=self.env())

    def api(self, path: str, headers: dict | None = None) -> Resp:
        argv = [*self.argv, "api", "--include", path]
        for k, v in (headers or {}).items():
            argv += ["-H", f"{k}: {v}"]
        env = self.env()
        try:
            r = subprocess.run(argv, cwd=self.cwd, capture_output=True, text=True, encoding="utf-8",  # noqa: S603
                               errors="replace", timeout=60, env=env)
        except FileNotFoundError:
            return Resp(0, {}, {"error": NO_GH})
        except (OSError, subprocess.TimeoutExpired) as e:
            return Resp(0, {}, {"error": str(e)[:200]})
        head, _, body = r.stdout.replace("\r\n", "\n").partition("\n\n")
        lines = head.splitlines()
        m = re.match(r"HTTP/\S+ (\d{3})", lines[0]) if lines else None
        hdrs = {k.strip().lower(): v.strip() for k, _, v in (ln.partition(":") for ln in lines[1:])}
        try:
            data = json.loads(body) if body.strip() else None
        except ValueError:
            data = None
        return Resp(int(m.group(1)), hdrs, data) if m else Resp(0, hdrs, {"error": r.stderr.strip()[:200]})

    def open_pr(self, branch: str, stored: str | None = None) -> str | None:
        if stored:
            v = pr_view(self, stored, "state,isCrossRepository,headRefName")
            if ours(v) and v.get("state") == "OPEN" and v.get("headRefName") == branch:
                return stored
        r = self.run("pr", "list", "--head", branch, "--state", "open", "--limit", "1000", "--json", "url,isCrossRepository")
        try:
            rows = json.loads(r.stdout or "[]")
        except ValueError:
            rows = None
        if r.returncode != 0 or not isinstance(rows, list):
            raise GitHubUnreachable(f"gh pr list failed: {(r.stderr or r.stdout).strip()[:300]}")
        return next((p["url"] for p in rows if ours(p) and str(p.get("url", "")).startswith("https://")), None)

    def protected(self, branch: str) -> bool:
        r = self.run("api", f"repos/{{owner}}/{{repo}}/branches/{branch}", "--jq", ".protected")
        return r.returncode == 0 and r.stdout.strip() == "true"

    def create_draft(self, branch: str, base: str, title: str, body: str) -> subprocess.CompletedProcess:
        return self.run("pr", "create", "--draft", "--head", branch, "--base", base, "--title", title,
                        "--body-file", "-", stdin=body)
