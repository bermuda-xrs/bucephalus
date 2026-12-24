from __future__ import annotations

import gzip
import hashlib
import ipaddress
import socket
import ssl
import threading
import time
import urllib.robotparser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from agent.net import fetch as F, politeness as pol

PUBLIC, SECOND = "93.184.216.34", "93.184.216.35"


@pytest.fixture(autouse=True)
def no_proxy(monkeypatch):
    for k in ("http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(k, raising=False)
        monkeypatch.delenv(k.upper(), raising=False)
    monkeypatch.setattr("urllib.request.getproxies", lambda: {})
    pol.reset()
    yield
    pol.reset()


@pytest.fixture
def site():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers.get("Host")))
            body, headers = pages.get(self.path, (b"the secret page", {}))
            self.send_response(302 if "Location" in headers else 200)
            for k, v in {"Content-Type": "text/plain", "Content-Length": str(len(body)), **headers}.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def do_CONNECT(self):
            seen.append((self.path, None))
            self.send_error(502)

        def log_message(self, *a):
            pass

    seen, pages = [], {}
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.seen, srv.pages, srv.port = seen, pages, srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def names(monkeypatch):
    real, answers = socket.getaddrinfo, {}

    def lookup(host, port, *a, **k):
        host = host.decode() if isinstance(host, bytes) else host
        if host not in answers:
            ipaddress.ip_address(host.split("%")[0])
            return real(host, port, *a, **k)
        ips = answers[host].pop(0) if len(answers[host]) > 1 else answers[host][0]
        return [(socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "",
                 (ip, port or 0, 0, 0) if ":" in ip else (ip, port or 0)) for ip in ips]

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    return answers


def here_is_public(monkeypatch):
    from agent.net import pinned

    real = pinned.is_public
    monkeypatch.setattr(pinned, "is_public", lambda ip: str(ip) == "127.0.0.1" or real(ip))


def test_a_name_that_turns_local_after_the_check_is_not_connected_to(site, names):
    names["shop.example"] = [[PUBLIC], ["127.0.0.1"]]
    with pytest.raises(F.FetchError, match="private/loopback"):
        F.fetch_with_provenance(f"http://shop.example:{site.port}/", polite=False)
    assert site.seen == []


def test_robots_txt_is_not_read_from_a_name_that_turned_local(site, names):
    names["shop.example"] = [["127.0.0.1"]]
    pol.check_robots(f"http://shop.example:{site.port}/page")
    assert site.seen == []


def test_a_redirect_to_a_name_that_turns_local_is_not_followed(site, names, monkeypatch):
    here_is_public(monkeypatch)
    names["ok.example"] = [["127.0.0.1"]]
    names["turn.example"] = [[PUBLIC], ["::ffff:10.0.0.1"]]
    site.pages["/go"] = (b"", {"Location": f"http://turn.example:{site.port}/secret"})
    with pytest.raises(F.FetchError, match="private/loopback"):
        F.fetch_with_provenance(f"http://ok.example:{site.port}/go", polite=False)
    assert [p for p, _ in site.seen] == ["/go"]


def test_a_checked_page_is_read_and_the_site_sees_its_own_name(site, names, monkeypatch):
    here_is_public(monkeypatch)
    names["ok.example"] = [["127.0.0.1"]]
    got = F.fetch_with_provenance(f"http://ok.example:{site.port}/", polite=False)
    assert got["text"] == "the secret page" and site.seen == [("/", f"ok.example:{site.port}")]


def test_the_next_address_of_a_name_is_used_when_the_first_does_not_answer(site, names, monkeypatch):
    here_is_public(monkeypatch)
    names["ok.example"] = [["::1", "127.0.0.1"]]
    from agent.net import pinned

    monkeypatch.setattr(pinned, "is_public", lambda ip: True)
    assert F.fetch_with_provenance(f"http://ok.example:{site.port}/", polite=False)["text"] == "the secret page"


