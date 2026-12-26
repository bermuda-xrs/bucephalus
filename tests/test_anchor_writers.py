import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from agent.kernel import integrity
from agent.kernel.integrity import Anchor

SRC = str(Path(__file__).resolve().parents[1] / "src")

SLOW_WRITER = """
import os, sys
sys.path.insert(0, sys.argv[1])
from agent.kernel.integrity import Anchor
real = os.fsync
def fsync(fd):
    print("writing", flush=True)
    sys.stdin.readline()
    real(fd)
os.fsync = fsync
Anchor(sys.argv[2]).record("theirs", "a" * 64)
"""


@pytest.fixture
def anchor(tmp_path):
    return Anchor(tmp_path / "anchor" / "chain.anchor")


@pytest.fixture
def slow_writer(anchor):
    kid = subprocess.Popen([sys.executable, "-c", SLOW_WRITER, SRC, str(anchor.path)], stdin=subprocess.PIPE,
                           stdout=subprocess.PIPE, text=True)
    assert kid.stdout.readline().strip() == "writing"
    yield kid
    kid.kill()
    kid.communicate()


def test_a_program_waits_until_another_has_written_its_line(anchor, slow_writer):
    mine = threading.Thread(target=anchor.record, args=("mine", "b" * 64))
    mine.start()
    mine.join(1)
    assert mine.is_alive(), "two programs were inside the anchor file at the same time"
    slow_writer.communicate("go\n")
    mine.join(60)
    assert anchor.chain_heads() == {"theirs": "a" * 64, "mine": "b" * 64}


def test_a_writer_that_waits_too_long_says_so_and_writes_nothing(anchor, slow_writer, monkeypatch):
    monkeypatch.setattr(integrity, "WRITE_WAIT_S", 0.0)
    before = anchor.path.read_bytes()
    with pytest.raises(TimeoutError, match="nothing was written"):
        anchor.record("mine", "b" * 64)
    assert anchor.path.read_bytes() == before


def test_a_program_that_is_killed_while_it_writes_does_not_stop_the_others(anchor, slow_writer):
    slow_writer.kill()
    slow_writer.wait()
    anchor.record("mine", "b" * 64)
    assert anchor.latest("mine") == "b" * 64


def test_two_threads_never_write_the_anchor_at_the_same_time(anchor, monkeypatch):
    real, inside, met = os.fsync, [], threading.Event()

    def fsync(fd):
        inside.append(1)
        if len(inside) > 1:
            met.set()
        met.wait(0.5)
        real(fd)
        inside.pop()

    monkeypatch.setattr(integrity.os, "fsync", fsync)
    threads = [threading.Thread(target=Anchor(anchor.path).record, args=(f"t{n}", f"{n}" * 64)) for n in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert not met.is_set()
    assert anchor.chain_heads() == {f"t{n}": f"{n}" * 64 for n in range(3)}


@pytest.mark.parametrize("rest", ["1.0\tt1\tabc", "1.0\tt1", "1.0", "1.0\tt1\t" + "a" * 64 + "\r"])
def test_a_line_that_was_cut_off_does_not_swallow_the_next(anchor, rest):
    anchor.record("t0", "0" * 64)
    with anchor.path.open("a", encoding="utf-8", newline="") as f:
        f.write(rest)
    anchor.record("t2", "b" * 64)
    anchor.record("t3", "c" * 64)
    heads = anchor.chain_heads()
    assert (heads["t0"], heads["t2"], heads["t3"]) == ("0" * 64, "b" * 64, "c" * 64)
    assert len(anchor.path.read_text(encoding="utf-8").split()) == 9 + len(rest.split()), "nothing that was there is taken away"


def test_a_program_that_finds_the_file_missing_does_not_empty_it_when_it_makes_it(anchor, monkeypatch):
    anchor.record("t1", "a" * 64)
    real = Path.exists
    monkeypatch.setattr(Path, "exists", lambda self: self != anchor.path and real(self))  # as if it was made just after the look
    assert Anchor(anchor.path).latest("t1") == "a" * 64


def test_a_file_that_was_taken_away_is_started_again(anchor):
    anchor.record("t1", "a" * 64)
    anchor.path.write_bytes(b"")
    anchor.record("t2", "b" * 64)
    anchor.path.unlink()
    anchor.record("t3", "c" * 64)
    assert anchor.chain_heads() == {"t3": "c" * 64}
