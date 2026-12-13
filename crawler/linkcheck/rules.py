"""Turns stored links and check results into issues, and compares them with the previous run."""
from __future__ import annotations

import json
import re
from urllib.parse import unquote, urldefrag, urlsplit

from . import db as store
from .config import in_domains
from .fetch import domain_of
from .frontier import is_file, join
from .orgs import org_for

OTHER_SCHEMES = {"sms", "whatsapp", "viber", "tg", "skype", "geo", "maps", "webcal", "facetime", "fb-messenger",
                 "market", "itms-apps", "intent", "blob", "data", "about", "ftp"}
EMAIL = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>.]+$")
PHONE = re.compile(r"^[+\d][\d\s().\-*#]*$")


def invalid_href(href, base):
    """Why a link cannot work as written, or None."""
    value = href.strip()
    if not value:
        return "empty link"
    scheme = re.match(r"^([a-z][a-z0-9+.\-]*):", value, re.I)
    scheme = scheme.group(1).lower() if scheme else ""
    rest = unquote(value[len(scheme) + 1:].split("?")[0]).strip()
    if scheme in ("javascript", "vbscript"):
        return "script instead of a link"
    if scheme == "mailto":
        # An empty address with a subject or body is a valid "share by email" link
        if not rest and "?" in value:
            return None
        return None if rest and all(EMAIL.match(a.strip()) for a in rest.split(",")) else "malformed email address"
    if scheme == "tel":
        number = rest.split(";")[0]
        return None if PHONE.match(number) and sum(c.isdigit() for c in number) >= 3 else "malformed phone number"
    if scheme and scheme not in ("http", "https"):
        return None if scheme in OTHER_SCHEMES else f"unknown link type “{scheme}:”"
    try:
        join(base, value)
    except ValueError as e:
        return f"malformed address ({e})"
    return None


class Evaluator:
    def __init__(self, cfg, targets):
        self.cfg = cfg
        self.targets = targets
        self.generic = {self._plain(t) for t in cfg.data["generic_text"]}
        self.switch = {self._plain(t) for t in cfg.data["language_switch_text"]}
        self.legacy = {h.lower() for h in cfg.data["legacy_hosts"]}
        self._ids = {}

    @staticmethod
    def _plain(text):
        return re.sub(r"[\s.…:!>»›→،]+", " ", text or "").strip().lower()

    def check(self, link):
        """Yields (rule, detail, target shown in the report) for one link."""
        href, url, is_link = link["raw_href"], link["target_url"], link["tag"] == "a"
        if url and self.cfg.is_ignored(url):
            return
        problem = invalid_href(href, link["source_url"])
        if problem:
            yield "invalid_href", problem, href.strip() or "(empty)"
        elif url:
            absolute = join(link["source_url"], href)
            if absolute.startswith("http://"):
                yield "insecure_link", "uses http://", url
            yield from self._destination(link, url, urldefrag(absolute)[1])

        if is_link:
            shown = url or href.strip() or "(empty)"
            name = link["aria_label"].strip()
            text = self._plain(link["text"])
            if not name and (not text or text in self.generic):
                yield "generic_text", f"“{link['text']}”" if text else "no link text", shown
            if link["target"].lower() == "_blank" and not {"noopener", "noreferrer"} & set(link["rel"].lower().split()):
                yield "unsafe_blank", "opens a new tab without rel=noopener", shown

    def _destination(self, link, url, fragment):
        cfg = self.cfg
        row = self.targets.get(url)
        chain = json.loads(row["redirect_chain"]) if row else []
        staging = next((u for u in [url, *chain] if cfg.is_staging(u)), None)
        if staging:
            yield "staging_link", f"points to {urlsplit(staging).hostname}", url
        if urlsplit(url).hostname in self.legacy:
            yield "legacy_site", f"old site {urlsplit(url).hostname}", url
        if link["tag"] == "a" and self._wrong_language(link, url):
            yield "wrong_language", "links into the other language", url
        if not row or staging:
            return

        error, status = row["error"] or "", row["status"]
        final = row["final_url"]
        host, final_host = urlsplit(url).hostname, urlsplit(final).hostname or ""
        asset = link["tag"] not in ("a", "iframe") or is_file(url)

        if in_domains(host, ["docs.google.com", "drive.google.com"]) and (
                final_host == "accounts.google.com" or status in (401, 403)):
            yield "private_doc", "asks visitors to sign in to Google", url
            return
        if error.startswith("loop"):
            yield "redirect_loop", error.split(": ", 1)[1], url
            return
        hijack = chain and not cfg.is_site(url) and self._unrelated(host, final_host)
        if hijack:
            yield "hijacked_domain", f"now goes to {final_host}", url
        if error.startswith("unreachable"):
            yield "unreachable", error.split(": ", 1)[1], url
        elif status and status >= 400:
            bot = not cfg.is_site(final) and status in cfg.http["bot_block_statuses"]
            if asset and not bot:
                yield "broken_asset", f"HTTP {status}", url
            else:
                yield "http_error", f"HTTP {status}" + (" (may only be blocking automated checks)" if bot else ""), url
        elif row["soft_404"]:
            yield "soft_404", "shows a “not found” page", url
        elif fragment and self._anchor_missing(row, fragment):
            yield "missing_anchor", f"#{unquote(fragment)} is not on the page", f"{url}#{fragment}"
        if len(chain) >= 2 and not error and not hijack:
            yield "redirect_chain", f"{len(chain)} redirects", url

    def _wrong_language(self, link, url):
        if not self.cfg.is_site(url) or link["hreflang"]:
            return False
        source, source_path = self.cfg.split_language(urlsplit(link["source_url"]).path)
        target, target_path = self.cfg.split_language(urlsplit(url).path)
        if not source or not target or source == target:
            return False
        # The language switcher links to the same page, or to the other home page
        if target_path.rstrip("/") in (source_path.rstrip("/"), ""):
            return False
        return not {self._plain(link["text"]), self._plain(link["aria_label"])} & self.switch

    def _unrelated(self, host, final_host):
        hijack = self.cfg.data["hijack"]
        a, b = domain_of(host), domain_of(final_host)
        if a == b or a.split(".")[0] == b.split(".")[0]:  # example.com -> example.org
            return False
        if a.endswith("gov.mv") and b.endswith("gov.mv"):
            return False
        if in_domains(host, hijack["shorteners"]) or in_domains(final_host, hijack["trusted_destinations"]):
            return False
        return not any(in_domains(host, g) and in_domains(final_host, g) for g in hijack["related"])

    def _anchor_missing(self, row, fragment):
        # "#top" always works; "#/x" and "#!x" are app routes; "#:~:text" is a browser feature
        if fragment in self.cfg.data["script_anchors"]:
            return False
        if not row["ids"] or fragment.lower() == "top" or fragment.startswith(("/", "!", ":~:")):
            return False
        if row["url"] not in self._ids:
            self._ids[row["url"]] = set(json.loads(row["ids"]))
        ids = self._ids[row["url"]]
        return fragment not in ids and unquote(fragment) not in ids


