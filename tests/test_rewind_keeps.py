from __future__ import annotations

import argparse
import json
import os
import subprocess
from contextlib import contextmanager

import pytest

from agent.execute import shadow
from agent.execute.diffview import task_diffs
from agent.execute.loop import run_task
from agent.execute.rewind import RewindError, list_checkpoints, rewind, undo
from agent.execute.shadow import ShadowRepo, ShadowUnavailable
from agent.kernel.asks import decide

pytestmark = pytest.mark.skipif(not shadow.git_available(), reason="git is not installed")

FINAL = '<final>{"answer": "ok"}</final>'


def _write(content, path="work/a.txt"):
    return '<action tool="write_file">' + json.dumps({"path": path, "content": content}) + "</action>"


@pytest.fixture
def on(ctx):
    ctx.config.mechanisms.shadow_checkpoints = True
    ctx.config.autonomy.approve_scoped_writes = True
    return ctx


@pytest.fixture
def run(on, task, workspace):
    on.backends["cloud"].queue(_write("one"), _write("twotwo"), FINAL)
    run_task(on, task.id)
    return on, task, workspace


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "project"
    (root / "work").mkdir(parents=True)
    return ShadowRepo(tmp_path / "state" / "shadow" / "t1", root, ["work"]), root / "work"


def _read(folder):
    return {p.relative_to(folder).as_posix(): p.read_text(encoding="utf-8") for p in sorted(folder.rglob("*"))
            if p.is_file() and ".git" not in p.parts}


def _put(folder, **files):
    for name, text in files.items():
        (folder / f"{name}.txt").write_text(text, encoding="utf-8")


def _project(folder):
    folder.mkdir(exist_ok=True)

    def git(*args):
        return subprocess.run(["git", "-C", str(folder), "-c", "user.name=a", "-c", "user.email=a@b", *args],
                              check=True, capture_output=True, text=True).stdout

    git("init", "-q")
    return git


@contextmanager
def _unreadable(path):
    if os.name != "nt":
        if os.geteuid() == 0:
            pytest.skip("root reads every file")
        path.chmod(0)
        try:
            yield
        finally:
            path.chmod(0o600)
        return
    import ctypes

    k = ctypes.windll.kernel32
    k.CreateFileW.restype = ctypes.c_void_p
    h = k.CreateFileW(str(path), 0x80000000, 0, None, 3, 0, None)
    try:
        yield
    finally:
        k.CloseHandle(ctypes.c_void_p(h))


@contextmanager
def _counted(monkeypatch):
    calls, real = [], subprocess.run

    def counting(cmd, *a, **kw):
        calls.append(cmd)
        return real(cmd, *a, **kw)

    with monkeypatch.context() as m:
        m.setattr(subprocess, "run", counting)
        yield calls


@contextmanager
def _slow(monkeypatch):
    real = subprocess.run

    def killed(cmd, *a, **kw):
        if not {"add", "update-index"} & set(cmd):
            return real(cmd, *a, **kw)
        index = (kw.get("env") or {}).get("GIT_INDEX_FILE") or os.path.join(cmd[cmd.index("--git-dir") + 1], "index")
        with open(index + ".lock", "w"):
            pass
        raise subprocess.TimeoutExpired(cmd, kw.get("timeout"))

    with monkeypatch.context() as m:
        m.setattr(subprocess, "run", killed)
        yield


# ---- an undo after later work

def test_an_undo_keeps_the_work_done_after_the_rewind(run):
    ctx, task, ws = run
    rewind(ctx, task.id, step=0, what="code")
    _put(ws, mine="a new file", a="an edit")
    assert undo(ctx, task.id)["undo"]
    assert _read(ws) == {"a.txt": "twotwo"}
    undo(ctx, task.id)
    assert _read(ws) == {"a.txt": "an edit", "mine.txt": "a new file"}
    undo(ctx, task.id)
    assert _read(ws) == {"a.txt": "twotwo"}, "each undo takes back the one before it, and loses nothing"


