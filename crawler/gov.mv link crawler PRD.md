# gov.mv link crawler PRD

Dec 13, 2026 · @Aush

## Overview

A command-line crawler that runs on a team member's own computer. It visits every page on www.gov.mv, checks every link, image, file and embed on those pages, and produces a report of broken and bad links. The report is grouped by the organisation that owns each page.

**Problem.** gov.mv is growing as ministries move their content over from old websites. Nobody can currently see which links are dead, which still point at old ministry sites or the staging CMS, or which pages show a soft "not found". Citizens find these problems before the team does, and that undermines trust in the portal.

**Outcome.** One command produces a prioritised list of problems that each content team can fix, and later runs show what has been fixed and what is new.

## Goals and non-goals

**Goals**

- Find every broken link, image and file on gov.mv pages in English and Dhivehi.
- Flag links that work but are wrong: links to staging or old ministry sites, insecure links, links into the wrong language, hijacked domains.
- Give each problem an owner (organisation) and a severity, so teams fix the worst first.
- Compare each run with the previous one: new, fixed, still open.
- Run entirely on a local machine with the person's own Cloudflare Access login.

**Non-goals (v1)**

- No server, cloud scheduler or CI pipeline.
- No automatic fixing of links in the CMS.
- No full accessibility, SEO or performance audit. Only link-related checks.
- No crawling of signed-in citizen flows under `/apps/`. Those URLs are checked as links only.
- No content-quality checks such as spelling or outdated text.

## Users and use cases

| User | What they need | How they use it |
| --- | --- | --- |
| gov.mv design and product team | A site-wide picture of link health and trends | Runs the crawl weekly, reads the summary, shares the report |
| Ministry content staff | A short list of problems on their own pages | Receives a filtered sheet for their organisation and fixes items in the CMS |
| CMS and migration team | To catch links left pointing at old sites or staging | Filters the report by issue type after each migration batch |
| Infra (TradeNet) | To know the traffic is legitimate | Sees a clear user agent in Cloudflare logs |

**Key use cases**

1. Before a launch or migration batch, run a full crawl and clear all high-severity issues.
2. Each week, run a crawl and send each organisation its new and still-open issues.
3. After fixing links, re-check only the previously failing URLs to confirm the fix.

## Scope and constraints

The crawler runs locally against the live site and stays within a single host. What is known about the site today:

- **Access:** www.gov.mv is behind Cloudflare Access. Requests without a valid Access token are redirected to a Cloudflare login page.
- **Rendering:** the site is built with Next.js, and the server returns full HTML with the links in it. Plain HTTP requests are enough; no headless browser is needed.
- **No sitemap:** `/sitemap.xml` returns 404. Pages must be found by following links, plus an optional URL list exported from the CMS.
- **Languages:** English under `/en`, Dhivehi under `/dv`.
- **Entry points:** the `/en` home page has only about 9 links (`/services`, `/en/about`, `/en/roadmap`, `/en/privacy`, `/en/terms`, `/apps/support/my-support`). Most content is reached through `/services` and the organisation pages.
- **robots.txt:** allows all crawlers by default and blocks only named AI-training bots.

**Constraints**

- Runs on macOS, Windows or Linux with Python 3.12 and `cloudflared` installed.
- Uses the person's own Cloudflare Access login, so it must be gentle on the site and easy to identify in logs.
- All data stays on the person's computer.

## Functional requirements

