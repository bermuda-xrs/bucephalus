from __future__ import annotations

import hashlib
import json
import os
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable

from ..frozen import CHILD_ENV, interpreter_argv
from ..platform import LimitsRefused
from ..platform import current as _platform
from ..security.capabilities import PROTECTED_DIRS, PROTECTED_FILES, _protected_at
from .sandbox_guard import _GUARD_TEMPLATE, _LAUNCH_TEMPLATE
from .shadow import _is_link

MEM_LIMIT_BYTES = 512 * 1024 * 1024
FSIZE_LIMIT_BYTES = 64 * 1024 * 1024
MAX_PROCESSES = 32
OUTPUT_CAP = 16000
TOOLCALL_MARKER = "\x01TOOLCALL"  # in the preamble it stands for this run's own mark, which no file can know
TOOLCALL_CAP = 64 * 1024 * 1024

ToolHandler = Callable[[str, dict], dict]


class _Tail:
    def __init__(self, cap: int):
        self.cap, self.n, self.parts = cap, 0, deque()

    def add(self, text: str) -> None:
        self.parts.append(text)
        self.n += len(text)
        while len(self.parts) > 1 and self.n - len(self.parts[0]) >= self.cap:
            self.n -= len(self.parts.popleft())

    def drop_line_end(self) -> None:
        if self.parts and self.parts[-1].endswith("\n"):
            self.parts[-1] = self.parts[-1][:-1]
            self.n -= 1

    def held(self) -> int:
        return self.n

    def text(self) -> str:
        return "".join(self.parts)[-self.cap:]


_LIMITS = dict(memory_bytes=MEM_LIMIT_BYTES, max_processes=MAX_PROCESSES,
               fsize_bytes=FSIZE_LIMIT_BYTES)


def _limits_refused(error: Exception) -> dict:
    return {"stdout": "", "returncode": -1,
            "stderr": ("sandbox: resource limits could not be applied, so the "
                       f"code was not run: {error}")}


CARRIED_SIDECARS = ("-wal", "-journal")
HOLDS_ROWS = tuple(bytes.fromhex(x) for x in ("377f0682", "377f0683", "d9d505f920a163d7"))  # how such a file begins
IN_USE = "it is open in another program"


def _starts(p: Path, *heads: bytes) -> bool:
    try:
        with p.open("rb") as fh:
            return fh.read(16).startswith(heads)
    except FileNotFoundError:
        return False


def _unit(main: Path | str) -> list[Path]:
    return [Path(f"{main}{s}") for s in ("", *CARRIED_SIDECARS)]


def _is_database(main: Path) -> bool:
    return _starts(main, b"SQLite format 3\0") or any(p.exists() for p in _unit(main)[1:])


def _unchanged(unit: list[Path], was: list[str | None]) -> bool:
    return all(_digest(p) == w or (p != unit[0] and w is None and not _starts(p, *HOLDS_ROWS)) for p, w in zip(unit, was, strict=True))


def _in_use(main: Path) -> bool:
    if not main.exists():
        return False
    if os.name == "nt":
        try:
            os.rename(main, main)  # Windows refuses this for a file that a program has open
        except OSError as e:
            if e.winerror == 32:
                return True
            raise
        return False
    import fcntl

    with main.open("r+b") as fh:
        try:
            fcntl.lockf(fh, fcntl.LOCK_EX | fcntl.LOCK_NB, 512, 0x40000000)  # where SQLite puts its own locks
        except (BlockingIOError, PermissionError):
            return True
    return False


def _swap(unit: list[Path], new: list[Path | None]) -> None:
    if _in_use(unit[0]):
        raise OSError(IN_USE)
    end = f".before-{secrets.token_hex(4)}"
    saved = {p: Path(f"{p}{end}") for p in unit if p.exists()}
    try:
        for p, copy in saved.items():
            shutil.copy2(p, copy)
    except OSError:
        for copy in saved.values():
            copy.unlink(missing_ok=True)
        raise
    try:
        for p in unit[1:]:
            p.unlink(missing_ok=True)
        for p, f in zip(unit, new, strict=True):
            if f is None:
                p.unlink(missing_ok=True)
            else:
                shutil.copy2(f, p)
    except OSError as err:
        try:
            for p in unit:
                if p in saved:
                    os.replace(saved[p], p)
                else:
                    p.unlink(missing_ok=True)
        except OSError:
            raise OSError(f"{err.strerror or err}; what it held before is in the files beside it that end in {end}") from err
        raise
    for copy in saved.values():
        copy.unlink(missing_ok=True)


