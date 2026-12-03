"""Hand-built databases for the analysis and prediction tests (not a test module itself)."""
import os
import sqlite3
import sys

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT)

import detect_changes  # noqa: E402  (needs the project folder on sys.path first)
import fetch_sbdb  # noqa: E402
import snapshot  # noqa: E402


def build_history(path, staying, runs, removed):
    """A database of Sentry runs [(fetched_at, [(des, fullname, ip)])], each also holding staying, plus removals."""
    conn = sqlite3.connect(path)
    conn.executescript(snapshot.SCHEMA)
    with conn:
        for fetched_at, extra in runs:
            rows = staying + extra
            run_id = conn.execute(
                "INSERT INTO runs (source, fetched_at, record_count, raw_json) "
                "VALUES ('sentry_summary', ?, ?, '{}')", (fetched_at, len(rows))).lastrowid
            conn.executemany("INSERT INTO sentry_snapshot (run_id, des, fullname, ip) VALUES (?, ?, ?, ?)",
                             [(run_id,) + row for row in rows])
        conn.executemany("INSERT INTO sentry_removed VALUES (?, ?, 1)", removed)
    detect_changes.detect_changes(conn, lambda message: None)
    conn.close()


def add_sbdb(path, records):
    """Store an SBDB response holding records [(pdes, full_name, H)], as fetch_sbdb.py would."""
    payload = {
        "signature": {"version": "1.0"},
        "fields": list(fetch_sbdb.FIELDS),
        "count": len(records),
        "data": [[pdes, full_name, h, None, None, None, None] for pdes, full_name, h in records],
    }
    conn = sqlite3.connect(path)
    with conn:
        conn.executescript(fetch_sbdb.SCHEMA)
        run_id = snapshot.record_run(conn, fetch_sbdb.SOURCE, payload, "2026-12-03T00:00:00+00:00")
        fetch_sbdb.store_sbdb(conn, run_id, payload)
    conn.close()
