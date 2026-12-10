#!/usr/bin/env python3
"""
Scan the universe for unusual moves and write the result to a JSON file.

Run on a schedule by .github/workflows/unusual-scan.yml, which commits the
result. The frontend fetches that static file rather than calling a live
server.

Same reasoning as publish_signal_desk.py: this payload is identical for every
viewer and changes only when the market does, so it is a *file*, not a request.
Serving it statically costs nothing, never cold-starts, and does not put a
503-ticker download on the critical path of somebody opening the page.

    python scripts/publish_unusual.py public/unusual.json [--attention]

The price scan is cheap and runs hourly. `--attention` additionally sweeps
every ticker's news to measure and archive coverage, which takes about nine
minutes and is worth doing once a day, after the close: the archive keeps one
observation per trading day, so the other eight runs would spend the same
Yahoo budget to overwrite the same row.

Writes a second file beside it — `snapshot.json` — carrying every measured
ticker rather than only the notable ones. That is what the per-stock pages and
any home-screen widget read: a page for AAPL needs AAPL's numbers whether or
not AAPL had an interesting day, and fetching them per visitor would put an
unauthenticated API call behind every page view and every widget refresh.
"""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

# Make `app` importable when run from the repository's backend directory.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.services.corpus import (  # noqa: E402
    filing_archive,
    grounded,
    headline_archive,
    retrieve,
    search,
    sentence_archive,
)
from app.services.scan import attention_archive, headline_store  # noqa: E402
from app.services.scan.attention_service import (  # noqa: E402
    SWEEP_COMPLETE_FRACTION,
    measure_attention,
)
from app.services.ingestion.filings import (  # noqa: E402
    edgar_client,
    filing_fetcher,
    filing_text,
)
from app.services.scan.unusual_service import UNUSUAL_MULTIPLE, scan  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
logger = logging.getLogger("publish_unusual")