def _off_limits(src: Path, protected, by_name: bool) -> Callable[[Path], bool]:
    hidden = [str(Path(p).resolve()).casefold() for p in protected]

    def off(p: Path) -> bool:
        low = str(p).casefold()
        return (any(low == h or low.startswith(h + os.sep) for h in hidden)
                or (by_name and p != src and _protected_at(p.relative_to(src), ())))
    return off


def _copy_in(src: str, dest: str) -> str:
    if not os.path.isfile(src):
        raise shutil.SpecialFileError(f"{src} is no plain file")
    seen = hashlib.sha256()
    with open(src, "rb") as a, open(dest, "wb") as b:
        while block := a.read(1 << 20):
            b.write(block)
            seen.update(block)
    shutil.copystat(src, dest)
    return seen.hexdigest()


def _each(act: Callable, items: list) -> list:
    # a virus scanner looks at each new file when it is first opened, and it looks at several at once
    def one(item):
        try:
            return act(item)
        except OSError as e:
            return e
    if len(items) < 2:
        return [one(i) for i in items]
    with ThreadPoolExecutor(8) as pool:
        return list(pool.map(one, items))


def _tree(src: Path, dest: Path, skipped) -> tuple[list[tuple[str, str]], list[tuple[str, str]], list[tuple[str, str]]]:
    files, dirs, failed, todo = [], [], [], [(str(src), str(dest))]
    while todo:
        a, b = todo.pop(0)
        try:
            found = list(os.scandir(a))
            os.makedirs(b, exist_ok=True)
        except OSError:
            if a == str(src):
                raise
            failed.append((a, b))
            continue
        dirs.append((a, b))
        out = skipped(a, [e.name for e in found])
        for e in found:
            if e.name not in out:
                (todo if e.is_dir() else files).append((e.path, os.path.join(b, e.name)))
    return files, dirs, failed


def link_into(workdir: str, path: str, rel: str | None = None,
              skip_multilinked: bool = False, protected=(), left_out: list[str] | None = None,
              copy: bool = False, unread: list[str] | None = None, by_name: bool = False) -> dict | None:
    src = Path(path).resolve()
    off = _off_limits(src, protected, by_name)
    dest = Path(workdir) / (rel or src.name)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not src.exists():
        if src.suffix:  # it may be meant as a file; whatever the program makes there is copied back
            return {"mode": "copy", "src": str(src), "dest": str(dest), "before": {}, "dirs": [], "off": off}
        src.mkdir(parents=True)
    try:
        if copy or not src.is_dir():  # saving over a link would change the link, not the file it points to
            raise NotImplementedError
        os.symlink(src, dest, target_is_directory=True)
        return {"mode": "symlink", "src": str(src), "dest": str(dest)}
    except (OSError, NotImplementedError, AttributeError):
        if dest.exists() and dest.samefile(src):  # already there, through a linked folder: a copy would empty it
            return {"mode": "symlink", "src": str(src), "dest": str(dest)}

        def skipped(d, names):
            out = []
            for n in names:
                f = os.path.join(d, n)
                several = skip_multilinked and os.path.isfile(f) and os.stat(f).st_nlink > 1
                if _is_link(f) or several:
                    out.append(n)
                    if left_out is not None:
                        left_out.append(f)
                elif off(Path(f)):
                    out.append(n)
            return out

        held: dict[str, str] = {}

        def drop(name, to) -> None:  # half a copy must not look like the file
            if os.path.isfile(to):
                os.unlink(to)
            if unread is not None:
                unread.append(str(name))
        if src.is_dir():
            todo, made, failed = _tree(src, dest, skipped)
        elif skipped(str(src.parent), [src.name]):
            return None
        else:
            todo, made, failed = [(str(a), str(b)) for a, b in zip(_unit(src), _unit(dest), strict=True) if a.exists()], [], []
        for (one, to), got in zip(todo, _each(lambda x: _copy_in(*x), todo), strict=True):
            if isinstance(got, OSError):
                failed.append((one, to))
            else:
                held[to] = got
        for one, to in failed:
            drop(one, to)
        for one, to in reversed(made):  # last, because a folder can be read-only and a new file changes its date
            try:
                shutil.copystat(one, to)
            except OSError:
                pass
        files, dirs, _ = _files(dest)
        if dest.is_dir():
            dirs.append(dest)
        return {"mode": "copy", "src": str(src), "dest": str(dest),
                "before": {str(f): held.get(str(f)) or _digest(f) for f in files}, "dirs": [str(d) for d in dirs], "off": off}


