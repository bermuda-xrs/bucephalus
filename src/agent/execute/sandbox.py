from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import threading
from collections import deque
from pathlib import Path
from typing import Callable

from ..frozen import CHILD_ENV, interpreter_argv
from ..platform import LimitsRefused
from ..platform import current as _platform
from .shadow import _is_link

MEM_LIMIT_BYTES = 512 * 1024 * 1024
FSIZE_LIMIT_BYTES = 64 * 1024 * 1024
MAX_PROCESSES = 32
OUTPUT_CAP = 16000
TOOLCALL_MARKER = "\x01TOOLCALL"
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


def _mirror_sidecars(sandbox_main: Path, original_main: Path,
                     changed: list[str]) -> None:
    for s in CARRIED_SIDECARS:
        a = sandbox_main.with_name(sandbox_main.name + s)
        b = original_main.with_name(original_main.name + s)
        if a.exists():
            if not b.exists() or a.read_bytes() != b.read_bytes():
                shutil.copy2(a, b)
                changed.append(str(b))
        elif b.exists():
            b.unlink()
            changed.append(str(b))


def link_into(workdir: str, path: str, rel: str | None = None,
              skip_multilinked: bool = False, protected=(), left_out: list[str] | None = None,
              copy: bool = False, unread: list[str] | None = None) -> dict | None:
    src = Path(path).resolve()
    dest = Path(workdir) / (rel or src.name)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not src.exists():
        if src.suffix:  # it may be meant as a file; whatever the program makes there is copied back
            return {"mode": "copy", "src": str(src), "dest": str(dest), "before": {}, "dirs": []}
        src.mkdir(parents=True)
    try:
        if copy or not src.is_dir():  # saving over a link would change the link, not the file it points to
            raise NotImplementedError
        os.symlink(src, dest, target_is_directory=True)
        return {"mode": "symlink", "src": str(src), "dest": str(dest)}
    except (OSError, NotImplementedError, AttributeError):
        if dest.exists() and dest.samefile(src):  # already there, through a linked folder: a copy would empty it
            return {"mode": "symlink", "src": str(src), "dest": str(dest)}
        hidden = {os.path.normcase(Path(p).resolve()) for p in protected}

        def skipped(d, names):
            out = []
            for n in names:
                f = os.path.join(d, n)
                several = skip_multilinked and os.path.isfile(f) and os.stat(f).st_nlink > 1
                if _is_link(f) or several:
                    out.append(n)
                    if left_out is not None:
                        left_out.append(f)
                elif os.path.normcase(f) in hidden:
                    out.append(n)
            return out

        def drop(name, to) -> None:  # half a copy must not look like the file
            if os.path.isfile(to):
                os.unlink(to)
            if unread is not None:
                unread.append(str(name))
        if src.is_dir():
            try:
                shutil.copytree(src, dest, dirs_exist_ok=True, ignore=skipped)
            except shutil.Error as e:
                for name, to, _ in e.args[0]:
                    drop(name, to)
        elif skipped(str(src.parent), [src.name]):
            return None
        else:
            for s in ("", *CARRIED_SIDECARS):
                one, to = src.with_name(src.name + s), dest.with_name(dest.name + s)
                if one.exists():
                    try:
                        shutil.copy2(one, to)
                    except OSError:
                        drop(one, to)
        files, dirs, _ = _files(dest)
        if dest.is_dir():
            dirs.append(dest)
        return {"mode": "copy", "src": str(src), "dest": str(dest),
                "before": {str(f): _digest(f) for f in files}, "dirs": [str(d) for d in dirs]}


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


