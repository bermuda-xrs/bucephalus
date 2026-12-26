from __future__ import annotations

import configparser
import json
import math
import os
import re
import secrets
import shlex
import shutil
import subprocess
import tempfile
import tomllib
from pathlib import Path
from typing import Protocol

from ..kernel.events import canonical
from ..kernel.types import TaskContract, VerifyResult
from .schema import refusal
from .schema import validate as _validate


class Verifier(Protocol):
    kind: str
    inspects: str

    def check(self, artifact: str, contract: TaskContract,
              root: str | None = None) -> VerifyResult: ...


def inspects(verifier) -> str:
    return getattr(verifier, "inspects", "answer")


def _refuse(kind: str, why: str) -> VerifyResult:
    return VerifyResult(passed=False, score=0.0, observation=why, verifier_id=kind)


def _workdir(contract: TaskContract, root: str | None) -> Path:
    base = Path(root) if root else Path.cwd()
    scopes = [base / s for s in contract.artifact_scope or ["."]]
    return next((p for p in scopes if p.is_dir()), scopes[0])


def _folders(contract: TaskContract, root: str | None) -> tuple[list[Path], list[str]]:
    base = Path(root) if root else Path.cwd()
    folders: list[Path] = []
    files: list[str] = []
    for s in contract.artifact_scope or ["."]:
        p = base / s
        if any(p.resolve().is_relative_to(d.resolve()) for d in folders):
            continue
        if p.is_dir():
            folders.append(p)
        elif p.is_file():
            files.append(s)
    return folders, [s for s in files if not any((base / s).resolve().is_relative_to(d.resolve()) for d in folders)]


def _joined(found: list[tuple[Path, str]], files: list[str]) -> str:
    out = found[0][1] if len(found) == 1 else "\n".join(f"== {d.name} ==\n{text}" for d, text in found)
    return out + (f"\nNot checked, because this check looks at folders only: {', '.join(files)}" if files else "")


class AlwaysPass:
    kind = "always_pass"
    inspects = "nothing"

    def check(self, artifact: str, contract: TaskContract,
              root: str | None = None) -> VerifyResult:
        return VerifyResult(
            passed=True, score=1.0, observation="no criterion set", verifier_id=self.kind
        )


PROGRAMS_HINT = ("; to let this project's own tests start programs, set sandbox.tests_may_start_programs: true in its "
                 "config file")


def _fences(ctx) -> dict:
    cfg = getattr(ctx, "config", None)
    return {"allow_programs": bool(cfg and cfg.sandbox.tests_may_start_programs),
            "programs_hint": PROGRAMS_HINT}


def _protected(ctx, task) -> list[str]:
    from ..security.capabilities import task_state_paths

    return [str(p) for p in task_state_paths(ctx, task)] if ctx is not None and task is not None else []


def _left_out(r: dict) -> str:
    from ..execute.sandbox import LEFT_OUT

    return "".join(f"\n{n}" for n in r.get("notes") or [] if n.startswith(LEFT_OUT))


def _unread(kind: str, r: dict) -> VerifyResult | None:
    from ..execute.sandbox import UNREAD

    found = [n for n in r.get("notes") or [] if n.startswith(UNREAD)]
    return _refuse(kind, f"{found[0]}. A check without them is not a pass; try again when they are free") if found else None


PYTEST_SETTINGS = ("pytest.toml", ".pytest.toml", "pytest.ini", ".pytest.ini", "pyproject.toml", "tox.ini", "setup.cfg")


def _pytest_settings(workdir: Path) -> list[str]:
    # pytest looks for its settings in every folder above the tests, and stops with an error when it may not read them
    temp = Path(tempfile.gettempdir()).resolve()
    out = []
    for above in (workdir.resolve().parents, [temp, *temp.parents]):
        for i, d in enumerate(above):
            found = [d / n for n in (*PYTEST_SETTINGS, "conftest.py", "setup.py") if (d / n).is_file()]
            if found:  # then pytest starts there, and lists the folders on the way down
                out += [*found, *above[:i + 1]]
    return [str(p) for p in out]


NO_TESTS, NONE_PASSED = 5, 77
NONE_RAN = ("No test passed, because every test was skipped or marked as expected to fail. That checks nothing, so it is not "
            "a pass. At least one test must run and pass; if these tests cannot run here, use another check for this task.\n")