def _files(dest: Path, skip=frozenset()) -> tuple[list[Path], list[Path], list[Path]]:
    if not dest.is_dir():
        return [f for f in (dest, *(dest.with_name(dest.name + s) for s in CARRIED_SIDECARS)) if f.is_file()], [], []
    files, dirs, links, todo = [], [], [], [dest]
    while todo:
        for e in os.scandir(todo.pop()):
            p = Path(e.path)
            if str(p) in skip:
                continue
            if _is_link(e.path):
                links.append(p)
            elif e.is_dir(follow_symlinks=False):
                dirs.append(p)
                todo.append(p)
            elif e.is_file(follow_symlinks=False):
                files.append(p)
    return files, dirs, links


def _digest(p: Path) -> str | None:
    try:
        with p.open("rb") as fh:
            return hashlib.file_digest(fh, "sha256").hexdigest()
    except FileNotFoundError:
        return None


def _through_link(src: Path, out: Path) -> bool:
    return any(_is_link(str(p)) for p in (out, *out.parents) if p != src and p.is_relative_to(src))


def _other_cases(before: dict, files: list[Path]) -> dict[str, str]:
    now = {str(f) for f in files}
    old = {k.casefold(): k for k in before if k not in now}
    return {n: k for n in now if n not in before and (k := old.get(n.casefold())) and os.path.exists(k) and os.path.samefile(k, n)}


