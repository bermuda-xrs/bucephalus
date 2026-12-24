from __future__ import annotations

import atexit
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

import sandbox  # first: it seals the environment before agent loads
from browser_console import chromium, console  # noqa: F401  (fixtures)
from lost_worker import pytest_xdist_make_scheduler  # noqa: F401  (a pytest hook)
from agent.config import AutonomyConfig, BackendConfig, Config, GateConfig, Limits, MechanismsConfig
from agent.context import AgentContext

_SCRATCH = tempfile.mkdtemp(prefix="bucephalus_user_")
atexit.register(shutil.rmtree, _SCRATCH, ignore_errors=True)
for _var, _name in (("BUCEPHALUS_DATA_DIR", "data"), ("BUCEPHALUS_CONFIG_DIR", "config")):
    os.environ[_var] = os.path.join(_SCRATCH, _name)
    os.makedirs(os.environ[_var])


pytest_plugins = ["pytester"]


def pytest_addoption(parser):
    parser.addoption("--live", action="store_true", help="run the tests marked live: real services, real keys, real money")
    parser.addoption("--shard", metavar="K/N", help="run the K-th of N equal parts of the suite")


def pytest_configure(config):
    for line in ("real_exe(name, ...): this test may start the named real program",
                 "allow_port(port, ...): this test may connect to that fixed local port",
                 "network: this test may reach the network",
                 "live: real services with real keys; runs only with --live or BUCEPHALUS_LIVE=1"):
        config.addinivalue_line("markers", line)


def pytest_collection_modifyitems(config, items):
    if config.getoption("--shard"):
        import shards

        try:
            items[:], dropped = shards.split(items, *shards.parse(config.getoption("--shard")))
        except ValueError as e:
            raise pytest.UsageError(str(e)) from e
        config.hook.pytest_deselected(items=dropped)
    if sandbox.live(config):
        return
    skip = pytest.mark.skip(reason="live test: run with --live or BUCEPHALUS_LIVE=1")
    for item in items:
        if item.get_closest_marker("live") is not None:
            item.add_marker(skip)


def pytest_sessionfinish(session, exitstatus):
    if hasattr(session.config, "workerinput"):
        return
    gone = sandbox.changed(sandbox.BEFORE, sandbox._snapshot())  # noqa: SLF001
    if gone:
        session.config.get_terminal_writer().line(
            "the test run changed the real database or user folders:\n  " + "\n  ".join(gone), red=True)
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


@pytest.fixture(autouse=True)
def _sandbox(request):
    with sandbox.guarded(request.node):
        yield


@pytest.fixture(autouse=True)
def _user_dirs_are_scratch(tmp_path_factory, monkeypatch):
    monkeypatch.setenv("BUCEPHALUS_CONFIG_DIR", str(tmp_path_factory.mktemp("user_config")))
    data = str(tmp_path_factory.mktemp("user_data"))
    monkeypatch.setenv("BUCEPHALUS_DATA_DIR", data)
    monkeypatch.setattr("platformdirs.user_data_dir", lambda *a, **k: data)
    monkeypatch.delenv("BUCEPHALUS_SCRATCH_ONLY", raising=False)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def serve_on_free_port(launch, probe, attempts: int = 4, timeout: float = 60.0):
    for _ in range(attempts):
        port = free_port()
        p = launch(port)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if p.poll() is not None:
                break
            if probe(port):
                return p, port
            time.sleep(0.3)
        else:
            _reap(p)
            raise TimeoutError(f"the server on {port} never answered")
        _reap(p)
    raise RuntimeError(f"the server did not start in {attempts} attempts (a port taken between choosing and binding it, or a real failure)")


def _reap(p) -> None:
    from agent.proc import kill_tree

    if p.poll() is None:
        kill_tree(p.pid)
    try:
        p.wait(10)
    except subprocess.TimeoutExpired:
        p.kill()


