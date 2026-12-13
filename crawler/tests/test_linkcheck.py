import asyncio
import copy
import csv
import json
from pathlib import Path

import httpx
import openpyxl
import pytest

from linkcheck import db as store, report
from linkcheck.config import Config, ConfigError
from linkcheck.crawler import prepare, run_crawl
from linkcheck.extract import parse
from linkcheck.fetch import LoginRequired, Fetcher, SiteBlocked
from linkcheck.frontier import crawlable, join, normalise
from linkcheck.orgs import org_for
from linkcheck.rules import invalid_href

ROOT = Path(__file__).resolve().parent.parent
SITE = "https://www.gov.mv"


@pytest.fixture
def cfg(tmp_path):
    data = copy.deepcopy(Config.load(ROOT / "config.yaml").data)
    data["http"].update(delay=0, external_delay=0, backoff=0)
    return Config(data, tmp_path)


def html(body, title="Page", status=200, lang="en"):
    return httpx.Response(status, html=f"<html lang={lang}><head><title>{title}</title></head><body>{body}</body></html>")


def redirect(to, status=302):
    return httpx.Response(status, headers={"location": to})


class Web:
    """A pretend internet. `pages` maps a URL to a response factory or an exception."""

    def __init__(self, pages):
        self.pages, self.requests = pages, []

    def __call__(self, request):
        self.requests.append(request)
        url = str(request.url)
        answer = self.pages.get(url)
        if answer is None:
            return html("<h1>Nothing here</h1>", "gov.mv", 404)
        answer = answer(request) if callable(answer) else answer
        if isinstance(answer, Exception):
            raise answer
        return answer

    def urls(self):
        return [str(r.url) for r in self.requests]


def site(**extra):
    pages = {
        f"{SITE}/en": lambda r: html('<h1>Home</h1><a href="/en/about">About</a><a href="/dv" hreflang="dv">x</a>'),
        f"{SITE}/dv": lambda r: html("<h1>Dv home</h1>", lang="dv"),
        f"{SITE}/services": lambda r: html("<h1>Services</h1>"),
        f"{SITE}/": lambda r: redirect("/en"),
        f"{SITE}/en/about": lambda r: html("<h1 id=intro>About</h1>"),
    }
    pages.update(extra.pop("pages", {}))
    return pages


def run(cfg, web, mode="crawl", limit=None, **kwargs):
    db = store.connect(cfg.database)
    log = lambda *_: None
    current = prepare(db, cfg, mode, limit, log=log, **kwargs)
    done = asyncio.run(run_crawl(db, current, cfg, httpx.MockTransport(web), log))
    return db, done


def found(db, done, status=("new", "open")):
    return {(i["rule"], i["target_url"]) for i in report.load_issues(db, done["id"]) if i["status"] in status}


def about(body):
    return {f"{SITE}/en/about": lambda r: html("<h1>About</h1>" + body)}


# --- URLs -----------------------------------------------------------------

@pytest.mark.parametrize("url, expected", [
    ("http://gov.mv/en/?utm_source=x#top", f"{SITE}/en"),
    ("https://www.gov.mv", f"{SITE}/"),
    ("https://www.gov.mv/a/?b=1&fbclid=2&c=3", f"{SITE}/a?b=1&c=3"),
    ("https://Example.com/Path/", "https://example.com/Path/"),
    ("https://example.com:443", "https://example.com/"),
    ("https://example.com:8443/x", "https://example.com:8443/x"),
    ("https://www.gov.mv/dv/ދ", f"{SITE}/dv/%DE%8B"),
    ("https://www.gov.mv/dv/%DE%8B", f"{SITE}/dv/%DE%8B"),
])
def test_normalise(cfg, url, expected):
    assert normalise(url, cfg) == expected


@pytest.mark.parametrize("path, expected", [
    ("/en/about", True), ("/v1.2", True), ("/_next/static/x", False), ("/api/x", False), ("/apps", False),
    ("/en/apps/support", False), ("/files/a.PDF", False), ("/en/logout", False), ("/cdn-cgi/access/logout", False),
    ("/en/applications", True), ("/en/signin", False), ("/account/login", False),
])
def test_crawlable(cfg, path, expected):
    assert crawlable(SITE + path, cfg) is expected
    assert not crawlable("https://example.com" + path, cfg)