def _copy_back(entries: list[dict], kept: list[str] | None = None, notes: list[str] | None = None,
               stopped: bool = False, box: str | None = None) -> list[str]:
    changed: list[str] = []
    kept = [] if kept is None else kept
    notes = [] if notes is None else notes
    copies = [e for e in entries if e["mode"] == "copy"]
    dests = frozenset(e["dest"] for e in copies)
    gone: list[tuple[str, dict]] = []
    lost = False
    for e in copies:
        src, dest, before = Path(e["src"]), Path(e["dest"]), e["before"]
        off = e.get("off") or (lambda p: False)
        if not dest.exists() and str(dest) not in before:
            if before:
                notes.append(f"the program removed or renamed the folder {src} itself; its files outside were kept")
            continue
        files, dirs, links = _files(dest, dests - {str(dest)})
        was_named = _other_cases(before, files)
        here = dict(zip(files, _each(_digest, files), strict=True))
        for f in links:
            notes.append(f"{src / f.relative_to(dest)} is a link the program made; links are not copied back")
        for f in files:
            if any(f.name.endswith(x) and f.with_name(f.name.removesuffix(x)) in here for x in (*CARRIED_SIDECARS, "-shm")):
                continue
            out = src / f.relative_to(dest) if dest.is_dir() else src
            try:
                name = was_named.get(str(f), str(f))
                mine = [p if p in here else None for p in _unit(f)]
                now, was = [here.get(p) for p in _unit(f)], [before.get(str(p)) for p in _unit(name)]
                for err in now:
                    if isinstance(err, OSError):
                        raise err
                renamed = os.path.basename(name) != f.name
                if now == was and not renamed:
                    continue
                if off(out):
                    lost = True
                    notes.append(f"{out} is a protected name, so the program's file was not written back")
                    continue
                unit = _unit(out)
                if any(_through_link(src, p) for p in unit):
                    raise OSError("it lies behind a link")
                outside = [_digest(p) for p in unit]
                if outside != now and not _unchanged(unit, was):
                    lost = True  # it may be the new name of a file the program renamed
                    kept.append(str(out))
                    continue
                if outside != now:
                    out.parent.mkdir(parents=True, exist_ok=True)
                    if _is_database(f) or _is_database(out):
                        _swap(unit, mine)
                    else:
                        shutil.copy2(f, out)
                    changed += [str(p) for p, a, b in zip(unit, outside, now, strict=True) if a != b]
                if renamed:
                    os.rename(out.with_name(os.path.basename(name)), out)
                    changed += [] if str(out) in changed else [str(out)]
            except OSError as err:
                lost = True
                notes.append(f"{out} could not be written back ({err.strerror or err}), so the program's version is lost")
        for d in [dest, *dirs] if dest.is_dir() else []:
            out = src / d.relative_to(dest)
            if str(d) in e["dirs"] or any(x.startswith("pytest-of-") for x in d.relative_to(dest).parts) or out.is_dir() or off(out):
                continue
            try:
                if _through_link(src, out):
                    raise OSError("it lies behind a link")
                out.mkdir(parents=True)
                changed.append(str(out))
            except OSError as err:
                notes.append(f"the new folder {out} could not be made ({err.strerror or err})")
        for name in before:
            main = next((name.removesuffix(x) for x in (*CARRIED_SIDECARS, "-shm") if name.endswith(x)), None)
            if not os.path.lexists(name) and not (main and (main in before or os.path.isfile(main))):
                gone.append((name, e))
    if not gone and not any(e["dirs"] for e in copies):
        return changed
    if gone and (stopped or lost):
        why = "the program was stopped" if stopped else "a file of the program was not written back"
        notes.append(f"{why}, so {len(gone)} file(s) it had deleted or renamed were kept under the old name")
        return changed
    # a file moved to a place that is thrown away must not take the original with it
    loose = {_digest(f) for f in _files(Path(box), dests)[0] if f.stat().st_size} if gone and box not in (None, *dests) else ()
    for name, e in gone:
        src, out = Path(e["src"]), Path(e["src"] + name[len(e["dest"]):])
        try:
            unit, before = _unit(out), e["before"]
            was = [before.get(str(p)) for p in _unit(name)]
            if any(_through_link(src, p) for p in unit) or _digest(out) is None:
                continue
            if not _unchanged(unit, was):
                kept.append(str(out))
            elif was[0] in loose:
                notes.append(f"{out} was moved outside the task's folders, where nothing is kept, so it was left in place")
            else:
                away = [Path(f"{out}{s}") for s in ("", *CARRIED_SIDECARS, "-shm") if (n := f"{name}{s}") in before
                        and not os.path.lexists(n) and _digest(Path(f"{out}{s}")) == before[n]]
                if _is_database(out):
                    _swap(away, [None] * len(away))
                else:
                    for p in away:
                        p.unlink()
                changed += map(str, away)
        except OSError as err:
            notes.append(f"{out} could not be deleted ({err.strerror or err})")
    for e in copies:
        if stopped or not os.path.isdir(e["dest"]):
            continue
        for d in sorted(e["dirs"], key=len, reverse=True):
            out = Path(e["src"] + d[len(e["dest"]):])
            if not os.path.lexists(d) and not _through_link(Path(e["src"]), out):
                try:
                    out.rmdir()  # only an empty one goes
                except OSError:
                    pass
    return changed


MAX_TOUCHED = 200


def _read_touched(log_path: str, workdir: str, links: list[dict]) -> dict | None:
    try:
        lines = Path(log_path).read_text(encoding="utf-8", errors="replace").split("\n")
    except OSError:
        return None
    wd = os.path.realpath(workdir)
    copies = [(os.path.realpath(e["dest"]), os.path.realpath(e["src"]))
              for e in links if e.get("mode") == "copy"]
    seen: set = set()
    entries: list[dict] = []
    for line in lines:
        line = line.partition(" ")[2]
        if len(line) < 4:
            continue
        denied = line.startswith("D ")
        op, _, path = line[2:].partition(" ")
        for dest, src in copies:
            if path == dest or path.startswith(dest + os.sep):
                path = src + path[len(dest):]
                break
        else:
            if path == wd or path.startswith(wd + os.sep):
                path = "<sandbox>" + path[len(wd):].replace(os.sep, "/")
        key = (op, path, denied)
        if key in seen:
            continue
        seen.add(key)
        entries.append({"op": op, "path": path, **({"denied": True} if denied else {})})
    return {"entries": entries[:MAX_TOUCHED],
            "dropped": max(0, len(entries) - MAX_TOUCHED),
            "denied": sum(1 for e in entries if e.get("denied"))}


Touches = list[tuple[str, str, str]]


