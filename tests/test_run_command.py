from __future__ import annotations

import json
import os

import pytest

from agent.execute.command import CommandRefused, to_program
from agent.execute.tools.run import tool_run_command


@pytest.mark.parametrize("command,verification", [
    ("pytest work/test_x.py -q", True),
    ("python -m pytest work", True),
    ("python -m unittest discover", True),
    ("python work/prog.py 1 2", True),
    ("ruff check work", True),
    ("python -m json.tool work/x.json", False),
])
def test_the_allowed_forms_and_whether_they_count_as_verification(command, verification):
    assert to_program(command)[1] is verification


@pytest.mark.parametrize("command", [
    "python -c 'import os; os.system(\"rm -rf /\")'", "rm -rf work", "git push", "curl http://x",
    "bash -c 'ls'", "python", "", "python -m", "powershell -Command x",
])
def test_everything_else_is_refused(command):
    with pytest.raises(CommandRefused):
        to_program(command)


def test_a_failing_test_run_reports_the_failure(ctx, task, workspace):
    (workspace / "test_x.py").write_text("def test_it():\n    assert 1 == 2\n", encoding="utf-8")
    r = tool_run_command(ctx, task, "pytest work/test_x.py -q -p no:cacheprovider")
    assert r["ok"] is False and r["verification"] is True and "1 failed" in r["stdout"], r


def test_a_program_runs_with_its_arguments(ctx, task, workspace):
    (workspace / "prog.py").write_text("import sys\nprint('sum', int(sys.argv[1]) + int(sys.argv[2]))\n", encoding="utf-8")
    r = tool_run_command(ctx, task, "python work/prog.py 2 3")
    assert r["ok"] is True and "sum 5" in r["stdout"], r


def test_a_refused_command_says_what_is_allowed(ctx, task):
    r = tool_run_command(ctx, task, "rm -rf work")
    assert r["ok"] is False and "python FILE" in r["error"]


def test_the_sandbox_still_confines_what_a_command_runs(ctx, task, workspace, tmp_path):
    outside = tmp_path / "outside.txt"
    (workspace / "evil.py").write_text(f"open({str(outside)!r}, 'w').write('x')\n", encoding="utf-8")
    r = tool_run_command(ctx, task, "python work/evil.py")
    assert not outside.exists() and r["ok"] is False, json.dumps(r)[:300]


BS = chr(92)
WINDOWS_PATHS = pytest.mark.skipif(os.sep != BS, reason="a backslash is part of a path only on Windows")


@WINDOWS_PATHS
@pytest.mark.parametrize("command", [f"python work{BS}prog.py 2 3", f'python "work{BS}prog.py" 2 3', f"python work{BS}{BS}prog.py 2 3"])
def test_a_path_with_backslashes_works(ctx, task, workspace, command):
    (workspace / "prog.py").write_text("import sys\nprint('sum', int(sys.argv[1]) + int(sys.argv[2]))\n", encoding="utf-8")
    r = tool_run_command(ctx, task, command)
    assert r["ok"] is True and "sum 5" in r["stdout"], r


@WINDOWS_PATHS
def test_quotes_after_a_backslash_and_folders_at_the_end_are_read_as_windows_does():
    from agent.execute.command import _split

    assert _split(f'python p.py "say {BS}"hi{BS}"" {BS}"x{BS}" work{BS}sub{BS} -q') == [
        "python", "p.py", 'say "hi"', '"x"', f"work{BS}sub{BS}", "-q"]
    assert _split(f"python C:{BS}a{BS}b.py 'one two' '{BS}d+'") == ["python", f"C:{BS}a{BS}b.py", "one two", f"{BS}d+"]


@pytest.mark.parametrize("command", [f"tools{BS}python work/x.py", f"C:{BS}x{BS}python.exe work/x.py", "./python work/x.py",
                                     "tools/ruff check work", f"tools{BS}ruff check work", f"tools{BS}pytest", "ruff.bat check"])
def test_a_program_is_never_named_by_a_path(command):
    with pytest.raises(CommandRefused):
        to_program(command)


def test_a_script_can_import_the_file_beside_it(ctx, task, workspace):
    (workspace / "tools").mkdir()
    (workspace / "tools" / "helper.py").write_text("VALUE = 41\n", encoding="utf-8")
    (workspace / "top.py").write_text("ONE = 1\n", encoding="utf-8")
    (workspace / "tools" / "main.py").write_text(
        "import os, sys\nfrom helper import VALUE\nfrom work.top import ONE\nprint('got', VALUE + ONE, os.path.basename(sys.path[0]))\n",
        encoding="utf-8")
    r = tool_run_command(ctx, task, "python work/tools/main.py")
    assert r["ok"] is True and "got 42 tools" in r["stdout"], r


