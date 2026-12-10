"""
Attention measurement — how much is being written about each stock.

The premise, and why this is worth storing
------------------------------------------

Price history is free and reconstructable: anyone can backfill what a stock's
typical range was last March. News history is not. MarketAux does not sell a
deep cheap archive, Reddit's historical API is gone, and Yahoo serves only the
most recent handful. So a record of *how much coverage each stock was getting,
each day* cannot be bought or backfilled — it can only be accumulated, starting
now. That is the one input here that time makes scarce.

What it unlocks is the same trick the price scan already does, applied to
coverage: **this stock is getting four times its normal attention**. That is a
signal nobody else can compute without having kept the same diary.

Measuring within a 10-article cap
---------------------------------

Yahoo returns ten articles per ticker regardless of how much exists, so a raw
count carries no information — every ticker scores ten. The *span* of those ten
carries a great deal. Measured across the S&P 500:

    NVDA   10 articles spanning   1.7 hours
    TSLA   10 articles spanning  20.5 hours
    KO     10 articles spanning  48.3 hours
    AOS    10 articles spanning 998.1 hours

A 600x range. So attention is expressed as **articles per day** — the count
divided by the window it covers — which is well defined under the cap and
comparable across stocks.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from typing import Any, Optional

logger = logging.getLogger(__name__)

# Yahoo's page size. Stated as a constant because every derived figure here
# depends on knowing the count is capped rather than complete.
ARTICLES_RETURNED = 10

# Filled on first use by _company_names().
_NAMES: Optional[dict[str, str]] = None

# Pacing, learned the hard way. Eight workers with no spacing pushed ~30
# requests a second and Yahoo cut us off with YFRateLimitError after about 315
# of 503 tickers — leaving a third of the universe with no reading at all.
#
# This runs on a cron with a six-hour ceiling, so there is no reason to hurry.
# Three workers spaced a third of a second apart is roughly three requests a
# second and completes the universe in about three minutes.
MAX_WORKERS = 3
REQUEST_SPACING_SECONDS = 0.34

# Yahoo's limiter clears on its own, so a refused request is worth retrying —
# but only with real backoff, since retrying into a limiter that just said no
# is what turns a slow minute into a blocked hour.
MAX_RETRIES = 3
BACKOFF_BASE_SECONDS = 5.0

# A sweep that reached less than this share of the universe was cut off by the
# limiter rather than finished. Used twice: to say so in the log, and to decide
# whether a session already in the archive is complete enough that measuring it
# again would only spend Yahoo's budget to learn the same thing.
SWEEP_COMPLETE_FRACTION = 0.8

# A span shorter than this is treated as this long. Ten articles inside a few
# minutes is a wire-service burst republishing one story, and dividing by a
# near-zero window turns that into an implausible velocity.
#
# It was 1.0 until 2026-11-14, and at 1.0 it was not a guard against bursts —
# it was a ceiling on the whole measure. Ten articles over a one-hour floor is
# 240 a day and nothing can exceed it, so a stock whose ten newest routinely
# arrive inside an hour reports 240 every day regardless of what happened.
#
# NVDA did exactly that on 16 of 28 sessions, which made its *baseline* 240 —
# the ceiling and the normal became the same number, and its largest possible
# multiple became 1.00x. On 2026-11-12 its CEO resigned and it read 216: an
# ordinary Thursday. The measure was not insensitive to the news, it was
# incapable of registering it.
#
# 0.25 moves the ceiling to 960 and leaves the burst guard doing its real job:
# ten articles inside fifteen minutes is still treated as fifteen minutes.
# Only 62 of 14,282 readings ever touched the old floor, so lowering it leaves
# 99.6% of the archive untouched — see CLAMPED_VELOCITY in attention_archive,
# which drops the ones it did corrupt.
MIN_SPAN_HOURS = 0.25

# Beyond this, coverage is so sparse that the exact figure is noise. Caps the
# denominator so a stock with two articles a year does not dominate the low end.
MAX_SPAN_HOURS = 24.0 * 60


def _parse_time(value: str) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


class _Pacer:
    """Spaces requests across every worker thread, not per thread."""

    def __init__(self, interval: float) -> None:
        self._interval = interval
        self._last = 0.0
        self._lock = threading.Lock()

    def wait(self) -> None:
        # The lock is held across the sleep on purpose: releasing it first
        # would let every waiting thread decide simultaneously that enough
        # time had passed, which is the burst this exists to prevent.
        with self._lock:
            delay = self._interval - (time.monotonic() - self._last)
            if delay > 0:
                time.sleep(delay)
            self._last = time.monotonic()


def _rotate(tickers: list[str], on: Optional[str] = None) -> list[str]:
    """
    Start each day's sweep at a different point in the universe.

    If a sweep is cut short, whatever is measured is whatever came first. A
    fixed order means the same alphabetical tail is dropped every time and
    those tickers never accumulate any history at all — the archive would be
    complete for A-through-M and empty for the rest. Rotating by day spreads
    any shortfall evenly. Deterministic so a rerun measures the same order.
    """
    if not tickers:
        return tickers
    day = date.fromisoformat(on).toordinal() if on else date.today().toordinal()
    offset = day % len(tickers)
    return tickers[offset:] + tickers[:offset]


def _fetch_news(ticker: str) -> list[dict[str, Any]]:
    """
    Yahoo's news for one ticker.

    Through the search endpoint rather than `Ticker(...).news`, which began
    returning an empty list on 2026-09-30 — no exception, just nothing. Every
    ticker then failed the two-article guard in measure_one, the nightly sweep
    recorded a universe of silence, and because coverage carries forward the
    site went on showing the last good readings as though they were current. It
    ran that way for six trading days.

    `news_count` asks for the article cap the velocity figure depends on. That
    cap used to be Yahoo's own page size — documented in this module and
    enforced nowhere — so asking for it explicitly is what keeps a reading taken
    today comparable with one taken in September.
    """
    import yfinance as yf

    search = yf.Search(
        ticker,
        news_count=ARTICLES_RETURNED,
        # Everything else this endpoint will return is payload we would throw
        # away: quote matches, user lists, recommendations, navigation.
        max_results=0,
        lists_count=0,
        recommended=0,
        include_cb=False,
    )
    return search.news or []


def _article_entries(articles: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    Dated articles, out of whichever shape Yahoo returned: time, title, source.

    The time is what velocity is computed from and the only field that can
    disqualify an article — one carrying no usable timestamp is dropped rather
    than guessed at, since a fabricated time would put an invented number into
    a record whose only value is that it is real.

    The title and source are along for the ride. They cost nothing: the same
    response already carries them, and the alternative to reading them here is
    fetching the identical articles a second time to find out what the coverage
    was actually about. A missing title is not fatal the way a missing time is
    — it means this article cannot be quoted, not that it cannot be counted.
    """
    entries: list[dict[str, Any]] = []
    for article in articles:
        content = article.get("content", article)

        when: Optional[datetime] = None
        epoch = content.get("providerPublishTime", article.get("providerPublishTime"))
        if epoch is not None:
            try:
                when = datetime.fromtimestamp(int(epoch), tz=timezone.utc)
            except (TypeError, ValueError, OSError, OverflowError):
                when = None
        if when is None:
            when = _parse_time(content.get("pubDate") or content.get("displayTime") or "")
        if when is None:
            continue

        provider = content.get("provider")
        publisher = ""
        if isinstance(provider, dict):
            publisher = provider.get("displayName") or ""
        publisher = publisher or article.get("publisher") or ""

        entries.append(
            {
                "at": when,
                "title": (content.get("title") or article.get("title") or "").strip(),
                "publisher": str(publisher).strip(),
            }
        )
    return entries


