from __future__ import annotations

import os
import stat
import time
from pathlib import Path

from .execute.shadow import _is_link


class UnsafeScope(RuntimeError):
    ...


PROTECTED = frozenset({"anchor", "skills_store", "src", "tests", "bench", "spec", "docs", "examples", ".git", "themes",
                       "assets"})


def _check(root: Path, target: Path, rel: str, what: str) -> None:
    if target == root:
        raise UnsafeScope(f"{what} {rel!r} resolves to the project root")
    try:
        inside = target.relative_to(root)
    except ValueError as e:
        raise UnsafeScope(f"{what} {rel!r} resolves outside the project root") from e
    if inside.parts[0].casefold() in PROTECTED:
        raise UnsafeScope(f"refusing {what} {rel!r}: {inside.parts[0]!r} is protected")


def _inside(root: Path, rel: str, what: str, emptied: list[Path]) -> Path:
    target = Path(os.path.normpath(root / rel))
    _check(root, target, rel, what)
    for p in (*reversed(target.parents), target):
        if p in emptied:  # no link below it is left when the fixtures are written
            return target
        if p != root and p.is_relative_to(root) and _is_link(str(p)) and (p != target or what == "fixture"):
            raise UnsafeScope(f"refusing {what} {rel!r}: {p.relative_to(root).as_posix()!r} is a link to another place")
    if not _is_link(str(target)):
        _check(root, target.resolve(), rel, what)
    return target


def reset_workspace(root: str | Path, artifact_scope: list[str],
                    fixtures: dict[str, str] | None) -> list[Path]:
    root = Path(root).resolve()
    scopes = [_inside(root, rel, "artifact_scope", []) for rel in artifact_scope or []]
    files = [(_inside(root, rel, "fixture", scopes), content) for rel, content in (fixtures or {}).items()]
    cleared: list[Path] = []
    for target in scopes:
        if _is_link(str(target)):
            _remove(target)
        elif target.exists():
            _empty(target)
        else:
            continue
        cleared.append(target)
    for path, content in files:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return cleared


def _empty(target: Path) -> None:
    folders = [target] if target.is_dir() else []
    while folders:
        for e in list(os.scandir(folders.pop())):
            if not _is_link(e.path) and e.is_dir(follow_symlinks=False):
                folders.append(Path(e.path))
            else:
                _remove(Path(e.path))


def _remove(path: Path, attempts: int = 5) -> None:
    last: Exception | None = None
    for attempt in range(attempts):
        try:
            path.unlink()  # a link or a junction goes, what it points to stays
            return
        except PermissionError as e:
            last = e
            if not _is_link(str(path)):  # chmod would reach through a link
                try:
                    os.chmod(path, stat.S_IWRITE)
                except OSError:
                    pass
            time.sleep(0.1 * (attempt + 1))
        except FileNotFoundError:
            return
    raise UnsafeScope(
        f"could not delete {path} after {attempts} attempts: {last}. "
        "A stale file here can be graded as this run's answer, so the "
        "run is stopped rather than risking a fabricated pass. "
        "Something holds a handle on it - on Windows this is usually "
        "OneDrive or an indexer; excluding the work/ directory from "
        "sync fixes it permanently."
    )
