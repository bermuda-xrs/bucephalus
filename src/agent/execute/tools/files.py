from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import subprocess
import threading
import uuid
import weakref
from bisect import bisect_left
from collections import Counter
from itertools import islice
from pathlib import Path

from ...frozen import interpreter_argv
from ...kernel.types import Taint
from ...platform import current
from ...scratch import drop
from ...shown import cut
from .spec import _STR, ToolSpec, _s, reader, say


MAX_READ_CHARS = 200_000


MAX_GLOB_HITS = 200


MAX_GREP_HITS = 100


MAX_GREP_PER_FILE = 20


GREP_SECONDS = 10


LF, CRLF = chr(10), chr(13) + chr(10)


_BREAK = re.compile(r"\r\n|\r|\n")


def _resolve(ctx, path: str) -> Path:
    p = Path(path)
    return p if p.is_absolute() else Path(ctx.config.root) / p


def _load(p: Path) -> str:
    return p.read_bytes().decode("utf-8")


def _save(p: Path, text: str) -> int:
    data = text.encode("utf-8")
    if p.is_symlink():
        p = Path(os.path.realpath(p))
    p.parent.mkdir(parents=True, exist_ok=True)
    existed = p.exists()
    if existed:
        open(p, "r+b").close()  # on POSIX a replace would succeed over a read-only file
    tmp = p.with_name(f".{uuid.uuid4().hex}.part")
    try:
        # private until it has the old file's access rights
        with open(tmp, "xb", opener=(lambda f, flags: os.open(f, flags, 0o600)) if existed else None) as fh:
            fh.write(data)
        if existed:
            current.swap_in(tmp, p)
        else:
            os.replace(tmp, p)
    except PermissionError:  # no new file allowed here, another program has it open, or its access rights would be lost
        if not existed:
            raise
        with open(p, "r+b") as fh:
            fh.write(data)
            fh.truncate()
    finally:
        drop(tmp)
    return len(data)


def _eol(raw: str) -> str:
    ends = Counter(_BREAK.findall(raw))
    return max(ends, key=lambda e: (e != chr(13), ends[e])) if ends else LF  # a log redraws a line with a bare CR


def _own_endings(new: str, old: str, eol: str) -> str:
    was, ends = _BREAK.split(old), _BREAK.findall(old)
    now = new.replace(CRLF, LF).split(LF)
    most = min(len(was), len(now)) - 1
    head = tail = 0
    while head < most and was[head] == now[head]:
        head += 1
    while tail < most - head and was[-1 - tail] == now[-1 - tail]:
        tail += 1
    last = len(ends) - tail
    middle = ends[head:last][:len(now) - 1 - head - tail]
    middle += [eol] * (len(now) - 1 - head - tail - len(middle))
    return "".join(a + b for a, b in zip(now, [*ends[:head], *middle, *ends[last:], ""]))


def line_anchor(n: int, line: str) -> str:
    return f"{n}:{hashlib.sha1(line.encode('utf-8')).hexdigest()[:2]}"


def _anchored(text: str) -> str:
    out = []
    for i, line in enumerate(text.splitlines(keepends=True), 1):
        out.append(line_anchor(i, line.rstrip(CRLF)) + "|" + line)
    return "".join(out)


_SHOWN: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


def _lines_shown(ctx, task, p: Path) -> dict[int, tuple[str, int]]:
    return _SHOWN.setdefault(ctx, {}).setdefault((task.id, os.path.normcase(os.path.abspath(p))), {})


def _remember(ctx, task, p: Path, anchored: str, total: int) -> None:
    shown = _lines_shown(ctx, task, p)
    for ln in anchored.splitlines(keepends=True):
        mark, _, line = ln.partition("|")
        shown[int(mark.split(":")[0])] = (line.rstrip(CRLF), total)


def hashline(ctx) -> bool:
    b = ctx.backends.get("cloud")
    return b is not None and b.cfg.edit_style == "hashline"


