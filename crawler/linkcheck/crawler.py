"""Visits gov.mv pages and stores their links. One call to `run_crawl` is one complete run."""
from __future__ import annotations

import asyncio
from pathlib import Path
from urllib.parse import urlsplit

from . import db as store
from . import rules
from .checker import NotFoundDetector, check_targets, save_target
from .extract import Link
from .fetch import Fetcher
from .frontier import crawlable, join, normalise
from .orgs import org_for


def read_url_list(path, cfg):
    """One URL or path per line. In a CSV export, the first column is used."""
    urls = []
    for line in Path(path).read_text(encoding="utf-8-sig").splitlines():
        value = line.split(",")[0].strip().strip('"')
        if value.startswith(("/", "http://", "https://")):
            url = normalise(join(cfg.origin, value), cfg)
            if crawlable(url, cfg):
                urls.append(url)
    return urls


def _save_page(db, run, cfg, detector, result, follow):
    run_id, url, sites = run["id"], result.url, store.sites_of(run)
    final = result.final_url
    with db:
        page = save_target(db, run_id, result, cfg, detector)
        db.execute("UPDATE frontier SET done = 1 WHERE run_id = ? AND url = ?", (run_id, url))
        if page is None and result.status == 200 and not result.error:
            return  # a file without an extension in its URL
        moved = final != url
        soft_404 = db.execute("SELECT soft_404 FROM targets WHERE run_id = ? AND url = ?", (run_id, url)).fetchone()[0]
        parsed = page is not None and not moved and not soft_404
        language = cfg.split_language(urlsplit(url).path)[0] or (page.lang.split("-")[0] if page else "")
        store.insert(db, "pages", {
            "run_id": run_id, "url": url, "status": result.status, "final_url": final, "lang": language,
            "org": org_for(url, cfg), "title": page.title if page else "", "parsed": int(parsed),
        }, verb="INSERT OR REPLACE")
        if moved and crawlable(final, cfg) and cfg.in_scope(final, sites):
            # Read it under its real address, so its links are stored once
            store.enqueue(db, run_id, [final])
        if not parsed:
            return

        base = url
        if page.base:
            try:
                base = join(url, page.base)
            except ValueError:
                pass
        found = []
        for link in page.links:
            target = _target(base, link, cfg)
            store.insert(db, "links", {
                "run_id": run_id, "source_url": url, "target_url": target, "raw_href": link.href, "tag": link.tag,
                "text": link.text, "aria_label": link.aria_label, "rel": link.rel, "target": link.target,
                "hreflang": link.hreflang})
            if follow and link.tag == "a" and target and crawlable(target, cfg) and cfg.in_scope(target, sites):
                found.append(target)
        store.enqueue(db, run_id, found)


def _target(base, link: Link, cfg):
    """The normalised URL to check, or None for mailto:, tel:, empty and malformed links."""
    if not link.href.strip():
        return None
    try:
        url = join(base, link.href)
        return normalise(url, cfg) if url.startswith(("http://", "https://")) else None
    except ValueError:
        return None


async def crawl_pages(db, run, cfg, fetcher, detector, log):
    run_id, follow = run["id"], run["mode"] != "recheck"
    budget = run["page_limit"] or cfg.site["max_pages"]
    count = db.execute("SELECT count(*) FROM frontier WHERE run_id = ? AND done = 1", (run_id,)).fetchone()[0]
    running = {}
    try:
        while True:
            free = min(cfg.http["concurrency"] - len(running), budget - count - len(running))
            if free > 0:
                rows = db.execute("SELECT url FROM frontier WHERE run_id = ? AND done = 0 ORDER BY rowid LIMIT ?",
                                  (run_id, free + len(running))).fetchall()
                busy = set(running.values())
                for url in [r["url"] for r in rows if r["url"] not in busy][:free]:
                    running[asyncio.ensure_future(fetcher.follow(url, "GET"))] = url
            if not running:
                break
            finished, _ = await asyncio.wait(running, return_when=asyncio.FIRST_COMPLETED)
            for task in finished:
                running.pop(task)
                _save_page(db, run, cfg, detector, task.result(), follow)
                count += 1
                if count % 25 == 0:
                    waiting = db.execute("SELECT count(*) FROM frontier WHERE run_id = ? AND done = 0",
                                         (run_id,)).fetchone()[0]
                    log(f"  {count} pages read, {waiting} waiting")
    finally:
        for task in running:
            task.cancel()
        await asyncio.gather(*running, return_exceptions=True)

    left = db.execute("SELECT count(*) FROM frontier WHERE run_id = ? AND done = 0", (run_id,)).fetchone()[0]
    if left:
        with db:
            db.execute("UPDATE runs SET partial = 1 WHERE id = ?", (run_id,))
        if not run["page_limit"]:
            log(f"Stopped at site.max_pages ({budget}); {left} pages were not read.")