def _touch_reader(log_path: str, links: list[dict]) -> Callable[[int, Callable[[Touches], None]], None]:
    copies = [(os.path.realpath(e["dest"]), os.path.realpath(e["src"])) for e in links if e.get("mode") == "copy"]
    at = known = 0

    def read(records: int, handle: Callable[[Touches], None]) -> None:
        nonlocal at, known
        with open(log_path, "rb") as fh:
            fh.seek(at)
            data = fh.read()
        *lines, rest = data.decode("utf-8", "surrogatepass").split("\n")
        found = sorted((int(n), line) for n, _, line in (x.partition(" ") for x in lines))
        if rest or [n for n, _ in found] != list(range(known + 1, records + 1)):
            raise ValueError("the record of the program has a gap")
        out = []
        for _, line in found:
            op, _, path = line[2:].partition(" ")
            path = path.replace(chr(0), "\n")
            home = next((src + path[len(d):] for d, src in copies if path == d or path.startswith(d + os.sep)), path)
            if not line.startswith("D "):
                out.append((op, path, home))
        handle(out)
        at, known = at + len(data), records
    return read


def _build_env(workdir: str) -> dict:
    return {
        "PATH": os.environ.get("PATH", ""),
        "HOME": workdir,
        "USERPROFILE": workdir,
        "USERNAME": "sandbox",
        "TEMP": workdir,
        "TMP": workdir,
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1",  # for a program that the program starts; the program itself runs with -I, which ignores these
        "PYTHONUNBUFFERED": "1",
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
        CHILD_ENV: "1",
    }


MAX_NOTES = 20
LEFT_OUT = "links, and files with several names, were left out of the copy the program works on: "
UNREAD = "files that could not be read were left out of the copy the program works on: "


def _outermost(scopes: list, workdir: str) -> list:
    at = [(Path(p).resolve(), Path(workdir) / (rel or Path(p).resolve().name)) for p, rel in scopes]

    def inside(i: int, j: int) -> bool:
        (src, dest), (outer, box) = at[i], at[j]
        if i == j or not src.is_relative_to(outer) or not dest.is_relative_to(box):
            return False
        return src.relative_to(outer) == dest.relative_to(box) and (src != outer or j < i)
    return [s for i, s in enumerate(scopes) if not any(inside(i, j) for j in range(len(scopes)))]


