from __future__ import annotations

import functools
import importlib.machinery
import inspect
import os
import re
import stat
import time
from pathlib import Path

from ..kernel.types import GateDecision, Taint, join_taint
from .origin import GITHUB, is_channel, is_unattended
from .taint import MAX_PATHS, TaintTracker, path_tokens

PROTECTED_DIRS = ("anchor", "skills_store")
PROTECTED_FILES = ("config.yaml", "policy.md", ".env")

DB_FILES = ("", "-wal", "-shm", "-journal")

PROJECT_STATE = (
    "anchor", "skills_store",
    "grading", "bench",
    "runs", "docs/evidence",
    ".bucephalus_token", ".env", "policy.md",
    "cal.json", ".token_calibration.json", ".measurement.lock",
    "checkouts", "shadow", "tasklocks", "AGENTS.md", ".git",
)


@functools.lru_cache(maxsize=32)
def _sibling_state(root: str, stamps: tuple) -> tuple[str, ...]:
    import yaml

    out: list[str] = []
    for name, _ in stamps:
        path = Path(root) / name
        out.append(str(path))
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except Exception:  # noqa: BLE001
            continue
        for key in ("db_path", "anchor_path", "skills_path"):
            v = raw.get(key) if isinstance(raw, dict) else None
            if not v:
                continue
            q = Path(v) if Path(v).is_absolute() else Path(root) / v
            out += ([str(q) + s for s in DB_FILES] if key == "db_path"
                    else [str(q)])
    return tuple(out)


@functools.lru_cache(maxsize=32)
def _repo_dirs(root: str) -> tuple[Path, ...]:
    from ..gitmode import GitModeError, git_dirs, toplevel

    try:
        top = toplevel(root)
        return tuple(git_dirs(top)) if top is not None else ()
    except (GitModeError, OSError):
        return ()


def state_paths(ctx) -> tuple[Path, ...]:
    cfg = ctx.config
    root = Path(os.path.abspath(cfg.root))
    db = str(cfg.resolve_state(cfg.db_path))
    out = [Path(db + s) for s in DB_FILES]
    out += [cfg.resolve_state(cfg.anchor_path), cfg.resolve(cfg.skills_path)]
    if cfg.state_dir:
        out.append(Path(cfg.state_dir))
    out += [root / rel for rel in PROJECT_STATE]
    out += list((root / ".bucephalus-worktrees").glob("*/.git"))
    if getattr(cfg, "git_mode", False):
        out += _repo_dirs(str(root))
    if cfg.source_path:
        out.append(Path(cfg.source_path))
    out += _argv_files(cfg, root)
    try:
        stamps = tuple(sorted((c.name, c.stat().st_mtime)
                              for c in root.glob("config*.yaml")))
    except OSError:
        stamps = ()
    out += [Path(p) for p in _sibling_state(str(root), stamps)]
    mem = getattr(getattr(ctx, "memory", None), "root", None)
    if mem is not None:
        out.append(Path(mem))
    from ..control.guard import TOKEN_FILE
    from ..keystore import path as keystore_path
    from ..paths import user_config_dir

    out.append(user_config_dir() / TOKEN_FILE)
    out.append(keystore_path())
    return tuple(Path(os.path.abspath(p)) for p in out)


def _argv_files(cfg, root: Path) -> list[Path]:
    hooks = cfg.hooks.pre_tool + cfg.hooks.post_tool + cfg.hooks.stop
    out = []
    for argv in [h.argv for h in hooks] + [s.argv for s in cfg.mcp_servers.values()]:
        for mod in _modules(argv):
            top = root / mod.split(".")[0]
            out += [top] + [top.parent / (top.name + s) for s in importlib.machinery.all_suffixes()]
        for a in argv:
            p = Path(os.path.abspath(a if Path(a).is_absolute() else root / a))
            if p.is_file():
                out.append(p)
                if (p.parent != root and p.parent not in root.parents
                        and not _holds_the_stdlib(p.parent)):
                    out.append(p.parent)
    return out


def _holds_the_stdlib(d: Path) -> bool:
    # A hook's argv[0] is often the interpreter itself. On Windows python.exe
    # sits directly above Lib\, so protecting "the directory beside it" fenced
    # off the standard library: sandboxed code could not import json.
    import sysconfig

    lib = Path(os.path.abspath(sysconfig.get_paths()["stdlib"]))
    return d == lib or d in lib.parents


