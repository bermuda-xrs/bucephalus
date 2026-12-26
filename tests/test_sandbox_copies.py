from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

import agent.execute.sandbox as sb
from test_sandbox_program import _ok, _run, copy_mode, work  # noqa: F401

UNIT = ("", "-wal", "-journal")
HOLD = """
import sqlite3, sys
c = sqlite3.connect(sys.argv[1], isolation_level=None)
c.execute('pragma journal_mode=' + sys.argv[2])
c.execute('pragma wal_autocheckpoint=0')
c.execute("insert into t values ('by a person')")
print('ready', flush=True)
sys.stdin.read()
"""


def _make(path, mode="delete"):
    c = sqlite3.connect(path)
    c.execute(f"pragma journal_mode={mode}")
    c.execute("create table t(v)")
    c.execute("insert into t values ('first')")
    c.commit()
    c.close()


def _rows(path):
    c = sqlite3.connect(path)
    try:
        assert c.execute("pragma integrity_check").fetchall() == [("ok",)]
        return [v for v, in c.execute("select v from t")]
    finally:
        c.close()


def _bytes(path):
    return {s: Path(str(path) + s).read_bytes() for s in UNIT if os.path.exists(str(path) + s)}


@pytest.fixture
def db(work):  # noqa: F811
    _make(work / "app.db")
    return work / "app.db"


