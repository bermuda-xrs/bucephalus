from __future__ import annotations

import os
from pathlib import Path

import pytest

import agent.execute.sandbox as sb
from agent.assure.verifiers import PytestVerifier, VerifyProgramVerifier
from agent.execute.codeact import make_tool_handler, run_code_action
from agent.execute.sandbox import run_sandboxed
from agent.kernel.types import TaskContract


SYMLINK = os.symlink


def _dir_link(target, link):
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        SYMLINK(target, link, target_is_directory=True)


@pytest.fixture
def copy_mode(monkeypatch):
    monkeypatch.setattr(os, "symlink", lambda *a, **k: (_ for _ in ()).throw(OSError("no")))


@pytest.fixture
def link_mode(monkeypatch):
    if os.name == "nt":  # a junction needs no rights, so the linked layout is tested here too
        monkeypatch.setattr(os, "symlink", lambda src, dest, **k: _dir_link(src, dest))


@pytest.fixture(params=["copy", "link"])
def either_mode(request):
    request.getfixturevalue(request.param + "_mode")
    return request.param


@pytest.fixture
def work(tmp_path):
    w = tmp_path / "work"
    (w / "sub").mkdir(parents=True)
    (w / "a.txt").write_text("alpha", encoding="utf-8")
    (w / "sub" / "b.txt").write_text("beta", encoding="utf-8")
    return w


def _run(code, *scopes, **kw):
    kw.setdefault("timeout_s", 60)
    return run_sandboxed(code, [str(s) for s in scopes], **kw)


def _ok(r):
    assert r["returncode"] == 0, r
    return r


# B5


def _pytest(root, ctx=None):
    return PytestVerifier(ctx).check("", TaskContract(goal="g", artifact_scope=["work"]), root=str(root))


def _tests(work, body, name="test_it.py"):
    (work / name).write_text(body, encoding="utf-8")


def test_a_test_the_model_wrote_cannot_read_outside_its_folder(work, tmp_path, either_mode):
    (tmp_path / "private.txt").write_text("PRIVATE", encoding="utf-8")
    _tests(work, f"def test_it():\n    assert open({str(tmp_path / 'private.txt')!r}).read() == 'PRIVATE'\n")
    r = _pytest(tmp_path)
    assert not r.passed and "read outside scope" in r.observation


SPAWNS = ("import subprocess, sys\ndef test_it():\n"
          "    p = subprocess.run([sys.executable, '-c', 'print(6 * 7)'], capture_output=True, text=True)\n"
          "    assert p.stdout.strip() == '42'\n")


def test_a_test_the_model_wrote_cannot_start_a_program_and_the_refusal_names_the_setting(work, tmp_path, either_mode):
    _tests(work, SPAWNS)
    r = _pytest(tmp_path)
    assert not r.passed and "starting a process is denied" in r.observation
    assert "sandbox.tests_may_start_programs" in r.observation


def test_the_setting_lets_a_projects_tests_start_programs(ctx, work, tmp_path):
    assert ctx.config.sandbox.tests_may_start_programs is False
    ctx.config.sandbox.tests_may_start_programs = True
    _tests(work, SPAWNS)
    r = ctx.mesh.registry["pytest"].check("", TaskContract(goal="g", artifact_scope=["work"]), root=str(tmp_path))
    assert r.passed, r.observation


def test_multiprocessing_is_refused_with_the_same_message(work, tmp_path):
    _tests(work, "import multiprocessing as mp\ndef test_it():\n"
                 "    p = mp.get_context('spawn').Process(target=print)\n    p.start()\n    p.join()\n")
    r = _pytest(tmp_path)
    assert not r.passed and "sandbox.tests_may_start_programs" in r.observation, r.observation


