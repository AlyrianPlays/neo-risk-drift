"""Checks for predict.py on a hand-built history.

Run from the project folder:
    .venv\\Scripts\\python.exe -m unittest discover tests -v
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import date

from history import PROJECT, add_sbdb, build_history

import analyze  # noqa: E402  (history puts the project folder on sys.path)
import predict  # noqa: E402


class LabelTest(unittest.TestCase):
    """One object per labeling case; the latest run is 2026-10-20."""

    RUNS = [("2026-10-20T00:00:00+00:00", [("2010 AB", "(2010 AB)", 1e-06), ("2026 TA", "(2026 TA)", 1e-06)])]
    REMOVED = [
        ("2005 AA", "2005-01-20 00:00:00"),  # found Jan 1-15, removed by day 19: label 1
        ("2005 BB", "2006-06-01 00:00:00"),  # removed after a year and more: label 0
        ("2020 NA", "2020-08-01 00:00:00"),  # found Jul 1-15 2020: 90 days end before the rewrite
        ("2020 SA", "2021-01-05 00:00:00"),  # found Sep 1-15 2020: 90 days overlap the rewrite
        ("2021 AC", "2021-03-01 00:00:00"),  # inside the rewritten span
        ("2021 RA", "2021-09-20 00:00:00"),  # found from 2021-09-01, after the rewrite: label 1
        ("2015 XX", "2015-12-20 00:00:00"),  # not in SBDB
    ]
    SBDB = [(des, f"({des})", "25.0") for des in
            ("2005 AA", "2005 BB", "2020 NA", "2020 SA", "2021 AC", "2021 RA", "2010 AB", "2026 TA")]

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.db = os.path.join(cls.tmp, "history.db")
        build_history(cls.db, [], cls.RUNS, cls.REMOVED)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def run_predict(self):
        return subprocess.run([sys.executable, os.path.join(PROJECT, "predict.py"), "--db", self.db],
                              capture_output=True, text=True)

    def test_labels_and_reasons_for_leaving_out(self):
        # Runs first so the "no SBDB" check sees the database before add_sbdb
        result = self.run_predict()
        self.assertEqual(result.returncode, 1)
        self.assertIn("run fetch_sbdb.py first", result.stderr)

        add_sbdb(self.db, self.SBDB)
        conn = analyze.connect_read_only(self.db)
        try:
            rows, skipped = predict.labeled_objects(conn)
        finally:
            conn.close()
        self.assertEqual({r["designation"]: r["label"] for r in rows},
                         {"2005 AA": 1, "2005 BB": 0, "2010 AB": 0, "2020 NA": 1, "2021 RA": 1})
        self.assertEqual(skipped, {"no H in SBDB": 1, "removal dates rewritten": 2, "too recent to know": 1})
        self.assertEqual([r["discovered"] for r in rows if r["designation"] == "2005 BB"], [date(2005, 1, 16)])

        result = self.run_predict()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("5 labeled objects, 3 removed in time (60%).", result.stdout)


def row(discovered, label=0, h=25.0):
    return {"designation": str(discovered), "discovered": discovered, "h": h, "label": label}


class SplitTest(unittest.TestCase):

    def test_outcomes_decided_in_the_test_period_are_held_back(self):
        rows = [row(date(2021, 1, 1)), row(date(2021, 10, 2)), row(date(2021, 10, 3)),
                row(date(2021, 12, 31)), row(date(2022, 1, 1)), row(date(2025, 6, 1))]
        train, test, held = predict.time_split(rows, test_from=date(2022, 1, 1), horizon=90)
        self.assertEqual([r["discovered"] for r in train], [date(2021, 1, 1), date(2021, 10, 2)])
        self.assertEqual([r["discovered"] for r in held], [date(2021, 10, 3), date(2021, 12, 31)])
        self.assertEqual([r["discovered"] for r in test], [date(2022, 1, 1), date(2025, 6, 1)])

    def test_report(self):
        lines = predict.report_split([row(date(2010, 1, 1), 1, 20.0), row(date(2011, 1, 1), 0, 22.0)],
                                     [row(date(2023, 1, 1), 0, 28.0)], [])
        self.assertIn("  train         2        1    50%      21.0", lines)
        self.assertIn("  test          1        0     0%      28.0", lines)


class BaselineTest(unittest.TestCase):

    def test_brier(self):
        rows = [row(None, 1), row(None, 0)]
        self.assertEqual(predict.brier([1.0, 0.0], rows), 0.0)
        self.assertEqual(predict.brier([0.5, 0.5], rows), 0.25)
        self.assertAlmostEqual(predict.brier([0.9, 0.9], rows), (0.01 + 0.81) / 2)

    def test_size_baseline_uses_training_rates_per_bin(self):
        train = [row(None, 1, 22.0), row(None, 1, 23.0), row(None, 0, 23.5), row(None, 0, 29.0)]
        rates = predict.fit_size_baseline(train)
        self.assertEqual(rates, {"H < 24": 2 / 3, "H 28+": 0.0})
        # a bin the training set never saw falls back to the given rate
        self.assertEqual(predict.predict_size_baseline(rates, [row(None, 0, 25.0), row(None, 0, 30.0)], 0.5),
                         [0.5, 0.0])

    def test_report_shows_skill_against_the_base_rate(self):
        train = [row(None, 1, 22.0), row(None, 0, 29.0)]
        test = [row(None, 1, 22.5), row(None, 0, 28.5)]
        lines = predict.report_baselines(train, test)
        self.assertIn("  training base rate (50%)              0.250       -", lines)
        self.assertIn("  removal rate by size (baseline)       0.000    1.00", lines)


if __name__ == "__main__":
    unittest.main()
