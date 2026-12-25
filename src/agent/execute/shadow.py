from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path
from ..keystore import scrubbed

BIG_FILE_BYTES = 10 * 1024 * 1024
GIT_TIMEOUT_S = 120
AS_IT_IS = "* -text -filter -ident -working-tree-encoding\n"  # outranks every .gitattributes in the project


class ShadowUnavailable(RuntimeError):
    pass


def _is_link(path: str) -> bool:
    import stat as st

    try:
        info = os.lstat(path)
    except OSError:
        return False
    # the name-surrogate bit marks a symlink or a junction; a cloud placeholder (OneDrive) has a tag without it
    return st.S_ISLNK(info.st_mode) or bool(getattr(info, "st_reparse_tag", 0) & 0x20000000)


def _ignore_literal(path: str) -> str:
    return re.sub(r"([\\*?\[\]!# ])", r"\\\1", path)


def git_available() -> bool:
    return shutil.which("git") is not None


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

    def _git(self, *args: str, stdin: str | None = None, ok_codes: tuple = (0,),
             index: str | None = None) -> subprocess.CompletedProcess:
        if not git_available():
            raise ShadowUnavailable("git is not installed")
        env = {**scrubbed(dict(os.environ)), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
               "GIT_TERMINAL_PROMPT": "0", **({"GIT_INDEX_FILE": index} if index else {})}
        cmd = ["git", "--git-dir", str(self.git_dir), "--work-tree", str(self.work_tree),
               "-c", f"core.hooksPath={os.devnull}", "-c", "core.autocrlf=false", "-c", "core.safecrlf=false",
               "-c", "core.quotepath=off", "-c", "user.name=bucephalus", "-c", "user.email=bucephalus@localhost",
               "-c", "commit.gpgsign=false", *args]
        r = subprocess.run(cmd, cwd=self.work_tree, env=env, capture_output=True, text=True,  # noqa: S603
                           encoding="utf-8", errors="replace", timeout=GIT_TIMEOUT_S, input=stdin)
        if r.returncode not in ok_codes:
            raise ShadowUnavailable(f"git {args[0]} failed: {(r.stderr or r.stdout).strip()[:300]}")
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

    def _links(self) -> list[str]:
        out = []
        for s in self.scopes:
            cur = self.work_tree
            for part in Path(s).parts:
                cur = cur / part
                if _is_link(str(cur)):
                    out.append(cur.relative_to(self.work_tree).as_posix())
                    break
            else:
                cur = None
            if cur is not None:
                continue
            stack = [self.work_tree / s]
            while stack:
                d = stack.pop()
                try:
                    entries = list(os.scandir(d))
                except OSError:
                    continue
                for e in entries:
                    if _is_link(e.path):
                        out.append(Path(e.path).relative_to(self.work_tree).as_posix())
                    elif e.is_dir(follow_symlinks=False):
                        stack.append(Path(e.path))
        return out

    def _big_files(self) -> list[str]:
        out = []
        for s in self.scopes:
            for p in (self.work_tree / s).rglob("*"):
                try:
                    if p.is_file() and p.stat().st_size > BIG_FILE_BYTES:
                        out.append(p.relative_to(self.work_tree).as_posix())
                except OSError:
                    continue
        return out

    def _stage(self, index: str | None = None) -> None:
        links = self._links()
        self._git("add", "-A", "-f", "--ignore-errors", "--", *self.scopes,
                  *(f":(exclude){x}" for x in links), ok_codes=(0, 1), index=index)
        if links:
            self._git("rm", "-r", "--cached", "-q", "--ignore-unmatch", "--", *links, index=index)
        big = self._big_files()
        if big:
            self._git("rm", "--cached", "-q", "--ignore-unmatch", "--", *(f":(literal){b}" for b in big), index=index)

    def checkpoint(self, label: str) -> str | None:
        if not self.scopes:
            return None
        self.ensure()
        self._stage()
        self._git("commit", "--allow-empty", "--no-verify", "-q", "-m", label)
        return self._git("rev-parse", "HEAD").stdout.strip()

    def snapshot(self) -> str:
        import tempfile

        self.ensure()
        with tempfile.TemporaryDirectory(prefix="bucephalus-idx-") as d:
            index = str(Path(d) / "index")
            self._stage(index)
            return self._git("write-tree", index=index).stdout.strip()

    def restore(self, sha: str) -> list[str]:
        links = self._links()
        if links:
            raise ShadowUnavailable("the scope contains a link (" + ", ".join(links[:5]) + "); a restore could delete "
                                    "files where it points. Remove it, then rewind")
        self.ensure()
        dirs = [self.work_tree / s for s in self.scopes if (self.work_tree / s).is_dir()]
        big = self._big_files()
        self._git("read-tree", "--reset", sha)
        tracked = set(self._git("ls-files", "-z").stdout.split("\0"))
        if under := [b for b in big if tracked & {p.as_posix() for p in Path(b).parents}]:
            raise ShadowUnavailable(f"{', '.join(under[:5])} is too big to be in a checkpoint, and its folder would be "
                                    "replaced by a file. Move it, then rewind")
        if big:
            self._git("rm", "-f", "--cached", "-q", "--ignore-unmatch", "--", *(f":(literal){b}" for b in big))
        self._git("checkout-index", "-a", "-f")
        self._git("clean", "-fdxq", *(f"--exclude=/{_ignore_literal(b)}" for b in big), "--", *self.scopes)
        for d in dirs:
            d.mkdir(parents=True, exist_ok=True)
        return big

    def diff(self, a: str, b: str) -> str:
        return self._git("diff", "--no-color", "--no-ext-diff", a, b, "--", *self.scopes).stdout

    def changed(self, a: str, b: str) -> list[str]:
        return [n for n in self._git("diff", "--name-only", "-z", a, b, "--", *self.scopes).stdout.split("\0") if n]

    def log(self) -> list[tuple[str, str]]:
        if not (self.git_dir / "HEAD").exists():
            return []
        r = self._git("log", "--format=%H %s")
        return [tuple(line.split(" ", 1)) for line in r.stdout.splitlines() if line]