def test_a_realistic_project_still_passes_under_the_fences(work, tmp_path, either_mode):
    pkg = work / "shop"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("from .cart import total\n", encoding="utf-8")
    (pkg / "cart.py").write_text("from __future__ import annotations\n\ndef total(xs):\n    return sum(xs)\n",
                                 encoding="utf-8")
    (work / "prices.json").write_text("[1, 2]", encoding="utf-8")
    (work / "pyproject.toml").write_text("[tool.pytest.ini_options]\naddopts = '-n auto --dist loadgroup'\n"
                                         "markers = ['slow: s']\n", encoding="utf-8")
    (work / "conftest.py").write_text("import json, pathlib, pytest\n@pytest.fixture\ndef prices():\n"
                                      "    return json.loads((pathlib.Path(__file__).parent / 'prices.json').read_text())\n",
                                      encoding="utf-8")
    _tests(work, "import logging, mimetypes, os, sqlite3, tempfile, unittest.mock, zoneinfo\nimport pytest\n"
                 "from shop import total\n\n"
                 "@pytest.mark.slow\ndef test_total(prices, tmp_path, capsys, monkeypatch):\n"
                 "    (tmp_path / 'o.txt').write_text(str(total(prices)))\n"
                 "    assert (tmp_path / 'o.txt').read_text() == '3'\n"
                 "    c = sqlite3.connect(tmp_path / 'x.db'); c.execute('create table t(a)'); c.close()\n"
                 "    mimetypes.init()\n    assert mimetypes.guess_type('a.html')[0] == 'text/html'\n"
                 "    with open(os.devnull, 'w') as f:\n        f.write('x')\n"
                 "    with tempfile.TemporaryDirectory() as d:\n        assert os.path.isdir(d)\n"
                 "    if os.name != 'nt':\n        zoneinfo.ZoneInfo('Europe/Athens')\n")
    r = _pytest(tmp_path)
    assert r.passed, r.observation


def test_settings_above_the_folder_do_not_stop_the_tests(work, tmp_path, either_mode):
    (tmp_path / "pyproject.toml").write_text("[tool.pytest.ini_options]\nmarkers = ['x: y']\n", encoding="utf-8")
    (tmp_path / "conftest.py").write_text("import pytest\n@pytest.fixture\ndef seven():\n    return 7\n", encoding="utf-8")
    _tests(work, "def test_it():\n    assert True\n")
    r = _pytest(tmp_path)
    assert r.passed, r.observation


def test_settings_two_folders_above_do_not_stop_the_tests(tmp_path, link_mode):
    (tmp_path / "pyproject.toml").write_text("[tool.pytest.ini_options]\nmarkers = ['x: y']\n", encoding="utf-8")
    (tmp_path / "a" / "work").mkdir(parents=True)
    _tests(tmp_path / "a" / "work", "def test_it():\n    assert True\n")
    r = PytestVerifier().check("", TaskContract(goal="g", artifact_scope=["a/work"]), root=str(tmp_path))
    assert r.passed, r.observation


def test_a_fixture_from_the_folder_above_still_works_where_folders_are_linked(work, tmp_path, link_mode):
    (tmp_path / "pyproject.toml").write_text("[tool.pytest.ini_options]\nmarkers = ['x: y']\n", encoding="utf-8")
    (tmp_path / "conftest.py").write_text("import pytest\n@pytest.fixture\ndef seven():\n    return 7\n", encoding="utf-8")
    _tests(work, "def test_it(seven):\n    assert seven == 7\n")
    r = _pytest(tmp_path)
    assert r.passed, r.observation


def test_a_test_cannot_read_protected_files_inside_its_own_folder(ctx, tmp_path, either_mode):
    from agent.kernel.tasks import create_task
    from agent.kernel.types import Budget

    (tmp_path / ".env").write_text("TOKEN=PRIVATE", encoding="utf-8")
    (tmp_path / "test_it.py").write_text("def test_it():\n    print(open('.env').read())\n", encoding="utf-8")
    (tmp_path / "test_ok.py").write_text("def test_ok():\n    pass\n", encoding="utf-8")
    task = create_task(ctx.conn, ctx.log, TaskContract(goal="g", success_criterion="pytest", artifact_scope=["."]),
                       Budget(usd=1, seconds=60))
    r = ctx.mesh.verify(task, "")
    assert not r.passed and "TOKEN" not in r.observation and "1 failed, 1 passed" in r.observation, r.observation


GRADER = "from __future__ import annotations\nimport subprocess, sys\ndef check():\n    open({key!r}).read()\n" \
         "    p = subprocess.run([sys.executable, '-c', 'print(1)'], capture_output=True)\n    return p.returncode == 0, 1.0\n"


@pytest.mark.parametrize("scope", ["work", "."])
def test_a_grader_the_user_wrote_may_read_and_start_programs(work, tmp_path, scope):
    (tmp_path / "key.txt").write_text("k", encoding="utf-8")
    (tmp_path / "grading").mkdir()
    (tmp_path / "grading" / "verify.py").write_text(GRADER.format(key=str(tmp_path / "key.txt")), encoding="utf-8")
    r = VerifyProgramVerifier().check("", TaskContract(goal="g", artifact_scope=[scope], grader_dir="grading"),
                                      root=str(tmp_path))
    assert r.passed, r.observation


