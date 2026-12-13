"""HTTP with rate limits, one retry, and redirects followed by hand."""
from __future__ import annotations

import asyncio
import email.utils
import http.cookiejar
import time
from dataclasses import dataclass, field
from typing import List, Optional
from urllib.parse import urljoin, urlsplit

import httpx

from .frontier import normalise

REDIRECTS = {301, 302, 303, 307, 308}
RETRY = {429, 500, 502, 503, 504}
MAX_BODY = 8 * 1024 * 1024
TWO_PART_SUFFIXES = {"co", "com", "gov", "org", "net", "edu", "ac", "or", "go", "info"}


class LoginRequired(Exception):
    pass


class SiteBlocked(Exception):
    pass


@dataclass
class Result:
    url: str
    status: Optional[int] = None
    final_url: str = ""
    chain: List[str] = field(default_factory=list)  # every URL after the first
    error: Optional[str] = None  # "unreachable: ...", "loop: ..." or "skipped: ..."
    ms: int = 0
    content_type: str = ""
    body: Optional[str] = None

    @property
    def is_html(self):
        return self.content_type in ("text/html", "application/xhtml+xml")


def domain_of(host):
    """example.com for www.example.com. Good enough without the full public suffix list."""
    parts = host.split(".")
    if host.replace(".", "").isdigit() or ":" in host:
        return host
    size = 3 if len(parts) > 2 and len(parts[-1]) == 2 and parts[-2] in TWO_PART_SUFFIXES else 2
    return ".".join(parts[-size:])


class Gate:
    """Limits how many requests run at once and how quickly they start."""

    def __init__(self, concurrency, delay):
        self.slots = asyncio.Semaphore(concurrency)
        self.delay = delay
        self.next = 0.0

    async def __aenter__(self):
        await self.slots.acquire()
        try:
            while True:
                current = time.monotonic()
                if current >= self.next:
                    self.next = current + self.delay
                    return
                await asyncio.sleep(self.next - current)
        except BaseException:
            self.slots.release()
            raise

    async def __aexit__(self, *_):
        self.slots.release()

    def hold(self, seconds):
        self.next = max(self.next, time.monotonic() + seconds)


def _retry_after(response):
    value = response.headers.get("retry-after", "")
    if value.isdigit():
        return int(value)
    try:
        return max(0, email.utils.parsedate_to_datetime(value).timestamp() - time.time())
    except (TypeError, ValueError):
        return 0


def _describe(error):
    text = str(error)
    low = text.lower()
    if isinstance(error, (httpx.TimeoutException, asyncio.TimeoutError)):
        return "timeout"
    if "certificate" in low or "ssl" in low or "tls" in low:
        return f"SSL error ({text[:120]})"
    if "nodename" in low or "name or service" in low or "getaddrinfo" in low or "name resolution" in low:
        return "DNS failure"
    if "refused" in low:
        return "connection refused"
    return f"{type(error).__name__}: {text[:120]}".rstrip(": ")


