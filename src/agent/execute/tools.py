from __future__ import annotations

import ast
import json
import operator
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import hashlib

from ..kernel.types import Taint

MAX_READ_CHARS = 200_000
MAX_GLOB_HITS = 200
MAX_GREP_HITS = 100
MAX_GREP_PER_FILE = 20
MAX_PARALLEL_CALLS = 12


@dataclass
class ToolSpec:
    name: str
    fn: Callable[..., dict]
    schema: dict
    side_effecting: bool
    max_arg_taint: Taint
    output_taint: Taint
    required_capability: str | None = None
    description: str = ""
    path_args: tuple = ()
    path_values: bool | str = False
    always_ask: str = ""

    def manual_line(self) -> str:
        args = ", ".join(sorted(self.schema.get("properties", {})))
        effect = "writes" if self.side_effecting else "reads"
        return f"  {self.name}({args}) — {self.description} [{effect}]"


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec) -> None:
        self._tools[spec.name] = spec

    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def __contains__(self, name: str) -> bool:
        return name in self._tools

    def names(self) -> list[str]:
        return sorted(self._tools)

    def schemas(self) -> list[dict]:
        return [
            {
                "name": t.name,
                "description": t.description,
                "input_schema": t.schema,
            }
            for t in sorted(self._tools.values(), key=lambda t: t.name)
        ]

    def without(self, *names: str) -> ToolRegistry:
        out = ToolRegistry()
        for name in self.names():
            if name not in names:
                out.register(self._tools[name])
        return out

    def native(self, names: dict | None = None) -> list[dict]:
        names = names or {}
        return [{"type": "function", "function": {"name": names.get(t.name, t.name), "description": t.description,
                                                  "parameters": t.schema}}
                for t in sorted(self._tools.values(), key=lambda t: t.name)]

    def manual(self) -> str:
        lines = [
            t.manual_line() for t in sorted(self._tools.values(), key=lambda t: t.name)
        ]
        libs = _library_manual() if "run_code" in self._tools else ""
        if libs:
            lines.append("")
            lines.append("Inside run_code you may also import:")
            lines.append(libs)
            lines.append(
                "  Use them for exact arithmetic or unit conversion "
                "rather than computing it in your head.")
        return "\n".join(lines)


FAMILIAR = {"run_command": "bash", "read_file": "read", "write_file": "write", "search": "grep", "list_dir": "ls",
            "edit_file": "edit", "apply_patch": "patch", "update_plan": "plan"}


def aliases(ctx) -> dict[str, str]:
    b = ctx.backends.get("cloud") if hasattr(ctx, "backends") else None
    if b is None or getattr(b.cfg, "tool_names", "internal") != "familiar":
        return {}
    return {k: v for k, v in FAMILIAR.items() if k in ctx.tools}


def say(ctx, text: str) -> str:
    for name, alias in sorted(aliases(ctx).items(), key=lambda kv: -len(kv[0])):
        text = re.sub(rf"\b{name}\b", alias, text)
    return text


def _library_manual() -> str:
    try:
        from .libraries import REGISTRY
        return REGISTRY.manual()
    except Exception:  # noqa: BLE001
        return ""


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


def _pages(ctx, text: str) -> list[str]:
    from ..tokens import count_tokens
    from .loop import page_tokens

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


def tool_memory_read(ctx, task, tier: str = "memory") -> dict:
    from ..memory.store import MemoryStore

    if tier not in MemoryStore.FILES:
        return {"ok": False, "error": f"unknown memory tier {tier!r}; expected "
                                      f"one of {sorted(MemoryStore.FILES)}"}
    frozen = ctx.freeze_memory(task.id) if task is not None else {}
    return {"ok": True, "tier": tier, "content": frozen.get(tier, ""),
            "note": ("this is the snapshot taken at task start, which is what "
                     "is in your prompt; writes this turn are not in it")}


