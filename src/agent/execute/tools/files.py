from __future__ import annotations

import hashlib
import re
from pathlib import Path

from ...kernel.types import Taint
from .spec import _STR, ToolSpec, _s, reader, say


MAX_READ_CHARS = 200_000


MAX_GLOB_HITS = 200


MAX_GREP_HITS = 100


MAX_GREP_PER_FILE = 20


def _resolve(ctx, path: str) -> Path:
    p = Path(path)
    return p if p.is_absolute() else Path(ctx.config.root) / p


def line_anchor(n: int, line: str) -> str:
    return f"{n}:{hashlib.sha1(line.encode('utf-8')).hexdigest()[:2]}"


def _anchored(text: str) -> str:
    out = []
    for i, line in enumerate(text.splitlines(keepends=True), 1):
        out.append(line_anchor(i, line.rstrip(chr(13) + chr(10))) + "|" + line)
    return "".join(out)


def hashline(ctx) -> bool:
    b = ctx.backends.get("cloud") if hasattr(ctx, "backends") else None
    return b is not None and b.cfg.edit_style == "hashline"


def tool_edit_lines(ctx, task, path: str, start: str, end: str, content: str) -> dict:
    p = _resolve(ctx, path)
    if not p.is_file():
        return {"ok": False, "error": f"no such file: {path}"}
    lines = p.read_text(encoding="utf-8").splitlines(keepends=True)

    def at(anchor: str):
        try:
            n = int(str(anchor).split(":", 1)[0])
        except ValueError:
            return None
        ok = 1 <= n <= len(lines) and line_anchor(n, lines[n - 1].rstrip(chr(13) + chr(10))) == str(anchor)
        return n if ok else None

    s, e = at(start), at(end)
    if s is None or e is None or e < s:
        bad = start if s is None else end
        return {"ok": False, "error": f"anchor {bad} does not match the file now: read the file again and use its "
                                      "current anchors"}
    new = content if content.endswith(chr(10)) or not content else content + chr(10)
    p.write_text("".join(lines[:s - 1] + [new] + lines[e:]), encoding="utf-8")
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
        text = fh.read(MAX_READ_CHARS)
    if hashline(ctx):
        text = _anchored(text)
    out = {"ok": True, "path": str(p), "content": text, "bytes": p.stat().st_size}
    if page is None and ctx.config.long_files != "pages":
        return out
    pages = _pages(ctx, text)
    try:
        n = 1 if page is None else int(page)
    except (TypeError, ValueError):
        n = 0
    if not 1 <= n <= len(pages):
        return {"ok": False, "error": f"no page {page}: {path} has {len(pages)} pages"}
    content = pages[n - 1]
    if n < len(pages):
        content += say(ctx, f"\n[page {n} of {len(pages)}; the next is read_file(path={path!r}, page={n + 1})]")
    return {**out, "content": content, "page": n, "pages": len(pages)}


READ_FILE = reader(
    "read_file", tool_read_file,
    {"type": "object", "properties": {"path": _STR, "page": {"type": "integer"}}, "required": ["path"]},
    description="read a UTF-8 file from disk; a long one comes in pages, read the next with page=2, 3, ...")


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
    p.parent.mkdir(parents=True, exist_ok=True)
    existed = p.exists()
    old = p.read_text(encoding="utf-8", errors="replace") if existed and _write_diff(ctx) else None
    p.write_text(content, encoding="utf-8")
    out = {"ok": True, "path": str(p), "bytes": len(content.encode("utf-8")), "overwrote": existed}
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
    b = ctx.backends.get("cloud") if hasattr(ctx, "backends") else None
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
    for f in sorted(root.glob(glob)):
        if not f.is_file() or not _reachable(ctx, task, f, state):
            continue
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        per_file = 0
        for n, line in enumerate(text.splitlines(), 1):
            if rx.search(line):
                hits.append({"file": str(f.relative_to(root)), "line": n,
                             "text": line.strip()[:300]})
                per_file += 1
                if per_file >= MAX_GREP_PER_FILE or len(hits) >= MAX_GREP_HITS:
                    truncated = True
                    break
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
    text = p.read_text(encoding="utf-8")
    found = text.count(old)
    if found == 0:
        return {"ok": False, "error": (
            f"the exact text to replace was not found in {path}. Read the "
            "file and copy the target text verbatim, including indentation.")}
    if found != count:
        return {"ok": False, "error": (
            f"the text to replace appears {found} times in {path} but count="
            f"{count} was given. Include more surrounding context to make it "
            "unique, or pass count={found} if every occurrence should change.")}
    text = text.replace(old, new, found)
    p.write_text(text, encoding="utf-8")
    return {"ok": True, "path": str(p), "replacements": found, "bytes": len(text.encode("utf-8"))}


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


_PATCH_FORM = "a patch is hunks, each starting with a line '@@'"


def tool_apply_patch(ctx, task, path: str, patch: str) -> dict:
    p = _resolve(ctx, path)
    nl, crnl = chr(10), chr(13) + chr(10)
    raw = p.read_bytes().decode("utf-8") if p.exists() else ""
    lines = raw.replace(crnl, nl).split(nl)
    hunks, cur = [], None
    for ln in patch.replace(crnl, nl).split(nl):
        if ln.startswith("@@"):
            cur = []
            hunks.append(cur)
        elif cur is not None:
            cur.append(ln)
        elif ln.strip():
            return {"ok": False, "error": _PATCH_FORM}
    if not hunks:
        return {"ok": False, "error": _PATCH_FORM}
    for n, h in enumerate(hunks, 1):
        while h and h[-1] == "":
            h.pop()
        old, new = [], []
        for ln in h:
            if ln == "":
                tag, body = " ", ""
            elif ln[0] in " -+":
                tag, body = ln[0], ln[1:]
            else:
                return {"ok": False, "error": f"hunk {n}: every line starts with ' ', '-' or '+'; got {ln[:40]!r}"}
            if tag != "+":
                old.append(body)
            if tag != "-":
                new.append(body)
        if not old:
            at = len(lines) - 1 if lines and lines[-1] == "" else len(lines)
            lines[at:at] = new
            continue
        found = [i for i in range(len(lines) - len(old) + 1) if lines[i:i + len(old)] == old]
        if not found:
            return {"ok": False, "error": (
                f"hunk {n}: the lines to replace were not found in {path}. Read the file and copy "
                "the context and '-' lines verbatim, including indentation.")}
        if len(found) > 1:
            return {"ok": False, "error": (
                f"hunk {n}: the lines to replace appear {len(found)} times in {path}. Add context "
                "lines around the change to make it unique.")}
        lines[found[0]:found[0] + len(old)] = new
    text = nl.join(lines)
    if crnl in raw:
        text = text.replace(nl, crnl)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(text.encode("utf-8"))
    return {"ok": True, "path": str(p), "hunks": len(hunks), "bytes": len(text)}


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
