from __future__ import annotations

import ast
import os
from collections import Counter
from pathlib import Path

from ..kernel.types import Taint
from ..security.capabilities import observe_call

SHORT = 4  # fewer signs than this are a part of nearly everything
MAX_SEEN_BYTES = 4_000_000
MAX_LISTED = 500
SAME_CONTENT = {"mkdir", "chmod", "chown", "utime", "chflags", "setxattr", "removexattr"}
AWAY = {"remove", "rmdir", "rename", "move", "rmtree"}


def texts(value) -> list[str]:
    if isinstance(value, dict):
        return [t for k, v in value.items() for t in (*texts(k), *texts(v))]
    if isinstance(value, (list, tuple)):
        return [t for v in value for t in texts(v)]
    return [] if value is None else [value if isinstance(value, str) else repr(value)]


def _bare(text: str) -> str:
    return " ".join(text.split())


class OwnWords:
    """The literals of a program, each one whole, with those that Python itself puts together."""

    def __init__(self, code: str):
        said = [n.value for n in ast.walk(ast.parse(code)) if isinstance(n, ast.Constant)]
        said += [n.arg for n in ast.walk(ast.parse(code)) if isinstance(n, ast.keyword) and n.arg]
        self.said = Counter(_bare(t) for v in said for t in texts(v))
        todo = [compile(code, "<action>", "exec", dont_inherit=True)]
        while todo:
            c = todo.pop()
            if isinstance(c, (str, int, float)):
                self.said[_bare(texts(c)[0])] += 0
            else:
                todo += c if isinstance(c, (tuple, frozenset)) else getattr(c, "co_consts", ())

    def holds(self, value) -> bool:
        parts = Counter(_bare(t) for t in texts(value))
        if any(p and p not in self.said for p in parts):
            return False
        # a list of single letters says anything, so each short one counts once for each time the program says it
        return all(len(p) >= SHORT or n <= max(self.said[p], 1) for p, n in parts.items() if p)


class Seen:
    """Shows the taint tracker what a program opened by itself, as if the agent had read it with a tool."""

    def __init__(self, ctx, task):
        self.ctx, self.task = ctx, task
        self.root = os.path.realpath(str(ctx.config.root))
        self.unseen = self.moved = False
        self.read: set[str] = set()
        self.changed: set[str] = set()
        self.gone: set[str] = set()
        self.listed: set[str] = set()
        self.bytes = 0
        self.shown: dict[str, tuple] = {}

    def __call__(self, touches: list[tuple[str, str, str]] | None) -> None:
        try:
            if touches is None:
                raise ValueError("the record of the program is not whole")
            self._take(touches)
        except Exception:  # noqa: BLE001
            self.unseen = True

    def _take(self, touches: list[tuple[str, str, str]]) -> None:
        now: dict[tuple[str, str], str] = {}
        for op, path, home in touches:
            key = path.casefold()
            if op in ("sqlite", "attach"):
                self.unseen = self.unseen or path not in ("", ":memory:")
            elif op in ("read", "list"):
                now[op, path] = home
                if op == "read":
                    self.read.add(key)
            elif op not in SAME_CONTENT:
                self.changed.add(key)
                if op in AWAY:
                    self.gone.add(key)
                    self.moved = self.moved or op in ("rename", "move")
                    self.ctx.taint_tracker(self.task.id).observe(os.path.basename(path), Taint.UNTRUSTED)  # a listing had it
        # what the program read may not be there any more, so showing the file would show something else
        self.unseen = self.unseen or not self.read.isdisjoint(self.changed) or any(
            str(p) in self.gone for r in self.read for p in Path(r).parents) if self.changed else self.unseen
        for (op, path), home in now.items():
            (self._file if op == "read" else self._folder)(path, home)

    def _inside(self, home: str) -> bool:
        return home == self.root or home.startswith(self.root + os.sep)

    def _show(self, tool: str, home: str, result: dict, text: str) -> None:
        inside = self._inside(home)
        path = os.path.relpath(home, self.root).replace(os.sep, "/") if inside else ""
        if inside:
            observe_call(self.ctx, self.task, tool, {"path": path}, {"ok": True, "path": path, **result}, text, Taint.UNTRUSTED)
        else:
            self.ctx.taint_tracker(self.task.id).observe(text, Taint.UNTRUSTED)

    def _file(self, path: str, home: str) -> None:
        if os.path.isdir(path):
            return self._folder(path, home)
        if not os.path.lexists(path):  # it never was: had the program removed it, that would be on the record
            return
        st = os.stat(path)
        stamp = (st.st_mtime_ns, st.st_size)
        if self.shown.get(path) == stamp:
            return
        self.bytes += st.st_size
        if self.bytes > MAX_SEEN_BYTES or not os.path.isfile(path):
            raise ValueError("too much to look at, or no plain file")
        with open(path, "rb") as fh:
            text = fh.read(MAX_SEEN_BYTES).decode("utf-8")
        self.shown[path] = stamp
        self._show("read_file", home, {}, text)

    def _folder(self, path: str, home: str) -> None:
        if path in self.listed:
            return
        self.listed.add(path)
        if not os.path.isdir(path):  # the names of files that were removed one by one are shown already
            self.unseen = self.unseen or self.moved
            return
        if len(self.listed) > MAX_LISTED:
            raise ValueError("too many folders to look at")
        names = sorted(os.listdir(path))
        self._show("list_dir", home, {"entries": names}, "\n".join(names))