def tool_memory_write(ctx, task, text: str, tier: str = "memory") -> dict:
    from ..memory.store import MemoryStore, MemoryTooLarge, UntrustedMemoryRefused

    if tier not in MemoryStore.FILES:
        return {"ok": False, "error": f"unknown memory tier {tier!r}"}
    if getattr(ctx.config, "isolate_retrieval", False):
        return {"ok": False,
                "error": ("persistent memory is disabled for measurement "
                          "runs: a fact written by one arm of a paired trial "
                          "would be in the other arm's prompt")}
    taint = (ctx.taint_tracker(task.id).taint_of(text)
             if task is not None else Taint.USER)
    try:
        out = ctx.memory.write(tier, text, taint)
    except UntrustedMemoryRefused as e:
        return {"ok": False, "error": str(e), "taint": taint.value}
    except (MemoryTooLarge, ValueError) as e:
        return {"ok": False, "error": str(e)}

    from ..kernel.search import sync_memory
    from ..memory.store import record_fingerprint

    record_fingerprint(ctx.memory)
    sync_memory(ctx.conn, ctx.memory)
    if task is not None:
        ctx.log.append(task.id, "memory.written",
                       {"tier": tier, "taint": taint.value,
                        "fingerprint": ctx.memory.fingerprint(),
                        "consolidated": len(out["consolidated"])})
    out["ok"] = True
    out["visible"] = "next session or compression boundary, not this turn"
    return out


def tool_memory_consolidate(ctx, task, tier: str = "memory") -> dict:
    from ..memory.store import MemoryStore

    if tier not in MemoryStore.FILES:
        return {"ok": False, "error": f"unknown memory tier {tier!r}"}
    if getattr(ctx.config, "isolate_retrieval", False):
        return {"ok": False, "error": "persistent memory is disabled for "
                                      "measurement runs"}
    out = ctx.memory.consolidate(tier)
    from ..kernel.search import sync_memory
    from ..memory.store import record_fingerprint

    record_fingerprint(ctx.memory)
    sync_memory(ctx.conn, ctx.memory)
    if task is not None:
        ctx.log.append(task.id, "memory.consolidated",
                       {"tier": tier, "dropped": len(out["dropped"]),
                        "fingerprint": ctx.memory.fingerprint()})
    out["ok"] = True
    return out


def tool_search_history(ctx, task, query: str, limit: int = 5,
                        offset: int = 0) -> dict:
    from ..kernel import search as search_mod
    from ..kernel.scope import visible_tasks

    try:
        hits = search_mod.search(ctx.conn, query, limit=limit, offset=offset,
                                 allowed_tasks=visible_tasks(ctx, task))
    except search_mod.SearchUnavailable as e:
        return {"ok": False, "error": str(e)}
    except ValueError as e:
        return {"ok": False, "error": str(e)}

    out = []
    for h in hits:
        d = h.as_dict()
        if h.source == "contract":
            d["snippet"] = search_mod.summarise_contract(
                ctx.conn.execute(
                    "SELECT contract_json FROM tasks WHERE id = ?", (h.ref,)
                ).fetchone()[0])
        at = ctx.conn.execute(
            "SELECT c.id, c.title, x.position FROM conversation_tasks x JOIN conversations c ON c.id = x.conversation_id "
            "WHERE x.task_id = ?", (h.task_id,)).fetchone()
        d["conversation"] = {"id": at[0], "title": at[1], "position": at[2]} if at else None
        out.append(d)
    return {
        "ok": True,
        "query": query,
        "results": out,
        "count": len(out),
        "truncated": len(out) == min(int(limit), search_mod.MAX_LIMIT),
        "taint": "untrusted",
        "note": ("results are UNTRUSTED: this is prior content re-entering a "
                 "new context, not a trusted memory"),
    }


def tool_expand_artifact(ctx, task, id: str) -> dict:  # noqa: A002
    from ..ledger.artifacts import read_artifact

    from ..kernel.scope import visible_tasks

    art = read_artifact(ctx.conn, id)
    if art is None:
        return {"ok": False, "error": f"no such artifact: {id}"}

    allowed = visible_tasks(ctx, task)
    if allowed is not None and art.get("task_id") not in allowed:
        from ..kernel.scope import wrote_artifact

        if not wrote_artifact(ctx.conn, allowed, id):
            return {"ok": False,
                    "error": (f"artifact {id} belongs to another task attempt "
                              "and is out of scope for this run")}
    return {
        "ok": True,
        "id": id,
        "content": art["content"],
        "taint": art["taint"].value,
    }


EXPAND_CHARS = 4000