def prepare(db, cfg, mode, limit=None, url_list=None, fresh=False, log=print, sites=()):
    """Resumes a matching interrupted run or starts a new one."""
    extra = [u for u in read_url_list(url_list, cfg) if cfg.in_scope(u, sites)] if url_list else []
    run = None if fresh else store.resumable(db, mode, limit, sites, cfg.data["storage"]["resume_hours"])
    if run:
        log(f"Resuming run {run['id']}, started {run['started']}")
        with db:
            store.enqueue(db, run["id"], extra)
        return run

    previous = store.last_finished(db)
    if mode == "recheck" and previous is None:
        raise ValueError("Nothing to re-check yet. Run: linkcheck crawl")
    run = store.start_run(db, mode, limit, sites)
    with db:
        if mode == "recheck":
            _seed_recheck(db, run["id"], previous["id"], cfg, sites)
        elif sites:
            store.enqueue(db, run["id"], cfg.ministry_seeds(sites) + extra + _known_pages(db, previous, cfg, sites))
        else:
            store.enqueue(db, run["id"], [normalise(join(cfg.origin, s), cfg) for s in cfg.site["seeds"]] + extra)
    return run


def _known_pages(db, previous, cfg, sites):
    """Ministry pages seen in earlier runs. Some may only be linked from outside the ministry's own site."""
    if not previous:
        return []
    rows = db.execute("SELECT url FROM pages WHERE parsed = 1 UNION "
                      "SELECT source_url FROM issues WHERE run_id = ? AND status != 'fixed'", (previous["id"],))
    return [url for (url,) in rows if cfg.in_scope(url, sites) and crawlable(url, cfg)]


def _seed_recheck(db, run_id, previous_id, cfg, sites):
    """Reads the pages that had High or Medium issues again, and only checks links that failed or are new.

    The pages are read again because the usual fix is to change the link, not to repair its target.
    """
    db.execute("UPDATE runs SET partial = 1 WHERE id = ?", (run_id,))
    where = "FROM issues WHERE run_id = ? AND status != 'fixed'"
    sources = db.execute(f"SELECT DISTINCT source_url {where} AND severity IN ('High', 'Medium')", (previous_id,))
    store.enqueue(db, run_id, [r[0] for r in sources.fetchall() if cfg.in_scope(r[0], sites)])
    failing = {r[0].split("#")[0] for r in db.execute(f"SELECT DISTINCT target_url {where}", (previous_id,))}
    columns = "url, status, final_url, redirect_chain, error, response_ms, content_type, soft_404, ids"
    db.execute("CREATE TEMP TABLE IF NOT EXISTS failing (url TEXT PRIMARY KEY)")
    db.execute("DELETE FROM failing")
    db.executemany("INSERT INTO failing VALUES (?)", [(u,) for u in failing])
    db.execute(f"INSERT INTO targets (run_id, {columns}) SELECT ?, {columns} FROM targets "
               "WHERE run_id = ? AND url NOT IN (SELECT url FROM failing)", (run_id, previous_id))


async def run_crawl(db, run, cfg, transport=None, log=print):
    fetcher = Fetcher(cfg, transport)
    try:
        await fetcher.check_access()
        detector = NotFoundDetector(cfg)
        await detector.learn(fetcher)
        log(f"Reading pages on {cfg.host}")
        await crawl_pages(db, run, cfg, fetcher, detector, log)
        await check_targets(db, run, cfg, fetcher, detector, log)
    finally:
        await fetcher.close()
    rules.finish_run(db, run["id"], cfg)
    store.prune(db)
    return store.get_run(db, run["id"])