def _copy_back(entries: list[dict], kept: list[str] | None = None, notes: list[str] | None = None,
               stopped: bool = False, box: str | None = None) -> list[str]:
    changed: list[str] = []
    kept = [] if kept is None else kept
    notes = [] if notes is None else notes
    copies = [e for e in entries if e["mode"] == "copy"]
    dests = frozenset(e["dest"] for e in copies)
    gone: list[tuple[Path, str | None, Path]] = []
    lost = False
    for e in copies:
        src, dest, before = Path(e["src"]), Path(e["dest"]), e["before"]
        if not dest.exists() and str(dest) not in before:
            if before:
                notes.append(f"the program removed or renamed the folder {src} itself; its files outside were kept")
            continue
        files, dirs, links = _files(dest, dests - {str(dest)})
        for f in links:
            notes.append(f"{src / f.relative_to(dest)} is a link the program made; links are not copied back")
        for f in files:
            if any(f.name.endswith(x) and f.with_name(f.name.removesuffix(x)).is_file() for x in CARRIED_SIDECARS):
                continue
            out = src / f.relative_to(dest) if dest.is_dir() else src
            try:
                now, was = _digest(f), before.get(str(f))
                sides = [f.with_name(f.name + s) for s in CARRIED_SIDECARS]
                if now == was and all(_digest(s) == before.get(str(s)) for s in sides):
                    continue
                if _through_link(src, out):
                    raise OSError("it lies behind a link")
                outside = _digest(out)
                if outside not in (was, now):
                    lost = True  # it may be the new name of a file the program renamed
                    kept.append(str(out))
                    continue
                if outside != now:
                    out.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(f, out)
                    changed.append(str(out))
                _mirror_sidecars(f, out, changed)
            except OSError as err:
                lost = True
                notes.append(f"{out} could not be written back ({err.strerror or err}), so the program's version is lost")
        for d in [dest, *dirs] if dest.is_dir() else []:
            out = src / d.relative_to(dest)
            if str(d) in e["dirs"] or any(x.startswith("pytest-of-") for x in d.relative_to(dest).parts) or out.is_dir():
                continue
            try:
                if _through_link(src, out):
                    raise OSError("it lies behind a link")
                out.mkdir(parents=True)
                changed.append(str(out))
            except OSError as err:
                notes.append(f"the new folder {out} could not be made ({err.strerror or err})")
        for name, was in before.items():
            main = next((name.removesuffix(x) for x in (*CARRIED_SIDECARS, "-shm") if name.endswith(x)), None)
            if not os.path.lexists(name) and not (main and os.path.isfile(main)):
                gone.append((Path(e["src"] + name[len(e["dest"]):]), was, src))
    if not gone and not any(e["dirs"] for e in copies):
        return changed
    if gone and (stopped or lost):
        why = "the program was stopped" if stopped else "a file of the program was not written back"
        notes.append(f"{why}, so {len(gone)} file(s) it had deleted or renamed were kept under the old name")
        return changed
    # a file moved to a place that is thrown away must not take the original with it
    loose = {_digest(f) for f in _files(Path(box), dests)[0] if f.stat().st_size} if gone and box not in (None, *dests) else ()
    for out, was, src in gone:
        try:
            if _through_link(src, out) or (now := _digest(out)) is None:
                continue
            if now != was:
                kept.append(str(out))
            elif was in loose:
                notes.append(f"{out} was moved outside the task's folders, where nothing is kept, so it was left in place")
            else:
                out.unlink()
                changed.append(str(out))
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