DEFAULT_OUTPUT = Path("public/unusual.json")


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    flags = {a for a in sys.argv[1:] if a.startswith("--")}

    output = Path(args[0]) if args else DEFAULT_OUTPUT
    with_attention = "--attention" in flags
    with_filings = "--filings" in flags

    result = scan()

    if not result.get("available"):
        # Publishing an "unavailable" payload would replace a good file with a
        # broken one on any transient upstream failure. Keep the previous
        # snapshot instead — stale data beats no data here.
        logger.error("Scan failed: %s", result.get("reason"))
        logger.error("Leaving the existing file untouched.")
        return 1

    # A scan that measured almost nothing usually means the download returned
    # empty frames rather than that the market vanished. Publishing it would
    # quietly replace a real reading with "0 of 503 scanned".
    if result["scanned"] < result["universe"] * 0.5:
        logger.error(
            "Only %d of %d tickers produced usable data; not publishing.",
            result["scanned"], result["universe"],
        )
        return 1

    # The snapshot is an order of magnitude larger than the feed and is read by
    # different clients, so it ships as its own file. Anything fetching the
    # feed for five headlines should not pay for 503 rows.
    snapshot_rows = result.pop("snapshot", [])

    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, indent=2) + "\n")

    # Measure and archive coverage before writing anything, so the published
    # files and the archive describe the same session.
    archive_days: int | None = None

    # The workflow asks for a sweep on the post-close run. Whether one is
    # *needed* is a question about what the archive already holds, not about
    # which trigger fired — see _already_swept.
    sweep = with_attention and not _already_swept(
        result["as_of"], len(snapshot_rows), _last_measured()
    )

    if sweep:
        attention = _record_attention(snapshot_rows, result["as_of"])
        archive_days = _archive_days()
        for row in snapshot_rows:
            reading = attention.get(row["t"])
            if reading:
                row["v"] = reading["velocity"]
                if reading.get("multiple") is not None:
                    row["vx"] = reading["multiple"]

        # Headlines are stored before they are attached, so the seven scans
        # that follow this one have something to carry forward. Storing is
        # allowed to fail without taking the publish down with it.
        try:
            headline_store.save(
                {
                    ticker: reading["headline"]
                    for ticker, reading in attention.items()
                    if reading.get("headline")
                },
                on=result["as_of"],
            )
        except Exception as exc:  # noqa: BLE001
            logger.error("Could not write the headline store: %s", exc)

        # And into the archive, which keeps them. The store above is the hot
        # path the next seven scans read and is overwritten daily; this is the
        # record, and it is the only chance to take it — a headline is
        # unbuyable after the fact, so a session that is not archived tonight
        # is a session missing from the corpus forever.
        try:
            headline_archive.append(
                {
                    ticker: reading["headline"]
                    for ticker, reading in attention.items()
                    if reading.get("headline")
                },
                on=result["as_of"],
            )
        except Exception as exc:  # noqa: BLE001
            logger.error("Could not archive the headlines: %s", exc)

        # A sweep that measured nothing must not erase what the last one found.
        # measure_attention omits tickers it could not reach rather than zeroing
        # them, so a row with no `v` here means "we failed to look", never "no
        # coverage" — and the archive's last reading is a better answer than the
        # field vanishing from the snapshot.
        #
        # This is not hypothetical. On 2026-09-26 GitHub started the post-close
        # cron 2h24m late, after the sweep had already run on time; the second
        # sweep came back empty, published a snapshot with no coverage on any of
        # 503 rows, and — being the last publish before the weekend — left the
        # site that way for two days.
        _carry_forward_attention(snapshot_rows, result["as_of"])
    else:
        # Carry forward the last sweep's figures rather than dropping them —
        # coverage moves slowly enough that yesterday's reading beats none, and
        # an hourly run publishing a snapshot with no `v` field would make the
        # attention data appear and disappear through the day.
        #
        # This is also where a skipped sweep lands. The carry-forward reads this
        # session's own readings back out of the archive, so the snapshot comes
        # out the same as a re-sweep would have made it, without spending
        # another nine minutes of Yahoo's budget to get there.
        _carry_forward_attention(snapshot_rows, result["as_of"])
        archive_days = _archive_days()

    # Filings are decoration on the price scan, never a reason it fails to
    # publish. Phase 0 measured a filing on 35.7% of moves worth 2x a stock's
    # typical day against 5.1% of days overall, which is why this is attached
    # to every row rather than computed as a signal of its own: the scan
    # already knows which moves were unusual.
    _attach_headlines(snapshot_rows)

    if with_filings:
        _attach_filings(snapshot_rows, result["as_of"])

    # Last, because it reads what the two steps above just attached. Written on
    # the sweep and read back by the seven scans that follow — see
    # _attach_explanations.
    _attach_explanations(snapshot_rows, result["as_of"], generate=sweep)

    # Read again rather than reusing the figure the guard was given: a sweep
    # that just ran has changed the answer, and publishing the pre-sweep count
    # would report every successful sweep as the shortfall it just fixed.
    measured = _last_measured()

    snapshot_path = output.parent / "snapshot.json"
    snapshot_path.write_text(json.dumps({
        "as_of": result["as_of"],
        "generated_at": result["generated_at"],
        "count": len(snapshot_rows),
        # How many sessions the attention archive holds — the number, never the
        # readings. It is what tells a reader whether `vx` is missing because
        # coverage was ordinary or because there is not yet enough history to
        # say, and publishing a count gives away nothing the archive protects.
        "archive_days": archive_days,
        "archive_days_needed": attention_archive.MIN_HISTORY_FOR_BASELINE,
        # How much of a session the sweep actually reached, and which session
        # that was. A row's `v` cannot answer this: since coverage carries
        # forward, a reading may be this run's measurement or the archive's last
        # good one, and the row looks the same either way. So a sweep reaching
        # 300 of 503 publishes a snapshot indistinguishable from one reaching
        # all 503 — which is how that went unnoticed until the sweep guard's
        # behaviour gave it away.
        #
        # Expect this to name the previous session for most of a trading day.
        # The sweep runs after the close, so until it does, the newest session
        # the archive can speak for is yesterday's. That is the normal state,
        # not a fault, which is why the date travels with the count.
        "coverage_measured": measured[1] if measured else None,
        "coverage_measured_on": measured[0] if measured else None,
        # Short keys keep this small; this block is the schema.
        "fields": {
            "t": "ticker", "n": "company name", "s": "sector",
            "p": "price", "c": "change percent today",
            "x": "multiple of this stock's typical daily move",
            "d": "typical daily move percent", "w": "change percent over two weeks",
            "h": "one-sentence description", "st": "rising | falling | steady",
            "ctx": "how this move compares to its sector and the market",
            "mkt": "the market's move today (median of the universe)",
            "sec": "this sector's move today (median of its members)",
            "v": "news articles per day",
            "vx": "multiple of this stock's normal coverage (absent until "
                  "there is enough history to say)",
            "nw": "the newest headline about this company at the last "
                  "sweep: {h: headline, src: publisher, at: when it was "
                  "published}. Quoted, not summarised, and not evidence of "
                  "anything — it is what was being written, not why the "
                  "stock moved.",
            "y": "what this company's coverage was about, written from the "
                 "archived headlines and 8-K text: {s: the sentence, src: "
                 "llm | template}. Only on rows that moved or were covered "
                 "unusually. Describes the coverage, never its effect on the "
                 "price.",
            "f": "the 8-K this company filed for this session, if any: "
                 "{i: item codes, p: what it reported, a: when EDGAR accepted "
                 "it}. A filing on the same day is adjacency, not cause.",
        },
        "stocks": snapshot_rows,
    }, separators=(",", ":")) + "\n")

    logger.info("Wrote %s — %d tickers", snapshot_path, len(snapshot_rows))
    logger.info(
        "Scanned %d tickers for %s: %d unusual (%d up, %d down)",
        result["scanned"], result["as_of"],
        result["unusual_count"], result["rising"], result["falling"],
    )
    for move in result["movers"][:5]:
        logger.info("  %s", move["headline"])

    return 0


