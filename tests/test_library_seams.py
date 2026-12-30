from __future__ import annotations

import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from agent.net.pinned import Pinned


class _Ok(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *a):
        pass


@pytest.fixture
def site():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Ok)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield srv
    stopper = threading.Thread(target=srv.shutdown, daemon=True)
    stopper.start()
    stopper.join(10)
    srv.server_close()
    thread.join(2)
    assert not thread.is_alive()


def test_httpcore_still_hands_over_the_socket_on_connect_complete(site, monkeypatch):
    names, socks = [], []
    orig = Pinned._opened

    def opened(self, name, info):
        names.append(name)
        if name.endswith((".connect_tcp.complete", ".start_tls.complete")):
            socks.append(info["return_value"].get_extra_info("socket"))
        orig(self, name, info)

    monkeypatch.setattr(Pinned, "_opened", opened)
    transport = Pinned(allow_private=True, limit_s=20.0)
    try:
        with httpx.Client(transport=transport, timeout=10.0) as c:
            r = c.get(f"http://127.0.0.1:{site.server_address[1]}/")
        assert r.status_code == 200 and r.content == b"ok"
        assert any(n.endswith(".connect_tcp.complete") for n in names), names
        assert any(s is not None and hasattr(s, "shutdown") for s in socks), socks
    finally:
        transport.close()


@pytest.mark.skipif(sys.platform != "win32", reason="winforms")
def test_webview_still_exposes_the_private_profile_path():
    webview = pytest.importorskip("webview")
    box, err = [], []

    def load():
        try:
            import webview.platforms.winforms as winforms
            box.append(winforms)
        except Exception as e:  # noqa: BLE001
            err.append(e)

    thread = threading.Thread(target=load, daemon=True)
    thread.start()
    thread.join(30)
    assert not thread.is_alive(), "importing winforms hung"
    assert not err, err[0]
    assert box, "winforms did not import"
    assert getattr(webview, "_state", {}).get("private_mode") in (True, False)
    assert getattr(box[0], "cache_dir", None)