@pytest.mark.parametrize("href, bad", [
    ("", True), ("  ", True), ("javascript:void(0)", True), ("mailto:", True), ("mailto:a@b", True),
    ("mailto:info@gov.mv?subject=Hi", False), ("mailto:?subject=Share", False), ("mailto:a@b.mv,c@d.mv", False),
    ("tel:+960 332-3456", False), ("tel:1234", False), ("tel:call us", True), ("https://", True),
    ("htps://example.com", True), ("http://exa mple.com", True), ("viber://chat?number=1", False),
    ("/en/about", False), ("#x", False), ("https://example.com:99999/", True),
])
def test_invalid_href(href, bad):
    assert bool(invalid_href(href, SITE + "/en")) is bad


def test_orgs(cfg):
    cfg.data["orgs"]["overrides"] = {"/services": "Services team", "/services/tax": "MIRA"}
    cfg.data["orgs"]["names"] = {"health": "Ministry of Health"}
    assert org_for(SITE + "/dv/services/tax/gst", cfg) == "MIRA"
    assert org_for(SITE + "/services-old", cfg) == "gov.mv portal"
    assert org_for(SITE + "/services", cfg) == "Services team"
    assert org_for(SITE + "/en/sites/health/news", cfg) == "Ministry of Health"
    assert org_for(SITE + "/en/sites/home-affairs", cfg) == "Home affairs"


def test_parse():
    page = parse('<html><head><title> A  b </title></head><body><svg><title>icon</title></svg><a name=old></a>'
                 '<a href="/x"><img src="/i.png" alt="Logo"></a><a>none</a><span id=n>Name</span>'
                 '<a href="/y" aria-labelledby=n></a><source srcset="/a.webp 1x, /b.webp 2x"><object data="/o.pdf">')
    assert page.title == "A b" and page.ids == ["n", "old"]
    assert [(l.tag, l.href) for l in page.links] == [
        ("a", "/x"), ("a", "/y"), ("img", "/i.png"), ("source", "/a.webp"), ("object", "/o.pdf")]
    assert page.links[0].text == "Logo" and page.links[1].aria_label == "Name"


# --- Rules, through a whole run -------------------------------------------