def _article_times(articles: list[dict[str, Any]]) -> list[datetime]:
    """
    Publication times, out of whichever shape Yahoo returned.

    Two are in play. The search endpoint gives `providerPublishTime`, a unix
    epoch; the per-ticker endpoint gave ISO strings nested under `content`.
    Both are read, so a Yahoo that restores the second one needs no change here
    — and an article carrying neither is dropped rather than guessed at, since
    a fabricated timestamp would put an invented number into a record whose
    only value is that it is real.
    """
    return [entry["at"] for entry in _article_entries(articles)]


def _company_names() -> dict[str, str]:
    """
    Ticker to display name, read once from the baked-in universe.

    Imported lazily and wrapped in a cache: the headline check needs a name for
    every ticker, and re-reading a 522-entry file 503 times would be the
    silliest cost in the sweep. A universe that cannot be read is not a reason
    to fail — it degrades to matching on the ticker alone.
    """
    global _NAMES
    if _NAMES is None:
        try:
            from app.services.scan.unusual_service import load_universe

            _NAMES = {
                entry["ticker"]: entry.get("name") or ""
                for entry in load_universe()
            }
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not read the universe for names: %s", exc)
            _NAMES = {}
    return _NAMES


def _company_name(ticker: str) -> str:
    return _company_names().get(ticker, "")



