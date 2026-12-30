from __future__ import annotations

import io
import ipaddress
import logging
import os
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from ..paths import user_data_dir
from ..platform import current as _platform
from ..scratch import drop
from .shadow import _is_link

log = logging.getLogger("agent.isolate")

PREFIX = "bucephalus-iso-"
GITHUB_HOSTS = ("github.com", "api.github.com", "codeload.github.com", "raw.githubusercontent.com",
                "objects.githubusercontent.com")
PORT = 443
OUTPUT_CAP = 16000
REFUSED = 199
STEP_TIMEOUT = 120
RETRY_TIMEOUT = 30
IMPORT_TIMEOUT = 600
SETUP = ("run `bucephalus isolation setup <alpine-minirootfs-x86_64.tar.gz>` once; "
         "docs/DEFERRED.md D102 has the download and the steps")

_NAME = re.compile(rf"^{re.escape(PREFIX)}(\d+)-[0-9a-f]{{8}}$")
_SKIP = {".git", ".ssh", ".gnupg", ".aws", ".azure", ".kube", ".docker", ".claude", ".codex", ".grok", ".copilot",
         ".anthropic"}
_SECRET = re.compile(r"^((.+)?\.env(rc|[._-].+)?|_?\.?netrc|\.git-credentials|\.pypirc|\.npmrc|\.pgpass|\.my\.cnf|\.htpasswd"
                     r"|\.dockercfg|\.s3cfg|\.boto|\.vault-token|keys\.json|(.+[._-])?(credentials?|secrets?)\.(json|ya?ml|toml|ini|txt)"
                     r"|service[_-]?account.*\.json|id_(rsa|dsa|ecdsa|ed25519)(\.pub)?|.+\.tfstate(\.backup)?|.+\.tfvars(\.json)?"
                     r"|.+\.(pem|key|p8|p12|pfx|ppk|jks|keystore|kdbx))$", re.I)
_NOT_SECRET = re.compile(r"\.(example|sample|template|dist)\Z", re.I)

_in_use: set[str] = set()

Wsl = Callable[[list[str], Path | None, float | None], tuple[int, bytes]]


def looks_secret(name: str) -> bool:
    return bool(_SECRET.match(name)) and not _NOT_SECRET.search(name)


class IsolationUnavailable(RuntimeError):
    pass


@dataclass(frozen=True)
class IsolatedResult:
    exit_code: int
    output: str
    timed_out: bool


def run_isolated(worktree: Path, argv: list[str], *, timeout_s: int) -> IsolatedResult:
    return _run(Path(worktree), argv, timeout_s, wsl=_wsl(), image=image_path(), hosts=allowed_hosts(),
                resolve=_resolve)


def home() -> Path:
    return user_data_dir() / "isolation"


def image_path() -> Path:
    return home() / "base.tar"


def allowed_hosts() -> list[str]:
    try:
        extra = (home() / "allow.txt").read_text(encoding="utf-8").splitlines()
    except OSError:
        extra = []
    lines = (ln.split("#", 1)[0].strip() for ln in extra)
    return list(dict.fromkeys([*GITHUB_HOSTS, *filter(None, lines)]))


def alive(pid: int) -> bool:
    return _platform.alive(pid)


def host_env() -> dict[str, str]:
    env = {k: os.environ[k] for k in ("SystemRoot",) if k in os.environ}
    return {**env, "WSLENV": "", "WSL_UTF8": "1"}


def decode(raw: bytes) -> str:
    if raw[:2] == b"\xff\xfe" or (len(raw) > 1 and raw[1:2] == b"\x00"):
        return raw.decode("utf-16-le", "replace").lstrip("\ufeff")
    return raw.decode("utf-8", "replace")