NO_FAILURE = (0, NO_TESTS, NONE_PASSED)
CUT_SHORT = ("The program ended before pytest had finished, so nobody knows how the other tests would have ended. That is not a pass. "
             "Look for code that ends the whole program, such as os._exit.\n")
_RUN_PYTEST = """
def _run_pytest():
    import os, sys
    import pytest  # before any folder of the project can offer another one
    write, pid, me, pipe, box = os.write, os.getpid, os.getpid(), os.dup(1), os.getcwd()
    os.chdir(os.path.realpath({here!r}))
    os.environ['PYTEST_XDIST_AUTO_NUM_WORKERS'] = '0'
    sys.dont_write_bytecode = True
    first = [os.path.realpath(os.path.join(box, p)) for p in {first!r}] + [os.getcwd()]
    sys.path[:0] = first
    sys.path.insert(len(first), box)
    sys.path += [os.path.realpath(os.path.join(box, p)) for p in {last!r}]

    class Seen:
        passed, failed, stopped, why = 0, 0, False, []

        def pytest_runtest_logreport(self, report):
            self.passed += report.when == 'call' and report.passed
            self.pytest_collectreport(report)

        def pytest_collectreport(self, report):
            self.failed += report.failed and not hasattr(report, 'wasxfail')
            if report.skipped and isinstance(report.longrepr, tuple):
                self.why.append(str(report.longrepr[2])[:200])

        def pytest_keyboard_interrupt(self):
            self.stopped = True

    seen = Seen()
    code = int(pytest.main(['-q', '--no-header', '-p', 'no:cacheprovider', '-p', 'no:logging', '-p', 'no:faulthandler', *{hidden!r}, '.'],
                           plugins=[seen]))
    if code in (0, {no_tests}) and (seen.failed or seen.stopped):
        print('A test failed, or pytest was told to stop before the last test, so this is not a pass.')
        code = 1
    elif not seen.passed and (code == 0 or code == {no_tests} and seen.why):
        print('Reasons given: ' + '; '.join(dict.fromkeys(seen.why[:5])) if seen.why else '')
        code = {none_passed}
    sys.stdout.flush()
    if pid() == me:  # a test can leave a copy of this process behind
        line = ({mark!r} + str(code) + chr(10)).encode()
        try:
            write(pipe, line)
        except OSError:
            write(1, line)
    sys.exit(code)
"""


def _pytest_end(r: dict, mark: str) -> tuple[int, str]:
    out, found, rest = r["stdout"].rpartition(mark)
    if not found:
        early = r["returncode"] in NO_FAILURE
        return -1 if early else r["returncode"], (CUT_SHORT if early else "") + r["stdout"]
    said, _, late = rest.partition("\n")
    return next((c for c in (int(said), r["returncode"]) if c not in NO_FAILURE), int(said)), out + late


def _pytest_section(f: Path) -> dict | None:
    try:
        if f.suffix == ".toml":
            found = tomllib.loads(f.read_text(encoding="utf-8"))
            tool = found.get("tool", {}).get("pytest") if f.name == "pyproject.toml" else found.get("pytest", {})
            return tool.get("ini_options", tool) if tool is not None else None
        ini = configparser.RawConfigParser(strict=False)
        ini.read_string(f.read_text(encoding="utf-8"))
        name = "tool:pytest" if f.name == "setup.cfg" else "pytest"
        return dict(ini[name]) if name in ini else {} if f.name.endswith("pytest.ini") else None
    except (OSError, ValueError, AttributeError, configparser.Error):
        return None


def _pythonpath(here: Path) -> list[Path]:
    # where the folders are copied, pytest does not find the settings above them
    for f in (d / n for d in (here, *here.parents) for n in PYTEST_SETTINGS):
        if f.is_file() and (section := _pytest_section(f)) is not None:
            named = section.get("pythonpath") or []
            return [(f.parent / p).resolve() for p in (shlex.split(named) if isinstance(named, str) else named)]
    return []