def test_a_rewind_of_the_conversation_does_not_hide_the_undo_of_the_files(run):
    ctx, task, ws = run
    rewind(ctx, task.id, step=0, what="code")
    rewind(ctx, task.id, step=1, what="conversation")
    undo(ctx, task.id)
    assert _read(ws) == {"a.txt": "twotwo"}


def test_the_command_line_says_how_to_get_the_later_work_back(run, capsys):
    from rich.console import Console

    from agent.cli import build_parser

    ctx, task, ws = run

    def cli(*argv):
        args = build_parser().parse_args(["rewind", task.id, *argv])
        assert args.fn(ctx, args, Console(width=400)) == 0
        return capsys.readouterr().out

    cli("--step", "0", "--what", "code")
    assert "again" not in cli("--undo"), "nothing was done in between"
    cli("--step", "0", "--what", "code")
    _put(ws, mine="a new file")
    assert "rewind --undo again" in cli("--undo")


def test_a_rewind_that_stops_half_way_can_be_undone(run, monkeypatch):
    ctx, task, ws = run
    _put(ws, b="mine")
    with monkeypatch.context() as m:
        real = ShadowRepo._git  # noqa: SLF001

        def stops(self, *args, **kw):
            if "checkout-index" in args:
                raise ShadowUnavailable("git checkout-index failed: disk full")
            return real(self, *args, **kw)

        m.setattr(ShadowRepo, "_git", stops)
        with pytest.raises(RewindError, match="disk full.*--undo"):
            rewind(ctx, task.id, step=1, what="code")
    undo(ctx, task.id)
    assert _read(ws) == {"a.txt": "twotwo", "b.txt": "mine"}


# ---- a project with its own git repository inside the scope

@pytest.mark.parametrize("where", ["", "proj"])
@pytest.mark.parametrize("committed", [True, False])
def test_the_files_of_a_repository_in_the_scope_are_rewound(repo, where, committed):
    r, work = repo
    proj = work / where
    git = _project(proj)
    _put(proj, a="one", gone="still here")
    (proj / ".gitignore").write_text("*.log\n", encoding="utf-8")
    if committed:
        git("add", "-A")
        git("commit", "-q", "-m", "x")
    before = _read(work)
    sha = r.checkpoint("step 0")
    _put(proj, a="two", new="made later")
    (proj / "gone.txt").unlink()
    (proj / "run.log").write_text("made later too", encoding="utf-8")
    kept = r.restore(sha)
    assert _read(work) == before
    assert kept == [(proj / ".git").relative_to(work.parent).as_posix()], "its history is left alone, and named"
    assert git("log", "--format=%s").split() == ["x"] if committed else (proj / ".git" / "HEAD").exists()


def test_a_checkpoint_of_before_that_holds_a_repository_as_a_link_leaves_its_files(repo):
    r, work = repo
    git = _project(work / "proj")
    _put(work / "proj", a="one")
    git("add", "-A")
    git("commit", "-q", "-m", "x")
    r.ensure()
    r._git("add", "-A", "-f", "--", "work")  # noqa: SLF001 - what version 31 stored
    r._git("commit", "-q", "-m", "step 0")  # noqa: SLF001
    sha = r._git("rev-parse", "HEAD").stdout.strip()  # noqa: SLF001
    _put(work / "proj", a="two", new="n")
    _put(work, o="o")
    assert "work/proj" in r.restore(sha)
    assert _read(work) == {"proj/a.txt": "two", "proj/new.txt": "n"}


# ---- what could not be saved

def test_a_file_that_no_checkpoint_could_read_is_not_deleted(run):
    ctx, task, ws = run
    _put(ws, doc="precious", b="b")
    with _unreadable(ws / "doc.txt"):
        sha = ShadowRepo.for_task(ctx, task).checkpoint("step 9")
    _put(ws, b="changed", late="late")
    kept = ShadowRepo.for_task(ctx, task).restore(sha)
    assert _read(ws) == {"a.txt": "twotwo", "b.txt": "b", "doc.txt": "precious"} and kept == ["work/doc.txt"]