def unregister(wsl: Wsl, name: str) -> None:
    if not _NAME.fullmatch(name):
        raise ValueError(f"{name!r} is not a distro this module made; it is never unregistered")
    _in_use.discard(name)
    why = _try(wsl, ["--unregister", name])
    if why:
        _try(wsl, ["--terminate", name], RETRY_TIMEOUT)
        why = _try(wsl, ["--unregister", name], RETRY_TIMEOUT)
    if why and name in _listed(wsl, name):
        log.warning("the isolated system %s could not be removed (%s). The next isolated run tries again; to remove it yourself, "
                    "run `wsl --unregister %s`", name, why, name)


def _try(wsl: Wsl, args: list[str], timeout: float = STEP_TIMEOUT) -> str:
    try:
        code, out = wsl(args, None, timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        return str(e)
    return f"exit {code}: {decode(out).strip()[-300:]}" if code else ""


def _listed(wsl: Wsl, unknown: str = "") -> list[str]:
    try:
        code, out = wsl(["--list", "--quiet"], None, STEP_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        if not unknown:
            raise
        code, out = 1, b""
    return decode(out).split() if code == 0 else [unknown]


def setup(rootfs: Path, *, wsl: Wsl | None = None, image: Path | None = None) -> Path:
    if not Path(rootfs).is_file():
        raise IsolationUnavailable(f"no root filesystem at {rootfs}: {SETUP}")
    wsl, image = wsl or _wsl(), image or image_path()
    name, root = _new_name(), Path(tempfile.mkdtemp(prefix=PREFIX))
    part = image.with_name(image.name + ".part")
    try:
        (root / "disk").mkdir()
        _must(wsl(["--import", name, str(root / "disk"), str(rootfs), "--version", "2"], None, IMPORT_TIMEOUT),
              "importing the root filesystem failed")
        _must(wsl(["-d", name, "-u", "root", "--cd", "/", "--exec", "/bin/sh", "-c", _BUILD], None, IMPORT_TIMEOUT),
              "building the base image failed")
        wsl(["--terminate", name], None, STEP_TIMEOUT)
        image.parent.mkdir(parents=True, exist_ok=True)
        _must(wsl(["--export", name, str(part)], None, IMPORT_TIMEOUT), "exporting the base image failed")
        os.replace(part, image)
        return image
    finally:
        drop(part)
        unregister(wsl, name)
        shutil.rmtree(root, ignore_errors=True)


def _wsl() -> Wsl:
    exe = _platform.wsl_exe()
    if exe is None:
        raise IsolationUnavailable("isolation runs in a throwaway WSL2 distro and WSL was not found: on Windows, run "
                                   "`wsl --install --no-distribution` once, then " + SETUP)

    def run(args: list[str], stdin: Path | None, timeout: float | None) -> tuple[int, bytes]:
        with open(stdin or os.devnull, "rb") as f:
            p = subprocess.run([exe, *args], stdin=f, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               timeout=timeout, env=host_env(), **_platform.background_popen_flags())
        return p.returncode, p.stdout
    return run


def _resolve(host: str) -> list[str]:
    try:
        return [a[4][0] for a in socket.getaddrinfo(host, PORT, socket.AF_INET, socket.SOCK_STREAM)]
    except OSError:
        return []


def _new_name() -> str:
    name = f"{PREFIX}{os.getpid()}-{secrets.token_hex(4)}"
    _in_use.add(name)
    return name


def _must(got: tuple[int, bytes], what: str) -> None:
    code, out = got
    if code:
        raise IsolationUnavailable(f"{what} (exit {code}): {decode(out).strip()[-2000:]}; {SETUP}")


def _sweep(wsl: Wsl) -> None:
    for name in _listed(wsl):
        m = _NAME.fullmatch(name)
        if m and (name not in _in_use if int(m[1]) == os.getpid() else not alive(int(m[1]))):
            _try(wsl, ["-d", name, "-u", "root", "--exec", "/bin/sh", "/iso/teardown.sh"], RETRY_TIMEOUT)
            unregister(wsl, name)


def _egress(hosts: list[str], resolve: Callable[[str], list[str]]) -> list[tuple[str, str]]:
    seen: dict[str, str] = {}
    for host in hosts:
        for addr in resolve(host):
            ip = ipaddress.ip_address(addr)
            if ip.version == 4 and ip.is_global:
                seen.setdefault(str(ip), host)
    return list(seen.items())


def _copy_tree(tar: tarfile.TarFile, worktree: Path) -> None:
    def add(path: Path, rel: str) -> None:
        info = tar.gettarinfo(str(path), f"iso/work/{rel}")
        info.uid = info.gid = 0
        info.uname = info.gname = ""
        if info.isfile():
            with open(path, "rb") as f:
                info.mode = 0o755 if f.read(2) == b"#!" else 0o644
                f.seek(0)
                tar.addfile(info, f)
        else:
            info.mode = 0o777 if info.issym() else 0o755
            tar.addfile(info)

    for top, dirs, files in os.walk(worktree):
        here = Path(top)
        for d in list(dirs):
            if d.lower() in _SKIP or (d.lower() == "gh" and here.name.lower() == ".config") or \
                    (_is_link(str(here / d)) and not (here / d).is_symlink()):  # a junction: tar cannot hold one as a link
                dirs.remove(d)
            elif (here / d).is_symlink():
                dirs.remove(d)
                add(here / d, (here / d).relative_to(worktree).as_posix())
        for d in dirs:
            add(here / d, (here / d).relative_to(worktree).as_posix())
        for f in files:
            if f.lower() in _SKIP or looks_secret(f):
                continue
            add(here / f, (here / f).relative_to(worktree).as_posix())


def _text(tar: tarfile.TarFile, name: str, body: str, mode: int = 0o644) -> None:
    data = body.encode()
    info = tarfile.TarInfo(name)
    info.size, info.mode = len(data), mode
    tar.addfile(info, io.BytesIO(data))


def _bundle(path: Path, worktree: Path, argv: list[str], egress: list[tuple[str, str]], mark: str) -> None:
    tag = secrets.token_hex(3)
    a, b = secrets.randbelow(256), secrets.randbelow(64) * 4
    v = {"@UID@": str(60000 + secrets.randbelow(5000)), "@H@": f"bh{tag}", "@C@": f"bc{tag}", "@N@": f"BISO{tag}",
         "@A@": f"10.250.{a}.{b + 1}", "@B@": f"10.250.{a}.{b + 2}", "@CAP@": str(OUTPUT_CAP),
         "@MARK@": mark, "@REFUSED@": str(REFUSED), "@PORT@": str(PORT), "@ARGV@": shlex.join(argv)}
    allow = "".join(f"iptables -A @N@ -p tcp -d {addr} --dport @PORT@ -j ACCEPT || fail \"could not add a rule\"\n"
                    for addr, _ in egress)
    hosts = "127.0.0.1 localhost\n" + "".join(f"{addr} {host}\n" for addr, host in egress)

    def fill(s: str) -> str:
        for k, val in v.items():
            s = s.replace(k, val)
        return s

    with tarfile.open(path, "w", format=tarfile.GNU_FORMAT) as tar:
        _text(tar, "iso/run.sh", fill(_RUN.replace("@ALLOW@", allow)), 0o600)  # the command must not read the mark
        _text(tar, "iso/teardown.sh", fill(_TEARDOWN))
        _text(tar, "iso/hosts", hosts)
        _text(tar, "iso/wall.py", _WALL)
        _copy_tree(tar, worktree)


def _run(worktree: Path, argv: list[str], timeout_s: int, *, wsl: Wsl, image: Path, hosts: list[str],
         resolve: Callable[[str], list[str]]) -> IsolatedResult:
    if not image.is_file():
        raise IsolationUnavailable(f"no base image at {image}: {SETUP}")
    try:
        _sweep(wsl)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise IsolationUnavailable(f"wsl.exe could not list distros: {e}") from e
    root = Path(tempfile.mkdtemp(prefix=PREFIX))
    bundle, mark = root / "bundle.tar", f"bucephalus-isolation-{secrets.token_hex(16)}:"
    try:
        _bundle(bundle, worktree, argv, _egress(hosts, resolve), mark)
    except OSError as e:
        shutil.rmtree(root, ignore_errors=True)
        raise IsolationUnavailable(f"the worktree could not be copied: {e}") from e
    name, finished = _new_name(), False
    try:
        try:
            (root / "disk").mkdir()
            _must(wsl(["--import", name, str(root / "disk"), str(image), "--version", "2"], None, IMPORT_TIMEOUT),
                  "importing the base image failed")
        except (OSError, subprocess.TimeoutExpired) as e:
            raise IsolationUnavailable(f"the isolated run could not start: importing the base image: {e}") from e
        begun = (mark + "started\n").encode()
        try:
            code, out = wsl(["-d", name, "-u", "root", "--cd", "/", "--exec", "/bin/sh", "-c",
                             "mkdir -p /iso && tar -x -o -C / -f - && exec /bin/sh /iso/run.sh"], bundle, timeout_s)
        except subprocess.TimeoutExpired as e:
            if begun not in (e.output or b""):
                raise IsolationUnavailable(f"the isolated run could not start within {timeout_s} s") from e
            return IsolatedResult(exit_code=-1, output=_leftover(wsl, name), timed_out=True)
        except OSError as e:
            raise IsolationUnavailable(f"wsl.exe could not start the run: {e}") from e
        finished = True
        said, started, ran = out.partition(begun)
        if not started:  # only the script itself can say so, before the command may begin
            why = decode(said).rpartition(mark)[2].strip()[-2000:]
            raise IsolationUnavailable(f"the isolated run could not start (exit {code}): {why}")
        return IsolatedResult(exit_code=code, output=ran.decode("utf-8", "replace")[-OUTPUT_CAP:], timed_out=False)
    finally:
        if not finished:
            try:
                wsl(["-d", name, "-u", "root", "--exec", "/bin/sh", "/iso/teardown.sh"], None, STEP_TIMEOUT)
            except (OSError, subprocess.TimeoutExpired):
                pass
        unregister(wsl, name)
        shutil.rmtree(root, ignore_errors=True)


def _leftover(wsl: Wsl, name: str) -> str:
    try:
        code, out = wsl(["-d", name, "-u", "root", "--exec", "tail", "-c", str(OUTPUT_CAP), "/iso/out"], None,
                        STEP_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return decode(out) if code == 0 else ""


_BUILD = r"""set -e
apk add --no-cache python3 py3-pip git iproute2 iptables util-linux setpriv
printf '%s\n' '[automount]' 'enabled=false' 'mountFsTab=false' '[interop]' 'enabled=false' 'appendWindowsPath=false' \
  '[network]' 'generateHosts=false' 'generateResolvConf=false' '[boot]' 'systemd=false' '[gpu]' 'enabled=false' \
  > /etc/wsl.conf
"""

_SHARES = r"$3 ~ /^(9p|v9fs|drvfs|virtiofs)$/ || $2 ~ /^\/mnt\/wsl/ || $2 ~ /^\/tmp\/\.X11-unix/"

_RUN = r"""set -u
refuse() { echo "@MARK@ $*"; exit @REFUSED@; }
for m in $(awk '""" + _SHARES + r""" {print $2}' /proc/mounts | sort -r); do umount -l "$m" 2>/dev/null; done
awk '""" + _SHARES + r""" {f=1} END {exit !f}' /proc/mounts && refuse "a Windows drive or host share (drvfs, 9p, virtiofs, /mnt/wsl) is still mounted"
[ -z "${WSL_INTEROP:-}" ] || refuse "Windows interop is on (WSL_INTEROP is set)"
ls /run/WSL/*_interop >/dev/null 2>&1 && refuse "Windows interop is on (/run/WSL has an interop socket)"
for t in unshare nsenter setpriv ip iptables python3; do command -v $t >/dev/null || refuse "$t is missing from the base image"; done
find / -xdev -type f \( -perm -4000 -o -perm -2000 \) -exec chmod ug-s {} + 2>/dev/null
echo "sandbox:x:@UID@:@UID@::/iso/home:/bin/sh" >> /etc/passwd
echo "sandbox:x:@UID@:" >> /etc/group
mkdir -p /iso/home /iso/work && chown -R @UID@:@UID@ /iso/home /iso/work || refuse "could not hand the tree to the sandbox user"
cp /iso/hosts /etc/hosts && rm -f /etc/resolv.conf && : > /etc/resolv.conf || refuse "could not write /etc/hosts"
cd /iso/work
ulimit -u 2048
ulimit -f 4194304
unshare --net python3 -I /iso/wall.py setpriv --reuid=@UID@ --regid=@UID@ --clear-groups --inh-caps=-all --bounding-set=-all --no-new-privs -- env -i HOME=/iso/home PATH=/usr/local/bin:/usr/bin:/bin LANG=C.UTF-8 @ARGV@ >/iso/out 2>&1 &
P=$!
fail() { kill -9 $P 2>/dev/null; sh /iso/teardown.sh; refuse "$@"; }
i=0
while [ "$(readlink /proc/$P/ns/net)" = "$(readlink /proc/$$/ns/net)" ]; do
  i=$((i+1)); [ $i -lt 200 ] || fail "the run got no network namespace of its own"; sleep 0.05
done
ip link add @H@ type veth peer name @C@ || fail "could not make the run's network link"
[ ! -d /proc/sys/net/ipv6 ] || echo 1 > /proc/sys/net/ipv6/conf/@H@/disable_ipv6 || fail "could not turn off IPv6 on the link"
ip link set @C@ netns $P || fail "could not move the link into the run's namespace"
ip addr add @A@/30 dev @H@ && ip link set @H@ up || fail "could not bring the link up"
nsenter -t $P -n sh -c 'ip link set lo up && ip addr add @B@/30 dev @C@ && ip link set @C@ up && ip route add default via @A@' || fail "could not set up the run's own network"
nsenter -t $P -n sh -c '[ ! -d /proc/sys/net/ipv6 ] || { echo 1 > /proc/sys/net/ipv6/conf/all/disable_ipv6 && echo 1 > /proc/sys/net/ipv6/conf/default/disable_ipv6 && echo 1 > /proc/sys/net/ipv6/conf/@C@/disable_ipv6; }' || fail "could not turn off IPv6 inside the run"
[ "$(cat /proc/sys/net/ipv4/ip_forward)" = 1 ] || { echo 1 > /proc/sys/net/ipv4/ip_forward && touch /iso/forward-was-off; } || fail "could not turn on forwarding"
iptables -N @N@ || fail "could not make the egress chain"
@ALLOW@iptables -A @N@ -j REJECT || fail "could not add a rule"
iptables -I FORWARD 1 -i @H@ -j @N@ || fail "could not add a rule"
iptables -I FORWARD 1 -o @H@ -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT || fail "could not add a rule"
iptables -I INPUT 1 -i @H@ -j REJECT || fail "could not add a rule"
iptables -t nat -A POSTROUTING -s @B@/32 ! -o @H@ -j MASQUERADE || fail "could not add a rule"
iptables -C FORWARD -i @H@ -j @N@ || fail "the egress rule is not in place"
iptables -C INPUT -i @H@ -j REJECT || fail "the egress rule is not in place"
[ ! -d /proc/sys/net/ipv6 ] || [ "$(cat /proc/sys/net/ipv6/conf/@H@/disable_ipv6)" = 1 ] || fail "IPv6 is open on the run's link"
nsenter -t $P -n sh -c '[ ! -d /proc/sys/net/ipv6 ] || { [ "$(cat /proc/sys/net/ipv6/conf/all/disable_ipv6)" = 1 ] && [ "$(cat /proc/sys/net/ipv6/conf/@C@/disable_ipv6)" = 1 ]; }' || fail "IPv6 is open inside the run"
i=0
while [ ! -e /iso/walled ]; do
  [ ! -e /iso/wall-failed ] || fail "the syscall filter could not be applied: $(cat /iso/wall-failed)"
  i=$((i+1)); [ $i -lt 600 ] || fail "the syscall filter did not report"; sleep 0.05
done
echo "@MARK@started"
touch /iso/ready
wait $P
rc=$?
sh /iso/teardown.sh
tail -c @CAP@ /iso/out
exit $rc
"""

_WALL = r"""import ctypes
import os
import struct
import sys
import time

LD, JEQ, JGE, RET = 0x20, 0x15, 0x35, 0x06
ALLOW, KILL, ERRNO = 0x7FFF0000, 0x80000000, 0x00050000
X86_64, X32, NR_SOCKET, NR_IO_URING_SETUP = 0xC000003E, 0x40000000, 41, 425
EPERM, EAFNOSUPPORT = 1, 97


def program():
    return [(LD, 0, 0, 4), (JEQ, 1, 0, X86_64), (RET, 0, 0, KILL),
            (LD, 0, 0, 0), (JGE, 9, 0, X32), (JEQ, 8, 0, NR_IO_URING_SETUP), (JEQ, 1, 0, NR_SOCKET),
            (RET, 0, 0, ALLOW),
            (LD, 0, 0, 16), (JEQ, 3, 0, 1), (JEQ, 2, 0, 2), (JEQ, 1, 0, 10), (RET, 0, 0, ERRNO | EAFNOSUPPORT),
            (RET, 0, 0, ALLOW), (RET, 0, 0, ERRNO | EPERM)]


class Fprog(ctypes.Structure):
    _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.c_void_p)]


def install():
    if os.uname().machine != "x86_64":
        raise OSError(f"the filter is written for x86_64, not {os.uname().machine}")
    prog = program()
    code = ctypes.create_string_buffer(b"".join(struct.pack("HBBI", *f) for f in prog))
    fprog = Fprog(len(prog), ctypes.addressof(code))
    libc = ctypes.CDLL(None, use_errno=True)
    libc.prctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong]
    if libc.prctl(38, 1, None, 0, 0) or libc.prctl(22, 2, ctypes.addressof(fprog), 0, 0):
        raise OSError(ctypes.get_errno(), "prctl refused the seccomp filter")
    import socket
    try:
        socket.socket(40, socket.SOCK_STREAM).close()
    except OSError:
        return
    raise OSError("an AF_VSOCK socket opened under the filter")


def main(argv):
    try:
        install()
    except OSError as e:
        with open("/iso/wall-failed", "w") as f:
            f.write(str(e))
        return 1
    open("/iso/walled", "w").close()
    while not os.path.exists("/iso/ready"):
        time.sleep(0.05)
    os.execvp(argv[0], argv)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
"""

_TEARDOWN = r"""iptables -D FORWARD -i @H@ -j @N@ 2>/dev/null
iptables -D FORWARD -o @H@ -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT 2>/dev/null
iptables -D INPUT -i @H@ -j REJECT 2>/dev/null
iptables -t nat -D POSTROUTING -s @B@/32 ! -o @H@ -j MASQUERADE 2>/dev/null
iptables -F @N@ 2>/dev/null
iptables -X @N@ 2>/dev/null
ip link del @H@ 2>/dev/null
[ -e /iso/forward-was-off ] && echo 0 > /proc/sys/net/ipv4/ip_forward
true
"""
