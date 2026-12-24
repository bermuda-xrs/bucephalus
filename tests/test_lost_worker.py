from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.xdist_group("lost-worker")  # each starts workers of its own

CONFTEST = """
import sys
sys.path.insert(0, {tests!r})
from lost_worker import pytest_xdist_make_scheduler
"""
SUITE = """
import os, time
import pytest

@pytest.mark.parametrize("i", range(60))
def test_x(i):
    if i in {bad}:
        time.sleep(0.5)
        os._exit(1)
    time.sleep(0.01)
"""


@pytest.mark.parametrize("bad", [(12,), (3, 59), (0, 1, 2)])
def test_a_run_that_loses_workers_ends_and_names_the_tests(tmp_path, bad):
    (tmp_path / "conftest.py").write_text(CONFTEST.format(tests=str(Path(__file__).parent)), encoding="utf-8")
    (tmp_path / "test_suite.py").write_text(SUITE.format(bad=bad), encoding="utf-8")
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-n", "3", "--dist", "loadgroup", "-p", "no:cacheprovider"],
                       cwd=tmp_path, capture_output=True, text=True, errors="replace", timeout=150)
    assert f"{len(bad)} failed, {60 - len(bad)} passed" in r.stdout, r.stdout[-1500:]
    for i in bad:
        assert f"crashed while running 'test_suite.py::test_x[{i}]'" in r.stdout