class PytestVerifier:
    kind = "pytest"
    inspects = "workspace"

    def __init__(self, ctx=None):
        self.ctx = ctx

    def check(self, artifact: str, contract: TaskContract,
              root: str | None = None, task=None) -> VerifyResult:
        workdir = _workdir(contract, root)
        if not workdir.is_dir():
            return _refuse(self.kind, f"no workspace at {workdir}")
        protected = _protected(self.ctx, task)
        folders, files = _folders(contract, root)
        others = [p.resolve() for p in (*folders, *((Path(root) if root else Path.cwd()) / f for f in files))]
        ran = []
        for i, d in enumerate(folders):
            mark = f"\n\x02RESULT{secrets.token_hex(16)} "
            r = self._run(d, others, folders[:i], protected, mark)
            if refused := _unread(self.kind, r):
                return refused
            code, said = _pytest_end(r, mark)
            ran.append((d, code, (said + r["stderr"])[-6000:] + _left_out(r) or f"returncode={r['returncode']}"))
        # a folder without tests is no failure beside one that has them
        failed = [text for _, code, text in ran if code not in NO_FAILURE]
        codes = {code for _, code, _ in ran}
        passed = not failed and 0 in codes
        out = _joined([(d, text) for d, _, text in ran], files)
        if not failed and not passed and NONE_PASSED in codes:
            out = NONE_RAN + out
        scores = [s if s < 1 else 0.0 for s in map(_pytest_score, failed)]
        return VerifyResult(
            passed=passed, score=1.0 if passed else min(scores, default=0.0),
            observation=out, verifier_id=self.kind,
        )

    def _run(self, workdir: Path, others: list[Path], done: list[Path], protected: list[str], mark: str) -> dict:
        from ..execute.sandbox import run_sandboxed

        here = workdir.resolve()
        hidden = [f"--ignore={p.relative_to(here)}" for p in (*map(Path, protected), *(d.resolve() for d in done))
                  if p != here and p.is_relative_to(here)]
        beside = [p for p in others if p.anchor == here.anchor and not p.is_relative_to(here) and not here.is_relative_to(p)]
        top = os.path.commonpath([here.parent, *(p.parent for p in beside)])
        first = [p for p in _pythonpath(here) if any(p.is_relative_to(d) for d in (here, *beside))]
        inside = {p: str(p.relative_to(top)) for p in (here, *beside, *first)}
        harness = _RUN_PYTEST.format(here=inside[here], first=[inside[p] for p in first], hidden=hidden, mark=mark, no_tests=NO_TESTS,
                                     last=[inside[p] for p in beside if p.is_dir()], none_passed=NONE_PASSED)
        # a program that a test starts may load this file again, and must not run the tests again
        return run_sandboxed("if __name__ == '__main__':\n    globals().pop('_run_pytest')()\n", preamble=harness,
                             allowed_paths=[(str(p), inside[p]) for p in (here, *beside)], timeout_s=120, protected_paths=protected,
                             readable_paths=_pytest_settings(workdir), **_fences(self.ctx))


def _pytest_score(output: str) -> float:
    m = re.search(r"(\d+) passed", output)
    f = re.search(r"(\d+) failed", output)
    p = int(m.group(1)) if m else 0
    fl = int(f.group(1)) if f else 0
    return p / (p + fl) if (p + fl) else 0.0


def _writable(contract: TaskContract, root: str | None) -> list[Path]:
    base = Path(root) if root else Path.cwd()
    return [(base / s).resolve() for s in contract.artifact_scope or ["."]]


def _ruff_config(writable: list[Path]) -> Path | None:
    for d in writable[0].parents:
        for name in (".ruff.toml", "ruff.toml", "pyproject.toml"):
            f = d / name
            if not f.is_file() or any(f.resolve().is_relative_to(w) for w in writable):
                continue
            if name == "pyproject.toml":
                try:
                    if "ruff" not in tomllib.loads(f.read_text(encoding="utf-8")).get("tool", {}):
                        continue
                except (OSError, ValueError):
                    continue
            return f
    return None


def _has_ignore_files(writable: list[Path]) -> bool:
    return any(n.lower() in (".gitignore", ".ignore", ".git") for w in writable for _, dirs, files in os.walk(w)
               for n in (*dirs, *files))


