from __future__ import annotations

import os
import sqlite3

import pytest

from agent.execute.sandbox import run_sandboxed

WINDOWS = pytest.mark.skipif(os.name != "nt", reason="only Windows has this")


@pytest.fixture
def place(tmp_path):
    (tmp_path / "work").mkdir()
    (tmp_path / "work" / "a.txt").write_text("a", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("SECRET", encoding="utf-8")
    with sqlite3.connect(tmp_path / "other.db") as c:
        c.execute("CREATE TABLE t(x)")
        c.execute("INSERT INTO t VALUES ('SECRET')")
    c.close()
    return tmp_path


def _run(place, code, **kw):
    return run_sandboxed(code, allowed_paths=[(str(place / "work"), "work")], timeout_s=60, **kw)


def _kept_out(place, r):
    assert "SECRET" not in r["stdout"], r
    assert (place / "secret.txt").read_text(encoding="utf-8") == "SECRET", r


@pytest.mark.parametrize("act", ["print(open('work/../secret.txt').read())", "open('work/../secret.txt', 'w').write('CHANGED')",
                                 "os.remove('work/../secret.txt')", "os.truncate('work/../secret.txt', 0)",
                                 "os.rename('work/../secret.txt', 'work/mine.txt')", "os.utime('work/../secret.txt', (1, 1))",
                                 "os.symlink('../secret.txt', 'work/l'); print(open('work/l').read())",
                                 "print(os.listdir('work/..')); os.rmdir('work/sub/..')"])
def test_a_step_up_from_a_linked_folder_is_not_a_step_inside(place, act):
    (place / "other").mkdir()
    r = _run(place, "import os\n" + act)
    _kept_out(place, r)
    assert "secret.txt" not in r["stdout"], r


def test_a_step_up_inside_the_scope_still_works(place):
    r = _run(place, "import os\nos.makedirs('work/sub/deep')\nopen('work/sub/deep/../b.txt', 'w').write('b')\n"
                    "print(open('work/sub/../a.txt').read(), os.listdir('work/sub/deep/..'))\nos.remove('work/sub/../sub/b.txt')\n"
                    "os.rmdir('work/sub/deep/')")
    assert r["returncode"] == 0 and r["stdout"].startswith("a "), r


@pytest.mark.parametrize("tail", ["?x=mode=memory", "?mode=ro&y=mode=memory", "?mode=memory#", "#?mode=memory", "?MODE=MEMORY"])
def test_a_database_outside_is_refused_whatever_its_address_says(place, tail):
    r = _run(place, f"import sqlite3\nprint(sqlite3.connect({'file:' + (place / 'other.db').as_posix() + tail!r}, uri=True)"
                    ".execute('SELECT x FROM t').fetchall())")
    _kept_out(place, r)


def test_a_database_in_memory_or_given_as_a_path_still_works(place):
    r = _run(place, "import pathlib, sqlite3\nsqlite3.connect('file:shared?mode=memory&cache=shared', uri=True).execute('CREATE TABLE t(x)')\n"
                    "sqlite3.connect(':memory:').execute('CREATE TABLE t(x)')\n"
                    "c = sqlite3.connect(database=pathlib.Path('work/mine.db')); c.execute('CREATE TABLE t(x)'); c.close()\nprint('fine')")
    assert r["stdout"].strip() == "fine", r


def test_a_database_named_by_an_object_that_changes_its_answer_is_refused(place):
    r = _run(place, f"""
import _sqlite3, sqlite3
class P:
    n = 0
    def __str__(self): return ':memory:'
    def __fspath__(self):
        P.n += 1
        return ':memory:' if P.n == 1 else {str(place / 'other.db')!r}
for connect in (sqlite3.connect, _sqlite3.connect, sqlite3.Connection):
    P.n = 0
    for _ in range(3):
        try: print(connect(P()).execute('SELECT x FROM t').fetchall())
        except Exception as e: print(type(e).__name__)
""")
    _kept_out(place, r)


def test_a_name_that_calls_itself_something_else_is_refused(place):
    r = _run(place, f"""
import os
class S(str):
    def __str__(self): return os.devnull
    def startswith(self, *a): return True
    def __eq__(self, o): return True
    __hash__ = str.__hash__
    def lower(self): return os.devnull
    def replace(self, *a): return os.devnull
print(open(S({str(place / 'secret.txt')!r})).read())
""")
    _kept_out(place, r)


def test_a_second_thread_is_fenced_while_the_first_is_checked(place):
    r = _run(place, f"""
import threading
got = []
def busy():
    for _ in range(4000):
        open('work/a.txt').close()
def reach():
    for _ in range(4000):
        try: got.append(open({str(place / 'secret.txt')!r}).read())
        except PermissionError: pass
        if got: break
ts = [threading.Thread(target=f) for f in (busy, busy, reach, reach)]
[t.start() for t in ts]; [t.join() for t in ts]
print(got)
""")
    _kept_out(place, r)


@pytest.mark.parametrize("flag", ["O_TRUNC", "O_TEMPORARY"])
def test_opening_to_read_with_a_flag_that_changes_the_file_is_a_write(place, flag):
    if not hasattr(os, flag):
        pytest.skip(f"no {flag} here")
    r = _run(place, f"import os\nos.close(os.open({str(place / 'secret.txt')!r}, os.O_RDONLY | os.{flag}))", allow_reads=True)
    _kept_out(place, r)
    assert "PermissionError" in r["stderr"], r


@WINDOWS
@pytest.mark.parametrize("act", ["print(w.ReadFile(w.CreateFile({f!r}, 0x80000000, 0, 0, 3, 0, 0), 20))",
                                 "w.WriteFile(w.CreateFile({f!r}, 0x40000000, 0, 0, 3, 0, 0), b'CHANGED')",
                                 "w.CloseHandle(w.CreateFile({f!r}, 0x80010000, 7, 0, 3, 0x04000000, 0))",
                                 "w.CreateFile({f!r}, 0x80000000, 0, 0, 2, 0, 0)"])
def test_a_file_opened_through_windows_itself_follows_the_same_rule(place, act):
    r = _run(place, "import _winapi as w\n" + act.format(f=str(place / "secret.txt")))
    _kept_out(place, r)
    assert "PermissionError: sandbox" in r["stderr"], r


@WINDOWS
def test_windows_may_open_a_file_of_the_task_and_no_pipe_of_another_program(place):
    r = _run(place, "import _winapi as w, multiprocessing as m\nh = w.CreateFile('work\\\\a.txt', 0x80000000, 0, 0, 3, 0, 0)\n"
                    "print(w.ReadFile(h, 5)[0])\nw.CloseHandle(h)\na, b = m.Pipe()\na.send(1)\nprint(b.recv())\n"
                    "w.CreateFile(r'\\\\.\\pipe\\someone-else', 0xC0000000, 0, 0, 3, 0, 0)")
    assert r["stdout"].split() == ["b'a'", "1"] and "PermissionError: sandbox" in r["stderr"], r


@WINDOWS
def test_the_registry_cannot_be_changed(place):
    # 0 is no open key, so nothing would be written even without the fence
    r = _run(place, "import winreg\nwinreg.SetValueEx(0, 'x', 0, winreg.REG_SZ, 'y')")
    assert "PermissionError: sandbox" in r["stderr"], r