def test_a_file_that_cannot_be_read_at_the_rewind_is_not_replaced(repo):
    r, work = repo
    _put(work, doc="old", b="b")
    sha = r.checkpoint("step 0")
    _put(work, doc="a longer new text", b="changed")
    with _unreadable(work / "doc.txt"):
        kept = r.restore(sha)
    assert _read(work) == {"b.txt": "b", "doc.txt": "a longer new text"} and kept == ["work/doc.txt"]


@pytest.mark.skipif(os.name != "nt", reason="only Windows refuses to delete a file that is open")
def test_files_that_a_program_has_open_are_left_and_named_and_the_rest_is_rewound(repo):
    r, work = repo
    _put(work, a="one", b="one")
    sha = r.checkpoint("step 0")
    _put(work, a="two", b="two", new="new", newer="newer")
    with open(work / "a.txt", encoding="utf-8"), open(work / "new.txt", encoding="utf-8"):
        kept = r.restore(sha)
    assert kept == ["work/a.txt", "work/new.txt"]
    assert _read(work) == {"a.txt": "two", "b.txt": "one", "new.txt": "new"}


def test_a_rewind_says_what_the_checkpoint_did_not_hold_and_is_gone_now(on, task, workspace):
    _put(workspace, doc="precious")
    with _unreadable(workspace / "doc.txt"):
        on.backends["cloud"].queue(_write("one"), FINAL)
        run_task(on, task.id)
    (workspace / "doc.txt").unlink()
    out = rewind(on, task.id, what="code")
    assert out["missing"] == ["work/doc.txt"] and out["kept"] == []


@pytest.mark.parametrize("made", ["before", "after"])
def test_installed_packages_are_not_stored_and_not_deleted(repo, made):
    r, work = repo
    _put(work, a="one")

    def install():
        for folder, name in (("node_modules/left-pad", "index.js"), ("env/Lib", "site.py")):
            (work / folder).mkdir(parents=True)
            (work / folder / name).write_text("installed", encoding="utf-8")
        (work / "env" / "pyvenv.cfg").write_text("home = x", encoding="utf-8")

    if made == "before":
        install()
    sha = r.checkpoint("step 0")
    if made == "after":
        install()
    _put(work, a="two")
    assert not [n for n in r._git("ls-tree", "-r", "--name-only", sha).stdout.split() if "a.txt" not in n]  # noqa: SLF001
    assert sorted(r.restore(sha)) == ["work/env", "work/node_modules"]
    assert _read(work) == {"a.txt": "one", "env/Lib/site.py": "installed", "env/pyvenv.cfg": "home = x",
                           "node_modules/left-pad/index.js": "installed"}


def test_a_folder_that_is_already_stored_stays_stored_when_it_looks_like_installed_packages(repo):
    r, work = repo
    (work / "docs").mkdir()
    _put(work / "docs", a="mine")
    sha = r.checkpoint("step 0")
    (work / "docs" / "pyvenv.cfg").write_text("home = x", encoding="utf-8")
    _put(work / "docs", a="changed")
    assert r.restore(sha) == [] and _read(work) == {"docs/a.txt": "mine"}


def test_a_folder_made_from_a_stored_file_name_with_pattern_characters_is_kept_apart(repo):
    r, work = repo
    (work / "[ab]").mkdir()
    _put(work / "[ab]", x="one")
    _put(work, a="one", b="one")
    sha = r.checkpoint("step 0")
    _put(work, a="two", new="n")
    _put(work / "[ab]", x="two")
    r.restore(sha)
    assert _read(work) == {"[ab]/x.txt": "one", "a.txt": "one", "b.txt": "one"}


def test_a_new_spelling_of_a_name_does_not_cost_the_file(repo):
    r, work = repo
    _put(work, readme="text")
    sha = r.checkpoint("step 0")
    (work / "readme.txt").rename(work / "README.txt")
    later = r.checkpoint("step 1")
    r.restore(sha)
    assert _read(work) == {"readme.txt": "text"}
    r.restore(later)
    assert _read(work) == {"README.txt": "text"}


