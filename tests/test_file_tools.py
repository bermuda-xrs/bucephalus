from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from agent.execute.loop import run_task
from agent.execute.tools import files
from agent.execute.tools.files import (
    tool_apply_patch, tool_edit_file, tool_edit_lines, tool_glob, tool_grep, tool_read_file, tool_search, tool_write_file)
from agent.kernel.tasks import create_task

CR, LF, BS = chr(13), chr(10), chr(92)
CRLF = CR + LF
UNSAVEABLE = "x = " + chr(0xD800) + LF
FINAL = '<final>{"answer": "ok"}</final>'

AWKWARD = {
    "windows endings": f"one{CRLF}word here{CRLF}three{CRLF}",
    "linux endings": f"one{LF}word here{LF}three{LF}",
    "old mac endings": f"one{CR}word here{CR}three{CR}",
    "mixed endings": f"one{CRLF}word here{LF}{CRLF}three{LF}{LF}four{CRLF}",
    "no last line break": f"one{LF}word here{LF}three",
    "windows endings, no last line break": f"one{CRLF}word here{CRLF}three",
    "one line": "word here",
    "spaces at the ends": f"  one  {LF}word here{LF}\t three \t{CRLF}   {LF}",
    "brackets and signs": f"@@ -1,2 +1,2 @@{LF}word here{LF}[a](b){{c}} $^.*+?|{BS}{LF}",
    "emoji and accents": f"caf\u00e9 \U0001f40e{CRLF}word here{CRLF}\u0392\u03bf\u03c5\u03ba{CRLF}",
    "line breaks only python sees": f"a{chr(12)}b{chr(0x2028)}c{chr(0x85)}d{CRLF}word here{CRLF}",
    "byte order mark": f"{chr(0xFEFF)}one{CRLF}word here{CRLF}",
    "huge": f"filler line{CRLF}" * 30_000 + f"word here{LF}" + f"filler line{CRLF}" * 10,
}


@pytest.fixture(params=AWKWARD, ids=[k.replace(" ", "-") for k in AWKWARD])
def awkward(request, workspace):
    text = AWKWARD[request.param]
    (workspace / "f.txt").write_bytes(text.encode("utf-8"))
    return text


@pytest.fixture
def by_line(ctx):
    ctx.backends["cloud"].cfg.edit_format = "hashline"
    return ctx


def _put(workspace, text: str, name="f.txt") -> Path:
    p = workspace / name
    p.write_bytes(text.encode("utf-8"))
    return p


def _bytes(workspace, name="f.txt") -> str:
    return (workspace / name).read_bytes().decode("utf-8")


def _first_difference(got: str, want: str):  # pytest's own diff of the huge file takes minutes
    at = len(os.path.commonprefix([got, want]))
    return None if got == want else (at, got[at:at + 40], want[at:at + 40])


def _anchor(ctx, task, text: str) -> str:
    ctx.config.long_files = "elide"
    shown = tool_read_file(ctx, task, "work/f.txt")["content"]
    return next(ln.split("|", 1)[0] for ln in shown.split(LF) if ln.split("|", 1)[-1] == text)


def _all_shown(ctx, task) -> str:
    ctx.config.long_files = "elide"
    return tool_read_file(ctx, task, "work/f.txt")["content"]


def test_edit_file_changes_only_the_edited_word_of_awkward_text(ctx, task, workspace, awkward):
    assert tool_edit_file(ctx, task, "work/f.txt", "word", "WORD")["ok"]
    assert _first_difference(_bytes(workspace), awkward.replace("word", "WORD")) is None


def test_apply_patch_changes_only_the_edited_line_of_awkward_text(ctx, task, workspace, awkward):
    assert tool_apply_patch(ctx, task, "work/f.txt", f"@@{LF}-word here{LF}+WORD here{LF}")["ok"]
    assert _first_difference(_bytes(workspace), awkward.replace("word", "WORD")) is None


def test_edit_lines_changes_only_the_edited_line_of_awkward_text(by_line, task, workspace, awkward, monkeypatch):
    monkeypatch.setattr(files, "MAX_READ_CHARS", 10**6)
    a = _anchor(by_line, task, "word here")
    assert tool_edit_lines(by_line, task, "work/f.txt", a, a, "WORD here")["ok"]
    assert _first_difference(_bytes(workspace), awkward.replace("word", "WORD")) is None


