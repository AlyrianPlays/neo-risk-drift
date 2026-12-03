"""
Analyses of how JPL's impact-risk estimates evolve (Phase 5).

Each analysis answers one question from the plan and prints a plain-text
report. The database is opened read-only (SQLite mode=ro), so running an
analysis can never change the history it reads.

  - collapse   how quickly impact-risk estimates collapse after discovery (T-5.1)
  - rise       how often risk rises before it falls (T-5.2)
  - residents  what distinguishes quick removals from long-term residents (T-5.3)
  - sizes      did quick removal become rarer because Sentry lists smaller objects? (T-5.6,
               needs fetch_sbdb.py to have run)

Usage:
  python analyze.py                  # every analysis, on neo_risk.db
  python analyze.py collapse rise    # just these
  python analyze.py --db other.db    # a different database file
The analyses read the views detect_changes.py creates, so the database must
have been through snapshot.py or detect_changes.py at least once.
"""

import argparse
import re
import sqlite3
import textwrap
from datetime import date, datetime, timedelta
from itertools import groupby
from pathlib import Path

# Sentry began in 2002. For objects found earlier, the time from discovery to
# removal says more about when Sentry started than about the object.
SENTRY_START_YEAR = 2002

# "2026 TB8": the year, a letter for the half-month of discovery (A = Jan 1-15,
# B = Jan 16-31, ... Y = Dec 16-31, no I), then a letter for the order within it.
# The same rule as the sentry_removal_outcomes view in detect_changes.py.
PROVISIONAL = re.compile(r"[12][0-9]{3} [A-HJ-Y][A-HJ-Z]")
HALF_MONTHS = "ABCDEFGHJKLMNOPQRSTUVWXY"

# Removed within this many days, as rows of the report
MILESTONES = ((7, "7 days"), (30, "30 days"), (90, "90 days"), (365, "1 year"), (1826, "5 years"))

# Discovery periods: (first year, last year). Five years each, so every row has
# a few hundred objects; survey capacity grew a lot over that span.
PERIODS = ((2002, 2006), (2007, 2011), (2012, 2016), (2017, 2021), (2022, 2026))

IP_CHANGES = ("fell 10x or more", "fell", "unchanged", "rose", "rose 10x or more")

# T-5.2. A collapse is ip falling to a tenth of its highest value so far, or
# removal (the same 10x as "fell 10x or more" above). Most refits move ip by
# less than 2x (88 of the first 134), so a rise counts from 2x; the report also
# shows any rise and 10x for comparison.
COLLAPSE_FACTOR = 10
RISE_FACTORS = ((1, "by any amount"), (2, "2x or more"), (10, "10x or more"))
RISE_FACTOR = 2

# T-5.3. Quick = removed within 30 days of discovery, counted from the first day
# of the half-month so the object certainly was that quick. Resident = still
# listed a year after discovery, counted from the last day. T-5.1 shows removals
# all but stop after about 90 days, so a year-old object is settled in.
QUICK_DAYS = 30
RESIDENT_DAYS = 365

# (group, description) in report order
GROUPS = (
    ("quick", "removed within 30 days of discovery, during our snapshots"),
    ("later", "removed during our snapshots, later than that"),
    ("young", "still listed, discovered under a year ago"),
    ("resident", "still listed, discovered a year or more ago"),
)

# (label, feature, format, grows with age). Values come from an object's last
# snapshot (just before removal, or now) and its latest sentry_details row.
# Quick removals are measured days after discovery and residents years after,
# so features that grow with age mostly measure that difference and are left
# out of the ranking.
FEATURES = (
    ("H, magnitude (higher = smaller)", "h", "{:.1f}", False),
    ("impact probability", "ip", "{:.0e}", False),
    ("potential impacts", "n_imp", "{:.0f}", False),
    ("radar observations (share)", "radar", "{:.0%}", False),
    ("observation arc, days *", "arc_days", "{:.1f}", True),
    ("observations used *", "n_obs", "{:.0f}", True),
    ("days since last observation *", "obs_age", "{:.0f}", True),
)
SHORT_ARC_DAYS = 7  # "seen for under a week" in the residents-by-period table