def tool_edit_lines(ctx, task, path: str, start: str, end: str, content: str) -> dict:
    p = _resolve(ctx, path)
    if not p.is_file():
        return {"ok": False, "error": f"no such file: {path}"}
    raw = _load(p)
    lines = raw.splitlines(keepends=True)
    shown = _lines_shown(ctx, task, p)

    def is_at(n: int, text: str) -> bool:
        return 1 <= n <= len(lines) and lines[n - 1].rstrip(CRLF) == text

    def at(anchor: str):
        try:
            n = int(str(anchor).split(":", 1)[0])
        except ValueError:
            return None
        text, total = shown.get(n, ("", 0))
        # two hex digits also fit 1 line in 256 by chance, so the line must be the one that was shown
        if n not in shown or line_anchor(n, text) != str(anchor) or not is_at(n, text):
            return None
        moved = len(lines) - total if total else 0
        return None if moved and is_at(n + moved, text) else n

    s, e = at(start), at(end)
    if s is None or e is None or e < s:
        bad = start if s is None else end
        return {"ok": False, "error": f"anchor {bad} does not match the file now: read the file again and use its "
                                      "current anchors"}
    gone = "".join(lines[s - 1:e])
    ends_open = e == len(lines) and not gone.endswith((chr(10), chr(13)))
    new = content if content.endswith(LF) or not content or ends_open else content + LF
    _save(p, "".join([*lines[:s - 1], _own_endings(new, gone, _eol(raw)), *lines[e:]]))
    return {"ok": True, "path": str(p), "replaced": f"lines {s} to {e}"}


EDIT_LINES = ToolSpec(
    "edit_lines", tool_edit_lines,
    {"type": "object", "properties": {"path": {"type": "string"}, "start": {"type": "string"},
                                      "end": {"type": "string"}, "content": {"type": "string"}},
     "required": ["path", "start", "end", "content"]},
    side_effecting=True, max_arg_taint=Taint.USER, output_taint=Taint.TRUSTED,
    description="replace the lines from anchor start to anchor end (anchors like 12:a3, as read_file shows them) "
                "with content")


def tool_read_file(ctx, task, path: str, page: int | None = None) -> dict:
    p = _resolve(ctx, path)
    if not p.exists():
        return {"ok": False, "error": f"no such file: {path}"}
    if not p.is_file():
        return {"ok": False, "error": f"not a file: {path}"}
    with p.open(encoding="utf-8", errors="replace") as fh:
        text = fh.read(MAX_READ_CHARS + 1)
    cut = len(text) > MAX_READ_CHARS
    text = text[:MAX_READ_CHARS]
    total = 0 if cut else len(text.splitlines())
    anchored = hashline(ctx)
    if anchored:
        text = _anchored(text)
    out = {"ok": True, "path": str(p), "content": text, "bytes": p.stat().st_size}
    mark = ""
    if cut:
        out["truncated"] = True
        mark = _cut_mark(ctx)
    if page is None and ctx.config.long_files != "pages":
        if anchored:
            _remember(ctx, task, p, text, total)
        return {**out, "content": text + mark}
    pages = _pages(ctx, text)
    try:
        n = 1 if page is None else int(page)
    except (TypeError, ValueError):
        n = 0
    if not 1 <= n <= len(pages):
        return {"ok": False, "error": f"no page {page}: {path} has {len(pages)} pages"}
    content = pages[n - 1]
    if anchored:
        _remember(ctx, task, p, content, total)
    if n < len(pages):
        content += say(ctx, f"\n[page {n} of {len(pages)}; the next is read_file(path={path!r}, page={n + 1})]")
    else:
        content += mark
    return {**out, "content": content, "page": n, "pages": len(pages)}


READ_FILE = reader(
    "read_file", tool_read_file,
    {"type": "object", "properties": {"path": _STR, "page": {"type": "integer"}}, "required": ["path"]},
    description="read a UTF-8 file from disk; a long one comes in pages, read the next with page=2, 3, ...")


def _cut_mark(ctx) -> str:
    ways = [f"{what} with {tool}" for what, tool in (
        ("find text in the rest", "grep"), ("find text in the rest", "search"), ("read the rest", "run_code"))
        if tool in ctx.tools]
    how = f" You can {' or '.join(ways)}." if ways else ""
    return say(ctx, f"\n[cut here: this is only the first {MAX_READ_CHARS} characters of the file.{how} "
                    "Do not write the whole file back from this text: the rest would be lost.]")


def _pages(ctx, text: str) -> list[str]:
    from ...tokens import count_tokens
    from ..loop import page_tokens

    budget = page_tokens(ctx)
    pages, cur, n = [], [], 0
    for line in text.splitlines(keepends=True):
        t = count_tokens(line)
        if cur and n + t > budget:
            pages.append("".join(cur))
            cur, n = [], 0
        cur.append(line)
        n += t
    pages.append("".join(cur))
    return pages


def tool_list_dir(ctx, task, path: str = ".") -> dict:
    p = _resolve(ctx, path)
    if not p.is_dir():
        return {"ok": False, "error": f"not a directory: {path}"}
    entries = sorted(
        (f"{e.name}/" if e.is_dir() else e.name) for e in p.iterdir()
    )
    return {"ok": True, "path": str(p), "entries": entries}


