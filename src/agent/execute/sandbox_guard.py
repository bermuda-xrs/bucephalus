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
    # while the hook looks at a path itself, its own listing of a folder is not checked: in this thread only, or another
    # one would go unchecked meanwhile, and nothing else, because code of the program can run in between (a callback of gc)
    on = False
    uri = None  # the address of the database that the program opens at this moment with uri=True
    pair = None  # the one network event that the guard itself is about to raise, and for which socket


_BUSY = _Busy()
_PROTECTED = [_os.path.realpath(p) for p in {protected!r}]
# The task's own folders, where some names are protected at any depth, as for the file tools.
_TASK = [_os.path.realpath(p) for p in {task!r}]
_SHUT_DIRS, _SHUT_FILES = {shut_dirs!r}, {shut_files!r}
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
# Each record has a number, and call_tool tells the parent how many there are, so a lost one is noticed. What cannot be
# recorded is refused.
_ISSUED, _NUMBER, _WRITE = [], __import__("itertools").count(1).__next__, _os.write
_LOG = _os.open({touch_path!r}, _os.O_WRONLY | _os.O_APPEND | getattr(_os, "O_BINARY", 0)) if {touch_path!r} else None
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
# A signal or an open process of another program can end it, and a limit can too.
_SIGNALS = ("os.kill", "os.killpg", "_winapi.OpenProcess", "resource.prlimit")


def _under(path, root):
    return path == root or path.startswith(root + _os.sep)


def _fold(path):
    # One file answers to many spellings: other letters' case and, on Windows, dots and spaces behind a name.
    if _STREAMS:
        path = _os.sep.join([x.rstrip(". ") for x in path.split(_os.sep)])
    return path.casefold()


_SHUT = [_fold(p) for p in _PROTECTED]
_TASK = [_fold(p) for p in _TASK]


def _shut(real, entry=False):
    low = _fold(real)
    if any(_under(low, p) or (entry and _under(p, low)) for p in _SHUT):
        return True
    for r in _TASK:
        parts = low[len(r):].split(_os.sep)[1:] if _under(low, r) else []
        if parts and (parts[-1] in _SHUT_FILES or any(x in _SHUT_DIRS for x in parts)):
            return True
    return False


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


def _is_link(path):
    try:
        st = _os.lstat(path)
    except OSError:
        return False
    return (st.st_mode & 0o170000) == 0o120000 or getattr(st, "st_reparse_tag", 0) == 0xA0000003


def _raise(error):
    raise error


def _takes_out_protected(src, dst):
    # Outside the task's folders a name is free, so a folder must not carry a protected one there.
    try:
        if not _TASK or _is_link(src) or any(_under(_fold(_real_entry(dst)), r) for r in _TASK):
            return False
        try:
            if (_os.stat(_real(src)).st_mode & 0o170000) != 0o040000:
                return False
        except FileNotFoundError:
            return False
        inside = _os.walk(_real(src), onerror=_raise)
        return any(_shut(_os.path.join(d, n)) for d, dirs, files in inside for n in dirs + files)
    except Exception:
        return True


if not {fd_names!r} and not {streams!r}:
    import fcntl


def _fd_path(fd):
    if {fd_names!r}:
        return _os.readlink({fd_names!r} % fd)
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
        # a short name of Windows shows what it stands for only when it is resolved
        if _shut(real, entry) or (entry and not _is_link(path) and _shut(_real(path), entry)):
            return False
    except Exception:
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
    if _shut(real):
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
    if not (_PROTECTED or _TASK) or path is None or isinstance(path, int):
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
    if _LOG is None or path is None or isinstance(path, int):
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
            _ISSUED.append(None)
            line = "%d %s%s %s\\n" % (_NUMBER(), "D " if denied else "  ", op, real.replace("\\n", chr(0)))
            line = line.encode("utf-8", "surrogatepass")
            if _WRITE(_LOG, line) != len(line):
                raise OSError("cut short")
    except Exception:
        if not denied:
            raise PermissionError("sandbox: denied, because the record of it could not be written") from None
    finally:
        _BUSY.on = False


