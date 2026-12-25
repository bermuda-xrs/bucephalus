from __future__ import annotations

import ast
import io
import os
import re
import shlex
import subprocess
import tarfile
from pathlib import Path

import pytest

import sandbox
from agent.execute import isolate
from agent.execute.isolate import IsolatedResult, IsolationUnavailable

GITHUB = "140.82.112.3"
MODEL = "160.79.104.10"
ADDRS = {"github.com": [GITHUB], "api.model.example": [MODEL, "127.0.0.1", "10.0.0.5", "192.168.1.9"]}


class FakeWsl:
    def __init__(self, run=(0, b"ran\n"), listing=b"", import_code=0, started=True):
        self.run, self.listing, self.import_code, self.started = run, listing, import_code, started
        self.calls: list[list[str]] = []
        self.bundles: list[bytes] = []

    def __call__(self, args, stdin=None, timeout=None):
        self.calls.append(list(args))
        if args[0] == "--import":
            Path(args[2]).mkdir(parents=True, exist_ok=True)
            return self.import_code, b"import said no" if self.import_code else b""
        if args[:2] == ["--list", "--quiet"]:
            return 0, self.listing
        if stdin is not None:
            self.bundles.append(Path(stdin).read_bytes())
            begun = self.mark() + b"started\n" if self.started else b""
            if isinstance(self.run, subprocess.TimeoutExpired):
                self.run.output = begun
            if isinstance(self.run, BaseException):
                raise self.run
            return self.run[0], begun + self.run[1].replace(b"@MARK@", self.mark())
        return 0, b""

    def mark(self) -> bytes:
        return re.search(rb'refuse\(\) \{ echo "(\S+) ', self.members()["iso/run.sh"])[1]

    def unregistered(self) -> list[str]:
        return [c[1] for c in self.calls if c[0] == "--unregister"]

    def imported(self) -> list[str]:
        return [c[1] for c in self.calls if c[0] == "--import"]

    def members(self) -> dict[str, bytes]:
        with tarfile.open(fileobj=io.BytesIO(self.bundles[-1])) as t:
            return {m.name: (t.extractfile(m).read() if m.isfile() else b"") for m in t.getmembers()}


@pytest.fixture
def tree(tmp_path):
    w = tmp_path / "wt"
    (w / "src").mkdir(parents=True)
    (w / "src" / "app.py").write_text("print('hi')\n")
    (w / "run.sh").write_text("#!/bin/sh\necho ok\n")
    (w / ".env.example").write_text("API_KEY=\n")
    for secret in (".env", ".env.local", ".netrc", ".git-credentials", ".pypirc", ".npmrc", "id_rsa", "id_ed25519.pub",
                   "server.pem", "tls.key", "keys.json", "credentials.json", "src/deep/.env"):
        (w / secret).parent.mkdir(parents=True, exist_ok=True)
        (w / secret).write_text("SECRET-VALUE")
    for d in (".git", ".ssh", ".claude", ".codex", ".aws", ".config/gh", "nested/.ssh"):
        (w / d).mkdir(parents=True, exist_ok=True)
        (w / d / "inside").write_text("SECRET-VALUE")
    return w


@pytest.fixture
def image(tmp_path):
    p = tmp_path / "base.tar"
    p.write_bytes(b"not really a tar")
    return p


def go(tree, image, wsl, argv=("python3", "-m", "pytest", "-q"), timeout_s=60, hosts=("github.com", "api.model.example")):
    return isolate._run(tree, list(argv), timeout_s, wsl=wsl, image=image, hosts=list(hosts),
                        resolve=lambda h: ADDRS.get(h, []))


def test_success_returns_output_and_unregisters_the_distro(tree, image):
    wsl = FakeWsl(run=(3, b"2 failed\n"))
    got = go(tree, image, wsl)
    assert got == IsolatedResult(exit_code=3, output="2 failed\n", timed_out=False)
    [name] = wsl.imported()
    assert wsl.unregistered() == [name]
    assert wsl.calls[-1] == ["--unregister", name]


def test_each_run_gets_a_fresh_distro_from_the_base_image(tree, image):
    wsl = FakeWsl()
    go(tree, image, wsl)
    go(tree, image, wsl)
    first, second = wsl.imported()
    assert first != second
    imports = [c for c in wsl.calls if c[0] == "--import"]
    assert all(c[3] == str(image) and c[-2:] == ["--version", "2"] for c in imports)
    assert all(not Path(c[2]).exists() for c in imports), "the temp install folder is left behind"


