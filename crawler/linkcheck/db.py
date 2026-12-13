"""SQLite storage. Everything a run learns is saved as it happens, so a run can resume."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY, mode TEXT NOT NULL, page_limit INTEGER, started TEXT NOT NULL, finished TEXT,
  partial INTEGER NOT NULL DEFAULT 0, pages INTEGER, targets INTEGER, issues INTEGER,
  sites TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS frontier (
  run_id INTEGER, url TEXT, done INTEGER NOT NULL DEFAULT 0, UNIQUE (run_id, url));
CREATE TABLE IF NOT EXISTS pages (
  run_id INTEGER, url TEXT, status INTEGER, final_url TEXT, lang TEXT, org TEXT, title TEXT,
  parsed INTEGER NOT NULL, PRIMARY KEY (run_id, url)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS links (
  run_id INTEGER, source_url TEXT, target_url TEXT, raw_href TEXT, tag TEXT, text TEXT, aria_label TEXT,
  rel TEXT, target TEXT, hreflang TEXT);
CREATE INDEX IF NOT EXISTS links_target ON links (run_id, target_url);
CREATE TABLE IF NOT EXISTS targets (
  run_id INTEGER, url TEXT, status INTEGER, final_url TEXT, redirect_chain TEXT, error TEXT, response_ms INTEGER,
  content_type TEXT, soft_404 INTEGER NOT NULL DEFAULT 0, ids TEXT, PRIMARY KEY (run_id, url)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS issues (
  run_id INTEGER, source_url TEXT, target_url TEXT, rule TEXT, severity TEXT, org TEXT, status TEXT,
  link_text TEXT, http_status INTEGER, final_url TEXT, redirects INTEGER, detail TEXT,
  first_seen TEXT, last_seen TEXT, PRIMARY KEY (run_id, source_url, target_url, rule)) WITHOUT ROWID;
"""


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def insert(db, table, row, verb="INSERT"):
    db.execute(f"{verb} INTO {table} ({','.join(row)}) VALUES ({','.join('?' * len(row))})", list(row.values()))


def connect(path):
    db = sqlite3.connect(str(path))
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    db.executescript(SCHEMA)
    if "sites" not in [c["name"] for c in db.execute("PRAGMA table_info(runs)")]:  # made by an older version
        db.execute("ALTER TABLE runs ADD COLUMN sites TEXT NOT NULL DEFAULT ''")
    return db


def last_finished(db, before=None):
    """The latest finished run, or the one that finished before the given run did."""
    if before is None or before["finished"] is None:
        return db.execute("SELECT * FROM runs WHERE finished IS NOT NULL ORDER BY finished DESC, id DESC").fetchone()
    return db.execute("SELECT * FROM runs WHERE finished IS NOT NULL AND id != ? AND (finished, id) < (?, ?) "
                      "ORDER BY finished DESC, id DESC", (before["id"], before["finished"], before["id"])).fetchone()


def sites_of(run):
    """Codes of the ministries a run was restricted to; empty for the whole of gov.mv."""
    return run["sites"].split(",") if run["sites"] else []


def resumable(db, mode, limit, sites, hours):
    oldest = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")
    return db.execute("SELECT * FROM runs WHERE finished IS NULL AND mode = ? AND page_limit IS ? AND sites = ? AND started > ? "
                      "ORDER BY id DESC", (mode, limit, ",".join(sites), oldest)).fetchone()


def start_run(db, mode, limit, sites):
    with db:
        run = db.execute("INSERT INTO runs (mode, page_limit, sites, started) VALUES (?, ?, ?, ?)",
                         (mode, limit, ",".join(sites), now()))
    return get_run(db, run.lastrowid)


def get_run(db, run_id):
    return db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()


def enqueue(db, run_id, urls):
    db.executemany("INSERT OR IGNORE INTO frontier (run_id, url) VALUES (?, ?)", [(run_id, u) for u in urls])


def prune(db):
    """Keeps page and link data for the last two finished runs. Issues are kept for good."""
    keep = [r["id"] for r in db.execute(
        "SELECT id FROM runs WHERE finished IS NOT NULL ORDER BY finished DESC, id DESC LIMIT 2")]
    marks = ",".join("?" * len(keep))
    with db:
        for table in ("frontier", "pages", "links", "targets"):
            db.execute(f"DELETE FROM {table} WHERE run_id IN "
                       f"(SELECT id FROM runs WHERE finished IS NOT NULL AND id NOT IN ({marks}))", keep)