def test_write_file_changes_only_the_rewritten_line_of_awkward_text(ctx, task, workspace, awkward, monkeypatch):
    monkeypatch.setattr(files, "MAX_READ_CHARS", 10**6)
    assert tool_write_file(ctx, task, "work/f.txt", _all_shown(ctx, task).replace("word", "WORD"))["ok"]
    assert _first_difference(_bytes(workspace), awkward.replace("word", "WORD")) is None


def test_the_searching_tools_find_the_line_in_awkward_text(ctx, task, awkward):
    for pattern in ("word here", "w.*d h(er)+e"):
        assert [m["text"] for m in tool_grep(ctx, task, pattern, "work")["matches"]] == ["word here"]
    assert tool_glob(ctx, task, "*.txt", "work")["matches"] == ["f.txt"]


def test_an_edit_keeps_the_endings_of_the_lines_it_only_quotes(ctx, task, workspace):
    text = f"a{CRLF}b{LF}c{CRLF}d{LF}e{CRLF}"
    _put(workspace, text)
    assert tool_edit_file(ctx, task, "work/f.txt", f"a{LF}b{LF}c{LF}d", f"a{LF}b{LF}new{LF}c{LF}d")["ok"]
    assert _bytes(workspace) == text.replace("c", f"new{CRLF}c")
    _put(workspace, text)
    patch = f"@@{LF} a{LF}+x{LF}+y{LF} b{LF}-c{LF} d{LF}"
    assert tool_apply_patch(ctx, task, "work/f.txt", patch)["ok"]
    assert _bytes(workspace) == f"a{CRLF}x{CRLF}y{CRLF}b{LF}d{LF}e{CRLF}"


def test_added_lines_take_the_ending_the_file_uses(by_line, task, workspace):
    for nl in (LF, CRLF):
        _put(workspace, f"a{nl}b{nl}")
        assert tool_edit_file(by_line, task, "work/f.txt", "a", f"a{LF}a2")["ok"]
        assert tool_apply_patch(by_line, task, "work/f.txt", f"@@{LF} b{LF}+c{LF}")["ok"]
        c = _anchor(by_line, task, "c")
        assert tool_edit_lines(by_line, task, "work/f.txt", c, c, f"c{LF}d")["ok"]
        assert _bytes(workspace) == nl.join(["a", "a2", "b", "c", "d", ""])


def test_lines_added_to_a_log_with_redrawn_lines_end_as_its_lines_do(ctx, task, workspace):
    text = f"1%{CR}2%{CR}3%{CR}done{LF}"
    _put(workspace, text)
    assert tool_apply_patch(ctx, task, "work/f.txt", f"@@{LF}+next{LF}")["ok"]
    assert _bytes(workspace) == f"{text}next{LF}"


def test_a_new_file_keeps_the_endings_the_model_wrote(ctx, task, workspace):
    for i, text in enumerate((f"a{LF}b{LF}", f"a{CRLF}b{CRLF}", f"a{CRLF}b{LF}", "a", "")):
        r = tool_write_file(ctx, task, f"work/new{i}.txt", text)
        assert r["ok"] and r["bytes"] == len(text) and _bytes(workspace, f"new{i}.txt") == text


def test_write_file_can_turn_a_file_into_windows_endings(ctx, task, workspace):
    _put(workspace, f"a{LF}b{LF}")
    tool_write_file(ctx, task, "work/f.txt", f"a{CRLF}b{CRLF}")
    assert _bytes(workspace) == f"a{CRLF}b{CRLF}"


def test_write_file_can_replace_a_file_that_is_not_text(ctx, task, workspace):
    (workspace / "f.txt").write_bytes(bytes(range(256)))
    assert tool_write_file(ctx, task, "work/f.txt", f"a{LF}b{LF}")["ok"]
    assert _bytes(workspace) == f"a{LF}b{LF}"


def _writes(ctx, task):
    a = _anchor(ctx, task, "x = 1")
    return {
        "write_file": lambda bad: tool_write_file(ctx, task, "work/f.txt", bad),
        "edit_file": lambda bad: tool_edit_file(ctx, task, "work/f.txt", f"x = 1{LF}", bad),
        "apply_patch": lambda bad: tool_apply_patch(ctx, task, "work/f.txt", f"@@{LF}-x = 1{LF}+{bad}"),
        "edit_lines": lambda bad: tool_edit_lines(ctx, task, "work/f.txt", a, a, bad),
    }