def test_a_proxy_setting_does_not_go_around_the_check(site, names, monkeypatch):
    monkeypatch.setattr("urllib.request.getproxies", lambda: {
        "http": f"http://127.0.0.1:{site.port}", "https": f"http://127.0.0.1:{site.port}"})
    names["shop.example"] = [[PUBLIC], ["10.0.0.7"]]
    with pytest.raises(F.FetchError, match="private/loopback"):
        F.fetch_with_provenance("http://shop.example/", polite=False)
    assert site.seen == []
    names["shop.example"] = [[PUBLIC]]
    with pytest.raises(F.FetchError):
        F.fetch_with_provenance("https://shop.example/", polite=False)
    assert site.seen == [(f"{PUBLIC}:443", None)], "the proxy is given the address that was checked"


@pytest.mark.parametrize("proxied", [False, True])
def test_tls_still_checks_the_name_of_the_site(site, names, monkeypatch, proxied):
    here_is_public(monkeypatch)
    names["ok.example"] = [["127.0.0.1"]]
    asked = []

    def wrap(self, sock, server_hostname=None, **kw):
        asked.append((server_hostname, self.check_hostname, self.verify_mode))
        raise ssl.SSLError("stop here")

    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", wrap)
    if proxied:
        monkeypatch.setattr("urllib.request.getproxies", lambda: {"https": f"http://127.0.0.1:{site.port}"})
        monkeypatch.setattr(site.RequestHandlerClass, "do_CONNECT", lambda self: self.send_response(200) or self.end_headers())
    with pytest.raises(F.FetchError):
        F.fetch_with_provenance(f"https://ok.example:{site.port}/", polite=False)
    assert asked == [("ok.example", True, ssl.CERT_REQUIRED)]


@pytest.mark.parametrize("ip", [
    "100.64.1.1", "100.127.255.254", "10.0.0.1", "169.254.1.1", "127.0.0.1", "0.0.0.0", "224.0.0.1", "240.0.0.1",
    "::1", "fc00::1", "fe80::1%3", "fec0::1", "ff02::1", "::ffff:127.0.0.1", "::ffff:100.64.1.1", "::127.0.0.1",
    "64:ff9b::7f00:1", "64:ff9b::6440:101", "64:ff9b:1::1", "2002:7f00:1::", "2002:5db8:d822::1",
    "2001:0:4136:e378:8000:63bf:3fff:fdd2"])
def test_an_address_that_is_not_on_the_public_internet_is_refused(names, ip):
    names["shop.example"] = [[PUBLIC, ip]]
    with pytest.raises(F.FetchError, match="private/loopback"):
        F.fetch_with_provenance("http://shop.example/", polite=False)


@pytest.mark.parametrize("ip", [PUBLIC, "2606:4700::1", "::ffff:93.184.216.34", "64:ff9b::5db8:d822"])
def test_a_public_address_is_accepted(names, ip):
    names["shop.example"] = [[ip]]
    assert F._is_public("shop.example")


def _robots(monkeypatch, *lines):
    rp = urllib.robotparser.RobotFileParser()
    rp.parse(["User-agent: *", *lines])
    monkeypatch.setattr(pol, "_robots_for", lambda url, timeout_s=5.0: rp)


@pytest.mark.parametrize("asked", ["2592000", "9" * 400])
def test_a_wait_of_a_month_is_not_obeyed_and_the_page_is_skipped(ctx, task, site, names, monkeypatch, asked):
    from agent import retries
    from agent.execute.tools.web import tool_web_fetch

    slept = []
    monkeypatch.setattr(pol.time, "sleep", slept.append)
    _robots(monkeypatch, f"Crawl-delay: {asked}")
    here_is_public(monkeypatch)
    names["slow.example"] = [["127.0.0.1"]]
    url = f"http://slow.example:{site.port}/"
    assert tool_web_fetch(ctx, task, url)["ok"], "the first page needs no wait"
    out = tool_web_fetch(ctx, task, url)
    assert not out["ok"] and slept == [] and len(site.seen) == 1
    assert asked[:7] in out["error"] and "60 s" in out["error"] and "skipped" in out["error"]
    assert not tool_web_fetch(ctx, task, url)["ok"]
    said = [r["text"] for r in retries.recent(ctx, 0)]
    assert len(said) == 1 and "slow.example" in said[0] and "skipped" in said[0]


