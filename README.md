# NeoRiskDrift

Daily snapshots of NASA/JPL asteroid impact-risk data, tracking how risk assessments
evolve as new observations arrive.

## Why

When a new near-Earth object (NEO) is discovered, its orbit is uncertain, and so is its
chance of hitting Earth. As telescopes gather more observations, JPL refits the orbit and
the impact odds rise, fall, or drop to zero. JPL publishes only the *current* assessment,
so the story of how each estimate changed is lost.

NeoRiskDrift captures that story. It pulls JPL's risk feeds every day and keeps every
version, building a history that can answer questions like:

- How quickly do early impact-risk estimates usually collapse?
- Which early signals predict that an object will be ruled out?
- How often do risk estimates rise before they fall?

## Data sources

All from JPL's free [SSD/CNEOS API](https://ssd-api.jpl.nasa.gov/), no key needed:

| Feed | What it is |
|---|---|
| [Sentry](https://cneos.jpl.nasa.gov/sentry/) summary | Objects with a nonzero chance of hitting Earth in roughly the next century |
| Sentry removed | Objects later ruled out, with removal date (history back to 2002) |
| [Scout](https://cneos.jpl.nasa.gov/scout/) summary | Newly detected, unconfirmed objects |
| [SBDB](https://ssd-api.jpl.nasa.gov/doc/sbdb_query.html) query, near-Earth asteroids | Size (absolute magnitude H) and observation arc of every near-Earth asteroid, including those Sentry has removed. Fetched on demand with `fetch_sbdb.py`, not daily |

## How it works

```
JPL API ──► snapshot.py ──► runs            (raw JSON, exactly as received)
                        └─► sentry_snapshot  (parsed, typed rows per run)
                            scout_snapshot
                            sentry_removed   (new removals only)
                              │
            detect_changes.py ◄┘  (called at the end of every snapshot.py run)
                        └─► sentry_events    (what changed since the previous run)
                            scout_events
                            detected_runs    (which runs have been compared)
                              │
JPL API ──► snapshot.py ──► sentry_details   (per-object details for new or refit objects)
```

- **Two storage layers.** Raw responses are kept alongside parsed rows. Past API
  responses can never be re-downloaded, so if parsing logic changes, history can be
  re-parsed from the raw layer instead of lost.
- **Atomic writes.** Each feed's raw and parsed data are saved in a single transaction,
  so a failed run never leaves partial data.
- **Fault isolation.** One failing feed doesn't stop the others; the script exits
  nonzero so the scheduler records the failure. Change detection runs only after every
  feed has been saved, so a problem there is logged as `FAILED` but can never lose a
  snapshot.
- **Per-object details, politely.** The Sentry summary lacks the observation arc and
  counts, which are likely strong predictors of removal. They come from one request per
  object (`sentry.api?des=...`), so each run fetches them only for objects that are new,
  were refit, or have no details yet, at most 200 per run, one request per second,
  newest observations first. The step stops after 3 failures in a row or 10 minutes,
  and continues next run. The first backfill of about 2,200 objects takes roughly a dozen
  daily runs and adds about 5 minutes to each.
- **Change data capture.** Each Sentry and Scout run is compared with the previous run
  of the same source (not "yesterday": manual runs can add several a day). Every run is
  compared exactly once, so re-running is always safe. A run that stored fewer rows than
  JPL reported (an empty or cut-off response) is skipped with a warning instead of being
  read as thousands of objects disappearing. Events are derived data and can be
  recomputed at any time with `detect_changes.py --rebuild`.
- **Calendar effects are kept apart from new data.** JPL recomputes Palermo ratings
  against the current date even when nothing new was observed, so they creep upward as
  impact dates approach. A change that touches only the Palermo values is logged as
  `rescored`, so `updated` always means JPL actually refit the orbit.

## Setup

Requires Python 3.9+.

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python snapshot.py
```

This creates `neo_risk.db`, prints how many rows each feed stored, then prints a
one-line summary of what changed per source (e.g. `run 31 vs run 28: 1 added,
3 updated, 17 rescored, 3 dropped`). The first run with change detection on an
existing database also compares all of its earlier runs.

Options:

```
python snapshot.py --db other.db       # use a different database file
python snapshot.py --log snapshot.log  # also append output to a log file
python snapshot.py --from-dir DIR      # load saved JSON files instead of calling JPL
python snapshot.py --details-limit 50  # fetch details for at most 50 objects (0 skips them)
```

Change detection can also be run on its own:

```
python detect_changes.py --db other.db   # compare any runs not compared yet
python detect_changes.py --rebuild       # recompute every event (back up the database first)
```

Analyses read the database without changing it (it is opened read-only) and print a
plain-text report:

```
python analyze.py                  # every analysis
python analyze.py collapse         # how quickly impact risk collapses after discovery
python analyze.py rise             # how often impact risk rises before it falls
python analyze.py residents        # what sets quick removals apart from long-term residents
python analyze.py sizes            # did quick removal become rarer because objects got smaller?
python analyze.py --db other.db    # a different database file
```

`collapse` answers in two parts. The first uses JPL's whole record since 2002: every
object that was ever in Sentry, with the removed ones as outcomes and the ones still
listed counted up to today (a Kaplan-Meier survival curve, so objects whose story
isn't over yet still count). Discovery dates come from the half-month in the
designation, so each figure is a range. The second follows the objects that entered
Sentry since our first snapshot and how their impact probability moved.

`rise` follows every object's impact probability through our snapshots (JPL keeps no
history of it) and asks, for each collapse (a fall to a tenth of its highest value so
far, or removal), whether the probability had risen first, as 2024 YR4's did in early
2025. It relies only on our own history, so it gets more meaningful as that grows.

`residents` compares objects removed within 30 days of discovery with objects still
listed a year or more after discovery: size, impact probability, number of potential
impacts, radar, observation arc and count, and time since the last observation. Each
feature gets an AUC, the chance that a quick removal has a higher value than a
resident (0.5 means no difference), and the features that don't simply grow with age
are ranked by it. Quick removals can only be those removed during our snapshots,
because JPL serves no details for removed objects. A second table shows the
residents by discovery period.

`sizes` needs JPL's Small-Body Database copied in first, which takes one ~4 MB request:

```
python fetch_sbdb.py               # stores every near-Earth asteroid's H in sbdb_objects
```

It then splits every Sentry object since 2002 by size and discovery period and shows
the share removed within a year in each cell. That tells apart two explanations for
quick removal becoming rarer: Sentry listing smaller objects, or objects of a given
size being resolved more slowly.

Prediction also opens the database read-only, and needs `fetch_sbdb.py` to have run:

```
python predict.py                  # the labeled data set (and, as it grows, the evaluation)
```

The target is the chance an object is removed from Sentry within 90 days of
discovery. Every Sentry object since 2002 is an example: the removed list says which
were removed in time, and the current list says which lasted. After about 90 days
removals all but stop, so 90 days captures nearly every quick removal. Objects whose
90 days overlap 2020-10-15 to 2021-08-31 are left out, because JPL rewrote removal
dates in that span (see Data notes).

The split is by time: train on objects found before 2022, test on objects found
since, which are the newest and smallest. Objects found in the last 90 days before
the cutoff are held back, because their outcome is decided inside the test period.

Predictions are scored with the Brier score: the mean squared gap between the
predicted probability and what happened (0 is perfect, always saying 50% scores
0.25). It rewards honest probabilities, not just right-side guesses. The
reference is the training base rate. The baseline is the training removal rate for
the object's size band, since the observation arc an object had when it was listed
isn't known for past objects.

The models are logistic regressions on size, and on size plus discovery date, fitted
with Newton's method in plain Python. Each is compared with the baseline, and the best
gets a calibration table: for predictions grouped by tenths, how often the objects
were actually removed. Impact probability and observation arc at listing will join
as features once enough objects in our own snapshots have 90 days of follow-up.

Tests use saved responses and a throwaway database, never the real one:

```
python -m unittest discover tests -v
```

## Run it daily

**Windows:** in Task Scheduler, use Create Task with a Daily trigger and this action:

- Program/script: full path to `.venv\Scripts\pythonw.exe` (the `w` version runs with no window)
- Add arguments: `snapshot.py --log snapshot.log`
- Start in: full path to this folder

On the Settings tab, check "Run task as soon as possible after a scheduled start is missed."
For a manual run with visible output, use `.venv\Scripts\python.exe snapshot.py` instead.

**macOS / Linux** (`crontab -e`), runs at 6:17 AM:

```
17 6 * * * cd /path/to/neo-risk-drift && .venv/bin/python snapshot.py --log snapshot.log
```

## Database tables

| Table | Contents |
|---|---|
| `runs` | One row per feed per pull: source, timestamp, API version, record count, raw JSON. Also one row per stored Sentry details response (source `sentry_details`, no record count, timestamp of the pull it belongs to) and per `fetch_sbdb.py` run (source `sbdb_neo`), so filter on `source` when looking for pulls |
| `sentry_snapshot` | Impact probability, Palermo and Torino ratings, size, velocity per object per run |
| `scout_snapshot` | Observation count, arc length, NEO/PHA likelihood scores per object per run |
| `sentry_removed` | Every removal seen, with the run where it was first observed |
| `sentry_details` | Per-object Sentry details, fetched when an object is new, refit, or not fetched yet: analysis method, impact-analysis date (`cdate`, US Pacific time; it also changes when JPL reprocesses its whole catalog, so it isn't a refit date), observation arc in days, optical/radar/satellite observation counts, mass, impact energy and velocity. When JPL has no details (object removed or not found), its answer is stored in `error` so the object isn't asked for again until it changes. Each response is also kept verbatim in `runs` |
| `sbdb_objects` | One row per near-Earth asteroid per `fetch_sbdb.py` run: designation, full name, absolute magnitude H, today's observation arc and count, first and last observation. The response is also kept verbatim in `runs` (source `sbdb_neo`) |
| `sentry_events` | What changed for each Sentry object since the previous run: `added`, `updated` (one row per changed field, with old and new value), `rescored` (only the Palermo values moved), `dropped`, `reappeared` (with field rows against how the object looked when last seen), `renamed` (the object was numbered, so its designation changed) |
| `scout_events` | The same for Scout objects, comparing only rating, NEO/PHA scores, MOID and H (observation counts change on every re-observation and stay in `scout_snapshot`) |
| `detected_runs` | Each Sentry/Scout run already compared, the run it was compared with, its status (`baseline`, `compared`, or `skipped` when rows were missing) and how many events it produced (makes re-runs safe) |

Views (derived on the fly, no stored data):

| View | Contents |
|---|---|
| `sentry_drop_check` | Every Sentry `dropped` event with the removal that explains it (`removed_at` between the last run that had the object and the first that didn't). A NULL `removed_at` means the object vanished without JPL listing a removal. |
| `sentry_removed_status` | Every removal with `back_in_sentry_run`: the first later run in which the object was in Sentry again. JPL sometimes takes a removal back (2026 TB8 was removed on 2026-10-13 and listed again the next day), so the removed list isn't strictly cumulative upstream. Rows are never deleted; this view says which removals still stand. |
| `sentry_removal_outcomes` | The removed list (back to 2002) as outcome labels for modeling: each removal with the discovery half-month decoded from its provisional designation (`2026 TB8`: T = Oct 1-15), `days_to_removal` (an upper bound, counted from the start of that half-month), `before_sentry` for objects found before Sentry began in 2002, `still_removed`, and `reprocessed_2021` (see Data notes). Across 3,548 removals since 2002, the median is about 19 days from discovery and 69% happen within 30 days. That describes objects that *were* removed: of the ~5,800 objects found since 2002 that were ever in Sentry, ~2,200 (38%) are still listed, which `analyze.py collapse` takes into account. |

## Data notes

Things the first days of snapshots showed, and how the pipeline handles them:

- **Churn is small for Sentry, large for Scout.** Under 1% of Sentry objects change per
  update, and some days JPL publishes no change at all. Scout turns over 10-20% of its
  list per day, and 16-44% of the objects that stay change something.
- **Most Sentry "changes" are calendar effects.** Of the 20 Sentry objects that changed on
  2026-10-16, 17 changed only their Palermo values, all upward by 0.01-0.06, with impact
  probability and observations untouched. JPL's object details show their orbit
  computation is years old. Palermo depends on time to impact, and JPL appears to count
  it in whole years rounded up, so a value steps up when an impact date passes its
  anniversary. These are logged as `rescored`, not `updated`.
- **The removed list isn't strictly cumulative.** JPL can take a removal back: 2026 TB8
  was removed, listed again a day later, then removed again. `sentry_removed` keeps
  every removal ever seen, and `sentry_removed_status` says which ones still stand.
- **Timestamps differ by field.** `fetched_at` is ISO 8601 UTC (`2026-10-16T14:44:55+00:00`),
  JPL's `removed_at` is UTC as `2026-10-16 14:14:42`, and `last_obs` can carry a fractional
  day (`2020-10-3.80160`). Compare times through SQLite's `datetime()`, not as strings.
- **2021 is not a normal year for removals.** JPL removed 453 objects in 2021, against
  100-190 in other years, because it recomputed its whole catalog twice: for the DE441
  planetary ephemeris in April 2021, and for the new Sentry-II impact-monitoring
  algorithm in July-August 2021 ("all objects in the NEA catalog have been reprocessed
  ... The objects for which the new algorithm cannot find virtual impactors have been
  moved to the Removed Objects table", [Sentry operational notes](https://cneos.jpl.nasa.gov/sentry/notes.html),
  2021-Apr-13 and 2021-Aug-23). In a sample of 40 removals from the busiest days, 37
  had no observations for over a year before removal, so their removal came from
  the new model, not new data. JPL also rewrote removal dates for about 2020-10-15 to
  2021-08-31 (Apophis now shows 2021-02-21; JPL announced its removal on 2021-03-26), so
  those dates aren't when objects left the public list. `sentry_removal_outcomes.reprocessed_2021`
  flags that window: leave it out of removal-rate and timing analyses, or model it
  separately.
- **Details can't be backfilled once an object is removed.** For a removed object, the
  details request only returns `{"error": "specified object removed", "removed": ...}`
  (checked for 2026 TS and 2026 TL77 on 2026-10-16), so the observation arc and counts of
  the 3,500+ objects removed before this project started are gone for good. Our own
  `sentry_details` rows are the only record. That's why the daily job fetches details
  for new and recently refit objects first: they're the likeliest to be removed soon.
- **Scout raw records always differ between pulls**, because sky position and
  ephemeris time are computed at fetch time. Changes are detected on parsed fields only.

## Roadmap

- [x] Daily snapshots with raw and parsed storage
- [x] Change tracking: per-object events between consecutive runs, idempotent re-runs,
      drops cross-checked against the removed list
- [x] Removed-objects history (back to 2002) as outcome labels
- [x] Per-object Sentry details: observation arc, observation counts, impact-analysis date
- [ ] Analysis: how risk estimates evolve (`analyze.py`; done so far: how quickly risk
      collapses after discovery, how often it rises before it falls, what sets quick
      removals apart from long-term residents, whether object size explains the trend)
- [ ] Prediction: estimate whether an object will be removed from the risk list
      (`predict.py`; first model on size, trained on JPL's history since 2002)

## License

MIT, see [LICENSE](LICENSE). The data itself comes from NASA/JPL (see below).

## Data credit

Data courtesy of NASA/JPL's Center for Near-Earth Object Studies (CNEOS).
This project is independent and not affiliated with NASA or JPL.
