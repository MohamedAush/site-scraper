"""Writes the workbook, the offline HTML page and the CSV, and compares runs."""
from __future__ import annotations

import csv
import json
import re
from collections import Counter
from pathlib import Path

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from .config import SEVERITIES
from .db import sites_of

COLUMNS = [  # heading, field, width
    ("Organisation", "org", 26), ("Source page", "source_url", 50), ("Link URL", "target_url", 50),
    ("Link text", "link_text", 30), ("Issue type", "rule", 17), ("Severity", "severity", 10),
    ("Details", "detail", 34), ("HTTP status", "http_status", 12), ("Final URL", "final_url", 50),
    ("Redirect count", "redirects", 14), ("Status", "status", 9), ("First seen", "first_seen", 21),
    ("Last seen", "last_seen", 21)]
STATUSES = ["new", "open", "fixed"]
MAX_ROWS = 1_000_000  # an Excel sheet holds 1,048,576
HEADER = PatternFill("solid", fgColor="1F3A4D")


def load_issues(db, run_id, cfg=None, sites=()):
    """Worst first; fixed issues last. With `sites`, only issues on those ministries' pages."""
    rows = [dict(r) for r in db.execute(
        "SELECT * FROM issues WHERE run_id = ? ORDER BY status = 'fixed', "
        "CASE severity WHEN 'High' THEN 0 WHEN 'Medium' THEN 1 ELSE 2 END, org, rule, target_url, source_url",
        (run_id,))]
    return [r for r in rows if cfg.in_scope(r["source_url"], sites)] if sites else rows


def write_reports(db, run, cfg, sites=()):
    """One set of files for everything known, or for the given ministries only."""
    issues = load_issues(db, run["id"], cfg, sites)
    cfg.reports.mkdir(parents=True, exist_ok=True)
    name = "-".join([run["finished"][:10], *sites])
    title = "gov.mv link report" + (": " + ", ".join(cfg.ministries[s] for s in sites) if sites else "")
    paths = [cfg.reports / (name + s) for s in (".xlsx", ".html", ".csv")]
    write_xlsx(paths[0], run, issues, title)
    write_html(paths[1], run, issues, title)
    write_csv(paths[2], issues)
    return paths


def write_csv(path, issues):
    def safe(value):
        # Stops Excel from running page content as a formula
        return "'" + value if isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t", "\r")) else value

    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow([c[0] for c in COLUMNS])
        writer.writerows([safe(i[c[1]]) for c in COLUMNS] for i in issues)


def _cell(sheet, value, **style):
    if isinstance(value, str):
        value = ILLEGAL_CHARACTERS_RE.sub("", value)[:32000]
    cell = WriteOnlyCell(sheet, value)
    if isinstance(value, str):
        cell.data_type = "s"  # never a formula
    for name, setting in style.items():
        setattr(cell, name, setting)
    return cell


def _heading(sheet, names):
    sheet.append([_cell(sheet, n, font=Font(bold=True, color="FFFFFF"), fill=HEADER,
                        alignment=Alignment(vertical="center")) for n in names])


def _issue_sheet(book, title, issues):
    sheet = book.create_sheet(title)
    sheet.freeze_panes = "A2"
    for number, (_, _, width) in enumerate(COLUMNS, 1):
        sheet.column_dimensions[get_column_letter(number)].width = width
    shown = issues[:MAX_ROWS]
    sheet.auto_filter.ref = f"A1:{get_column_letter(len(COLUMNS))}{len(shown) + 1}"
    _heading(sheet, [c[0] for c in COLUMNS])
    for issue in shown:
        sheet.append([_cell(sheet, issue[c[1]]) for c in COLUMNS])
    if len(issues) > MAX_ROWS:
        sheet.append([f"{len(issues) - MAX_ROWS} more rows do not fit in Excel. See the CSV file."])


def _sheet_name(org, used):
    clean = re.sub(r"[\[\]:*?/\\]", " ", ILLEGAL_CHARACTERS_RE.sub("", org)).strip(" '")[:31] or "Organisation"
    name, number = clean, 2
    while name.lower() in used:
        suffix = f" ({number})"
        name, number = clean[:31 - len(suffix)] + suffix, number + 1
    used.add(name.lower())
    return name