@pytest.mark.parametrize("tool", ["write_file", "edit_file", "apply_patch", "edit_lines"])
def test_a_character_that_cannot_be_saved_leaves_the_file_as_it_was(by_line, task, workspace, tool):
    _put(workspace, f"x = 1{LF}y = 2{LF}")
    with pytest.raises(UnicodeEncodeError):
        _writes(by_line, task)[tool](UNSAVEABLE)
    assert _bytes(workspace) == f"x = 1{LF}y = 2{LF}"
    assert os.listdir(workspace) == ["f.txt"]


@pytest.mark.parametrize("tool", ["write_file", "edit_file", "apply_patch", "edit_lines"])
def test_a_full_disk_leaves_the_file_as_it_was_and_no_temporary_file(by_line, task, workspace, tool, monkeypatch):
    _put(workspace, f"x = 1{LF}y = 2{LF}")
    write = _writes(by_line, task)[tool]
    real = open

    class Full:
        def __init__(self, fh):
            self.fh = fh

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self.fh.close()

        def write(self, data):
            self.fh.write(data[:3])
            raise OSError(28, "No space left on device")

    def full(p, mode="r", *a, **k):
        fh = real(p, mode, *a, **k)
        return Full(fh) if {"w", "x"} & set(mode) else fh

    with monkeypatch.context() as m:
        m.setattr("builtins.open", full)
        m.setattr("io.open", full)
        with pytest.raises(OSError, match="No space left"):
            write("x = 5" + LF)
    assert _bytes(workspace) == f"x = 1{LF}y = 2{LF}"
    assert os.listdir(workspace) == ["f.txt"]


def test_a_failed_new_file_leaves_nothing_behind(ctx, task, workspace):
    with pytest.raises(UnicodeEncodeError):
        tool_write_file(ctx, task, "work/deep/new.txt", UNSAVEABLE)
    assert os.listdir(workspace) == []


def test_in_a_run_the_model_is_told_that_the_character_cannot_be_saved(ctx, task, workspace):
    _put(workspace, f"x = 1{LF}")
    ctx.config.autonomy.approve_scoped_writes = True
    t = create_task(ctx.conn, ctx.log, task.contract, task.budget)
    act = '<action tool="write_file">' + json.dumps({"path": "work/f.txt", "content": UNSAVEABLE}) + "</action>"
    ctx.backends["cloud"].queue(act, FINAL)
    run_task(ctx, t.id)
    assert "surrogates not allowed" in ctx.backends["cloud"].calls[1]["tail"]
    assert _bytes(workspace) == f"x = 1{LF}"


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
def test_an_edit_keeps_the_permissions_and_a_new_file_gets_the_usual_ones(ctx, task, workspace):
    p = _put(workspace, "#!/bin/sh\necho word\n", "run.sh")
    p.chmod(0o750)
    assert tool_edit_file(ctx, task, "work/run.sh", "word", "other")["ok"]
    assert stat.S_IMODE(p.stat().st_mode) == 0o750
    tool_write_file(ctx, task, "work/new.txt", "a")
    (workspace / "plain.txt").write_text("a")
    assert (workspace / "new.txt").stat().st_mode == (workspace / "plain.txt").stat().st_mode


def test_a_read_only_file_is_still_refused(ctx, task, workspace):
    p = _put(workspace, "word")
    p.chmod(stat.S_IREAD)
    try:
        if os.access(p, os.W_OK):
            pytest.skip("this user can write to a read-only file")
        with pytest.raises(PermissionError):
            tool_edit_file(ctx, task, "work/f.txt", "word", "other")
        assert _bytes(workspace) == "word" and os.listdir(workspace) == ["f.txt"]
    finally:
        p.chmod(stat.S_IREAD | stat.S_IWRITE)


def test_a_file_another_program_holds_open_can_still_be_edited(ctx, task, workspace):
    p = _put(workspace, "a word in a longer line")
    with open(p, "rb"):
        assert tool_edit_file(ctx, task, "work/f.txt", "a word in a longer line", "short")["ok"]
    assert _bytes(workspace) == "short" and os.listdir(workspace) == ["f.txt"]


def test_an_edit_through_a_link_changes_the_target_and_keeps_the_link(ctx, task, workspace):
    (workspace / "real").mkdir()
    target = _put(workspace / "real", "word")
    try:
        os.symlink(target, workspace / "link.txt")
    except OSError:
        pytest.skip("this machine cannot make a symlink")
    assert tool_edit_file(ctx, task, "work/link.txt", "word", "other")["ok"]
    assert (workspace / "link.txt").is_symlink() and target.read_text() == "other"
    assert os.listdir(workspace / "real") == ["f.txt"]


