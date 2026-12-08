"""
Assembling what is known about one stock on one session.

Three retrievals, and only one of them is a search:

1. **This stock's headlines over the last two weeks** — a lookup by key. The
   ticker and the date are both known, so there is nothing to rank. Most of what
   a reader wants is answered here and nowhere else.
2. **This company's archived 8-K text over the last quarter** — also a lookup.
3. **Earlier sessions whose coverage used similar language** — this one is a
   search, and it is the only part that needs an index. It answers "has this
   happened to this company before", which is the question the numbers cannot
   answer at all.

What this deliberately does not do
----------------------------------

It does not go and fetch anything. Every source here is already on disk, put
there by a past sweep. That is what keeps the Marketaux quota out of it — the
free tier is 100 requests a day and the stock pages already exhaust it — and
what makes this safe to run 503 times in a loop.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from app.services.corpus import filing_archive, headline_archive
from app.services.corpus.search import Hit, Index

# How many of each kind of evidence reaches the brief. Small on purpose: three
# headlines and one filing is what a two-sentence description can actually use,
# and a longer brief mostly buys the model more chances to pick the wrong fact.
MAX_HEADLINES = 3
MAX_FILINGS = 1
MAX_PRECEDENTS = 2

# A precedent has to actually resemble the query, not merely be the only other
# document about the company. Within a ticker-filtered search the company's own
# name carries no information — every document has it — so on a thin corpus an
# unrelated earnings story scores well above zero and gets presented as "similar
# coverage". Keeping only hits within this fraction of the best one drops it.
#
# Relative rather than absolute because BM25 scores are not comparable across
# corpus sizes: an absolute floor tuned on a year of archive would reject
# everything on a month of it.
MIN_PRECEDENT_SHARE = 0.5

# How much filing text goes into a brief. The archive keeps up to 20,000
# characters; a prompt wants the first few hundred, which is where the item
# paragraph lives on nearly every 8-K.
FILING_EXCERPT_CHARS = 700


@dataclass
class Context:
    """Everything retrieved for one (ticker, session), ready to be written up."""

    ticker: str
    on: str
    headlines: list[dict[str, Any]] = field(default_factory=list)
    filings: list[dict[str, Any]] = field(default_factory=list)
    precedents: list[Hit] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        """True when there is nothing to describe, so nothing should be written."""
        return not self.headlines and not self.filings

    @property
    def newest_headline(self) -> Optional[dict[str, Any]]:
        return self.headlines[0] if self.headlines else None

    def brief(self) -> str:
        """
        The retrieved evidence as text, for a model or for a log.

        Every line is dated and attributed. That is not decoration: it is what
        lets the sentence downstream say who reported something rather than
        asserting it, and what makes a wrong sentence traceable to the document
        that misled it.
        """
        lines: list[str] = [f"Stock: {self.ticker}. Session being described: {self.on}."]

        if self.headlines:
            lines.append("")
            lines.append("Headlines about this company, newest first:")
            for entry in self.headlines[:MAX_HEADLINES]:
                source = entry.get("publisher") or "unattributed"
                lines.append(f"- [{entry['on']}, {source}] {entry['title']}")

        for entry in self.filings[:MAX_FILINGS]:
            lines.append("")
            items = ", ".join(entry.get("items") or []) or "unlisted items"
            lines.append(
                f"8-K filed for {entry['on']} (items {items}). The company's own words:"
            )
            text = (entry.get("text") or entry.get("phrase") or "").strip()
            lines.append(text[:FILING_EXCERPT_CHARS] or "(no text extracted)")

        if self.precedents:
            lines.append("")
            lines.append(
                "Earlier sessions whose coverage of this company used similar "
                "language. These are NOT today's news. You may note that "
                "something has happened before; you may not describe them as "
                "current:"
            )
            for hit in self.precedents[:MAX_PRECEDENTS]:
                lines.append(f"- [{hit.document.cite()}] {hit.document.text[:160]}")

        return "\n".join(lines)


def context_for(
    ticker: str,
    on: str,
    index: Optional[Index] = None,
    headline_dir=None,
    filing_dir=None,
) -> Context:
    """
    Retrieve everything on disk about one stock around one session.

    `index` is optional and only powers the precedent search. Pass one built
    once for the whole run — building it per ticker would re-read the archive
    503 times.
    """
    headlines = headline_archive.window(
        ticker, end=on, days_back=headline_archive.DEFAULT_WINDOW, directory=headline_dir
    )
    filings = [
        entry
        for entry in filing_archive.window(
            ticker, end=on, days_back=filing_archive.DEFAULT_WINDOW, directory=filing_dir
        )
        if entry.get("text") or entry.get("phrase")
    ]

    precedents: list[Hit] = []
    if index is not None and headlines:
        # Queried with today's headline, and restricted to this ticker and to
        # sessions strictly before this one. Without the date bound the top hit
        # is always the document the query was built from.
        hits = index.search(
            headlines[0]["title"],
            limit=MAX_PRECEDENTS,
            ticker=ticker,
            before=on,
        )
        if hits:
            floor = hits[0].score * MIN_PRECEDENT_SHARE
            precedents = [hit for hit in hits if hit.score >= floor]

    return Context(
        ticker=ticker,
        on=on,
        headlines=headlines,
        filings=filings,
        precedents=precedents,
    )