CASES = [
    # rule, link HTML, extra pages, expected target (None: rule must not fire)
    ("http_error", '<a href="/en/gone">Gone</a>', {}, f"{SITE}/en/gone"),
    ("http_error", '<a href="https://e.com/x">Ext</a>', {"https://e.com/x": httpx.Response(500)}, "https://e.com/x"),
    ("http_error", '<a href="https://e.com/x">Ok</a>', {
        "https://e.com/x": lambda r: httpx.Response(405 if r.method == "HEAD" else 200)}, None),
    ("unreachable", '<a href="https://dead.com/">D</a>', {
        "https://dead.com/": httpx.ConnectError("[Errno 8] nodename nor servname provided")}, "https://dead.com/"),
    ("soft_404", '<a href="/en/soft">S</a>', {
        f"{SITE}/en/soft": lambda r: html("<h1>Nothing here</h1>", "gov.mv")}, f"{SITE}/en/soft"),
    ("soft_404", '<a href="https://e.com/x">S</a>', {
        "https://e.com/x": lambda r: html("", "Page not found | E")}, "https://e.com/x"),
    ("soft_404", '<a href="/en/lost">S</a>', {
        f"{SITE}/en/lost": lambda r: html("<h1>Lost passports</h1><p>If it is not found, page not found</p>")}, None),
    ("broken_asset", '<img src="/img/a.png" alt="A">', {}, f"{SITE}/img/a.png"),
    ("broken_asset", '<a href="/files/a.pdf">Form A</a>', {}, f"{SITE}/files/a.pdf"),
    ("missing_anchor", '<a href="/en/t#nope">T</a>', {
        f"{SITE}/en/t": lambda r: html("<h1 id=yes>T</h1>")}, f"{SITE}/en/t#nope"),
    ("missing_anchor", '<a href="/en/t#yes">T</a><a href="#top">Top</a><a href="#take-a-tour">Tour</a>', {
        f"{SITE}/en/t": lambda r: html("<h1 id=yes>T</h1>")}, None),
    ("redirect_loop", '<a href="https://e.com/a">L</a>', {
        "https://e.com/a": redirect("/b"), "https://e.com/b": redirect("/a")}, "https://e.com/a"),
    ("redirect_loop", '<a href="https://e.com/0">L</a>', {
        f"https://e.com/{n}": redirect(f"/{n + 1}") for n in range(9)}, "https://e.com/0"),
    ("redirect_loop", '<a href="https://e.com/c">Cookie wall</a>', {
        "https://e.com/c": lambda r: httpx.Response(200) if "seen=1" in r.headers.get("cookie", "") else
        httpx.Response(302, headers={"location": "/c", "set-cookie": "seen=1"})}, None),
    ("staging_link", '<a href="https://cms.onegov.mv/x">S</a>', {}, "https://cms.onegov.mv/x"),
    ("staging_link", '<a href="http://localhost:3000/x">S</a>', {}, "http://localhost:3000/x"),
    ("hijacked_domain", '<a href="https://old.com/">O</a>', {
        "https://old.com/": redirect("https://casino.example/"), "https://casino.example/": httpx.Response(200)},
     "https://old.com/"),
    ("hijacked_domain", '<a href="https://youtu.be/1">Y</a><a href="https://bit.ly/1">B</a>'
                        '<a href="https://a.gov.mv/">M</a>', {
        "https://youtu.be/1": redirect("https://www.youtube.com/1"), "https://www.youtube.com/1": httpx.Response(200),
        "https://bit.ly/1": redirect("https://any.com/"), "https://any.com/": httpx.Response(200),
        "https://a.gov.mv/": redirect("https://b.gov.mv/"), "https://b.gov.mv/": httpx.Response(200)}, None),
    ("legacy_site", '<a href="https://health.gov.mv/x">H</a>', {
        "https://health.gov.mv/x": httpx.Response(200)}, "https://health.gov.mv/x"),
    ("legacy_site", '<a href="https://bandeyripay.finance.gov.mv/">Pay</a>', {
        "https://bandeyripay.finance.gov.mv/": httpx.Response(200)}, None),
    ("wrong_language", '<a href="/dv/news">News</a>', {
        f"{SITE}/dv/news": lambda r: html("n")}, f"{SITE}/dv/news"),
    ("wrong_language", '<a href="/dv/about">Switch</a><a href="/dv">Home</a><a href="/dv/other">ދިވެހި</a>', {
        f"{SITE}/dv/about": lambda r: html("n"), f"{SITE}/dv/other": lambda r: html("n")}, None),
    ("private_doc", '<a href="https://drive.google.com/f">F</a>', {
        "https://drive.google.com/f": redirect("https://accounts.google.com/s"),
        "https://accounts.google.com/s": httpx.Response(200)}, "https://drive.google.com/f"),
    ("invalid_href", '<a href="javascript:void(0)">J</a>', {}, "javascript:void(0)"),
    ("insecure_link", '<a href="http://e.com/">E</a>', {"http://e.com/": httpx.Response(200)}, "http://e.com/"),
    ("redirect_chain", '<a href="https://e.com/1">C</a>', {
        "https://e.com/1": redirect("/2"), "https://e.com/2": redirect("/3"), "https://e.com/3": httpx.Response(200)},
     "https://e.com/1"),
    ("redirect_chain", '<a href="https://e.com/2">C</a>', {
        "https://e.com/2": redirect("/3"), "https://e.com/3": httpx.Response(200)}, None),
    ("generic_text", '<a href="/en">Click here!</a>', {}, f"{SITE}/en"),
    ("generic_text", '<a href="/en" aria-label="Home page">Read more</a>', {}, None),
    ("unsafe_blank", '<a href="/en" target=_blank>Home</a>', {}, f"{SITE}/en"),
    ("unsafe_blank", '<a href="/en" target=_blank rel="noreferrer">Home</a>', {}, None),
]