def test_a_script_outside_the_scope_is_still_refused(ctx, task, workspace, tmp_path):
    (tmp_path / "far").mkdir()
    (tmp_path / "far" / "helper.py").write_text("print('RAN')\n", encoding="utf-8")
    (tmp_path / "far" / "main.py").write_text("print('RAN')\nimport helper\n", encoding="utf-8")
    for path in (str(tmp_path / "far" / "main.py").replace(BS, "/"), "../far/main.py"):
        r = tool_run_command(ctx, task, f'python "{path}"')
        assert r["ok"] is False and "RAN" not in r["stdout"], r


@pytest.mark.parametrize("command", ["ruff check work", "python -m ruff check work", "ruff check", "ruff check --select F401 work/bad.py"])
def test_ruff_finds_a_problem(ctx, task, workspace, command):
    (workspace / "bad.py").write_text("import os\n", encoding="utf-8")
    r = tool_run_command(ctx, task, command)
    assert r["verification"] is True and r["returncode"] == 1 and "F401" in r["stdout"], r
    assert "_run.py" not in r["stdout"], "only the task's files are checked"


def test_ruff_fixes_and_formats_only_what_the_task_may_write(ctx, task, workspace, tmp_path):
    (workspace / "bad.py").write_text("import os\nx  =  1\n", encoding="utf-8")
    (tmp_path / "outside.py").write_text("import os\n", encoding="utf-8")
    assert tool_run_command(ctx, task, "ruff check --fix work")["ok"]
    assert tool_run_command(ctx, task, "ruff format")["ok"]
    assert (workspace / "bad.py").read_text(encoding="utf-8") == "x = 1\n"
    assert (tmp_path / "outside.py").read_text(encoding="utf-8") == "import os\n"
    assert list(workspace.iterdir()) == [workspace / "bad.py"]


@pytest.mark.parametrize("args", [
    "check ../outside.py", "check work/../../outside.py", "check {out}", "check -- {out}", "check --config {out}",
    "check --config=work/ruff.toml", "--config work/ruff.toml check", "check --output-file work/x", "check -o work/x", "check -owork/x",
    "check --cache-dir=work", "check --stdin-filename x -", "check -", "check @work/args.txt", "check -- @work/args.txt",
    "check --watch", "check -w", "check --show-settings", "server", "analyze graph", "clean", "", "check --select",
    "check ~/x.py", "check C:x.py", "check //host/share", "check --fix=x"])
def test_ruff_takes_only_the_options_and_paths_of_the_task(ctx, task, workspace, tmp_path, args):
    (tmp_path / "outside.py").write_text("import os\n", encoding="utf-8")
    (workspace / "args.txt").write_text("check\n", encoding="utf-8")
    with pytest.raises(CommandRefused):
        to_program("ruff " + args.format(out=str(tmp_path / "outside.py").replace(BS, "/")), ruff=["ruff"])


def test_ruff_takes_no_settings_from_the_tasks_own_folder(ctx, task, workspace):
    (workspace / "ruff.toml").write_text('lint.ignore = ["F401"]\n', encoding="utf-8")
    (workspace / "bad.py").write_text("import os\n", encoding="utf-8")
    assert "F401" in tool_run_command(ctx, task, "ruff check work")["stdout"]


def test_ruff_never_sees_a_protected_file(ctx, workspace, tmp_path):
    from agent.kernel.tasks import create_task
    from agent.kernel.types import Budget, TaskContract
    from agent.security.capabilities import task_state_paths

    t = create_task(ctx.conn, ctx.log, TaskContract(goal="g", artifact_scope=["."]), Budget(usd=1, seconds=60))
    hidden = next(p for p in task_state_paths(ctx, t) if p.name == ".env")
    hidden.mkdir()
    (hidden / "x.py").write_text("import PRIVATE\n", encoding="utf-8")
    (workspace / "bad.py").write_text("import os\n", encoding="utf-8")
    r = tool_run_command(ctx, t, "ruff check")
    assert "F401" in r["stdout"] and "PRIVATE" not in r["stdout"], r


def test_a_ruff_that_the_task_could_have_written_is_never_started(ctx, task, workspace, monkeypatch):
    from agent.execute import diagnostics

    planted = workspace / "ruff.bat"
    planted.write_text("echo PLANTED\n", encoding="utf-8")
    monkeypatch.setattr(diagnostics.shutil, "which", lambda name: str(planted))
    (workspace / "bad.py").write_text("import os\n", encoding="utf-8")
    assert str(planted) not in (diagnostics.ruff_command([workspace]) or [])
    assert "PLANTED" not in tool_run_command(ctx, task, "ruff check work")["stdout"]


def test_without_ruff_the_command_says_so(ctx, task, workspace, monkeypatch):
    from agent.execute import diagnostics

    monkeypatch.setattr(diagnostics, "ruff_command", lambda writable=(): None)
    r = tool_run_command(ctx, task, "ruff check work")
    assert r["ok"] is False and "not installed" in r["error"]