class Fetcher:
    """Must be created inside the running event loop."""

    def __init__(self, cfg, transport=None):
        self.cfg = cfg
        self.site_gate = Gate(cfg.http["concurrency"], cfg.http["delay"])
        self.gates = {}
        jar = http.cookiejar.CookieJar(http.cookiejar.DefaultCookiePolicy(allowed_domains=[]))
        self.client = httpx.AsyncClient(
            transport=transport, timeout=cfg.http["timeout"], follow_redirects=False,
            cookies=jar,  # rejects everything: each redirect chain below keeps its own cookies
            limits=httpx.Limits(max_connections=100, max_keepalive_connections=20),
            headers={"User-Agent": cfg.user_agent,
                     "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8"})

    async def close(self):
        await self.client.aclose()

    def gate(self, url):
        if self.cfg.is_site(url):
            return self.site_gate
        domain = domain_of(urlsplit(url).hostname or "")
        if domain not in self.gates:
            self.gates[domain] = Gate(1, self.cfg.http["external_delay"])
        return self.gates[domain]

    async def _send(self, method, url, cookies):
        """One request. Returns (response, body); the body is read for HTML only."""
        request = self.client.build_request(method, url)
        cookies.set_cookie_header(request)

        async def go():
            response = await self.client.send(request, stream=True)
            try:
                cookies.extract_cookies(response)
                body = None
                kind = response.headers.get("content-type", "").split(";")[0].strip().lower()
                if method == "GET" and kind in ("text/html", "application/xhtml+xml"):
                    data = bytearray()
                    async for part in response.aiter_bytes():
                        data += part
                        if len(data) > MAX_BODY:
                            break
                    try:
                        body = bytes(data).decode(response.charset_encoding or "utf-8", "replace")
                    except LookupError:
                        body = bytes(data).decode("utf-8", "replace")
                return response, body
            finally:
                await response.aclose()

        async with self.gate(url):
            return await asyncio.wait_for(go(), self.cfg.http["timeout"])

    async def _hop(self, method, url, cookies):
        """HEAD falls back to GET; temporary failures get one retry. Returns (response, body, error)."""
        retried = False
        while True:
            try:
                response, body = await self._send(method, url, cookies)
            except (httpx.HTTPError, httpx.InvalidURL, asyncio.TimeoutError, UnicodeError, ValueError) as e:
                if retried or isinstance(e, (httpx.InvalidURL, UnicodeError, ValueError)):
                    return None, None, _describe(e)
                retried, method = True, "GET"
                await asyncio.sleep(self.cfg.http["backoff"])
                continue
            status = response.status_code
            if status in RETRY and not retried:
                wait = _retry_after(response)
                if wait <= self.cfg.http["max_retry_after"]:
                    retried, method = True, "GET"
                    if wait:
                        self.gate(url).hold(wait)
                    else:
                        await asyncio.sleep(self.cfg.http["backoff"])
                    continue
            elif status >= 400 and method == "HEAD" and status not in RETRY:
                method = "GET"
                continue
            if self.cfg.is_site(url):
                if response.headers.get("cf-mitigated") == "challenge":
                    raise SiteBlocked("Cloudflare is challenging the crawler. Ask TradeNet for an exception.")
                if status == 429:
                    raise SiteBlocked("gov.mv is rate limiting the crawler (429). Wait a while, or raise http.delay.")
            return response, body, None

    @staticmethod
    def _is_login(location):
        parts = urlsplit(location)
        return (parts.hostname or "").endswith(".cloudflareaccess.com") or parts.path.startswith("/cdn-cgi/access/login")

    async def check_access(self):
        """Raises unless the site's front page is public and answers."""
        url = self.cfg.origin + self.cfg.site["seeds"][0]
        response, _, error = await self._hop("GET", url, httpx.Cookies())
        if error:
            raise SiteBlocked(f"Cannot reach {url}: {error}")
        if self._is_login(response.headers.get("location", "")):
            raise LoginRequired()
        if response.status_code >= 400:
            raise SiteBlocked(f"{url} answered {response.status_code}.")

    async def follow(self, url, method="HEAD"):
        started = time.monotonic()
        result = Result(url=url, final_url=url)
        cookies = httpx.Cookies()
        current = url
        while True:
            if not self.cfg.may_request(current):
                result.error = "skipped: not requested"
                break
            response, body, error = await self._hop(method, current, cookies)
            if error:
                result.status, result.error = None, f"unreachable: {error}"
                break
            result.status = response.status_code
            result.content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
            result.body = body
            location = response.headers.get("location")
            if response.status_code not in REDIRECTS or not location:
                break
            try:
                following = urljoin(current, location).split("#")[0]
                urlsplit(following).port
            except ValueError:
                result.status, result.error = None, "unreachable: invalid redirect address"
                break
            if self.cfg.is_site(current) and self._is_login(following):
                # The whole site behind a login, or just this one page?
                await self.check_access()
                result.status, result.body = 403, None
                break
            seen = [url, *result.chain].count(following)
            result.chain.append(following)
            result.final_url = current = following
            # A site may redirect to the same URL once to set a cookie; more than that is a loop
            if seen >= 2 or len(result.chain) > self.cfg.http["max_redirects"]:
                result.error = "loop: " + ("redirects to itself" if seen else "too many redirects")
                break
        if self.cfg.is_site(result.final_url):
            result.final_url = normalise(result.final_url, self.cfg)
        result.ms = int((time.monotonic() - started) * 1000)
        return result
