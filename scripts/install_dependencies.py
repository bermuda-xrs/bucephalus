from __future__ import annotations

import subprocess
import sys
import tomllib
from pathlib import Path

EXTRAS = ("dev", "desktop", "ide", "copilot")


def wanted() -> list[str]:
    proj = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    return list(dict.fromkeys(proj["dependencies"] + [r for e in EXTRAS for r in proj["optional-dependencies"][e]]))


if __name__ == "__main__":
    if sys.argv[1:] == ["--list"]:
        print(*wanted(), sep="\n")
    else:
        # the newest allowed versions, as CI installs them; older ones here have hidden failures
        sys.exit(subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "--upgrade", "--upgrade-strategy", "eager",
                                 *wanted()]).returncode)
