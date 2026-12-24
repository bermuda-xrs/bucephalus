from __future__ import annotations

_GUARD_TEMPLATE = '''\
import sys as _sys, os as _os, _thread

# The child runs with -I, which ignores _build_env's PYTHONDONTWRITEBYTECODE.
# Without this, importing a stdlib module whose .pyc is missing (a fresh CI
# interpreter) tries to write into the interpreter's own __pycache__: refused,
# and recorded as a denied write the code never made.
_sys.dont_write_bytecode = True
_ROOTS =[_os.path.realpath(p) for p in {roots!r}]
_WORKDIR = _os.path.realpath({workdir!r})


class _Busy(_thread._local):
    # while the hook looks at a path itself, its own calls are not checked:
    # in this thread only, or another one would go unchecked meanwhile
    on = False


_BUSY = _Busy()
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


def _plain(x):
    # The very text, not an object that can answer differently each time.
    if isinstance(x, _os.PathLike):
        x = _os.fspath(x)
    if isinstance(x, str):
        return str.__str__(x)
    return bytes.__getitem__(x, slice(None)) if isinstance(x, bytes) else x


def _real(path):
    # realpath takes the steps in order. Tidying the text first would make
    # `link/../x` a name beside the link, not beside what it points to.
    return _os.path.realpath(_os.fsdecode(path))


def _real_entry(path):
    # The place of the name itself: only the folder it lies in is resolved.
    path = _os.fsdecode(path)
    head, tail = _os.path.split(path.rstrip(_os.sep + (_os.altsep or "")) or path)
    if tail in ("", ".", ".."):
        return _real(path)
    return _os.path.join(_real(head or "."), tail)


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
    real = _real_entry(path)
    return any(_under(real, r) for r in [_WORKDIR] + _ROOTS)


def _allowed(path, entry=False):
    # entry: the call acts on the name itself (delete, rename), not on what a
    # link of that name points to, so only the folder it lies in is resolved.
    try:
        real = _real_entry(path) if entry else _real(path)
    except Exception:
        return False
    if any(_under(real, p) or (entry and _under(p, real)) for p in _PROTECTED):
        return False
    return any(_under(real, r) for r in [_WORKDIR] + _ROOTS)


def _null(path):
    return _os.path.normcase(str(path)) in {null_names!r}


def _is_protected(path):
    try:
        real = _real(path)
    except Exception:
        return False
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
    _BUSY.on = True
    try:
        hit = _is_protected(path)
    finally:
        _BUSY.on = False
    if hit:
        raise PermissionError("sandbox: protected path: %s" % (path,))


def _check_read(path):
    if not _READ_FENCE or path is None or isinstance(path, int):
        return
    if _null(path):
        return
    _BUSY.on = True
    try:
        try:
            real = _real(path)
        except Exception:
            real = None
        ok = real is not None and (real in _READ_EXACT
                                   or any(_under(real, r) for r in _READ_ROOTS))
    finally:
        _BUSY.on = False
    if not ok:
        raise PermissionError("sandbox: read outside scope: %s" % (path,))


def _touch(op, path, denied=False, raw=False):
    f = _TOUCH[0]
    if f is None or path is None or isinstance(path, int):
        return
    _BUSY.on = True
    try:
        if raw:
            real = _os.fsdecode(path) if isinstance(path, bytes) else str(path)
        else:
            try:
                real = _real(path)
            except Exception:
                real = repr(path)
        if denied or not any(_under(real, r) for r in _INTERP_ROOTS):
            f.write(("D " if denied else "  ") + op + " " + real + "\\n")
    except Exception:
        pass
    finally:
        _BUSY.on = False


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
    s = _os.fsdecode(db)
    if s in ("", ":memory:"):
        return []
    if s[:5].lower() != "file:":
        return [s]
    body = s[5:].partition("?")[0].partition("#")[0]
    # What the query asks for is left to SQLite: a database in memory has a
    # name too, and that name is in the work directory.
    if body in ("", ":memory:"):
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
        _BUSY.on = True
        try:
            ok = _allowed(t)
        finally:
            _BUSY.on = False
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
    "_winapi.CreateJunction", "_winapi.CopyFile2",
)

# The events whose arguments name files.
_PATHS = {{"open", "sqlite3.connect", "os.listdir", "os.scandir", "_winapi.CreateFile", *_FS_EVENTS}}

# These change a file without opening it, so they follow the rule for a write.
_META = ("os.chmod", "os.chown", "os.utime", "os.chflags", "os.setxattr",
         "os.removexattr")
_PATHS.update(_META)

# Which argument holds the open folder that a relative name counts from.
_DIR_FD = {{"os.remove": {{0: 1}}, "os.rmdir": {{0: 1}}, "os.mkdir": {{0: 2}},
           "os.rename": {{0: 2, 1: 3}}, "os.link": {{0: 2, 1: 3}},
           "os.symlink": {{1: 2}}, "os.chmod": {{0: 2}}, "os.chown": {{0: 3}},
           "os.utime": {{0: 3}}}}


def _check_meta(op, path, dir_fd):
    _BUSY.on = True
    try:
        try:
            name = _named(path, dir_fd)
            ok = _allowed(name) and _beside(name)
        except Exception:
            name, ok = path, False
    finally:
        _BUSY.on = False
    try:
        if not ok:
            raise PermissionError("sandbox: filesystem change denied outside scope: %s" % (name,))
        _check_protected(name)
    except PermissionError:
        _touch(op, name, True)
        raise
    _touch(op, name)


# How Windows itself opens a file: the rights that only read, and pipes.
_READS = 0x80000000 | 0x20000 | 0x100000 | 0x80 | 0x8 | 0x1
_PIPE = chr(92) * 2 + "." + chr(92) + "pipe" + chr(92)
_REGISTRY = ("winreg.CreateKey", "winreg.DeleteKey", "winreg.DeleteValue",
             "winreg.SetValue", "winreg.SaveKey", "winreg.LoadKey",
             "winreg.ConnectRegistry")


def _audit(event, args):
    if _BUSY.on:
        return
    if event in _REGISTRY:
        _touch("registry", event, True, raw=True)
        raise PermissionError("sandbox: changing the registry is denied (%s)" % (event,))
    if event in _PATHS:
        args = tuple(_plain(a) if isinstance(a, (str, bytes)) else a for a in args)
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
            if not isinstance(p, (str, bytes)):
                raise PermissionError("sandbox: a database is named by its path")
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
    if event == "_winapi.CreateFile":
        name, access, _, how, flags = args[:5]
        if name.startswith(_PIPE):
            # multiprocessing talks to itself through these
            if _DENY_SPAWN and not name.startswith(_PIPE + "pyc-%d-" % _os.getpid()):
                _touch("pipe", name, True, raw=True)
                raise PermissionError("sandbox: a pipe of another program is denied: %s" % (name,))
            return
        # anything but reading a file that exists, and that stays, is a write
        event, args = "open", (name, "r" if how == 3 and not access & ~_READS and not flags & 0x04000000 else "w", 0)
    if event == "open":
        path, mode, flags = (list(args) + [None, None, None])[:3]
        writing = False
        if isinstance(mode, str) and any(c in mode for c in "wxa+"):
            writing = True
        if isinstance(flags, int) and flags & (
            getattr(_os, "O_WRONLY", 1) | getattr(_os, "O_RDWR", 2)
            | getattr(_os, "O_APPEND", 8) | getattr(_os, "O_CREAT", 64)
            | getattr(_os, "O_TRUNC", 512) | getattr(_os, "O_TEMPORARY", 0)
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
                _BUSY.on = True
                try:
                    ok = _allowed(path)
                finally:
                    _BUSY.on = False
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
                _BUSY.on = True
                try:
                    args[i] = _named(args[i], args[at])
                except Exception:
                    raise PermissionError("sandbox: filesystem change denied outside scope: %s" % (args[i],)) from None
                finally:
                    _BUSY.on = False
        if event == "os.symlink":  # a relative target counts from the folder the link is in
            args = (_os.path.join(_real(_os.path.dirname(_os.fsdecode(args[1])) or "."), _os.fsdecode(args[0])), *args[1:])
        for i, a in enumerate(args):
            if not isinstance(a, (str, bytes, _os.PathLike)):
                continue
            _BUSY.on = True
            try:
                ok = _allowed(a, i in _ENTRY_ARGS.get(event, ()))
            finally:
                _BUSY.on = False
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
        if a:
            a = (_plain(a[0]), *a[1:])
        elif "database" in k:
            k["database"] = _plain(k["database"])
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
