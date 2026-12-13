"""Reads titles, element IDs, links and assets from HTML."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import List, Optional

from selectolax.lexbor import LexborHTMLParser

# tag -> attributes that point to another file
ASSETS = {"img": ["src"], "iframe": ["src"], "source": ["src", "srcset"], "video": ["src", "poster"],
          "audio": ["src"], "embed": ["src"], "object": ["data"]}


@dataclass
class Link:
    tag: str
    href: str
    text: str = ""
    aria_label: str = ""
    rel: str = ""
    target: str = ""
    hreflang: str = ""


@dataclass
class Page:
    title: str = ""
    h1: str = ""
    lang: str = ""
    base: Optional[str] = None
    ids: List[str] = field(default_factory=list)
    links: List[Link] = field(default_factory=list)
    next_not_found: bool = False


def _squash(text):
    return re.sub(r"\s+", " ", text or "").strip()


def parse(html):
    tree = LexborHTMLParser(html)
    page = Page()
    # The first <title> in the document head; inline SVGs also contain <title>
    title = tree.css_first("head > title") or tree.css_first("body > title")
    page.title = _squash(title.text()) if title else ""
    h1 = tree.css_first("h1")
    page.h1 = _squash(h1.text()) if h1 else ""
    root = tree.css_first("html")
    page.lang = (root.attributes.get("lang") or "") if root else ""
    base = tree.css_first("base[href]")
    page.base = base.attributes.get("href") if base else None
    # Next.js leaves this marker when notFound() runs after a 200 status was already sent
    page.next_not_found = bool(re.search(r'<template[^>]+data-dgst="NEXT_(HTTP_ERROR_FALLBACK;404|NOT_FOUND)"', html))

    ids = {n.attributes.get("id") for n in tree.css("[id]")} | {n.attributes.get("name") for n in tree.css("a[name]")}
    page.ids = sorted(i for i in ids if i)

    by_id = {}
    for node in tree.css("a[href]"):
        a = node.attributes
        label = a.get("aria-label") or ""
        for ref in (a.get("aria-labelledby") or "").split():
            if not by_id:
                by_id = {n.attributes["id"]: n for n in tree.css("[id]") if n.attributes.get("id")}
            if ref in by_id:
                label += " " + by_id[ref].text()
        text = node.text(separator=" ") + " " + " ".join(i.attributes.get("alt") or "" for i in node.css("img[alt]"))
        page.links.append(Link("a", a.get("href") or "", _squash(text), _squash(label or a.get("title")),
                               a.get("rel") or "", a.get("target") or "", a.get("hreflang") or ""))

    for tag, attributes in ASSETS.items():
        for node in tree.css(tag):
            a = node.attributes
            for name in attributes:
                if name not in a:
                    continue
                value = (a[name] or "").strip()
                if name == "srcset":
                    value = value.split(" ")[0].rstrip(",")
                if not value or value.startswith(("data:", "blob:", "about:")):
                    continue
                page.links.append(Link(tag, value, _squash(a.get("alt") or a.get("title"))))
    return page