_GUARD_TEMPLATE = '''\
import sys as _sys, os as _os

# The child runs with -I, which ignores _build_env's PYTHONDONTWRITEBYTECODE.
# Without this, importing a stdlib module whose .pyc is missing (a fresh CI
# interpreter) tries to write into the interpreter's own __pycache__: refused,
# and recorded as a denied write the code never made.
_sys.dont_write_bytecode = True
_ROOTS =[_os.path.realpath(p) for p in {roots!r}]
_WORKDIR = _os.path.realpath({workdir!r})
_BUSY = [False]
_PROTECTED = [_os.path.realpath(p) for p in {protected!r}]
_DENY_SPAWN = {deny_spawn!r}
_STREAMS = {streams!r}
_READ_FENCE = {read_fence!r}
_SPAWN_HINT = {spawn_hint!r}
_READ_EXACT = {{_os.path.realpath(p) for p in {readable!r}}}
# D29 for code. Reads are fenced to what the task DECLARED plus what the
# interpreter needs: the work directory, the linked scope, and the
# interpreter's own paths, captured before any user code runs. Anything else -
# a home directory, another project - is not declared, so it is not permitted.
_INTERP_ROOTS = sorted({{_os.path.realpath(p) for p in (
    [x for x in _sys.path if x] + [_sys.prefix, _sys.base_prefix,
     _sys.exec_prefix, getattr(_sys, "base_exec_prefix", _sys.prefix),
     _os.environ.get("SYSTEMROOT", "")]
    # D13. Frozen, the interpreter's modules live in an archive INSIDE the
    # executable, which sits beside the bundle rather than under any prefix -
    # unfrozen, python.exe is under base_prefix and already readable. That one
    # FILE, not its directory: the equivalent allowance and no wider.
    + ([_sys.executable] if getattr(_sys, "frozen", False) else [])
    # The standard library reads these on POSIX: zoneinfo and mimetypes.
    + {stdlib_data!r}) if p}})
_READ_ROOTS = [_WORKDIR] + _ROOTS + _INTERP_ROOTS
# A2-4. What this program touched, for the record: every open, listing,
# database and filesystem change outside the interpreter's own paths, refusals
# included. Written a line at a time to a file OUTSIDE the work directory,
# opened before the hook exists, so a listing of the work directory is
# unchanged and os._exit loses at most a line. Telemetry, not a control: code
# that wants to can write to it too (D32).
_TOUCH = [None]
if {touch_path!r}:
    try:
        _TOUCH[0] = open({touch_path!r}, "a", encoding="utf-8", buffering=1)
    except Exception:
        _TOUCH[0] = None
# A new process is a process this hook is not in: starting one bypasses every
# rule here in a single call. Refused unless the caller allows it by name.
_SPAWN = ("subprocess.Popen", "os.system", "os.exec", "os.posix_spawn",
          "os.spawn", "os.startfile", "os.fork", "os.forkpty",
          "_winapi.CreateProcess")
# AUDIT-2026-09 F3. The sandbox promises NO NETWORK (execute/libraries.py) and
# nothing enforced it: code connected anywhere, loopback included - where the
# control plane listens, which is how F2 was exploitable. Every run, not only
# agent code: a grader has no business on the network either. Creating a
# socket is refused, so every route out - connect, bind, a UDP send, a DNS
# lookup that would itself carry data - fails at its first step. Advisory like
# the rest of this hook (D32): ctypes or a native extension goes around it.
_NET = ("socket.__new__", "socket.connect", "socket.bind", "socket.sendto",
        "socket.sendmsg", "socket.getaddrinfo", "socket.gethostbyname",
        "socket.gethostbyaddr", "socket.getnameinfo")


def _under(path, root):
    return path == root or path.startswith(root + _os.sep)


def _fd_path(fd):
    if {fd_names!r}:
        return _os.readlink({fd_names!r} % fd)
    import fcntl
    return _os.fsdecode(fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).rstrip(bytes(1)))


def _named(path, dir_fd):
    # An open file or folder stands for its path. One whose path cannot be
    # found is not a safe one.
    if isinstance(path, int):
        return _fd_path(path)
    path = _os.fsdecode(path)
    if isinstance(dir_fd, int) and dir_fd >= 0 and not _os.path.isabs(path):
        return _os.path.join(_fd_path(dir_fd), path)
    return path


def _beside(path):
    # Where the name itself lies: a call may act on a link, not on its target.
    head, tail = _os.path.split(_os.path.abspath(path))
    real = _os.path.join(_os.path.realpath(head), tail)
    return any(_under(real, r) for r in [_WORKDIR] + _ROOTS)


def _allowed(path, entry=False):
    # entry: the call acts on the name itself (delete, rename), not on what a
    # link of that name points to, so only the folder it lies in is resolved.
    try:
        raw = _os.path.abspath(_os.fsdecode(path))
        if entry:
            head, tail = _os.path.split(raw)
            real = _os.path.join(_os.path.realpath(head), tail)
        else:
            real = _os.path.realpath(raw)
    except Exception:
        return False
    if any(_under(real, p) or (entry and _under(p, real)) for p in _PROTECTED):
        return False
    return any(_under(real, r) for r in [_WORKDIR] + _ROOTS)


def _null(path):
    return _os.path.normcase(str(path)) in {null_names!r}


def _is_protected(path):
    try:
        real = _os.path.realpath(_os.path.abspath(_os.fspath(path)))
    except Exception:
        return False
    if isinstance(real, bytes):
        real = _os.fsdecode(real)
    # An NTFS data stream (`.env::$DATA` writes `.env`) is invisible to
    # realpath while the file does not exist; no program here needs one
    # (AUDIT-ITERATION-3 S1, swept into the sandbox).
    if _STREAMS and ":" in real[2:]:
        return True
    if any(_under(real, p) for p in _PROTECTED):
        return True
    # D70: a hard link in the workspace is the protected file under another
    # name. Agent code has no need of a file with several names; refused.
    # Workspace files only: an installer may hard-link the interpreter's own.
    if any(_under(real, r) for r in _ROOTS) or _under(real, _WORKDIR):
        try:
            st = _os.stat(real)
        except OSError:
            return False
        # Regular files: a POSIX directory always has several links.
        return (st.st_mode & 0o170000) == 0o100000 and st.st_nlink > 1
    return False


def _check_protected(path):
    if not _PROTECTED or path is None or isinstance(path, int):
        return
    _BUSY[0] = True
    try:
        hit = _is_protected(path)
    finally:
        _BUSY[0] = False
    if hit:
        raise PermissionError("sandbox: protected path: %s" % (path,))


def _check_read(path):
    if not _READ_FENCE or path is None or isinstance(path, int):
        return
    if _null(path):
        return
    _BUSY[0] = True
    try:
        try:
            real = _os.path.realpath(_os.path.abspath(_os.fspath(path)))
            if isinstance(real, bytes):
                real = _os.fsdecode(real)
        except Exception:
            real = None
        ok = real is not None and (real in _READ_EXACT
                                   or any(_under(real, r) for r in _READ_ROOTS))
    finally:
        _BUSY[0] = False
    if not ok:
        raise PermissionError("sandbox: read outside scope: %s" % (path,))


def _touch(op, path, denied=False, raw=False):
    f = _TOUCH[0]
    if f is None or path is None or isinstance(path, int):
        return
    _BUSY[0] = True
    try:
        if raw:
            real = _os.fsdecode(path) if isinstance(path, bytes) else str(path)
        else:
            try:
                real = _os.path.realpath(_os.path.abspath(_os.fspath(path)))
                if isinstance(real, bytes):
                    real = _os.fsdecode(real)
            except Exception:
                real = repr(path)
        if denied or not any(_under(real, r) for r in _INTERP_ROOTS):
            f.write(("D " if denied else "  ") + op + " " + real + "\\n")
    except Exception:
        pass
    finally:
        _BUSY[0] = False


def _unpct(s):
    out = bytearray()
    i = 0
    while i < len(s):
        h = s[i + 1:i + 3]
        if s[i] == "%" and len(h) == 2:
            try:
                out.append(int(h, 16))
                i += 3
                continue
            except ValueError:
                pass
        out.extend(s[i].encode("utf-8"))
        i += 1
    return out.decode("utf-8", "replace")


def _sqlite_targets(db):
    """Every file this database string can make SQLite open.

    SQLite opens files itself, in C, where no Python audit event sees them, so
    the string must be read the way SQLite reads it: as a URI when it starts
    with file:, and as a plain name as well. `file:C:/x/agent.db?mode=ro` was
    checked only as a plain name - a path under the work directory - and
    opened the project database.
    """
    s = _os.fsdecode(db) if isinstance(db, bytes) else str(db)
    if s in ("", ":memory:"):
        return []
    if s[:5].lower() != "file:":
        return [s]
    body, _, query = s[5:].partition("?")
    body = body.partition("#")[0]
    if "mode=memory" in query.lower() or body in ("", ":memory:"):
        return []
    if body.startswith("//"):
        body = "/" + body[2:].partition("/")[2]     # file://host/p -> /p
    body = _unpct(body)
    if len(body) >= 3 and body[0] == "/" and body[2] == ":":
        body = body[1:]                                # /C:/x -> C:/x
    return [body, s]


def _check_sqlite(db):
    """A database is fenced by what SQLite will OPEN, for read or write. Agent
    code has no business with one outside its scope, and a database SQLite
    creates is a write the write-confinement below never sees."""
    if not (_DENY_SPAWN or _READ_FENCE):
        return
    for t in _sqlite_targets(db):
        _check_protected(t)
        _BUSY[0] = True
        try:
            ok = _allowed(t)
        finally:
            _BUSY[0] = False
        if not ok:
            raise PermissionError("sandbox: database outside scope: %s" % (t,))


# SQLite's authorizer code for ATTACH - which VACUUM INTO also reports for its
# target file - and its answers. Numbers rather than sqlite3.SQLITE_*, so the
# guard does not import sqlite3 into every run.
_SQLITE_ATTACH, _SQLITE_DENY, _SQLITE_OK = 24, 1, 0


def _sqlite_auth(action, a1, a2, dbname, trigger):
    if action != _SQLITE_ATTACH:
        return _SQLITE_OK
    if a1 is None:
        # A bound parameter or an expression is not a filename yet when SQLite
        # asks about an ATTACH: it is resolved after this answer. An unknown
        # target is not a safe one (DR4). VACUUM INTO is asked at run time,
        # with the name.
        _touch("attach", "<target unknown when authorized>", True, raw=True)
        return _SQLITE_DENY
    try:
        _check_sqlite(a1)
    except PermissionError:
        _touch("attach", a1, True, raw=True)
        return _SQLITE_DENY
    _touch("attach", a1, raw=True)
    return _SQLITE_OK


# Which arguments name an entry rather than what it points to.
_ENTRY_ARGS = {{"os.remove": (0,), "os.rmdir": (0,), "os.rename": (0, 1),
               "os.link": (1,), "os.symlink": (1,), "shutil.move": (0, 1),
               "_winapi.CreateJunction": (1,)}}

_FS_EVENTS = (
    "os.remove", "os.rmdir", "os.mkdir", "os.rename", "os.link",
    "os.symlink", "os.truncate", "shutil.copyfile", "shutil.move",
    "shutil.rmtree",
    # A directory junction is a link that needs no privilege on Windows; both
    # ends must be in scope, as for os.symlink (tests/test_junction_escape.py).
    "_winapi.CreateJunction",
)

# These change a file without opening it, so they follow the rule for a write.
_META = ("os.chmod", "os.chown", "os.utime", "os.chflags", "os.setxattr",
         "os.removexattr")

# Which argument holds the open folder that a relative name counts from.
_DIR_FD = {{"os.remove": {{0: 1}}, "os.rmdir": {{0: 1}}, "os.mkdir": {{0: 2}},
           "os.rename": {{0: 2, 1: 3}}, "os.link": {{0: 2, 1: 3}},
           "os.symlink": {{1: 2}}, "os.chmod": {{0: 2}}, "os.chown": {{0: 3}},
           "os.utime": {{0: 3}}}}


def _check_meta(op, path, dir_fd):
    _BUSY[0] = True
    try:
        try:
            name = _named(path, dir_fd)
            ok = _allowed(name) and _beside(name)
        except Exception:
            name, ok = path, False
    finally:
        _BUSY[0] = False
    try:
        if not ok:
            raise PermissionError("sandbox: filesystem change denied outside scope: %s" % (name,))
        _check_protected(name)
    except PermissionError:
        _touch(op, name, True)
        raise
    _touch(op, name)


def _audit(event, args):
    if _BUSY[0]:
        return
    if event in _NET:
        _touch("network", event, True, raw=True)
        raise PermissionError("sandbox: network access is denied (%s) - "
                              "loopback included, where the control plane "
                              "listens" % (event,))
    if _DENY_SPAWN and event in _SPAWN:
        _touch("spawn", event, True, raw=True)
        raise PermissionError("sandbox: starting a process is denied (%s): it "
                              "would run outside this hook%s" % (event, _SPAWN_HINT))
    if _DENY_SPAWN and event in ("sqlite3.enable_load_extension",
                                 "sqlite3.load_extension"):
        # Native code is a process-sized hole in this hook, same as a spawn.
        _touch("load_extension", event, True, raw=True)
        raise PermissionError("sandbox: loading a native extension is denied "
                              "(%s): it would run outside this hook" % (event,))
    if event == "sqlite3.connect":
        p = args[0] if args else ""
        try:
            _check_sqlite(p)
        except PermissionError:
            _touch("sqlite", p, True, raw=True)
            raise
        _touch("sqlite", p, raw=True)
        return
    if event in ("os.listdir", "os.scandir"):
        p = args[0] if args else "."
        try:
            _check_protected(p)
            _check_read(p)
        except PermissionError:
            _touch("list", p, True)
            raise
        _touch("list", p)
        return
    if event == "open":
        path, mode, flags = (list(args) + [None, None, None])[:3]
        writing = False
        if isinstance(mode, str) and any(c in mode for c in "wxa+"):
            writing = True
        if isinstance(flags, int) and flags & (
            getattr(_os, "O_WRONLY", 1) | getattr(_os, "O_RDWR", 2)
            | getattr(_os, "O_APPEND", 8) | getattr(_os, "O_CREAT", 64)
        ):
            writing = True
        op = "write" if writing else "read"
        try:
            # READS too. The hook guarded writes only, so code could open any
            # file on the machine by absolute path, whatever the task's scope.
            _check_protected(path)
            if not writing:
                _check_read(path)
            # a number is a file already open, and this hook saw it opened
            if writing and path is not None and not isinstance(path, int) and not _null(path):
                _BUSY[0] = True
                try:
                    ok = _allowed(path)
                finally:
                    _BUSY[0] = False
                if not ok:
                    raise PermissionError(
                        "sandbox: write denied outside scope: %s" % (path,))
        except PermissionError:
            _touch(op, path, True)      # a refused open is on the record too
            raise
        _touch(op, path)
    elif event in _META:
        at = _DIR_FD.get(event, {{}}).get(0)
        _check_meta(event.split(".", 1)[1], args[0], None if at is None else args[at])
    elif event in _FS_EVENTS:
        op = event.split(".", 1)[1]
        args = list(args)
        for i, at in _DIR_FD.get(event, {{}}).items():
            if isinstance(args[i], (str, bytes, _os.PathLike)):
                _BUSY[0] = True
                try:
                    args[i] = _named(args[i], args[at])
                except Exception:
                    raise PermissionError("sandbox: filesystem change denied outside scope: %s" % (args[i],)) from None
                finally:
                    _BUSY[0] = False
        if event == "os.symlink":  # a relative target counts from the folder the link is in
            args = (_os.path.join(_os.path.dirname(_os.path.abspath(_os.fsdecode(args[1]))), _os.fsdecode(args[0])), *args[1:])
        for i, a in enumerate(args):
            if not isinstance(a, (str, bytes, _os.PathLike)):
                continue
            _BUSY[0] = True
            try:
                ok = _allowed(a, i in _ENTRY_ARGS.get(event, ()))
            finally:
                _BUSY[0] = False
            if not ok:
                _touch(op, a, True)
                raise PermissionError(
                    "sandbox: filesystem change denied outside scope: %s" % (a,)
                )
            _touch(op, a)


# ATTACH and VACUUM INTO open files from inside SQL, with no audit event at
# all; SQLite's authorizer is the one place that sees them. The audit event for
# a new connection carries a raw sqlite3* handle, not the Connection, so the
# authorizer is installed by the function that makes connections - wrapped
# here, before any agent code runs. A connection it cannot be installed on is
# refused. Code that builds a Connection some other way, or replaces the
# authorizer, gets past it: advisory, like the rest of this hook (D32).
if _DENY_SPAWN or _READ_FENCE:
    import sqlite3 as _sq
    _SQ_CONNECT = _sq.connect

    def _fenced_connect(*a, **k):
        c = _SQ_CONNECT(*a, **k)
        try:
            c.set_authorizer(_sqlite_auth)
        except Exception:
            c.close()
            raise PermissionError("sandbox: could not fence this database "
                                  "connection")
        return c

    _sq.connect = _sq.dbapi2.connect = _fenced_connect

# multiprocessing starts its children on POSIX through this function, which
# raises no audit event of its own.
if _DENY_SPAWN and {forks_unseen!r}:
    import _posixsubprocess as _ps

    def _no_fork_exec(*a, **k):
        _audit("os.posix_spawn", ())

    _ps.fork_exec = _no_fork_exec

# The event of os.open does not say which open folder a name counts from, so
# such a name is made whole first, and the hook sees the real place.
_OPEN = _os.open
if _OPEN in _os.supports_dir_fd:
    def _open(path, flags, mode=0o777, *, dir_fd=None):
        if dir_fd is not None:
            path = _named(path, dir_fd)
        return _OPEN(path, flags, mode)

    _os.supports_dir_fd.add(_open)
    _os.open = _sys.modules["posix"].open = _open


_sys.addaudithook(_audit)
'''


