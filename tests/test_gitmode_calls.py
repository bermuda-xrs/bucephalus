import shutil
import subprocess

import pytest

from agent import gitmode

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "r"
    root.mkdir()
    for a in (("init", "-q"), ("commit", "-q", "--allow-empty", "-m", "base")):
        subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *a], check=True)
    return root


@pytest.fixture
def asked(monkeypatch):
    real, calls = gitmode.git, []
    monkeypatch.setattr(gitmode, "git", lambda where, *a, **k: (calls.append(a), real(where, *a, **k))[1])
    return calls


def test_a_commit_asks_git_for_its_directories_once(repo, asked):
    path, _, who = gitmode.add_worktree(repo, "w", "bucephalus/w")
    (path / "work").mkdir()
    (path / "work" / "a.txt").write_text("x", encoding="utf-8")
    asked.clear()
    assert gitmode.commit_scope(path, ["work"], "bucephalus/w", "m", expect=who)
    assert sum("--git-common-dir" in a or "--absolute-git-dir" in a for a in asked) == 1


def test_a_worktree_and_its_repository_report_the_right_directories(repo):
    path, _, _ = gitmode.add_worktree(repo, "w", "bucephalus/w")
    main = (repo / ".git").resolve()
    assert gitmode.git_dirs(repo) == (main, main)
    assert gitmode.git_dirs(path) == (main / "worktrees" / "w", main)


def test_a_directory_answer_that_is_not_two_lines_is_refused(repo, monkeypatch):
    monkeypatch.setattr(gitmode, "git", lambda *a, **k: subprocess.CompletedProcess(a, 0, "one\ntwo\nthree\n", ""))
    with pytest.raises(gitmode.GitModeError):
        gitmode.git_dirs(repo)