@pytest.mark.parametrize("rule, body, pages, expected", CASES, ids=[f"{c[0]}-{n}" for n, c in enumerate(CASES)])
def test_rule(cfg, rule, body, pages, expected):
    db, done = run(cfg, Web(site(pages={**about(body), **pages})))
    assert {t for r, t in found(db, done) if r == rule} == ({expected} if expected else set())


def test_clean_site_has_no_issues(cfg):
    web = Web(site())
    db, done = run(cfg, web)
    assert found(db, done) == set() and done["pages"] == 4 and not done["partial"]


def test_bot_blocking_is_low(cfg):
    db, done = run(cfg, Web(site(pages={**about('<a href="https://e.com/">E</a>'), "https://e.com/": httpx.Response(403)})))
    assert [(i["rule"], i["severity"]) for i in report.load_issues(db, done["id"])] == [("http_error", "Low")]


def test_ignore_list(cfg):
    cfg._ignore_domains = ["e.com"]
    web = Web(site(pages=about('<a href="http://www.e.com/">click here</a>')))
    db, done = run(cfg, web)
    assert found(db, done) == set() and not any("e.com" in u for u in web.urls())


# --- Requests -------------------------------------------------------------

def test_only_get_and_head_with_our_user_agent(cfg):
    web = Web(site(pages={**about('<a href="https://e.com/">E</a>'), "https://e.com/": httpx.Response(200)}))
    run(cfg, web)
    assert all(r.method in ("GET", "HEAD") and r.headers["user-agent"].startswith("govmv-linkcheck/1.0")
               for r in web.requests)


def test_each_target_is_checked_once_and_logout_never(cfg):
    body = '<a href="https://e.com/">E</a><a href="/en/logout">Out</a><a href="https://cms.onegov.mv/">S</a>'
    web = Web(site(pages={**about(body), f"{SITE}/services": lambda r: html(body),
                          "https://e.com/": httpx.Response(200)}))
    run(cfg, web)
    assert web.urls().count("https://e.com/") == 1
    assert web.urls().count(f"{SITE}/en/about") == 1
    assert not any("logout" in u or "onegov" in u for u in web.urls())


def test_dead_host_is_not_tried_forever(cfg):
    body = "".join(f'<a href="https://dead.com/{n}">D</a>' for n in range(20))
    pages = {f"https://dead.com/{n}": httpx.ConnectError("connection refused") for n in range(20)}
    web = Web(site(pages={**about(body), **pages}))
    db, done = run(cfg, web)
    assert len(found(db, done)) == 20
    assert sum("dead.com" in u for u in web.urls()) == 6  # 3 links, one retry each


def test_retry_after_and_rate(cfg):
    import time
    cfg.http.update(external_delay=0.1)
    seen = []

    def busy(request):
        seen.append(time.monotonic())
        return httpx.Response(503, headers={"retry-after": "1"}) if len(seen) == 1 else httpx.Response(200)

    async def go():
        fetcher = Fetcher(cfg, httpx.MockTransport(busy))
        results = await asyncio.gather(*(fetcher.follow(f"https://e.com/{n}") for n in range(3)))
        await fetcher.close()
        return results
    results = asyncio.run(go())
    assert {r.status for r in results} == {200}
    assert seen[1] - seen[0] >= 0.99 and all(b - a >= 0.09 for a, b in zip(seen[1:], seen[2:]))


def test_cloudflare_challenge_stops_the_run(cfg):
    pages = site(pages={f"{SITE}/en/about": httpx.Response(403, headers={"cf-mitigated": "challenge"})})
    with pytest.raises(SiteBlocked):
        run(cfg, Web(pages))


# --- Runs -----------------------------------------------------------------

LOGIN = "https://team.cloudflareaccess.com/cdn-cgi/access/login/www.gov.mv"


def test_login_wall_stops_and_resumes(cfg):
    web = Web(site())
    walled = {"now": False}

    def guarded(request):
        if str(request.url).endswith("/en/about"):
            walled["now"] = True
        if walled["now"] and request.url.host == "www.gov.mv":
            return redirect(LOGIN)
        return web(request)

    with pytest.raises(LoginRequired):
        run(cfg, guarded)
    web.requests.clear()
    db, done = run(cfg, web)
    assert done["id"] == 1 and done["pages"] == 4 and found(db, done) == set()
    assert web.urls().count(f"{SITE}/services") == 0  # already read before the stop


