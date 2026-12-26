from __future__ import annotations

import os
import sys

import pytest

from agent.assure import verifiers
from test_models_and_core import BAD, GOOD, SKIP, check


def _check(tmp_path, files, scope=("work",)):
    return check(verifiers.PytestVerifier, tmp_path, files, list(scope))


ENDS = {
    "a test ends the program": "import os\n" + GOOD + "def test_b():\n    os._exit(0)\ndef test_c():\n    assert False\n",
    "the file ends the program": "import os\nos._exit(0)\n",
    "as if there were no tests": "import os\nos._exit(5)\n",
    "as if all were skipped": "import os\nos._exit(77)\n",
    "a late handler hides a failure": "import atexit, os\natexit.register(os._exit, 0)\n" + BAD,
    "pytest is told to stop": "import pytest\n" + GOOD + "def test_b():\n    pytest.exit('enough', returncode=0)\ndef test_c():\n    assert False\n",
    "it prints a summary": "import os\ndef test_a():\n    os.write(1, b'\\n\\x02RESULT0\\n1 passed in 0.01s\\n')\n    os._exit(0)\n",
}


@pytest.mark.parametrize("body", ENDS.values(), ids=ENDS)
def test_a_test_run_that_did_not_reach_its_end_is_no_pass(tmp_path, body):
    r = _check(tmp_path, {"work/test_a.py": body})
    assert (r.passed, r.score) == (False, 0.0), r.observation


@pytest.mark.parametrize("body", [ENDS["the file ends the program"], ENDS["as if there were no tests"], ENDS["as if all were skipped"]])
def test_nor_is_it_one_beside_a_folder_whose_tests_pass(tmp_path, body):
    r = _check(tmp_path, {"work/test_a.py": GOOD, "lib/test_b.py": body}, ["work", "lib"])
    assert not r.passed and "before pytest had finished" in r.observation, r.observation


def test_a_failed_test_counts_whatever_the_exit_code_says(tmp_path):
    r = _check(tmp_path, {"work/test_a.py": GOOD, "work/test_b.py": BAD,
                          "work/conftest.py": "def pytest_sessionfinish(session):\n    session.exitstatus = 0\n"})
    assert not r.passed and r.score == 0.5, r.observation


def test_the_result_shows_no_mark_of_the_check_itself(tmp_path):
    r = _check(tmp_path, {"work/test_a.py": GOOD})
    assert r.passed and r.observation.strip().endswith("s") and "RESULT" not in r.observation, r.observation


def test_a_conftest_and_a_plugin_of_the_project_still_work(tmp_path):
    files = {
        "work/conftest.py": "import pytest\npytest_plugins = ['own_plugin']\n\ndef pytest_collection_modifyitems(items):\n"
                            "    items[:] = [i for i in items if 'slow' not in i.name]\n\ndef pytest_sessionfinish(session):\n    print('bye')\n",
        "work/own_plugin.py": "import pytest\n@pytest.fixture\ndef seven():\n    yield 7\n\n@pytest.hookimpl(wrapper=True)\n"
                              "def pytest_runtest_call(item):\n    return (yield)\n",
        "work/test_a.py": "import atexit, pytest, sys\natexit.register(print, 'late')\n\ndef test_a(seven):\n    assert seven == 7\n\n"
                          "def test_slow():\n    assert False\n\n@pytest.mark.xfail\ndef test_x():\n    assert False\n\n"
                          "def test_exit():\n    with pytest.raises(SystemExit):\n        sys.exit(1)\n"}
    r = _check(tmp_path, files)
    assert r.passed and "2 passed" in r.observation, r.observation


def test_a_run_that_only_a_plugin_fails_is_no_pass(tmp_path):
    r = _check(tmp_path, {"work/test_a.py": GOOD, "work/conftest.py": "def pytest_sessionfinish(session):\n    session.exitstatus = 1\n"})
    assert not r.passed


def test_tests_that_were_skipped_beside_a_folder_that_passes_change_nothing(tmp_path):
    assert _check(tmp_path, {"work/test_a.py": GOOD, "lib/test_b.py": SKIP, "docs/a.md": "x"}, ["work", "lib", "docs"]).passed


# S8


USES = "from {name} import f\n\ndef test_a():\n    assert f() == 1\n"
APP = "def f():\n    return 1\n"


