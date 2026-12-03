"""Checks for analyze.py: the survival curve, designation decoding, then T-5.1 on a hand-built history.

Run from the project folder:
    .venv\\Scripts\\python.exe -m unittest discover tests -v
"""
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import date

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT = os.path.dirname(HERE)
sys.path.insert(0, PROJECT)

import analyze  # noqa: E402  (needs the project folder on sys.path first)
import detect_changes  # noqa: E402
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


class KaplanMeierTest(unittest.TestCase):

    def test_hand_computed_curve(self):
        # 5 at risk: one removed at day 1 (4/5 left), one still listed at day 2
        # leaves, two of the remaining 3 removed at day 3 (4/5 * 1/3)
        curve = analyze.kaplan_meier([(1, True), (2, False), (3, True), (3, True), (5, False)])
        self.assertEqual([t for t, _ in curve], [0, 1, 3, 5])
        self.assertAlmostEqual(analyze.survival_at(curve, 2), 0.8)
        self.assertAlmostEqual(analyze.survival_at(curve, 4), 0.8 / 3)
        self.assertEqual(analyze.median_time(curve), 3)

    def test_nothing_is_known_past_the_longest_time(self):
        curve = analyze.kaplan_meier([(1, True), (5, False)])
        self.assertAlmostEqual(analyze.survival_at(curve, 5), 0.5)
        self.assertIsNone(analyze.survival_at(curve, 6))

    def test_no_removals_means_no_median(self):
        curve = analyze.kaplan_meier([(10, False), (20, False)])
        self.assertEqual(analyze.survival_at(curve, 15), 1.0)
        self.assertIsNone(analyze.median_time(curve))

    def test_matches_a_plain_count_when_nothing_is_censored_early(self):
        durations = [(d, True) for d in (2, 4, 4, 9, 30)] + [(400, False)] * 5
        self.assertAlmostEqual(analyze.share_removed(analyze.kaplan_meier(durations), 10), 40)

    def test_ranges_read_from_fastest_to_slowest(self):
        def median_range(fast, slow):
            return analyze.median_range(analyze.kaplan_meier([(slow, True)]),
                                        analyze.kaplan_meier([(fast, True)]))
        self.assertEqual(median_range(4, 19), "4-19 d")
        self.assertEqual(median_range(19, 19.2), "19 d")
        self.assertEqual(median_range(400, 1000), "400 d - 2.7 yr")
        self.assertEqual(median_range(1000, 1100), "2.7-3.0 yr")
        slow = analyze.kaplan_meier([(19, True), (40, False)])
        fast = analyze.kaplan_meier([(4, True), (40, False)])
        self.assertEqual(analyze.removed_within(slow, fast, 10), "0-50%")
        self.assertEqual(analyze.removed_within(slow, fast, 30), "50%")
        self.assertEqual(analyze.removed_within(slow, fast, 41), "-")


class DesignationTest(unittest.TestCase):

    def test_half_month_bounds(self):
        self.assertEqual(analyze.half_month("2026 TB8"), (date(2026, 10, 1), date(2026, 10, 15)))
        self.assertEqual(analyze.half_month("2021 BA12"), (date(2021, 1, 16), date(2021, 1, 31)))
        self.assertEqual(analyze.half_month("2026 YA"), (date(2026, 12, 16), date(2026, 12, 31)))
        self.assertEqual(analyze.half_month("2028 DA"), (date(2028, 2, 16), date(2028, 2, 29)))
        self.assertEqual(analyze.half_month("2027 DA"), (date(2027, 2, 16), date(2027, 2, 28)))
        self.assertIsNone(analyze.half_month("99942"))
        self.assertIsNone(analyze.half_month("P/2003 KV2"))

    def test_numbered_objects_keep_their_designation_in_fullname(self):
        self.assertEqual(analyze.designation_of("2026 TB8", "(2026 TB8)"), "2026 TB8")
        self.assertEqual(analyze.designation_of("101955", "101955 Bennu (1999 RQ36)"), "1999 RQ36")
        self.assertIsNone(analyze.designation_of("99942", None))

    def test_agrees_with_the_outcomes_view_for_every_half_month(self):
        # The view decodes designations in SQL; the two must never drift apart
        removed = [(f"2024 {letter}A", "2025-01-01 00:00:00") for letter in analyze.HALF_MONTHS]
        conn = sqlite3.connect(":memory:")
        try:
            conn.executescript(snapshot.SCHEMA)
            detect_changes.detect_changes(conn, lambda message: None)
            conn.executemany("INSERT INTO sentry_removed VALUES (?, ?, 1)", removed)
            for des, discovered in conn.execute("SELECT des, discovered FROM sentry_removal_outcomes"):
                self.assertEqual(discovered, analyze.half_month(des)[0].isoformat(), des)
        finally:
            conn.close()


