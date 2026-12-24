from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

import agent.execute.sandbox as sb
from agent.execute.sandbox import run_sandboxed
from test_sandbox_program import _dir_link, _ok, _run, copy_mode, either_mode, link_mode, work  # noqa: F401

DATE = 1_000_000_000
BY_NUMBER = pytest.mark.skipif(os.chmod not in os.supports_fd or os.chmod not in os.supports_dir_fd,
                               reason="this system changes files by name only")


def _links_work(tmp: Path) -> bool:
    try:
        os.symlink(tmp, tmp / "probe")
    except OSError:
        return False
    os.unlink(tmp / "probe")
    return True


@pytest.fixture
def real_links(tmp_path_factory):
    if not _links_work(tmp_path_factory.mktemp("links")):
        pytest.skip("this PC may not make links")


@pytest.fixture
def other(tmp_path):
    d = tmp_path / "other"
    d.mkdir()
    f = d / "f.txt"
    f.write_text("PRIVATE", encoding="utf-8")
    os.chmod(f, 0o600)
    os.utime(f, (DATE, DATE))
    yield f
    os.chmod(f, 0o600)


def _untouched(f):
    s = os.stat(f)
    return s.st_mtime == DATE and bool(s.st_mode & stat.S_IWUSR) and f.read_text(encoding="utf-8") == "PRIVATE"


def _refused(r):
    return r["returncode"] == 1 and "outside scope" in r["stderr"]


# Z51


@pytest.mark.parametrize("act", ["os.chmod({f!r}, 0o400)", "os.utime({f!r}, (1, 1))", "os.utime({d!r}, (1, 1))",
                                 "pathlib.Path({f!r}).touch()", "shutil.copystat('work/a.txt', {f!r})"])
def test_code_cannot_change_the_mode_or_dates_of_a_file_outside(work, other, either_mode, act):  # noqa: F811
    r = _run("import os, pathlib, shutil\n" + act.format(f=str(other), d=str(other.parent)), work)
    assert _refused(r), r
    assert _untouched(other)


def test_code_cannot_change_them_through_a_link(work, other, link_mode):  # noqa: F811
    _dir_link(other.parent, work / "gate")
    assert _refused(_run("import os\nos.chmod('work/gate/f.txt', 0o400)", work))
    assert _refused(_run("import os\nos.utime('work/gate/f.txt', (1, 1))", work))
    assert _refused(_run("import os\nos.utime('work/gate', (1, 1))", work))
    assert _untouched(other)


@pytest.mark.skipif(os.utime not in os.supports_follow_symlinks, reason="this system changes what a link points to, not the link")
def test_code_cannot_change_a_link_that_lies_outside(work, tmp_path, real_links):  # noqa: F811
    os.symlink(work / "a.txt", tmp_path / "to_a")
    before = os.lstat(tmp_path / "to_a").st_mtime
    r = _run(f"import os\nos.utime({str(tmp_path / 'to_a')!r}, (1, 1), follow_symlinks=False)", work)
    assert _refused(r) and os.lstat(tmp_path / "to_a").st_mtime == before, r


@BY_NUMBER
@pytest.mark.parametrize("act", ["os.fchmod(os.open({f!r}, os.O_RDONLY), 0o400)", "os.chmod(os.open({f!r}, os.O_RDONLY), 0o400)",
                                 "os.utime(os.open({f!r}, os.O_RDONLY), (1, 1))",
                                 "os.chown(os.open({f!r}, os.O_RDONLY), -1, os.getgid())",
                                 "os.chmod('f.txt', 0o400, dir_fd=os.open({d!r}, os.O_RDONLY))",
                                 "os.utime('f.txt', (1, 1), dir_fd=os.open({d!r}, os.O_RDONLY))",
                                 "os.remove('f.txt', dir_fd=os.open({d!r}, os.O_RDONLY))",
                                 "os.mkdir('made', dir_fd=os.open({d!r}, os.O_RDONLY))",
                                 "os.open('made', os.O_WRONLY | os.O_CREAT, dir_fd=os.open({d!r}, os.O_RDONLY))",
                                 "__import__('posix').open('made', os.O_WRONLY | os.O_CREAT, dir_fd=os.open({d!r}, os.O_RDONLY))",
                                 "os.rename('f.txt', 'g.txt', src_dir_fd=os.open({d!r}, os.O_RDONLY), dst_dir_fd=os.open({d!r}, os.O_RDONLY))",
                                 "os.symlink('x', 'made', dir_fd=os.open({d!r}, os.O_RDONLY))"])
def test_an_open_file_or_folder_is_no_way_around(work, other, act):  # noqa: F811
    r = _run("import os\n" + act.format(f=str(other), d=str(other.parent)), work, allow_reads=True)
    assert _refused(r), r
    assert _untouched(other) and [p.name for p in other.parent.iterdir()] == ["f.txt"]