def test_one_page_behind_another_login_does_not_stop_the_run(cfg):
    db, done = run(cfg, Web(site(pages={f"{SITE}/en/about": redirect(LOGIN)})))
    assert found(db, done) == {("http_error", f"{SITE}/en/about")}


def test_new_fixed_open_and_failed_source_page(cfg):
    run(cfg, Web(site(pages=about('<a href="/en/a">A</a><a href="/en/b">B</a>'))))
    db, second = run(cfg, Web(site(pages=about('<a href="/en/b">B</a><a href="/en/c">C</a>'))))
    a, b, c = (("http_error", f"{SITE}/en/{x}") for x in "abc")
    assert [found(db, second, (s,)) for s in ("new", "open", "fixed")] == [{c}, {b}, {a}]
    new, fixed, still = report.compare(db, 1, 2)
    assert [len(new), len(fixed), len(still)] == [1, 1, 1]
    # The page itself is down: its issues must not be called fixed
    db, third = run(cfg, Web(site(pages={f"{SITE}/en/about": httpx.Response(500)})))
    assert {b, c} <= found(db, third, ("open",)) and not found(db, third, ("fixed",))


def test_limit_does_not_mark_unread_pages_fixed(cfg):
    run(cfg, Web(site(pages=about('<a href="/en/a">A</a>'))))
    web = Web(site())
    db, done = run(cfg, web, limit=1)
    assert done["partial"] and done["pages"] == 1
    assert found(db, done, ("open",)) == {("http_error", f"{SITE}/en/a")}


def test_recheck(cfg):
    body = ('<a href="/en/a">A</a><a href="/en/b">B</a><a href="/en/t#x">T</a><a href="https://ok.com/">Ok</a>'
            '<a href="https://e.com/old">E</a>')
    common = {"https://ok.com/": httpx.Response(200), f"{SITE}/en/t": lambda r: html("<h1>T</h1>")}
    run(cfg, Web(site(pages={**about(body), **common})))
    # b is repaired, the e.com link was replaced with another broken one
    web = Web(site(pages={**about(body.replace("old", "new")), **common, f"{SITE}/en/b": lambda r: html("b")}))
    db, done = run(cfg, web, "recheck")
    assert found(db, done, ("fixed",)) == {("http_error", f"{SITE}/en/b"), ("http_error", "https://e.com/old")}
    assert found(db, done, ("open",)) == {("http_error", f"{SITE}/en/a"), ("missing_anchor", f"{SITE}/en/t#x")}
    assert found(db, done, ("new",)) == {("http_error", "https://e.com/new")}
    assert "https://ok.com/" not in web.urls() and f"{SITE}/services" not in web.urls()


def test_url_list_and_prune(cfg, tmp_path):
    listing = tmp_path / "cms.csv"
    listing.write_text("url,title\n/en/hidden,Hidden\nhttps://example.com/,No\n", encoding="utf-8")
    for _ in range(3):
        db, done = run(cfg, Web(site(pages={f"{SITE}/en/hidden": lambda r: html("h")})), url_list=listing)
    assert done["pages"] == 5
    assert {r[0] for r in db.execute("SELECT DISTINCT run_id FROM links")} == {2, 3}


def ministries(aaa="", bbb="", **pages):
    return site(pages={
        f"{SITE}/en": lambda r: html('<h1>Home</h1><a href="/en/sites/mec">M</a><a href="/en/sites/mae">I</a>'
                                     '<a href="/en/sites/mec/orphan">Only linked from here</a>'),
        f"{SITE}/en/sites/mec": lambda r: html(f'<h1>MEC</h1><a href="/en/sites/mec/news">N</a>'
                                               f'<a href="/en/sites/mae">Other</a>{aaa}'),
        f"{SITE}/dv/sites/mec": lambda r: html("<h1>MEC dv</h1>"),
        f"{SITE}/en/sites/mec/news": lambda r: html("<h1>News</h1>"),
        f"{SITE}/en/sites/mec/orphan": lambda r: html('<h1>Orphan</h1><a href="/en/gone">Gone</a>'),
        f"{SITE}/en/sites/mae": lambda r: html(f"<h1>MAE</h1>{bbb}"),
        f"{SITE}/en/sites/mecca": lambda r: html("<h1>Similar code</h1>"), **pages})


