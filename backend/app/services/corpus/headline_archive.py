"""
Every headline we have ever measured, one file per session.

Why this is not the headline store
----------------------------------

`scan/headline_store.py` answers "what is the coverage about, right now". All
eight of the day's scans read it to carry headlines forward, so it has to stay
small and parse fast — and it says so itself: replacing is the point, and
keeping history "should be a deliberate change with its own sharding, not a
side effect of this one". This is that change.

So the same rows are written twice, on purpose. The store is the hot path and is
rewritten daily; this is the record and is append-only.

Why it is private
-----------------

The same reason the attention archive is. These titles come from a source we are
not licensed to republish wholesale. One headline per stock reaches the public
snapshot; the rest stays here, as the evidence behind a sentence rather than as
a feed of its own.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Iterator, Optional

from app.services.corpus import shards
from app.services.scan.headline_store import MAX_TITLE_CHARS, _trim

KEY = "headlines"

# Beside the attention archive in the private store. The workflow points this at
# `data-store/headlines/`; a local run writes under `backend/data/`.
ARCHIVE_DIR = Path(
    os.environ.get("HEADLINE_ARCHIVE_DIR")
    or Path(__file__).resolve().parents[3] / "data" / "headlines"
)

# How far back the per-stock lookup reads by default. Ten sessions is two weeks
# of trading: long enough to cover the run-up to a move, short enough that the
# oldest entry is still plausibly about the same episode.
DEFAULT_WINDOW = 10


def _dir(directory: Optional[Path]) -> Path:
    # Resolved per call rather than bound as a default, so ARCHIVE_DIR stays the
    # single answer to "where is this" even after something swaps it.
    return directory or ARCHIVE_DIR


def append(
    headlines: dict[str, dict[str, Any]],
    on: str,
    directory: Optional[Path] = None,
) -> Optional[Path]:
    """Write one session's headlines into the archive. Returns the path, or None."""
    entries = {
        ticker: {
            "title": _trim(entry["title"]),
            "publisher": entry.get("publisher") or "",
            "at": entry.get("at") or "",
        }
        for ticker, entry in (headlines or {}).items()
        if entry and entry.get("title")
    }
    return shards.write(_dir(directory), on, KEY, entries)


def days(directory: Optional[Path] = None) -> list[str]:
    """Every session the archive holds, oldest first."""
    return shards.days(_dir(directory))


def read_day(day: str, directory: Optional[Path] = None) -> dict[str, Any]:
    """One session's headlines, keyed by ticker. Never raises."""
    return shards.read(_dir(directory), day, KEY)


def window(
    ticker: str,
    end: Optional[str] = None,
    days_back: int = DEFAULT_WINDOW,
    directory: Optional[Path] = None,
) -> list[dict[str, Any]]:
    """One stock's headlines over the sessions up to `end`, newest first."""
    return [
        entry
        for entry in shards.window(_dir(directory), KEY, ticker, end, days_back)
        if entry.get("title")
    ]


def walk(
    directory: Optional[Path] = None, since: Optional[str] = None
) -> Iterator[tuple[str, str, dict[str, Any]]]:
    """Every (session, ticker, entry) in the archive, oldest first."""
    for day, ticker, entry in shards.walk(_dir(directory), KEY, since):
        if entry.get("title"):
            yield day, ticker, entry


__all__ = [
    "ARCHIVE_DIR",
    "DEFAULT_WINDOW",
    "KEY",
    "MAX_TITLE_CHARS",
    "append",
    "days",
    "read_day",
    "walk",
    "window",
]
