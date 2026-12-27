from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import types

import pytest

import agent.platform as platform_pkg
from agent.platform import darwin, posix

POSIX_ONLY = pytest.mark.skipif(
    os.name != "posix",
    reason="POSIX only - verified on a real machine by docs/PLATFORMS.md checklist step 5")
DARWIN_ONLY = pytest.mark.skipif(
    sys.platform != "darwin",
    reason="macOS only - verified on a real Mac by docs/PLATFORMS.md checklist step 5")


@pytest.fixture(params=["pidfd", "kill"])
def fake_os(request, monkeypatch):
    # Both routes _sigkill can take: a pidfd where the OS has one (Linux), plain
    # kill where it does not. Each records into "kill". The real pidfd_open was
    # left in place and opened the HOST's pids 10-12 wherever they existed (a
    # CI runner), then reached for a pidfd_send_signal this fake did not have.
    sent = {"killpg": [], "kill": []}
    fds: dict[int, int] = {}

    def pidfd_open(pid):
        fd = os.open(os.devnull, os.O_RDONLY)
        fds[fd] = pid
        return fd

    monkeypatch.setattr(posix, "signal", types.SimpleNamespace(
        SIGKILL=9, pidfd_send_signal=lambda fd, s: sent["kill"].append(fds[fd])))
    if request.param == "pidfd":
        monkeypatch.setattr(posix.os, "pidfd_open", pidfd_open, raising=False)
    else:
        monkeypatch.delattr(posix.os, "pidfd_open", raising=False)
    monkeypatch.setattr(posix.os, "killpg", lambda g, s: sent["killpg"].append(g), raising=False)
    monkeypatch.setattr(posix.os, "kill", lambda p, s: sent["kill"].append(p))
    return sent


def test_kill_tree_never_signals_the_callers_group(monkeypatch, fake_os):
    monkeypatch.setattr(posix.os, "getpgid", lambda pid: 500, raising=False)
    from agent import proc

    table = [(10, 1, "python"), (11, 10, "python"), (12, 11, "sleep")]
    monkeypatch.setattr(proc, "process_table", lambda: table)
    monkeypatch.setattr(proc, "process_start_time", lambda pid: pid)
    posix.kill_tree_signal(10, 5)
    assert fake_os["killpg"] == [], "signalled the caller's own process group"
    assert fake_os["kill"] == [12, 11, 10], "not the whole tree, leaves first"


def test_kill_tree_uses_the_childs_own_group_when_it_has_one(monkeypatch, fake_os):
    monkeypatch.setattr(posix.os, "getpgid", lambda pid: 500 if pid == 0 else 10, raising=False)
    posix.kill_tree_signal(10, 5)
    assert fake_os["killpg"] == [10]


class _FakePopen:
    last: dict = {}

    def __init__(self, argv, **kw):
        _FakePopen.last = {"argv": argv, "kw": kw}
        self.pid, self.returncode = 4242, 0

    def poll(self):
        return 0


@pytest.mark.parametrize("mod,capped", [(posix, True), (darwin, False)])
def test_limits_are_set_by_a_trampoline_in_a_new_session(monkeypatch, mod, capped):
    monkeypatch.setattr(posix.subprocess, "Popen", _FakePopen)
    mod.spawn_limited(["child", "arg"], timeout_s=7, memory_bytes=512 * 2**20,
                      max_processes=32, fsize_bytes=64 * 2**20, cwd=".")
    kw, argv = _FakePopen.last["kw"], _FakePopen.last["argv"]
    assert kw.get("start_new_session") is True, "the child shares the caller's group"
    assert "preexec_fn" not in kw, "limits are still set in a preexec_fn"
    i = argv.index("-c")
    assert argv[i + 1] == posix.LIMITER and argv[-2:] == ["child", "arg"]
    limits = json.loads(argv[i + 2])
    assert limits["cpu"] == 8 and limits["fsize"] == 64 * 2**20
    assert ("as" in limits) is capped, "darwin must not set RLIMIT_AS; linux must"
    assert "nproc" not in limits, "RLIMIT_NPROC counts every process the USER owns"