def make_config(tmp_path: Path, **overrides) -> Config:
    cfg = Config(
        db_path=str(tmp_path / "agent.db"),
        anchor_path=str(tmp_path / "anchor" / "chain.anchor"),
        skills_path=str(tmp_path / "skills_store"),
        root=str(tmp_path),
        backends={
            "cloud": BackendConfig(
                kind="mock",
                reports_prompt_cache=True,
                model="mock-cloud",
                input_cost_per_mtok=5.0,
                output_cost_per_mtok=25.0,
                cache_read_per_mtok=0.5,
                cache_write_per_mtok=6.25,
                context_window=200000,
                usable_context_window=200000,
                trust_tier="cloud",
                max_output_tokens=4096,
            ),
            "review": BackendConfig(
                kind="mock",
                reports_prompt_cache=True,
                model="mock-review",
                input_cost_per_mtok=3.0,
                output_cost_per_mtok=15.0,
                trust_tier="cloud",
                max_output_tokens=1024,
            ),
            "local": BackendConfig(
                kind="mock",
                reports_prompt_cache=True,
                model="mock-local",
                trust_tier="local",
                context_window=120000,
                usable_context_window=120000,
                max_output_tokens=2048,
            ),
            "laptop": BackendConfig(
                kind="mock",
                reports_prompt_cache=True,
                model="mock-laptop",
                trust_tier="local",
                context_window=32768,
                usable_context_window=32768,
                thinking="disabled",
                max_output_tokens=1024,
            ),
        },
        active_local_tier="local",
        limits=Limits(max_steps=6, default_task_budget_usd=1.0),
        mechanisms=MechanismsConfig(shadow_checkpoints=False),
        local_allowlist=["summarize", "classify", "extract", "compress_tool_output",
                         "draft_candidate"],
        laptop_allowlist=["classify", "extract", "compress_tool_output"],
        compress_observations_over_tokens=100000,
        gate=GateConfig(min_paired_trials=30, min_lift_pp=5.0, max_p_value=0.05,
                        min_discordant_pairs=10),
        autonomy=AutonomyConfig(
            plan_required=False,
            auto_review=True,
            auto_review_backend="review",
            auto_review_policy=str(tmp_path / "policy.md"),
        ),
    )
    for k, v in overrides.items():
        setattr(cfg, k, v)
    return cfg


def child_asks(ctx, parent: str, depth: int = 1) -> str:
    from agent.kernel.tasks import create_task, load_task, set_status
    from agent.kernel.types import Budget, TaskContract, TaskStatus

    chain = [load_task(ctx.conn, parent)]
    for _ in range(depth):
        chain.append(create_task(ctx.conn, ctx.log, TaskContract(goal="part", artifact_scope=["work"]),
                                 Budget(usd=0.1, seconds=60), parent_id=chain[-1].id))
        ctx.log.append(chain[-2].id, "delegation.paused", {"child_task_id": chain[-1].id, "status": "paused"})
    aid = ctx.request_approval(chain[-1], ctx.tools.get("write_file"), {"path": "work/c.txt", "content": "of the child"},
                               "needs you", 0)
    for t in chain:
        set_status(ctx.conn, ctx.log, t, TaskStatus.PAUSED, "approval required for write_file")
    return aid


@pytest.fixture
def small(tmp_path, workspace):
    c = AgentContext(make_config(tmp_path))
    c.backends["cloud"].cfg.tool_profile = "small"
    c.close()
    c = AgentContext(make_config(tmp_path), backends=c.backends)
    c.config.autonomy.approve_scoped_writes = True
    yield c
    c.close()


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "work"
    ws.mkdir()
    (tmp_path / "policy.md").write_text(
        "# policy\n\nDefault is DENY.\n\n"
        "## Approve when all of these hold\n"
        "- tool is write_file or run_code\n- paths inside artifact_scope\n"
        "- taint is trusted or user\n\n"
        "## Always deny\n- credentials anywhere\n- writes outside artifact_scope\n",
        encoding="utf-8",
    )
    return ws


@pytest.fixture
def ctx(tmp_path: Path, workspace: Path):
    c = AgentContext(make_config(tmp_path))
    yield c
    c.close()


@pytest.fixture
def task(ctx, workspace):
    from agent.kernel.tasks import create_task
    from agent.kernel.types import Budget, TaskContract

    return create_task(
        ctx.conn,
        ctx.log,
        TaskContract(goal="test goal", artifact_scope=["work"]),
        Budget(usd=1.0, seconds=600),
    )


@pytest.fixture
def scripted(ctx):
    def _q(backend: str, *texts: str):
        ctx.backends[backend].queue(*texts)

    return _q


@pytest.fixture
def python_exe() -> str:
    return sys.executable


def make_dir_link(link, target) -> bool:
    import os
    import subprocess

    if os.name == "nt":
        return subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True).returncode == 0
    try:
        os.symlink(target, link, target_is_directory=True)
    except OSError:
        return False
    return True


def record_call(conn, task_id, backend, purpose, usage, cost, wall_ms, escalated=False, thinking="unknown"):
    from agent.instrument.telemetry import begin_call, complete_call

    complete_call(conn, begin_call(conn, task_id, backend, purpose, escalated=escalated, thinking=thinking),
                  usage, cost, wall_ms)
