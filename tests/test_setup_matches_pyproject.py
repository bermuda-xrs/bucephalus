from __future__ import annotations

import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "install_dependencies.py"


def _project() -> dict:
    return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]


def test_setup_installs_exactly_what_pyproject_declares():
    proj = _project()
    extras = proj["optional-dependencies"]
    r = subprocess.run([sys.executable, str(SCRIPT), "--list"], capture_output=True, text=True, timeout=60, check=True)
    assert r.stdout.splitlines() == list(dict.fromkeys(
        proj["dependencies"] + [x for e in ("dev", "desktop", "ide", "copilot") for x in extras[e]]))


def test_the_setup_script_keeps_no_list_of_its_own():
    setup = (ROOT / "setup.ps1").read_text(encoding="utf-8")
    assert "scripts\\install_dependencies.py" in setup
    assert not [r for r in _project()["dependencies"] if f'"{r}"' in setup]


def test_the_desktop_app_declares_the_window_library_it_imports():
    assert any(r.startswith("pywebview") for r in _project()["optional-dependencies"].get("desktop", []))