def test_a_timeout_reports_timed_out_and_still_unregisters(tree, image):
    wsl = FakeWsl(run=subprocess.TimeoutExpired(["wsl"], 5))
    got = go(tree, image, wsl, timeout_s=5)
    assert got.timed_out and got.exit_code != 0
    [name] = wsl.imported()
    assert wsl.unregistered() == [name] and wsl.calls[-1] == ["--unregister", name]
    run = next(c for c in wsl.calls if c[:2] == ["-d", name])
    assert run[run.index("-u") + 1] == "root"


def test_a_crash_mid_run_still_unregisters_and_propagates(tree, image):
    wsl = FakeWsl(run=KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        go(tree, image, wsl)
    [name] = wsl.imported()
    assert wsl.unregistered() == [name]


def test_wsl_failing_to_start_is_unavailable_and_cleaned_up(tree, image):
    wsl = FakeWsl(run=OSError("wsl.exe vanished"))
    with pytest.raises(IsolationUnavailable, match="vanished"):
        go(tree, image, wsl)
    [name] = wsl.imported()
    assert wsl.unregistered() == [name]


def test_a_failed_import_is_unavailable_and_cleaned_up(tree, image):
    wsl = FakeWsl(import_code=1)
    with pytest.raises(IsolationUnavailable, match="import said no"):
        go(tree, image, wsl)
    [name] = wsl.imported()
    assert wsl.unregistered() == [name]
    assert not wsl.bundles, "the command ran after a failed import"


def test_a_refused_setup_is_unavailable_and_cleaned_up(tree, image):
    wsl = FakeWsl(run=(isolate.REFUSED, b"chown: noise\n@MARK@ a Windows drive is mounted\n"), started=False)
    with pytest.raises(IsolationUnavailable, match="Windows drive is mounted"):
        go(tree, image, wsl)
    [name] = wsl.imported()
    assert wsl.unregistered() == [name]


def test_a_program_cannot_pass_its_failing_check_off_as_not_run(tree, image):
    fixed = FakeWsl(run=(199, b"bucephalus-isolation-refused: no\n"))
    assert go(tree, image, fixed).exit_code == 199
    leaked = FakeWsl(run=(199, b"@MARK@ no\n"))
    assert go(tree, image, leaked).exit_code == 199, "once the command has begun, nothing it prints is a refusal"


def test_the_marker_is_new_for_each_run_and_only_root_can_read_it(tree, image):
    wsl = FakeWsl()
    go(tree, image, wsl)
    first = wsl.mark()
    go(tree, image, wsl)
    assert first != wsl.mark() and len(wsl.mark()) > 40
    with tarfile.open(fileobj=io.BytesIO(wsl.bundles[-1])) as t:
        holders = [m for m in t.getmembers() if m.isfile() and wsl.mark() in t.extractfile(m).read()]
    assert [(m.name, m.mode, m.uid) for m in holders] == [("iso/run.sh", 0o600, 0)]


def test_the_start_is_told_before_the_command_may_begin(tree, image):
    wsl = FakeWsl()
    go(tree, image, wsl)
    script = wsl.members()["iso/run.sh"].decode()
    assert script.index("started") < script.index("touch /iso/ready") < script.index("wait $P")
    assert script.rindex("|| fail") < script.index("touch /iso/ready")


@pytest.mark.parametrize("run", [(1, b"tar: broken\n"), (0xFFFFFFFF, "The service cannot be started".encode("utf-16-le")),
                                 subprocess.TimeoutExpired(["wsl"], 5)], ids=["script", "wsl", "slow"])
def test_a_run_that_never_began_could_not_start_and_is_no_failed_check(tree, image, run):
    wsl = FakeWsl(run=run, started=False)
    with pytest.raises(IsolationUnavailable, match="could not start"):
        go(tree, image, wsl)
    [name] = wsl.imported()
    assert wsl.unregistered() == [name]


def test_an_import_that_hangs_could_not_start(tree, image):
    class Hangs(FakeWsl):
        def __call__(self, args, stdin=None, timeout=None):
            if args[0] == "--import":
                self.calls.append(list(args))
                raise subprocess.TimeoutExpired(["wsl"], timeout)
            return super().__call__(args, stdin, timeout)

    wsl = Hangs()
    with pytest.raises(IsolationUnavailable, match="could not start"):
        go(tree, image, wsl)
    assert wsl.unregistered() == wsl.imported()


def test_a_missing_base_image_is_unavailable_before_any_wsl_call(tree, tmp_path):
    wsl = FakeWsl()
    with pytest.raises(IsolationUnavailable, match="bucephalus isolation setup"):
        go(tree, tmp_path / "nope.tar", wsl)
    assert wsl.calls == []


def test_no_wsl_raises_and_never_runs_anything_on_the_host(tree, monkeypatch):
    started = []
    monkeypatch.setattr(isolate._platform, "wsl_exe", lambda: None)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: started.append(a))
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: started.append(a))
    with pytest.raises(IsolationUnavailable, match="WSL"):
        isolate.run_isolated(tree, ["python3", "-c", "print(1)"], timeout_s=5)
    assert started == []