def _unpct(s):
    out = bytearray()
    i = 0
    while i < len(s):
        h = s[i + 1:i + 3]
        if s[i] == "%" and len(h) == 2 and all(c in "0123456789abcdefABCDEF" for c in h):
            out.append(int(h, 16))
            i += 3
            continue
        out.extend(_os.fsencode(s[i]))
        i += 1
    return _os.fsdecode(bytes(out).partition(bytes(1))[0])  # SQLite stops at a zero too


def _sqlite_targets(db, uri):
    """Every file this database string can make SQLite open.

    SQLite opens files itself, in C, where no Python audit event sees them, so
    the string must be read the way SQLite reads it: as a URI when it starts
    with file:, and as a plain name as well unless the call said that it is a
    URI (on Windows the `:` of a plain name is a data stream). `file:C:/x/agent.db?mode=ro` was
    checked only as a plain name - a path under the work directory - and
    opened the project database.
    """
    s = _os.fsdecode(db)
    if s in ("", ":memory:"):
        return []
    if s[:5].lower() != "file:":
        return [s]
    plain = [] if uri and s[:5] == "file:" else [s]
    body = s[5:].partition("?")[0].partition("#")[0]
    # What the query asks for is left to SQLite: a database in memory has a
    # name too, and that name is in the work directory.
    if body in ("", ":memory:"):
        return plain
    if body.startswith("//"):
        body = "/" + body[2:].partition("/")[2]     # file://host/p -> /p
    body = _unpct(body)
    if not body:
        return plain
    if _STREAMS and len(body) >= 3 and body[0] == "/" and body[2] == ":":
        body = body[1:]                                # /C:/x -> C:/x
    return [body, *plain]


def _check_sqlite(db, uri=False):
    """A database is fenced by what SQLite will OPEN, for read or write. Agent
    code has no business with one outside its scope, and a database SQLite
    creates is a write the write-confinement below never sees."""
    if not (_DENY_SPAWN or _READ_FENCE):
        return
    try:
        targets = _sqlite_targets(db, uri)
    except UnicodeError:
        raise PermissionError("sandbox: this address of a database cannot be read: %a" % (db,)) from None
    for t in targets:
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


def _sqlite_auth(uri, action, a1):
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
        _check_sqlite(a1, uri)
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

# These only read their first argument.
_COPIES = ("shutil.copyfile", "_winapi.CopyFile2")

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


def _mine(event, args):
    pid, me = args[0], _os.getpid()
    if event == "_winapi.OpenProcess":
        return pid == me
    if _STREAMS:  # on Windows signals 0 and 1 are key presses, and every program of the console gets them
        return pid == me and args[1] not in (0, 1)
    if event == "resource.prlimit":
        return pid in (0, me)
    if args[1] == 0:  # this only asks whether the program is there
        return True
    return pid in ((0, _os.getpgrp()) if event == "os.killpg" else (0, me, -_os.getpgrp()))


