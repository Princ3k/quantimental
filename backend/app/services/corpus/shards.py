"""
One session per file, which is how both archives in this package are stored.

The two of them — headlines and filing text — differ only in what an entry
holds. Listing sessions, writing atomically, refusing an empty session, reading
a window of sessions for one ticker: all identical, and all the kind of thing
that goes subtly wrong in the second copy. So it lives here once.

Nothing in this module raises on a bad read. Both archives are evidence hung on
a measurement, and a shard we cannot parse has to cost the measurement nothing.
"""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from typing import Any, Iterator, Optional

logger = logging.getLogger(__name__)

# A shard is named for its session and nothing else, so a stray file in the
# directory — a README, a lockfile, an editor's leavings — cannot be read as one.
SHARD = re.compile(r"^(\d{4}-\d{2}-\d{2})\.json$")


def path_for(root: Path, day: str) -> Path:
    return root / f"{day}.json"


def days(root: Path) -> list[str]:
    """Every session the directory holds, oldest first."""
    try:
        names = os.listdir(root)
    except (FileNotFoundError, NotADirectoryError):
        return []
    except OSError as exc:
        logger.warning("Could not list %s: %s", root, exc)
        return []
    return sorted(match.group(1) for name in names if (match := SHARD.match(name)))


def write(root: Path, day: str, key: str, entries: dict[str, Any]) -> Optional[Path]:
    """
    Replace one session's shard. Returns the path, or None if nothing was written.

    Replacing, not merging: a second sweep of a session happens because the
    first was cut short, so the later reading is the better one and the earlier
    is not worth keeping beside it.

    An empty session writes nothing. A sweep that measured nothing is a broken
    sweep rather than a quiet day, and the shard simply not appearing is the
    honest record of that — no previous session is put at risk either way.
    """
    if not day:
        logger.error("Refusing to write a shard with no session date.")
        return None
    if not entries:
        logger.error("Refusing to write an empty session (%s) to %s.", day, root)
        return None

    target = path_for(root, day)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(
        json.dumps({"as_of": day, key: entries}, indent=1, sort_keys=True) + "\n"
    )
    tmp.replace(target)
    logger.info("Wrote %d entries for %s -> %s", len(entries), day, target)
    return target


def read(root: Path, day: str, key: str) -> dict[str, Any]:
    """One session's entries, keyed by ticker. Never raises."""
    try:
        payload = json.loads(path_for(root, day).read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        logger.warning("Could not read the shard for %s in %s: %s", day, root, exc)
        return {}

    entries = payload.get(key) if isinstance(payload, dict) else None
    if not isinstance(entries, dict):
        logger.warning("Shard for %s in %s is not in the expected shape.", day, root)
        return {}
    return entries


def sessions_up_to(
    root: Path, end: Optional[str], days_back: int
) -> list[str]:
    """
    The last `days_back` sessions at or before `end`, oldest first.

    Counts sessions *present in the archive*, never calendar days, so a weekend
    or a holiday cannot silently shorten a window.
    """
    found = days(root)
    if end:
        found = [day for day in found if day <= end]
    if days_back > 0:
        found = found[-days_back:]
    return found


def window(
    root: Path,
    key: str,
    ticker: str,
    end: Optional[str] = None,
    days_back: int = 10,
) -> list[dict[str, Any]]:
    """
    One ticker's entries over a window of sessions, newest session first.

    Each entry carries the session it came from. This is the whole of retrieval
    for the question a reader actually asks — "what was this stock's unusual
    attention about" — and it is a lookup by key rather than a search: the
    ticker and the date are both known, so there is nothing to rank.
    """
    out: list[dict[str, Any]] = []
    for day in reversed(sessions_up_to(root, end, days_back)):
        entry = read(root, day, key).get(ticker)
        if entry:
            out.append({"on": day, **entry})
    return out


def walk(
    root: Path, key: str, since: Optional[str] = None
) -> Iterator[tuple[str, str, dict[str, Any]]]:
    """
    Every (session, ticker, entry) in the archive, oldest first.

    A generator because the archive outgrows anything that reads it: the search
    index builds from this without holding more than one shard at a time.
    """
    for day in days(root):
        if since and day < since:
            continue
        for ticker, entry in sorted(read(root, day, key).items()):
            yield day, ticker, entry