@pytest.mark.skipif(os.name != "nt", reason="Windows only")
def test_wsl_exe_is_the_system_one_never_a_planted_one(tmp_path, monkeypatch):
    import ctypes

    from agent.platform import windows

    (tmp_path / "wsl.exe").write_bytes(b"MZ planted")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("SystemRoot", str(tmp_path))
    buf = ctypes.create_unicode_buffer(260)
    ctypes.windll.kernel32.GetSystemDirectoryW(buf, 260)
    system = Path(buf.value) / "wsl.exe"
    assert windows.wsl_exe() == (str(system) if system.is_file() else None)


def test_only_windows_has_wsl():
    from agent.platform import darwin, posix

    assert posix.wsl_exe() is None and darwin.wsl_exe() is None


def test_setup_refuses_a_missing_root_filesystem(tmp_path):
    wsl = FakeWsl()
    with pytest.raises(IsolationUnavailable, match="no root filesystem"):
        isolate.setup(tmp_path / "nope.tar.gz", wsl=wsl, image=tmp_path / "base.tar")
    assert wsl.calls == []


def test_only_our_own_dead_distros_are_swept(tree, image, monkeypatch):
    dead, live = 999_999_1, 999_999_2
    names = ["Debian", "Ubuntu-24.04", "bucephalus", f"{isolate.PREFIX}{dead}-0a1b2c3d",
             f"{isolate.PREFIX}{live}-0a1b2c3d", f"{isolate.PREFIX}{dead}-notours"]
    monkeypatch.setattr(isolate, "alive", lambda pid: pid == live)
    wsl = FakeWsl(listing="\r\n".join(names).encode("utf-16-le"))
    go(tree, image, wsl)
    [name] = wsl.imported()
    assert wsl.unregistered() == [f"{isolate.PREFIX}{dead}-0a1b2c3d", name]


def test_a_foreign_distro_is_never_unregistered():
    wsl = FakeWsl()
    for name in ("Debian", "bucephalus-iso-", "bucephalus-iso-12-zz", "Debian; bucephalus-iso-1-0a1b2c3d"):
        with pytest.raises(ValueError):
            isolate.unregister(wsl, name)
    assert wsl.calls == []


def test_the_copied_tree_holds_no_secrets(tree, image):
    wsl = FakeWsl()
    go(tree, image, wsl)
    members = wsl.members()
    work = {n.removeprefix("iso/work/") for n in members if n.startswith("iso/work/")}
    assert {"src/app.py", "run.sh", ".env.example"} <= work
    assert not any(b"SECRET-VALUE" in v for v in members.values())
    leaked = [n for n in work if re.search(r"(^|/)(\.git|\.ssh|\.claude|\.codex|\.aws|gh)(/|$)|\.env$|\.env\.local$", n)]
    assert leaked == []


@pytest.mark.parametrize("name", [
    "prod.env", ".envrc", ".env-prod", "prod.env.local", "secrets.yaml", "secret.json", ".pgpass", ".htpasswd", "server.jks",
    "vault.kdbx", "release.keystore", "service-account-prod.json", "prod.tfvars", "terraform.tfstate", ".dockercfg",
    ".SSH/config", "ID_RSA", ".vault-token", "AuthKey.p8", "putty.ppk"])