def _run_limiter(monkeypatch, fail_on=None, modules=None, **more):
    calls = []

    class FakeResource:
        RLIMIT_AS, RLIMIT_CPU, RLIMIT_FSIZE = "AS", "CPU", "FSIZE"

        @staticmethod
        def setrlimit(which, pair):
            if which == fail_on:
                raise ValueError("invalid argument")
            calls.append((which, pair))

    class Exec(Exception):
        pass

    def fake_execv(path, args):
        raise Exec((path, args))

    def fake_exit(code):
        raise SystemExit(code)

    monkeypatch.setitem(sys.modules, "resource", FakeResource)
    for k, v in (modules or {}).items():
        monkeypatch.setitem(sys.modules, k, v)
    monkeypatch.setattr(os, "execv", fake_execv, raising=False)
    monkeypatch.setattr(os, "_exit", fake_exit)
    monkeypatch.setattr(os, "environ", dict(os.environ))
    monkeypatch.setattr(sys, "argv", ["-c", json.dumps({"as": 1, "cpu": 2, "fsize": 3, **more}),
                                      "/bin/child", "x"])
    try:
        exec(compile(posix.LIMITER, "<limiter>", "exec"), {"__name__": "__main__"})  # noqa: S102
    except Exec as e:
        return calls, e.args[0]
    except SystemExit as e:
        return calls, e.code


def test_the_trampoline_sets_every_limit_then_becomes_the_child(monkeypatch):
    calls, execd = _run_limiter(monkeypatch)
    assert [c[0] for c in calls] == ["AS", "CPU", "FSIZE"]
    assert execd == ("/bin/child", ["/bin/child", "x"])


def test_a_refused_limit_means_the_child_never_runs(monkeypatch):
    calls, code = _run_limiter(monkeypatch, fail_on="AS")
    assert code == posix.REFUSED_EXIT


@pytest.mark.parametrize("system", ["linux", "darwin"])
def test_a_child_has_its_own_clock_and_on_linux_ends_with_its_parent(monkeypatch, system):
    did = []
    clock = types.SimpleNamespace(SIGALRM=14, SIGKILL=9, SIG_DFL=0, signal=lambda *a: did.append(("signal", *a)), alarm=lambda s: did.append(("alarm", s)))
    libc = types.SimpleNamespace(CDLL=lambda name: types.SimpleNamespace(prctl=lambda *a: did.append(("prctl", *a))))
    monkeypatch.setattr(sys, "platform", system)
    _, execd = _run_limiter(monkeypatch, modules={"signal": clock, "ctypes": libc}, wall=22)
    assert did == [("signal", 14, 0), ("alarm", 22)] + ([("prctl", 1, 9, 0, 0, 0)] if system == "linux" else [])
    assert execd == ("/bin/child", ["/bin/child", "x"])


def test_the_childs_own_clock_rings_after_the_callers(monkeypatch):
    monkeypatch.setattr(posix.subprocess, "Popen", _FakePopen)
    posix.spawn_limited(["child"], timeout_s=7, memory_bytes=1, max_processes=1, fsize_bytes=1)
    argv = _FakePopen.last["argv"]
    assert 7 < json.loads(argv[argv.index("-c") + 2])["wall"] <= 7 + 60


@pytest.mark.parametrize("fails", [False, True])
def test_macos_keeps_the_access_list_and_attributes_of_a_changed_file(monkeypatch, tmp_path, fails):
    old, new, asked = tmp_path / "old", tmp_path / "new", []
    old.write_text("old")
    new.write_text("new")

    def copyfile(src, dst, state, flags):
        asked.append((src, dst, flags.value))
        return -1 if fails else 0

    monkeypatch.setattr(darwin.ctypes, "CDLL", lambda *a, **k: types.SimpleNamespace(copyfile=copyfile))
    if fails:
        with pytest.raises(PermissionError, match="access list"):
            darwin.swap_in(new, old)
        assert old.read_text() == "old"
    else:
        darwin.swap_in(new, old)
        assert old.read_text() == "new"
    assert asked == [(os.fsencode(old), os.fsencode(new), 0b101)], "the lists and attributes, not the old time of change"


