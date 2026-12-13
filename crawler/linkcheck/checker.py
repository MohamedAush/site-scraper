"""Checks each unique link target once and spots "not found" pages that answer 200."""
from __future__ import annotations

import asyncio
import json
import secrets
from urllib.parse import urlsplit

from . import extract
from .db import insert
from .fetch import Result, domain_of

GIVE_UP_AFTER = 3  # failures in a row before the rest of an external domain is not tried


class NotFoundDetector:
    def __init__(self, cfg):
        self.cfg = cfg
        self.templates = set()  # (title, h1) of gov.mv's own "not found" pages

    async def learn(self, fetcher):
        """Opens an address that cannot exist to see what gov.mv shows for it."""
        for language in self.cfg.languages:
            home = await fetcher.follow(f"{self.cfg.origin}/{language}", "GET")
            probe = await fetcher.follow(f"{self.cfg.origin}/{language}/linkcheck-{secrets.token_hex(6)}", "GET")
            if not probe.body or not home.body or probe.chain:
                continue
            a, b = extract.parse(home.body), extract.parse(probe.body)
            if b.h1 and (a.title, a.h1) != (b.title, b.h1):
                self.templates.add((b.title, b.h1))

    def matches(self, url, page):
        if self.cfg.is_site(url) and (page.next_not_found or (page.title, page.h1) in self.templates):
            return True
        return any(p.search(text) for p in self.cfg.soft_404 for text in (page.title, page.h1) if text)


def save_target(db, run_id, result, cfg, detector):
    """Stores the result and returns the parsed page, if the target is a readable HTML page."""
    page = extract.parse(result.body) if result.body and result.status == 200 and not result.error else None
    insert(db, "targets", {
        "run_id": run_id, "url": result.url, "status": result.status, "final_url": result.final_url,
        "redirect_chain": json.dumps(result.chain), "error": result.error, "response_ms": result.ms,
        "content_type": result.content_type,
        "soft_404": int(bool(page and detector.matches(result.final_url, page))),
        "ids": json.dumps(page.ids) if page and cfg.is_site(result.final_url) else None,
    }, verb="INSERT OR REPLACE")
    return page


async def check(fetcher, url):
    result = await fetcher.follow(url, "HEAD")
    if result.status == 200 and result.is_html and result.body is None and not result.error:
        # The status alone cannot reveal a "not found" page, so read the page as well
        page = await fetcher.follow(result.final_url, "GET")
        if page.status == 200 and not page.error and not page.chain:
            result.body = page.body
    return result


async def check_targets(db, run, cfg, fetcher, detector, log):
    rows = db.execute(
        "SELECT DISTINCT target_url FROM links WHERE run_id = ? AND target_url IS NOT NULL "
        "AND target_url NOT IN (SELECT url FROM targets WHERE run_id = ?)", (run["id"], run["id"]))
    site, external = [], {}
    for (url,) in rows:
        if not cfg.may_request(url):
            continue
        if cfg.is_site(url):
            site.append(url)
        else:
            external.setdefault(domain_of(urlsplit(url).hostname), []).append(url)
    total = len(site) + sum(map(len, external.values()))
    log(f"Checking {total} links ({len(site)} on {cfg.host}, the rest on {len(external)} other domains)")
    done = 0

    def save(result):
        nonlocal done
        with db:
            save_target(db, run["id"], result, cfg, detector)
        done += 1
        if done % 100 == 0:
            log(f"  {done}/{total} links checked")

    async def site_lane(queue):
        while queue:
            save(await check(fetcher, queue.pop()))

    slots = asyncio.Semaphore(cfg.http["external_concurrency"])

    async def domain_lane(urls):
        async with slots:
            failures = {}  # per host: one dead subdomain says nothing about the others
            for url in urls:
                host = urlsplit(url).hostname
                last = failures.get(host, [])
                if len(last) >= GIVE_UP_AFTER:
                    save(Result(url=url, final_url=url,
                                error=f"{last[-1]} (not tried: {GIVE_UP_AFTER} links on this host failed in a row)"))
                    continue
                result = await check(fetcher, url)
                if result.error and result.error.startswith("unreachable") and not result.chain:
                    failures[host] = last + [result.error]
                else:
                    failures[host] = []
                save(result)

    tasks = [asyncio.ensure_future(site_lane(site)) for _ in range(cfg.http["concurrency"])]
    tasks += [asyncio.ensure_future(domain_lane(urls)) for urls in external.values()]
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