LIST_DIR = reader(
    "list_dir", tool_list_dir,
    {"type": "object", "properties": {"path": _STR}, "required": []},
    description="list the entries of a directory")


def tool_write_file(ctx, task, path: str, content: str) -> dict:
    p = _resolve(ctx, path)
    existed = p.exists()
    old = p.read_text(encoding="utf-8", errors="replace") if existed and _write_diff(ctx) else None
    text = content
    if existed and CRLF not in content:  # read_file never shows one, so a model that writes it means it
        with contextlib.suppress(UnicodeDecodeError):
            raw = _load(p)
            text = _own_endings(content, raw, _eol(raw))
    out = {"ok": True, "path": str(p), "bytes": _save(p, text), "overwrote": existed}
    if old is not None:
        before, after = old.splitlines(), content.splitlines()
        out.update(removed=_cut([x for x in before if x not in after]), added=_cut([x for x in after if x not in before]))
    return out


WRITE_FILE = ToolSpec(
    "write_file",
    tool_write_file,
    _s(path=_STR, content=_STR),
    side_effecting=True,
    max_arg_taint=Taint.USER,
    output_taint=Taint.TRUSTED,
    description="write a UTF-8 file inside artifact_scope",
)


def _write_diff(ctx) -> bool:
    b = ctx.backends.get("cloud")
    return b is not None and b.cfg.on("write_diff")


def _cut(lines: list[str], keep: int = 12) -> list[str]:
    return lines if len(lines) <= keep else [*lines[:keep], f"... {len(lines) - keep} more"]


def _reachable(ctx, task, f: Path, state) -> bool:
    from ...security.capabilities import is_protected, within_scope

    root = ctx.config.root
    ok, _ = within_scope({"path": str(f)}, task.contract.artifact_scope, root)
    return ok and not is_protected(str(f), root, state)


def tool_glob(ctx, task, pattern: str, path: str = ".") -> dict:
    from ...security.capabilities import task_state_paths

    root = _resolve(ctx, path)
    if not root.is_dir():
        return {"ok": False, "error": f"not a directory: {path}"}
    state = task_state_paths(ctx, task)
    hits = sorted(str(h.relative_to(root)) for h in root.glob(pattern)
                  if h.is_file() and _reachable(ctx, task, h, state))
    return {"ok": True, "path": str(root), "pattern": pattern,
            "matches": hits[:MAX_GLOB_HITS],
            "truncated": len(hits) > MAX_GLOB_HITS, "total": len(hits)}


GLOB = reader(
    "glob", tool_glob,
    {"type": "object",
     "properties": {"pattern": _STR, "path": _STR},
     "required": ["pattern"]},
    description="list files matching a glob pattern")


_ATOM = r"(?:[^\\.^$*+?{}\[\]|()]|[.^$]|\\[\W_bBdDsSwW])"


# at most one repeat, of one character, with nothing after it: the time grows with the text, never faster
_PLAIN = re.compile(rf"{_ATOM}*[*+?]?(?:\|{_ATOM}*[*+?]?)*")


_MATCHER = """
import json, re, sys, time
rx = re.compile(json.loads(sys.stdin.buffer.readline()))
for ask in sys.stdin.buffer:
    text, most, *whole = json.loads(ask)
    found, t0 = [], time.monotonic()
    for n, line in enumerate([text] if any(whole) else text.splitlines(), 1):
        if rx.search(line):
            found.append(n)
            if len(found) >= most:
                break
    sys.stdout.buffer.write(json.dumps([found, time.monotonic() - t0]).encode() + bytes([10]))
    sys.stdout.buffer.flush()
"""


