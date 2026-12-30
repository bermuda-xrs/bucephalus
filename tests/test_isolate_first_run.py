# ruff: noqa: F811
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from agent.execute import isolate
from test_isolate import FakeWsl, go, image, tree  # noqa: F401


DEAD, LIVE = 999_999_1, 999_999_2
TEARDOWN = ["/bin/sh", "/iso/teardown.sh"]


class NeedsFolder(FakeWsl):
    def __call__(self, args, stdin=None, timeout=None):
        if args[0] == "--import" and not Path(args[2]).is_dir():
            self.calls.append(list(args))
            return 1, b"The specified install location is not valid."
        if args[0] == "--export":
            Path(args[2]).write_bytes(b"image")
        return super().__call__(args, stdin, timeout)


class SweepWsl(FakeWsl):
    def __init__(self, leftover, how=None, **k):
        super().__init__(**k)
        self.leftover, self.how, self.teardown_timeout = leftover, how, None

    def __call__(self, args, stdin=None, timeout=None):
        if args == ["-d", self.leftover, "-u", "root", "--exec", *TEARDOWN]:
            self.calls.append(list(args))
            self.teardown_timeout = timeout
            if isinstance(self.how, BaseException):
                raise self.how
            if isinstance(self.how, tuple):
                return self.how
            return 0, b""
        return super().__call__(args, stdin, timeout)


def test_wsl_import_is_given_a_folder_that_already_exists(tree, image, tmp_path):
    wsl = NeedsFolder()
    assert go(tree, image, wsl).exit_code == 0
    assert wsl.imported()

    wsl = NeedsFolder()
    rootfs = tmp_path / "rootfs.tar.gz"
    rootfs.write_bytes(b"x")
    isolate.setup(rootfs, wsl=wsl, image=tmp_path / "base.tar")
    assert wsl.imported()


@pytest.mark.parametrize("how", [None, (1, b"no chain"), subprocess.TimeoutExpired(["wsl"], 5)],
                         ids=["ok", "fails", "hangs"])
def test_a_leftover_distro_is_torn_down_before_it_is_unregistered(tree, image, monkeypatch, how):
    leftover = f"{isolate.PREFIX}{DEAD}-0a1b2c3d"
    live_name = f"{isolate.PREFIX}{LIVE}-0a1b2c3d"
    foreign = ["Debian", "Ubuntu-24.04", "bucephalus", f"{isolate.PREFIX}{DEAD}-notours"]
    names = [*foreign, leftover, live_name]
    monkeypatch.setattr(isolate, "alive", lambda pid: pid == LIVE)
    wsl = SweepWsl(leftover, how, listing="\r\n".join(names).encode("utf-16-le"))
    got = go(tree, image, wsl)
    assert got.exit_code == 0
    [name] = wsl.imported()
    td = ["-d", leftover, "-u", "root", "--exec", *TEARDOWN]
    assert td in wsl.calls
    assert wsl.calls.index(td) < wsl.calls.index(["--unregister", leftover])
    assert wsl.teardown_timeout is not None and wsl.teardown_timeout <= isolate.RETRY_TIMEOUT
    assert leftover in wsl.unregistered() and name in wsl.unregistered()
    touched = {c[1] for c in wsl.calls if c[0] in ("-d", "--unregister", "--terminate", "--import")}
    assert live_name not in touched
    assert not touched.intersection(foreign)


def test_resolv_conf_is_replaced_with_an_empty_regular_file(tree, image):
    wsl = FakeWsl()
    go(tree, image, wsl)
    script = wsl.members()["iso/run.sh"].decode()
    assert "rm -f /etc/resolv.conf && : > /etc/resolv.conf || refuse" in script
    start = script.index("unshare --net")
    for wall in ('refuse "a Windows drive or host share (drvfs, 9p, virtiofs, /mnt/wsl) is still mounted"',
                 'refuse "Windows interop is on (WSL_INTEROP is set)"',
                 'refuse "Windows interop is on (/run/WSL has an interop socket)"',
                 'refuse "$t is missing from the base image"'):
        assert wall in script[:start], wall