# T-5.6. Size bins by absolute magnitude H; 2 magnitudes is about 2.5x in diameter.
H_BINS = ((None, 24.0, "H < 24"), (24.0, 26.0, "H 24-26"), (26.0, 28.0, "H 26-28"), (28.0, None, "H 28+"))
MIN_CELL = 20  # with fewer objects, a share is mostly noise, so the cell shows "-"


def half_month(designation):
    """(first day, last day) of the discovery half-month in a provisional designation, else None."""
    if not PROVISIONAL.match(designation or ""):
        return None
    year, index = int(designation[:4]), HALF_MONTHS.index(designation[5])
    month = index // 2 + 1
    if index % 2 == 0:
        return date(year, month, 1), date(year, month, 15)
    next_month = date(year + month // 12, month % 12 + 1, 1)
    return date(year, month, 16), next_month - timedelta(days=1)


def designation_of(des, fullname):
    """The provisional designation: des itself, or the one a numbered object keeps in its fullname."""
    if PROVISIONAL.match(des):
        return des
    # "101955 Bennu (1999 RQ36)"
    found = re.search(r"\(([^)]*)\)", fullname or "")
    if found and PROVISIONAL.match(found.group(1)):
        return found.group(1)
    return None


def parse_utc(text):
    """fetched_at ("2026-10-16T14:44:55+00:00") or removed_at ("2026-10-16 14:14:42"), both UTC."""
    return datetime.fromisoformat(text[:19].replace(" ", "T"))


def days_between(start, end):
    return max(0.0, (end - start).total_seconds() / 86400)


def kaplan_meier(durations):
    """Survival curve from [(days, removed)]: [(days, share still listed)].

    An object still listed (removed False) counts as "at risk" up to its own
    time and then leaves without counting as a removal. That is how objects
    still in Sentry today take part without being treated as removed or
    dropped. The last point is the longest time observed; past it the curve
    says nothing.
    """
    curve, surviving, at_risk = [(0.0, 1.0)], 1.0, len(durations)
    for days, group in groupby(sorted(durations), key=lambda d: d[0]):
        group = list(group)
        removed = sum(1 for _, r in group if r)
        if removed:
            surviving *= 1 - removed / at_risk
            curve.append((days, surviving))
        at_risk -= len(group)
    if durations:
        curve.append((max(d for d, _ in durations), surviving))
    return curve


def survival_at(curve, days):
    """Share still listed after this many days, or None past the longest time observed."""
    if days > curve[-1][0]:
        return None
    return [s for t, s in curve if t <= days][-1]


def median_time(curve):
    """Days until half the objects were removed, or None if that never happened."""
    return next((t for t, s in curve if s <= 0.5), None)


def latest_sentry_run(conn):
    """(run_id, fetched_at) of the newest Sentry run that detect_changes.py didn't skip."""
    return conn.execute(
        "SELECT r.run_id, r.fetched_at FROM runs r JOIN detected_runs d ON d.run_id = r.run_id "
        "WHERE r.source = 'sentry_summary' AND d.status != 'skipped' "
        "ORDER BY r.run_id DESC LIMIT 1").fetchone()


def discovery_population(conn):
    """Every Sentry object found since 2002, by designation: (half-month, end time, outcome).

    outcome is "removed" (ruled out at the end time), "reprocessed" (dropped by
    JPL's 2021 catalog recomputation, T-4.2) or "listed" (still in Sentry at
    the latest run, so all we know is that it has lasted at least this long).
    """
    objects = {}
    # One row per object: its latest removal that still stands (2026 TB8 has
    # three). SQLite takes reprocessed_2021 from the row holding MAX(removed_at).
    for des, removed_at, reprocessed in conn.execute(
            "SELECT des, MAX(removed_at), reprocessed_2021 FROM sentry_removal_outcomes "
            "WHERE still_removed GROUP BY des"):
        objects[des] = (parse_utc(removed_at), "reprocessed" if reprocessed else "removed")
    latest = latest_sentry_run(conn)
    if latest:
        for des, fullname in conn.execute(
                "SELECT des, fullname FROM sentry_snapshot WHERE run_id = ?", (latest[0],)):
            key = designation_of(des, fullname)
            if key:
                objects[key] = (parse_utc(latest[1]), "listed")
    population = {}
    for key, (end, outcome) in objects.items():
        window = half_month(key)
        if window and window[0].year >= SENTRY_START_YEAR:
            population[key] = (window, end, outcome)
    return population


def discovery_durations(population, from_last_day, count_reprocessed=False):
    """[(days from discovery to the end time, removed?)].

    The designation only says which half-month an object was found in, so
    counting from its first day gives the longest possible time and counting
    from its last day the shortest. The 2021 reprocessing removed objects
    without new data, so by default those objects count as still listed up to
    that date: they had lasted that long, and what removed them wasn't data.
    """
    removals = ("removed", "reprocessed") if count_reprocessed else ("removed",)
    durations = []
    for (first, last), end, outcome in population.values():
        start = last + timedelta(days=1) if from_last_day else first
        durations.append((days_between(datetime.combine(start, datetime.min.time()), end),
                          outcome in removals))
    return durations


def curves(population, count_reprocessed=False):
    """(slow, fast) survival curves: times counted from the half-month's first and last day."""
    return (kaplan_meier(discovery_durations(population, False, count_reprocessed)),
            kaplan_meier(discovery_durations(population, True, count_reprocessed)))


def span(days):
    return f"{days / 365.25:.1f} yr" if days >= 730 else f"{days:.0f} d"


def share_removed(curve, days):
    """Percent removed within this many days, or None past the longest time observed."""
    surviving = survival_at(curve, days)
    return None if surviving is None else round(100 * (1 - surviving))


def removed_within(slow, fast, days):
    """'66-74%': share removed within this many days, as the range the half-month allows."""
    low, high = share_removed(slow, days), share_removed(fast, days)
    if low is None or high is None:
        return "-"
    return f"{low}%" if low == high else f"{low}-{high}%"


def median_range(slow, fast):
    """'4-19 d': the median time to removal, as the range the half-month allows."""
    low, high = median_time(fast), median_time(slow)
    if low is None:
        return "not reached"
    if high is None:
        return f"over {span(low)}"
    (low_value, low_unit), high_text = span(low).split(), span(high)
    if span(low) == high_text:
        return high_text
    if high_text.endswith(" " + low_unit):  # same unit: "4-19 d"
        return f"{low_value}-{high_text}"
    return f"{span(low)} - {high_text}"


def report_discovery_to_removal(conn):
    """Part A: time from discovery to removal, for every Sentry object found since 2002."""
    population = discovery_population(conn)
    if not population:
        return ["A. No Sentry objects in this database yet."]
    outcomes = [outcome for _, _, outcome in population.values()]
    slow, fast = curves(population)
    lines = [
        "A. From discovery to removal: every Sentry object found since 2002",
        f"   {len(population)} objects: {outcomes.count('removed')} removed, "
        f"{outcomes.count('listed')} still listed, {outcomes.count('reprocessed')} dropped "
        "by JPL's 2021 reprocessing.",
        "   Still-listed and reprocessed objects count as \"not removed yet\" up to their",
        "   last date (Kaplan-Meier). Times count from the discovery half-month in the",
        "   designation, so each figure is a range: discovered on its last day vs. its first.",
        "",
        "   removed within   share of objects",
    ]
    lines += [f"   {label:<16} {removed_within(slow, fast, days)}" for days, label in MILESTONES]
    lines += [f"   median           {median_range(slow, fast)}", ""]
    lines.append(f"   {'discovered':<12}{'objects':>8}{'removed':>9}   {'median':<15}"
                 f"{'in 30 d':<10}{'in 1 yr':<10}")
    for first_year, last_year in PERIODS:
        group = {k: v for k, v in population.items() if first_year <= v[0][0].year <= last_year}
        if not group:
            continue
        g_slow, g_fast = curves(group)
        removed = sum(1 for _, _, outcome in group.values() if outcome == "removed")
        lines.append(f"   {first_year}-{last_year}   {len(group):>8}{removed:>9}   "
                     f"{median_range(g_slow, g_fast):<15}{removed_within(g_slow, g_fast, 30):<10}"
                     f"{removed_within(g_slow, g_fast, 365):<10}")
    r_slow, r_fast = curves(population, count_reprocessed=True)
    lines += [
        "",
        "   Counting the 2021 reprocessing as removals instead:",
        f"   median {median_range(r_slow, r_fast)}, removed within 1 year "
        f"{removed_within(r_slow, r_fast, 365)}, within 5 years {removed_within(r_slow, r_fast, 1826)}.",
    ]
    return lines


def ip_change(first, last):
    """How ip moved from the first sighting to the last, as one of IP_CHANGES."""
    if not first or last is None:
        return None
    ratio = last / first
    if ratio <= 0.1:
        return "fell 10x or more"
    if ratio >= 10:
        return "rose 10x or more"
    if ratio == 1:
        return "unchanged"
    return "fell" if ratio < 1 else "rose"


def entries_while_watching(conn):
    """Objects that entered Sentry after our first run: [(des, first seen, lag days, ip change, outcome, days)].

    outcome is "removed", "listed" (in the latest run) or "gone" (dropped with
    no removal listed). days runs from the first sighting to the removal, the
    latest run, or the last sighting.
    """
    latest = latest_sentry_run(conn)
    if not latest:
        return []
    listed = {row[0] for row in conn.execute(
        "SELECT des FROM sentry_snapshot WHERE run_id = ?", (latest[0],))}
    entries = []
    for des, seen_at, prev_at in conn.execute(
            "SELECT e.des, r.fetched_at, p.fetched_at FROM sentry_events e "
            "JOIN runs r ON r.run_id = e.run_id "
            "JOIN detected_runs d ON d.run_id = e.run_id "
            "JOIN runs p ON p.run_id = d.prev_run_id "
            "WHERE e.event_type = 'added' ORDER BY e.run_id, e.des").fetchall():
        path = conn.execute(
            "SELECT s.ip, r.fetched_at FROM sentry_snapshot s "
            "JOIN detected_runs d ON d.run_id = s.run_id JOIN runs r ON r.run_id = s.run_id "
            "WHERE s.des = ? AND d.status != 'skipped' ORDER BY s.run_id", (des,)).fetchall()
        removed_at = conn.execute(
            "SELECT MAX(removed_at) FROM sentry_removal_outcomes WHERE des = ? AND still_removed",
            (des,)).fetchone()[0]
        if des in listed:
            outcome, end = "listed", latest[1]
        elif removed_at:
            outcome, end = "removed", removed_at
        else:
            outcome, end = "gone", path[-1][1]
        first_seen = parse_utc(seen_at)
        entries.append((des, first_seen, days_between(parse_utc(prev_at), first_seen),
                        ip_change(path[0][0], path[-1][0]), outcome,
                        days_between(first_seen, parse_utc(end))))
    return entries


def report_entries(conn):
    """Part B: objects that entered Sentry during our snapshots, and how their ip moved."""
    entries = entries_while_watching(conn)
    first_run = conn.execute(
        "SELECT MIN(fetched_at) FROM runs WHERE source = 'sentry_summary'").fetchone()[0]
    if not entries:
        return ["B. No object has entered Sentry since our first snapshot yet."]
    outcomes = [e[4] for e in entries]
    curve = kaplan_meier([(e[5], e[4] == "removed") for e in entries])
    shares = [(label, share_removed(curve, days)) for days, label in MILESTONES[:3]]
    within = ", ".join(f"{label} {'-' if share is None else str(share) + '%'}" for label, share in shares)
    median = median_time(curve)
    lags = sorted(e[2] for e in entries)
    lines = [
        f"B. Objects that entered Sentry while we watched (since {first_run[:10]})",
        f"   {len(entries)} entered: {outcomes.count('removed')} removed, "
        f"{outcomes.count('listed')} still listed"
        + (f", {outcomes.count('gone')} gone with no removal listed." if "gone" in outcomes else "."),
        f"   Removed within (from our first sighting, Kaplan-Meier): {within}.",
        f"   Median time to removal: {'not reached' if median is None else span(median)}.",
        "",
        f"   ip, last sighting vs. first   {'removed':>8}{'listed':>8}",
    ]
    for change in IP_CHANGES:
        counts = [sum(1 for e in entries if e[3] == change and e[4] == outcome)
                  for outcome in ("removed", "listed")]
        lines.append(f"   {change:<30}{counts[0]:>8}{counts[1]:>8}")
    lines += [
        "",
        "   A first sighting can be late by up to the gap since the previous run:",
        f"   median {lags[len(lags) // 2]:.1f} days, longest {lags[-1]:.1f} days.",
    ]
    return lines


def ip_paths(conn):
    """{des: [(time, ip)]}: ip at each usable run, repeats skipped, then (removed_at, 0.0) if removed.

    Repeats are skipped so each step is a refit. An object counts as removed if
    it is missing from the latest run and a removal of it still stands.
    """
    latest = latest_sentry_run(conn)
    if not latest:
        return {}
    listed = {row[0] for row in conn.execute(
        "SELECT des FROM sentry_snapshot WHERE run_id = ?", (latest[0],))}
    paths = {}
    for des, ip, fetched_at in conn.execute(
            "SELECT s.des, s.ip, r.fetched_at FROM sentry_snapshot s "
            "JOIN detected_runs d ON d.run_id = s.run_id JOIN runs r ON r.run_id = s.run_id "
            "WHERE d.status != 'skipped' AND s.ip IS NOT NULL ORDER BY s.des, s.run_id"):
        path = paths.setdefault(des, [])
        if not path or path[-1][1] != ip:
            path.append((parse_utc(fetched_at), ip))
    for des, removed_at in conn.execute(
            "SELECT des, MAX(removed_at) FROM sentry_removal_outcomes WHERE still_removed GROUP BY des"):
        if des in paths and des not in listed:
            paths[des].append((parse_utc(removed_at), 0.0))
    return paths


def collapse_index(values):
    """Index of the first ip at or below 1/COLLAPSE_FACTOR of the highest before it, else None."""
    peak = values[0]
    for i, value in enumerate(values[1:], 1):
        if value <= peak / COLLAPSE_FACTOR:
            return i
        peak = max(peak, value)
    return None


def rise_before(values, end):
    """Highest ip before index end, as a multiple of the first."""
    return max(values[:end]) / values[0]


def rose(rise, factor):
    """At least factor times the first ip; a factor of 1 means any rise at all."""
    return rise > 1 if factor == 1 else rise >= factor


def report_rise_before_fall(conn):
    """T-5.2: how often does impact risk rise before it falls?"""
    paths = ip_paths(conn)
    runs = conn.execute(
        "SELECT COUNT(*), MIN(r.fetched_at) FROM runs r JOIN detected_runs d ON d.run_id = r.run_id "
        "WHERE r.source = 'sentry_summary' AND d.status != 'skipped'").fetchone()
    moved = {des: path for des, path in paths.items() if len(path) > 1 and path[0][1] > 0}
    collapsed, rose_only = [], []
    for des, path in sorted(moved.items()):
        values = [ip for _, ip in path]
        end = collapse_index(values)
        if end is not None:
            collapsed.append((des, path, end, rise_before(values, end)))
        elif rose(rise_before(values, len(values)), RISE_FACTOR):
            rose_only.append(des)
    removed = sum(1 for path in moved.values() if path[-1][1] == 0)
    lines = [
        "T-5.2 How often does impact risk rise before it falls?",
        "",
        f"Our snapshots only ({runs[0]} usable Sentry runs since {(runs[1] or '')[:10]}): JPL keeps no",
        "history of ip, and removed objects' details are gone, so nothing before our first",
        "run can be used. Path = ip at each run, repeats skipped; removal counts as ip 0.",
        f"Collapse = ip at or below 1/{COLLAPSE_FACTOR} of its highest value so far, or removal.",
        "",
        f"{len(paths)} objects seen; {len(moved)} had their ip change or were removed ({removed} removed).",
        f"{len(collapsed)} collapsed. Before collapsing, ip had risen above its first value:",
    ]
    for factor, label in RISE_FACTORS:
        count = sum(1 for c in collapsed if rose(c[3], factor))
        lines.append(f"  {label:<14} {count:>4} of {len(collapsed)}")
    risers = [c for c in collapsed if rose(c[3], RISE_FACTOR)]
    lines += [
        f"Rose {RISE_FACTOR}x or more without collapsing (yet): {len(rose_only)}.",
        "",
    ]
    if risers:
        lines.append(f"Rose {RISE_FACTOR}x or more, then collapsed:")
        lines.append(f"  {'object':<12}{'first ip':>10}{'peak':>10}{'rise':>7}  {'then':<17}"
                     f"{'to peak':>8}{'to fall':>8}")
        for des, path, end, rise in risers:
            values = [ip for _, ip in path]
            peak_at = values.index(max(values[:end]))
            then = "removed" if path[end][1] == 0 else f"fell to {path[end][1]:.1e}"
            lines.append(
                f"  {des:<12}{values[0]:>10.1e}{values[peak_at]:>10.1e}{rise:>6.1f}x  {then:<17}"
                f"{days_between(path[0][0], path[peak_at][0]):>7.0f}d"
                f"{days_between(path[peak_at][0], path[end][0]):>7.0f}d")
        lines.append("")
    lines += [
        "Caveats: a rise and fall between two runs is invisible, and so is anything inside",
        "a gap in the runs. Objects already listed at our first run are followed from there,",
        "not from discovery. 2024 YR4, the example in the plan, left Sentry on 2026-03-05,",
        "before our first run.",
    ]
    return [line.rstrip() for line in lines]


def parse_obs_date(text):
    """last_obs as a date: "2026-10-14", or with a fractional day ("2020-10-3.80160")."""
    year, month, day = text.split("-")
    return date(int(year), int(month), int(float(day)))


def object_features(conn):
    """{des: {feature: value}} from each object's last snapshot and latest details, plus "ended" (UTC)."""
    objects = {}
    for des, fullname, h, ip, n_imp, last_obs, fetched_at in conn.execute(
            "SELECT s.des, s.fullname, s.h, s.ip, s.n_imp, s.last_obs, r.fetched_at "
            "FROM sentry_snapshot s JOIN runs r ON r.run_id = s.run_id "
            "WHERE s.run_id = (SELECT MAX(run_id) FROM sentry_snapshot WHERE des = s.des)"):
        seen = parse_utc(fetched_at)
        objects[des] = {"fullname": fullname, "h": h, "ip": ip, "n_imp": n_imp, "ended": seen,
                        "obs_age": days_between(datetime.combine(parse_obs_date(last_obs), datetime.min.time()), seen)
                        if last_obs else None}
    # Latest details JPL actually answered (error rows mean it had none)
    for des, arc_days, n_obs, radar in conn.execute(
            "SELECT des, arc_days, n_obs, n_del + n_dop FROM sentry_details d "
            "WHERE error IS NULL AND run_id = (SELECT MAX(run_id) FROM sentry_details "
            "WHERE des = d.des AND error IS NULL)"):
        if des in objects:
            objects[des].update(arc_days=arc_days, n_obs=n_obs,
                                radar=None if radar is None else float(radar > 0))
    return objects


def resident_groups(conn):
    """{group: [feature dicts]} for the GROUPS, from ip_paths and object_features."""
    paths, features = ip_paths(conn), object_features(conn)
    groups = {name: [] for name, _ in GROUPS}
    if not paths:
        return groups
    latest_at = parse_utc(latest_sentry_run(conn)[1])
    for des, path in paths.items():
        window = half_month(designation_of(des, features[des]["fullname"])) if des in features else None
        if not window:
            continue
        if path[-1][1] == 0:  # removed
            first_day = datetime.combine(window[0], datetime.min.time())
            name = "quick" if days_between(first_day, path[-1][0]) <= QUICK_DAYS else "later"
        elif features[des]["ended"] != latest_at:
            continue  # gone without a standing removal: no outcome to file it under
        else:
            last_day = datetime.combine(window[1] + timedelta(days=1), datetime.min.time())
            name = "resident" if days_between(last_day, latest_at) >= RESIDENT_DAYS else "young"
        groups[name].append(dict(features[des], discovered=window[0]))
    return groups


def quartiles(values):
    """(25th percentile, median, 75th percentile), or None without values."""
    values = sorted(values)
    if not values:
        return None
    def at(share):
        i = share * (len(values) - 1)
        low = int(i)
        return values[low] + (values[min(low + 1, len(values) - 1)] - values[low]) * (i - low)
    return at(0.25), at(0.5), at(0.75)


def auc(group, others):
    """Chance a random value from group is higher than one from others, ties counting half.

    0.5 means the feature doesn't tell the groups apart; near 0 or 1, it alone
    nearly sorts them. Unlike a difference of means, it ignores units and isn't
    pulled around by a few extreme values.
    """
    if not group or not others:
        return None
    wins = sum((a > b) + 0.5 * (a == b) for a in group for b in others)
    return wins / (len(group) * len(others))


def report_residents(conn):
    """T-5.3: what distinguishes objects removed quickly from long-term residents?"""
    groups = resident_groups(conn)
    lines = [
        "T-5.3 What distinguishes quick removals from long-term residents?",
        "",
        "Features come from our snapshots and sentry_details, and JPL serves no details",
        "for removed objects, so quick removals are only those removed during our snapshots.",
        "Values are from each object's last snapshot: just before removal, or now.",
        "",
        f"  {'group':<10}{'objects':>8}{'details':>9}",
    ]
    for name, description in GROUPS:
        with_details = sum(1 for f in groups[name] if f.get("arc_days") is not None)
        lines.append(f"  {name:<10}{len(groups[name]):>8}{with_details:>9}   {description}")
    lines += [
        "",
        f"  {'median':<33}" + "".join(f"{name:>10}" for name, _ in GROUPS) + f"{'AUC':>7}",
    ]
    ranked = []
    for label, feature, fmt, grows_with_age in FEATURES:
        values = {name: [f[feature] for f in groups[name] if f.get(feature) is not None]
                  for name, _ in GROUPS}
        cells = []
        for name, _ in GROUPS:
            q = quartiles(values[name])
            mean = sum(values[name]) / len(values[name]) if values[name] else None
            # A share is a mean of 0/1 values; a median of them says little
            shown = mean if feature == "radar" else (q[1] if q else None)
            cells.append("-" if shown is None else fmt.format(shown))
        score = auc(values["quick"], values["resident"])
        if score is not None and not grows_with_age:
            ranked.append((abs(score - 0.5), label, score))
        lines.append(f"  {label:<33}" + "".join(f"{c:>10}" for c in cells)
                     + f"{'-' if score is None else f'{score:.2f}':>7}")
    lines += [
        "",
        "  AUC: the chance a quick removal has a higher value than a resident (ties half).",
        "  0.5 = no difference; near 0 or 1 = that feature alone nearly sorts the two.",
        "  * grows with age: quick removals are measured days after discovery and",
        "    residents years after, so their AUC mostly measures that. Not ranked.",
    ] + textwrap.wrap("Strongest of the rest: " + ", ".join(
        # sorted() is stable, so ties keep the FEATURES order
        f"{label} {score:.2f}" for _, label, score in sorted(ranked, key=lambda r: -r[0])) + ".",
        width=84, initial_indent="  ", subsequent_indent="  ") + [
        "",
    ] + residents_by_period(groups["resident"]) + [
        "",
        "Caveat: the quick group is small (removals during our snapshots only), so its",
        "medians and AUCs will move as history grows.",
    ]
    return [line.rstrip() for line in lines]


def residents_by_period(residents):
    """Lines: residents per discovery period with median H, median arc and the short-arc share."""
    lines = ["Long-term residents by discovery period:",
             f"  {'discovered':<12}{'objects':>8}{'median H':>10}{'median arc':>12}"
             f"{'arc < ' + str(SHORT_ARC_DAYS) + ' d':>11}"]
    periods = ((None, SENTRY_START_YEAR - 1),) + PERIODS
    for first_year, last_year in periods:
        group = [f for f in residents
                 if (first_year is None or f["discovered"].year >= first_year)
                 and f["discovered"].year <= last_year]
        if not group:
            continue
        h, arc = quartiles([f["h"] for f in group if f["h"] is not None]), \
            quartiles([f["arc_days"] for f in group if f.get("arc_days") is not None])
        short = sum(1 for f in group if f.get("arc_days") is not None and f["arc_days"] < SHORT_ARC_DAYS)
        label = f"before {SENTRY_START_YEAR}" if first_year is None else f"{first_year}-{last_year}"
        lines.append(f"  {label:<12}{len(group):>8}{'-' if not h else f'{h[1]:.1f}':>10}"
                     f"{'-' if not arc else f'{arc[1]:.1f} d':>12}{round(100 * short / len(group)):>10}%")
    return lines


def sbdb_h(conn):
    """{provisional designation: H} from the newest fetch_sbdb.py run, or None if it hasn't run."""
    run_id = conn.execute("SELECT MAX(run_id) FROM runs WHERE source = 'sbdb_neo'").fetchone()[0]
    if run_id is None:
        return None
    sizes = {}
    for pdes, full_name, h in conn.execute(
            "SELECT pdes, full_name, h FROM sbdb_objects WHERE run_id = ?", (run_id,)):
        key = designation_of(pdes, full_name)
        if key and h is not None:
            sizes[key] = h
    return sizes


def in_bin(h, low, high):
    return (low is None or h >= low) and (high is None or h < high)


def report_sizes(conn):
    """T-5.6: did quick removal become rarer because Sentry now lists smaller objects?"""
    lines = ["T-5.6 Did quick removal become rarer because Sentry now lists smaller objects?", ""]
    sizes = sbdb_h(conn)
    if sizes is None:
        return lines + ["No SBDB data in this database yet: run fetch_sbdb.py first."]
    population = discovery_population(conn)
    h_of = {key: sizes[key] for key in population if key in sizes}
    lines += [
        f"{len(h_of)} of {len(population)} Sentry objects found since 2002 have an H in SBDB's NEO",
        "list. The rest turned out to be comets, are no longer near-Earth objects, were merged",
        "into another designation, or are gone from SBDB.",
        "",
        f"  {'discovered':<12}{'objects':>8}{'median H':>10}{'removed':>9}{'listed':>8}",
    ]
    for first_year, last_year in PERIODS:
        keys = [k for k in h_of if first_year <= population[k][0][0].year <= last_year]
        medians = []
        for outcomes in (("removed", "reprocessed", "listed"), ("removed", "reprocessed"), ("listed",)):
            q = quartiles([h_of[k] for k in keys if population[k][2] in outcomes])
            medians.append("-" if not q else f"{q[1]:.1f}")
        lines.append(f"  {first_year}-{last_year}   {len(keys):>8}{medians[0]:>10}{medians[1]:>9}{medians[2]:>8}")
    lines += [
        "  (median H of all, of those removed, and of those still listed; higher = smaller)",
        "",
        "Removed within 1 year of discovery (Kaplan-Meier, as in T-5.1), with object counts:",
        f"  {'':<9}" + "".join(f"{f'{a}-{b}':>14}" for a, b in PERIODS),
    ]
    for low, high, label in H_BINS:
        cells = []
        for first_year, last_year in PERIODS:
            group = {k: population[k] for k in h_of
                     if in_bin(h_of[k], low, high) and first_year <= population[k][0][0].year <= last_year}
            if len(group) < MIN_CELL:
                cells.append(f"- ({len(group)})")
                continue
            slow, fast = curves(group)
            cells.append(f"{removed_within(slow, fast, 365)} ({len(group)})")
        lines.append(f"  {label:<9}" + "".join(f"{c:>14}" for c in cells))
    lines += [
        "",
        "If a row falls from left to right too, smaller objects alone don't explain the drop.",
        "H is today's value from SBDB; it changes little once an object is designated.",
    ]
    return [line.rstrip() for line in lines]


def report_collapse(conn):
    """T-5.1: how quickly do impact-risk estimates collapse after discovery?"""
    lines = (["T-5.1 How quickly does impact risk collapse after discovery?", ""]
             + report_discovery_to_removal(conn) + [""] + report_entries(conn))
    return [line.rstrip() for line in lines]


# analysis name -> report function (conn -> list of lines)
ANALYSES = {
    "collapse": report_collapse,
    "rise": report_rise_before_fall,
    "residents": report_residents,
    "sizes": report_sizes,
}


def connect_read_only(path):
    if not Path(path).is_file():
        raise SystemExit(f"No database at {path}")
    # mode=ro: an analysis can read the history but never change it
    return sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("analyses", nargs="*", metavar="analysis",
                        help="one or more of: " + ", ".join(ANALYSES) + " (default: all)")
    parser.add_argument("--db", default="neo_risk.db")
    args = parser.parse_args()
    unknown = [name for name in args.analyses if name not in ANALYSES]
    if unknown:
        parser.error("unknown analysis: " + ", ".join(unknown))

    conn = connect_read_only(args.db)
    try:
        for name in args.analyses or ANALYSES:
            print("\n".join(ANALYSES[name](conn)))
            print()
    finally:
        conn.close()


if __name__ == "__main__":
    main()