class CollapseTest(unittest.TestCase):
    """T-5.1 on a hand-built history.

    2026 TB1 enters on 10-14, its ip falls 100x, and it is removed on 10-17.
    2026 TC enters on 10-18 and its ip rises. 700001 is numbered and found
    through its fullname. 2026 TA had a removal that JPL took back.
    """

    STAYING = [("2010 AB", "(2010 AB)", 1e-06), ("2026 TA", "(2026 TA)", 1e-05),
               ("700001", "700001 Someone (2015 CD)", 1e-07)]
    RUNS = [
        ("2026-10-13T00:00:00+00:00", []),
        ("2026-10-14T00:00:00+00:00", [("2026 TB1", "(2026 TB1)", 1e-06)]),
        ("2026-10-16T00:00:00+00:00", [("2026 TB1", "(2026 TB1)", 1e-08)]),
        ("2026-10-18T00:00:00+00:00", [("2026 TC", "(2026 TC)", 2e-07)]),
        ("2026-10-20T00:00:00+00:00", [("2026 TC", "(2026 TC)", 5e-07)]),
    ]
    REMOVED = [
        ("2026 TB1", "2026-10-17 12:00:00"),
        ("2005 AA", "2005-01-20 00:00:00"),    # found Jan 1-15, so 4 to 19 days
        ("2010 AC", "2021-07-29 23:17:27"),    # the 2021 reprocessing
        ("1999 AN10", "2003-01-01 00:00:00"),  # found before Sentry: left out
        ("99942", "2021-02-21 08:22:28"),      # no provisional designation: left out
        ("2026 TA", "2026-10-12 00:00:00"),    # taken back: 2026 TA is listed
    ]

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.db = os.path.join(cls.tmp, "history.db")
        build_history(cls.db, cls.STAYING, cls.RUNS, cls.REMOVED)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        self.conn = analyze.connect_read_only(self.db)

    def tearDown(self):
        self.conn.close()

    def test_population_outcomes(self):
        population = analyze.discovery_population(self.conn)
        self.assertEqual({k: v[2] for k, v in population.items()}, {
            "2005 AA": "removed", "2026 TB1": "removed", "2010 AC": "reprocessed",
            "2010 AB": "listed", "2026 TA": "listed", "2015 CD": "listed", "2026 TC": "listed",
        })

    def test_half_month_gives_the_slowest_and_fastest_time(self):
        population = {"2005 AA": analyze.discovery_population(self.conn)["2005 AA"]}
        self.assertEqual(analyze.discovery_durations(population, False), [(19.0, True)])
        self.assertEqual(analyze.discovery_durations(population, True), [(4.0, True)])

    def test_reprocessing_counts_as_still_listed_unless_asked(self):
        population = {"2010 AC": analyze.discovery_population(self.conn)["2010 AC"]}
        self.assertFalse(analyze.discovery_durations(population, False)[0][1])
        self.assertTrue(analyze.discovery_durations(population, False, count_reprocessed=True)[0][1])

    def test_entries_while_watching(self):
        entries = analyze.entries_while_watching(self.conn)
        self.assertEqual([(e[0], e[2], e[3], e[4], e[5]) for e in entries], [
            ("2026 TB1", 1.0, "fell 10x or more", "removed", 3.5),
            ("2026 TC", 2.0, "rose", "listed", 2.0),
        ])

    def test_database_is_opened_read_only(self):
        with self.assertRaises(sqlite3.OperationalError):
            self.conn.execute("DELETE FROM sentry_removed")

    def test_command_line(self):
        result = subprocess.run([sys.executable, os.path.join(PROJECT, "analyze.py"), "--db", self.db, "collapse"],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("7 objects: 2 removed, 4 still listed, 1 dropped", result.stdout)
        self.assertIn("2002-2006          1        1   4-19 d", result.stdout)
        self.assertIn("2 entered: 1 removed, 1 still listed.", result.stdout)
        bad = subprocess.run([sys.executable, os.path.join(PROJECT, "analyze.py"), "--db", self.db, "nope"],
                             capture_output=True, text=True)
        self.assertEqual(bad.returncode, 2)


class SizesTest(unittest.TestCase):
    """T-5.6 on CollapseTest's history plus SBDB sizes for four of its seven objects."""

    SBDB = {
        "signature": {"version": "1.0"},
        "fields": list(fetch_sbdb.FIELDS),
        "count": 4,
        "data": [
            ["2005 AA", "(2005 AA)", "20.0", "30", 40, "2005-01-02", "2005-03-01"],
            ["700001", "700001 Someone (2015 CD)", "25.0", "900", 80, "2015-02-01", "2017-08-01"],
            ["2026 TB1", "(2026 TB1)", "27.0", "3", 12, "2026-10-12", "2026-10-15"],
            ["2010 AB", "(2010 AB)", "29.0", "4", 10, "2010-01-02", "2010-01-06"],
        ],
    }

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.db = os.path.join(cls.tmp, "history.db")
        build_history(cls.db, CollapseTest.STAYING, CollapseTest.RUNS, CollapseTest.REMOVED)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_says_when_sbdb_is_missing_then_matches_by_designation(self):
        conn = analyze.connect_read_only(self.db)
        try:
            self.assertIsNone(analyze.sbdb_h(conn))
            self.assertIn("No SBDB data in this database yet: run fetch_sbdb.py first.",
                          analyze.report_sizes(conn))
        finally:
            conn.close()
        conn = sqlite3.connect(self.db)
        with conn:
            conn.executescript(fetch_sbdb.SCHEMA)
            run_id = snapshot.record_run(conn, fetch_sbdb.SOURCE, self.SBDB, "2026-12-03T00:00:00+00:00")
            fetch_sbdb.store_sbdb(conn, run_id, self.SBDB)
        conn.close()
        conn = analyze.connect_read_only(self.db)
        try:
            self.assertEqual(analyze.sbdb_h(conn), {"2005 AA": 20.0, "2015 CD": 25.0, "2026 TB1": 27.0, "2010 AB": 29.0})
            lines = analyze.report_sizes(conn)
        finally:
            conn.close()
        self.assertIn("4 of 7 Sentry objects found since 2002 have an H in SBDB's NEO", lines)
        self.assertIn("  2002-2006          1      20.0     20.0       -", lines)
        self.assertIn("  H < 24            - (1)         - (0)         - (0)         - (0)         - (0)", lines)


class CollapsePointTest(unittest.TestCase):

    def test_collapse_is_a_tenth_of_the_highest_so_far(self):
        self.assertEqual(analyze.collapse_index([1, 0.5, 0.2, 0.09]), 3)
        self.assertEqual(analyze.collapse_index([1, 3, 0.3]), 2)
        self.assertIsNone(analyze.collapse_index([1, 2, 1.5]))
        self.assertEqual(analyze.collapse_index([1e-06, 0.0]), 1)

    def test_rise_thresholds(self):
        self.assertFalse(analyze.rose(1.0, 1))
        self.assertTrue(analyze.rose(1.01, 1))
        self.assertFalse(analyze.rose(1.99, 2))
        self.assertTrue(analyze.rose(2.0, 2))


class RiseBeforeFallTest(unittest.TestCase):
    """T-5.2 on a hand-built history, one object per case.

    2026 TA rises 3x and is removed. 2026 TB falls 100x. 2026 TC rises 1.5x,
    then falls 30x. 2026 TD rises 4x and stays. 2026 TF is removed after one
    sighting. 2010 AB never changes.
    """

    STAYING = [("2010 AB", "(2010 AB)", 1e-06)]
    RUNS = [
        ("2026-10-13T00:00:00+00:00", [("2026 TA", "(2026 TA)", 1e-07), ("2026 TB", "(2026 TB)", 1e-05),
                                       ("2026 TC", "(2026 TC)", 1e-06), ("2026 TD", "(2026 TD)", 1e-08),
                                       ("2026 TF", "(2026 TF)", 1e-06)]),
        ("2026-10-14T00:00:00+00:00", [("2026 TA", "(2026 TA)", 3e-07), ("2026 TB", "(2026 TB)", 1e-05),
                                       ("2026 TC", "(2026 TC)", 1.5e-06), ("2026 TD", "(2026 TD)", 2e-08)]),
        ("2026-10-15T00:00:00+00:00", [("2026 TA", "(2026 TA)", 3e-07), ("2026 TB", "(2026 TB)", 1e-07),
                                       ("2026 TC", "(2026 TC)", 5e-08), ("2026 TD", "(2026 TD)", 4e-08)]),
        ("2026-10-16T00:00:00+00:00", [("2026 TB", "(2026 TB)", 1e-07),
                                       ("2026 TC", "(2026 TC)", 5e-08), ("2026 TD", "(2026 TD)", 4e-08)]),
    ]
    REMOVED = [("2026 TA", "2026-10-15 18:00:00"), ("2026 TF", "2026-10-13 20:00:00")]

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.db = os.path.join(cls.tmp, "history.db")
        build_history(cls.db, cls.STAYING, cls.RUNS, cls.REMOVED)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        self.conn = analyze.connect_read_only(self.db)

    def tearDown(self):
        self.conn.close()

    def test_paths_skip_repeats_and_end_at_removal(self):
        paths = analyze.ip_paths(self.conn)
        self.assertEqual([ip for _, ip in paths["2026 TA"]], [1e-07, 3e-07, 0.0])
        self.assertEqual(paths["2026 TA"][-1][0], analyze.parse_utc("2026-10-15 18:00:00"))
        self.assertEqual([ip for _, ip in paths["2026 TF"]], [1e-06, 0.0])
        self.assertEqual([ip for _, ip in paths["2010 AB"]], [1e-06])

    def test_report(self):
        lines = analyze.report_rise_before_fall(self.conn)
        self.assertIn("6 objects seen; 5 had their ip change or were removed (2 removed).", lines)
        self.assertIn("4 collapsed. Before collapsing, ip had risen above its first value:", lines)
        self.assertIn("  by any amount     2 of 4", lines)
        self.assertIn("  2x or more        1 of 4", lines)
        self.assertIn("  10x or more       0 of 4", lines)
        self.assertIn("Rose 2x or more without collapsing (yet): 1.", lines)
        # first sighting 10-13 -> peak 10-14: 1 day; peak -> removal 10-15 18:00: 1.75 days
        self.assertIn("  2026 TA        1.0e-07   3.0e-07   3.0x  removed                1d      2d", lines)


class FeatureHelpersTest(unittest.TestCase):

    def test_last_obs_dates(self):
        self.assertEqual(analyze.parse_obs_date("2026-10-14"), date(2026, 10, 14))
        self.assertEqual(analyze.parse_obs_date("2020-10-3.80160"), date(2020, 10, 3))

    def test_quartiles(self):
        self.assertEqual(analyze.quartiles([5, 1, 3, 2, 4]), (2, 3, 4))
        self.assertEqual(analyze.quartiles([7]), (7, 7, 7))
        self.assertIsNone(analyze.quartiles([]))

    def test_auc(self):
        self.assertEqual(analyze.auc([3, 4], [1, 2]), 1.0)
        self.assertEqual(analyze.auc([1, 2], [3, 4]), 0.0)
        self.assertEqual(analyze.auc([1, 3], [2]), 0.5)
        self.assertEqual(analyze.auc([1], [1]), 0.5)
        self.assertIsNone(analyze.auc([], [1]))


class ResidentsTest(unittest.TestCase):
    """T-5.3 on a hand-built history, one object per group.

    2026 TA is removed a day after our first run (quick). 2019 XY is removed
    years after discovery (later). 2026 TD stays (young). 2010 AB stays (resident).
    """

    STAYING = [("2010 AB", "(2010 AB)", 1e-06)]
    RUNS = [
        ("2026-10-13T00:00:00+00:00", [("2026 TA", "(2026 TA)", 1e-08), ("2019 XY", "(2019 XY)", 1e-05),
                                       ("2026 TD", "(2026 TD)", 1e-06)]),
        ("2026-10-14T12:00:00+00:00", [("2019 XY", "(2019 XY)", 1e-05), ("2026 TD", "(2026 TD)", 1e-06)]),
        ("2026-10-16T00:00:00+00:00", [("2026 TD", "(2026 TD)", 1e-06)]),
    ]
    REMOVED = [("2026 TA", "2026-10-14 06:00:00"), ("2019 XY", "2026-10-15 00:00:00")]
    # des -> (h, n_imp, last_obs, arc_days, n_obs, radar observations)
    FEATURES = {
        "2026 TA": (25.0, 1, "2026-10-12", 1.5, 12, 0),
        "2019 XY": (26.0, 3, "2026-08-1.5", 2500.0, 60, 0),
        "2026 TD": (27.0, 7, "2026-10-10", 4.0, 30, 0),
        "2010 AB": (28.0, 5, "2012-01-05", 6.0, 25, 2),
    }

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.db = os.path.join(cls.tmp, "history.db")
        build_history(cls.db, cls.STAYING, cls.RUNS, cls.REMOVED)
        conn = sqlite3.connect(cls.db)
        with conn:
            for des, (h, n_imp, last_obs, arc_days, n_obs, radar) in cls.FEATURES.items():
                conn.execute("UPDATE sentry_snapshot SET h = ?, n_imp = ?, last_obs = ? WHERE des = ?",
                             (h, n_imp, last_obs, des))
                conn.execute("INSERT INTO sentry_details (run_id, des, arc_days, n_obs, n_del, n_dop) "
                             "VALUES (1, ?, ?, ?, ?, 0)", (des, arc_days, n_obs, radar))
        conn.close()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        self.conn = analyze.connect_read_only(self.db)

    def tearDown(self):
        self.conn.close()

    def test_each_object_lands_in_its_group(self):
        groups = analyze.resident_groups(self.conn)
        self.assertEqual({name: [f["fullname"] for f in members] for name, members in groups.items()}, {
            "quick": ["(2026 TA)"], "later": ["(2019 XY)"], "young": ["(2026 TD)"], "resident": ["(2010 AB)"],
        })

    def test_features_come_from_the_last_snapshot_before_removal(self):
        quick = analyze.resident_groups(self.conn)["quick"][0]
        # last snapshot 2026-10-13 00:00, last observation 2026-10-12
        self.assertEqual(quick["obs_age"], 1.0)
        self.assertEqual((quick["h"], quick["arc_days"], quick["radar"]), (25.0, 1.5, 0.0))
        resident = analyze.resident_groups(self.conn)["resident"][0]
        self.assertEqual((resident["radar"], resident["discovered"]), (1.0, date(2010, 1, 1)))

    def test_report(self):
        lines = analyze.report_residents(self.conn)
        self.assertIn("  H, magnitude (higher = smaller)        25.0      26.0      27.0      28.0   0.00", lines)
        self.assertIn("  2007-2011          1      28.0       6.0 d       100%", lines)
        self.assertTrue(any(line.startswith("  Strongest of the rest: H, magnitude") for line in lines), lines)


if __name__ == "__main__":
    unittest.main()
