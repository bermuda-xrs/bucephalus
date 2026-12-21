from __future__ import annotations

import re
import sys
from pathlib import Path

DATED = re.compile(r"## \S.* - (\d{4}-\d{2}-\d{2})(?: \(.+\))?")
ROW = re.compile(r"^\| (D\d+) \|", re.MULTILINE)
SECTION = re.compile(r"^## (D\d+)\b", re.MULTILINE)


def changelog_fragments(root: Path) -> list[Path]:
    return sorted(p for p in (root / "changes").glob("*.md") if p.name != "README.md")


def deferred_fragments(root: Path) -> list[Path]:
    return sorted((root / "changes" / "deferred").glob("*.md"))


def _lines(p: Path) -> list[str]:
    return p.read_text(encoding="utf-8").strip().splitlines()


def _changelog_problem(lines: list[str]) -> str | None:
    if not lines or not DATED.fullmatch(lines[0]):
        return "the first line must be '## <title> - YYYY-MM-DD', optionally followed by ' (<note>)'"
    if any(x.startswith(("# ", "## ")) for x in lines[1:]):
        return "holds a second '#' or '##' heading; one fragment is one entry"
    if not any(x.strip() for x in lines[1:]):
        return "has a heading and no body"
    return None


def _deferred_problem(name: str, lines: list[str], taken: set[str]) -> str | None:
    d = name.removesuffix(".md")
    if not re.fullmatch(r"D\d+", d):
        return "the file name must be D<n>.md"
    if not lines or not re.fullmatch(rf"\| {d} \| .+ \|", lines[0]):
        return f"the first line must be the index row '| {d} | <state> |'"
    heads = [x for x in lines[1:] if x.startswith(("# ", "## "))]
    if len(heads) != 1 or not re.match(rf"## {d}\b", heads[0]):
        return f"must hold exactly one heading, '## {d} - <title>'"
    if not any(x.strip() for x in lines[lines.index(heads[0]) + 1:]):
        return "has a section heading and no body"
    if d in taken:
        return f"{d} is already in docs/DEFERRED.md; take the next free number"
    return None


def problems(root: Path) -> list[str]:
    out = []
    for p in changelog_fragments(root):
        if why := _changelog_problem(_lines(p)):
            out.append(f"changes/{p.name}: {why}")
    text = (root / "docs" / "DEFERRED.md").read_text(encoding="utf-8")
    rows, sections = ROW.findall(text), set(SECTION.findall(text))
    out += [f"docs/DEFERRED.md: index row {d} has no '## {d}' section" for d in rows if d not in sections]
    for p in deferred_fragments(root):
        if why := _deferred_problem(p.name, _lines(p), set(rows) | sections):
            out.append(f"changes/deferred/{p.name}: {why}")
    return out


def fold(root: Path) -> list[str]:
    if bad := problems(root):
        raise SystemExit("\n".join(bad))
    log, items = changelog_fragments(root), deferred_fragments(root)
    if log:
        path = root / "CHANGELOG.md"
        text = path.read_text(encoding="utf-8")
        at = text.index("\n## ") + 1
        newest = sorted(log, key=lambda p: (DATED.fullmatch(_lines(p)[0])[1], p.name), reverse=True)
        block = "".join("\n".join(_lines(p)) + "\n\n" for p in newest)
        path.write_text(text[:at] + block + text[at:], encoding="utf-8")
    if items:
        path = root / "docs" / "DEFERRED.md"
        head, rest = path.read_text(encoding="utf-8").split("\n---\n", 1)
        parts = [_lines(p) for p in sorted(items, key=lambda p: int(p.stem[1:]))]
        rows = "".join(lines[0] + "\n" for lines in parts)
        sections = "".join("\n".join(lines[1:]).strip() + "\n\n" for lines in reversed(parts))
        path.write_text(head + rows + "\n---\n\n" + sections + rest.lstrip("\n"), encoding="utf-8")
    done = [*log, *items]
    for p in done:
        p.unlink()
    return [p.relative_to(root).as_posix() for p in done]


def main(argv: list[str]) -> int:
    root = Path(__file__).resolve().parents[1]
    if argv == ["--check"]:
        bad = problems(root)
        print("\n".join(bad) or "fragments: ok")
        return 1 if bad else 0
    if argv:
        print("usage: python scripts/fold_fragments.py [--check]")
        return 2
    print("\n".join(f"folded {name}" for name in fold(root)) or "no fragments to fold")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