@pytest.fixture
def held(db):
    started = []

    def go(mode):
        p = subprocess.Popen([sys.executable, "-c", HOLD, str(db), mode], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        started.append(p)
        assert p.stdout.readline().strip() == "ready"

        def close():
            p.communicate("")
        return close
    yield go
    for p in started:
        if p.poll() is None:
            p.communicate("")


ADD = "import sqlite3\nc = sqlite3.connect('work/app.db')\nc.execute(\"insert into t values ('by the program')\")\nc.commit()\nc.close()"
MODES = ["wal", pytest.param("delete", marks=pytest.mark.skipif(os.name != "nt", reason="only Windows shows an idle one"))]


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("act", [ADD, "import os\nos.remove('work/app.db')", "import os\nos.rename('work/app.db', 'work/new.db')"])
def test_a_database_that_another_program_has_open_stays_as_it_is(work, db, held, copy_mode, mode, act):  # noqa: F811
    close = held(mode)
    before = _bytes(db)
    r = _ok(_run(act, work))
    assert _bytes(db) == before
    close()
    assert _rows(db) == ["first", "by a person"]
    assert any("app.db" in n and "open in another program" in n for n in r["notes"]), r["notes"]
    assert str(db) not in r["changed_files"]


@pytest.mark.parametrize("act", ["change", "delete"])
def test_rows_that_came_only_into_the_wal_outside_are_kept(work, db, copy_mode, act):  # noqa: F811
    _make(work / "wal.db", "wal")
    db = work / "wal.db"
    entry = sb.link_into(str(work.parent / "box"), str(work))
    main = db.read_bytes()
    c = sqlite3.connect(db, isolation_level=None)
    c.execute("pragma wal_autocheckpoint=0")
    c.execute("insert into t values ('by a person')")
    wal = Path(str(db) + "-wal").read_bytes()
    c.close()
    db.write_bytes(main)
    Path(str(db) + "-wal").write_bytes(wal)
    inside = Path(entry["dest"]) / "wal.db"
    if act == "delete":
        inside.unlink()
    else:
        with sqlite3.connect(inside) as c:
            c.execute("insert into t values ('by the program')")
        c.close()
    kept = []
    assert sb._copy_back([entry], kept) == [] and kept == [str(db)]
    assert _bytes(db) == {"": main, "-wal": wal}
    assert _rows(db) == ["first", "by a person"]


def test_a_journal_that_came_outside_is_kept_with_its_database(work, db, copy_mode):  # noqa: F811
    entry = sb.link_into(str(work.parent / "box"), str(work))
    Path(str(db) + "-journal").write_bytes(bytes.fromhex("d9d505f920a163d7") + bytes(504))
    before = _bytes(db)
    with sqlite3.connect(Path(entry["dest"]) / "app.db") as c:
        c.execute("insert into t values ('by the program')")
    c.close()
    kept = []
    assert sb._copy_back([entry], kept) == [] and kept == [str(db)]
    assert _bytes(db) == before


@pytest.mark.parametrize("fails", UNIT[:2])
def test_a_database_is_whole_after_a_failure_halfway(work, db, copy_mode, monkeypatch, fails):  # noqa: F811
    c = sqlite3.connect(db, isolation_level=None)
    c.execute("pragma journal_mode=wal")
    c.execute("pragma wal_autocheckpoint=0")
    c.execute("insert into t values ('by a person')")
    before = _bytes(db)
    c.close()
    for s, data in before.items():
        Path(str(db) + s).write_bytes(data)
    entry = sb.link_into(str(work.parent / "box"), str(work))
    inside = Path(entry["dest"]) / "app.db"
    c = sqlite3.connect(inside, isolation_level=None)
    c.execute("pragma wal_autocheckpoint=0")
    c.execute("insert into t values ('by the program')")
    c.execute("pragma wal_checkpoint")
    c.execute("insert into t values ('again')")
    names = set(os.listdir(work))
    real = sb.shutil.copy2

    def full(a, b, **k):
        if Path(b) == Path(str(db) + fails):
            Path(b).write_bytes(b"half")
            raise OSError(28, "no space left")
        return real(a, b, **k)

    monkeypatch.setattr(sb.shutil, "copy2", full)
    notes = []
    try:
        assert sb._copy_back([entry], [], notes) == []
    finally:
        c.close()
    assert _bytes(db) == before and set(os.listdir(work)) == names
    assert any("app.db" in n and "no space left" in n for n in notes), notes
    assert _rows(db) == ["first", "by a person"]


def test_when_it_cannot_be_put_back_either_the_note_says_where_it_is(work, db, copy_mode, monkeypatch):  # noqa: F811
    entry = sb.link_into(str(work.parent / "box"), str(work))
    with sqlite3.connect(Path(entry["dest"]) / "app.db") as c:
        c.execute("insert into t values ('by the program')")
    c.close()
    before, real = db.read_bytes(), sb.shutil.copy2

    def full(a, b, **k):
        if Path(b) == db:
            raise OSError(28, "no space left")
        return real(a, b, **k)

    def stuck(*a):
        raise PermissionError(13, "refused")

    monkeypatch.setattr(sb.shutil, "copy2", full)
    monkeypatch.setattr(sb.os, "replace", stuck)
    notes = []
    sb._copy_back([entry], [], notes)
    saved, = work.glob("app.db.before-*")
    assert saved.read_bytes() == before and any(saved.name.removeprefix("app.db") in n for n in notes), notes


@pytest.mark.parametrize("mode", ["wal", "delete"])
def test_a_database_that_nobody_uses_is_written_back(work, copy_mode, mode):  # noqa: F811
    _make(work / "app.db", mode)
    names = {p.name for p in work.iterdir()}
    r = _ok(_run(ADD, work))
    assert _rows(work / "app.db") == ["first", "by the program"]
    assert r["changed_files"] == [str(work / "app.db")] and {p.name for p in work.iterdir()} == names


def test_a_database_that_nobody_uses_can_be_deleted_or_renamed(work, db, copy_mode):  # noqa: F811
    _make(work / "old.db", "wal")
    _ok(_run("import os\nos.remove('work/old.db')\nos.rename('work/app.db', 'work/new.db')", work))
    assert not (work / "old.db").exists() and not db.exists() and _rows(work / "new.db") == ["first"]


def test_files_that_only_look_like_a_database_by_name_go_with_their_names(work, copy_mode):  # noqa: F811
    for n in ("x", "x-journal", "x-shm", "y", "y-journal"):
        (work / n).write_text(n, encoding="utf-8")
    _ok(_run("import os\nos.remove('work/x')\nos.remove('work/x-shm')\nos.remove('work/y')\nos.remove('work/y-journal')", work))
    assert sorted(p.name for p in work.iterdir() if p.name[0] in "xy") == ["x-journal"]


COUNT = """
import os, sys
from pathlib import Path
import agent.execute.sandbox as sb
def no(*a, **k): raise OSError('no')
os.symlink = no
seen = []
def look(event, args):
    if event == 'open' and isinstance(args[0], (str, os.PathLike)) and str(args[0]).startswith(sys.argv[2]) and not (args[2] or 0) & (os.O_WRONLY | os.O_RDWR):
        seen.append(args[0])
sys.addaudithook(look)
entry = sb.link_into(sys.argv[2], sys.argv[1])
print(len(seen), len(entry['before']))
sb._copy_back([entry])
print(len(seen), len(set(map(str, seen))))
"""


def test_each_copied_file_is_read_once_in_a_run(work, tmp_path):  # noqa: F811
    for i in range(20):
        (work / f"n{i}.txt").write_text(str(i), encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(Path(sb.__file__).parents[2])}
    r = subprocess.run([sys.executable, "-c", COUNT, str(work), str(tmp_path / "box")], capture_output=True, text=True, timeout=60, env=env)
    assert r.stdout.split() == ["0", "22", "22", "22"], r


def test_what_the_program_was_given_is_known_byte_for_byte(work, copy_mode):  # noqa: F811
    import hashlib

    (work / "empty").write_bytes(b"")
    (work / "big.bin").write_bytes(os.urandom(3_000_001))
    entry = sb.link_into(str(work.parent / "box"), str(work))
    there = [p for p in Path(entry["dest"]).rglob("*") if p.is_file()]
    assert entry["before"] == {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in there} and len(there) == 4
    for p in there:
        out = work / p.relative_to(entry["dest"])
        assert p.read_bytes() == out.read_bytes() and p.stat().st_mtime_ns == out.stat().st_mtime_ns


def test_the_folders_of_the_copy_keep_their_dates(work, copy_mode):  # noqa: F811
    os.utime(work / "sub", (1_000_000_000, 1_000_000_000))
    entry = sb.link_into(str(work.parent / "box"), str(work))
    assert (Path(entry["dest"]) / "sub").stat().st_mtime == 1_000_000_000


def test_a_change_that_keeps_the_size_and_the_date_still_comes_back(work, copy_mode):  # noqa: F811
    _ok(_run("import os\ns = os.stat('work/a.txt')\nopen('work/a.txt', 'w').write('ALPHA')\n"
             "os.utime('work/a.txt', ns=(s.st_atime_ns, s.st_mtime_ns))", work))
    assert (work / "a.txt").read_text(encoding="utf-8") == "ALPHA"