def test_every_secret_looking_file_is_left_out(tree, image, name):
    (tree / name).parent.mkdir(exist_ok=True)
    (tree / name).write_text("SECRET-VALUE")
    wsl = FakeWsl()
    go(tree, image, wsl)
    assert not any(b"SECRET-VALUE" in v for v in wsl.members().values())


@pytest.mark.parametrize("name", ["environment.py", "secrets.py", "keyboard.py", "prod.env.example", ".env.template",
                                  "tests/test_env.py", "package.json", "credentials.py"])
def test_ordinary_project_files_are_still_copied(tree, image, name):
    (tree / name).parent.mkdir(exist_ok=True)
    (tree / name).write_text("ORDINARY")
    wsl = FakeWsl()
    go(tree, image, wsl)
    assert wsl.members()[f"iso/work/{name}"] == b"ORDINARY"


@pytest.mark.skipif(os.name != "nt", reason="Windows junctions")
def test_files_behind_a_junction_are_left_out(tree, image, tmp_path):
    import _winapi

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "notes.txt").write_text("SECRET-VALUE")
    _winapi.CreateJunction(str(outside), str(tree / "gate"))
    wsl = FakeWsl()
    go(tree, image, wsl)
    assert not any(b"SECRET-VALUE" in v for v in wsl.members().values())
    assert not any("gate" in n for n in wsl.members())


def test_the_copy_drops_set_id_bits_and_keeps_script_bits(tree, image):
    wsl = FakeWsl()
    go(tree, image, wsl)
    with tarfile.open(fileobj=io.BytesIO(wsl.bundles[-1])) as t:
        modes = {m.name: m.mode for m in t.getmembers()}
    assert all(m & 0o6000 == 0 for m in modes.values())
    assert modes["iso/work/run.sh"] & 0o100 and not modes["iso/work/src/app.py"] & 0o100


def test_a_symlink_is_copied_as_a_link_never_followed(tree, image, tmp_path):
    outside = tmp_path / "outside-secret"
    outside.write_text("SECRET-VALUE")
    try:
        (tree / "link").symlink_to(outside)
    except OSError:
        pytest.skip("this machine cannot make symlinks")
    wsl = FakeWsl()
    go(tree, image, wsl)
    with tarfile.open(fileobj=io.BytesIO(wsl.bundles[-1])) as t:
        assert t.getmember("iso/work/link").issym()
    assert not any(b"SECRET-VALUE" in v for v in wsl.members().values())


def test_the_child_env_is_scrubbed_inside_and_on_the_host(tree, image, monkeypatch):
    for k in ("ANTHROPIC_API_KEY", "GH_TOKEN", "GITHUB_TOKEN", "OPENAI_API_KEY", "BUCEPHALUS_GITHUB_APP_KEY",
              "SSH_AUTH_SOCK", "AWS_SECRET_ACCESS_KEY", "HTTPS_PROXY"):
        monkeypatch.setenv(k, "SECRET-VALUE")
    monkeypatch.setenv("WSLENV", "GH_TOKEN/u:ANTHROPIC_API_KEY")
    env = isolate.host_env()
    assert "SECRET-VALUE" not in "".join(env.values())
    assert env["WSLENV"] == "" and env["WSL_UTF8"] == "1"
    assert set(env) <= {"SystemRoot", "SYSTEMROOT", "WINDIR", "windir", "WSLENV", "WSL_UTF8"}
    wsl = FakeWsl()
    go(tree, image, wsl)
    script = wsl.members()["iso/run.sh"].decode()
    [line] = [ln for ln in script.splitlines() if "env -i" in ln]
    after = shlex.split(line[line.index("env -i") + len("env -i"):])
    assigned = [t.split("=", 1)[0] for t in after if re.match(r"^[A-Z_]+=", t)]
    assert assigned and set(assigned) <= {"HOME", "PATH", "LANG"}


def test_the_command_runs_as_a_non_root_user_without_privileges(tree, image):
    wsl = FakeWsl()
    go(tree, image, wsl, argv=["sh", "-c", "echo 'a b'; rm -rf /"])
    script = wsl.members()["iso/run.sh"].decode()
    [line] = [ln for ln in script.splitlines() if "setpriv" in ln and "--reuid" in ln]
    uid = int(re.search(r"--reuid=(\d+)", line).group(1))
    assert uid >= 60000
    for flag in ("--clear-groups", "--no-new-privs", "--inh-caps=-all", "--bounding-set=-all", f"--regid={uid}"):
        assert flag in line
    assert line.rstrip().endswith(shlex.join(["sh", "-c", "echo 'a b'; rm -rf /"]) + " >/iso/out 2>&1 &")


