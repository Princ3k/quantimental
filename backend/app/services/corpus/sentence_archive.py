"""
The sentences, kept so they are written once a day rather than eight times.

Why this exists
---------------

The sweep runs after the close; seven more scans run through the day. The corpus
does not change between them, so regenerating the sentences on every scan would
spend eight times the model calls to produce the same answer — and worse, it
would produce a *different* answer each time, because the model is not
deterministic. A reader refreshing a stock page at 15:13 and 16:13 would see the
same facts rephrased, which reads as the site changing its mind.

Worse still, the fallbacks are per-run: one hourly scan hitting a rate limit
would silently downgrade that stock from the model's sentence to the template's
and back again an hour later.

So the sweep writes, and the scans that follow read. Same arrangement as the
headline store, for the same reason, and with the same consequence: a sentence
on the site is as old as the last sweep and says so by carrying its session.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Optional

from app.services.corpus import shards

KEY = "sentences"

ARCHIVE_DIR = Path(
    os.environ.get("SENTENCE_ARCHIVE_DIR")
    or Path(__file__).resolve().parents[3] / "data" / "sentences"
)


def _dir(directory: Optional[Path]) -> Path:
    return directory or ARCHIVE_DIR


def append(
    sentences: dict[str, dict[str, Any]],
    on: str,
    directory: Optional[Path] = None,
) -> Optional[Path]:
    """
    Write one session's sentences. Returns the path, or None.

    `src` travels with each sentence so a reader of the archive can tell the
    model's prose from the template's without re-deriving it — which is the
    difference between "the model was unavailable that evening" and "the model
    said something we rejected".
    """
    entries = {
        ticker: {"s": entry["s"], "src": entry.get("src") or "template"}
        for ticker, entry in (sentences or {}).items()
        if entry and entry.get("s")
    }
    return shards.write(_dir(directory), on, KEY, entries)


def days(directory: Optional[Path] = None) -> list[str]:
    return shards.days(_dir(directory))


def read_day(day: str, directory: Optional[Path] = None) -> dict[str, Any]:
    return shards.read(_dir(directory), day, KEY)


def latest(
    on: Optional[str] = None, directory: Optional[Path] = None
) -> tuple[Optional[str], dict[str, Any]]:
    """
    The newest session's sentences at or before `on`, and which session it was.

    Falls back through earlier sessions rather than returning nothing, because
    the alternative on a day the sweep failed is a site that loses every
    sentence until the next one succeeds — the same failure the attention
    carry-forward exists to prevent.
    """
    sessions = shards.sessions_up_to(_dir(directory), on, days_back=0)
    for day in reversed(sessions):
        entries = read_day(day, directory)
        if entries:
            return day, entries
    return None, {}


__all__ = ["ARCHIVE_DIR", "KEY", "append", "days", "latest", "read_day"]