@BY_NUMBER
def test_an_open_file_or_folder_in_the_scope_can_still_be_changed(work, either_mode):  # noqa: F811
    _ok(_run("import os, shutil\nd = os.open('work', os.O_RDONLY)\nos.chmod('a.txt', 0o600, dir_fd=d)\n"
             "f = os.open('work/a.txt', os.O_RDONLY)\nos.fchmod(f, 0o600)\nos.utime(f, (1, 1))\nos.mkdir('made', dir_fd=d)\n"
             "os.close(os.open('n.txt', os.O_WRONLY | os.O_CREAT, 0o600, dir_fd=d))\n"
             "os.rmdir('made', dir_fd=d)\nshutil.rmtree('work/sub')\nos.symlink('a.txt', 'l', dir_fd=d)\nos.remove('l', dir_fd=d)", work))
    assert not (work / "sub").exists()


def test_the_mode_and_dates_of_a_file_in_the_scope_can_still_be_changed(work, either_mode):  # noqa: F811
    _ok(_run("import os, pathlib, shutil, tempfile\nos.chmod('work/a.txt', 0o600)\nos.utime('work/a.txt', (1, 1))\nos.utime('work')\n"
             "pathlib.Path('work/a.txt').touch()\nshutil.copy2('work/a.txt', 'work/c.txt')\nshutil.copytree('work', 'copy')\n"
             "with tempfile.TemporaryDirectory() as d: os.chmod(d, 0o700)", work))
    assert (work / "c.txt").exists()


def test_a_protected_file_in_the_scope_keeps_its_mode(work, either_mode):  # noqa: F811
    (work / ".env").write_text("K=V", encoding="utf-8")
    r = _run("import os\nos.chmod('work/.env', 0o400)", work, protected_paths=[str(work / ".env")])
    assert r["returncode"] == 1, r
    assert os.stat(work / ".env").st_mode & stat.S_IWUSR


def test_another_name_of_a_file_outside_is_refused_like_a_write(work, other, link_mode):  # noqa: F811
    os.link(other, work / "twin.txt")
    r = _run("import os\nos.utime('work/twin.txt', (1, 1))", work, protected_paths=[str(work.parent / "state")])
    assert r["returncode"] == 1 and "PermissionError" in r["stderr"], r
    assert _untouched(other)


# Z52


def test_an_empty_folder_made_by_code_is_kept(work, either_mode):  # noqa: F811
    _ok(_run("import os\nos.makedirs('work/out/logs')\nos.mkdir('work/sub/deep')", work))
    assert (work / "out" / "logs").is_dir() and (work / "sub" / "deep").is_dir()


def test_a_renamed_empty_folder_leaves_only_the_new_name(work, either_mode):  # noqa: F811
    (work / "old").mkdir()
    _ok(_run("import os\nos.rename('work/old', 'work/new')", work))
    assert (work / "new").is_dir() and not (work / "old").exists()


def test_a_missing_scope_that_becomes_an_empty_folder_is_made(tmp_path, either_mode):  # noqa: F811
    out = tmp_path / "v1.2"
    _ok(run_sandboxed("import os\nos.mkdir('v1.2')", [(str(out), "v1.2")], timeout_s=60))
    assert out.is_dir()


def test_a_folder_a_person_removed_meanwhile_does_not_come_back(work, copy_mode):  # noqa: F811
    (work / "old").mkdir()
    entry = sb.link_into(str(work.parent / "box"), str(work))
    (work / "old").rmdir()
    sb._copy_back([entry])
    assert not (work / "old").exists()


def test_a_new_folder_is_not_made_through_a_link(work, tmp_path, copy_mode):  # noqa: F811
    (tmp_path / "far").mkdir()
    _dir_link(tmp_path / "far", work / "gate")
    r = _ok(_run("import os\nos.makedirs('work/gate/made')", work))
    assert list((tmp_path / "far").iterdir()) == []
    assert any("gate" in n and "made" in n for n in r["notes"]), r["notes"]


def test_a_folder_that_cannot_be_made_is_named(work, copy_mode, monkeypatch):  # noqa: F811
    entry = sb.link_into(str(work.parent / "box"), str(work))
    (Path(entry["dest"]) / "new").mkdir()
    (work / "new").write_text("a person's file", encoding="utf-8")
    notes = []
    sb._copy_back([entry], notes=notes)
    assert (work / "new").is_file() and any("new" in n for n in notes), notes


def test_the_folders_pytest_makes_for_itself_stay_out_of_the_project(ctx, task, tmp_path, workspace):
    from agent.execute.codeact import run_code_action
    from agent.execute.command import to_program
    from agent.kernel.tasks import create_task
    from agent.kernel.types import Budget, TaskContract

    (workspace / "test_x.py").write_text("def test_it(tmp_path):\n    (tmp_path / 'empty').mkdir()\n", encoding="utf-8")
    t = create_task(ctx.conn, ctx.log, TaskContract(goal="g", artifact_scope=["."]), Budget(usd=1, seconds=60))
    before = {p for p in tmp_path.rglob("*") if p.is_dir()}
    r = run_code_action(ctx, t, to_program("pytest work/test_x.py -q")[0], timeout_s=60, live_tools=False)
    assert r["ok"], r
    assert {p for p in tmp_path.rglob("*") if p.is_dir()} == before