def _audit(event, args):
    if _BUSY.on and event == "os.scandir":
        return
    may = _BUSY.pair
    if may is not None and event == may[0] and args[0] is may[1]:
        _BUSY.pair = None
        if _FITS(event, args, may[2]):
            return
    if event == "import":
        name = str(args[0])
        if _STREAMS and name.rpartition(".")[2] == "_overlapped":
            raise PermissionError("sandbox: network access is denied (%s)" % (name,))
        if not _PAIRED and name.partition(".")[0] == "asyncio":
            _supply_pair()
        return
    if event == "sys.addaudithook":
        _HOOKED.append(True)
        return
    if _DENY_SPAWN and event in _SIGNALS and not _mine(event, args):
        _touch("signal", event, True, raw=True)
        raise PermissionError("sandbox: ending or signalling another program is denied (%s)" % (event,))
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
        uri, _BUSY.uri = _BUSY.uri, None
        try:
            if not isinstance(p, (str, bytes)):
                raise PermissionError("sandbox: a database is named by its path")
            _check_sqlite(p, uri is not None and p == uri)
        except PermissionError:
            _touch("sqlite", p, True, raw=True)
            raise
        _touch("sqlite", p, raw=True)
        return
    if event in ("os.listdir", "os.scandir"):
        p = "." if not args or args[0] is None else args[0]
        try:
            if isinstance(p, int):  # an open folder is listed by its number
                try:
                    p = _fd_path(p)
                except Exception:
                    raise PermissionError("sandbox: a folder without a known path is not listed") from None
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
        event, args = "open", (name, "r", 0)
        if how != 3 or access & ~_READS or flags & 0x04000000:
            args = (name, "w", _os.O_RDWR | (_os.O_CREAT | _os.O_EXCL if how == 1 else _os.O_TRUNC if how in (2, 5) else 0))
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
        if _null(path):
            return
        # what is new or emptied holds nothing to read
        flags = flags if isinstance(flags, int) else 0
        new = _os.O_CREAT | _os.O_EXCL
        if writing and flags & 3 != _os.O_WRONLY and not flags & _os.O_TRUNC and flags & new != new:
            _touch("read", path)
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
            if i == 0 and event in _COPIES:
                try:
                    _check_protected(a)
                    _check_read(a)
                except PermissionError:
                    _touch("read", a, True)
                    raise
                _touch("read", a)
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
        if event in ("os.rename", "shutil.move"):
            _BUSY.on = True
            try:
                hit = _takes_out_protected(args[0], args[1])
            finally:
                _BUSY.on = False
            if hit:
                _touch(op, args[0], True)
                raise PermissionError("sandbox: protected path inside: %s" % (args[0],))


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
    _INERT = (str, bytes, int, float, bool, type(None))
    _SQ_CONNECTION = _sq.Connection

    def _fenced_connect(*a, **k):
        if a:
            a = (_plain(a[0]), *a[1:])
        elif "database" in k:
            k["database"] = _plain(k["database"])
        uri = bool(a[7] if len(a) > 7 else k.get("uri"))
        if len(a) > 7:
            a = (*a[:7], uri, *a[8:])
        elif "uri" in k:
            k["uri"] = uri
        # an own class, or a value that runs code when it is read, can open the same text once more as a plain name
        uri = uri and all(type(x) in _INERT or x is _SQ_CONNECTION for x in (*a, *k.values()))
        _BUSY.uri = (a[0] if a else k.get("database")) if uri else None
        try:
            c = _SQ_CONNECT(*a, **k)
        finally:
            _BUSY.uri = None
        try:
            c.set_authorizer(lambda action, a1, *_: _sqlite_auth(uri, action, a1))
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

# Linux can also send a signal through an open process, without any event.
if _DENY_SPAWN:
    import _signal

    def _no_signal(*a, **k):
        _audit("os.kill", (None, None))

    for _m in (_signal, _sys.modules.get("signal")):
        if hasattr(_m, "pidfd_send_signal"):
            _m.pidfd_send_signal = _no_signal

# An event loop wakes itself through a pair of sockets that are joined only to each other. The guard makes that pair:
# from parts it took before the program began, one named socket and one step at a time, with no code of the program
# in between. Every other socket stays refused.
_PAIRED, _HOOKED = [], []