def _modules(argv: list[str]) -> list[str]:
    out, skip = [], False
    for i, a in enumerate(argv[1:], 1):
        if skip:
            skip = False
            continue
        if not a.startswith("-") or a.startswith("--"):
            continue
        for j, ch in enumerate(a[1:], 2):
            if ch in "cWXm":
                rest = a[j:]
                if ch == "m" and (rest or i + 1 < len(argv)):
                    out.append(rest or argv[i + 1])
                skip = not rest
                break
    return out


def task_state_paths(ctx, task) -> tuple[Path, ...]:
    out = state_paths(ctx)
    contract = getattr(task, "contract", None)
    for grader in filter(None, (getattr(contract, "grader_dir", None), getattr(contract, "grader_copy", None))):
        out += (Path(os.path.abspath(ctx.config.resolve(grader))),)
    return out


def _names_a_stream(p: Path) -> bool:
    from ..platform import current

    return current.has_data_streams() and any(":" in part for part in p.parts[1:])


def within_scope(args: dict, artifact_scope: list[str], root: str = ".",
                 extra_keys: frozenset = frozenset(), by_value: bool = False) -> tuple[bool, str]:
    if not artifact_scope:
        for key, value in args.items():
            for v in _path_strings(key, value, extra_keys, by_value, root):
                if v is REFUSED_URI:
                    return False, f"{key}: a file: URI with a query, fragment, params or encoded separator is refused"
                return False, (f"{key}={v!r}: this task declared no "
                               "artifact_scope, so no path is permitted - "
                               "declare one (bucephalus new --scope work)")
        return True, ""
    roots = [Path(os.path.abspath(os.path.join(root, s))) for s in artifact_scope]
    real_roots = [_resolved(r) for r in roots]
    for key, value in args.items():
        for v in _path_strings(key, value, extra_keys, by_value, root):
            if v is REFUSED_URI:
                return False, f"{key}: a file: URI with a query, fragment, params or encoded separator is refused"
            p = Path(os.path.abspath(os.path.join(root, v)))
            if _names_a_stream(p):
                return False, f"{key}={v!r} names an alternate data stream"
            real = _resolved(p)
            if (not any(_is_within(p, r) for r in roots)
                    or not any(_is_within(real, r) for r in real_roots)):
                return False, f"{key}={v!r} resolves outside artifact_scope"
    return True, ""


_PATH_KEYS = frozenset({"path", "file", "filename", "dir", "directory", "dest",
                        "src", "target"})


_DRIVE = re.compile(r"^[A-Za-z]:[\\/]")


def _pathish_value(v: str) -> bool:
    return (os.path.isabs(v) or v.startswith(("/", chr(92), "~")) or bool(_DRIVE.match(v))
            or ".." in re.split(r"[\\/]", v))


REFUSED_URI = object()


def _file_uri_path(v: str):
    v = re.sub("[\t\r\n]", "", v).strip("".join(map(chr, range(33))))
    if not v.lower().startswith("file:"):
        return None
    from urllib.parse import urlparse
    from urllib.request import url2pathname

    u = urlparse(v)
    if u.query or u.fragment or u.params or re.search(r"%(2[ef5]|5c)", v, re.I):
        return REFUSED_URI
    return url2pathname((("//" + u.netloc) if u.netloc else "") + u.path)


_URL = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://")


def _file_like(v: str) -> bool:
    return bool(v) and len(v) <= 4096 and not any(c.isspace() for c in v) and not _URL.match(v)


def _names_something(v: str, root) -> bool:
    if root is None or not v or chr(0) in v or "\n" in v or "\r" in v or len(v) > 4096:
        return False
    try:
        q = Path(os.path.normpath(os.path.join(root, v)))
        return q.exists() or (any(sep in v for sep in "/" + chr(92)) and q.parent.is_dir() and q.parent != Path(root))
    except (OSError, ValueError):
        return False


def _path_strings(key: str, value, extra: frozenset = frozenset(), by_value=False, root=None):
    keyed = key in _PATH_KEYS or key in extra or by_value == "all"

    def walk(v, is_key=False):
        if isinstance(v, str):
            uri = _file_uri_path(v) if by_value else None
            if uri is not None:
                yield uri
            elif is_key and not re.search(r"[~./\\]|^[A-Za-z]:", v):
                return  # the name of a field, even if a folder has the same name
            elif keyed or (by_value and (_pathish_value(v) or _names_something(v, root)
                                         or (by_value == "write" and _file_like(v)))):
                yield v
        elif isinstance(v, (list, tuple)):
            for x in v:
                yield from walk(x)
        elif isinstance(v, dict):
            for k, x in v.items():
                yield from walk(str(k), is_key=True)
                yield from walk(x)

    yield from walk(value)


