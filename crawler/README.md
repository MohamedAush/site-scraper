# linkcheck

Finds broken and bad links on www.gov.mv and reports them by organisation. It reads only the
public pages, needs no login, and keeps everything it collects on your own computer.

## Setup

Needs Python 3.9 or newer.

```bash
cd crawler
python3 -m venv .venv
.venv/bin/pip install -e .
```

On Windows, use `python` for `python3` and `.venv\Scripts\` for `.venv/bin/`.

Before the first full crawl:

1. Tell TradeNet, and set `http.contact` in [config.yaml](config.yaml) to a team email. It is added to the user agent
   so they can recognise the traffic.
2. Check the settings marked `REVIEW` in config.yaml: old ministry domains and Dhivehi phrases.

## Commands

Run these from this folder, as `.venv/bin/linkcheck`, or activate the virtual environment first.

```bash
linkcheck crawl --limit 50       # quick test
linkcheck crawl                  # full run, then writes the reports
linkcheck sites                  # list the ministry codes
linkcheck crawl --site mec       # one ministry only
linkcheck crawl --urls cms.csv   # also visit pages listed in a CMS export (URL in the first column)
linkcheck crawl --recheck        # re-check the last run's failures
linkcheck report                 # write the reports again
linkcheck diff --since last      # new, fixed and still open; or --since <run number>
```

If a run is interrupted, run the same `crawl` command again and it continues where it stopped.
Add `--fresh` to start over.

## One ministry at a time

`linkcheck crawl --site mec` reads only that ministry's pages, in English and Dhivehi, and checks every link on them,
including links to other sites. Its reports have the code in the name, e.g. `reports/<date>-mec.xlsx`.

- Repeat the option for more than one: `--site mec --site mae`.
- It works with `--limit`, `--recheck`, `--urls` and `--fresh`, and with `report` and `diff`. After a full crawl,
  `linkcheck report --site mec` writes that ministry's files without crawling again.
- Issues on other ministries' pages are left as they were. `linkcheck report` without `--site` covers everything known.
- Codes come from `orgs.names` in config.yaml. Add new ministries there.

## Reports

Each run writes `reports/<date>.xlsx` (a summary, all issues, and a sheet per organisation), `.html` (one offline page
with filters) and `.csv`. A second run on the same day replaces that day's files.

An issue is one problem with one link on one page, so a broken footer link counts once for every page that shows it.

- **new**: not in the previous run.
- **open**: still there. This includes issues on pages that a `--limit`, `--site` or `--recheck` run did not read, or that failed
  to load.
- **fixed**: the page was read again and the problem is gone, or a full crawl no longer finds the page.

## Good to know

- **Re-check** reads the pages that had High or Medium issues again, because the usual fix is to change the link. Low
  issues on other pages stay open until the next full crawl.
- **Blocked external sites**: 403, 429 and 999 from external sites are reported as Low, because these sites often
  refuse automated checks but work in a browser.
- **Never opened**: logout links, staging hosts and private network addresses. Staging links are reported without
  opening them.
- **Dead hosts**: after three failures in a row on one external host, its other links are reported as unreachable
  without being tried. The details column says so.
- **False positives**: add a domain or URL pattern to `ignore` in config.yaml. To silence a whole rule, set it to
  `off`.

## Weekly run

macOS or Linux, Sundays at 9:00 (`crontab -e`).

```
0 9 * * 0 cd "/path/to/crawler" && .venv/bin/linkcheck crawl >> crawl.log 2>&1
```

Windows:

```
schtasks /create /tn linkcheck /sc weekly /d SUN /st 09:00 /tr "cmd /c cd /d C:\path\to\crawler && .venv\Scripts\linkcheck crawl"
```

## Tests

```bash
.venv/bin/pip install -e ".[dev]"
.venv/bin/pytest
```

The tests use a simulated site and never contact gov.mv.