def test_a_queue_of_pages_never_waits_longer_than_the_limit(monkeypatch):
    slept = []
    monkeypatch.setattr(pol.time, "monotonic", lambda: 1000.0)
    monkeypatch.setattr(pol.time, "sleep", slept.append)
    _robots(monkeypatch, "Crawl-delay: 25")
    for _ in range(3):
        pol.wait_for_turn("https://slow.example/")
    with pytest.raises(pol.RobotsRefused):
        pol.wait_for_turn("https://slow.example/")
    assert slept == [25.0, 50.0]


@pytest.mark.parametrize("page", [
    "<html><head><title>T</title><meta charset=utf-8><body><p>Hello there</body></html>",
    "<!doctype html><head><title>T</title><p>Hello there",
    "<title>T</title><script>var x = 1</script><p>Hello there"])
def test_a_page_without_closing_tags_is_read(site, names, monkeypatch, page):
    here_is_public(monkeypatch)
    names["ok.example"] = [["127.0.0.1"]]
    site.pages["/"] = (page.encode(), {"Content-Type": "text/html"})
    assert F.fetch_with_provenance(f"http://ok.example:{site.port}/", polite=False)["text"] == "Hello there"


def test_the_hash_is_of_the_page_as_it_arrived(site, names, monkeypatch):
    here_is_public(monkeypatch)
    names["ok.example"] = [["127.0.0.1"]]
    raw = "<p>caf\u00e9</p>".encode("latin-1")
    site.pages["/"] = (gzip.compress(raw), {"Content-Type": "text/html; charset=latin-1", "Content-Encoding": "gzip"})
    got = F.fetch_with_provenance(f"http://ok.example:{site.port}/", polite=False)["provenance"]
    assert (got["content_sha256"], got["bytes"]) == (hashlib.sha256(raw).hexdigest(), len(raw))


def test_a_page_that_is_cut_is_hashed_up_to_the_cut(site, names, monkeypatch):
    here_is_public(monkeypatch)
    names["ok.example"] = [["127.0.0.1"]]
    site.pages["/"] = (b"a" * 50_000, {})
    got = F.fetch_with_provenance(f"http://ok.example:{site.port}/", polite=False, max_bytes=40_001)["provenance"]
    assert (got["content_sha256"], got["bytes"]) == (hashlib.sha256(b"a" * 40_001).hexdigest(), 40_001)


@pytest.fixture
def drip(monkeypatch):
    def feed(conn):
        try:
            path = conn.recv(65536).split()[1].decode()
            srv.paths.append(path)
            head, body = srv.pages.get(path, ("", ""))
            conn.sendall(head.encode())
            for c in body:
                time.sleep(0.1)
                conn.sendall(c.encode())
        except (OSError, IndexError):
            pass
        finally:
            conn.close()

    def serve():
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            threading.Thread(target=feed, args=(conn,), daemon=True).start()

    class Server(socket.socket):
        pass

    srv = Server()
    srv.bind(("127.0.0.1", 0))
    srv.listen(20)
    srv.pages, srv.paths, srv.port = {}, [], srv.getsockname()[1]
    threading.Thread(target=serve, daemon=True).start()
    here_is_public(monkeypatch)
    monkeypatch.setattr(F, "TOTAL_S", 0.7, raising=False)
    yield srv
    srv.close()


HEAD = "HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n"
SLOW = {
    "body": {"/": (HEAD + "\r\n", "x" * 40)},
    "body of a known length": {"/": (HEAD + "Content-Length: 40\r\n\r\n", "x" * 40)},
    "headers": {"/": ("HTTP/1.1 200 OK\r\n", "X-A: " + "b" * 35 + "\r\n\r\n")},
    "redirects": {**{p: ("HTTP/1.1 302 Found\r\nContent-Length: 0\r\n", f"Location: {n}\r\n\r\n")
                     for p, n in (("/", "/a"), ("/a", "/b"), ("/b", "/c"))}, "/c": (HEAD + "Content-Length: 1\r\n\r\n", "x")}}