def _effective_args(tool, args: dict) -> dict:
    eff = dict(args)
    try:
        params = inspect.signature(tool.fn).parameters
    except (TypeError, ValueError):
        return eff
    for name, prm in params.items():
        if name in _PATH_KEYS and name not in eff and isinstance(prm.default, str):
            eff[name] = prm.default
    return eff


_GLOB_ARGS = {"glob": "pattern", "grep": "glob", "search": "glob"}


def _escapes(pattern: str) -> bool:
    return (".." in re.split(r"[\\/]", pattern) or os.path.isabs(pattern)
            or pattern.startswith(("/", "\\")))


def _is_within(p: Path, root: Path) -> bool:
    try:
        p.relative_to(root)
        return True
    except ValueError:
        return p == root


def is_protected(path_value: str, root: str = ".",
                 state: tuple[Path, ...] = ()) -> bool:
    p = Path(os.path.abspath(os.path.join(root, path_value)))
    if _names_a_stream(p) or _protected_at(p, state):
        return True
    real = _resolved(p)
    if real != p and _protected_at(real, _real_state(tuple(state), _bucket())):
        return True
    return _protected_elsewhere(str(p), tuple(state), _bucket())


@functools.lru_cache(maxsize=8192)
def _protected_elsewhere(p: str, state: tuple, _b: int) -> bool:
    from ..platform import current

    try:
        st = os.stat(p)
    except (OSError, ValueError):
        return False
    if not stat.S_ISREG(st.st_mode) or st.st_nlink < 2:
        return False
    names = current.link_names(p)
    if names is None:
        return True
    real_state = _real_state(state, _b)
    return any(_protected_at(Path(n), state) or _protected_at(Path(n), real_state)
               for n in names)