# The program runs from its own file, in the real __main__, so its line numbers and a leading `from __future__` are its
# own. The guard has a namespace of its own and is off the disk before the program starts.
_LAUNCH_TEMPLATE = '''\
def _go(sys, os, program, *parts):
    del globals()["_go"]
    texts = []
    for p in (program, *parts):
        with open(p, encoding="utf-8") as f:
            texts.append(f.read())
    for p in (*parts, __file__):
        try:
            os.unlink(p)
        except OSError:
            pass
    globals()["__file__"] = sys.argv[0] = program
    source, guard, preamble = texts
    del texts
    exec(compile(guard, "<sandbox>", "exec", dont_inherit=True), {{"__name__": "<sandbox>"}})
    del guard
    failed = None
    try:
        exec(compile(preamble, "<sandbox tools>", "exec", dont_inherit=True), globals())
        exec(compile(source, program, "exec", dont_inherit=True), globals())
    except SystemExit:
        raise
    except BaseException as e:
        failed = e.with_traceback(e.__traceback__.tb_next)
    if failed is not None:
        sys.excepthook(type(failed), failed, failed.__traceback__)
        sys.exit(1)


_go(__import__("sys"), __import__("os"), {program!r}, {guard!r}, {preamble!r})
'''


MAX_TOUCHED = 200