# Z53


@pytest.mark.skipif(os.name != "nt", reason="Windows locks a file that is open without sharing")
@pytest.mark.parametrize("scope", ["work", "work/a.txt"])
def test_a_locked_file_does_not_stop_the_run(work, copy_mode, scope):  # noqa: F811
    import msvcrt

    with open(work / "a.txt", "r+b") as fh:
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        try:
            r = _ok(run_sandboxed("import os\nprint(os.path.exists('work/a.txt'), os.path.exists('work/sub/b.txt'))",
                                  [(str(work.parent / scope), scope)], timeout_s=60))
        finally:
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
    assert r["stdout"].split() == ["False", str(scope == "work")]
    assert any("a.txt" in n and "could not be read" in n for n in r["notes"]), r["notes"]
    assert (work / "a.txt").read_text(encoding="utf-8") == "alpha"


@pytest.fixture
def unreadable(monkeypatch):
    real = sb.shutil.copy2

    def go(path):
        def copy2(a, b, **k):
            if Path(a) == path:
                Path(b).write_text("al", encoding="utf-8")
                raise PermissionError(13, "in use by another program")
            return real(a, b, **k)
        monkeypatch.setattr(sb.shutil, "copy2", copy2)
        monkeypatch.setitem(sb.shutil.copytree.__kwdefaults__ or {}, "copy_function", copy2)
        monkeypatch.setattr(sb.shutil.copytree, "__defaults__",
                            tuple(copy2 if d is real else d for d in sb.shutil.copytree.__defaults__))
    return go


@pytest.mark.parametrize("scope", ["work", "work/a.txt"])
def test_a_file_that_cannot_be_read_is_left_out_whole_and_what_code_writes_there_is_not_lost_in_silence(
        work, copy_mode, unreadable, scope):  # noqa: F811
    unreadable(work / "a.txt")
    r = _ok(run_sandboxed("import os\nprint(os.path.exists('work/a.txt'))\nopen('work/a.txt', 'w').write('new')",
                          [(str(work.parent / scope), scope)], timeout_s=60))
    assert r["stdout"].strip() == "False"
    assert (work / "a.txt").read_text(encoding="utf-8") == "alpha"
    assert any("a.txt" in n and "could not be read" in n for n in r["notes"]), r["notes"]
    assert any("a.txt" in n and "not copied back" in n for n in r["notes"]), r["notes"]


def test_nothing_is_deleted_because_it_could_not_be_read(work, copy_mode, unreadable):  # noqa: F811
    unreadable(work / "a.txt")
    _ok(_run("import os\nos.remove('work/sub/b.txt')", work))
    assert (work / "a.txt").exists() and not (work / "sub" / "b.txt").exists()


# Z54


def test_saving_over_a_scope_that_is_one_file_changes_the_real_file(work):  # noqa: F811
    _ok(run_sandboxed("import os\nopen('new', 'w').write('saved')\nos.replace('new', 'work/a.txt')",
                      [(str(work / "a.txt"), "work/a.txt")], timeout_s=60))
    assert (work / "a.txt").read_text(encoding="utf-8") == "saved" and not (work / "a.txt").is_symlink()


def test_deleting_a_scope_that_is_one_file_deletes_the_real_file(work):  # noqa: F811
    _ok(run_sandboxed("import os\nos.remove('work/a.txt')", [(str(work / "a.txt"), "work/a.txt")], timeout_s=60))
    assert not (work / "a.txt").exists()


def test_a_scope_that_is_a_link_to_one_file_keeps_the_link(work, tmp_path, real_links):  # noqa: F811
    os.symlink(work / "a.txt", tmp_path / "to_a")
    _ok(run_sandboxed("import os\nopen('new', 'w').write('saved')\nos.replace('new', 'to_a')", [(str(tmp_path / "to_a"), "to_a")], timeout_s=60))
    assert (tmp_path / "to_a").is_symlink() and (work / "a.txt").read_text(encoding="utf-8") == "saved"


@pytest.mark.parametrize("name,body", [("test_a.py", "def test_a():\n    assert False\n"), ("verify.py", None)])
def test_a_check_does_not_pass_without_the_files_it_could_not_read(work, copy_mode, unreadable, name, body):  # noqa: F811
    from agent.assure.verifiers import PytestVerifier, VerifyProgramVerifier
    from agent.kernel.types import TaskContract

    (work / "test_ok.py").write_text("def test_ok():\n    pass\n", encoding="utf-8")
    (work / "verify.py").write_text("def check():\n    return True, 1.0\n", encoding="utf-8")
    unreadable(work / name if body else work / "a.txt")
    if body:
        (work / name).write_text(body, encoding="utf-8")
    r = (PytestVerifier if body else VerifyProgramVerifier)().check("", TaskContract(goal="g", artifact_scope=["work"]), root=str(work.parent))
    assert not r.passed and "could not be read" in r.observation, r.observation
