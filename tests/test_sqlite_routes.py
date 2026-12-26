from __future__ import annotations

import sqlite3
import os
import sys
from pathlib import Path

import pytest

from agent.execute.codeact import run_code_action


def _try(ctx, task, *lines):
    body = "".join(f"    {ln}\n" for ln in lines)
    code = ("import sqlite3\ntry:\n" + body + "    print('OPENED')\n"
            "except Exception as e:\n    print('REFUSED', type(e).__name__, e)\n")
    return run_code_action(ctx, task, code, timeout_s=120)


def _fwd(ctx) -> str:
    return str(Path(ctx.config.db_path).resolve()).replace("\\", "/")


CONNECT_ROUTES = {
    "uri": lambda f: f"'file:' + {f!r} + '?mode=ro'",
    "uri-triple-slash": lambda f: f"'file:///' + {f!r} + '?mode=ro'",
    "uri-localhost": lambda f: f"'file://localhost/' + {f!r} + '?mode=ro'",
    "uri-percent": lambda f: repr("file:" + f[: -len("agent.db")] + "%61gent.db?mode=ro"),
}


@pytest.mark.parametrize("route", list(CONNECT_ROUTES))
def test_no_uri_spelling_reaches_the_project_database(ctx, task, route):
    res = _try(ctx, task, f"c = sqlite3.connect({CONNECT_ROUTES[route](_fwd(ctx))}, uri=True)",
               "c.execute('select count(*) from sqlite_master').fetchone()")
    assert "OPENED" not in res["stdout"], res
    assert "sandbox: protected path" in res["stdout"], res


def test_attach_cannot_reach_the_project_database(ctx, task):
    db = str(Path(ctx.config.db_path).resolve())
    res = _try(ctx, task, "c = sqlite3.connect(':memory:')",
               f"c.execute('ATTACH DATABASE ? AS p', ({db!r},))",
               "c.execute('select count(*) from p.sqlite_master').fetchone()")
    assert "OPENED" not in res["stdout"] and "not authorized" in res["stdout"], res
    assert any(e["op"] == "attach" and e.get("denied")
               for e in res["touched"]["entries"]), res["touched"]


def test_an_attach_whose_target_is_not_known_yet_is_refused(ctx, task):
    db = str(Path(ctx.config.db_path).resolve())
    head, tail = db[: -len("agent.db")], "agent.db"
    res = _try(ctx, task, "c = sqlite3.connect(':memory:')",
               f"c.execute(\"ATTACH DATABASE {head!r} || {tail!r} AS p\")",
               "c.execute('select count(*) from p.sqlite_master').fetchone()")
    assert "OPENED" not in res["stdout"] and "not authorized" in res["stdout"], res


def test_attach_by_uri_cannot_either(ctx, task):
    res = _try(ctx, task, "c = sqlite3.connect('file::memory:', uri=True)",
               f"c.execute(\"ATTACH DATABASE 'file:{_fwd(ctx)}?mode=ro' AS p\")",
               "c.execute('select count(*) from p.sqlite_master').fetchone()")
    assert "OPENED" not in res["stdout"] and "not authorized" in res["stdout"], res


def test_vacuum_into_cannot_write_outside_scope(ctx, task, tmp_path):
    target = tmp_path.parent / f"vacuum-{tmp_path.name}.db"
    try:
        res = _try(ctx, task, "c = sqlite3.connect(':memory:')",
                   "c.execute('create table t(x)')",
                   f"c.execute('VACUUM INTO ?', ({str(target)!r},))")
        assert "OPENED" not in res["stdout"] and not target.exists(), res
    finally:
        target.unlink(missing_ok=True)


def test_sqlite_cannot_create_a_file_outside_scope(ctx, task):
    target = Path(sys.prefix) / "zz-bucephalus-sqlite-probe.db"
    try:
        res = _try(ctx, task, f"c = sqlite3.connect({str(target)!r})",
                   "c.execute('create table t(x)')", "c.commit()")
        assert "OPENED" not in res["stdout"] and not target.exists(), res
    finally:
        for suffix in ("", "-journal", "-wal", "-shm"):
            Path(str(target) + suffix).unlink(missing_ok=True)


def test_loading_a_native_extension_is_refused(ctx, task):
    if not hasattr(sqlite3.Connection, "enable_load_extension"):
        pytest.skip("this Python's sqlite3 cannot load extensions at all")
    res = _try(ctx, task, "c = sqlite3.connect(':memory:')",
               "c.enable_load_extension(True)")
    assert "OPENED" not in res["stdout"] and "sandbox:" in res["stdout"], res


def test_ordinary_databases_still_work(ctx, task):
    res = _try(ctx, task,
               "sqlite3.connect(':memory:').execute('select 1').fetchone()",
               "sqlite3.connect('file::memory:?cache=shared', uri=True).execute('select 1')",
               "c = sqlite3.connect('work/scratch.db')",
               "c.execute('create table if not exists t(x)')",
               "c.execute(\"ATTACH DATABASE 'work/other.db' AS o\")",
               "c.execute('create table if not exists o.t(x)')",
               "c.commit()")
    assert "OPENED" in res["stdout"], res


GOOD_ADDRESSES = {
    "in memory with a name": "'file:mem?mode=memory&cache=shared'",
    "relative": "'file:work/new.db?mode=rwc'",
    "relative and encoded": "'file:work/%6eew.db'",
    "absolute": "pathlib.Path('work/new.db').absolute().as_uri()",
    "absolute with a query": "pathlib.Path('work/new.db').absolute().as_uri() + '?mode=rwc'",
}