def write_xlsx(path, run, issues, title):
    book = Workbook(write_only=True)
    active = [i for i in issues if i["status"] != "fixed"]
    status = Counter(i["status"] for i in issues)
    by_org = {}
    for issue in issues:
        by_org.setdefault(issue["org"], []).append(issue)

    sheet = book.create_sheet("Summary")
    for letter, width in zip("ABCDEFG", (34, 12, 12, 12, 12, 12, 12)):
        sheet.column_dimensions[letter].width = width
    bold = Font(bold=True)
    sheet.append([_cell(sheet, title, font=Font(bold=True, size=14))])
    for label, value in (("Last run finished (UTC)", run["finished"]), ("Last run", describe_mode(run)),
                         ("Pages read", run["pages"]), ("Unique links found", run["targets"]),
                         ("Links with an open problem", len({i["target_url"] for i in active}))):
        sheet.append([label, value])
    sheet.append([])
    sheet.append([_cell(sheet, "By organisation", font=bold)])
    _heading(sheet, ["Organisation", *SEVERITIES, "Total open", "of which new", "Fixed"])
    count = Counter((i["org"], i["severity"]) for i in active)
    order = sorted(by_org, key=lambda o: ([-count[o, s] for s in SEVERITIES], o))
    for org in order:
        statuses = Counter(i["status"] for i in by_org[org])
        sheet.append([_cell(sheet, org), *(count[org, s] for s in SEVERITIES),
                      statuses["new"] + statuses["open"], statuses["new"], statuses["fixed"]])
    total = Counter(i["severity"] for i in active)
    sheet.append([_cell(sheet, v, font=bold) for v in (
        "Total", *(total[s] for s in SEVERITIES), len(active), status["new"], status["fixed"])])
    sheet.append([])
    sheet.append([_cell(sheet, "By issue type", font=bold)])
    _heading(sheet, ["Issue type", *SEVERITIES, "Total open"])
    types = Counter((i["rule"], i["severity"]) for i in active)
    for rule, number in Counter(i["rule"] for i in active).most_common():
        sheet.append([rule, *(types[rule, s] for s in SEVERITIES), number])

    _issue_sheet(book, "All issues", issues)
    used = {"summary", "all issues", "history"}  # Excel reserves "History"
    for org in order:
        _issue_sheet(book, _sheet_name(org, used), by_org[org])
    book.save(path)


def write_html(path, run, issues, title):
    fields = [c[1] for c in COLUMNS]
    data = {
        "title": title,
        "columns": [[c[0], c[1]] for c in COLUMNS], "rows": [[i[f] for f in fields] for i in issues],
        "severities": SEVERITIES, "statuses": STATUSES,
        "info": f"Last run: {describe_mode(run)}, finished {run['finished'][:16].replace('T', ' ')} UTC · "
                f"{run['pages']} pages read · {run['targets']} unique links found"}
    # "<" is escaped so page content cannot close the script element
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    template = (Path(__file__).parent / "report.html").read_text(encoding="utf-8")
    path.write_text(template.replace("__DATA__", payload), encoding="utf-8")


def describe_mode(run):
    sites = sites_of(run)
    scope = f" of {', '.join(sites)}" if sites else ""
    if run["mode"] == "recheck":
        return "Re-check" + scope
    return f"Limited crawl{scope} ({run['page_limit']} pages)" if run["page_limit"] else "Full crawl" + scope


def compare(db, base_id, run_id, cfg=None, sites=()):
    """(new, fixed, still open) between any two finished runs."""
    def open_issues(number):
        return {(i["source_url"], i["target_url"], i["rule"]): i
                for i in load_issues(db, number, cfg, sites) if i["status"] != "fixed"}

    base, current = open_issues(base_id), open_issues(run_id)
    return ([i for k, i in current.items() if k not in base], [i for k, i in base.items() if k not in current],
            [i for k, i in current.items() if k in base])