def test_macos_a_new_file_that_cannot_take_the_place_can_still_be_removed(monkeypatch, tmp_path):
    old, new, ran = tmp_path / "old", tmp_path / "new", []
    old.write_text("old")
    new.write_text("new")
    monkeypatch.setattr(darwin.ctypes, "CDLL", lambda *a, **k: types.SimpleNamespace(copyfile=lambda *a: 0))
    monkeypatch.setattr(darwin.posix, "swap_in", lambda *a: (_ for _ in ()).throw(PermissionError("denied")))
    monkeypatch.setattr(darwin.subprocess, "run", lambda argv, **k: ran.append(argv))
    with pytest.raises(PermissionError, match="denied"):
        darwin.swap_in(new, old)
    assert ran == [["/bin/chmod", "-N", str(new)]]


@DARWIN_ONLY
@pytest.mark.parametrize("rule", ["everyone allow read", "everyone deny delete"])
def test_real_macos_a_saved_file_keeps_its_attribute_and_access_list(tmp_path, rule):
    from agent.execute.tools.files import _save

    old = tmp_path / "old"
    old.write_text("old")
    subprocess.run(["xattr", "-w", "user.note", "kept", str(old)], check=True)
    subprocess.run(["chmod", "+a", rule, str(old)], check=True)
    try:
        _save(old, "new")
        assert old.read_text() == "new"
        assert subprocess.run(["xattr", "-p", "user.note", str(old)], capture_output=True, text=True).stdout.strip() == "kept"
        assert rule in subprocess.run(["ls", "-le", str(old)], capture_output=True, text=True).stdout
        assert [p.name for p in tmp_path.iterdir()] == ["old"]
    finally:
        subprocess.run(["chmod", "-N", str(old)], check=True)


@pytest.mark.parametrize("still_there", [True, False])
def test_a_process_that_goes_away_during_the_check_is_not_alive(monkeypatch, still_there):
    from agent.platform import posix

    there = [True]

    def kill(pid, sig):
        if not there[0]:
            raise ProcessLookupError(pid)

    def stat(pid):
        there[0] = still_there

    monkeypatch.setattr(posix.os, "kill", kill)
    monkeypatch.setattr(posix, "_stat_fields", stat)
    assert posix.alive(4242) is still_there