@contextlib.contextmanager
def _matching(rx: re.Pattern, whole: bool = False):
    if len(rx.pattern) <= 100 and _PLAIN.fullmatch(rx.pattern):
        yield lambda text, most: list(islice(
            (n for n, line in enumerate([text] if whole else text.splitlines(), 1) if rx.search(line)), most))
        return

    # re holds the interpreter lock while it searches, so only another process can be stopped
    proc, close = current.spawn_tree([*interpreter_argv(), "-c", _MATCHER], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    closers, left = [close], float(GREP_SECONDS)

    def end() -> None:
        while closers:
            closers.pop()()

    def ask(text: str, most: int) -> list[int]:
        nonlocal left
        reply = b""
        timer = threading.Timer(left, end)
        timer.start()
        try:
            proc.stdin.write(json.dumps([text, most, whole]).encode() + b"\n")
            proc.stdin.flush()
            reply = proc.stdout.readline()
        except OSError:
            pass
        finally:
            timer.cancel()
            timer.join()
        if not reply:
            raise RuntimeError("the search process ended early") if closers else TimeoutError
        found, spent = json.loads(reply)
        left -= spent  # only the matching: a big tree of files may take as long as it needs
        return found

    try:
        proc.stdin.write(json.dumps(rx.pattern).encode() + b"\n")
        yield ask
    finally:
        end()
        proc.wait()
        proc.stdout.close()
        with contextlib.suppress(OSError):
            proc.stdin.close()


def tool_grep(ctx, task, pattern: str, path: str = ".",
              glob: str = "**/*") -> dict:
    root = _resolve(ctx, path)
    if not root.is_dir():
        return {"ok": False, "error": f"not a directory: {path}"}
    try:
        rx = re.compile(pattern)
    except re.error as e:
        return {"ok": False, "error": f"bad regex {pattern!r}: {e}"}

    from ...security.capabilities import task_state_paths

    hits: list[dict] = []
    truncated = False
    state = task_state_paths(ctx, task)
    if "/" not in glob and not glob.startswith("**"):
        glob = "**/" + glob  # like ripgrep: a glob without a slash names files at any depth
    with _matching(rx) as matches:
        for f in sorted(root.glob(glob)):
            if not f.is_file() or not _reachable(ctx, task, f, state):
                continue
            try:
                text = f.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            name, most = str(f.relative_to(root)), min(MAX_GREP_PER_FILE, MAX_GREP_HITS - len(hits))
            try:
                found = matches(text, most)
            except TimeoutError:
                return {"ok": False, "matches": hits, "error": (
                    f"the search was stopped in {name}: matching this pattern took more than {GREP_SECONDS} s. Use a "
                    "pattern with fewer repeats (* and +) inside or next to each other, or a narrower path or glob.")}
            lines = text.splitlines() if found else []
            hits += [{"file": name, "line": n, "text": cut(lines[n - 1].strip(), 300)} for n in found]
            truncated = truncated or len(found) >= most
            if len(hits) >= MAX_GREP_HITS:
                break
    return {"ok": True, "path": str(root), "pattern": pattern,
            "matches": hits, "truncated": truncated}


GREP = reader(
    "grep", tool_grep,
    {"type": "object",
     "properties": {"pattern": _STR, "path": _STR, "glob": _STR},
     "required": ["pattern"]},
    description="search file contents for a regex")


def tool_search(ctx, task, pattern: str, path: str = ".", glob: str | None = None,
                names: bool = False) -> dict:
    if names:
        recursive = pattern if ("/" in pattern or "**" in pattern) else f"**/{pattern}"
        out = tool_glob(ctx, task, pattern=recursive, path=path)
        if out.get("ok") and not out["matches"] and " " in pattern:  # no file name has a space: it meant contents
            out = tool_grep(ctx, task, pattern=pattern, path=path, glob=glob or "**/*")
            out["note"] = "No file name can contain a space, so this searched file contents instead (names=false)."
        elif out.get("ok") and not out["matches"]:
            out["note"] = "No file name matches. names=true matches file NAMES; to search inside files, use names=false."
        return out
    return tool_grep(ctx, task, pattern=pattern, path=path, glob=glob or "**/*")


SEARCH = reader(
    "search", tool_search,
    {"type": "object",
     "properties": {"pattern": _STR, "path": _STR, "glob": _STR, "names": {"type": "boolean"}},
     "required": ["pattern"]},
    description="search file contents for a regex (or, with names=true, file names for a glob)")


def tool_edit_file(ctx, task, path: str, old: str, new: str,
                   count: int = 1) -> dict:
    p = _resolve(ctx, path)
    if not p.exists():
        return {"ok": False, "error": f"no such file: {path}"}
    raw = _load(p)
    spots = [m.span() for m in re.finditer(re.escape(_BREAK.sub(LF, old)), _BREAK.sub(LF, raw))]
    found = len(spots)
    if found == 0:
        return {"ok": False, "error": (
            f"the exact text to replace was not found in {path}. Read the "
            "file and copy the target text verbatim, including indentation.")}
    if found != count:
        return {"ok": False, "error": (
            f"the text to replace appears {found} times in {path} but count="
            f"{count} was given. Include more surrounding context to make it "
            f"unique, or pass count={found} if every occurrence should change.")}
    pairs = [m.start() - i for i, m in enumerate(re.finditer(CRLF, raw))]  # where each CRLF is when it counts as one
    eol, parts, done = _eol(raw), [], 0
    for a, b in spots:
        a, b = a + bisect_left(pairs, a), b + bisect_left(pairs, b)
        parts += [raw[done:a], _own_endings(new, raw[a:b], eol)]
        done = b
    return {"ok": True, "path": str(p), "replacements": found, "bytes": _save(p, "".join([*parts, raw[done:]]))}


EDIT_FILE = ToolSpec(
    "edit_file",
    tool_edit_file,
    {"type": "object",
     "properties": {"path": _STR, "old": _STR, "new": _STR,
                    "count": {"type": "integer"}},
     "required": ["path", "old", "new"]},
    side_effecting=True,
    max_arg_taint=Taint.USER,
    output_taint=Taint.TRUSTED,
    description="replace an exact string in a file inside artifact_scope",
)


_HUNK = re.compile(r"@@ -(\d+)(?:,(\d+))? \+\d")


def _place(head: str, lines: list[tuple]) -> tuple[int | None, str]:
    total = len(lines) - (bool(lines) and lines[-1][0] == "")
    m = _HUNK.match(head)
    if not total or not (m or head.strip("@ ")):
        return total, ""
    if not m:
        return None, ("it only adds lines and does not say where. Put a context line (starting ' ') next to them, or "
                      "use a bare '@@' to add them at the end.")
    n, after = int(m[1]), m[2] is not None and int(m[2]) == 0  # "-5,0" is after line 5, "-5" is in front of it
    if n == 0:
        return 0, ""
    at = next((i for i, ln in enumerate(lines) if ln[2] == n), None)
    if at is None or (after and at >= total):
        return None, (f"'@@' names line {n}, which is not there: the file has {total} lines now. Read the file and "
                      "put a context line (starting ' ') next to the added ones.")
    return at + after, ""


_PATCH_FORM = "a patch is hunks, each starting with a line '@@'"


def tool_apply_patch(ctx, task, path: str, patch: str) -> dict:
    p = _resolve(ctx, path)
    raw = _load(p) if p.exists() else ""
    eol = _eol(raw)
    texts = _BREAK.split(raw)
    lines = list(zip(texts, [*_BREAK.findall(raw), ""], range(1, len(texts) + 1)))
    hunks, cur = [], None
    for ln in patch.replace(CRLF, LF).split(LF):
        if ln.startswith("@@"):
            cur = []
            hunks.append((ln, cur))
        elif cur is not None:
            cur.append(ln)
        elif ln.strip():
            return {"ok": False, "error": _PATCH_FORM}
    if not hunks:
        return {"ok": False, "error": _PATCH_FORM}
    for n, (head, h) in enumerate(hunks, 1):
        while h and h[-1] == "":
            h.pop()
        steps = []
        for ln in h:
            if ln and ln[0] not in " -+":
                return {"ok": False, "error": f"hunk {n}: every line starts with ' ', '-' or '+'; got {ln[:40]!r}"}
            steps.append((ln[:1] or " ", ln[1:]))
        old = [body for tag, body in steps if tag != "+"]
        if not old:
            at, why = _place(head, lines)
            if at is None:
                return {"ok": False, "error": f"hunk {n}: {why}"}
        else:
            texts = [ln[0] for ln in lines]
            found = [i for i in range(len(lines) - len(old) + 1) if texts[i:i + len(old)] == old]
            if not found:
                return {"ok": False, "error": (
                    f"hunk {n}: the lines to replace were not found in {path}. Read the file and copy "
                    "the context and '-' lines verbatim, including indentation.")}
            if len(found) > 1:
                return {"ok": False, "error": (
                    f"hunk {n}: the lines to replace appear {len(found)} times in {path}. Add context "
                    "lines around the change to make it unique.")}
            at = found[0]
        new, gone, i = [], [], at
        for tag, body in steps:
            if tag == "+":
                new.append((body, gone.pop(0) if gone else eol, None))
                continue
            if tag == "-":
                gone.append(lines[i][1])
            else:
                gone = []
                new.append(lines[i])
            i += 1
        lines[at:i] = new
    text = "".join(body + (end or eol) for body, end, _ in lines[:-1]) + "".join(ln[0] for ln in lines[-1:])
    return {"ok": True, "path": str(p), "hunks": len(hunks), "bytes": _save(p, text)}


APPLY_PATCH = ToolSpec(
    "apply_patch",
    tool_apply_patch,
    _s(path=_STR, patch=_STR),
    side_effecting=True,
    max_arg_taint=Taint.USER,
    output_taint=Taint.TRUSTED,
    description=("edit one file inside artifact_scope with hunks: a line '@@', then lines "
                 "starting ' ' (context), '-' (remove) or '+' (add); each hunk's context "
                 "and '-' lines must match the file exactly once"),
)


SPECS = (READ_FILE, LIST_DIR, WRITE_FILE, GLOB, GREP, SEARCH, EDIT_FILE, APPLY_PATCH,)