def _archive_days() -> int | None:
    """
    How many sessions the archive actually holds readings for.

    Counting dates is a different question, and for a while it was the one being
    answered. A sweep that measured nothing appended a date with every ticker
    null, and five of those reached the archive before anyone noticed — each one
    adding to the figure the site publishes as progress towards `vx`.

    The gate was never fooled: baseline() counts non-null observations, so `vx`
    stayed correctly absent. Only the published count was wrong, which is its
    own kind of harm — a progress figure that reaches 20 while the thing it is
    counting towards does not arrive reads as a bug in `vx`.

    record() no longer writes empty sessions, but the ones already written are
    in a repository this cannot edit, so the count has to discount them here.

    Sessions measured by a superseded news source are discounted for the same
    reason — see ATTENTION_SOURCE_CHANGED. They are real readings and they stay
    in the archive, but a baseline will not use them, and this number exists to
    say how close `vx` is. Counting days that cannot contribute would put the
    site back where it was last week: a progress figure reaching 20 while the
    thing it counts towards never arrives, which reads as a bug in `vx`.
    """
    try:
        archive = attention_archive.load()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not measure the archive: %s", exc)
        return None

    dates = archive.get("dates") or []
    series = list(archive.get("velocity", {}).values())
    # Positional: every series is padded to align with `dates`, so column i is
    # that date for every ticker.
    return sum(
        1
        for i, day in enumerate(dates)
        if day >= attention_archive.ATTENTION_SOURCE_CHANGED
        and any(i < len(s) and s[i] is not None for s in series)
    )


