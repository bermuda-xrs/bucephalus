import os

import pytest

from agent.plan import board


def _refuse(monkeypatch, times):
    real, calls = os.replace, []

    def replace(a, b):
        calls.append(1)
        if len(calls) <= times:
            raise PermissionError("in use")
        real(a, b)

    monkeypatch.setattr(board.os, "replace", replace)
    return calls


def test_a_board_write_waits_out_a_reader_holding_the_file(tmp_path, monkeypatch):
    _refuse(monkeypatch, 5)
    board._write(tmp_path / "features.json", "new")
    assert (tmp_path / "features.json").read_text(encoding="utf-8") == "new"


def test_a_board_write_that_stays_refused_raises(tmp_path, monkeypatch):
    calls = _refuse(monkeypatch, 10**9)
    with pytest.raises(PermissionError):
        board._write(tmp_path / "features.json", "new")
    assert 1 < len(calls) < 200
