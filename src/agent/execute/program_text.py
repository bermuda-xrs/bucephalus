from __future__ import annotations

import ast
import os
from collections import Counter

from ..kernel.types import Taint
from ..security.capabilities import observe_call

SHORT = 4  # fewer signs than this are a part of nearly everything
MAX_STEPS = 20_000
MAX_SEEN_BYTES = 4_000_000
MAX_LISTED = 500
SAME_CONTENT = {"read", "list", "mkdir", "chmod", "chown", "utime", "chflags", "setxattr", "removexattr"}
AWAY = {"remove", "rmdir", "rename", "move", "rmtree"}


def texts(value) -> list[str]:
    if isinstance(value, dict):
        return [t for k, v in value.items() for t in (*texts(k), *texts(v))]
    if isinstance(value, (list, tuple)):
        return [t for v in value for t in texts(v)]
    return [] if value is None else [value if isinstance(value, str) else repr(value)]


def _bare(text: str) -> str:
    return " ".join(text.split())


def _folded(code: str) -> list[str]:
    todo, out = [compile(code, "<action>", "exec", dont_inherit=True)], []
    while todo:
        c = todo.pop()
        if isinstance(c, str):
            out.append(c)
        else:
            todo += c if isinstance(c, (tuple, frozenset)) else getattr(c, "co_consts", ())
    return out


class OwnWords:
    """What the text of a program itself says: its literals, alone or put together."""

    def __init__(self, code: str):
        nodes = list(ast.walk(ast.parse(code))) if code else []
        said = [t for n in nodes if isinstance(n, ast.Constant) and not isinstance(n.value, bytes) for t in texts(n.value)]
        said += [repr(-n.operand.value) for n in nodes if isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.USub)
                 and isinstance(n.operand, ast.Constant) and isinstance(n.operand.value, (int, float))]
        said += [n.arg for n in nodes if isinstance(n, ast.keyword) and n.arg]
        self.pieces = Counter(p for p in map(_bare, said) if p)
        self.pieces.update({p for p in map(_bare, _folded(code)) if p} - self.pieces.keys() if code else ())
        self.starts: dict[str, list[str]] = {}
        for p in self.pieces:
            self.starts.setdefault(p[0], []).append(p)

    def holds(self, value) -> bool:
        used: Counter[str] = Counter()
        return all(self._made_of_own(_bare(t), used) for t in texts(value))

    def _made_of_own(self, text: str, used: Counter) -> bool:
        if not text or (text in self.pieces and self._long(text)):
            return True
        # a short piece counts once for each time the program says it, and never right beside another one: letters make any word
        todo, steps = [(0, False, ())], 0
        while todo:
            at, after_short, spent = todo.pop()
            steps += 1
            if at == len(text):
                used.update(spent)
                return True
            if steps > MAX_STEPS:
                return False
            if text[at] == " ":
                todo.append((at + 1, False, spent))
            for p in self.starts.get(text[at], ()):
                if not text.startswith(p, at):
                    continue
                if self._long(p) or not any(c.isalnum() for c in p):
                    todo.append((at + len(p), False, spent))
                elif not after_short and used[p] + spent.count(p) < self.pieces[p]:
                    todo.append((at + len(p), True, (*spent, p)))
        return False

    @staticmethod
    def _long(piece: str) -> bool:
        return len(piece) >= SHORT


class Seen:
    """Shows the taint tracker what a program opened by itself, as if the agent had read it with a tool."""

    def __init__(self, ctx, task):
        self.ctx, self.task = ctx, task
        self.root = os.path.realpath(str(ctx.config.root))
        self.unseen = self.away = self.moved = False
        self.read: set[str] = set()
        self.listed: set[str] = set()
        self.bytes = 0
        self.shown: dict[str, tuple] = {}

    def __call__(self, touches: list[tuple[str, str, str]]) -> None:
        now: dict[str, tuple[str, str]] = {}
        for op, path, home in touches:
            self.away, self.moved = self.away or op in AWAY, self.moved or op in ("rename", "move")
            if op in ("sqlite", "attach"):
                self.unseen = self.unseen or path not in ("", ":memory:")
            elif op in ("read", "list"):
                now.setdefault(op + path, (op, home))
                if op == "read":
                    self.read.add(path)
            elif op not in SAME_CONTENT and path in self.read:
                self.unseen = True  # it is no longer what the program read
        for key, (op, home) in now.items():
            path = key[len(op):]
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
        try:
            if not os.path.isfile(path):
                self.unseen = self.unseen or self.away or (os.path.exists(path) and not os.path.isdir(path))
                return
            st = os.stat(path)
            stamp = (st.st_mtime_ns, st.st_size)
            if self.shown.get(path) == stamp:
                return
            self.bytes += st.st_size
            if self.bytes > MAX_SEEN_BYTES:
                self.unseen = True
                return
            with open(path, "rb") as fh:
                text = fh.read(MAX_SEEN_BYTES).decode("utf-8")
        except (OSError, ValueError):
            self.unseen = True
            return
        self.shown[path] = stamp
        self._show("read_file", home, {}, text)

    def _folder(self, path: str, home: str) -> None:
        if path in self.listed:
            return
        self.listed.add(path)
        try:
            names = sorted(os.listdir(path))
        except OSError:
            # a temporary folder is listed while it is removed; what lay in it came from the program
            self.unseen = self.unseen or self.moved or (self.away and self._inside(home))
            return
        if len(self.listed) > MAX_LISTED:
            self.unseen = True
            return
        self._show("list_dir", home, {"entries": names}, "\n".join(names))