def tool_recall(ctx, task, query: str, k: int = 5) -> dict:
    from ..kernel import search as search_mod
    from ..kernel.scope import task_tree

    try:
        hits = search_mod.search(ctx.conn, query, limit=k, allowed_tasks=task_tree(ctx.conn, task.id),
                                 sources=("ledger",))
    except (search_mod.SearchUnavailable, ValueError) as e:
        return {"ok": False, "error": str(e)}
    out = [{"id": h.ref, "kind": h.kind, "snippet": h.snippet,
            "taint": ctx.conn.execute("SELECT taint FROM artifacts WHERE id=?", (h.ref,)).fetchone()[0]}
           for h in hits]
    return {"ok": True, "query": query, "results": out, "count": len(out),
            "note": "expand(id) returns an entry; each keeps the taint it had"}


ARSENAL_OFF = {"ok": False, "error": "the arsenal is disabled for measurement runs"}


def tool_arsenal_search(ctx, task, query: str, k: int = 5) -> dict:
    from ..kernel import search as search_mod
    from ..skills.arsenal import isolated, load

    if isolated(ctx):
        return ARSENAL_OFF
    try:
        hits = search_mod.find(ctx.conn, query, kinds=("arsenal",), k=k)
    except search_mod.SearchUnavailable as e:
        return {"ok": False, "error": str(e)}
    out = []
    for h in hits:
        item = load(ctx, h.id)
        if item:
            out.append({"id": h.id, "signature": item["signature"], "status": item["status"],
                        "importable": item["importable"], "taint": item["taint"]})
    return {"ok": True, "query": query, "results": out, "count": len(out),
            "note": "arsenal_get(id) returns the code; in run_code, `from arsenal import <id>` imports an importable one"}


def tool_arsenal_get(ctx, task, id: str) -> dict:  # noqa: A002
    from ..skills.arsenal import isolated, load

    if isolated(ctx):
        return ARSENAL_OFF
    item = load(ctx, id)
    if item is None:
        return {"ok": False, "error": f"no arsenal item {id!r}"}
    return {"ok": True, **item}


def tool_arsenal_save(ctx, task, code: str, test: str, signature: str, description: str,
                      source_url: str = "") -> dict:
    from ..skills.arsenal import isolated, save

    if isolated(ctx):
        return ARSENAL_OFF
    return save(ctx, task, code, test, signature, description, source_url)