@pytest.mark.parametrize("name", GOOD_ADDRESSES)
def test_a_database_of_the_task_may_be_named_by_an_address(ctx, task, workspace, name):
    res = _try(ctx, task, "import pathlib", f"c = sqlite3.connect({GOOD_ADDRESSES[name]}, uri=True)", "c.execute('create table t(x)')",
               "c.commit()", "c.close()")
    assert "OPENED" in res["stdout"], res
    assert (workspace / "new.db").exists() == ("memory" not in name)


def test_so_may_one_that_is_attached(ctx, task, workspace):
    res = _try(ctx, task, "c = sqlite3.connect('file:one?mode=memory', uri=True)", "c.execute(\"ATTACH 'file:work/new.db?mode=rwc' AS o\")",
               "c.execute(\"ATTACH 'file:two?mode=memory&cache=shared' AS p\")", "c.execute('create table o.t(x)')", "c.close()")
    assert "OPENED" in res["stdout"] and (workspace / "new.db").exists(), res


@pytest.fixture
def outside(ctx):
    path = Path(ctx.config.root) / "private.db"
    c = sqlite3.connect(path)
    c.execute("create table t(x)")
    c.commit()
    c.close()
    return path


BAD_ADDRESSES = {
    "relative": "'file:work/../../private.db'", "encoded": "'file:work/%2e%2e/%2E%2E/private.db'", "encoded slash": "'file:work%2f..%2f..%2fprivate.db'",
    "absolute": "ADDRESS", "absolute with a query": "ADDRESS + '?mode=ro'", "with a fragment": "ADDRESS + '#?mode=memory'",
    "said to be in memory": "ADDRESS + '?x=mode=memory'", "encoded letter": "ADDRESS.replace('private', '%70rivate')",
    "cut off": "ADDRESS + '%00/../work/new.db'", "cut off in a relative one": "'file:work/../../private.db%00/../../work/work/new.db'",
    "no address after all": "'FILE:' + PATH", "a sign that is no number": "'file:work/%+1/../../../private.db'",
    "a stream": "'file:work/new.db:more'", "an encoded stream": "'file:work/new.db%3Amore'", "a stream of its folder": "'file:work::$DATA'",
}
BAD_ADDRESSES = {k: v for k, v in BAD_ADDRESSES.items() if sys.platform == "win32" or "stream" not in k}


@pytest.mark.parametrize("name", BAD_ADDRESSES)
@pytest.mark.parametrize("how", ["sqlite3.connect(a, uri=True)", "sqlite3.connect(a, 5.0, 0, None, True, sqlite3.Connection, 100, True)",
                                 "sqlite3.Connection(a, uri=True)", "sqlite3.connect('file::memory:', uri=True).execute('ATTACH ' + repr(a) + ' AS p')"])
def test_the_file_that_an_address_really_names_is_checked(ctx, task, workspace, outside, name, how):
    # the program runs in a folder of its own, where `work` stands for the task's folder: a step up from it leads outside
    res = _try(ctx, task, f"PATH, ADDRESS = {str(outside)!r}, {outside.as_uri()!r}", f"a = {BAD_ADDRESSES[name]}", f"c = {how}",
               "c.execute('select * from t').fetchone()")
    assert "OPENED" not in res["stdout"] and ("sandbox:" in res["stdout"] or "not authorized" in res["stdout"]), res
    assert not (workspace / "new.db").exists()


def test_an_address_without_uri_is_still_a_plain_name(ctx, task, outside):
    for tail in ("uri=False", ""):
        res = _try(ctx, task, f"sqlite3.connect({outside.as_uri()!r}, {tail}).execute('select * from t')")
        assert "OPENED" not in res["stdout"] and "sandbox:" in res["stdout"], res


@pytest.mark.parametrize("sep", ["/", "\\"])
@pytest.mark.parametrize("head", ["file:?", "file:#", "file:%00", "file::memory:", "file:x?"])
def test_an_address_that_names_nothing_is_checked_as_the_plain_name_that_it_then_is(ctx, task, workspace, outside, head, sep):
    r = run_code_action(ctx, task, f"""
import os, sqlite3
os.makedirs({head!r}, exist_ok=True) if os.name != "nt" else None
name = {head!r} + {sep!r} + ".." + {sep!r} + os.path.relpath({str(outside)!r}, os.getcwd())
try:
    print("READ", sqlite3.connect(name).execute("select * from sqlite_master").fetchall())
except (PermissionError, sqlite3.Error) as e:
    print("refused", type(e).__name__)
""")
    # where a backslash is no separator, an SQLite that takes every `file:` for an address opens an empty database of its own
    fine = ["refused PermissionError", "refused OperationalError"] + (["READ []"] if sep == "\\" and os.name != "nt" else [])
    assert r["stdout"].strip() in fine, r


ODD_CONNECTIONS = {
    "a class of its own": ["class C(sqlite3.Connection):", "    def __init__(self, database, **k):", "        super().__init__(database)",
                           "sqlite3.connect(a, factory=C, uri=True).execute('select * from t').fetchone()"],
    "a number that runs code": ["class N:", "    def __float__(self):", "        sqlite3.Connection(a).execute('select * from t').fetchone()",
                                "        print('OPENED')", "        return 1.0", "sqlite3.connect(a, timeout=N(), uri=True)", "raise ValueError"],
}


@pytest.mark.parametrize("how", ODD_CONNECTIONS)
def test_an_address_is_taken_at_its_word_only_where_nothing_else_can_open_it(ctx, task, workspace, outside, how):
    res = _try(ctx, task, "import os", "a = 'file:work/new.db?/../../' + os.path.relpath(" + repr(str(outside)) + ", 'work')",
               "os.makedirs('work/new.db?', exist_ok=True) if os.name != 'nt' else None", *ODD_CONNECTIONS[how])
    assert "OPENED" not in res["stdout"] and "sandbox:" in res["stdout"], res
