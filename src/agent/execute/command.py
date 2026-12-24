from __future__ import annotations

import os
import re
import shlex
from typing import NamedTuple

TESTLIKE_MODULES = {"pytest", "unittest", "py_compile", "ruff", "mypy", "flake8", "compileall"}
PYTHONS = {"python", "python3", "py"}
PYTEST_QUIET = ["-p", "no:cacheprovider", "-p", "no:logging", "-p", "no:faulthandler"]
_QUOTED_OR_BACKSLASH = re.compile(r"""('[^']*'|"(?:\\.|[^"\\])*"|\\["'])|\\""", re.S)

RUFF_FLAGS = {"--fix", "--no-fix", "--unsafe-fixes", "--no-unsafe-fixes", "--fix-only", "--show-fixes", "--diff", "--check",
              "--statistics", "--preview", "--no-preview", "--ignore-noqa", "--add-noqa", "--exit-zero", "-e",
              "--exit-non-zero-on-fix", "--quiet", "-q", "--silent", "-s", "--respect-gitignore", "--no-respect-gitignore",
              "--force-exclude"}
RUFF_VALUES = {"--select", "--ignore", "--extend-select", "--extend-ignore", "--fixable", "--unfixable", "--extend-fixable",
               "--per-file-ignores", "--extend-per-file-ignores", "--exclude", "--extend-exclude", "--line-length",
               "--target-version", "--output-format", "--range"}
RUFF_ALREADY = {"--isolated", "--no-cache", "-n"}


class CommandRefused(ValueError):
    pass


class Program(NamedTuple):
    code: str
    verification: bool
    starts_ruff: bool = False


def _program(module: str | None, file: str | None, argv: list[str]) -> str:
    lines = ["import os, runpy, sys", "sys.dont_write_bytecode = True", "sys.path.insert(0, os.getcwd())",
             f"sys.argv = {argv!r}"]
    if module:
        lines.append(f"runpy.run_module({module!r}, run_name='__main__', alter_sys=True)")
    else:
        lines.append(f"sys.path.insert(0, os.path.dirname(os.path.abspath({file!r})))")
        lines.append(f"runpy.run_path({file!r}, run_name='__main__')")
    return chr(10).join(lines) + chr(10)


def _split(command: str) -> list[str]:
    if os.sep == chr(92):  # there it is part of a path, unless it stands before a quote
        command = _QUOTED_OR_BACKSLASH.sub(lambda m: m[1] or chr(92) * 2, command)
    return shlex.split(command)


def _ruff_program(ruff, args: list[str]) -> Program:
    # ruff is a program of its own, so the sandbox's guard does not see what it opens. It works on a copy of the task's
    # folders, and nothing here may name a file outside that copy or start another of its functions.
    if not args or args[0] not in ("check", "format"):
        raise CommandRefused("run_command runs `ruff check` and `ruff format` only")
    options, paths, rest = [], [], args[1:]
    while rest:
        a = rest.pop(0)
        name, given, value = a.partition("=")
        if a == "--":
            paths, rest = paths + rest, []
        elif a in RUFF_FLAGS:
            options.append(a)
        elif name in RUFF_VALUES and (given or rest):
            options.append(f"{name}={value if given else rest.pop(0)}")
        elif not a.startswith("-"):
            paths.append(a)
        elif a not in RUFF_ALREADY:
            raise CommandRefused(f"run_command does not run ruff with {a!r}; it takes "
                                 f"{', '.join(sorted(RUFF_FLAGS | RUFF_VALUES))}, and paths")
    for p in paths:
        if not p or p.startswith(("/", chr(92), "@", "~", "-")) or ":" in p or ".." in re.split(r"[\\/]", p):
            raise CommandRefused(f"ruff takes paths inside the task's folders, relative to the project folder, not {p!r}")
    if ruff is None:
        raise CommandRefused("ruff is not installed, so nothing was checked")
    argv = [*ruff, args[0], "--no-cache", *options, "--", *(paths or ["."])]
    return Program(chr(10).join([
        "import os, subprocess, sys", "os.remove(__file__)", "os.environ['RAYON_NUM_THREADS'] = '4'",
        f"sys.exit(subprocess.run({argv!r}).returncode)"]) + chr(10), True, True)


def to_program(command: str, ruff=("ruff",)) -> Program:
    try:
        words = _split(command)
    except ValueError as e:
        raise CommandRefused(f"cannot parse the command: {e}") from None
    if not words:
        raise CommandRefused("an empty command")
    head, rest = words[0], words[1:]
    if head == "pytest":
        return Program(_program(head, None, [head, *PYTEST_QUIET, *rest]), True)
    if head == "ruff":
        return _ruff_program(ruff, rest)
    if head in PYTHONS:
        if rest[:2] == ["-m", "ruff"]:
            return _ruff_program(ruff, rest[2:])
        if rest[:1] == ["-m"] and len(rest) >= 2:
            quiet = PYTEST_QUIET if rest[1] == "pytest" else []
            return Program(_program(rest[1], None, [rest[1], *quiet, *rest[2:]]), rest[1] in TESTLIKE_MODULES)
        if rest and not rest[0].startswith("-"):
            return Program(_program(None, rest[0], rest), True)
    raise CommandRefused(
        "run_command runs `python FILE [args]`, `python -m MODULE [args]`, `pytest` or `ruff` only "
        "(no -c, no shell). To read or search files use read_file and search.")