| ID | Requirement | Priority |
| --- | --- | --- |
| F1 | `linkcheck login` signs in through `cloudflared access login`; every request then sends the `cf-access-token` header | Must |
| F2 | Crawl starts from `/en`, `/dv`, `/services`, `/`, plus an optional CMS URL list file | Must |
| F3 | Normalises URLs: `www.gov.mv` host, no `#fragment`, no trailing `/`, no `utm_*`/`fbclid`/`gclid` | Must |
| F4 | Follows only HTML pages on gov.mv; never crawls `/_next/`, `/api/`, `/apps/`, files or logout URLs (still checks them as links) | Must |
| F5 | Extracts `a[href]`, `img[src]`, `iframe`, `source`, `video`, `embed`, `object`, with link text, `aria-label`, `target`, `rel` | Must |
| F6 | Checks each unique target URL once per run and attaches the result to every page that uses it | Must |
| F7 | HEAD first, falls back to GET on 403/405; follows redirects manually and records the full chain | Must |
| F8 | Records each page's element IDs so `#anchor` links can be verified | Should |
| F9 | Applies the detection rules and writes issues with type, severity and owning organisation | Must |
| F10 | Maps page URLs to organisations by path prefix, with overrides in `config.yaml` | Must |
| F11 | Ignore list (URL patterns or domains) for known false positives | Must |
| F12 | `--limit N` for quick tests; `--recheck` re-checks only previously failing targets | Should |
| F13 | Resumes an interrupted run from the database instead of starting over | Should |
| F14 | Detects an expired Access token (redirect to the Cloudflare login), stops cleanly and asks the person to log in again | Must |
| F15 | Optional weekly schedule through cron (macOS/Linux) or Task Scheduler (Windows) | Could |

## Detection rules

Each rule produces one issue type. Severity decides the order teams work in: High means a citizen hits a dead end or lands somewhere wrong.

| Rule | Category | Check | Severity |
| --- | --- | --- | --- |
| `http_error` | Broken | Target returns 4xx or 5xx | High |
| `unreachable` | Broken | DNS failure, connection refused, timeout after 1 retry, SSL error | High |
| `soft_404` | Broken | Status 200 but the title or main text says "not found" | High |
| `broken_asset` | Broken | Image, PDF or other file returns an error | High |
| `missing_anchor` | Broken | `#id` not present on the target page | Medium |
| `redirect_loop` | Broken | Loop, or more than 5 redirects | High |
| `staging_link` | Bad | Host is `cms.onegov.mv`, `cms.one.gov.mv`, localhost, or a preview host from config | High |
| `hijacked_domain` | Bad | External link now redirects to an unrelated domain | High |
| `legacy_site` | Bad | Host is on the list of old ministry domains | Medium |
| `wrong_language` | Bad | `/en` page links into `/dv` content, or the reverse | Medium |
| `private_doc` | Bad | Google Drive/Docs link redirects to a sign-in page | Medium |
| `invalid_href` | Bad | Empty `href`, `javascript:`, malformed `mailto:` or `tel:` | Medium |
| `insecure_link` | Bad | `http://` link | Low |
| `redirect_chain` | Bad | 2 or more redirects; link should point to the final URL | Low |
| `generic_text` | Accessibility | Empty link text or "click here", "read more" (plus Dhivehi phrases listed in config) with no `aria-label` | Low |
| `unsafe_blank` | Accessibility | `target=_blank` without `rel=noopener` | Low |

Rules, domain lists and severities live in `config.yaml`, so the team can tune them without changing code.

## Reports and outputs

Every run writes three outputs to the project folder, all generated from the same SQLite database.

| Output | File | Contents |
| --- | --- | --- |
| Issue workbook | `reports/<date>.xlsx` | Summary sheet (counts by organisation, type, severity), an All issues sheet, and one sheet per organisation |
| Interactive report | `reports/<date>.html` | Single offline page with filters for organisation, type, severity and status (new, open, fixed) |
| Raw export | `reports/<date>.csv` | One row per issue, for sorting or importing elsewhere |

**Columns in every issue row:** organisation · source page · link URL · link text · issue type · severity · HTTP status · final URL · redirect count · status (new / open / fixed) · first seen · last seen.

**Terminal summary** after each run: pages crawled, links checked, issues by severity, and the change since the last run (for example "14 new, 31 fixed, 102 still open").

**Commands**

```
linkcheck login                  # Cloudflare Access login
linkcheck crawl --limit 50       # quick test
linkcheck crawl                  # full run
linkcheck crawl --recheck        # re-check last run's failures only
linkcheck report                 # xlsx + html + csv
linkcheck diff --since last      # new / fixed / still open
```

## Non-functional requirements

