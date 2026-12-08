"""
The text of every 8-K we have attached, one file per session.

Why this one earns its keep
---------------------------

It is the only long-form text in the project that can be stored without a
licensing question hanging over it. EDGAR filings are public-domain government
records; a news article's body belongs to its publisher. So the news side of the
corpus keeps titles and this side keeps paragraphs.

It is also the text that is actually *about* a move. A filing is a company
saying what happened, dated to the session, and it coincides with the size of a
move — 35.7% of moves worth twice a stock's typical day carry one against a 5.1%
base rate. Headlines say a stock was discussed; this says what it disclosed.

What a row holds
----------------

The item codes and phrase that already reach the public snapshot, plus the
document's text and URL. Storing the codes again is a few bytes and means a
reader of this archive never has to join it against a snapshot that has since
been overwritten.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Iterator, Optional

from app.services.corpus import shards

KEY = "filings"

ARCHIVE_DIR = Path(
    os.environ.get("FILING_ARCHIVE_DIR")
    or Path(__file__).resolve().parents[3] / "data" / "filings"
)

# Filings are rarer than headlines — a given stock files a handful of 8-Ks a
# year — so the default lookback is wider than the headline window. A quarter of
# sessions catches the last earnings release, which is usually the one a reader
# is implicitly asking about.
DEFAULT_WINDOW = 63


def _dir(directory: Optional[Path]) -> Path:
    return directory or ARCHIVE_DIR


def append(
    filings: dict[str, dict[str, Any]],
    on: str,
    directory: Optional[Path] = None,
) -> Optional[Path]:
    """
    Write one session's filings into the archive. Returns the path, or None.

    A filing with no extracted text is still archived. The codes, the phrase and
    the URL are worth having on their own, and a row that silently vanished
    because EDGAR served an unparseable document would look exactly like a
    company that never filed.
    """
    entries = {
        ticker: {
            "items": list(entry.get("items") or []),
            "phrase": entry.get("phrase") or "",
            "accepted_at": entry.get("accepted_at") or "",
            "url": entry.get("url") or "",
            "text": entry.get("text") or "",
        }
        for ticker, entry in (filings or {}).items()
        if entry and (entry.get("items") or entry.get("text"))
    }
    return shards.write(_dir(directory), on, KEY, entries)


def days(directory: Optional[Path] = None) -> list[str]:
    return shards.days(_dir(directory))


def read_day(day: str, directory: Optional[Path] = None) -> dict[str, Any]:
    return shards.read(_dir(directory), day, KEY)


def window(
    ticker: str,
    end: Optional[str] = None,
    days_back: int = DEFAULT_WINDOW,
    directory: Optional[Path] = None,
) -> list[dict[str, Any]]:
    """One company's archived filings over a window of sessions, newest first."""
    return shards.window(_dir(directory), KEY, ticker, end, days_back)


def walk(
    directory: Optional[Path] = None, since: Optional[str] = None
) -> Iterator[tuple[str, str, dict[str, Any]]]:
    for day, ticker, entry in shards.walk(_dir(directory), KEY, since):
        if entry.get("text") or entry.get("items"):
            yield day, ticker, entry


__all__ = [
    "ARCHIVE_DIR",
    "DEFAULT_WINDOW",
    "KEY",
    "append",
    "days",
    "read_day",
    "walk",
    "window",
]