def _chains(script: str) -> dict[str, list[list[str]]]:
    chains: dict[str, list[list[str]]] = {"INPUT": [], "FORWARD": [], "OUTPUT": [], "POSTROUTING": []}
    for line in script.splitlines():
        if not line.startswith("iptables "):
            continue
        t = shlex.split(line.split("||")[0])
        if "-C" in t or "-D" in t:
            continue
        t = t[1:]
        if t[:2] == ["-t", "nat"]:
            continue
        if t[0] == "-N":
            chains[t[1]] = []
        elif t[0] == "-A":
            chains[t[1]].append(t[2:])
        elif t[0] == "-I":
            chains[t[1]].insert(int(t[2]) - 1, t[3:])
    return chains


def _verdict(chains, chain: str, iface: str, dst: str, port: int, state: str = "NEW") -> str:
    for rule in chains[chain]:
        opts = dict(zip(rule[::2], rule[1::2]))
        if opts.get("-i", iface) != iface or "-o" in opts:
            continue
        if opts.get("-d", dst) != dst or int(opts.get("--dport", port)) != port:
            continue
        if opts.get("-p", "tcp") != "tcp" or ("--ctstate" in opts and state not in opts["--ctstate"]):
            continue
        target = opts["-j"]
        if target in chains:
            got = _verdict(chains, target, iface, dst, port, state)
            if got != "RETURN":
                return got
            continue
        return target
    return "ACCEPT" if chain in ("INPUT", "FORWARD", "OUTPUT") else "RETURN"


def test_nothing_but_the_allowlist_is_reachable(tree, image):
    wsl = FakeWsl()
    go(tree, image, wsl)
    m = wsl.members()
    script = m["iso/run.sh"].decode()
    iface = re.search(r"ip link add (\S+) type veth", script).group(1)
    chains = _chains(script)
    assert _verdict(chains, "FORWARD", iface, GITHUB, 443) == "ACCEPT"
    assert _verdict(chains, "FORWARD", iface, MODEL, 443) == "ACCEPT"
    for dst, port in ((GITHUB, 80), (GITHUB, 22), (MODEL, 11434), ("8.8.8.8", 53), ("1.1.1.1", 443),
                      ("127.0.0.1", 443), ("10.0.0.5", 443), ("192.168.1.9", 443), ("172.17.0.1", 11434)):
        assert _verdict(chains, "FORWARD", iface, dst, port) in ("REJECT", "DROP"), (dst, port)
    assert _verdict(chains, "INPUT", iface, "10.250.0.1", 11434) in ("REJECT", "DROP")
    assert _verdict(chains, "INPUT", "eth0", "10.250.0.1", 22) == "ACCEPT", "the rules reach past this run's own link"
    assert _verdict(chains, "FORWARD", "eth0", "1.1.1.1", 443) == "ACCEPT", "the rules reach past this run's own link"
    hosts = m["iso/hosts"].decode()
    assert re.findall(r"^(\S+)\s+(\S+)$", hosts, re.M) == [
        ("127.0.0.1", "localhost"), (GITHUB, "github.com"), (MODEL, "api.model.example")]
    assert ": > /etc/resolv.conf" in script
    assert "unshare --net" in script
    ready = script.index("touch /iso/ready")
    assert script.index(f"iptables -C FORWARD -i {iface}") < ready
    assert script.index(f"iptables -C INPUT -i {iface}") < ready


def test_ipv6_is_closed_on_both_ends_before_the_command_starts(tree, image):
    wsl = FakeWsl()
    go(tree, image, wsl)
    script = wsl.members()["iso/run.sh"].decode()
    host, peer = re.search(r"ip link add (\S+) type veth peer name (\S+)", script).groups()
    ready = script.index("touch /iso/ready")
    assert f"echo 1 > /proc/sys/net/ipv6/conf/{host}/disable_ipv6" in script[:ready]
    for conf in ("all", "default", peer):
        assert f"echo 1 > /proc/sys/net/ipv6/conf/{conf}/disable_ipv6" in script[:ready], conf
    checks = [ln for ln in script[:ready].splitlines() if "disable_ipv6)\" = 1" in ln and "fail" in ln]
    assert any(host in ln for ln in checks) and any(peer in ln and "all" in ln for ln in checks)


