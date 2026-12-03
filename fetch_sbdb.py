"""
One-off copy of JPL's Small-Body Database (SBDB) entries for every near-Earth asteroid.

Sentry's removed list gives only a designation and a removal date, and JPL serves
no Sentry details for removed objects. SBDB still holds every object after Sentry
drops it, so one request (sbdb_query.api, about 43,000 asteroids, ~5 MB) gives
each one's absolute magnitude H, a stand-in for size. The other fields describe
today's orbit, after whatever observations removed an object from Sentry, so
only H is fair to compare with what Sentry knew at the time.

Stored like the daily feeds: the response verbatim in runs (source "sbdb_neo")
and typed rows in sbdb_objects. It isn't part of the daily job because the
catalog changes slowly and the response is large; run it again to refresh.

Usage:
  python fetch_sbdb.py --db test.db           # try it on a scratch copy first
  python fetch_sbdb.py                        # into neo_risk.db
  python fetch_sbdb.py --from-file sbdb.json  # a saved response instead of calling JPL
"""

import argparse
import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

import requests

import snapshot

SOURCE = "sbdb_neo"
ENDPOINT = "sbdb_query.api"
# The fields are named, and rows are read by name, so JPL changing their order
# can't shift values into the wrong column
FIELDS = ("pdes", "full_name", "H", "data_arc", "n_obs_used", "first_obs", "last_obs")
PARAMS = {"fields": ",".join(FIELDS), "sb-group": "neo", "sb-kind": "a"}
TIMEOUT_S = 180  # one large response, not the daily feeds' small ones

SCHEMA = """
CREATE TABLE IF NOT EXISTS sbdb_objects (
    run_id     INTEGER NOT NULL REFERENCES runs(run_id),
    pdes       TEXT NOT NULL,         -- primary designation: the number once numbered, else provisional
    full_name  TEXT,                  -- e.g. "433 Eros (A898 PA)" or "(2026 TB8)"
    h          REAL,                  -- absolute magnitude (higher = smaller)
    arc_days   REAL,                  -- observation arc today, days
    n_obs      INTEGER,               -- observations used in today's orbit
    first_obs  TEXT,                  -- first observation used, UTC date
    last_obs   TEXT,                  -- last observation used, UTC date
    PRIMARY KEY (run_id, pdes)
);
"""


def store_sbdb(conn, run_id, payload):
    """One sbdb_objects row per asteroid. Returns the row count."""
    index = {name: i for i, name in enumerate(payload["fields"])}
    rows = []
    for record in payload["data"]:
        value = {name: record[index[name]] for name in FIELDS}
        rows.append((run_id, value["pdes"], (value["full_name"] or "").strip() or None,
                     snapshot.to_float(value["H"]), snapshot.to_float(value["data_arc"]),
                     snapshot.to_int(value["n_obs_used"]), value["first_obs"], value["last_obs"]))
    conn.executemany("INSERT INTO sbdb_objects VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
    return len(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--db", default="neo_risk.db")
    parser.add_argument("--from-file", help="load a saved sbdb_query.api response instead of calling JPL")
    args = parser.parse_args()

    if args.from_file:
        payload = json.loads(Path(args.from_file).read_text())
    else:
        response = requests.get(f"{snapshot.API_BASE}/{ENDPOINT}", params=PARAMS, timeout=TIMEOUT_S)
        response.raise_for_status()
        payload = response.json()
    fetched_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    conn = sqlite3.connect(args.db)
    try:
        conn.executescript(snapshot.SCHEMA + SCHEMA)
        # One transaction: the raw response and its rows land together or not at all
        with conn:
            run_id = snapshot.record_run(conn, SOURCE, payload, fetched_at)
            count = store_sbdb(conn, run_id, payload)
    finally:
        conn.close()
    print(f"{SOURCE}: run {run_id}, {count} rows stored")
    sys.exit(0)


if __name__ == "__main__":
    main()