# Corporate furniture, stripped before a company name is matched against a
# headline. "Hershey Company (The)" has to match a title saying "Hershey".
_NAME_FURNITURE = {
    "inc", "inc.", "corp", "corp.", "corporation", "company", "co", "co.",
    "the", "ltd", "ltd.", "plc", "holdings", "holding", "group", "class",
    "incorporated", "limited", "&", "and", "sa", "nv", "ag",
}


def _name_tokens(name: str) -> list[str]:
    """
    The parts of a company name worth looking for in a headline.

    Short tokens are dropped along with the furniture: a three-letter fragment
    matches too much to be evidence of anything.
    """
    cleaned = re.sub(r"[()\[\].,]", " ", (name or "").lower())
    words = [token for token in cleaned.split() if token not in _NAME_FURNITURE]
    tokens = [token for token in words if len(token) >= 4]
    if tokens:
        return tokens

    # Nothing long enough survived, which means the whole distinctive name is
    # short: "Aon plc", "3M". Dropping those left the Aon row matching nothing
    # while its own headline said "Aon's Health Solutions", and 3M unmatched
    # against a title beginning "3M, Amazon Web Services Collaborate". A short
    # token is weak evidence in general and decisive when it is the entire
    # name, so the floor drops rather than the company going unmatched.
    return [token for token in words if len(token) >= 2]


def _names_the_company(title: str, ticker: str, name: str) -> bool:
    """
    True when a headline actually names the company it was returned for.

    Yahoo's feed is queried by ticker and answers loosely. On 2026-12-08 it
    handed back "Why Usana Health Services Stock Zoomed Almost 14% Higher
    Today" for HSY, "Barnes & Noble Fiscal Q2 Earnings, Revenue Rise" for FDS
    and an Oil-Dri piece for DRI. The newest article was taken on trust, so a
    Hershey reader was shown Usana's news and the sentence writer dutifully
    described it — faithful to the material it was handed, and about the wrong
    company.

    Deliberately generous. A match keeps the headline, which is exactly what
    happens today, so a false positive changes nothing and a false negative
    costs a row its headline. Erring toward keeping is therefore the safe
    direction, and it is why a bare uppercase ticker counts and why only one
    name token has to land.
    """
    if not title:
        return False

    # A ticker in a title is nearly always a deliberate "(HSY)" style tag.
    # Required uppercase and whole-word: lowercased, tickers like ON, IT, ALL
    # and KEY are ordinary English.
    if len(ticker) >= 2 and re.search(rf"\b{re.escape(ticker)}\b", title):
        return True

    lowered = title.lower()
    return any(
        re.search(rf"\b{re.escape(token)}", lowered)
        for token in _name_tokens(name)
    )


def _pick_headline(
    entries: list[dict[str, Any]], ticker: str, name: str
) -> Optional[dict[str, Any]]:
    """
    The newest headline that names the company, else the newest there is.

    Entries arrive newest first. Preferring a naming headline over a newer
    non-naming one is the whole fix; falling back rather than returning nothing
    is deliberate, because a generic title ("Chip stocks rally on orders") is
    real coverage and dropping it would cost the row its quote for no gain.
    That fallback is also the residual hole: when none of the ten articles names
    the company, the wrong one is still shown and nothing downstream can tell.
    """
    titled = [entry for entry in entries if entry["title"]]
    if not titled:
        return None

    chosen = next(
        (
            entry
            for entry in titled
            if _names_the_company(entry["title"], ticker, name)
        ),
        None,
    )
    if chosen is None:
        logger.debug(
            "No headline for %s names the company; keeping the newest.", ticker
        )
        chosen = titled[0]

    return {
        "title": chosen["title"],
        "publisher": chosen["publisher"],
        "at": chosen["at"].isoformat(),
    }


