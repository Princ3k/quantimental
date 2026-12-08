#!/usr/bin/env python3
"""Alert when the attention archive stops keeping up with the sessions.

The sweep's own guards only speak when a sweep runs. If it never starts they
say nothing, which is how `coverage_measured_on` sat four sessions stale in the
published snapshot with every run green — it surfaced because somebody went
looking, not because anything reported it.

So the hourly scans watch the sweeps. They are the right watchman twice over:
they are the runs that happen *after* a missed sweep, and there are eight slots
a day against the sweep's four, so one is likelier to land.

What this cannot do, and why: there is no market calendar in this repository,
so a weekday the sweep missed and a weekday the market was shut are
indistinguishable from here. One missing weekday is therefore a warning and two
are an error — US markets do not close for two consecutive weekdays, so at two
the ambiguity is gone. The cost is that a single dropped sweep is reported as
"either/or" on the next session and only becomes an error on the one after.
Catching it a day late is the price of an alarm that does not cry wolf nine
times a year, and nine false alarms is how an alarm becomes one nobody reads.

It also cannot see a hole that has already healed: a sweep that lands tonight
moves the archive's newest date to tonight, and yesterday's missing reading
stops being visible here. Those are gone either way — this exists to stop the
*next* one, by making a run that is still behind say so.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path

# Two or more missing weekdays cannot be a holiday, so that is where the
# ambiguity ends and the alarm begins.
AMBIGUOUS_GAP = 1

OK = 0
FAILED = 1


def weekdays_between(start: str, end: str) -> int:
    """Weekdays strictly between two ISO dates.

    Strictly between, and weekdays only, is what makes a Friday reading read as
    current on Monday morning — the normal state for most of a trading day,
    since the sweep runs after the close and until it does the newest session
    the archive can speak for is the previous one.
    """
    first = dt.date.fromisoformat(start)
    last = dt.date.fromisoformat(end)
    return sum(
        1
        for offset in range(1, (last - first).days)
        if (first + dt.timedelta(days=offset)).weekday() < 5
    )


def check(snapshot: dict) -> tuple[int, str]:
    """Return an exit status and the line to print for it."""
    session = snapshot.get("as_of")
    measured_on = snapshot.get("coverage_measured_on")

    if not session:
        return FAILED, "::error::The snapshot carries no session date."

    if not measured_on:
        # A fresh archive looks like this, and so does a data store that could
        # not be read. The workflow has a step that owns the second case.
        return OK, "::warning::The snapshot carries no coverage date at all."

    if measured_on > session:
        # Nothing should be able to produce this. Say so rather than computing
        # a negative gap and reporting everything as healthy.
        return FAILED, (
            f"::error::The archive claims a reading for {measured_on}, which is "
            f"after the session being published ({session})."
        )

    missed = weekdays_between(measured_on, session)
    state = f"Session {session}; archive ends at {measured_on}; {missed} weekday(s) between."

    if missed == 0:
        return OK, state

    if missed <= AMBIGUOUS_GAP:
        return OK, (
            f"{state}\n"
            f"::warning::No coverage reading for the weekday between {measured_on} "
            f"and {session}. Either the sweep was dropped or the market was closed; "
            f"a market holiday is the common case and needs nothing done."
        )

    return FAILED, (
        f"{state}\n"
        f"::error::The attention archive is {missed} weekdays behind: it ends at "
        f"{measured_on} and the session is {session}. The post-close sweep is not "
        f"landing, and those readings cannot be backfilled. Check the workflow's "
        f"run history: GitHub both drops scheduled runs and starts them hours "
        f"late, so look at when runs actually began rather than at the crons."
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path, help="path to snapshot.json")
    args = parser.parse_args()

    try:
        snapshot = json.loads(args.snapshot.read_text())
    except (OSError, ValueError) as exc:
        # A snapshot this run just wrote should always be readable. If it is
        # not, that is worth the mail on its own.
        print(f"::error::Could not read {args.snapshot}: {exc}")
        return FAILED

    status, message = check(snapshot)
    print(message)
    return status


if __name__ == "__main__":
    sys.exit(main())