def evaluate(db, run_id, cfg):
    """All issues of a run: {(source, target, rule): row}"""
    targets = {r["url"]: r for r in db.execute("SELECT * FROM targets WHERE run_id = ?", (run_id,))}
    evaluator = Evaluator(cfg, targets)
    issues, orgs = {}, {}
    for link in db.execute("SELECT * FROM links WHERE run_id = ? ORDER BY rowid", (run_id,)):
        source = link["source_url"]
        for rule, detail, target in evaluator.check(link):
            key = (source, target, rule)
            if rule not in cfg.severity or key in issues:
                continue
            row = targets.get(link["target_url"])
            severity = "Low" if "may only be blocking" in detail else cfg.severity[rule]
            if source not in orgs:
                orgs[source] = org_for(source, cfg)
            issues[key] = {
                "source_url": source, "target_url": target, "rule": rule, "severity": severity, "org": orgs[source],
                "link_text": (link["text"] or link["aria_label"])[:500], "http_status": row["status"] if row else None,
                "final_url": row["final_url"] if row else None,
                "redirects": len(json.loads(row["redirect_chain"])) if row else 0, "detail": detail}
    return issues


def finish_run(db, run_id, cfg):
    """Stores the run's issues as new, open or fixed, and closes the run."""
    run = store.get_run(db, run_id)
    previous = store.last_finished(db)
    current = evaluate(db, run_id, cfg)
    before = {}
    if previous:
        before = {(r["source_url"], r["target_url"], r["rule"]): dict(r) for r in db.execute(
            "SELECT * FROM issues WHERE run_id = ? AND status != 'fixed'", (previous["id"],))}
    pages = {r["url"]: r for r in db.execute("SELECT url, status, parsed, final_url FROM pages WHERE run_id = ?",
                                             (run_id,))}

    def examined(source):
        """True when this run can tell that an issue on the page is gone."""
        page = pages.get(source)
        if page is None:
            # The crawl covered this part of the site and no longer finds the page
            return not run["partial"] and cfg.in_scope(source, store.sites_of(run))
        if page["parsed"] or page["status"] in (404, 410) or page["final_url"] != source:
            return True
        return page["status"] == 200  # now a "not found" page

    finished = store.now()
    rows = []
    for key, issue in current.items():
        old = before.get(key)
        rows.append({**issue, "status": "open" if old else "new",
                     "first_seen": old["first_seen"] if old else run["started"], "last_seen": finished})
    for key, old in before.items():
        if key not in current:
            # An issue on a page this run did not read stays open and keeps its old "last seen"
            rows.append({**old, "status": "fixed" if examined(key[0]) else "open"})
    with db:
        for row in rows:
            store.insert(db, "issues", {**row, "run_id": run_id}, verb="INSERT OR REPLACE")
        counts = db.execute("SELECT (SELECT count(*) FROM pages WHERE run_id = :r AND parsed = 1), "
                            "(SELECT count(DISTINCT target_url) FROM links WHERE run_id = :r), "
                            "(SELECT count(*) FROM issues WHERE run_id = :r AND status != 'fixed')",
                            {"r": run_id}).fetchone()
        db.execute("UPDATE runs SET finished = ?, pages = ?, targets = ?, issues = ? WHERE id = ?",
                   (finished, *counts, run_id))