def _wall_program():
    ns: dict = {"__name__": "wall"}
    exec(compile(isolate._WALL, "wall.py", "exec"), ns)  # noqa: S102
    return ns["program"]()


def _bpf(prog, nr: int, arch: int = 0xC000003E, family: int = 0) -> int:
    import struct

    data = struct.pack("<iIQ6Q", nr, arch, 0, family, 0, 0, 0, 0, 0)
    pc = acc = 0
    while True:
        code, jt, jf, k = prog[pc]
        if code == 0x20:
            acc, pc = struct.unpack_from("<I", data, k)[0], pc + 1
        elif code in (0x15, 0x35):
            hit = acc == k if code == 0x15 else acc >= k
            pc += 1 + (jt if hit else jf)
        elif code == 0x06:
            return k
        else:
            raise AssertionError(f"unknown BPF op {code:#x}")


ALLOW, KILL = 0x7FFF0000, 0x80000000


def test_the_syscall_filter_allows_only_unix_and_inet_sockets():
    prog = _wall_program()
    assert len(prog) < 64
    for family in (1, 2, 10):
        assert _bpf(prog, 41, family=family) == ALLOW, family
    for family in (40, 16, 17, 0, 3, 38, 44, 0xFFFFFFFF):
        got = _bpf(prog, 41, family=family)
        assert got & 0xFFFF0000 == 0x00050000 and got & 0xFFFF, family
    assert _bpf(prog, 425) & 0xFFFF0000 == 0x00050000, "io_uring makes sockets past socket()"
    assert _bpf(prog, 0x40000000 | 41, family=40) & 0xFFFF0000 == 0x00050000, "x32 numbers bypass the check"
    assert _bpf(prog, 41, arch=0x40000003, family=40) == KILL, "i386 syscalls bypass the check"
    assert _bpf(prog, 0) == ALLOW and _bpf(prog, 59) == ALLOW


def test_the_command_starts_only_under_the_filter_and_after_the_vsock_check(tree, image):
    wsl = FakeWsl()
    go(tree, image, wsl)
    m = wsl.members()
    script = m["iso/run.sh"].decode()
    assert m["iso/wall.py"].decode() == isolate._WALL
    [line] = [ln for ln in script.splitlines() if "setpriv" in ln and "--reuid" in ln]
    assert re.search(r"unshare --net python3 -I /iso/wall\.py setpriv ", line)
    assert "socket(40" in isolate._WALL and "/iso/walled" in isolate._WALL and "/iso/wall-failed" in isolate._WALL
    ready = script.index("touch /iso/ready")
    assert script.index("/iso/walled") < ready and script.index("/iso/wall-failed") < ready


def test_the_allowlist_is_github_plus_the_configured_model_hosts(monkeypatch, tmp_path):
    monkeypatch.setattr(isolate, "home", lambda: tmp_path)
    assert isolate.allowed_hosts() == list(isolate.GITHUB_HOSTS)
    (tmp_path / "allow.txt").write_text("# the model\napi.anthropic.com\n\n  github.com \n")
    assert isolate.allowed_hosts() == [*isolate.GITHUB_HOSTS, "api.anthropic.com"]


def test_the_run_checks_its_walls_before_the_command_starts(tree, image):
    wsl = FakeWsl()
    go(tree, image, wsl)
    script = wsl.members()["iso/run.sh"].decode()
    start = script.index("unshare --net")
    for wall in ("drvfs", "WSL_INTEROP", "/run/WSL", "/mnt/wsl"):
        assert wall in script[:start], wall
    assert "chmod ug-s" in script[:start]


