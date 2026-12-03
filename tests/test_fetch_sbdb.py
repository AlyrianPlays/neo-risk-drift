"""Checks for fetch_sbdb.py, run on saved responses and a throwaway database.

Run from the project folder:
    .venv\\Scripts\\python.exe -m unittest discover tests -v
"""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT = os.path.dirname(HERE)

# The shape sbdb_query.api returns, with the fields in a different order than
# requested, so the test proves rows are read by field name
PAYLOAD = {
    "signature": {"source": "NASA/JPL SBDB (Small-Body DataBase) Query API", "version": "1.0"},
    "fields": ["full_name", "pdes", "H", "data_arc", "n_obs_used", "first_obs", "last_obs"],
    "count": 2,
    "data": [
        ["101955 Bennu (1999 RQ36)", "101955", "20.21", "7693", 554, "1999-09-11", "2020-10-03"],
        ["       (2026 TB8)", "2026 TB8", "23.88", None, 66, "2026-10-05", "2026-10-25"],
    ],
}


class FetchSbdbTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = os.path.join(self.tmp, "test.db")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_fetch(self, payload):
        path = os.path.join(self.tmp, "sbdb.json")
        with open(path, "w") as f:
            json.dump(payload, f)
        return subprocess.run([sys.executable, os.path.join(PROJECT, "fetch_sbdb.py"),
                               "--db", self.db, "--from-file", path], capture_output=True, text=True)

    def query(self, sql):
        conn = sqlite3.connect(self.db)
        try:
            return conn.execute(sql).fetchall()
        finally:
            conn.close()

    def test_raw_and_typed_rows(self):
        result = self.run_fetch(PAYLOAD)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("sbdb_neo: run 1, 2 rows stored", result.stdout)
        self.assertEqual(self.query("SELECT source, api_version, record_count FROM runs"), [("sbdb_neo", "1.0", 2)])
        self.assertEqual(json.loads(self.query("SELECT raw_json FROM runs")[0][0]), PAYLOAD)
        self.assertEqual(self.query("SELECT pdes, full_name, h, arc_days, n_obs FROM sbdb_objects ORDER BY pdes"), [
            ("101955", "101955 Bennu (1999 RQ36)", 20.21, 7693.0, 554),
            ("2026 TB8", "(2026 TB8)", 23.88, None, 66),
        ])

    def test_a_bad_response_stores_nothing(self):
        broken = dict(PAYLOAD, fields=[f for f in PAYLOAD["fields"] if f != "H"])
        result = self.run_fetch(broken)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.query("SELECT COUNT(*) FROM runs"), [(0,)])
        self.assertEqual(self.query("SELECT COUNT(*) FROM sbdb_objects"), [(0,)])


if __name__ == "__main__":
    unittest.main()