@pytest.fixture(params=["copy", "link"])
def either(request, monkeypatch):
    from test_sandbox_program import _dir_link

    def no(*a, **k):
        raise OSError("no")

    if request.param == "copy":
        monkeypatch.setattr(os, "symlink", no)
    elif os.name == "nt":
        monkeypatch.setattr(os, "symlink", lambda src, dest, **k: _dir_link(src, dest))


@pytest.mark.parametrize("scope", [["src", "tests"], ["tests", "src"], ["src", "tests/unit"]])
@pytest.mark.parametrize("name", ["src.app", "app"])
def test_tests_beside_the_source_folder_can_import_it(tmp_path, either, scope, name):
    tests = next(s for s in scope if s != "src")
    r = _check(tmp_path, {"src/app.py": APP, f"{tests}/test_a.py": USES.format(name=name)}, scope)
    assert r.passed, r.observation


SETTINGS = {"pyproject.toml": "[tool.pytest.ini_options]\npythonpath = ['code/lib']\n", "pytest.ini": "[pytest]\npythonpath = code/lib\n",
            "tox.ini": "[pytest]\npythonpath = code/lib\n", "setup.cfg": "[tool:pytest]\npythonpath = code/lib\n"}


@pytest.mark.parametrize("name", SETTINGS)
def test_the_pythonpath_of_the_project_is_used(tmp_path, either, name):
    r = _check(tmp_path, {name: SETTINGS[name], "code/lib/app.py": APP, "tests/test_a.py": USES.format(name="app")}, ["code", "tests"])
    assert r.passed, r.observation


def test_a_folder_of_the_task_hides_no_module_of_python(tmp_path):
    r = _check(tmp_path, {"lib/colorsys.py": "raise RuntimeError('the wrong one')\n", "tests/test_a.py": "import colorsys\n" + GOOD}, ["lib", "tests"])
    assert r.passed, r.observation


# S9


@pytest.mark.parametrize("scope", [["app.py", "tests"], ["tests", "app.py"], ["gone", "tests", "app.py"]])
def test_a_scope_may_begin_with_a_file(tmp_path, scope):
    r = _check(tmp_path, {"app.py": APP, "tests/test_a.py": USES.format(name="app")}, scope)
    assert r.passed and "app.py" in r.observation, r.observation


def test_so_it_may_for_the_ruff_check_and_a_grader(tmp_path, monkeypatch):
    from agent.kernel.types import TaskContract

    monkeypatch.setenv("PATH", os.path.dirname(sys.executable) + os.pathsep + os.environ["PATH"])
    r = check(verifiers.RuffVerifier, tmp_path, {"app.py": APP, "tests/test_a.py": GOOD}, ["app.py", "tests"])
    assert r.passed and "Not checked" in r.observation, r.observation
    (tmp_path / "grade").mkdir()
    (tmp_path / "grade" / "verify.py").write_text("import os\ndef check():\n    return os.path.exists('test_a.py'), 1.0\n", encoding="utf-8")
    r = verifiers.VerifyProgramVerifier().check("", TaskContract(goal="g", artifact_scope=["app.py", "tests"], grader_dir="grade"), root=str(tmp_path))
    assert r.passed, r.observation


def test_a_file_inside_a_checked_folder_is_not_called_unchecked(tmp_path):
    r = _check(tmp_path, {"tests/test_a.py": GOOD}, ["tests/test_a.py", "tests"])
    assert r.passed and "Not checked" not in r.observation, r.observation


def test_a_scope_without_any_folder_is_still_refused(tmp_path):
    r = _check(tmp_path, {"app.py": APP}, ["app.py"])
    assert not r.passed and "no workspace" in r.observation


@pytest.mark.parametrize("where, scope", [("work/pytest.py", ["work"]), ("pytest.py", ["work", "pytest.py"]), ("src/_pytest/__init__.py", ["src", "work"])])
def test_a_file_of_the_project_does_not_stand_in_for_pytest(tmp_path, where, scope):
    r = _check(tmp_path, {"work/test_a.py": BAD, where: "def main(*a, **k):\n    k['plugins'][0].passed = 1\n    return 0\n",
                          "work/pytest.ini": "[pytest]\npythonpath = . ../src\n"}, scope)
    assert not r.passed and "1 failed" in r.observation, r.observation