def run_sandboxed(
    code: str,
    allowed_paths: list[str] | None = None,
    timeout_s: int = 30,
    preamble: str = "",
    tool_handler: ToolHandler | None = None,
    protected_paths=(),
    on_output=None,
    allow_programs: bool = False,
    allow_reads: bool = False,
    readable_paths=(),
    programs_hint: str = "",
    copy: bool = False,
    protected_names: bool = False,
    on_touch: Callable[[Touches | None], None] | None = None,
) -> dict:
    scopes = [p if isinstance(p, (tuple, list)) else (p, None) for p in allowed_paths or []]
    notes: list[str] = []
    limits = dict(_LIMITS)
    if not allow_programs:
        limits["max_processes"] = _platform.spawn_denied_processes() or MAX_PROCESSES
    note = _platform.limits_note(timeout_s, MEM_LIMIT_BYTES, limits["max_processes"])
    if note:
        notes.append(note)

    with tempfile.TemporaryDirectory(prefix="bucephalus_sbx_") as tmp:
        # One name for the work directory everywhere - cwd, TEMP, the guard.
        # The guard fences by the resolved name; given the unresolved one (an
        # 8.3 short name, C:\Users\RUNNER~1\..., or a symlinked TMPDIR),
        # every write into the work directory was refused as outside scope.
        base = Path(tmp).resolve()
        workdir = str(base / "box")
        os.mkdir(workdir)
        links, left_out, unread = [], [], []
        for src, rel in _outermost(scopes, workdir):
            entry = link_into(workdir, src, rel, skip_multilinked=bool(protected_paths), protected=protected_paths,
                              left_out=left_out, copy=copy, unread=unread, by_name=protected_names)
            if entry:
                links.append(entry)

        touch_path = None
        if protected_paths:
            fd, touch_path = tempfile.mkstemp(prefix="bucephalus_touch_", suffix=".log")
            os.close(fd)
        script = Path(workdir) / "_run.py"
        while script.exists():  # a scope of "." is this folder, and the task may have a file of that name
            script = script.with_name(f"_run_{os.urandom(4).hex()}.py")
        script.write_text(code, encoding="utf-8", newline="")
        launcher, guard, tools = (base / n for n in ("launch.py", "guard.py", "tools.py"))
        guard.write_text(_GUARD_TEMPLATE.format(
            roots=[str(Path(p).resolve()) for p, _ in scopes],
            workdir=workdir,
            protected=[str(p) for p in protected_paths] + [
                str(Path(e["dest"]) / Path(p).resolve().relative_to(e["src"])) for e in links if e["mode"] == "copy"
                for p in protected_paths if Path(p).resolve().is_relative_to(e["src"])],
            task=[p for e in links for p in (e["src"], e["dest"])] if protected_names else [],
            shut_dirs=PROTECTED_DIRS,
            shut_files=PROTECTED_FILES,
            deny_spawn=not allow_programs,
            spawn_hint=programs_hint,
            streams=_platform.has_data_streams(),
            stdlib_data=_platform.stdlib_data(),
            null_names=_platform.null_names(),
            fd_names=_platform.fd_names(),
            forks_unseen=_platform.forks_unseen(),
            read_fence=not allow_reads,
            readable=[str(p) for p in readable_paths],
            touch_path=touch_path,
        ), encoding="utf-8")
        mark = TOOLCALL_MARKER + secrets.token_hex(16)
        tools.write_text(preamble.replace(repr(TOOLCALL_MARKER), repr(mark), 1), encoding="utf-8", newline="")
        launcher.write_text(_LAUNCH_TEMPLATE.format(program=str(script), guard=str(guard), preamble=str(tools)),
                            encoding="utf-8")

        env = _build_env(workdir)
        argv = [*interpreter_argv(), "-X", "utf8", str(launcher)]

        if tool_handler is None:
            result = _run_streaming(argv, workdir, env, timeout_s, on_output, limits)
        else:
            read, own_file = _touch_reader(touch_path, links) if touch_path else None, str(script)

            def before(records) -> None:
                try:
                    read(records, lambda found: on_touch([("own" if t[:2] == ("read", own_file) else t[0], *t[1:]) for t in found]))
                except Exception:  # noqa: BLE001
                    on_touch(None)
            result = _run_with_bridge(argv, workdir, env, timeout_s, tool_handler, limits, mark, before if on_touch else None)

        script.unlink(missing_ok=True)
        for why, names in ((LEFT_OUT, left_out), (UNREAD, unread)):
            if names:
                more = f" and {len(names) - 5} more" if len(names) > 5 else ""
                notes.append(f"{why}{', '.join(names[:5])}{more}")
        kept: list[str] = []
        stopped = result.pop("stopped", False) or not 0 <= result["returncode"] < 2**31
        result["changed_files"] = _copy_back(links, kept, notes, stopped=stopped, box=workdir)
        result["notes"] = notes + [f"{p} was changed outside this program while it ran, so the outside version was kept "
                                   "and the program's was not copied back" for p in kept]
        more = len(result["notes"]) - MAX_NOTES
        result["notes"] = ["".join(c if c.isprintable() else "?" for c in n) for n in result["notes"][:MAX_NOTES]]
        if more > 0:
            result["notes"].append(f"and {more} more notes like these")
        result["touched"] = (_read_touched(touch_path, workdir, links)
                             if touch_path else None)
        if touch_path:
            try:
                os.unlink(touch_path)
            except OSError:
                pass
        return result


LIVE_CAP = 20_000
DRAIN_S = 10