def _bucket() -> int:
    return int(time.monotonic() // 2)


def _resolved(p) -> Path:
    return _realpath(str(p), _bucket())


# ponytail: cached per 2 s bucket - a link created or swapped is seen within
@functools.lru_cache(maxsize=8192)
def _realpath(p: str, _b: int) -> Path:
    return Path(os.path.realpath(p))


@functools.lru_cache(maxsize=16)
def _real_state(state: tuple, _b: int) -> tuple:
    return tuple(_resolved(x) for x in state)


def _protected_at(p: Path, state: tuple[Path, ...]) -> bool:
    parts = {x.lower() for x in p.parts}
    if any(d in parts for d in PROTECTED_DIRS):
        return True
    if p.name.lower() in PROTECTED_FILES:
        return True
    for q, (paths, above, depths) in zip((p, type(p)(str(p).casefold())), _fences(tuple(state), tuple(map(str, state)))):
        n = len(q.parts)
        # only the parents as deep as a protected path: all the parents of a very deep path take minutes
        if q in above or any(q.parents[n - 1 - d] in paths for d in depths if d < n and (d or not q.anchor)):
            return True
    return False


# once as written and once without case, each with the folders above it. The spelling is part of the key because two paths
# that differ only in case are equal on Windows, and their folded forms need not be
@functools.lru_cache(maxsize=32)
def _fences(state: tuple[Path, ...], _spelled: tuple[str, ...]) -> tuple[tuple[frozenset, frozenset, frozenset], ...]:
    folded = [type(s)(str(s).casefold()) for s in state]
    return tuple((frozenset(x), frozenset(q for s in x for q in (s, *s.parents)), frozenset(len(s.parts) for s in x))
                 for x in (state, folded))


_ANCHOR = re.compile(r"[0-9]{1,6}:[0-9a-f]{2}")


def _under_root(v, root):
    # a '..' or '.' collapsed lexically can differ from the real path (a link), so only a canonical path is mapped
    if not (isinstance(v, str) and os.path.isabs(v)) or {".", ".."} & set(re.split(r"[\\/]", v)):
        return v
    try:
        return Path(os.path.abspath(v)).relative_to(os.path.abspath(root)).as_posix()
    except ValueError:
        return v


# the arguments that hold text for a file in scope or for the sandbox: a person may allow a copy there
COPIED_IN = {"write_file": ("content",), "edit_file": ("old", "new"), "apply_patch": ("patch",), "edit_lines": ("content",),
             "run_code": ("code",)}


def _passages_there(ctx, task, tracker, tool_name: str, path):
    from ..execute.evidence import WRITERS

    root = ctx.config.root
    if (tool_name not in WRITERS or not isinstance(path, str) or not tracker.untrusted_blobs
            or not within_scope({"path": path}, task.contract.artifact_scope, root)[0]
            or is_protected(path, root, task_state_paths(ctx, task))):
        return frozenset(), ""
    try:
        text = Path(root, path).read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        text = ""
    return tracker.passages_of_file(path, text), text


def rate_args(ctx, task, tool, args: dict) -> dict[str, Taint]:
    tracker = ctx.taint_tracker(task.id)
    # a line anchor (12:a3) only names a line the tool then checks against the file; it is copied from the read output
    named = {k: v for k, v in args.items() if not (tool.name == "edit_lines" and k in ("start", "end") and _ANCHOR.fullmatch(str(v)))}
    # read_file echoes the absolute path; an absolute path inside the root is the same file as its relative form
    named = {k: _under_root(v, ctx.config.root) if k in _PATH_KEYS else v for k, v in named.items()}
    # text the file already holds is not brought there by this call: else no file could be read, changed and written back
    there, holds = _passages_there(ctx, task, tracker, tool.name, named.get("path"))
    texts = COPIED_IN.get(tool.name, ())
    return {k: tracker.args_taint({k: v}, there, holds if k in texts else "") for k, v in named.items()}


def call_taint(tool, rated: dict[str, Taint]) -> Taint:
    # a tool that takes only trusted arguments is made to be called without any, and then nothing in the call is chosen
    if not rated and tool.max_arg_taint == Taint.TRUSTED:
        return Taint.TRUSTED
    return join_taint(Taint.USER, *rated.values())


_LISTERS = ("list_dir", "glob", "grep", "search")


def _calls(tool_name: str, args: dict, result: dict):
    if tool_name != "parallel" or not result.get("results"):
        return [(tool_name, args, result)]
    return [(r["tool"], r["args"], r["result"]) for r in result["results"]]


def found_files(root: str, scope: list[str], tool_name: str, result: dict) -> set[str]:
    out = set()
    for name, _, r in _calls(tool_name, {}, result):
        if name in ("run_code", "run_command"):
            named = path_tokens(f"{r.get('stdout')} {r.get('stderr')}")
        elif name in _LISTERS:
            named = [m["file"] if isinstance(m, dict) else m for m in r.get("matches") or r.get("entries") or []]
        else:
            continue
        for n in list(dict.fromkeys(named))[:MAX_PATHS]:
            rel = _under_root(os.path.normpath(os.path.join(root, r.get("path") or "", n)), root)
            # lexically inside first: a network path in the output must not even be looked at
            if not os.path.isabs(rel) and within_scope({"path": rel}, scope, root)[0] and os.path.isfile(os.path.join(root, rel)):
                out.add(rel)
    return out


def observe_call(ctx, task, tool_name: str, args: dict, result: dict, text: str, taint: Taint) -> dict:
    tracker = ctx.taint_tracker(task.id)
    paths, failed = set(), set()
    for _, a, r in _calls(tool_name, args, result):
        if r.get("ok", True):
            paths |= tracker.trust_paths(a)
        else:
            failed |= tracker.own_paths(a)
    learn_call(ctx, task.contract.artifact_scope, tracker, tool_name, result, text, taint, paths, failed)
    return {k: sorted(v) for k, v in (("paths", paths), ("failed_paths", failed)) if v}


def learn_call(ctx, scope: list[str], tracker, tool_name: str, result: dict, text: str, taint: Taint, paths, failed) -> None:
    tracker.observe(text, taint, failed_paths=failed)
    tracker.trust_named(paths)
    tracker.trust_named(found_files(ctx.config.root, scope, tool_name, result))


def _quotes_the_sender(ctx, task, args: dict, over: list[str]) -> bool:
    from ..kernel.scope import run_root
    from ..kernel.tasks import load_task

    root = load_task(ctx.conn, run_root(ctx.conn, task.id))
    if not is_channel(root.origin):
        return False
    sender = TaintTracker()
    sender.observe(root.contract.goal, Taint.UNTRUSTED)
    return sender.args_taint({k: args[k] for k in over}) == Taint.UNTRUSTED


def gate_tool_call(ctx, task, tool, args: dict, phase: str = "execute") -> GateDecision:
    rated = rate_args(ctx, task, tool, args)
    arg_taint = call_taint(tool, rated)

    if phase == "plan" and tool.side_effecting:
        return GateDecision.deny(
            f"{tool.name} is a write tool and the plan phase is read-only"
        )

    over = sorted(k for k, t in rated.items() if t.level > tool.max_arg_taint.level)
    copied = bool(over) and set(over) <= set(COPIED_IN.get(tool.name, ())) and not _quotes_the_sender(ctx, task, args, over)
    if arg_taint.level > tool.max_arg_taint.level and not copied:
        d = GateDecision.deny(
            f"{tool.name} requires <={tool.max_arg_taint.value} arguments, "
            f"args are {arg_taint.value}"
        )
        d.detail = {"untrusted_args": over}
        return d

    eff = _effective_args(tool, args)
    extra = frozenset(tool.path_args)
    by_value = tool.path_values
    state = None
    for key, value in eff.items():
        for v in _path_strings(key, value, extra, by_value, ctx.config.root):
            if v is REFUSED_URI:
                return GateDecision.deny(f"{key}: a file: URI with a query, fragment, params or encoded separator is refused")
            if state is None:
                state = task_state_paths(ctx, task)
            if is_protected(v, ctx.config.root, state):
                return GateDecision.deny(
                    f"{key}={v!r} is a protected path: it is, contains, or lies "
                    "inside the agent's own state (databases, anchor, skills, "
                    "memory, graders, run records, config, secrets), which no task "
                    "may read or write"
                )

    patterns = {_GLOB_ARGS.get(tool.name)} | ({"pattern"} if tool.name == "search" and eff.get("names") else set())
    for key in sorted(patterns & eff.keys()):
        if isinstance(eff[key], str) and _escapes(eff[key]):
            return GateDecision.deny(
                f"{key}={eff[key]!r} leaves its directory: a file pattern may "
                "not contain '..' or be absolute, because pathlib follows it")

    if tool.name in ("run_code", "run_command"):
        state = state or task_state_paths(ctx, task)
        for s in task.contract.artifact_scope:
            if is_protected(s, ctx.config.root, state):
                return GateDecision.deny(
                    f"run_code with artifact_scope {s!r}: that scope contains "
                    "the agent's own state, and the sandbox would link it in")

    ok, why = within_scope(eff, task.contract.artifact_scope, ctx.config.root, extra, by_value)
    if not ok:
        return GateDecision.deny(why)

    if copied:
        shown = _shown_whole(tool, args, over)
        if len(shown) > COPY_SHOWN:
            d = GateDecision.deny(f"{tool.name} copies more text the agent read than a person can check at once "
                                  f"({len(shown)} characters, at most {COPY_SHOWN}): copy it in smaller parts")
            d.detail = {"untrusted_args": over}
            return d
        d = GateDecision.needs_approval(
            f"{tool.name} copies text the agent read ({', '.join(over)}) to a new place, and it may come from outside: "
            "read it before you allow it", preview=shown)
        d.detail = {"copied": over}
        return d

    if tool.required_capability == "trusted":
        return GateDecision.needs_approval(
            f"{tool.name} is a trusted-tier action and always parks for a human",
            preview=whole_preview(tool, args),
        )

    if tool.always_ask:
        return GateDecision.needs_approval(tool.always_ask, preview=whole_preview(tool, args))

    gh = ctx.config.github.policy
    if tool.side_effecting and task.origin == GITHUB and gh.ask_each_step:
        return GateDecision.needs_approval(f"{tool.name}: github.mode is {gh.mode}, so every gated step asks",
                                           preview=whole_preview(tool, args))

    if tool.side_effecting and arg_taint != Taint.TRUSTED:
        if (ctx.config.autonomy.approve_scoped_writes
                and not is_unattended(task.origin)
                and arg_taint.level <= Taint.USER.level
                and task.contract.artifact_scope):
            return GateDecision.allow_(
                "code gate sufficient: in scope, taint <= user, "
                "approve_scoped_writes is on"
            )
        return GateDecision.needs_approval(
            f"{tool.name} with {arg_taint.value} arguments",
            preview=whole_preview(tool, args),
        )

    return GateDecision.allow_()


COPY_SHOWN = 20_000


def _shown_whole(tool, args: dict, over: list[str]) -> str:
    text = tool.name + "".join(f"\n{k}: {v}" for k, v in sorted(args.items()) if k not in over)
    text += "".join(f"\n{k}:\n{args[k]}" for k in over)
    return "".join(c if c.isprintable() or c in "\n\t" else c.encode("unicode_escape").decode() for c in text.replace("\r\n", "\n"))


def whole_preview(tool, args: dict) -> str:
    short = render_preview(tool, args)
    cut = sorted(k for k, v in args.items() if _short(v, 80) != repr(v))
    return _shown_whole(tool, args, cut) if cut or len(short) >= 300 else short


def render_preview(tool, args: dict, limit: int = 300) -> str:
    rendered = ", ".join(f"{k}={_short(v, 80)}" for k, v in sorted(args.items()))
    return f"{tool.name}({rendered})"[:limit]


def _short(v, n: int) -> str:
    s = repr(v)
    return s if len(s) <= n else s[: n - 3] + "..."