# ---- a checkpoint that took too long

def test_a_checkpoint_that_was_stopped_does_not_block_the_next(repo, monkeypatch):
    r, work = repo
    _put(work, a="one")
    with _slow(monkeypatch), pytest.raises((ShadowUnavailable, subprocess.TimeoutExpired)):
        r.checkpoint("step 0")
    sha = r.checkpoint("step 1")
    _put(work, a="two")
    r.restore(sha)
    assert _read(work) == {"a.txt": "one"}


def test_locks_that_a_stopped_program_left_do_not_block_a_checkpoint_and_stay(repo):
    r, work = repo
    _put(work, a="one")
    first = r.checkpoint("step 0")
    head = r._git("symbolic-ref", "HEAD").stdout.strip()  # noqa: SLF001
    locks = [r.git_dir / n for n in ("index.lock", "HEAD.lock", f"{head}.lock")]
    for lock in locks:
        lock.touch()
    _put(work, a="two")
    second = r.checkpoint("step 1")
    r.restore(first)
    assert _read(work) == {"a.txt": "one"}
    r.restore(second)
    assert _read(work) == {"a.txt": "two"}
    assert all(lock.exists() for lock in locks), "another git may still hold them"


def test_a_scope_that_needs_more_than_one_try_gets_there(repo, monkeypatch):
    r, work = repo
    for i in range(6):
        _put(work, **{f"f{i}": str(i)})
    monkeypatch.setattr(shadow, "BATCH_FILES", 2)
    real, done = ShadowRepo._git, []  # noqa: SLF001

    def two_then_slow(self, *args, **kw):
        if "--stdin" in args and "--add" in args:
            if len(done) % 3 == 2:
                done.append(0)
                raise shadow.ShadowSlow("git took longer than 120 s")
            done.append(1)
        return real(self, *args, **kw)

    monkeypatch.setattr(ShadowRepo, "_git", two_then_slow)
    with pytest.raises(shadow.ShadowSlow):
        r.checkpoint("step 0")
    monkeypatch.setattr(ShadowRepo, "_git", real)
    held = r._git("ls-files").stdout.split()  # noqa: SLF001
    assert len(held) == 4, "what the first try stored is not stored again"


def test_a_task_says_why_it_has_no_checkpoint_and_stops_trying_after_three(on, task, workspace, monkeypatch):
    _put(workspace, mine="mine")
    on.backends["cloud"].queue(*[_write(str(i)) for i in range(5)], FINAL)
    with _slow(monkeypatch), _counted(monkeypatch) as calls:
        run_task(on, task.id)
    skipped = [e["payload"] for e in on.log.events(task.id, "checkpoint.skipped")]
    assert [s["step"] for s in skipped] == [0, 1, 2, 3, 4]
    assert all("longer than" in s["why"] for s in skipped[:3]) and "3 times" in skipped[3]["why"]
    assert sum("update-index" in c for c in calls) == 3
    with pytest.raises(RewindError, match="no checkpoints.*longer than|no checkpoints.*3 times"):
        rewind(on, task.id)


def test_many_new_files_are_stored_in_few_files_and_come_back_byte_for_byte(repo):
    r, work = repo
    want = {}
    for i in range(150):
        want[f"f{i}.txt"] = [b"", b"x", b"a\r\nb\r\n", b"a\nb\n", b"$Id$\n"][i % 5] + b"%d" % i * (i % 7)
        (work / f"f{i}.txt").write_bytes(want[f"f{i}.txt"])
    sha = r.checkpoint("step 0")
    if shadow._packs():  # noqa: SLF001
        assert sum(p.is_file() for p in (r.git_dir / "objects").rglob("*")) < 60
    for name in want:
        (work / name).write_bytes(b"changed")
    r.restore(sha)
    assert {p.name: p.read_bytes() for p in work.iterdir()} == want


