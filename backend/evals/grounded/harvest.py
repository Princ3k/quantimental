#!/usr/bin/env python3
"""
Build cases from the real archive, when the real archive is there.

    cd backend
    HEADLINE_ARCHIVE_DIR=/path/to/data-store/headlines \
    FILING_ARCHIVE_DIR=/path/to/data-store/filings \
    PYTHONPATH=. python evals/grounded/harvest.py

Prints what retrieval actually returns for every (ticker, session) the archive
holds, so the committed cases in `cases.py` can be checked against the shapes
production is really producing — and so a new shape that turns up in the archive
can be written into the set deliberately rather than discovered in output.

It prints and does not commit. The headline titles it reads are from a feed that
cannot be republished, which is the reason the archive is private; writing them
into a file in this repository is the one thing this script must not do. Pipe it
somewhere outside the repository if you want to keep it.

Why this is the secondary source and not the primary one
--------------------------------------------------------

The corpus began archiving on 2026-12-07 and cannot be backfilled, and the
post-close sweep that writes headlines reaches only a minority of its scheduled
runs — so `headline_archive.window()` returning `[]` for every ticker is the
expected state for a while yet, not a fault. A harvest that assumed otherwise
would print nothing and look broken.

Filing-only contexts are the shape production is mostly in right now, because
the filing path runs on the ordinary scan rather than the sweep. That shape is a
committed case in its own right.
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.services.corpus import filing_archive, headline_archive, retrieve, search  # noqa: E402


def _shape(context: retrieve.Context) -> str:
    """The one-word description of what retrieval found, for the tally."""
    if context.empty:
        return "empty"
    parts = []
    if context.headlines:
        parts.append(f"{len(context.headlines)} headline(s)")
    if context.filings:
        parts.append("filing")
    if context.precedents:
        parts.append(f"{len(context.precedents)} precedent(s)")
    return " + ".join(parts)


def harvest(limit: int = 0, show_briefs: bool = False) -> int:
    headline_days = headline_archive.days()
    filing_days = filing_archive.days()

    print(f"headline archive : {headline_archive.ARCHIVE_DIR}")
    print(f"  sessions       : {len(headline_days)}"
          + (f"  ({headline_days[0]} … {headline_days[-1]})" if headline_days else "  (none)"))
    print(f"filing archive   : {filing_archive.ARCHIVE_DIR}")
    print(f"  sessions       : {len(filing_days)}"
          + (f"  ({filing_days[0]} … {filing_days[-1]})" if filing_days else "  (none)"))

    if not headline_days and not filing_days:
        print()
        print("Nothing archived at these paths. Point HEADLINE_ARCHIVE_DIR and")
        print("FILING_ARCHIVE_DIR at the private data store's headlines/ and filings/")
        print("directories. This is not a failure — a fresh checkout has no corpus.")
        return 0

    if not headline_days:
        print()
        print("No headline sessions. Every context below will be filing-only, which is")
        print("the shape production is in while the post-close sweep is unreliable.")

    try:
        index = search.build()
    except Exception as exc:  # noqa: BLE001
        print(f"\nCould not index the corpus ({exc}); no precedents will be found.")
        index = None

    # Every (session, ticker) pair either archive knows about.
    pairs: set[tuple[str, str]] = set()
    for day in headline_days:
        for ticker in headline_archive.read_day(day):
            pairs.add((day, ticker))
    for day in filing_days:
        for ticker in filing_archive.read_day(day):
            pairs.add((day, ticker))

    shapes: Counter[str] = Counter()
    shown = 0
    print()
    print(f"{len(pairs)} (session, ticker) pair(s) archived.")
    print()

    for day, ticker in sorted(pairs):
        context = retrieve.context_for(ticker, day, index=index)
        shape = _shape(context)
        shapes[shape] += 1
        if limit and shown >= limit:
            continue
        shown += 1
        print(f"  {day}  {ticker:<6} {shape}")
        if show_briefs:
            for line in context.brief().splitlines():
                print(f"        {line}")
            print()

    print()
    print("SHAPES RETRIEVAL PRODUCES")
    for shape, count in shapes.most_common():
        print(f"  {count:>4}  {shape}")
    print()
    print("Compare these against the committed cases in cases.py. A shape here with")
    print("no case covering it is a gap in the eval set.")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=40,
                        help="Print at most N pairs. The shape tally still counts all.")
    parser.add_argument("--briefs", action="store_true",
                        help="Print each context's full brief. Contains unlicensed titles.")
    args = parser.parse_args(argv)
    return harvest(limit=args.limit, show_briefs=args.briefs)


if __name__ == "__main__":
    raise SystemExit(main())