def test_crawl_one_ministry(cfg):
    web = Web(ministries('<a href="/en/x">X</a><a href="/en/sites/mecca">S</a>', '<a href="/en/y">Y</a>'))
    db, done = run(cfg, web, sites=["mec"])
    assert {r[0] for r in db.execute("SELECT url FROM pages")} == {
        f"{SITE}/en/sites/mec", f"{SITE}/dv/sites/mec", f"{SITE}/en/sites/mec/news"}
    assert f"{SITE}/en/sites/mae" in web.urls()  # checked as a link, not read for more links
    assert found(db, done) == {("http_error", f"{SITE}/en/x")} and not done["partial"]


def test_ministry_crawl_keeps_the_rest_of_the_history(cfg):
    run(cfg, Web(ministries('<a href="/en/x">X</a>', '<a href="/en/y">Y</a>')))
    # Both ministries repaired their link, but only one of them is crawled
    db, done = run(cfg, Web(ministries()), sites=["mec"])
    assert found(db, done, ("fixed",)) == {("http_error", f"{SITE}/en/x")}
    assert found(db, done, ("open",)) == {("http_error", f"{SITE}/en/y"), ("http_error", f"{SITE}/en/gone")}
    scoped = report.load_issues(db, done["id"], cfg, ["mec"])
    assert {i["target_url"] for i in scoped} == {f"{SITE}/en/x", f"{SITE}/en/gone"}
    paths = report.write_reports(db, done, cfg, ["mec"])
    assert all(p.stem.endswith("-mec") for p in paths) and "/en/y" not in paths[2].read_text(encoding="utf-8-sig")
    new, fixed, still = report.compare(db, 1, 2, cfg, ["mae"])
    assert [len(new), len(fixed), len(still)] == [0, 0, 1]


def test_recheck_one_ministry(cfg):
    run(cfg, Web(ministries('<a href="/en/x">X</a>', '<a href="/en/y">Y</a>')))
    web = Web(ministries())
    db, done = run(cfg, web, "recheck", sites=["mae"])
    assert found(db, done, ("fixed",)) == {("http_error", f"{SITE}/en/y")}
    assert f"{SITE}/en/sites/mec" not in web.urls()


def test_interrupted_ministry_crawl_is_only_resumed_for_the_same_ministry(cfg):
    db = store.connect(cfg.database)
    first = prepare(db, cfg, "crawl", sites=["mec"])
    assert prepare(db, cfg, "crawl", sites=["mae"])["id"] != first["id"]
    assert prepare(db, cfg, "crawl")["id"] != first["id"]
    assert prepare(db, cfg, "crawl", sites=["mec"])["id"] == first["id"]


def test_ministry_codes(cfg):
    assert cfg.ministry_codes(["MEC", "mae", "mec"]) == ["mae", "mec"]
    with pytest.raises(ConfigError):
        cfg.ministry_codes(["nope"])


# --- Reports ----------------------------------------------------

def test_reports(cfg):
    body = '<a href="/en/a">=HYPERLINK("x")</a><a href="/en/b">&lt;/script&gt;&lt;script&gt;alert(1)</a>'
    db, done = run(cfg, Web(site(pages=about(body))))
    xlsx, page, table = report.write_reports(db, done, cfg)
    book = openpyxl.load_workbook(xlsx)
    assert book.sheetnames == ["Summary", "All issues", "gov.mv portal"]
    cells = [c for row in book["All issues"].iter_rows(min_row=2) for c in row]
    assert '=HYPERLINK("x")' in [c.value for c in cells] and all(c.data_type != "f" for c in cells)
    text = page.read_text(encoding="utf-8")
    assert text.count("</script>") == 2 and "__DATA__" not in text
    payload = json.loads(text.split('id="data">')[1].split("</script>")[0])
    assert len(payload["rows"]) == 2
    rows = list(csv.DictReader(table.open(encoding="utf-8-sig")))
    assert {r["Link text"][0] for r in rows} == {"'", "<"}
