from __future__ import annotations

from pathlib import Path

import platformdirs

from agent.paths import APP, user_data_dir

REAL_DATA = Path(platformdirs.PlatformDirs(APP).user_data_dir)


def test_the_user_data_dir_is_scratch_during_tests():
    assert REAL_DATA not in (user_data_dir(), *user_data_dir().parents)


def test_a_context_never_opens_the_real_memory(ctx):
    root = Path(ctx.memory.root).resolve()
    assert REAL_DATA.resolve() not in (root, *root.parents), root


def test_a_test_may_trip_scratch_only(monkeypatch):
    from agent import paths

    monkeypatch.setattr(paths, "_started_from_tool_dir", lambda: True)
    assert paths.scratch_only()


def test_scratch_only_never_leaks_into_the_next_test():
    import os

    from agent.paths import SCRATCH_ONLY

    assert SCRATCH_ONLY not in os.environ