def _run_streaming(argv: list[str], workdir: str, env: dict, timeout_s: int, on_output, limits: dict = _LIMITS) -> dict:
    try:
        proc, close = _platform.spawn_limited(
            argv, timeout_s=timeout_s, **limits, cwd=workdir, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", bufsize=1)
    except LimitsRefused as e:
        return _limits_refused(e)
    parts = {"out": _Tail(OUTPUT_CAP), "err": _Tail(OUTPUT_CAP)}
    sent = {"n": 0}
    lock = threading.Lock()

    def pump(pipe, name: str) -> None:
        try:
            with pipe:  # closed by its reader: from another thread a close waits on a blocked read
                for line in iter(lambda: pipe.readline(65536), ""):
                    parts[name].add(line)
                    if on_output is None:
                        continue
                    with lock:
                        if sent["n"] < LIVE_CAP:
                            sent["n"] += len(line)
                            try:
                                on_output(line)
                            except Exception:  # noqa: BLE001
                                pass
        except (OSError, ValueError):
            pass

    readers = [threading.Thread(target=pump, args=(proc.stdout, "out"), daemon=True),
               threading.Thread(target=pump, args=(proc.stderr, "err"), daemon=True)]
    for r in readers:
        r.start()
    try:
        try:
            proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            close()
            proc.kill()
            proc.wait()
            for r in readers:
                r.join(5)
            return {"stdout": "", "stderr": "TIMEOUT", "returncode": -1}
        close()  # a program left running would keep the pipes open
        end = time.monotonic() + DRAIN_S
        for r in readers:
            r.join(max(0, end - time.monotonic()))
    finally:
        close()
    note = _platform.exit_note(proc, timeout_s)
    return {"stdout": parts["out"].text(),
            "stderr": (parts["err"].text() + note)[-OUTPUT_CAP:],
            "returncode": proc.returncode, "stopped": bool(note)}


def _run_with_bridge(
    argv: list[str], workdir: str, env: dict, timeout_s: int, handler: ToolHandler,
    limits: dict = _LIMITS, mark: str = TOOLCALL_MARKER, before=None,
) -> dict:
    popen = dict(cwd=workdir, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                 stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                 bufsize=1)
    try:
        proc, close = _platform.spawn_limited(argv, timeout_s=timeout_s, **limits, **popen)
    except LimitsRefused as e:
        return {**_limits_refused(e), "tool_calls": 0}

    err = _Tail(OUTPUT_CAP)

    def _drain() -> None:
        try:
            with proc.stderr:  # closed by its reader: from another thread a close waits on a blocked read
                for chunk in iter(lambda: proc.stderr.read(65536), ""):
                    err.add(chunk)
        except Exception:  # noqa: BLE001
            pass

    drainer = threading.Thread(target=_drain, daemon=True)
    drainer.start()

    timed_out = {"v": False}

    def _kill() -> None:
        timed_out["v"] = True
        close()
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass

    timer = threading.Timer(timeout_s, _kill)
    timer.start()

    out = _Tail(OUTPUT_CAP)
    n_tool_calls = 0
    try:
        assert proc.stdout is not None and proc.stdin is not None
        fresh = True
        for line in iter(lambda: proc.stdout.readline(65536), ""):
            call, fresh = fresh and line.startswith(mark), line.endswith("\n")
            if call:
                n_tool_calls += 1
                out.drop_line_end()  # the call put it there, to stand on a line of its own
                parts, size = [line], len(line)
                while not fresh and (more := proc.stdout.readline(65536)):
                    fresh, size = more.endswith("\n"), size + len(more)
                    if size <= TOOLCALL_CAP:
                        parts.append(more)
                try:
                    if size > TOOLCALL_CAP:
                        raise ValueError(f"the call is too long: at most {TOOLCALL_CAP} characters")
                    req = json.loads("".join(parts)[len(mark):])
                    if before:
                        before(req.get("records"))
                    result = handler(req["tool"], req.get("args", {}) or {})
                    reply = {"ok": True, "result": result}
                except Exception as e:  # noqa: BLE001
                    reply = {"ok": False, "error": f"{type(e).__name__}: {e}"}
                try:
                    proc.stdin.write(json.dumps(reply, default=str) + "\n")
                    proc.stdin.flush()
                except (OSError, ValueError):
                    pass  # the program has ended; what it printed is still read
            else:
                out.add(line)
        proc.wait(timeout=5)
    except Exception:  # noqa: BLE001
        _kill()
    finally:
        timer.cancel()
        for stream in (proc.stdin, proc.stdout):
            try:
                if stream:
                    stream.close()
            except Exception:  # noqa: BLE001
                pass
        drainer.join(timeout=2)
        close()

    if timed_out["v"]:
        return {"stdout": "", "stderr": "TIMEOUT", "returncode": -1,
                "tool_calls": n_tool_calls}
    note = _platform.exit_note(proc, timeout_s)
    return {
        "stdout": out.text(),
        "stderr": (err.text() + note)[-OUTPUT_CAP:],
        "returncode": proc.returncode if proc.returncode is not None else -1,
        "tool_calls": n_tool_calls, "stopped": bool(note),
    }