def test_a_file_longer_than_the_read_limit_says_that_it_was_cut(ctx, task, workspace):
    _put(workspace, f"0123456789{LF}" * 20_000)
    first = tool_read_file(ctx, task, "work/f.txt")
    assert first["truncated"] is True and "cut" not in first["content"]
    last = tool_read_file(ctx, task, "work/f.txt", page=first["pages"])["content"]
    assert "only the first 200000 characters" in last and "grep" in last and "run_code" in last
    ctx.config.long_files = "elide"
    assert tool_read_file(ctx, task, "work/f.txt")["content"].endswith(last[-100:])


def test_the_mark_of_a_cut_file_names_only_tools_the_model_has(small, task, workspace):
    _put(workspace, "x" * 200_001)
    small.config.long_files = "elide"
    out = tool_read_file(small, task, "work/f.txt")["content"]
    assert "search" in out[200_000:] and "grep" not in out and "run_code" not in out


def test_a_file_of_exactly_the_read_limit_is_not_marked(ctx, task, workspace):
    _put(workspace, "x" * 200_000)
    ctx.config.long_files = "elide"
    r = tool_read_file(ctx, task, "work/f.txt")
    assert r["content"] == "x" * 200_000 and "truncated" not in r


SLOW = "(a+)+$"


def test_a_pattern_that_takes_for_ever_is_stopped(ctx, task, workspace, monkeypatch):
    monkeypatch.setattr(files, "GREP_SECONDS", 5)
    _put(workspace, f"aaa{LF}", "a.txt")
    _put(workspace, "a" * 60 + "b", "b.txt")
    t0 = time.monotonic()
    r = tool_grep(ctx, task, SLOW, "work")
    assert time.monotonic() - t0 < 30
    assert r["ok"] is False and "b.txt" in r["error"] and "5 s" in r["error"]
    assert [m["file"] for m in r["matches"]] == ["a.txt"]


def test_the_limit_is_one_for_the_whole_search_not_for_each_file(ctx, task, workspace, monkeypatch):
    monkeypatch.setattr(files, "GREP_SECONDS", 3)
    for i in range(300):
        _put(workspace, "a" * 19 + "b", f"f{i}.txt")
    assert tool_grep(ctx, task, "(a+)+$", "work", glob="f0.txt")["ok"]
    assert tool_grep(ctx, task, "(a+)+$", "work")["ok"] is False


def test_a_slow_search_leaves_no_process_behind(ctx, task, workspace, monkeypatch):
    from agent.platform import current

    made = []
    real = current.spawn_tree
    monkeypatch.setattr(current, "spawn_tree", lambda *a, **k: made.append(real(*a, **k)) or made[-1])
    monkeypatch.setattr(files, "GREP_SECONDS", 1)
    _put(workspace, "a" * 60 + "b")
    tool_grep(ctx, task, SLOW, "work")
    tool_grep(ctx, task, "a+b$", "work")
    assert len(made) == 2 and all(proc.poll() is not None for proc, _ in made)


@pytest.mark.parametrize("pattern", ["TODO", "def " + BS + "w+", "a|b|c" + BS + ".d", "x.*", BS + "bword" + BS + "b", "^end$"])
def test_a_plain_pattern_starts_no_process(ctx, task, workspace, pattern, monkeypatch):
    from agent.platform import current

    monkeypatch.setattr(current, "spawn_tree", lambda *a, **k: pytest.fail("started a process"))
    _put(workspace, f"TODO{LF}def go{LF}a word x{LF}end{LF}")
    assert tool_grep(ctx, task, pattern, "work")["matches"]


@pytest.mark.parametrize("pattern", [
    SLOW, "a*a*a*b", ".*x.*y", "(a|a)(a|a)b", "a{2,}b", "(?:x+x+)+y", "[ab]*c", "a+?b", BS + "w+" + BS + "s", "(a)" + BS + "1"])
def test_a_pattern_that_could_be_slow_is_not_called_plain(pattern):
    assert not files._PLAIN.fullmatch(pattern)


def test_both_ways_of_searching_find_the_same_lines(ctx, task, workspace):
    text = LF.join(f"{'word' if i % 3 else 'other'} {i} caf\u00e9{chr(12) if i % 7 == 0 else ''}" for i in range(400))
    _put(workspace, text, "a.txt")
    _put(workspace, f"word{CRLF}" * 5, "b.txt")
    (workspace / "c.txt").write_bytes(b"\xff word\n")
    plain, child = (tool_grep(ctx, task, p, "work") for p in ("word", "w(?:o)rd"))
    assert plain["matches"] and plain["truncated"] and {**child, "pattern": ""} == {**plain, "pattern": ""}


