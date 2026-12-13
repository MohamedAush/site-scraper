"""URL normalisation and the decision to crawl a URL or only check it."""
from __future__ import annotations

import posixpath
import re
from urllib.parse import parse_qsl, quote, urldefrag, urljoin, urlsplit, urlunsplit

TRACKING = re.compile(r"^(utm_.*|fbclid|gclid)$", re.I)
SAFE = "%/:=&?~+!$,;'@()*[]|"
PAGE_EXTENSIONS = {"", ".html", ".htm", ".php", ".asp", ".aspx"}
FILE_EXTENSION = re.compile(r"^\.(?=.*[a-z])[a-z0-9]{2,5}$")


def join(base, href):
    """Absolute URL as written in the page, fragment included. Raises ValueError if malformed."""
    # Browsers drop tabs and newlines inside a URL and spaces around it
    href = re.sub(r"[\t\r\n]", "", href).strip()
    if re.match(r"https?:/*([?#]|$)", href, re.I):
        raise ValueError("no valid host")  # urljoin would quietly return the base URL
    url = urljoin(base, href)
    parts = urlsplit(url)
    if parts.scheme in ("http", "https"):
        if not parts.hostname or re.search(r"[\s<>\"]", parts.hostname):
            raise ValueError("no valid host")
        parts.port  # raises ValueError when out of range
    return url


def normalise(url, cfg):
    """One spelling per address, so each target is requested once."""
    parts = urlsplit(urldefrag(url)[0])
    scheme, host = parts.scheme.lower(), (parts.hostname or "").lower()
    if scheme not in ("http", "https"):
        return url
    port = parts.port
    site = host in cfg.site_hosts and port in (None, 80, 443)
    if site:
        scheme, host, port = "https", cfg.host, None
    if ":" in host:
        host = f"[{host}]"
    if port and port != {"http": 80, "https": 443}[scheme]:
        host = f"{host}:{port}"
    path = quote(parts.path, safe=SAFE) or "/"
    if site and path != "/":
        # Only on gov.mv: other servers may treat /x and /x/ differently
        path = path.rstrip("/") or "/"
    query = parts.query
    if any(TRACKING.match(k) for k, _ in parse_qsl(query, keep_blank_values=True)):
        query = "&".join(p for p in query.split("&") if not TRACKING.match(p.split("=")[0]))
    return urlunsplit((scheme, host, path, quote(query, safe=SAFE), ""))


def extension(url):
    """File extension, or '' when the last dot is just part of a name such as /v1.2"""
    ext = posixpath.splitext(urlsplit(url).path)[1].lower()
    return ext if FILE_EXTENSION.match(ext) else ""


def is_file(url):
    return bool(urlsplit(url).path.strip("/")) and extension(url) not in PAGE_EXTENSIONS


def crawlable(url, cfg):
    if not cfg.is_site(url) or urlsplit(url).port or not cfg.may_request(url) or is_file(url):
        return False
    _, path = cfg.split_language(urlsplit(url).path)
    return not any((path.rstrip("/") + "/").startswith(p) for p in cfg.site["no_crawl_prefixes"])