def measure_one(
    ticker: str, pacer: Optional[_Pacer] = None, name: str = ""
) -> Optional[dict[str, Any]]:
    """
    Measure one ticker's news velocity.

    Returns None when there is too little to measure — fewer than two dated
    articles gives no span, and inventing one would put a fabricated number
    into a historical record whose whole value is that it is real.
    """
    articles = None
    for attempt in range(MAX_RETRIES):
        if pacer:
            pacer.wait()
        try:
            articles = _fetch_news(ticker)
            break
        except Exception as exc:  # noqa: BLE001
            if "rate limit" not in str(exc).lower() or attempt == MAX_RETRIES - 1:
                logger.debug("News fetch failed for %s: %s", ticker, exc)
                return None
            time.sleep(BACKOFF_BASE_SECONDS * (2**attempt))

    if articles is None:
        return None

    entries = _article_entries(articles)
    if len(entries) < 2:
        return None

    entries.sort(key=lambda entry: entry["at"], reverse=True)
    times = [entry["at"] for entry in entries]
    # The newest N, which is what the per-ticker endpoint used to hand back by
    # itself. Velocity is a count over the span that count covers, so letting
    # the number of articles vary with whichever endpoint supplied them would
    # change the scale of every reading and quietly break comparability with
    # everything already in the archive.
    times = times[:ARTICLES_RETURNED]
    entries = entries[:ARTICLES_RETURNED]
    now = datetime.now(timezone.utc)

    span_hours = (times[0] - times[-1]).total_seconds() / 3600.0
    span_hours = max(MIN_SPAN_HOURS, min(MAX_SPAN_HOURS, span_hours))

    return {
        "velocity": round(len(times) / (span_hours / 24.0), 2),
        "articles": len(times),
        "span_hours": round(span_hours, 1),
        # A plain count anyone can sanity-check against the stock's news tab.
        "last_24h": sum(1 for t in times if (now - t).total_seconds() < 86_400),
        "newest": times[0].isoformat(),
        # What the newest coverage actually says. Velocity answers "how much",
        # and for the most-covered names it answers it badly: a stock already
        # at the ten-article cap every day cannot register a spike, so the one
        # story that matters most is the one the multiple is blindest to. A
        # headline is not a fix for that — it is the part of the answer the
        # count was never going to supply.
        #
        # Quoted, attributed, and never summarised here. Compressing a headline
        # is how a scandal becomes "news about the CEO", and this file is read
        # by people deciding whether to care.
        "headline": _pick_headline(entries, ticker, name or _company_name(ticker)),
    }


def measure_attention(
    tickers: list[str],
    on: Optional[str] = None,
) -> dict[str, dict[str, Any]]:
    """
    Measure every ticker, paced to stay under Yahoo's limiter.

    Failures are omitted rather than zeroed: a ticker we could not reach and a
    ticker nobody is writing about are different facts, and recording the first
    as the second would corrupt the median this archive exists to compute.
    """
    ordered = _rotate(tickers, on)
    logger.info("Measuring attention for %d tickers", len(ordered))

    pacer = _Pacer(REQUEST_SPACING_SECONDS)
    started = time.monotonic()

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        names = _company_names()
        results = list(
            pool.map(lambda t: measure_one(t, pacer, names.get(t, "")), ordered)
        )

    measured = {
        ticker: result
        for ticker, result in zip(ordered, results)
        if result is not None
    }

    logger.info(
        "Measured %d of %d tickers in %.0fs",
        len(measured), len(ordered), time.monotonic() - started,
    )
    if len(measured) < len(ordered) * SWEEP_COMPLETE_FRACTION:
        logger.warning(
            "Only %.0f%% of the universe was measured — likely rate limited. "
            "Tomorrow's sweep starts elsewhere in the list, so the shortfall "
            "does not fall on the same tickers twice.",
            len(measured) / len(ordered) * 100,
        )
    return measured
