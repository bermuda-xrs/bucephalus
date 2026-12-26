from __future__ import annotations

import functools
import json
import os
import re
import shutil
import stat
import subprocess
import time
import uuid
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Iterable, Iterator

from ..keystore import scrubbed
from ..paths import replace_file

BIG_FILE_BYTES = 10 * 1024 * 1024
GIT_TIMEOUT_S = 120
BATCH_FILES, BATCH_BYTES = 5000, 256 * 1024 * 1024
MANY_FILES = 100
AS_IT_IS = "* -text -filter -ident -working-tree-encoding\n"  # outranks every .gitattributes in the project
LINK = "160000"  # how git stores a repository inside another one: its commit, not its files
_REFUSED = re.compile(r"^fatal: Unable to process path (.+)$", re.M)
_PAIR = re.compile(r"^([0-9a-f]{40}) ([0-9a-f]{40})\n", re.M)
_ESCAPED = re.compile(r'\\([0-7]{3}|.)')
_ESCAPES = {"a": "\a", "b": "\b", "t": "\t", "n": "\n", "v": "\v", "f": "\f", "r": "\r"}


class ShadowUnavailable(RuntimeError):
    pass


class ShadowSlow(ShadowUnavailable):
    pass


class RestoreStopped(ShadowUnavailable):
    pass


@dataclass
class Found:
    files: dict[str, int] = field(default_factory=dict)
    left_out: list[str] = field(default_factory=list)
    links: list[str] = field(default_factory=list)


def _links_on(info: os.stat_result) -> bool:
    # the name-surrogate bit marks a symlink or a junction; a cloud placeholder (OneDrive) has a tag without it
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_reparse_tag", 0) & 0x20000000)


def _is_link(path: str) -> bool:
    try:
        return _links_on(os.lstat(path))
    except OSError:
        return False


def git_available() -> bool:
    return shutil.which("git") is not None


@functools.lru_cache
def _packs() -> bool:
    # from 2.37 on, update-index puts all large files of one call in one pack; before, each got its own
    out = subprocess.run(["git", "version"], capture_output=True, text=True, timeout=GIT_TIMEOUT_S).stdout  # noqa: S603, S607
    found = re.search(r"(\d+)\.(\d+)", out)
    return found is not None and (int(found[1]), int(found[2])) >= (2, 37)


def _ups(name: str) -> list[str]:
    return [p.as_posix() for p in PurePosixPath(name).parents][:-1]


def _within(name: str, folders: set[str]) -> bool:
    # any letter case: on Windows and macOS two spellings are one file, and elsewhere this only leaves more in place
    return bool(folders) and any(p.casefold() in folders for p in (name, *_ups(name)))


def _folded(names: Iterable[str]) -> set[str]:
    return {n.casefold() for n in names}


def _names(stdout: bytes) -> list[str]:
    return [os.fsdecode(n) for n in stdout.split(b"\0") if n]


def _printable(names: Iterable[str]) -> list[str]:
    return [os.fsencode(n).decode("utf-8", "replace") for n in sorted(names)]


def _unquoted(name: str) -> str:
    if not name.startswith('"'):
        return name
    return _ESCAPED.sub(lambda m: chr(int(m[1], 8)) if m[1].isdigit() else _ESCAPES.get(m[1], m[1]), name[1:-1])


def _delete(path: Path) -> bool:
    try:
        try:
            path.unlink(missing_ok=True)
        except PermissionError:  # Windows does not delete a read-only file
            path.chmod(stat.S_IWRITE)
            path.unlink(missing_ok=True)
    except OSError:
        return False
    return True


def _readable(path: Path) -> bool:
    try:
        with open(path, "rb") as f:
            f.read(1)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return True


def _batches(files: dict[str, int]) -> Iterator[list[str]]:
    batch, size = [], 0
    for name, n in files.items():
        if batch and (len(batch) >= BATCH_FILES or size + n > BATCH_BYTES):
            yield batch
            batch, size = [], 0
        batch.append(name)
        size += n
    if batch:
        yield batch