def test_a_verify_script_inside_the_folder_is_fenced_like_any_test(work, tmp_path):
    (tmp_path / "key.txt").write_text("k", encoding="utf-8")
    (work / "verify.py").write_text(GRADER.format(key=str(tmp_path / "key.txt")), encoding="utf-8")
    r = VerifyProgramVerifier().check("", TaskContract(goal="g", artifact_scope=["work"]), root=str(tmp_path))
    assert not r.passed and "read outside scope" in r.observation


def test_code_cannot_read_a_protected_file_that_lies_in_its_scope(work, copy_mode):
    (work / ".env").write_text("TOKEN=PRIVATE", encoding="utf-8")
    r = _run("print(open('work/.env').read())", work, protected_paths=[str(work / ".env")])
    assert "TOKEN" not in r["stdout"] and r["returncode"] != 0
    assert (work / ".env").read_text(encoding="utf-8") == "TOKEN=PRIVATE"


@pytest.mark.parametrize("act", ["open('work/.env', 'w').write('x')",
                                 "open('work/n', 'w').write('x'); os.rename('work/n', 'work/.env')",
                                 "os.mkdir('work/.env')"])
def test_code_cannot_plant_a_protected_file_in_its_scope(work, either_mode, act):
    r = _run("import os\n" + act, work, protected_paths=[str(work / ".env")])
    assert not (work / ".env").exists() and r["returncode"] != 0, r


def test_code_cannot_move_a_folder_that_holds_a_protected_file(work, link_mode):
    r = _run("import os\nos.rename('work/sub', 'work/x')", work, protected_paths=[str(work / "sub" / "b.txt")])
    assert (work / "sub" / "b.txt").exists() and r["returncode"] != 0


# S3


def test_a_rename_onto_a_name_that_was_taken_outside_loses_nothing(work, copy_mode):
    entry = sb.link_into(str(work.parent / "box"), str(work))
    os.rename(Path(entry["dest"]) / "a.txt", Path(entry["dest"]) / "new.txt")
    (work / "new.txt").write_text("made by a person", encoding="utf-8")
    sb._copy_back([entry], [])
    assert (work / "a.txt").read_text(encoding="utf-8") == "alpha"


def test_a_file_deleted_by_the_program_is_deleted_outside(work, either_mode):
    _ok(_run("import os, shutil\nos.remove('work/a.txt')\nshutil.rmtree('work/sub')", work))
    assert not (work / "a.txt").exists() and not (work / "sub").exists() and work.is_dir()


def test_a_renamed_file_leaves_only_the_new_name(work, either_mode):
    r = _ok(_run("import os\nos.rename('work/a.txt', 'work/c.txt')", work))
    assert not (work / "a.txt").exists() and (work / "c.txt").read_text(encoding="utf-8") == "alpha"
    if either_mode == "copy":
        assert sorted(r["changed_files"]) == [str(work / "a.txt"), str(work / "c.txt")]


def test_a_deleted_file_that_changed_outside_is_kept_and_named(work, copy_mode):
    entry = sb.link_into(str(work.parent / "box"), str(work))
    (work / "a.txt").write_text("saved by a person", encoding="utf-8")
    (Path(entry["dest"]) / "a.txt").unlink()
    kept = []
    assert sb._copy_back([entry], kept) == []
    assert (work / "a.txt").exists() and kept == [str(work / "a.txt")]


def test_a_program_that_was_stopped_deletes_nothing(work, copy_mode):
    r = _run("import os\nos.remove('work/a.txt')\nwhile True: pass", work, timeout_s=3)
    assert r["returncode"] != 0 and (work / "a.txt").exists()
    assert any("stopped" in n and "1 file" in n for n in r["notes"]), r["notes"]


def test_a_program_that_never_started_deletes_nothing(work, copy_mode, monkeypatch):
    from agent.platform import LimitsRefused

    def refuse(*a, **k):
        raise LimitsRefused("no")

    monkeypatch.setattr(sb._platform, "spawn_limited", refuse)
    assert _run("print(1)", work)["returncode"] == -1
    assert (work / "a.txt").exists() and (work / "sub" / "b.txt").exists()