class RuffVerifier:
    kind = "ruff"
    inspects = "workspace"

    def check(self, artifact: str, contract: TaskContract,
              root: str | None = None) -> VerifyResult:
        from ..execute.diagnostics import outside

        writable = _writable(contract, root)
        exe = outside(shutil.which("ruff"), writable)
        if exe is None:
            return _refuse(self.kind, "ruff is not installed, so nothing was "
                                      "checked - a missing check is not a pass")
        workdir = _workdir(contract, root)
        folders, files = _folders(contract, root)
        lintable = [d for d in folders if any(d.rglob("*.py"))]
        if not workdir.is_dir() or not lintable:
            return _refuse(self.kind, f"no Python files under {', '.join(map(str, folders)) or workdir} to lint")
        found, clean = [], True
        for d in lintable:
            proc = self._run(exe, d, writable)
            if "No Python files found" in proc.stderr:
                return _refuse(self.kind, f"ruff skipped every Python file under {d}, so nothing was checked")
            clean = clean and proc.returncode == 0
            found.append((d, (proc.stdout + proc.stderr)[-4000:] or "clean"))
        return VerifyResult(
            passed=clean,
            score=1.0 if clean else 0.5,
            observation=_joined(found, files),
            verifier_id=self.kind,
        )

    def _run(self, exe: str, folder: Path, writable: list[Path]):
        here = folder.resolve()
        config = _ruff_config([here, *writable])
        return subprocess.run(  # noqa: S603
            [exe, "check", "--no-cache", "--output-format", "concise",
             *(["--config", str(config)] if config else ["--isolated"]),
             *(["--no-respect-gitignore"] if _has_ignore_files(writable) else []),
             str(here)],
            # ruff reads the paths in a --config file from the current folder, not from the file's own
            capture_output=True, text=True, timeout=120, cwd=config.parent if config else None,
        )


class JsonSchemaVerifier:
    kind = "json_schema"

    def check(self, artifact: str, contract: TaskContract,
              root: str | None = None) -> VerifyResult:
        schema = contract.output_schema or {}
        if why := refusal(self.kind, schema):
            return _refuse(self.kind, why)
        if not _validate({}, schema):
            return _refuse(self.kind, "this output_schema accepts the empty "
                                      "object {}, so it cannot tell an answer "
                                      "from its absence - require a key")
        try:
            data = json.loads(artifact)
        except json.JSONDecodeError as e:
            return VerifyResult(
                passed=False, score=0.0,
                observation=f"output is not valid JSON: {e}", verifier_id=self.kind,
            )
        errors = _validate(data, schema)
        return VerifyResult(
            passed=not errors,
            score=1.0 if not errors else max(0.0, 1.0 - 0.25 * len(errors)),
            observation="; ".join(errors) or "schema satisfied",
            verifier_id=self.kind,
        )


DEFAULT_AGREEMENT = 2 / 3


def normalize(text: str) -> str:
    s = text.strip()
    try:
        return canonical(json.loads(s))
    except (json.JSONDecodeError, ValueError):
        return re.sub(r"\s+", " ", s).strip().lower()


class SelfConsistencyVerifier:
    kind = "self_consistency"

    def __init__(self, ctx, k: int = 3):
        self.ctx = ctx
        self.k = k

    def check(self, artifact: str, contract: TaskContract,
              root: str | None = None, task=None) -> VerifyResult:
        if not artifact.strip():
            return _refuse(self.kind, "empty answer")
        backend = self.ctx.backends[self.ctx.active_local_tier() or "cloud"]
        prompt = (
            "Answer the question. Output only the answer, no preamble.\n\n"
            f"Question: {contract.goal}"
        )
        samples = [
            self.ctx.call_model(
                task if task is not None else "unattributed", backend, "verify",
                prefix="You answer concisely.", tail=prompt, tools=None,
                max_tokens=512, temperature=0.7).text
            for _ in range(self.k)
        ]
        mine = normalize(artifact)
        agreement = sum(normalize(s) == mine for s in samples) / self.k
        return VerifyResult(
            passed=agreement >= DEFAULT_AGREEMENT,
            score=agreement,
            observation=f"{agreement:.2f} of {self.k} samples agree with the answer",
            verifier_id=self.kind,
        )