@pytest.mark.parametrize("pages", SLOW.values(), ids=SLOW)
def test_a_site_that_sends_its_answer_drop_by_drop_does_not_hold_the_task(ctx, task, drip, names, pages):
    from agent.execute.tools.web import tool_web_fetch

    names["slow.example"] = [["127.0.0.1"]]
    drip.pages.update(pages, **{"/robots.txt": ("HTTP/1.1 404 No\r\nContent-Length: 0\r\n\r\n", "")})
    t0 = time.monotonic()
    out = tool_web_fetch(ctx, task, f"http://slow.example:{drip.port}/")
    assert not out["ok"] and "longer than 0.7 s" in out["error"], out
    assert time.monotonic() - t0 < 3


def test_the_limit_covers_robots_txt_too(drip, names):
    names["slow.example"] = [["127.0.0.1"]]
    drip.pages.update({"/robots.txt": (HEAD + "\r\n", "#" * 40), "/": (HEAD + "Content-Length: 2\r\n\r\n", "ok")})
    t0 = time.monotonic()
    with pytest.raises(F.FetchError, match="longer than 0.7 s"):
        F.fetch_with_provenance(f"http://slow.example:{drip.port}/")
    assert time.monotonic() - t0 < 3 and drip.paths == ["/robots.txt"]


def test_waiting_for_our_turn_does_not_use_up_the_time_of_the_page(site, names, monkeypatch):
    here_is_public(monkeypatch)
    names["ok.example"] = [["127.0.0.1"]]
    monkeypatch.setattr(F, "TOTAL_S", 1.0, raising=False)
    monkeypatch.setattr(pol, "wait_for_turn", lambda url, **k: time.sleep(1.2) or 1.2)
    assert F.fetch_with_provenance(f"http://ok.example:{site.port}/")["text"] == "the secret page"


def _search_site(monkeypatch, site):
    from agent.net import pinned, search

    monkeypatch.setattr(pinned, "is_public", lambda ip: not site.seen)
    monkeypatch.setattr(search, "wait_for_turn", lambda url: 0.0)
    monkeypatch.setattr(search, "ENDPOINT", f"http://search.example:{site.port}/html/")
    return search


def test_a_search_is_not_redirected_to_a_private_address(site, names, monkeypatch):
    search = _search_site(monkeypatch, site)
    names["search.example"] = [["127.0.0.1"]]
    site.pages["/html/?q=x"] = (b"", {"Location": f"http://search.example:{site.port}/inside"})
    with pytest.raises(search.SearchError, match="private/loopback"):
        search.search("x")
    assert [p for p, _ in site.seen] == ["/html/?q=x"]


def test_a_search_follows_a_redirect_to_a_public_address(site, names, monkeypatch):
    search = _search_site(monkeypatch, site)
    here_is_public(monkeypatch)
    names["search.example"] = [["127.0.0.1"]]
    site.pages["/html/?q=x"] = (b"", {"Location": "/moved"})
    site.pages["/moved"] = (b'<a class="result__a" href="https://a.example/">A</a>', {"Content-Type": "text/html"})
    assert search.search("x") == [{"title": "A", "url": "https://a.example/", "snippet": ""}]


def test_a_slow_search_site_does_not_hold_the_task(drip, names, monkeypatch):
    from agent.net import search

    monkeypatch.setattr(search, "wait_for_turn", lambda url: 0.0)
    monkeypatch.setattr(search, "ENDPOINT", f"http://search.example:{drip.port}/html/")
    names["search.example"] = [["127.0.0.1"]]
    drip.pages["/html/?q=x"] = (HEAD + "\r\n", '<a class="result__a" href="https://a.example/">A</a>')
    t0 = time.monotonic()
    with pytest.raises(search.SearchError, match="longer than 0.7 s"):
        search.search("x")
    assert time.monotonic() - t0 < 3
