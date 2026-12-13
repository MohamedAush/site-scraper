"""The linkcheck command."""
from __future__ import annotations

import asyncio
import sys
from collections import Counter
from pathlib import Path
from typing import List, Optional

import typer

from . import report
from . import db as store
from .config import SEVERITIES, Config, ConfigError
from .crawler import prepare, run_crawl
from .fetch import LoginRequired, SiteBlocked

app = typer.Typer(add_completion=False, no_args_is_help=True, pretty_exceptions_enable=False,
                  help="Finds broken and bad links on www.gov.mv.")
state = {}
SITE = typer.Option(None, "--site", help="Only this ministry's site, by its code, e.g. mec. Can be repeated.")


def fail(message, code=1):
    typer.echo(message, err=True)
    raise typer.Exit(code)


@app.callback()
def options(config: Optional[Path] = typer.Option(None, help="Settings file. Default: config.yaml in this folder, "
                                                             "then the one that came with linkcheck.")):
    try:
        state["cfg"] = Config.load(config)
    except ConfigError as e:
        fail(str(e))


def site_codes(values):
    try:
        return state["cfg"].ministry_codes(values or [])
    except ConfigError as e:
        fail(str(e))


def finished_run(db):
    run = store.last_finished(db)
    if not run:
        fail("No finished run yet. Run: linkcheck crawl")
    return run


def summary(db, run, sites=()):
    issues = report.load_issues(db, run["id"], state["cfg"], sites)
    active = [i for i in issues if i["status"] != "fixed"]
    severity, status = Counter(i["severity"] for i in active), Counter(i["status"] for i in issues)
    typer.echo(f"\nLast run: {report.describe_mode(run)}, {run['pages']} pages read, {run['targets']} unique links found")
    typer.echo("Issues: " + ", ".join(f"{severity[s]} {s}" for s in SEVERITIES))
    typer.echo(f"Since the last run: {status['new']} new, {status['fixed']} fixed, {status['open']} still open")


@app.command("sites")
def list_sites():
    """List the ministry codes to use with --site."""
    for code, name in sorted(state["cfg"].ministries.items()):
        typer.echo(f"{code:<6}{name}")


@app.command()
def crawl(site: Optional[List[str]] = SITE,
          limit: Optional[int] = typer.Option(None, min=1, help="Stop after this many pages."),
          recheck: bool = typer.Option(False, "--recheck", help="Only re-check what failed in the last run."),
          urls: Optional[Path] = typer.Option(None, exists=True, dir_okay=False,
                                              help="File with extra pages to visit, one URL per line."),
          fresh: bool = typer.Option(False, "--fresh", help="Start over instead of resuming an interrupted run.")):
    """Crawl the site, check every link and write the reports."""
    cfg = state["cfg"]
    sites = site_codes(site)
    if recheck and (limit or urls):
        fail("--recheck cannot be combined with --limit or --urls.")
    if not cfg.http.get("contact"):
        typer.echo("Tip: set http.contact in config.yaml so infra can see who runs this crawler.", err=True)
    again = "linkcheck crawl" + "".join(f" --site {s}" for s in sites) + (" --recheck" if recheck else f" --limit {limit}" if limit else "")
    try:
        db = store.connect(cfg.database)
        run = prepare(db, cfg, "recheck" if recheck else "crawl", limit, urls, fresh, typer.echo, sites)
        run = asyncio.run(run_crawl(db, run, cfg, log=typer.echo))
    except ValueError as e:
        fail(str(e))
    except LoginRequired:
        fail(f"\n{cfg.host} now asks for a login, and linkcheck only reads public pages. Progress is saved.\n"
             f"When the site is public again, continue with: {again}", 2)
    except SiteBlocked as e:
        fail(f"\n{e}\nProgress is saved. To continue: {again}", 2)
    except KeyboardInterrupt:
        fail(f"\nStopped. Progress is saved. To continue: {again}", 130)
    summary(db, run, sites)
    for path in report.write_reports(db, run, cfg, sites):
        typer.echo(f"  {path}")


@app.command("report")
def write_report(site: Optional[List[str]] = SITE):
    """Write the reports again from saved results, for everything or for one ministry."""
    sites = site_codes(site)
    db = store.connect(state["cfg"].database)
    run = finished_run(db)
    summary(db, run, sites)
    for path in report.write_reports(db, run, state["cfg"], sites):
        typer.echo(f"  {path}")


@app.command()
def diff(site: Optional[List[str]] = SITE,
         since: str = typer.Option("last", help="'last' for the run before, or a run number."),
         show: int = typer.Option(20, min=0, help="How many issues to list in each group.")):
    """Show what is new, fixed and still open."""
    sites = site_codes(site)
    db = store.connect(state["cfg"].database)
    run = finished_run(db)
    if since == "last":
        base = store.last_finished(db, before=run)
    else:
        base = store.get_run(db, int(since)) if since.isdigit() else None
    if not base or not base["finished"] or base["id"] == run["id"]:
        known = [str(r["id"]) for r in db.execute("SELECT id FROM runs WHERE finished IS NOT NULL ORDER BY id")]
        fail(f"No earlier run to compare with. Finished runs: {', '.join(known)}")
    new, fixed, still = report.compare(db, base["id"], run["id"], state["cfg"], sites)
    typer.echo(f"Run {run['id']} ({run['finished'][:10]}) compared with run {base['id']} ({base['finished'][:10]}): "
               f"{len(new)} new, {len(fixed)} fixed, {len(still)} still open")
    for name, issues in (("New", new), ("Fixed", fixed), ("Still open", still)):
        if issues and show:
            typer.echo(f"\n{name}")
            for i in issues[:show]:
                typer.echo(f"  [{i['severity']}] {i['rule']}: {i['target_url']}\n      on {i['source_url']}")
            if len(issues) > show:
                typer.echo(f"  … and {len(issues) - show} more")


def main():
    for stream in (sys.stdout, sys.stderr):
        # Windows consoles may not use UTF-8, and URLs can contain Dhivehi
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    app()