def _attach_filings(rows: list[dict], as_of: str | None) -> None:
    """
    Hang each company's 8-K for this session on its row.

    Nothing here says a filing caused a move, and the wording downstream must
    not either — the two happened on the same day, which the reader can see and
    judge. What this adds is the fact that a reader would otherwise have to go
    to EDGAR for.
    """
    if not as_of:
        return

    # A stock that moved unusually is checked even when no index lists it —
    # the intraday index does not exist yet, and those are the rows where a
    # filing is most likely and most worth having.
    flagged = [row["t"] for row in rows if (row.get("x") or 0) >= UNUSUAL_MULTIPLE]

    try:
        filings = filing_fetcher.filings_for_session(
            [row["t"] for row in rows], as_of, always_check=flagged
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not read filings: %s", exc)
        return

    attached = 0
    for row in rows:
        filing = filings.get(row["t"])
        # A filing whose only items were exhibit housekeeping has nothing to
        # say, so it is left off rather than rendered as an empty explanation.
        if filing and filing.phrase:
            row["f"] = filing.as_row()
            attached += 1

    logger.info("Attached %d filings to the snapshot", attached)
    _archive_filing_text(filings, as_of)


def _archive_filing_text(filings: dict, as_of: str) -> None:
    """
    Fetch each filing's document and archive its text.

    One extra request per filing, through the same paced EDGAR client as
    everything else — the limit is ten a second and a session brings a few dozen
    8-Ks, so there is no quota to run down here. That is the whole reason this
    is the corpus worth building: SEC filings are public-domain records with no
    licensing question and no daily cap, which is true of no news source we have.

    The text never reaches the published snapshot. It is evidence, kept privately
    and read by the sentence writer; what a reader gets is the sentence and the
    link that was always there.
    """
    if not filings:
        return

    archived: dict[str, dict] = {}
    with_text = 0

    try:
        with edgar_client.new_client() as client:
            for ticker, filing in filings.items():
                text = ""
                if filing.url:
                    text = filing_text.fetch(filing.url, client=client)
                    if text:
                        with_text += 1
                archived[ticker] = {
                    "items": filing.items,
                    "phrase": filing.phrase or "",
                    "accepted_at": filing.accepted_at,
                    "url": filing.url or "",
                    "text": text,
                }
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not read filing documents: %s", exc)

    if not archived:
        return

    try:
        filing_archive.append(archived, on=as_of)
    except Exception as exc:  # noqa: BLE001
        logger.error("Could not archive the filings: %s", exc)
        return

    logger.info(
        "Archived %d filings for %s, %d with extracted text.",
        len(archived), as_of, with_text,
    )


def _attach_explanations(
    rows: list[dict], as_of: str | None, generate: bool = False
) -> None:
    """
    Give the notable rows a sentence saying what their coverage was about.

    Written once, on the sweep, and read back by the seven scans that follow.
    Regenerating hourly would spend eight times the model calls on an unchanged
    corpus and — because the model is not deterministic — would reword the same
    facts on every refresh. See sentence_archive.

    Only the notable ones. A sentence per ticker per evening would be 503 model
    calls for 503 rows of which most say nothing more than "ordinary day, no
    coverage worth describing" — and the free tier it runs on would not take it.
    So this is spent where a reader is actually asking the question: a price move
    worth twice the stock's typical day, or coverage at three times its own
    baseline. Those are the rows the site already flags.

    Nothing here fetches. Every source is on disk, put there by this sweep or an
    earlier one, which is what keeps the Marketaux quota out of the publish path
    entirely.

    Failure is per-row and silent in the output: a stock with no sentence looks
    like a stock whose coverage we could not characterise, which is the truth.
    """
    if not as_of:
        return

    if not generate:
        _carry_forward_explanations(rows, as_of)
        return

    notable = [
        row
        for row in rows
        if (row.get("x") or 0) >= UNUSUAL_MULTIPLE
        or (row.get("vx") or 0) >= attention_archive.UNUSUAL_ATTENTION_MULTIPLE
    ]
    if not notable:
        logger.info("No notable rows this session, so no sentences to write.")
        return

    # Built once for the run. Per ticker it would re-read the whole archive 503
    # times to answer a question that is the same shape every time.
    try:
        index = search.build()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not index the corpus (%s); no precedents.", exc)
        index = None

    written = 0
    templated = 0
    for row in notable:
        try:
            context = retrieve.context_for(row["t"], as_of, index=index)
            if context.empty:
                continue
            result = grounded.grounded_writer.explain(context)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not explain %s: %s", row["t"], exc)
            continue

        if not result.get("text"):
            continue

        # A template sentence with only a headline behind it says exactly what
        # `nw` already shows the reader, verbatim, on the line above. Two
        # renderings of one headline is not a description, so the row keeps the
        # quote and skips the sentence. With a filing behind it the template
        # does add something — what the company itself disclosed — and with the
        # model it is a characterisation rather than a repetition.
        if result["source"] == "template" and not context.filings:
            continue

        row["y"] = {"s": result["text"], "src": result["source"]}
        written += 1
        if result["source"] == "template":
            templated += 1

    logger.info(
        "Wrote %d sentences over %d notable rows (%d from the template).",
        written, len(notable), templated,
    )

    if written:
        try:
            sentence_archive.append(
                {row["t"]: row["y"] for row in notable if row.get("y")}, on=as_of
            )
        except Exception as exc:  # noqa: BLE001
            # The sentences are on the rows already and will publish. Losing the
            # archive costs the next seven scans their carry-forward, not this one
            # its output.
            logger.error("Could not archive the sentences: %s", exc)


def _carry_forward_explanations(rows: list[dict], as_of: str) -> None:
    """
    Put the last sweep's sentences back on the rows.

    The same arrangement as the headline store and for the same reason: without
    it a sentence would appear at 21:43 and vanish at the next morning's first
    scan, on a site whose whole claim is that it tells you what the coverage was
    about.

    A sentence is only carried onto a row that is still notable. One written for
    a stock that moved 3x yesterday and is flat today is a description of
    yesterday, and leaving it on the row would read as today's.
    """
    day, entries = sentence_archive.latest(as_of)
    if not entries:
        return

    carried = 0
    for row in rows:
        if (row.get("x") or 0) < UNUSUAL_MULTIPLE and (
            row.get("vx") or 0
        ) < attention_archive.UNUSUAL_ATTENTION_MULTIPLE:
            continue
        entry = entries.get(row["t"])
        if entry and entry.get("s"):
            row["y"] = {"s": entry["s"], "src": entry.get("src") or "template"}
            carried += 1

    logger.info("Carried %d sentences forward from %s.", carried, day)


def _attach_headlines(rows: list[dict]) -> None:
    """
    Give each row the newest headline about it, from the last sweep.

    This runs on every scan, not just the sweeping one. The store is written
    by the post-close run and read by the seven that follow, which is what
    stops the headlines appearing at 21:43 and vanishing at 14:13 the next
    day.

    Deliberately unconditional on `vx`. The stocks whose coverage multiple can
    never rise — the ten-article cap puts NVDA's ceiling at 1.00x its own
    baseline, and thirteen other names below 3.0x — are exactly the ones a
    reader most wants a headline for. Gating this on the flag would withhold
    it from precisely the cases the flag is blind to.
    """
    store = headline_store.load()
    entries = store.get("headlines", {})
    if not entries:
        return

    attached = 0
    for row in rows:
        entry = entries.get(row["t"])
        if not entry or not entry.get("title"):
            continue
        row["nw"] = {
            "h": entry["title"],
            "src": entry.get("publisher") or None,
            "at": entry.get("at") or None,
        }
        attached += 1

    logger.info(
        "Attached headlines to %d of %d rows (stored for %s).",
        attached, len(rows), store.get("as_of"),
    )


def _carry_forward_attention(rows: list[dict], as_of: str | None) -> None:
    """
    Fill each row's velocity from the most recent archived reading.

    Only rows that have none. A row already carrying `v` was measured by this
    run, and today's reading always beats the archive's.
    """
    missing = [row for row in rows if row.get("v") is None]
    if not missing:
        return

    try:
        # Only enough history to compute a baseline. This runs hourly and the
        # store is kept forever, so reading every shard would mean parsing
        # years of readings to answer a question about the last six months.
        archive = attention_archive.load(
            window=attention_archive.BASELINE_WINDOW_DAYS
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not read the attention archive: %s", exc)
        return

    if not archive.get("dates"):
        return

    filled = 0
    for row in missing:
        series = archive["velocity"].get(row["t"]) or []
        latest = next((v for v in reversed(series) if v is not None), None)
        if latest is None:
            continue
        row["v"] = latest
        multiple = attention_archive.attention_multiple(archive, row["t"], latest)
        if multiple is not None:
            row["vx"] = multiple
        filled += 1

    # Said out loud, and at warning level when it is most of the universe. A
    # fallback that repairs the snapshot silently is a fallback that hides a
    # sweep which has stopped working.
    if filled:
        log = logger.warning if len(missing) > len(rows) * 0.2 else logger.info
        log(
            "Carried coverage forward for %d of %d rows that this run did not "
            "measure.",
            filled, len(rows),
        )


def _last_measured() -> tuple[str, int] | None:
    """
    The most recent session the archive holds readings for, and how many.

    One question with two callers: the sweep guard asks it to decide whether
    this session still needs measuring, and the snapshot publishes the answer so
    the figure is visible without reading a deploy log.

    That second caller is the point. Since coverage carries forward, a row's `v`
    may be this run's measurement or the archive's last good reading, and
    nothing on the row tells them apart — so a sweep reaching only part of the
    universe looks identical to one that reached all of it. Four nights of real
    data say that is happening on about half of them, and the only reason the
    archive fills up anyway is that GitHub runs the post-close cron late enough
    for the guard to order a second sweep. Nobody chose that as a dependency.
    """
    try:
        # One day is all this asks about, and `load` truncates each series to
        # the same window — so a ticker measured earlier today ends in its
        # reading, and one that was missed ends in None.
        # One day is all this asks about, and `load` truncates each series to
        # the same window — so a ticker measured on that day ends in its
        # reading, and one that was missed ends in None.
        archive = attention_archive.load(window=1)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not read the attention archive: %s", exc)
        return None

    dates = archive.get("dates") or []
    if not dates:
        return None

    measured = sum(
        1
        for series in archive["velocity"].values()
        if series and series[-1] is not None
    )
    return dates[-1], measured


def _already_swept(
    as_of: str | None, universe: int, last: tuple[str, int] | None
) -> bool:
    """
    Whether the archive already holds a complete reading for this session.

    The sweep is meant to run once a day, after the close, and the workflow used
    to enforce that by checking which cron fired. That cannot work: the scan is
    triggered from two places, and on 2026-09-26 GitHub started the post-close
    cron 2h24m late — after the external dispatcher had already swept on time.
    The run swept a second time, measured nothing, and published a snapshot with
    no coverage on any of 503 rows. Asking the archive what it holds is a
    question that stays correct however late a trigger arrives.

    A partial reading is not enough to skip on. A sweep the limiter cut off is
    precisely the case where measuring again is worth the budget, so the bar is
    the same fraction attention_service uses to call a sweep short.
    """
    if not as_of or last is None:
        return False

    measured_on, measured = last
    if measured_on != as_of:
        return False

    if measured < universe * SWEEP_COMPLETE_FRACTION:
        logger.info(
            "The archive holds only %d of %d readings for %s — sweeping again.",
            measured, universe, as_of,
        )
        return False

    logger.info(
        "The archive already holds %d readings for %s; skipping the sweep and "
        "carrying them forward instead.",
        measured, as_of,
    )
    return True


def _record_attention(rows: list[dict], as_of: str | None) -> dict[str, dict]:
    """
    Measure today's coverage, append it to the archive, and return it enriched
    with each stock's multiple of its own normal.

    Failures here must not stop the scan from publishing. Price data is the
    product; attention is an addition to it, and losing a day of the archive is
    a smaller harm than replacing a good published file with nothing.
    """
    tickers = [row["t"] for row in rows]
    # The company names travel with the tickers so the sweep can tell a
    # headline about this company from one Yahoo's feed merely filed under it.
    companies = {row["t"]: row["n"] for row in rows if row.get("n")}
    try:
        measurements = measure_attention(tickers, on=as_of, companies=companies)
    except Exception as exc:  # noqa: BLE001
        logger.error("Attention measurement failed: %s", exc)
        return {}

    logger.info("Attention archive: %s", attention_archive.ARCHIVE_PATH)
    try:
        archive = attention_archive.record(measurements, on=as_of)
    except Exception as exc:  # noqa: BLE001
        logger.error("Could not write the attention archive: %s", exc)
        return measurements

    unusual = 0
    for ticker, reading in measurements.items():
        multiple = attention_archive.attention_multiple(
            archive, ticker, reading["velocity"]
        )
        reading["multiple"] = multiple
        if multiple and multiple >= attention_archive.UNUSUAL_ATTENTION_MULTIPLE:
            unusual += 1

    days = len(archive.get("dates", []))
    if days < attention_archive.MIN_HISTORY_FOR_BASELINE:
        logger.info(
            "Attention archive holds %d of the %d days needed before coverage "
            "can be called unusual.",
            days, attention_archive.MIN_HISTORY_FOR_BASELINE,
        )
    else:
        logger.info("%d stocks are getting unusual coverage", unusual)

    return measurements


if __name__ == "__main__":
    raise SystemExit(main())