def _read_touched(log_path: str, workdir: str, links: list[dict]) -> dict | None:
    try:
        lines = Path(log_path).read_text(encoding="utf-8",
                                         errors="replace").splitlines()
    except OSError:
        return None
    wd = os.path.realpath(workdir)
    copies = [(os.path.realpath(e["dest"]), os.path.realpath(e["src"]))
              for e in links if e.get("mode") == "copy"]
    seen: set = set()
    entries: list[dict] = []
    for line in lines:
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


def _build_env(workdir: str) -> dict:
    return {
        "PATH": os.environ.get("PATH", ""),
        "HOME": workdir,
        "TEMP": workdir,
        "TMP": workdir,
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONIOENCODING": "utf-8",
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
                              left_out=left_out, copy=copy, unread=unread)
            if entry:
                links.append(entry)

        touch_path = None
        if protected_paths:
            fd, touch_path = tempfile.mkstemp(prefix="bucephalus_touch_", suffix=".log")
            os.close(fd)
        script = Path(workdir) / "_run.py"
        while script.exists():  # a scope of "." is this folder, and the task may have a file of that name
            script = script.with_name(f"_run_{os.urandom(4).hex()}.py")
        script.write_text(code, encoding="utf-8")
        launcher, guard, tools = (base / n for n in ("launch.py", "guard.py", "tools.py"))
        guard.write_text(_GUARD_TEMPLATE.format(
            roots=[str(Path(p).resolve()) for p, _ in scopes],
            workdir=workdir,
            protected=[str(p) for p in protected_paths] + [
                str(Path(e["dest"]) / Path(p).resolve().relative_to(e["src"])) for e in links if e["mode"] == "copy"
                for p in protected_paths if Path(p).resolve().is_relative_to(e["src"])],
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
        tools.write_text(preamble, encoding="utf-8")
        launcher.write_text(_LAUNCH_TEMPLATE.format(program=str(script), guard=str(guard), preamble=str(tools)),
                            encoding="utf-8")

        env = _build_env(workdir)
        argv = [*interpreter_argv(), str(launcher)]

        if tool_handler is None:
            result = _run_streaming(argv, workdir, env, timeout_s, on_output, limits)
        else:
            result = _run_with_bridge(argv, workdir, env, timeout_s, tool_handler, limits)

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
        for r in readers:
            r.join(30)
    finally:
        close()
    note = _platform.exit_note(proc, timeout_s)
    return {"stdout": parts["out"].text(),
            "stderr": (parts["err"].text() + note)[-OUTPUT_CAP:],
            "returncode": proc.returncode, "stopped": bool(note)}


def _run_with_bridge(
    argv: list[str], workdir: str, env: dict, timeout_s: int, handler: ToolHandler,
    limits: dict = _LIMITS,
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
            call, fresh = fresh and line.startswith(TOOLCALL_MARKER), line.endswith("\n")
            if call:
                n_tool_calls += 1
                parts, size = [line], len(line)
                while not fresh and (more := proc.stdout.readline(65536)):
                    fresh, size = more.endswith("\n"), size + len(more)
                    if size <= TOOLCALL_CAP:
                        parts.append(more)
                try:
                    if size > TOOLCALL_CAP:
                        raise ValueError(f"the call is too long: at most {TOOLCALL_CAP} characters")
                    req = json.loads("".join(parts)[len(TOOLCALL_MARKER):])
                    result = handler(req["tool"], req.get("args", {}) or {})
                    reply = {"ok": True, "result": result}
                except Exception as e:  # noqa: BLE001
                    reply = {"ok": False, "error": f"{type(e).__name__}: {e}"}
                try:
                    proc.stdin.write(json.dumps(reply, default=str) + "\n")
                    proc.stdin.flush()
                except (BrokenPipeError, ValueError):
                    break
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