@POSIX_ONLY
def test_real_a_child_does_not_outlive_a_caller_that_was_killed(tmp_path):
    from agent.proc import _alive

    note = tmp_path / "pid"
    code = "import os, time\nopen('new', 'w').write(str(os.getpid()))\nos.rename('new', 'work/pid')\ntime.sleep(600)"
    probe = ("import sys; sys.path.insert(0, 'src')\nfrom agent.platform import posix\nposix.WALL_GRACE_S = 5\n"
             "from agent.execute.sandbox import run_sandboxed\n"
             f"run_sandboxed({code!r}, [({str(tmp_path)!r}, 'work')], timeout_s=5)\n")
    p = subprocess.Popen([sys.executable, "-c", probe], cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    end = time.monotonic() + 60
    while not note.exists() and time.monotonic() < end:
        time.sleep(0.05)
    p.kill()
    p.wait()
    pid, end = int(note.read_text()), time.monotonic() + 60
    while _alive(pid) and time.monotonic() < end:
        time.sleep(0.2)
    assert not _alive(pid)


def test_the_watchdog_decides_on_the_process_group(monkeypatch):
    assert posix.over_limits(32, 32) is None
    assert "process limit" in posix.over_limits(33, 32)
    assert "memory limit" in posix.over_limits(3, 32, 600 * 2**20, 512 * 2**20)
    assert "reactive" in posix.over_limits(3, 32, 600 * 2**20, 512 * 2**20)


def test_the_watchdog_kills_the_group_and_records_why(monkeypatch):
    killed = []
    monkeypatch.setattr(posix.os, "killpg", lambda g, s: killed.append(g), raising=False)
    monkeypatch.setattr(posix, "signal", types.SimpleNamespace(SIGKILL=9))
    layer = types.SimpleNamespace(group_members=lambda pgid: [1, 2, 3],
                                  process_memory_bytes=lambda pid: 300 * 2**20)
    monkeypatch.setattr(platform_pkg, "current", layer)
    proc = types.SimpleNamespace(pid=77, returncode=-9, poll=lambda: None)
    posix._watch(proc, max_processes=32, memory_bytes=512 * 2**20)
    assert killed == [77]
    assert "memory limit" in posix.exit_note(proc, 30)


def test_macos_labels_its_memory_cap_reactive():
    note = darwin.limits_note(30, 512 * 2**20, 32)
    assert "REACTIVE" in note and "NOT kernel-enforced" in note and "RLIMIT_AS" in note
    assert "REACTIVE" in posix.limits_note(30, 512 * 2**20, 32)


PS = """    1     0 Ss   /sbin/launchd
  512     1 S    /Applications/Some App.app/Contents/MacOS/Some App
  900   512 R+   /usr/bin/python3
  901   900 Z+   <defunct>
"""


def test_darwin_reads_the_process_table_without_proc():
    rows = darwin.parse_ps_table(PS)
    assert rows == [(1, 0, "launchd"), (512, 1, "Some App"), (900, 512, "python3")], \
        "a zombie (901) is not a running process"
    assert darwin.parse_ps_groups("  900   900\n  901   900\n  902   1\n", 900) == [900, 901]


@pytest.mark.parametrize("sid,pgid,pid,ppid,want", [
    # An ordinary login: our session is not launchd's.
    ({0: 7, 1: 1, 900: 7}, {0: 7, 1: 1, 900: 7}, 900, 1, True),
    ({0: 7, 1: 1, 900: 3}, {0: 7, 1: 1, 900: 3}, 900, 1, False),     # another session's daemon
    # A launchd job (the macOS CI runner): everything shares session 1.
    ({0: 1, 1: 1, 900: 1}, {0: 50, 1: 1, 900: 50}, 900, 1, True),    # our orphan, adopted
    ({0: 1, 1: 1, 900: 1}, {0: 50, 1: 1, 900: 900}, 900, 1, False),  # a daemon in its own group
    ({0: 1, 1: 1, 900: 1, 800: 1}, {0: 50, 1: 1, 900: 50, 800: 50}, 900, 800, False),  # a live parent
])
def test_darwin_adoption_holds_inside_launchds_session(monkeypatch, sid, pgid, pid, ppid, want):
    monkeypatch.setattr(darwin.os, "getsid", lambda p: sid[p], raising=False)
    monkeypatch.setattr(darwin.os, "getpgid", lambda p: pgid[p], raising=False)
    assert darwin.adopted(pid, ppid) is want


def test_darwin_start_time_and_memory_parsers():
    assert darwin.parse_lstart("Thu Sep 25 12:00:01 2026") == int(time.mktime(
        time.strptime("Thu Sep 25 12:00:01 2026", "%a %b %d %H:%M:%S %Y")))
    assert darwin.parse_lstart("  ") is None
    vm = darwin.parse_vm_stat("Mach Virtual Memory Statistics: (page size of 16384 bytes)\n"
                              "Pages free:                               1000.\n"
                              "Pages inactive:                           500.\n"
                              "Pages speculative:                        20.\n")
    assert darwin.available_bytes(vm) == 16384 * 1520
    buf = bytearray(darwin._RUSAGE_BYTES)
    buf[darwin.FOOTPRINT_OFFSET:darwin.FOOTPRINT_OFFSET + 8] = (123 * 2**20).to_bytes(8, "little")
    assert darwin.footprint_from_rusage(bytes(buf)) == 123 * 2**20


def test_the_run_record_names_how_the_limits_held(ctx, task, workspace, scripted):
    from agent.execute.loop import run_task
    from agent.platform import current

    ctx.config.autonomy.auto_review = False
    ctx.config.autonomy.approve_scoped_writes = True
    scripted("cloud", "<code>\nprint(6 * 7)\n</code>", '<final>{"answer": "42"}</final>')
    run_task(ctx, task.id)
    receipts = [json.loads(p) for (p,) in ctx.conn.execute(
        "SELECT payload_json FROM events WHERE task_id=? AND type='tool.receipt'", (task.id,))]
    code = [r for r in receipts if r.get("tool") == "run_code"]
    assert code, "no run_code receipt"
    expected = current.limits_note(30, 512 * 2**20, current.spawn_denied_processes() or 32)
    assert expected and code[0].get("limits") == [expected]


@POSIX_ONLY
def test_real_memory_past_the_cap_does_not_allocate():
    from agent.execute.sandbox import run_sandboxed

    r = run_sandboxed("b = bytearray(640 * 2**20)\nimport time; time.sleep(1)\nprint('allocated')",
                      timeout_s=60)
    assert "allocated" not in r["stdout"], r


@POSIX_ONLY
def test_real_cpu_past_the_limit_is_killed():
    from agent.execute.sandbox import run_sandboxed

    t0 = time.time()
    r = run_sandboxed("while True: pass", timeout_s=3)
    assert r["returncode"] != 0 and time.time() - t0 < 30, r


@POSIX_ONLY
def test_real_processes_past_the_limit_are_killed_by_the_watchdog():
    from agent.execute.sandbox import run_sandboxed

    code = ("import subprocess, sys, time\n"
            "ps = [subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)']) "
            "for _ in range(40)]\ntime.sleep(10)\nprint('all ran')")
    r = run_sandboxed(code, timeout_s=60, allow_programs=True)
    assert "all ran" not in r["stdout"] and "process limit" in r["stderr"], r


@POSIX_ONLY
def test_real_a_file_past_the_size_limit_is_refused():
    from agent.execute.sandbox import run_sandboxed

    code = ("import os\nwith open('big.bin', 'wb') as f:\n"
            "    f.write(b'0' * (70 * 2**20))\nprint('wrote')")
    r = run_sandboxed(code, timeout_s=60)
    assert "wrote" not in r["stdout"], r


@POSIX_ONLY
def test_real_the_timeout_kills_grandchildren():
    from agent.execute.sandbox import run_sandboxed
    from agent.proc import _alive

    code = ("import subprocess, sys, time\n"
            "g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
            "print(g.pid, flush=True)\ntime.sleep(120)")
    r = run_sandboxed(code, timeout_s=3, allow_programs=True)
    assert r["stderr"] == "TIMEOUT"
    time.sleep(1)
    for line in (r["stdout"] or "").split():
        if line.isdigit():
            assert not _alive(int(line)), "a grandchild outlived the timeout"


@POSIX_ONLY
def test_real_kill_tree_does_not_kill_its_caller():
    probe = ("import subprocess, sys; sys.path.insert(0, 'src')\n"
             "from agent.proc import kill_tree\n"
             "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
             "kill_tree(c.pid)\nprint('survived', flush=True)\n")
    p = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True,
                       timeout=60, start_new_session=True,
                       cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    assert "survived" in p.stdout, (p.returncode, p.stdout, p.stderr)


@POSIX_ONLY
def test_real_limits_hold_when_the_caller_is_threaded():
    from agent.execute.sandbox import run_sandboxed

    out = []
    ts = [threading.Thread(target=lambda: out.append(run_sandboxed("print(1)", timeout_s=60)))
          for _ in range(8)]
    [t.start() for t in ts]
    [t.join(120) for t in ts]
    assert len(out) == 8 and all(r["returncode"] == 0 for r in out), out


@DARWIN_ONLY
def test_real_darwin_sees_processes_and_their_memory():
    from agent.proc import process_start_time, process_table

    assert any(pid == os.getpid() for pid, _, _ in process_table())
    assert process_start_time(os.getpid()) is not None
    assert (darwin.process_memory_bytes(os.getpid()) or 0) > 0