def test_a_name_search_that_falls_back_to_contents_is_stopped_too(small, task, workspace, monkeypatch):
    monkeypatch.setattr(files, "GREP_SECONDS", 1)
    _put(workspace, "a" * 60 + "b")
    assert tool_search(small, task, "( *a+)+$", path="work", names=True)["ok"] is False


def _three(workspace):
    return _put(workspace, f"a{LF}b{LF}c{LF}")


@pytest.mark.parametrize("head,want", [
    ("@@ -1,0 +2,2 @@", "a x y b c"), ("@@ -0,0 +1,2 @@", "x y a b c"), ("@@ -3,0 +4,2 @@", "a b c x y"),
    ("@@ -2 +2,3 @@", "a x y b c"), ("@@ -2,0 +3,2 @@ def f():", "a b x y c"), ("@@", "a b c x y"), ("@@ @@", "a b c x y")])
def test_a_patch_that_only_adds_lines_puts_them_where_it_says(ctx, task, workspace, head, want):
    _three(workspace)
    assert tool_apply_patch(ctx, task, "work/f.txt", f"{head}{LF}+x{LF}+y{LF}")["ok"]
    assert _bytes(workspace).split() == want.split() and _bytes(workspace).endswith(LF)


def test_the_position_counts_the_lines_of_the_file_before_the_patch(ctx, task, workspace):
    _three(workspace)
    patch = f"@@ -1,1 +1,3 @@{LF}-a{LF}+a1{LF}+a2{LF}+a3{LF}@@ -2,0 +5,1 @@{LF}+x{LF}"
    assert tool_apply_patch(ctx, task, "work/f.txt", patch)["ok"]
    assert _bytes(workspace).split() == ["a1", "a2", "a3", "b", "x", "c"]


@pytest.mark.parametrize("head,why", [("@@ -9,0 +10,1 @@", "3 lines"), ("@@ def f():", "context line")])
def test_a_place_that_cannot_be_found_is_refused_not_guessed(ctx, task, workspace, head, why):
    _three(workspace)
    r = tool_apply_patch(ctx, task, "work/f.txt", f"@@{LF}-a{LF}+A{LF}{head}{LF}+x{LF}")
    assert r["ok"] is False and r["error"].startswith("hunk 2:") and why in r["error"]
    assert _bytes(workspace) == f"a{LF}b{LF}c{LF}"


@pytest.mark.parametrize("head", ["@@ -0,0 +1,1 @@", "@@ -1,0 +1,1 @@", "@@ new file @@"])
def test_any_position_in_a_file_that_is_not_there_yet_makes_the_file(ctx, task, workspace, head):
    assert tool_apply_patch(ctx, task, "work/n.txt", f"{head}{LF}+x{LF}")["ok"]
    assert _bytes(workspace, "n.txt") == "x" + LF


def test_the_refusal_names_the_count_to_pass(ctx, task, workspace):
    _put(workspace, "a a a")
    r = tool_edit_file(ctx, task, "work/f.txt", "a", "b")
    assert "count=3" in r["error"] and "{" not in r["error"]


def _twins() -> tuple[str, str]:
    seen: dict[str, str] = {}
    for i in range(10_000):
        mark = files.line_anchor(1, f"line {i}")
        if mark in seen:
            return seen[mark], f"line {i}"
        seen[mark] = f"line {i}"
    raise AssertionError


def test_a_line_that_moved_is_not_confused_with_one_that_has_the_same_mark(by_line, task, workspace):
    above, wanted = _twins()
    _put(workspace, f"{above}{LF}{wanted}{LF}end{LF}")
    a = _anchor(by_line, task, wanted)
    moved = f"new{LF}{above}{LF}{wanted}{LF}end{LF}"
    _put(workspace, moved)
    r = tool_edit_lines(by_line, task, "work/f.txt", a, a, "changed")
    assert r["ok"] is False and "read the file again" in r["error"] and _bytes(workspace) == moved
    a = _anchor(by_line, task, wanted)
    assert tool_edit_lines(by_line, task, "work/f.txt", a, a, "changed")["ok"]
    assert _bytes(workspace) == moved.replace(wanted, "changed")


