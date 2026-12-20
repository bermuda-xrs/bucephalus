from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ..keystore import scrubbed

GH = ("gh",)
SAFE = ("-c", "core.sshCommand=ssh", "-c", "protocol.ext.allow=never")
NET = ("-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential", *SAFE)
APP_TOKEN_ENV = "BUCEPHALUS_GH_APP_TOKEN"
APP_NET = ("-c", "credential.helper=", "-c", "credential.https://github.com.helper=!f() { test \"$1\" = get && printf "
           f"'username=x-access-token\\npassword=%s\\n' \"${APP_TOKEN_ENV}\"; }}; f", *SAFE)


@dataclass
class Resp:
    status: int
    headers: dict = field(default_factory=dict)
    data: Any = None


class Gh:
    def __init__(self, cwd: str | None = None, exe: tuple[str, ...] | None = None,
                 token: Callable[[], str] | None = None):
        self.cwd = cwd
        self.exe = exe
        self.token = token

    def at(self, cwd: str) -> Gh:
        return Gh(cwd, self.exe, self.token)

    def with_token(self, token: Callable[[], str]) -> Gh:
        return Gh(self.cwd, self.exe, token)

    def env(self) -> dict | None:
        return None if self.token is None else {**scrubbed(dict(os.environ)), "GH_TOKEN": self.token()}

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
        return Resp(int(m.group(1)) if m else 0, hdrs, data)

    def open_pr(self, branch: str) -> str | None:
        r = self.run("pr", "list", "--head", branch, "--state", "open", "--json", "url", "--jq", ".[0].url")
        url = r.stdout.strip() if r.returncode == 0 else ""
        return url if url.startswith("https://") else None

    def protected(self, branch: str) -> bool:
        r = self.run("api", f"repos/{{owner}}/{{repo}}/branches/{branch}", "--jq", ".protected")
        return r.returncode == 0 and r.stdout.strip() == "true"

    def create_draft(self, branch: str, base: str, title: str, body: str) -> subprocess.CompletedProcess:
        return self.run("pr", "create", "--draft", "--head", branch, "--base", base, "--title", title,
                        "--body-file", "-", stdin=body)
