from __future__ import annotations

import ipaddress
import socket
import ssl
import threading
import time
import urllib.request

import httpx

MAX_ADDRESSES = 4
NAT64 = ipaddress.ip_network("64:ff9b::/96")


class NotPublic(RuntimeError):
    ...


def is_public(ip) -> bool:
    if ip.version == 6 and (ip.sixtofour or ip.teredo):
        return False  # an IPv4 address inside; Python versions do not agree on these ranges
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    elif ip.version == 6 and ip in NAT64:
        ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    # is_global alone says yes to multicast, to the old site-local range and to some reserved ranges
    return ip.is_global and not (ip.is_multicast or ip.is_reserved or getattr(ip, "is_site_local", False))


def addresses(host: str, allow_private: bool = False) -> list[str]:
    found = list(dict.fromkeys(i[4][0] for i in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)))
    if not allow_private and not all(is_public(ipaddress.ip_address(a)) for a in found):
        raise NotPublic(f"{host} is a private/loopback address")
    return found[:MAX_ADDRESSES]


def _proxy(scheme: str, host: str) -> str | None:
    found = urllib.request.getproxies()
    proxy = found.get(scheme) or found.get("all")
    if not proxy or urllib.request.proxy_bypass(host):
        return None
    return proxy if "://" in proxy else f"http://{proxy}"


def _tls(host: str) -> ssl.SSLContext:
    ctx = httpx.create_ssl_context()

    # the connection goes to an address, so the name to check the certificate against is given here
    def wrap_socket(sock, server_hostname=None, **kw):
        return ssl.SSLContext.wrap_socket(ctx, sock, server_hostname=host, **kw)

    ctx.wrap_socket = wrap_socket
    return ctx


class Pinned(httpx.BaseTransport):
    def __init__(self, allow_private: bool = False, limit_s: float = 60.0):
        self.allow_private = allow_private
        self._open: list[httpx.HTTPTransport] = []
        self._until = time.monotonic() + limit_s
        self._sock: socket.socket | None = None
        self._timer: threading.Timer | None = None

    @property
    def spent(self) -> bool:
        return self._until - time.monotonic() < 0.05

    # a timeout of httpx starts again at every byte that arrives, so at the limit the connection itself is ended
    def _cut(self) -> None:
        if self._sock is not None:
            try:
                socket.socket.shutdown(self._sock, socket.SHUT_RDWR)
            except OSError:
                pass

    def _opened(self, name: str, info: dict) -> None:
        if name.endswith((".connect_tcp.complete", ".start_tls.complete")):
            self._sock = info["return_value"].get_extra_info("socket")
            if self.spent:
                self._cut()

    def _extensions(self, request: httpx.Request) -> dict:
        left = self._until - time.monotonic()
        if self.spent:
            raise httpx.ReadTimeout("the time for this site is used up")
        if self._timer is None:
            self._timer = threading.Timer(left, self._cut)
            self._timer.daemon = True
            self._timer.start()
        timeout = {k: left if v is None else min(v, left) for k, v in request.extensions.get("timeout", {}).items()}
        return {**request.extensions, "timeout": timeout, "trace": self._opened}

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.raw_host.decode("ascii")
        found = addresses(host, self.allow_private)
        tls, proxy = _tls(host), _proxy(request.url.scheme, host)
        for n, ip in enumerate(found, 1):
            inner = httpx.HTTPTransport(verify=tls, proxy=proxy)
            self._open.append(inner)
            try:
                return inner.handle_request(httpx.Request(request.method, request.url.copy_with(host=ip),
                                                          headers=request.headers, extensions=self._extensions(request)))
            except (httpx.ConnectError, httpx.ConnectTimeout):
                if n == len(found):
                    raise
        raise httpx.ConnectError(f"no address for {host}")

    def close(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
        for inner in self._open:
            inner.close()