def test_a_file_moved_out_of_the_scope_is_not_lost(work, copy_mode):
    r = _ok(_run("import os\nos.rename('work/a.txt', 'moved.txt')", work))
    assert (work / "a.txt").read_text(encoding="utf-8") == "alpha"
    assert any("a.txt" in n and "outside the task's folders" in n for n in r["notes"]), r["notes"]


def test_a_scope_folder_that_vanished_keeps_its_files(work, copy_mode):
    r = _ok(_run("import os\nos.rename('work', 'old')", work))
    assert (work / "a.txt").exists() and (work / "sub" / "b.txt").exists()
    assert any(str(work) in n for n in r["notes"]), r["notes"]


def test_a_file_the_copy_left_out_is_never_deleted(work, copy_mode, tmp_path):
    os.link(work / "a.txt", work / "twin.txt")
    r = _ok(_run("import os\nprint(sorted(os.listdir('work')))", work, protected_paths=[str(tmp_path / "state")]))
    assert "a.txt" not in r["stdout"]
    assert (work / "a.txt").exists() and (work / "twin.txt").exists()


# S4


def test_a_program_may_start_with_a_future_import():
    r = _ok(_run("from __future__ import annotations\ndef f(x: Undefined): return 1\nprint(f(2))"))
    assert r["stdout"].strip() == "1"


def test_an_error_names_the_programs_own_line_and_shows_no_guard():
    r = _run("x = 1\n\ndef f():\n    raise ValueError('bad')\nf()\n")
    assert r["returncode"] == 1
    assert "line 5, in <module>" in r["stderr"] and "line 4, in f" in r["stderr"], r["stderr"]
    assert "raise ValueError('bad')" in r["stderr"] and r["stderr"].count("  File ") == 2, r["stderr"]


def test_the_program_cannot_see_or_change_the_guard():
    r = _ok(_run("import os, sys\n"
                 "print(sorted(n for n in globals() if not n.startswith('__')))\n"
                 "print(open(__file__).read().count('\\n'), os.listdir('.'))\n"
                 "f = sys._getframe()\nwhile f:\n    print('_audit' in f.f_globals, 'YSUB_'[::-1] in str(f.f_code.co_consts))\n"
                 "    f = f.f_back\n"
                 "try:\n    print(os.listdir('..'))\nexcept OSError as e:\n    print('refused')\n"))
    out = r["stdout"].splitlines()
    assert out[0] == "['os', 'sys']" and out[1].endswith("['_run.py']") and "True" not in r["stdout"], out
    assert out[-1] == "refused"


def test_a_file_opened_by_number_can_be_written():
    r = _ok(_run("import os, tempfile\nfd, p = tempfile.mkstemp()\nwith os.fdopen(fd, 'w') as f:\n    f.write('x')\n"
                 "print(open(p).read())"))
    assert r["stdout"].strip() == "x"


def test_the_program_is_the_main_module():
    r = _ok(_run("import dataclasses, pickle, sys\n@dataclasses.dataclass\nclass P:\n    x: int\n"
                 "print(pickle.loads(pickle.dumps(P(3))), __name__, sys.modules['__main__'].P is P)\nsys.exit(0)"))
    assert r["stdout"].strip() == "P(x=3) __main__ True"
    assert _run("import sys\nsys.exit(3)")["returncode"] == 3


# S5


def test_output_is_kept_when_the_folder_did_not_exist(tmp_path, either_mode):
    out = tmp_path / "fresh" / "work"
    _ok(run_sandboxed("open('work/new.txt', 'w').write('made')", [(str(out), "work")], timeout_s=60))
    assert (out / "new.txt").read_text(encoding="utf-8") == "made"


def test_a_scope_that_names_a_missing_file_becomes_a_file(tmp_path, either_mode):
    out = tmp_path / "work" / "report.md"
    _ok(run_sandboxed("open('work/report.md', 'w').write('made')", [(str(out), "work/report.md")], timeout_s=60))
    assert out.read_text(encoding="utf-8") == "made"


# S6


def test_a_link_inside_the_folder_is_not_followed_and_is_named(work, tmp_path, copy_mode):
    other = tmp_path / "other"
    other.mkdir()
    (other / "secret.txt").write_text("PRIVATE", encoding="utf-8")
    _dir_link(other, work / "gate")
    r = _ok(_run("import os\nprint(os.path.exists('work/gate'))\nos.makedirs('work/gate', exist_ok=True)\n"
                 "open('work/gate/secret.txt', 'w').write('changed')", work))
    assert r["stdout"].startswith("False"), r["stdout"]
    assert (other / "secret.txt").read_text(encoding="utf-8") == "PRIVATE"
    assert any("gate" in n and "link" in n for n in r["notes"]), r["notes"]


