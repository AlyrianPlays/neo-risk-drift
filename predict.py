"""
Prediction (Phase 6): the probability that an object is removed from Sentry soon after discovery.

Target (D10, decided in T-6.1): removed within 90 days of the first day of the
discovery half-month in the object's designation. Every Sentry object since
2002 is an example: JPL's removed list says which ones were removed and when,
and the current list says which ones lasted. Features have to be known for all
of them, which today means size (H, from JPL's SBDB, see fetch_sbdb.py) and
discovery date; impact probability and observation arc at listing exist only
for objects that entered Sentry during our own snapshots.

The database is opened read-only, like analyze.py.

Usage:
  python predict.py                  # data set summary and evaluation, on neo_risk.db
  python predict.py --db other.db    # a different database file
Needs fetch_sbdb.py to have run on the database.
"""

import argparse
from datetime import date, datetime, timedelta

import analyze

# T-6.1. After about 90 days, removals all but stop (T-5.1), so 90 days captures
# nearly every quick removal. At 30 days, 233 labels would depend on which day
# of its half-month an object was found; at 90 days, 12.
HORIZON_DAYS = 90

# JPL rewrote removal dates from 2020-10-15 to 2021-08-31 while it recomputed its
# catalog (T-4.2, reprocessed_2021 in detect_changes.py). An object whose first
# HORIZON_DAYS overlap that span has no trustworthy label, so it is left out.
REWRITTEN = (date(2020, 10, 15), date(2021, 9, 1))

# T-6.2. Train on objects found before 2022 and test on those found since. The
# test objects are the newest and smallest (T-5.6), the population a model would
# actually face, so the split checks that it carries over in time.
TEST_FROM = date(2022, 1, 1)


def labeled_objects(conn, horizon=HORIZON_DAYS):
    """Examples for the model, and why the others were left out.

    Returns (rows, skipped). rows are {"designation", "discovered", "h",
    "label"} with label 1 if the object was removed within horizon days of the
    half-month's first day and 0 if it was still listed (or not yet removed)
    after that. skipped counts objects left out, by reason.
    """
    population = analyze.discovery_population(conn)
    sizes = analyze.sbdb_h(conn) or {}
    rows, skipped = [], {"no H in SBDB": 0, "removal dates rewritten": 0, "too recent to know": 0}
    for key, ((first, _), end, outcome) in sorted(population.items()):
        deadline = datetime.combine(first, datetime.min.time()) + timedelta(days=horizon)
        if key not in sizes:
            skipped["no H in SBDB"] += 1
        elif first < REWRITTEN[1] and deadline.date() >= REWRITTEN[0]:
            skipped["removal dates rewritten"] += 1
        elif outcome == "removed" and end <= deadline:
            rows.append({"designation": key, "discovered": first, "h": sizes[key], "label": 1})
        elif end > deadline:
            rows.append({"designation": key, "discovered": first, "h": sizes[key], "label": 0})
        else:
            skipped["too recent to know"] += 1
    return rows, skipped


def rate(rows):
    return sum(r["label"] for r in rows) / len(rows) if rows else None


def time_split(rows, test_from=TEST_FROM, horizon=HORIZON_DAYS):
    """(train, test, held back) by discovery date.

    An object found within horizon days before test_from has its outcome
    decided inside the test period, so it goes in neither set. Training on it
    would let the model learn from test-period outcomes (an embargo, in
    forecasting terms).
    """
    train, test, held = [], [], []
    for row in rows:
        if row["discovered"] >= test_from:
            test.append(row)
        elif row["discovered"] + timedelta(days=horizon) < test_from:
            train.append(row)
        else:
            held.append(row)
    return train, test, held


def size_bin(h):
    """The analyze.H_BINS label an H falls in."""
    return next(label for low, high, label in analyze.H_BINS if analyze.in_bin(h, low, high))


def fit_size_baseline(train):
    """T-6.3 baseline: {size bin: share removed in time} in the training set.

    The plan suggested removal rate by observation arc, but the arc an object
    had when it was listed isn't known for past objects (SBDB's arc is today's,
    after the observations that removed it). Size is the simple baseline the
    data allows, and T-5.6 shows it carries most of the signal.
    """
    groups = {}
    for row in train:
        groups.setdefault(size_bin(row["h"]), []).append(row["label"])
    return {label: sum(labels) / len(labels) for label, labels in groups.items()}