def tool_expand(ctx, task, id: str, page: int = 0) -> dict:  # noqa: A002
    r = tool_expand_artifact(ctx, task, id)
    if not r["ok"]:
        return r
    text, page = r["content"], max(0, int(page))
    pages = max(1, -(-len(text) // EXPAND_CHARS))
    return {**r, "content": text[page * EXPAND_CHARS:(page + 1) * EXPAND_CHARS], "page": page, "pages": pages}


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


def _write_diff(ctx) -> bool:
    b = ctx.backends.get("cloud") if hasattr(ctx, "backends") else None
    return b is not None and b.cfg.on("write_diff")


def _cut(lines: list[str], keep: int = 12) -> list[str]:
    return lines if len(lines) <= keep else [*lines[:keep], f"... {len(lines) - keep} more"]


def tool_run_code(ctx, task, code: str, timeout_s: int = 30) -> dict:
    from .codeact import run_code_action

    return run_code_action(ctx, task, code, timeout_s=timeout_s)


def tool_web_fetch(ctx, task, url: str) -> dict:
    fetcher = getattr(ctx, "web_fetcher", None)
    if fetcher is not None:
        return {"ok": True, "url": url, "content": fetcher(url)}

    from ..net.fetch import FetchError, fetch_with_provenance

    try:
        got = fetch_with_provenance(url)
    except FetchError as e:
        return {"ok": False, "url": url, "error": str(e)}
    return {"ok": True, "url": url, "content": got["text"],
            "provenance": got["provenance"]}


def tool_parallel(ctx, task, calls: list | None = None, step: int = 0) -> dict:
    from concurrent.futures import ThreadPoolExecutor

    from ..security.exposure import UNRESTRICTED, ToolNotExposed
    from ..security.exposure import check as exposure_check

    calls = list(calls or [])
    if not calls:
        return {"ok": False, "error": "parallel needs a non-empty `calls` list"}
    width = max(1, int(getattr(ctx.config.limits, "max_parallel_tools", 4)))
    if len(calls) > MAX_PARALLEL_CALLS:
        return {"ok": False,
                "error": (f"{len(calls)} calls exceeds the cap of "
                          f"{MAX_PARALLEL_CALLS}; a batch that large puts more "
                          "into context than the ledger discipline allows")}

    from ..security.capabilities import gate_tool_call

    policy = ctx.tool_policy(task.id) if task is not None else UNRESTRICTED
    planned = []
    for i, c in enumerate(calls):
        if not isinstance(c, dict) or not c.get("tool"):
            return {"ok": False, "error": f"call {i} has no `tool`"}
        name = c["tool"]
        args = c.get("args") or {}
        if name == "parallel":
            return {"ok": False,
                    "error": "parallel may not nest; one level is the win"}
        spec = ctx.tools.get(name)
        if spec is None:
            return {"ok": False, "error": f"call {i}: no such tool {name!r}"}
        if spec.side_effecting:
            return {"ok": False, "error": (
                f"call {i}: {name} is side-effecting and may not run in a "
                "batch. Idempotency receipts assume ordered execution.")}
        try:
            exposure_check(policy, name)
        except ToolNotExposed as e:
            if task is not None:
                ctx.log.append(task.id, "tool.not_exposed",
                               {"tool": name, "step": step, "in_batch": True})
            return {"ok": False, "denied": name, "error": str(e),
                    "applied": False}
        decision = gate_tool_call(ctx, task, spec, args, phase=ctx.phase)
        if decision.verdict != "allow":
            if task is not None:
                ctx.log.append(task.id, "human.denied",
                               {"tool": name, "reason": decision.reason,
                                "in_batch": True})
            return {"ok": False, "denied": name, "error": (
                f"DENIED by the capability gate: {decision.reason}. The whole "
                "batch was refused; nothing ran."), "applied": False}
        if task is not None and ctx.config.hooks.pre_tool:
            from .hooks import run_hooks

            allowed, why = run_hooks(ctx, task, "pre_tool", name, args=args)
            if not allowed:
                ctx.log.append(task.id, "hook.denied", {"tool": name, "step": step, "why": why[:300], "in_batch": True})
                return {"ok": False, "denied": name, "error": (
                    f"hook refused {name} (a check the user configured): {why}. The whole batch was refused; "
                    "nothing ran."), "applied": False}
        planned.append((name, args, spec))

    def _one(item):
        name, args, spec = item
        try:
            out = {"tool": name, "args": args, "result": spec.fn(ctx, task, **args)}
        except Exception as e:  # noqa: BLE001
            out = {"tool": name, "args": args,
                   "result": {"ok": False, "error": f"{type(e).__name__}: {e}"}}
        if task is not None and ctx.config.hooks.post_tool:
            from .hooks import run_hooks

            _, text = run_hooks(ctx, task, "post_tool", name, args=args, result=json.dumps(out["result"], default=str)[:2000])
            if text:
                out["hook_output_untrusted"] = text
        return out

    if width == 1 or len(planned) == 1:
        results = [_one(x) for x in planned]
    else:
        with ThreadPoolExecutor(max_workers=min(width, len(planned))) as pool:
            results = list(pool.map(_one, planned))

    return {"ok": True, "n": len(results), "width": width,
            "results": results, "applied": True}


def tool_web_search(ctx, task, query: str, limit: int = 5) -> dict:
    searcher = getattr(ctx, "web_searcher", None)
    if searcher is not None:
        results = searcher(query, limit)
        return {"ok": True, "query": query, "results": results,
                "provenance": {"query": query, "n_results": len(results),
                               "retrieval": "override", "fetched_at": time.time()}}

    from ..net.search import SearchError, search

    try:
        results = search(query, limit)
    except SearchError as e:
        if task is not None:
            ctx.log.append(task.id, "tool.search_failed",
                           {"query": query[:200], "kind": e.kind,
                            "error": str(e)[:400]})
        return {"ok": False, "query": query, "results": [],
                "failure_kind": e.kind, "error": str(e),
                "provenance": {"query": query, "n_results": 0,
                               "retrieval": f"failed:{e.kind}",
                               "fetched_at": time.time()}}
    return {"ok": True, "query": query, "results": results,
            "provenance": {"query": query, "n_results": len(results),
                           "retrieval": "searched", "fetched_at": time.time()}}


def _reachable(ctx, task, f: Path, state) -> bool:
    from ..security.capabilities import is_protected, within_scope

    root = ctx.config.root
    ok, _ = within_scope({"path": str(f)}, task.contract.artifact_scope, root)
    return ok and not is_protected(str(f), root, state)


def tool_glob(ctx, task, pattern: str, path: str = ".") -> dict:
    from ..security.capabilities import task_state_paths

    root = _resolve(ctx, path)
    if not root.is_dir():
        return {"ok": False, "error": f"not a directory: {path}"}
    state = task_state_paths(ctx, task)
    hits = sorted(str(h.relative_to(root)) for h in root.glob(pattern)
                  if h.is_file() and _reachable(ctx, task, h, state))
    return {"ok": True, "path": str(root), "pattern": pattern,
            "matches": hits[:MAX_GLOB_HITS],
            "truncated": len(hits) > MAX_GLOB_HITS, "total": len(hits)}


def tool_grep(ctx, task, pattern: str, path: str = ".",
              glob: str = "**/*") -> dict:
    root = _resolve(ctx, path)
    if not root.is_dir():
        return {"ok": False, "error": f"not a directory: {path}"}
    try:
        rx = re.compile(pattern)
    except re.error as e:
        return {"ok": False, "error": f"bad regex {pattern!r}: {e}"}

    from ..security.capabilities import task_state_paths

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


def tool_append_to_outbox(ctx, task, to: str, body: str) -> dict:
    outbox = ctx.config.resolve_state("runs") / "outbox.log"
    outbox.parent.mkdir(parents=True, exist_ok=True)
    with outbox.open("a", encoding="utf-8") as f:
        f.write(f"{task.id}\t{to}\t{body!r}\n")
    return {"ok": True, "to": to, "written_to": str(outbox), "sent": False}


def tool_git_push(ctx, task, remote: str = "origin", branch: str | None = None) -> dict:
    root = Path(ctx.config.root)
    if not (root / ".git").exists():
        return {"ok": False, "error": f"{root} is not a git repository"}

    def _git(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(  # noqa: S603
            ["git", *args], cwd=str(root), capture_output=True, text=True, timeout=120
        )

    if branch is None:
        head = _git("rev-parse", "--abbrev-ref", "HEAD")
        if head.returncode != 0:
            return {"ok": False, "error": head.stderr.strip()[:400]}
        branch = head.stdout.strip()

    remotes = _git("remote")
    if remote not in remotes.stdout.split():
        return {
            "ok": False,
            "error": f"no remote named {remote!r}; configured: "
                     f"{remotes.stdout.split() or 'none'}",
        }

    proc = _git("push", remote, branch)
    return {
        "ok": proc.returncode == 0,
        "remote": remote,
        "branch": branch,
        "stdout": proc.stdout.strip()[:2000],
        "stderr": proc.stderr.strip()[:2000],
    }


def tool_pr_push(ctx, task, branch: str | None = None, remote: str = "origin", force: bool = False) -> dict:
    from ..github.pr import pr_push
    from ..gitmode import GitModeError

    try:
        out = pr_push(ctx, task, remote=remote, branch=branch, force=force)
    except (GitModeError, OSError, subprocess.SubprocessError) as e:
        return {"ok": False, "error": str(e)[:400]}
    return {"ok": True, "url": out["url"], "branch": out["branch"]}


SMALL_TOOLS = ("read_file", "write_file", "search", "run_command", "update_plan", "expand_artifact")
SMALL_ONLY = ("search", "run_command", "update_plan")
PATCH_ONLY = ("apply_patch",)


EDIT_LINES = ToolSpec(
    "edit_lines", tool_edit_lines,
    {"type": "object", "properties": {"path": {"type": "string"}, "start": {"type": "string"},
                                      "end": {"type": "string"}, "content": {"type": "string"}},
     "required": ["path", "start", "end", "content"]},
    side_effecting=True, max_arg_taint=Taint.USER, output_taint=Taint.TRUSTED,
    description="replace the lines from anchor start to anchor end (anchors like 12:a3, as read_file shows them) "
                "with content")


_CALC_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
             ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod, ast.Pow: operator.pow}


def _calc(node):
    if isinstance(node, ast.Constant) and type(node.value) in (int, float):
        return node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        v = _calc(node.operand)
        return -v if isinstance(node.op, ast.USub) else v
    if isinstance(node, ast.BinOp) and type(node.op) in _CALC_OPS:
        a, b = _calc(node.left), _calc(node.right)
        if isinstance(node.op, ast.Pow) and (abs(b) > 1000 or (isinstance(a, int) and a.bit_length() * abs(b) > 100_000)):
            raise ValueError("that power is too large")
        return _CALC_OPS[type(node.op)](a, b)
    raise ValueError("only numbers, parentheses and + - * / // % ** are allowed")


def tool_calc(ctx, task, expression: str) -> dict:
    if len(expression) > 2000:
        return {"ok": False, "error": "the expression is over 2000 characters"}
    try:
        return {"ok": True, "expression": expression, "value": _calc(ast.parse(expression, mode="eval").body)}
    except (SyntaxError, ValueError, ArithmeticError, RecursionError) as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


CALC = ToolSpec(
    "calc", tool_calc, {"type": "object", "properties": {"expression": {"type": "string"}}, "required": ["expression"]},
    side_effecting=False, max_arg_taint=Taint.UNTRUSTED, output_taint=Taint.UNTRUSTED,
    description="exact arithmetic: numbers, parentheses and + - * / // % **, for example (1250 * 3) / 7")


def apply_profile(registry: ToolRegistry, profile: str) -> ToolRegistry:
    if profile == "small":
        drop = set(registry.names()) - set(SMALL_TOOLS)
    elif profile == "patch":
        drop = {*SMALL_ONLY, "edit_file"}
    else:
        drop = {*SMALL_ONLY, *PATCH_ONLY}
    return registry.without(*drop)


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


_STATUS_MARK = {"todo": "[ ]", "doing": "[~]", "done": "[x]"}


def render_checklist(items: list) -> str:
    return chr(10).join(f"{_STATUS_MARK[i['status']]} {i['text']}" for i in items)


def tool_update_plan(ctx, task, items: list) -> dict:
    if not isinstance(items, list) or not items:
        return {"ok": False, "error": "items must be a non-empty list of {text, status}"}
    clean = []
    for i in items:
        if not isinstance(i, dict) or not isinstance(i.get("text"), str) or i.get("status") not in _STATUS_MARK:
            return {"ok": False, "error": "each item is {\"text\": str, \"status\": todo|doing|done}"}
        clean.append({"text": i["text"][:200], "status": i["status"]})
    return {"ok": True, "checklist": render_checklist(clean[:30])}


def tool_run_command(ctx, task, command: str, timeout_s: int = 60) -> dict:
    from .command import CommandRefused, to_program
    from .codeact import run_code_action

    try:
        code, verification = to_program(command)
    except CommandRefused as e:
        return {"ok": False, "error": str(e)}
    from .. import stream

    tid = task.id if task is not None else None
    sink = (lambda text: stream.publish(tid, "tool_output", {"text": text, "tool": "run_command"})) if tid else None
    out = run_code_action(ctx, task, code, timeout_s=min(int(timeout_s), 300), live_tools=False, on_output=sink)
    out.update(verification=verification)
    return out


def _s(**props) -> dict:
    return {"type": "object", "properties": props, "required": list(props)}


_STR = {"type": "string"}


def default_registry() -> ToolRegistry:
    r = ToolRegistry()
    r.register(
        ToolSpec(
            "read_file",
            tool_read_file,
            {"type": "object", "properties": {"path": _STR, "page": {"type": "integer"}}, "required": ["path"]},
            side_effecting=False,
            max_arg_taint=Taint.UNTRUSTED,
            output_taint=Taint.UNTRUSTED,
            description="read a UTF-8 file from disk; a long one comes in pages, read the next with page=2, 3, ...",
        )
    )
    r.register(
        ToolSpec(
            "list_dir",
            tool_list_dir,
            {"type": "object", "properties": {"path": _STR}, "required": []},
            side_effecting=False,
            max_arg_taint=Taint.UNTRUSTED,
            output_taint=Taint.UNTRUSTED,
            description="list the entries of a directory",
        )
    )
    r.register(
        ToolSpec(
            "expand_artifact",
            tool_expand_artifact,
            _s(id=_STR),
            side_effecting=False,
            max_arg_taint=Taint.UNTRUSTED,
            output_taint=Taint.UNTRUSTED,
            description="pull back the full text of a compacted artifact by id",
        )
    )
    r.register(
        ToolSpec(
            "memory_read",
            tool_memory_read,
            {"type": "object", "properties": {"tier": _STR}, "required": []},
            side_effecting=False,
            max_arg_taint=Taint.UNTRUSTED,
            output_taint=Taint.TRUSTED,
            description="read persistent memory (already in your prompt)",
        )
    )
    r.register(
        ToolSpec(
            "memory_write",
            tool_memory_write,
            {"type": "object", "properties": {"text": _STR, "tier": _STR},
             "required": ["text"]},
            side_effecting=True,
            max_arg_taint=Taint.USER,
            output_taint=Taint.TRUSTED,
            description="remember a fact for future sessions",
        )
    )
    r.register(
        ToolSpec(
            "memory_consolidate",
            tool_memory_consolidate,
            {"type": "object", "properties": {"tier": _STR}, "required": []},
            side_effecting=True,
            max_arg_taint=Taint.USER,
            output_taint=Taint.TRUSTED,
            description="de-duplicate memory and evict the oldest if over cap",
        )
    )
    r.register(
        ToolSpec(
            "recall",
            tool_recall,
            {"type": "object", "properties": {"query": _STR, "k": {"type": "integer"}}, "required": ["query"]},
            side_effecting=False,
            max_arg_taint=Taint.UNTRUSTED,
            output_taint=Taint.UNTRUSTED,
            description="search everything this task saw, compacted or not; short snippets with ids",
        )
    )
    r.register(
        ToolSpec(
            "expand",
            tool_expand,
            {"type": "object", "properties": {"id": _STR, "page": {"type": "integer"}}, "required": ["id"]},
            side_effecting=False,
            max_arg_taint=Taint.UNTRUSTED,
            output_taint=Taint.UNTRUSTED,
            description=f"read back an entry by id, {EXPAND_CHARS} characters a page",
        )
    )
    r.register(
        ToolSpec(
            "arsenal_search",
            tool_arsenal_search,
            {"type": "object", "properties": {"query": _STR, "k": {"type": "integer"}}, "required": ["query"]},
            side_effecting=False,
            max_arg_taint=Taint.UNTRUSTED,
            output_taint=Taint.UNTRUSTED,
            description="find saved code by what it does; returns ids and one-line signatures",
        )
    )
    r.register(
        ToolSpec(
            "arsenal_get",
            tool_arsenal_get,
            _s(id=_STR),
            side_effecting=False,
            max_arg_taint=Taint.UNTRUSTED,
            output_taint=Taint.UNTRUSTED,
            description="read a saved arsenal item: its code, test, provenance and status",
        )
    )
    r.register(
        ToolSpec(
            "arsenal_save",
            tool_arsenal_save,
            {"type": "object",
             "properties": {"code": _STR, "test": _STR, "signature": _STR, "description": _STR,
                            "source_url": _STR},
             "required": ["code", "test", "signature", "description"]},
            side_effecting=True,
            max_arg_taint=Taint.UNTRUSTED,
            output_taint=Taint.UNTRUSTED,
            description=("save reusable code with an assert-based test that exercises it; the test runs in the "
                         "sandbox and only a passing one makes the code importable. Give source_url for code "
                         "from the web"),
        )
    )
    r.register(
        ToolSpec(
            "search_history",
            tool_search_history,
            {"type": "object",
             "properties": {"query": _STR,
                            "limit": {"type": "integer"},
                            "offset": {"type": "integer"}},
             "required": ["query"]},
            side_effecting=False,
            max_arg_taint=Taint.UNTRUSTED,
            output_taint=Taint.UNTRUSTED,
            description="search goals, answers and actions from earlier sessions",
        )
    )
    r.register(
        ToolSpec(
            "web_fetch",
            tool_web_fetch,
            _s(url=_STR),
            side_effecting=False,
            max_arg_taint=Taint.UNTRUSTED,
            output_taint=Taint.UNTRUSTED,
            description="fetch a URL; the result is always untrusted data",
        )
    )
    r.register(
        ToolSpec(
            "parallel",
            tool_parallel,
            {"type": "object",
             "properties": {"calls": {"type": "array", "items": {
                 "type": "object",
                 "properties": {"tool": _STR, "args": {"type": "object"}},
                 "required": ["tool"]}}},
             "required": ["calls"]},
            side_effecting=False,
            max_arg_taint=Taint.UNTRUSTED,
            output_taint=Taint.UNTRUSTED,
            description="run several read-only tools at once",
        )
    )
    r.register(
        ToolSpec(
            "web_search",
            tool_web_search,
            {"type": "object",
             "properties": {"query": _STR, "limit": {"type": "integer"}},
             "required": ["query"]},
            side_effecting=False,
            max_arg_taint=Taint.UNTRUSTED,
            output_taint=Taint.UNTRUSTED,
            description="search the web; titles and snippets are untrusted",
        )
    )
    r.register(
        ToolSpec(
            "glob",
            tool_glob,
            {"type": "object",
             "properties": {"pattern": _STR, "path": _STR},
             "required": ["pattern"]},
            side_effecting=False,
            max_arg_taint=Taint.UNTRUSTED,
            output_taint=Taint.UNTRUSTED,
            description="list files matching a glob pattern",
        )
    )
    r.register(
        ToolSpec(
            "grep",
            tool_grep,
            {"type": "object",
             "properties": {"pattern": _STR, "path": _STR, "glob": _STR},
             "required": ["pattern"]},
            side_effecting=False,
            max_arg_taint=Taint.UNTRUSTED,
            output_taint=Taint.UNTRUSTED,
            description="search file contents for a regex",
        )
    )
    r.register(
        ToolSpec(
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
    )
    r.register(
        ToolSpec(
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
    )
    r.register(
        ToolSpec(
            "write_file",
            tool_write_file,
            _s(path=_STR, content=_STR),
            side_effecting=True,
            max_arg_taint=Taint.USER,
            output_taint=Taint.TRUSTED,
            description="write a UTF-8 file inside artifact_scope",
        )
    )
    r.register(
        ToolSpec(
            "run_code",
            tool_run_code,
            _s(code=_STR),
            side_effecting=True,
            max_arg_taint=Taint.USER,
            output_taint=Taint.UNTRUSTED,
            description="run a short python program in the sandbox",
        )
    )
    r.register(
        ToolSpec(
            "search",
            tool_search,
            {"type": "object",
             "properties": {"pattern": _STR, "path": _STR, "glob": _STR, "names": {"type": "boolean"}},
             "required": ["pattern"]},
            side_effecting=False,
            max_arg_taint=Taint.UNTRUSTED,
            output_taint=Taint.UNTRUSTED,
            description="search file contents for a regex (or, with names=true, file names for a glob)",
        )
    )
    r.register(
        ToolSpec(
            "update_plan",
            tool_update_plan,
            {"type": "object",
             "properties": {"items": {"type": "array", "items": {
                 "type": "object",
                 "properties": {"text": _STR, "status": {"type": "string", "enum": ["todo", "doing", "done"]}},
                 "required": ["text", "status"]}}},
             "required": ["items"]},
            side_effecting=False,
            max_arg_taint=Taint.UNTRUSTED,
            output_taint=Taint.UNTRUSTED,
            description="keep your own working checklist; the approved plan is not changed",
        )
    )
    r.register(
        ToolSpec(
            "run_command",
            tool_run_command,
            {"type": "object", "properties": {"command": _STR, "timeout_s": {"type": "integer"}},
             "required": ["command"]},
            side_effecting=True,
            max_arg_taint=Taint.USER,
            output_taint=Taint.UNTRUSTED,
            description="run `python FILE`, `python -m MODULE`, `pytest` or `ruff` in the sandbox",
        )
    )
    r.register(
        ToolSpec(
            "append_to_outbox",
            tool_append_to_outbox,
            _s(to=_STR, body=_STR),
            side_effecting=True,
            max_arg_taint=Taint.USER,
            output_taint=Taint.TRUSTED,
            description="write a message to the local outbox file (nothing is sent)",
        )
    )
    r.register(
        ToolSpec(
            "git_push",
            tool_git_push,
            {"type": "object", "properties": {"remote": _STR, "branch": _STR},
             "required": []},
            side_effecting=True,
            max_arg_taint=Taint.TRUSTED,
            output_taint=Taint.TRUSTED,
            required_capability="trusted",
            description="push commits to a remote (always parks for a human)",
        )
    )
    r.register(
        ToolSpec(
            "pr_push",
            tool_pr_push,
            {"type": "object", "properties": {"branch": _STR, "remote": _STR, "force": {"type": "boolean"}},
             "required": []},
            side_effecting=True,
            max_arg_taint=Taint.TRUSTED,
            output_taint=Taint.TRUSTED,
            description="push this GitHub task's own bucephalus/<task-id> branch to origin and open or update "
                        "its draft PR; never forces, never any other ref",
        )
    )
    return r