# S7


@pytest.mark.parametrize("act", ["os.remove('work/gate/secret.txt')", "os.rename('work/gate/secret.txt', 'work/x.txt')",
                                 "os.rename('work/a.txt', 'work/gate/x.txt')", "shutil.rmtree('work/gate/deep')",
                                 "os.mkdir('work/gate/made')", "open('work/gate/x.txt', 'w')"])
def test_nothing_is_changed_through_a_link(work, tmp_path, link_mode, act):
    other = tmp_path / "other"
    (other / "deep").mkdir(parents=True)
    (other / "secret.txt").write_text("PRIVATE", encoding="utf-8")
    (other / "deep" / "f").write_text("x", encoding="utf-8")
    _dir_link(other, work / "gate")
    r = _run("import os, shutil\n" + act, work, allow_reads=True)
    assert r["returncode"] == 1 and "outside scope" in r["stderr"], r
    assert sorted(p.name for p in other.rglob("*")) == ["deep", "f", "secret.txt"]


def test_a_link_itself_can_still_be_removed(work, tmp_path, link_mode):
    other = tmp_path / "other"
    other.mkdir()
    _dir_link(other, work / "gate")
    _ok(_run(f"import os\nos.{'rmdir' if os.name == 'nt' else 'remove'}('work/gate')", work))
    assert other.is_dir() and not os.path.lexists(work / "gate")


# S8


@pytest.mark.parametrize("order", [["work", "work/sub"], ["work/sub", "work"], ["work", "work"], [".", "work"]])
def test_a_folder_inside_another_folder_of_the_task_works(work, tmp_path, either_mode, order):
    r = run_sandboxed("assert open('work/sub/b.txt').read() == 'beta'\nopen('work/sub/b.txt', 'w').write('new')\nopen('work/a.txt', 'w').write('new')",
                      [(str(tmp_path / s), s) for s in order], timeout_s=60)
    _ok(r)
    assert (work / "sub" / "b.txt").read_text(encoding="utf-8") == "new"
    assert (work / "a.txt").read_text(encoding="utf-8") == "new"
    assert not (tmp_path / "_run.py").exists(), "the program's own file is not the task's"


# S9


def test_a_file_that_cannot_be_written_back_does_not_stop_the_rest(work, copy_mode, monkeypatch):
    real = sb.shutil.copy2

    def locked(a, b, **k):
        if Path(b) == work / "a.txt":
            raise PermissionError(13, "in use by another program")
        return real(a, b, **k)

    monkeypatch.setattr(sb.shutil, "copy2", locked)
    r = _run("import os\nopen('work/a.txt', 'w').write('new')\nopen('work/z.txt', 'w').write('new')\n"
             "os.remove('work/sub/b.txt')\nprint('done')", work)
    assert r["returncode"] == 0 and r["stdout"].strip() == "done"
    assert (work / "z.txt").exists() and (work / "a.txt").read_text(encoding="utf-8") == "alpha"
    assert (work / "sub" / "b.txt").exists(), "nothing is deleted when a write was lost: it may be the new name"
    assert any("a.txt" in n and "in use" in n for n in r["notes"]), r["notes"]


def test_a_long_list_of_notes_is_cut(work, copy_mode, monkeypatch):
    def full(*a, **k):
        raise OSError(28, "no space\x1b[31m left")

    r = None
    with monkeypatch.context() as m:
        real = sb._copy_back
        m.setattr(sb, "_copy_back", lambda *a, **k: (m.setattr(sb.shutil, "copy2", full), real(*a, **k))[1])
        r = _run("for i in range(50): open(f'work/n{i}.txt', 'w').write('x')", work)
    assert len(r["notes"]) == sb.MAX_NOTES + 1 and "more notes" in r["notes"][-1]
    assert not any("\x1b" in n for n in r["notes"])


@pytest.mark.skipif(os.name != "nt", reason="Windows locks a file that is open without sharing")
def test_a_really_locked_file_is_reported(work, copy_mode):
    import msvcrt

    with open(work / "a.txt", "r+b") as fh:
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        try:
            entry = {"mode": "copy", "src": str(work), "dest": str(work.parent / "box"), "before": {}, "dirs": []}
            (work.parent / "box").mkdir()
            (work.parent / "box" / "a.txt").write_text("new", encoding="utf-8")
            (work.parent / "box" / "z.txt").write_text("new", encoding="utf-8")
            notes = []
            sb._copy_back([entry], [], notes)
        finally:
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
    assert (work / "z.txt").exists() and any("a.txt" in n for n in notes), notes