def _pair_maker():
    import _socket
    raw, native = _socket.socket, getattr(_socket, "socketpair", None)
    new, init, bind, connect, listen = raw.__new__, raw.__init__, raw.bind, raw.connect, raw.listen
    accept, name, close, detach, wait = raw._accept, raw.getsockname, raw.close, raw.detach, raw.settimeout
    home = ("127.0.0.1", 0)
    stream, family = _socket.SOCK_STREAM, _socket.AF_UNIX if native else _socket.AF_INET
    gettrace, settrace, getprofile, setprofile = _sys.gettrace, _sys.settrace, _sys.getprofile, _sys.setprofile
    state, hooked, plain, text, whole_number = _BUSY, _HOOKED, tuple, str, int
    monitor = getattr(_sys, "monitoring", None)

    def fits(event, args, there):
        if event == "socket.__new__":
            return args[1:] == (family, stream, 0)
        at = args[1]
        return (type(at) is plain and [type(x) for x in at] == [text, whole_number] and at == there) if there else False

    def make(whole):
        if hooked or (monitor and any(monitor.get_tool(i) is not None for i in range(6))):
            raise PermissionError("sandbox: an event loop cannot start while an audit hook or a monitoring tool of the program is there")
        trace, profile = gettrace(), getprofile()
        settrace(None)
        setprofile(None)
        try:
            a, b = new(whole), new(whole)
            if native:
                x, y = native(family, stream)
                state.pair = ("socket.__new__", a, None)
                init(a, family, stream, 0, detach(x))
                state.pair = ("socket.__new__", b, None)
                init(b, family, stream, 0, detach(y))
                return a, b
            door = new(raw)
            state.pair = ("socket.__new__", door, None)
            init(door, family, stream, 0)
            wait(door, None)
            state.pair = ("socket.bind", door, home)
            bind(door, home)
            listen(door, 1)
            state.pair = ("socket.__new__", a, None)
            init(a, family, stream, 0)
            wait(a, None)
            there = name(door)
            state.pair = ("socket.connect", a, there)
            connect(a, there)
            fd, peer = accept(door)
            state.pair = ("socket.__new__", b, None)
            init(b, family, stream, 0, fd)
            state.pair = None
            close(door)
            if peer != name(a):
                raise ConnectionError("another program answered")
            return a, b
        finally:
            state.pair = None
            settrace(trace)
            setprofile(profile)

    return make, fits


_MAKE_PAIR, _FITS = _pair_maker()


def _close_overlapped():
    # Windows can join a socket to an address, or open a pipe, through this module without any event.
    import _overlapped as o
    real, pipe = o.Overlapped, o.ConnectPipe
    natives = {{}}  # not on the object, where the program would find the native one and its other methods

    def method(name):
        return lambda self, *a: getattr(natives[id(self)], name)(*a)

    def value(name):
        return property(lambda self: getattr(natives[id(self)], name))

    class Overlapped:
        def __init__(self, *a):
            natives[id(self)] = real(*a)

        def __del__(self):
            natives.pop(id(self), None)

    for n in ("ConnectNamedPipe", "ReadFile", "ReadFileInto", "WSARecv", "WSARecvInto", "WSASend", "WriteFile", "cancel", "getresult"):
        setattr(Overlapped, n, method(n))
    for n in ("address", "error", "event", "pending"):
        setattr(Overlapped, n, value(n))

    def refuse(*a, **k):
        _audit("socket.connect", (None, None))

    for n in ("AcceptEx", "ConnectEx", "DisconnectEx", "TransmitFile", "WSARecvFrom", "WSARecvFromInto", "WSASendTo"):
        setattr(Overlapped, n, refuse)

    def connect_pipe(address):
        address = _plain(address)
        _audit("_winapi.CreateFile", (address, 0xC0000000, 0, 3, 0))
        return pipe(address)

    o.Overlapped, o.ConnectPipe, o.BindLocal, o.WSAConnect = Overlapped, connect_pipe, refuse, refuse


if _STREAMS:
    _close_overlapped()


def _supply_pair():
    _PAIRED.append(True)
    import socket
    refused, whole, caller = socket.socketpair, socket.socket, _sys._getframe

    def socketpair(*args, **kw):
        asks = caller(1)
        if asks.f_code.co_name != "_make_self_pipe" or asks.f_globals.get("__name__") not in (
                "asyncio.selector_events", "asyncio.proactor_events"):
            return refused(*args, **kw)
        ends = _MAKE_PAIR(whole)
        for s in ends:
            s._io_refs, s._closed = 0, False
        return ends

    socket.socketpair = socketpair


if "asyncio" in _sys.modules:
    _supply_pair()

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
    own = {{"__name__": "<sandbox>", "__builtins__": dict(vars(sys.modules["builtins"]))}}  # which no program can replace
    exec(compile(guard, "<sandbox>", "exec", dont_inherit=True), own)
    globals()["_records"] = own["_ISSUED"].__len__
    del guard, own
    failed = None
    try:
        exec(compile(preamble, "<sandbox tools>", "exec", dont_inherit=True), globals())
        del globals()["_records"]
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