class ShadowRepo:
    def __init__(self, git_dir: Path, work_tree: Path, scopes: list[str]):
        self.git_dir = Path(git_dir)
        self.work_tree = Path(work_tree).resolve()
        self.scopes = scopes

    @classmethod
    def for_task(cls, ctx, task) -> ShadowRepo:
        from ..security.capabilities import is_protected, task_state_paths

        root = Path(ctx.config.root).resolve()
        state = task_state_paths(ctx, task)
        scopes = []
        for s in task.contract.artifact_scope:
            p = ctx.config.resolve(s)
            try:
                rel = p.resolve().relative_to(root)
            except ValueError:
                continue
            if rel.as_posix() == "." or is_protected(str(p), str(root), state):
                continue
            scopes.append(rel.as_posix())
        return cls(ctx.config.resolve_state("shadow") / task.id, root, scopes)

    def _git(self, *args: str, stdin: str | Iterable[str] | None = None, ok_codes: tuple = (0,), index: str | None = None,
             raw: bool = False, conf: tuple = (), timeout: float | None = None) -> subprocess.CompletedProcess:
        if not git_available():
            raise ShadowUnavailable("git is not installed")
        env = {**scrubbed(dict(os.environ)), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
               "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C", **({"GIT_INDEX_FILE": index} if index else {})}
        cmd = ["git", "--git-dir", str(self.git_dir), "--work-tree", str(self.work_tree), "--literal-pathspecs",
               "-c", f"core.hooksPath={os.devnull}", "-c", "core.autocrlf=false", "-c", "core.safecrlf=false",
               "-c", "core.quotepath=off", "-c", "user.name=bucephalus", "-c", "user.email=bucephalus@localhost",
               "-c", "commit.gpgsign=false", "-c", "gc.auto=0", "-c", "maintenance.auto=false", *conf, *args]
        if stdin is not None:
            stdin = stdin.encode() if isinstance(stdin, str) else b"".join(os.fsencode(n) + b"\0" for n in stdin)
        try:
            r = subprocess.run(cmd, cwd=self.work_tree, env=env, capture_output=True, input=stdin,  # noqa: S603
                               timeout=GIT_TIMEOUT_S if timeout is None else timeout)
        except subprocess.TimeoutExpired:
            raise ShadowSlow(f"git {args[0]} took longer than {GIT_TIMEOUT_S} s") from None
        r.stderr = r.stderr.decode("utf-8", "surrogateescape")
        if not raw:
            r.stdout = r.stdout.decode("utf-8", "replace")
        if r.returncode not in ok_codes:
            why = (r.stderr or ("" if raw else r.stdout)).strip()[:300]
            raise ShadowUnavailable(f"git {args[0]} failed: {why.encode('utf-8', 'replace').decode()}")
        return r

    def ensure(self) -> None:
        if not (self.git_dir / "HEAD").exists():
            self.git_dir.mkdir(parents=True, exist_ok=True)
            self._git("init", "--quiet")
        attributes = self.git_dir / "info" / "attributes"
        if not attributes.is_file() or attributes.read_text(encoding="utf-8") != AS_IT_IS:
            (self.git_dir / "index").unlink(missing_ok=True)  # git would keep the changed copy of a file that looks untouched
            attributes.parent.mkdir(exist_ok=True)
            attributes.write_text(AS_IT_IS, encoding="utf-8", newline="\n")

    @contextmanager
    def _index(self, keep: bool) -> Iterator[str]:
        # each use has its own copy: the lock of a git that was stopped, or still runs after a crash, blocks nobody
        main, own = self.git_dir / "index", self.git_dir / f"index-{uuid.uuid4().hex[:12]}"
        with suppress(FileNotFoundError):
            shutil.copy2(main, own)  # with its time: git compares it with the times of the files
        try:
            yield str(own)
        finally:
            with suppress(OSError):
                if keep and own.exists():
                    replace_file(own, main)
            for p in (own, own.with_name(own.name + ".lock")):
                with suppress(OSError):
                    p.unlink(missing_ok=True)

    def _walk(self, stored: Iterable[str]) -> Found:
        found, known = Found(), {f for n in stored for f in _ups(n)}
        stack = []
        for s in self.scopes:
            steps = [*reversed(_ups(s)), s]
            if link := next((p for p in steps if _is_link(str(self.work_tree / p))), None):
                found.links.append(link)
            elif (self.work_tree / s).is_dir():
                stack.append(s)
            elif (self.work_tree / s).is_file():
                self._sort(found, s, (self.work_tree / s).stat())
        while stack:
            folder = stack.pop()
            try:
                with os.scandir(self.work_tree / folder) as listed:
                    entries = [(e.name, e.stat(follow_symlinks=False)) for e in listed]
            except OSError:
                found.left_out.append(folder)
                continue
            if folder not in known and folder not in self.scopes and self._installed(folder, entries):
                found.left_out.append(folder)
                continue
            for name, info in entries:
                path = f"{folder}/{name}"
                if _links_on(info):
                    found.links.append(path)
                elif name.casefold() == ".git":
                    found.left_out.append(path)
                elif stat.S_ISDIR(info.st_mode):
                    stack.append(path)
                else:
                    self._sort(found, path, info)
        found.left_out += found.links
        return found

    @staticmethod
    def _installed(folder: str, entries: list) -> bool:
        return PurePosixPath(folder).name == "node_modules" or any(name == "pyvenv.cfg" for name, _ in entries)

    @staticmethod
    def _sort(found: Found, path: str, info: os.stat_result) -> None:
        if stat.S_ISREG(info.st_mode) and info.st_size <= BIG_FILE_BYTES:
            found.files[path] = info.st_size
        else:
            found.left_out.append(path)

    def _stage(self, index: str) -> Found:
        until = time.monotonic() + GIT_TIMEOUT_S
        stored = set(_names(self._git("ls-files", "-z", index=index, raw=True).stdout))
        found = self._walk(stored)
        self._forget(index, stored - found.files.keys())
        many = len(found.files.keys() - stored) > MANY_FILES and _packs()
        for batch in _batches(found.files):
            refused = self._add(index, batch, until, ("-c", "core.bigFileThreshold=1") if many else ())
            self._forget(index, stored & refused)
            found.left_out += refused
        return found

    def _forget(self, index: str, names: Iterable[str]) -> None:
        if names := list(names):
            self._git("update-index", "--force-remove", "-z", "--stdin", stdin=names, index=index)

    def _add(self, index: str, names: list[str], until: float, conf: tuple) -> set[str]:
        refused: set[str] = set()
        while names:
            left = until - time.monotonic()
            if left <= 0:
                raise ShadowSlow(f"git update-index took longer than {GIT_TIMEOUT_S} s")
            r = self._git("update-index", "--add", "--remove", "--replace", "-z", "--stdin", stdin=names, index=index,
                          ok_codes=(0, 128), conf=conf, timeout=left)
            if r.returncode == 0:
                break
            bad = {n for n in names if not _readable(self.work_tree / n)} or set(_REFUSED.findall(r.stderr)) & set(names)
            if not bad:
                raise ShadowUnavailable(f"git update-index failed: {_printable([r.stderr.strip()[:300]])[0]}")
            refused |= bad
            names = [n for n in names if n not in bad]
        return refused

    def checkpoint(self, label: str) -> str | None:
        if not self.scopes:
            return None
        self.ensure()
        with self._index(keep=True) as index:
            found = self._stage(index)
            return self._commit(index, f"{label}\n\n{json.dumps({'left_out': found.left_out, 'links': found.links})}\n")

    def _commit(self, index: str, message: str) -> str:
        try:
            self._git("commit", "--allow-empty", "--no-verify", "-q", "-F", "-", index=index, stdin=message)
            return self._git("rev-parse", "HEAD").stdout.strip()
        except ShadowSlow:
            raise
        except ShadowUnavailable:  # HEAD is still locked by a git that was stopped
            tree = self._git("write-tree", index=index).stdout.strip()
            sha = self._git("commit-tree", tree, "-F", "-", stdin=message).stdout.strip()
            self._git("update-ref", f"refs/kept/{sha}", sha)
            return sha

    def snapshot(self) -> str:
        self.ensure()
        with self._index(keep=False) as index:
            self._stage(index)
            return self._git("write-tree", index=index).stdout.strip()

    def _tree(self, sha: str) -> dict[str, str]:
        rows = _names(self._git("ls-tree", "-r", "-z", "--full-tree", sha, raw=True).stdout)
        return {name: what for what, name in (row.split("\t", 1) for row in rows)}

    def _notes(self, sha: str) -> dict:
        try:
            got = json.loads(self._git("log", "-1", "--format=%b", sha).stdout)
        except ValueError:  # version 31 and older kept no list
            got = {}
        return {"left_out": got.get("left_out", []), "links": got.get("links", [])}

    def lacking(self, sha: str) -> list[str]:
        return _printable(n for n in self._notes(sha)["left_out"] if not os.path.lexists(self.work_tree / n))

    def restore(self, sha: str, saved: str | None = None) -> list[str]:
        self.ensure()
        saved = saved or self.checkpoint("before a restore")
        now, notes = self._tree(saved), self._notes(saved)
        if notes["links"]:
            raise ShadowUnavailable("the scope contains a link (" + ", ".join(_printable(notes["links"])[:5]) + "); a restore "
                                    "could delete files where it points. Remove it, then rewind")
        want = self._tree(sha)
        unknown = self._notes(sha)["left_out"] + [n for n, what in want.items() if what.startswith(LINK)]
        not_held, not_saved = _folded(unknown), _folded(notes["left_out"])
        gone = [n for n in now if n not in want and not _within(n, not_held)]
        new = [n for n, what in want.items() if now.get(n) != what and not what.startswith(LINK) and not _within(n, not_saved)]
        targets = _folded(new)
        if under := [n for n in notes["left_out"] if targets.intersection(_ups(n.casefold()))]:
            raise ShadowUnavailable(f"{', '.join(_printable(under)[:5])} could not be saved in a checkpoint, and its folder would "
                                    "be replaced by a file. Move it, then rewind")
        kept = {*notes["left_out"], *(n for n in unknown if os.path.lexists(self.work_tree / n))}
        try:
            kept.update(self._clear(gone))
            kept.update(self._bring_back(sha, now, new))
        except ShadowUnavailable as e:
            raise RestoreStopped(str(e)) from e
        return _printable(kept)

    def _clear(self, names: list[str]) -> list[str]:
        stuck = [n for n in names if not _delete(self.work_tree / n)]
        scopes = set(self.scopes)
        for folder in sorted({f for n in names for f in _ups(n)}, key=len, reverse=True):
            if any(s in scopes for s in _ups(folder)):
                with suppress(OSError):
                    (self.work_tree / folder).rmdir()
        return stuck

    def _bring_back(self, sha: str, now: dict[str, str], names: list[str]) -> list[str]:
        # a file that came after the checkpoint is in no checkpoint, so it is not replaced
        kept = [n for n in names if n not in now and self._is_other_file(n)]
        names = [n for n in names if n not in set(kept)]
        if not names:
            return kept
        with self._index(keep=True) as index:
            self._git("read-tree", "--reset", sha, index=index)
            done = self._git("checkout-index", "-f", "-u", "-z", "--stdin", stdin=names, ok_codes=(0, 1), index=index)
            if done.returncode:  # after an error it does not note which files it wrote
                self._git("update-index", "-q", "--refresh", ok_codes=(0, 1), index=index)
            stuck = set(names).intersection(_names(self._git("diff-files", "--name-only", "-z", index=index, raw=True).stdout))
        if lost := [n for n in stuck if not os.path.lexists(self.work_tree / n)]:
            raise ShadowUnavailable(f"{', '.join(_printable(lost)[:5])} could not be written")
        return [*kept, *stuck]

    def _is_other_file(self, name: str) -> bool:
        path = self.work_tree / name
        return os.path.lexists(path) and not path.is_dir()

    def diffs(self, pairs: list[tuple[str, str]]) -> list[tuple[list[str], str]]:
        shas = list(dict.fromkeys(s for pair in pairs for s in pair))
        got = self._git("cat-file", "--batch-check=%(objectname)", stdin="".join(f"{s}^{{tree}}\n" for s in shas)).stdout.splitlines()
        if missing := [g for g in got if g.endswith(" missing")]:
            raise ShadowUnavailable(f"git diff failed: {missing[0]}")
        tree = dict(zip(shas, got))
        wanted = [(tree[a], tree[b]) for a, b in pairs]
        changed = list(dict.fromkeys((a, b) for a, b in wanted if a != b))
        if not changed:
            return [([], "")] * len(pairs)
        out = self._git("diff-tree", "--stdin", "-r", "--raw", "-p", "-M", "--no-color", "--no-ext-diff", "--no-textconv",
                        stdin="".join(f"{a} {b}\n" for a, b in changed)).stdout
        _, *parts = _PAIR.split(out)
        by_pair = {(a, b): _names_and_text(body) for a, b, body in zip(parts[::3], parts[1::3], parts[2::3])}
        return [by_pair.get(pair, ([], "")) for pair in wanted]

    def diff(self, a: str, b: str) -> str:
        return self.diffs([(a, b)])[0][1]

    def changed(self, a: str, b: str) -> list[str]:
        return self.diffs([(a, b)])[0][0]

    def log(self) -> list[tuple[str, str]]:
        if not (self.git_dir / "HEAD").exists():
            return []
        r = self._git("log", "--format=%H %s")
        return [tuple(line.split(" ", 1)) for line in r.stdout.splitlines() if line]


def _names_and_text(body: str) -> tuple[list[str], str]:
    head, _, text = body.partition("\n\n")
    names = [_unquoted(line.rsplit("\t", 1)[1]) for line in head.split("\n") if line.startswith(":")]
    return names, text.replace("\r\n", "\n").replace("\r", "\n")