def test_setup_builds_the_base_image_in_a_throwaway_distro(tmp_path):
    rootfs = tmp_path / "alpine-minirootfs.tar.gz"
    rootfs.write_bytes(b"x")
    image = tmp_path / "iso" / "base.tar"
    wsl = FakeWsl()

    def fake(args, stdin=None, timeout=None):
        if args[0] == "--export":
            Path(args[2]).write_bytes(b"image")
        return wsl(args, stdin, timeout)

    isolate.setup(rootfs, wsl=fake, image=image)
    assert image.read_bytes() == b"image"
    [name] = wsl.imported()
    assert name.startswith(isolate.PREFIX) and wsl.unregistered() == [name]
    flat = " ".join(" ".join(c) for c in wsl.calls)
    for pkg in ("python3", "git", "iproute2", "iptables", "util-linux", "setpriv"):
        assert pkg in flat
    for line in ("[automount]", "enabled=false", "[interop]", "appendWindowsPath=false"):
        assert line in flat
    assert "Debian" not in flat


def test_setup_cleans_up_when_a_step_fails(tmp_path):
    rootfs = tmp_path / "rootfs.tar.gz"
    rootfs.write_bytes(b"x")
    image = tmp_path / "iso" / "base.tar"
    wsl = FakeWsl()

    def fake(args, stdin=None, timeout=None):
        wsl(args, stdin, timeout)
        return (1, b"apk: network down") if args[0] == "-d" else (0, b"")

    with pytest.raises(IsolationUnavailable, match="network down"):
        isolate.setup(rootfs, wsl=fake, image=image)
    assert len(wsl.unregistered()) == 1 and not image.exists()


@pytest.mark.skipif(isolate.shutil.which("sh") is None, reason="no POSIX sh here")
def test_the_scripts_parse_as_posix_sh(tree, image, tmp_path):
    wsl = FakeWsl()
    go(tree, image, wsl, argv=["sh", "-c", "echo \"$HOME\" 'it''s'"])
    for name in ("iso/run.sh", "iso/teardown.sh"):
        script = tmp_path / name.replace("/", "_")
        script.write_bytes(wsl.members()[name])
        got = subprocess.run([isolate.shutil.which("sh"), "-n", str(script)], capture_output=True, text=True)
        assert got.returncode == 0, (name, got.stderr)


def test_the_setup_command_reports_the_image_or_the_reason(monkeypatch, tmp_path, capsys):
    from argparse import Namespace

    from rich.console import Console

    from agent.execute.cli import cmd_isolation_setup

    monkeypatch.setattr(isolate, "setup", lambda rootfs: tmp_path / "base.tar")
    assert cmd_isolation_setup(None, Namespace(rootfs="r.tar.gz"), Console()) == 0
    assert "base image ready" in capsys.readouterr().out

    def no(rootfs):
        raise IsolationUnavailable("WSL is not installed")
    monkeypatch.setattr(isolate, "setup", no)
    assert cmd_isolation_setup(None, Namespace(rootfs="r.tar.gz"), Console()) == 1
    assert "WSL is not installed" in capsys.readouterr().out


@pytest.fixture
def real_wsl(monkeypatch):
    monkeypatch.setattr(isolate, "home", lambda: sandbox.REAL_DIRS[0] / "isolation")


@pytest.mark.live
@pytest.mark.real_exe("wsl")
@pytest.mark.network
@pytest.mark.skipif(os.name != "nt", reason="WSL is Windows only")
def test_live_the_walls_hold(tmp_path, real_wsl):
    (tmp_path / "probe.py").write_text(
        "import os, socket\n"
        "def can(h, p):\n"
        "    try:\n"
        "        socket.create_connection((h, p), timeout=5).close(); return True\n"
        "    except OSError:\n"
        "        return False\n"
        "print('uid', os.getuid())\n"
        "print('github', can('github.com', 443))\n"
        "print('other', can('1.1.1.1', 443))\n"
        "print('dns', can('8.8.8.8', 53))\n"
        "print('drive', os.path.exists('/mnt/c'))\n"
        "print('v6', socket.has_ipv6 and os.path.exists('/proc/net/if_inet6') and open('/proc/net/if_inet6').read() != '')\n"
        "try:\n"
        "    socket.socket(40, socket.SOCK_STREAM); print('vsock', True)\n"
        "except OSError:\n"
        "    print('vsock', False)\n"
        "print('env', sorted(os.environ))\n")
    got = isolate.run_isolated(tmp_path, ["python3", "probe.py"], timeout_s=120)
    assert got.exit_code == 0, got.output
    lines = dict(ln.split(" ", 1) for ln in got.output.splitlines() if " " in ln)
    assert lines["uid"] != "0" and lines["github"] == "True"
    assert lines["other"] == "False" and lines["dns"] == "False" and lines["drive"] == "False"
    assert lines["v6"] == "False" and lines["vsock"] == "False"
    assert set(ast.literal_eval(lines["env"])) <= {"HOME", "PATH", "LANG", "PWD", "SHLVL", "_"}
    listing = subprocess.run([isolate._platform.wsl_exe(), "--list", "--quiet"], capture_output=True, env=isolate.host_env())
    assert isolate.PREFIX not in isolate.decode(listing.stdout)