class ExpectedValueVerifier:
    kind = "expected_value"

    def check(self, artifact: str, contract: TaskContract,
              root: str | None = None) -> VerifyResult:
        schema = contract.output_schema or {}
        if why := refusal(self.kind, schema):
            return _refuse(self.kind, why)
        expected = schema.get("x-expected")
        if expected is None or not _checks_something(expected):
            return VerifyResult(
                passed=False, score=0.0,
                observation="no x-expected on this task; expected_value cannot judge it",
                verifier_id=self.kind,
            )

        try:
            got = json.loads(artifact)
        except json.JSONDecodeError as e:
            return VerifyResult(passed=False, score=0.0,
                                observation=f"not JSON: {e}", verifier_id=self.kind)

        shape = _validate(got, schema)
        if shape:
            return VerifyResult(
                passed=False, score=0.0,
                observation=f"answer is not the right shape, so it cannot be "
                            f"the right value: {'; '.join(shape)}",
                verifier_id=self.kind,
            )

        exact = bool(schema.get("x-exact", False))
        wrong = list(_compare(got, expected, exact, "$"))
        return VerifyResult(
            passed=not wrong,
            score=1.0 if not wrong else 0.0,
            observation="; ".join(wrong) or "matches the expected value",
            verifier_id=self.kind,
        )


def _checks_something(expected) -> bool:
    if isinstance(expected, dict):
        return any(_checks_something(v) for v in expected.values())
    return True


def _norm_text(s: str) -> str:
    return " ".join(str(s).split()).strip().lower()


def _compare(got, expected, exact: bool, path: str):
    if isinstance(expected, dict):
        if not isinstance(got, dict):
            yield f"{path}: expected an object, got {type(got).__name__}"
            return
        for k, v in expected.items():
            if k not in got:
                yield f"{path}.{k}: missing"
            else:
                yield from _compare(got[k], v, exact, f"{path}.{k}")
        return
    if isinstance(expected, list):
        if not isinstance(got, list) or len(got) != len(expected):
            yield (f"{path}: expected {len(expected)} items, got "
                   f"{len(got) if isinstance(got, list) else type(got).__name__}")
            return
        for i, v in enumerate(expected):
            yield from _compare(got[i], v, exact, f"{path}[{i}]")
        return
    if isinstance(expected, bool) or expected is None:
        if got is not expected:
            yield f"{path}: expected {expected!r}, got {got!r}"
        return
    if isinstance(expected, (int, float)):
        try:
            g = math.nan if isinstance(got, bool) else float(got)
        except (TypeError, ValueError, OverflowError):
            yield f"{path}: expected the number {expected}, got {got!r}"
            return
        tol = max(1e-9, abs(float(expected)) * 1e-6)
        if not (math.isfinite(g) and math.isfinite(expected) and abs(g - float(expected)) <= tol):
            yield f"{path}: expected {expected}, got {got}"
        return
    a, b = (str(got), str(expected)) if exact else (_norm_text(got), _norm_text(expected))
    if a != b:
        yield f"{path}: expected {expected!r}, got {got!r}"


class ContainsAllVerifier:
    kind = "contains_all"

    def check(self, artifact: str, contract: TaskContract,
              root: str | None = None) -> VerifyResult:
        needles = (contract.output_schema or {}).get("x-contains") or []
        if not needles or any(not _norm_text(n) for n in needles):
            return _refuse(self.kind, "no x-contains on this task, or an empty "
                                      "entry in it - which every answer contains")
        hay = _norm_text(artifact)
        missing = [n for n in needles if _norm_text(n) not in hay]
        return VerifyResult(
            passed=not missing,
            score=(len(needles) - len(missing)) / len(needles),
            observation=("missing: " + ", ".join(map(repr, missing))) if missing
                        else f"all {len(needles)} required strings present",
            verifier_id=self.kind,
        )