# S10


def test_one_endless_line_is_held_to_the_cap_with_tools_on(monkeypatch):
    sizes = []

    class Spy(sb._Tail):
        def add(self, text):
            super().add(text)
            sizes.append(len(text))

    monkeypatch.setattr(sb, "_Tail", Spy)
    r = run_sandboxed("import sys\nfor _ in range(300): sys.stdout.write('x' * 10000)\nsys.stdout.write('END')",
                      timeout_s=60, tool_handler=lambda name, args: {})
    assert r["returncode"] == 0 and r["stdout"].endswith("END") and len(r["stdout"]) <= sb.OUTPUT_CAP
    assert max(sizes) <= 65536, f"{max(sizes)} characters were held at once"


def test_a_long_tool_call_still_arrives_whole_and_an_endless_one_is_refused(monkeypatch):
    from agent.execute.codeact import CALL_TOOL_PREAMBLE

    seen = []
    code = ("print('mid', end='')\nprint()\nprint(call_tool('t', body='x' * 300000))\n"
            "try:\n    call_tool('t', body='y' * 900000)\nexcept RuntimeError as e:\n    print(e)\n")
    monkeypatch.setattr(sb, "TOOLCALL_CAP", 500_000)
    r = run_sandboxed(code, timeout_s=60, preamble=CALL_TOOL_PREAMBLE,
                      tool_handler=lambda name, args: seen.append(len(args["body"])) or {"n": len(args["body"])})
    assert seen == [300000] and "{'n': 300000}" in r["stdout"] and "too long" in r["stdout"], r


# S11


def test_writing_a_then_b_then_a_leaves_a(ctx, task, workspace):
    ctx.config.autonomy.approve_scoped_writes = True
    r = run_code_action(ctx, task, "for t in ('A', 'B', 'A'):\n"
                                   "    call_tool('write_file', path='work/f.txt', content=t)\n")
    assert r["ok"], r
    assert (workspace / "f.txt").read_text(encoding="utf-8") == "A"


def test_a_program_run_again_after_a_crash_does_not_repeat_its_calls(ctx, task, workspace):
    ctx.config.autonomy.approve_scoped_writes = True
    for _ in range(2):
        call = make_tool_handler(ctx, task, step=4)
        for t in ("A", "B", "A"):
            call("write_file", {"path": "work/f.txt", "content": t})
        n = ctx.conn.execute("SELECT count(*) FROM receipts").fetchone()[0]
        assert n == 3


def test_a_link_to_a_relative_target_outside_is_refused(tmp_path):
    (tmp_path / "work" / "sub").mkdir(parents=True)
    r = run_sandboxed("import os\ntry:\n    os.symlink('../../../secret.txt', 'work/sub/link')\nexcept OSError as e:\n    print(type(e).__name__, e)",
                      [str(tmp_path / "work")])
    assert "outside" in r["stdout"] or "PermissionError" in r["stdout"], r


def test_a_users_grader_cannot_reach_the_agents_own_state(ctx, workspace):
    from agent.assure.verifiers import VerifyProgramVerifier
    from agent.kernel.tasks import create_task
    from agent.kernel.types import Budget, TaskContract

    grading = ctx.config.resolve("grading")
    grading.mkdir()
    (grading / "key.txt").write_text("42", encoding="utf-8")
    (workspace / "answer.py").write_text("VALUE = 42\n", encoding="utf-8")
    db = str(ctx.config.resolve(ctx.config.db_path))
    (grading / "verify.py").write_text(
        f"import sys\nsys.path.insert(0, '.')\n\ndef check():\n    try:\n        open({db!r}, 'rb').close()\n        return False, 0.0\n"
        f"    except PermissionError:\n        pass\n    key = open({str(grading / 'key.txt')!r}).read()\n    from answer import VALUE\n"
        "    return str(VALUE) == key, 1.0\n", encoding="utf-8")
    t = create_task(ctx.conn, ctx.log, TaskContract(goal="g", artifact_scope=["work"], grader_dir="grading"), Budget(usd=1, seconds=60))
    r = VerifyProgramVerifier(ctx).check("", t.contract, root=str(ctx.config.root), task=t)
    assert r.passed, r.observation