| Area | Requirement |
| --- | --- |
| Politeness | At most 3 concurrent requests to gov.mv, at least 200 ms between requests; at most 1 request per second to any external domain |
| Identification | User agent `govmv-linkcheck/1.0 (+contact email)` so infra can recognise the traffic |
| Timeouts | 30 s per request, 1 retry with backoff; honour `Retry-After` on 429/503 |
| Safety | GET and HEAD only; never submits forms; never follows logout links |
| Security | Access token read from `cloudflared` at runtime, never written to disk, logs or reports |
| Performance | A full crawl of up to 10,000 pages finishes in under 2 hours on a laptop |
| Reliability | A crash or closed laptop loses at most the in-flight requests; the run resumes from the database |
| Accuracy | False-positive rate under 5% of reported High issues after the ignore list is tuned |
| Portability | Works on macOS, Windows and Linux; one `pip install` plus `cloudflared` |
| Privacy | No data leaves the computer; reports contain only public page URLs and link text |

## Technical design

A single Python package. Pages are crawled and parsed first; every unique link target is then checked once and scored by the rules.

&#91;embedded content: crawl pipeline · 8 stages, 1 loop\]

**Stack:** Python 3.12 · httpx (async HTTP) · selectolax (HTML parsing) · SQLite · Typer (CLI) · openpyxl (xlsx) · pytest · `cloudflared` for login.

**Modules**

| Module | Responsibility |
| --- | --- |
| `auth.py` | Gets the Access token from `cloudflared`; detects expiry |
| `frontier.py` | URL normalisation, queue, dedupe, crawl/skip decisions |
| `crawler.py` | Fetches pages with rate limits; stores status, title, language, element IDs |
| `extract.py` | Pulls links and assets with text, aria-label, target, rel |
| `checker.py` | Checks unique targets; HEAD/GET fallback; redirect chains; per-host throttling |
| `rules.py` | Turns results into issues using `config.yaml` |
| `orgs.py` | Maps a page URL to its organisation |
| `report.py` | Writes xlsx, html and csv; computes the diff with the previous run |
| `db.py` | Schema, queries, resume state |

**Data model (SQLite)**

| Table | Key columns |
| --- | --- |
| `runs` | id, started, finished, pages, issues |
| `pages` | url, run\_id, status, final\_url, lang, org, title, ids |
| `links` | run\_id, source\_url, target\_url, raw\_href, tag, text, aria\_label, rel, target |
| `targets` | run\_id, url, status, final\_url, redirect\_chain, error, response\_ms |
| `issues` | run\_id, source\_url, target\_url, rule, severity, org, status |

An issue's identity is source page + target URL + rule. Comparing identities between runs gives new, open and fixed.

## Success metrics

The first full crawl sets the baseline; targets are measured against it.

| Metric | Target |
| --- | --- |
| Pages reached vs pages published in the CMS | 95% or more |
| High-severity issues open | Down 80% within 6 weeks of the first report |
| Staging and legacy-site links | Zero before each migration batch goes live |
| Median time from detection to fix (High) | Under 7 days |
| False positives among High issues | Under 5% |
| Full crawl duration | Under 2 hours |
| Organisations receiving their own report | Every organisation with at least one issue |

## Milestones

One person can build v1 in about two weeks. The first report goes to the team at the end of week 1.

&#91;embedded content: build roadmap · 5 phases over 2 weeks\]

**Later (after v1):** a link check when a page is published in the CMS, and a `sitemap.xml` for gov.mv so crawls and search engines reach every page.

## Risks and open questions

| Risk | Impact | Mitigation |
| --- | --- | --- |
| Cloudflare bot rules block or challenge the crawler | Crawl stops partway | Tell TradeNet before the first run; low rate; clear user agent; ask for a WAF exception if needed |
| Access token expires during a long crawl | Partial results | Detect the login redirect, stop cleanly, resume after `linkcheck login` |
| Crawling with a personal login is questioned by infra or security | Tool cannot be used | Agree the approach with TradeNet up front; move to a service token if they prefer |
| External sites block HEAD or bots and look broken | False positives | GET fallback, browser-like Accept headers, ignore list, retry before flagging |
| Pages not linked from anywhere are never found | Incomplete coverage | Seed with a URL list exported from the CMS |
| Soft-404 detection misfires on pages that mention "not found" | False positives | Match the site's real 404 template, not just the words |
| Reports go unread by ministries | Problems stay open | One short sheet per organisation, High issues first |