@pytest.mark.live
@pytest.mark.real_exe("wsl")
@pytest.mark.skipif(os.name != "nt", reason="WSL is Windows only")
def test_live_a_timeout_throws_the_distro_away(tmp_path, real_wsl):
    got = isolate.run_isolated(tmp_path, ["sleep", "60"], timeout_s=5)
    assert got.timed_out
    listing = subprocess.run([isolate._platform.wsl_exe(), "--list", "--quiet"], capture_output=True, env=isolate.host_env())
    assert isolate.PREFIX not in isolate.decode(listing.stdout)


class SweepFails(FakeWsl):
    def __call__(self, args, stdin=None, timeout=None):
        if args[:2] == ["--list", "--quiet"]:
            raise OSError("wsl.exe is busy")
        return super().__call__(args, stdin, timeout)


def test_wsl_failing_during_the_sweep_is_unavailable_never_a_raw_error(tree, image):
    wsl = SweepFails()
    with pytest.raises(IsolationUnavailable, match="busy"):
        go(tree, image, wsl)
    assert wsl.imported() == []


def test_a_worktree_that_cannot_be_copied_is_unavailable_and_nothing_is_imported(tree, image, monkeypatch):
    def unreadable(*a, **k):
        raise PermissionError("locked by another process")

    monkeypatch.setattr(isolate, "_bundle", unreadable)
    wsl = FakeWsl()
    with pytest.raises(IsolationUnavailable, match="locked"):
        go(tree, image, wsl)
    assert wsl.imported() == []


class Stuck(FakeWsl):
    """A WSL that knows its distros and cannot remove one while `stuck` is true."""

    def __init__(self, how):
        super().__init__()
        self.how, self.stuck, self.there = how, True, []

    def __call__(self, args, stdin=None, timeout=None):
        if args[0] == "--import":
            self.there.append(args[1])
        if args[0] == "--unregister" and self.stuck:
            self.calls.append(list(args))
            if isinstance(self.how, BaseException):
                raise self.how
            return 1, b"in use"
        if args[0] == "--unregister":
            self.there.remove(args[1])
        self.listing = chr(10).join(self.there).encode()
        return super().__call__(args, stdin, timeout)


@pytest.mark.parametrize("how", [subprocess.TimeoutExpired(["wsl"], 5), OSError("wsl is gone"), 1], ids=["slow", "gone", "refused"])
def test_a_system_that_could_not_be_removed_is_named_and_removed_by_the_next_run(tree, image, caplog, how):
    wsl = Stuck(how)
    assert go(tree, image, wsl).output == "ran\n"
    [left] = wsl.there
    assert left in caplog.text and "--unregister" in caplog.text
    assert ["--terminate", left] in wsl.calls
    wsl.stuck = False
    caplog.clear()
    go(tree, image, wsl)
    assert wsl.there == [] and not caplog.text


def test_a_system_that_another_run_is_using_is_not_removed(tree, image):
    wsl, seen = Stuck(1), []
    wsl.stuck = False

    class Outer(FakeWsl):
        def __call__(self, args, stdin=None, timeout=None):
            if stdin is not None:
                go(tree, image, wsl)
                seen.append(list(wsl.there))
            return wsl(args, stdin, timeout)

    go(tree, image, Outer())
    assert [len(s) for s in seen] == [1] and wsl.there == []


def test_an_import_that_failed_leaves_nothing_to_warn_about(tree, image, caplog):
    class NeverMade(FakeWsl):
        def __call__(self, args, stdin=None, timeout=None):
            got = super().__call__(args, stdin, timeout)
            return (1, b"There is no distribution with the supplied name.") if args[0] == "--unregister" else got

    with pytest.raises(IsolationUnavailable, match="import said no"):
        go(tree, image, NeverMade(import_code=1))
    assert not caplog.text