def predict_size_baseline(rates, rows, fallback):
    """The training rate of each row's size bin, or fallback for a bin training never saw."""
    return [rates.get(size_bin(row["h"]), fallback) for row in rows]


def brier(probabilities, rows):
    """Mean squared gap between predicted probability and outcome (0 or 1).

    0 is perfect, and always saying 50% scores 0.25. Unlike accuracy, it
    rewards honest probabilities: saying 90% for something that happens half
    the time is punished even when the 90% side "wins".
    """
    return sum((p - row["label"]) ** 2 for p, row in zip(probabilities, rows)) / len(rows)


def report_baselines(train, test):
    """T-6.3: the training base rate and the size baseline, scored on the test set."""
    base = rate(train)
    rates = fit_size_baseline(train)
    reference = brier([base] * len(test), test)
    lines = [
        "Scored on the test set. Brier = mean squared gap between predicted probability and",
        "outcome (0 is perfect, always saying 50% scores 0.25). Skill = 1 - Brier / Brier of",
        "the training base rate (0 = no better than that, 1 = perfect).",
        "",
        f"  {'prediction':<36}{'Brier':>7}{'skill':>8}",
        f"  {f'training base rate ({base:.0%})':<36}{reference:>7.3f}{'-':>8}",
    ]
    score = brier(predict_size_baseline(rates, test, base), test)
    lines.append(f"  {'removal rate by size (baseline)':<36}{score:>7.3f}{1 - score / reference:>8.2f}")
    lines.append("  Training rates by size: " + ", ".join(
        f"{label} {rates[label]:.0%}" for _, _, label in analyze.H_BINS if label in rates) + ".")
    return lines


def report_split(train, test, held):
    """T-6.2: the two sets side by side."""
    lines = [
        f"Time-based split: train on objects found before {TEST_FROM}, test on those found since.",
        "",
        f"  {'set':<7}{'objects':>8}{'removed':>9}{'share':>7}{'median H':>10}",
    ]
    for name, rows in (("train", train), ("test", test)):
        h = analyze.quartiles([r["h"] for r in rows])
        lines.append(f"  {name:<7}{len(rows):>8}{sum(r['label'] for r in rows):>9}"
                     f"{'-' if not rows else f'{rate(rows):.0%}':>7}{'-' if not h else f'{h[1]:.1f}':>10}")
    lines += [f"  {len(held)} objects found in the {HORIZON_DAYS} days before {TEST_FROM} are held back:",
              "  their outcome falls in the test period."]
    return lines


def report_data_set(rows, skipped):
    """T-6.1: the labeled examples, overall and by discovery period."""
    lines = [
        f"Target: removed from Sentry within {HORIZON_DAYS} days of discovery (from the first day",
        "of the discovery half-month in the designation).",
        "",
        f"{len(rows)} labeled objects, {sum(r['label'] for r in rows)} removed in time ({rate(rows):.0%}).",
        "Left out: " + ", ".join(f"{n} {reason}" for reason, n in skipped.items()) + ".",
        "",
        f"  {'discovered':<12}{'objects':>8}{'removed':>9}{'share':>7}",
    ]
    for first_year, last_year in analyze.PERIODS:
        group = [r for r in rows if first_year <= r["discovered"].year <= last_year]
        if group:
            lines.append(f"  {first_year}-{last_year}   {len(group):>8}"
                         f"{sum(r['label'] for r in group):>9}{rate(group):>7.0%}")
    return lines


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--db", default="neo_risk.db")
    args = parser.parse_args()

    conn = analyze.connect_read_only(args.db)
    try:
        if analyze.sbdb_h(conn) is None:
            raise SystemExit("No SBDB data in this database yet: run fetch_sbdb.py first.")
        rows, skipped = labeled_objects(conn)
    finally:
        conn.close()
    if not rows:
        raise SystemExit("No labeled objects yet.")
    train, test, held = time_split(rows)
    lines = report_data_set(rows, skipped) + [""] + report_split(train, test, held)
    if train and test:
        lines += [""] + report_baselines(train, test)
    print("\n".join(lines))


if __name__ == "__main__":
    main()