class VerifyProgramVerifier:
    kind = "verify_program"
    inspects = "workspace"
    SCRIPT = "verify.py"

    def __init__(self, ctx=None):
        self.ctx = ctx

    def check(self, artifact: str, contract: TaskContract,
              root: str | None = None, task=None) -> VerifyResult:
        from ..execute.sandbox import run_sandboxed

        base = Path(root) if root else Path.cwd()
        scope = contract.artifact_scope or ["."]
        workdir = _workdir(contract, root)

        script = None
        if contract.grader_dir:
            cand = base / contract.grader_dir / self.SCRIPT
            if cand.exists():
                script = cand
        # grader_dir is the user's own, and protected from the task; a verify.py in the task's folders may be the model's
        # it may import the task's code, so the agent's own state stays out of reach; its own folder does not
        fences = {"allow_programs": True, "allow_reads": True}
        if script is not None:
            own = script.resolve()
            fences["protected_paths"] = [p for p in _protected(self.ctx, task) if not own.is_relative_to(p)]
        else:
            fences = {"protected_paths": _protected(self.ctx, task), **_fences(self.ctx)}
        if script is None:
            for s_ in scope:
                cand = base / s_ / self.SCRIPT
                if cand.exists():
                    script, workdir = cand, base / s_
                    break
        if script is None:
            return VerifyResult(
                passed=False, score=0.0,
                observation=(f"no {self.SCRIPT} found. grader_dir="
                             f"{contract.grader_dir!r} scope={scope} root={base}"),
                verifier_id=self.kind,
            )

        if not workdir.is_dir():
            return _refuse(self.kind, f"no workspace at {workdir}")

        nonce = secrets.token_hex(16)
        before = (
            "import os as _o\n"
            "from json.encoder import encode_basestring_ascii as _q\n"
            "try:\n    _o.remove(__file__)\nexcept OSError:\n    pass\n"
            f"_o.chdir({workdir.name!r})\n")
        harness = (
            script.read_text(encoding="utf-8")
            + "\n\ndef _verdict(_w=_o.write, _x=_o._exit, _f=float, _q=_q, _s=str):\n"
            "    try:\n"
            "        _p, _sc = check()\n"
            "        _sc = _f(_sc)\n"
            "        _sc = _sc if -1e308 < _sc < 1e308 else 0.0\n"
            "        _line = '{\"passed\": %s, \"score\": %r}' % ('true' if _p is True else 'false', _sc)\n"
            "    except BaseException as _e:\n"
            "        _line = '{\"passed\": false, \"score\": 0.0, \"error\": %s}' % _q(\n"
            "            _s(type(_e).__name__) + ': ' + _s(_e))\n"
            f"    _w(1, ('\\n\\x02RESULT{nonce}' + _line + '\\n').encode())\n"
            "    _x(0)\n\n\n"
            "_verdict()\n"
        )
        r = run_sandboxed(harness, allowed_paths=[str(workdir)], timeout_s=60, preamble=before, **fences)
        return _unread(self.kind, r) or self._read_verdict(r, nonce)

    @classmethod
    def _read_verdict(cls, r: dict, nonce: str) -> VerifyResult:
        out = r.get("stdout", "")
        marker = "\x02RESULT" + nonce
        if marker not in out:
            return VerifyResult(
                passed=False, score=0.0,
                observation=(f"{cls.SCRIPT} produced no verdict.\n"
                             f"stdout: {out[-800:]}\nstderr: {r.get('stderr','')[-800:]}"),
                verifier_id=cls.kind,
            )
        try:
            payload = json.loads(out.rsplit(marker, 1)[1].strip().splitlines()[0])
        except (json.JSONDecodeError, IndexError) as e:
            return VerifyResult(passed=False, score=0.0,
                                observation=f"unparseable verdict: {e}",
                                verifier_id=cls.kind)

        note = payload.get("error", "")
        return VerifyResult(
            passed=payload.get("passed") is True,
            score=float(payload.get("score", 0.0)),
            observation=(f"{cls.SCRIPT}: passed={payload.get('passed')} "
                         f"score={payload.get('score')}"
                         + (f" · {note}" if note else "")
                         + (f"\n{r.get('stderr','')[-400:]}" if r.get("stderr") else "")),
            verifier_id=cls.kind,
        )


def default_verifiers(ctx=None) -> dict[str, Verifier]:
    reg: dict[str, Verifier] = {
        "always_pass": AlwaysPass(),
        "pytest": PytestVerifier(ctx),
        "ruff": RuffVerifier(),
        "json_schema": JsonSchemaVerifier(),
        "expected_value": ExpectedValueVerifier(),
        "contains_all": ContainsAllVerifier(),
        "verify_program": VerifyProgramVerifier(ctx),
    }
    if ctx is not None:
        reg["self_consistency"] = SelfConsistencyVerifier(ctx)
    return reg
