from __future__ import annotations

import hashlib
import re
import time
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

import httpx

from .pinned import NotPublic, Pinned, addresses

MAX_BYTES = 400_000
MAX_REDIRECTS = 5
TIMEOUT_S = 20.0
TOTAL_S = 60.0  # for robots.txt, every redirect and the page together; waiting for our turn is not counted
ALLOWED_SCHEMES = ("http", "https")
TEXTY = (
    "text/", "application/json", "application/xml", "application/xhtml",
    "application/rss", "application/atom",
)
_DROP_TAGS = {"script", "style", "noscript", "template", "svg", "title"}


class FetchError(RuntimeError):
    pass


class Skipped(FetchError):
    pass


class _Text(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in _DROP_TAGS:
            self._skip += 1
        elif tag in ("p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "section"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in _DROP_TAGS and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip and data.strip():
            self.parts.append(data.strip())

    def text(self) -> str:
        out = " ".join(self.parts)
        out = re.sub(r"[ \t]{2,}", " ", out)
        return re.sub(r"\n{3,}", "\n\n", out).strip()


def _is_public(host: str) -> bool:
    try:
        return bool(addresses(host))
    except NotPublic:
        return False
    except (OSError, UnicodeError) as e:
        raise FetchError(f"cannot resolve {host}: {e}") from e


def fetch_with_provenance(url: str, *, max_bytes: int = MAX_BYTES,
                          timeout_s: float = TIMEOUT_S,
                          allow_private: bool = False,
                          polite: bool = True) -> dict:
    parsed = urlparse(url)
    if parsed.scheme not in ALLOWED_SCHEMES:
        raise FetchError(f"scheme {parsed.scheme!r} not allowed; use http or https")
    if not parsed.hostname:
        raise FetchError("no host in URL")
    if not allow_private and not _is_public(parsed.hostname):
        raise FetchError(f"refusing to fetch a private/loopback address: {parsed.hostname}")

    waited, left, started = 0.0, TOTAL_S, time.monotonic()
    if polite:
        from .politeness import CrawlDelayTooLong, RobotsRefused, check_robots, wait_for_turn
        try:
            check_robots(url, timeout_s=min(5.0, TOTAL_S))
            left -= time.monotonic() - started
            waited = wait_for_turn(url)
        except CrawlDelayTooLong as e:
            raise Skipped(str(e)) from e
        except RobotsRefused as e:
            raise FetchError(str(e)) from e

    fetched_at = time.time()
    final_url = url
    site = Pinned(allow_private, limit_s=left)
    slow = f"{parsed.hostname} took longer than {TOTAL_S:g} s to send the page, so it was given up"
    try:
        with httpx.Client(transport=site, follow_redirects=False, timeout=timeout_s,
                          headers={"User-Agent": "bucephalus/0.1 (personal agent)"}) as c:
            for _ in range(MAX_REDIRECTS + 1):
                with c.stream("GET", final_url) as r:
                    if r.is_redirect:
                        # each hop is checked as the first was: a public page may redirect to loopback or the LAN
                        nxt = urlparse(urljoin(final_url, r.headers.get("location", "")))
                        if nxt.scheme not in ALLOWED_SCHEMES or not nxt.hostname:
                            raise FetchError(f"redirect to {nxt.geturl()!r} refused: not http(s)")
                        if not allow_private and not _is_public(nxt.hostname):
                            raise FetchError(f"refusing to follow a redirect to a private/loopback address: "
                                             f"{nxt.hostname}")
                        final_url = nxt.geturl()
                        continue
                    r.raise_for_status()
                    ctype = r.headers.get("content-type", "").lower()
                    if ctype and not any(t in ctype for t in TEXTY):
                        raise FetchError(f"content-type {ctype!r} is not text")
                    chunks, total = [], 0
                    for chunk in r.iter_bytes():
                        total += len(chunk)
                        if total > max_bytes:
                            chunks.append(chunk[: max_bytes - (total - len(chunk))])
                            break
                        chunks.append(chunk)
                    page = b"".join(chunks)
                    raw = page.decode("utf-8", errors="replace")
                    break
            else:
                raise FetchError(f"more than {MAX_REDIRECTS} redirects")
        if site.spent:
            raise FetchError(slow)
    except FetchError:
        raise
    except NotPublic as e:
        raise FetchError(f"refusing to connect: {e}") from e
    except Exception as e:  # noqa: BLE001
        raise FetchError(slow if site.spent else f"fetch failed: {type(e).__name__}: {e}") from e

    text = raw
    if "html" in ctype or raw.lstrip()[:1] == "<":
        p = _Text()
        try:
            p.feed(raw)
            p.close()
            text = p.text()
        except Exception:  # noqa: BLE001
            text = raw
    return {
        "text": text,
        "provenance": {
            "url": url,
            "final_url": final_url,
            "fetched_at": fetched_at,
            "content_sha256": hashlib.sha256(page).hexdigest(),
            "bytes": len(page),
            "content_type": ctype,
            "rate_limit_waited_s": round(waited, 3),
        },
    }