# ---- work that is not needed

def test_a_task_that_only_answers_starts_no_git(on, task, workspace, monkeypatch):
    _put(workspace, a="mine")
    on.backends["cloud"].queue('<action tool="list_dir">{"path": "work"}</action>', FINAL)
    with _counted(monkeypatch) as calls:
        assert run_task(on, task.id).status == "done"
    assert calls == [] and not on.config.resolve_state("shadow").joinpath(task.id).exists()


def test_the_diff_view_needs_no_more_programs_for_more_checkpoints(on, task, workspace, monkeypatch):
    def look():
        with _counted(monkeypatch) as calls:
            got = task_diffs(on, task.id)
        return len(calls), got

    on.config.mechanisms.verify_before_stop = False
    on.backends["cloud"].queue(_write("0\n"), _write("1\n"), FINAL)
    run_task(on, task.id)
    few, _ = look()
    repo = ShadowRepo.for_task(on, task)
    for i in range(2, 8):
        sha = repo.checkpoint(f"step {i}")
        on.log.append(task.id, "checkpoint.shadow", {"step": i, "sha": sha, "artifact": "x", "sha256": "y", "entries": 1})
        if i != 5:
            _put(workspace, a=f"{i}\n")
    many, got = look()
    assert many == few
    assert [d["step"] for d in got] == list(range(8))
    assert [d["files"] for d in got] == [["work/a.txt"]] * 5 + [[]] + [["work/a.txt"]] * 2
    assert "+3" in got[3]["diff"] and "-2" in got[3]["diff"] and got[5]["diff"] == ""


def test_the_diff_view_names_files_as_they_are_and_is_not_misled_by_their_text(repo):
    r, work = repo
    _put(work, a="x\n")
    a = r.checkpoint("step 0")
    (work / "über ein wort.txt").write_text("ä\n", encoding="utf-8")
    (work / "a.txt").rename(work / "moved.txt")
    fake = f"{'0' * 40} {'1' * 40}\n:100644 100644 a b M\twork/fake.txt\n"
    (work / "b.txt").write_bytes(b"one\r" + fake.encode() + fake.encode())
    names, text = r.diffs([(a, r.checkpoint("step 1"))])[0]
    assert sorted(names) == ["work/b.txt", "work/moved.txt", "work/über ein wort.txt"] and "+ä" in text


# ---- the stored conversation

def test_every_step_gives_the_same_context_as_before_and_is_stored_once(on, task, workspace):
    marks = [f"mark-{i}-" + "y" * 400 for i in range(6)]
    for i, m in enumerate(marks):
        _put(workspace, **{f"in{i}": m})
    on.config.limits.max_steps = 30
    script = []
    for i in range(6):
        script += ['<action tool="read_file">' + json.dumps({"path": f"work/in{i}.txt"}) + "</action>", _write(str(i))]
    on.config.mechanisms.verify_before_stop = False
    on.backends["cloud"].queue(*script, FINAL)
    run_task(on, task.id)
    tails = [c["tail"] for c in on.backends["cloud"].calls]
    cps = list_checkpoints(on, task.id)
    assert [c["step"] for c in cps] == [1, 3, 5, 7, 9, 11]
    stored = "".join(r[0] for r in on.conn.execute("SELECT content FROM artifacts WHERE task_id=? AND kind='rewind_seed'", (task.id,)))
    assert [stored.count(m) for m in marks] == [1] * 6
    for c in cps:
        rewind(on, task.id, event=c["event"], what="conversation")
        on.backends["cloud"].queue('<action tool="git_push">{}</action>')
        on.resolve_approval(run_task(on, task.id).approval_id, False)
        now = on.backends["cloud"].calls[-1]["tail"]
        was = tails[c["step"]]
        assert now[:now.index("This task was resumed.")].rsplit("<", 1)[0].strip() in was or now.startswith(was), c["step"]
        assert [m in now for m in marks] == [m in was for m in marks]


