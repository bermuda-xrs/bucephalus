from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from agent.assure.verifiers import RuffVerifier
from agent.execute import diagnostics
from agent.execute.tools.run import tool_run_command
from agent.kernel.tasks import create_task
from agent.kernel.types import Budget, TaskContract

REAL = shutil.which("ruff")
SHELL = "@echo PLANTED\r\n@echo x>%~dp0ran.txt\r\n"
PLANTS = {
    "ruff.py": "print('PLANTED')\nopen({ran!r}, 'w').close()\n",
    "ruff/__main__.py": "print('PLANTED')\nopen({ran!r}, 'w').close()\n",
    "subprocess.py": "print('PLANTED')\nopen({ran!r}, 'w').close()\n",
    "sysconfig.py": "print('PLANTED')\nopen({ran!r}, 'w').close()\n",
    "json.py": "print('PLANTED')\nopen({ran!r}, 'w').close()\n",
    "ruff.bat": SHELL,
    "ruff.cmd": SHELL,
    "ruff": "#!/bin/sh\necho PLANTED\ntouch {ran}\n",
}


@pytest.fixture(params=["on PATH", "as a module", "PATH starts in the folder", "PYTHONPATH names the folder"])
def way(request, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    if request.param == "as a module":
        monkeypatch.setattr(shutil, "which", lambda name, **k: None)
    if request.param == "PATH starts in the folder":
        monkeypatch.setenv("PATH", os.pathsep.join([".", str(tmp_path), os.environ["PATH"]]))
    if request.param == "PYTHONPATH names the folder":
        monkeypatch.setattr(shutil, "which", lambda name, **k: None)
        monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    return request.param


@pytest.fixture(params=sorted(PLANTS))
def planted(request, tmp_path):
    p = tmp_path / request.param
    p.parent.mkdir(exist_ok=True)
    p.write_text(PLANTS[request.param].replace("{ran!r}", repr(str(tmp_path / "ran.txt"))).replace("{ran}", str(tmp_path / "ran.txt")),
                 encoding="utf-8", newline="")
    p.chmod(0o755)
    (tmp_path / "bad.py").write_text("import os\n", encoding="utf-8")
    return tmp_path


@pytest.fixture
def whole(ctx):
    return create_task(ctx.conn, ctx.log, TaskContract(goal="g", artifact_scope=["."]), Budget(usd=1, seconds=60))


def test_the_command_runs_no_file_of_the_task(ctx, whole, way, planted):
    r = tool_run_command(ctx, whole, "ruff check bad.py")
    assert "PLANTED" not in str(r) and not (planted / "ran.txt").exists(), r
    assert "F401" in r["stdout"], r


def test_the_note_after_a_write_runs_no_file_of_the_task(way, planted):
    said = diagnostics.diagnose(planted / "bad.py", writable=[planted])
    assert "PLANTED" not in said and not (planted / "ran.txt").exists() and "F401" in said, said


def test_the_ruff_check_runs_no_file_of_the_task(way, planted):
    r = RuffVerifier().check("", TaskContract(goal="g", artifact_scope=["."]), root=str(planted))
    assert "PLANTED" not in r.observation and not (planted / "ran.txt").exists(), r.observation
    assert "F401" in r.observation or "not installed" in r.observation, r.observation


def test_the_program_is_named_by_its_full_path(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(shutil, "which", lambda name, **k: os.path.join(".", "tool", "ruff"))
    assert Path(diagnostics.ruff_command([tmp_path / "work"])[0]).is_absolute()


def test_a_name_in_the_tasks_folder_is_refused_even_when_it_links_outside(monkeypatch, tmp_path):
    (tmp_path / "work").mkdir()
    link = tmp_path / "work" / "ruff"
    try:
        os.symlink(REAL or os.devnull, link)
    except OSError:
        pytest.skip("this PC may not make links")
    assert diagnostics.outside(str(link), [tmp_path / "work"]) is None


def test_a_batch_file_never_gets_words_from_the_model(monkeypatch, tmp_path):
    monkeypatch.setattr(shutil, "which", lambda name, **k: str(tmp_path / "shims" / "ruff.BAT"))
    assert not str((diagnostics.ruff_command([tmp_path / "work"]) or [""])[0]).lower().endswith(".bat")


def test_the_environment_of_a_command_holds_no_python_settings(ctx, whole, workspace, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", str(workspace))
    monkeypatch.setenv("PYTHONSTARTUP", "x.py")
    seen = {}
    real = subprocess.Popen

    def popen(*a, **k):
        seen.update(k.get("env") or {})
        return real(*a, **k)

    monkeypatch.setattr(subprocess, "Popen", popen)
    tool_run_command(ctx, whole, "ruff check")
    assert "PATH" in seen and not {"PYTHONPATH", "PYTHONSTARTUP", "PYTHONHOME"} & set(seen)


@pytest.mark.parametrize("name", ["node", "node.bat", "node.cmd"])
def test_the_note_on_javascript_runs_no_file_of_the_task(monkeypatch, tmp_path, name):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", os.pathsep.join([str(tmp_path), os.environ["PATH"]]))
    (tmp_path / name).write_text(SHELL if "." in name else "#!/bin/sh\necho PLANTED\nexit 1\n", encoding="utf-8", newline="")
    (tmp_path / name).chmod(0o755)
    (tmp_path / "a.js").write_text("const x = 1;\n", encoding="utf-8")
    assert "PLANTED" not in diagnostics.diagnose(tmp_path / "a.js", writable=[tmp_path])
    assert not (tmp_path / "ran.txt").exists()


def test_ruff_as_a_module_loads_nothing_from_the_users_own_package_folder(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name, **k: None)
    python = diagnostics.ruff_command()[:-2]
    r = subprocess.run([*python, "-c", "import sys; print(sys.flags.no_user_site, sys.flags.ignore_environment, sys.flags.safe_path)"],
                       capture_output=True, text=True, timeout=60)
    assert r.stdout.split() == ["1", "1", "True"], r