def test_a_line_that_moved_is_not_confused_with_an_equal_line(by_line, task, workspace):
    _put(workspace, f"a{LF}}}{LF}}}{LF}b{LF}")
    a = _anchor(by_line, task, "}")
    moved = f"new{LF}a{LF}}}{LF}}}{LF}b{LF}"
    _put(workspace, moved)
    three = a.replace("2:", "3:")
    r = tool_edit_lines(by_line, task, "work/f.txt", three, three, "changed")
    assert r["ok"] is False and _bytes(workspace) == moved


def test_several_edits_by_line_after_one_read_still_work(by_line, task, workspace):
    _put(workspace, LF.join(["a", "b", "c", "d", "e", ""]))
    marks = {t: _anchor(by_line, task, t) for t in "abcd"}
    for line, new in (("d", f"d1{LF}d2"), ("c", "C"), ("b", "B"), ("a", "A")):
        assert tool_edit_lines(by_line, task, "work/f.txt", marks[line], marks[line], new)["ok"], line
    assert _bytes(workspace).split() == ["A", "B", "C", "d1", "d2", "e"]


def test_edit_lines_keeps_a_last_line_without_a_line_break(by_line, task, workspace):
    _put(workspace, f"a{LF}b")
    b = _anchor(by_line, task, "b")
    assert tool_edit_lines(by_line, task, "work/f.txt", b, b, "B")["ok"]
    assert _bytes(workspace) == f"a{LF}B"


def test_a_page_read_again_does_not_vouch_for_the_other_pages(by_line, task, workspace):
    above, wanted = _twins()
    filler = "".join(f"filler {i} with some words to take up room{LF}" for i in range(2000))
    _put(workspace, f"{filler}{above}{LF}{wanted}{LF}")
    last = tool_read_file(by_line, task, "work/f.txt")["pages"]
    shown = tool_read_file(by_line, task, "work/f.txt", page=last)["content"]
    a = next(ln.split("|")[0] for ln in shown.split(LF) if ln.endswith("|" + wanted))
    _put(workspace, f"new{LF}{filler}{above}{LF}{wanted}{LF}")
    tool_read_file(by_line, task, "work/f.txt", page=1)
    assert tool_edit_lines(by_line, task, "work/f.txt", a, a, "changed")["ok"] is False


def test_an_edit_by_line_needs_a_read_of_that_file(by_line, task, workspace):
    _put(workspace, f"a{LF}")
    a = files.line_anchor(1, "a")
    assert tool_edit_lines(by_line, task, "work/f.txt", a, a, "b")["ok"] is False
    tool_read_file(by_line, task, "work/f.txt")
    assert tool_edit_lines(by_line, task, str(workspace / "f.txt"), a, a, "b")["ok"]


def test_the_search_child_reads_no_user_code(tmp_path):
    (tmp_path / "json.py").write_text("raise SystemExit('planted')")
    from agent.frozen import interpreter_argv

    out = subprocess.run([*interpreter_argv(), "-c", files._MATCHER], cwd=tmp_path, capture_output=True,
                         input=b'"a+"\n["b\\na", 5]\n', timeout=60)
    assert json.loads(out.stdout)[0] == [2], (out.stderr, sys.version)


def _access(p) -> str:
    return subprocess.run(["icacls", str(p)], capture_output=True, text=True, check=True).stdout.replace(str(p), "")


@pytest.mark.skipif(os.name != "nt", reason="Windows access lists")
def test_an_edit_keeps_who_may_read_the_file(ctx, task, workspace):
    p = workspace / "a.txt"
    p.write_text("before\n", encoding="utf-8")
    subprocess.run(["icacls", str(p), "/inheritance:r", "/grant:r", f"{os.environ['USERNAME']}:(F)"], capture_output=True, check=True)
    was = _access(p)
    assert "(I)" not in was
    assert files.tool_write_file(ctx, task, "work/a.txt", "after\n")["ok"]
    assert p.read_text(encoding="utf-8") == "after\n" and _access(p) == was
    assert [x.name for x in workspace.iterdir()] == ["a.txt"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes")
def test_the_new_text_is_never_readable_by_others_while_it_is_written(ctx, task, workspace, monkeypatch):
    p = workspace / "a.txt"
    p.write_text("before\n", encoding="utf-8")
    p.chmod(0o600)
    seen, real = [], files.current.swap_in
    monkeypatch.setattr(files.current, "swap_in", lambda new, old: (seen.append(new.stat().st_mode & 0o777), real(new, old)))
    old = os.umask(0)
    try:
        assert files.tool_write_file(ctx, task, "work/a.txt", "after\n")["ok"]
    finally:
        os.umask(old)
    assert seen == [0o600] and p.stat().st_mode & 0o777 == 0o600
