from pathlib import Path

LIMIT = 1000
SRC = Path(__file__).resolve().parents[1] / "src" / "agent"


def test_no_source_file_passes_the_line_limit():
    over = {
        p.relative_to(SRC).as_posix(): n
        for p in sorted(SRC.rglob("*.py"))
        if (n := len(p.read_text(encoding="utf-8").splitlines())) > LIMIT
    }
    assert not over, f"split these files under {LIMIT} lines: {over}"