def test_a_context_that_version_31_stored_still_loads(run):
    from agent.kernel.events import sha256_hex
    from agent.kernel.types import Taint
    from agent.ledger.artifacts import write_artifact

    ctx, task, _ = run
    full = json.dumps([{"kind": "observation", "content": "an old observation", "artifact_id": None, "taint": "untrusted",
                        "pinned": False, "label": "read_file", "exact_strings": [], "replaces": []}], sort_keys=True)
    aid = write_artifact(ctx.conn, task.id, "rewind_seed", full, Taint.UNTRUSTED, {"entries": 1})
    cp = list_checkpoints(ctx, task.id)[-1]
    ctx.log.append(task.id, "checkpoint.shadow", {"step": 7, "sha": cp["sha"], "artifact": aid, "sha256": sha256_hex(full), "entries": 1})
    rewind(ctx, task.id, step=7, what="conversation")
    ctx.backends["cloud"].queue(_write("three"), FINAL)
    run_task(ctx, task.id)
    assert "an old observation" in ctx.backends["cloud"].calls[-1]["tail"]
    rewind(ctx, task.id, what="conversation")
    ctx.backends["cloud"].queue(FINAL)
    run_task(ctx, task.id)
    assert "an old observation" in ctx.backends["cloud"].calls[-1]["tail"], "a context stored on top of an old one loads too"


@pytest.mark.parametrize("which", ["first", "last"])
def test_a_stored_context_that_was_changed_is_refused(run, which):
    from agent.kernel.integrity import IntegrityError

    ctx, task, _ = run
    order = "ASC" if which == "first" else "DESC"
    ctx.conn.execute("UPDATE artifacts SET content = replace(content, 'taint', 'taunt') WHERE rowid = (SELECT rowid FROM artifacts "
                     f"WHERE task_id=? AND kind='rewind_seed' ORDER BY rowid {order} LIMIT 1)", (task.id,))
    ctx.conn.commit()
    rewind(ctx, task.id, step=1, what="conversation")
    ctx.backends["cloud"].queue(FINAL)
    with pytest.raises(IntegrityError):
        run_task(ctx, task.id)


@pytest.mark.parametrize("edited", [True, False])
def test_an_edit_made_while_a_task_waits_is_saved_before_the_approved_action_runs(on, task, workspace, edited):
    on.config.autonomy.approve_scoped_writes = on.config.autonomy.auto_review = False
    (workspace / "a.txt").write_text("before", encoding="utf-8")
    on.backends["cloud"].queue(_write("from the model"), FINAL)
    assert run_task(on, task.id).status == "paused"
    asked = len(list_checkpoints(on, task.id))
    if edited:
        (workspace / "a.txt").write_text("mine", encoding="utf-8")
    approval = on.conn.execute("SELECT id FROM approvals WHERE task_id=?", (task.id,)).fetchone()[0]
    decide(on.conn, approval, True, "owner")
    run_task(on, task.id)
    assert _read(workspace) == {"a.txt": "from the model"}
    cps = list_checkpoints(on, task.id)
    assert len(cps) == asked + edited, "a second checkpoint only where there is something new to save"
    rewind(on, task.id, event=cps[-1]["event"], what="code")
    assert _read(workspace) == {"a.txt": "mine" if edited else "before"}


def test_the_command_line_says_why_there_are_no_checkpoints(on, task, capsys):
    from rich.console import Console

    from agent.execute.cli import cmd_diff, cmd_rewind

    args = argparse.Namespace(task_id=task.id, step=None, list=True)
    for cmd in (cmd_diff, cmd_rewind):
        cmd(on, args, Console(width=200))
        assert "could not be made" not in capsys.readouterr().out
    on.log.append(task.id, "checkpoint.skipped", {"step": 0, "why": "git took too long"})
    for cmd in (cmd_diff, cmd_rewind):
        cmd(on, args, Console(width=200))
        assert "could not be made (git took too long)" in capsys.readouterr().out
