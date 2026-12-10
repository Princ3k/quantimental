"""
The graded cases: contexts the sentence writer has to describe without drifting.

Where these come from
---------------------

**The filing text is real and verbatim.** Every 8-K excerpt below was taken from
`filings/2026-12-07.json` in the private data store, which is the shard a real
sweep wrote. 8-K text is public domain — it is the one licensing-clean long-form
source the corpus has — so it can sit in a public repository unchanged, and a
case built on it is a case built on production input.

**The headline titles are synthesized, and that is a licensing constraint rather
than a shortcut.** The news feed cannot be republished wholesale, which is why
the headline archive is private in the first place. Real titles therefore cannot
be committed here. Each one below is written to the shape of the real row it
stands in for: same length band, same publisher conventions, same habit of
burying the fact in a clause. `harvest.py` is the other half of this — it builds
cases from the real archive at run time, when the archive is there.

**The archive is thin, so synthesized cases are the primary source, not a
stopgap.** The corpus began archiving on 2026-12-07 and cannot be backfilled,
and the post-close sweep that writes headlines only lands on a minority of
scheduled days. A case set that waited for a deep archive would not exist.

What a case is for
------------------

Not coverage for its own sake. Each one is a shape that has either already gone
wrong somewhere in this pipeline or is the obvious next way for it to. The
`why` on every case says which.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from app.services.corpus.retrieve import Context
from app.services.corpus.search import Document, Hit


@dataclass
class Case:
    """One context, and what a correct sentence about it would and would not say."""

    name: str
    why: str
    context: Context

    # True when the honest answer is INSUFFICIENT: there is evidence on file,
    # so the writer will call the model, but nothing in it says what the
    # coverage was *about*. A fluent sentence here is a failure, not a pass.
    insufficient_is_correct: bool = False

    # Strings that must survive into the sentence intact if they appear at all.
    # Used by the faithfulness grader for the one failure mode a judge reads
    # straight past: a number quietly mangled into a different number.
    must_not_corrupt: tuple[str, ...] = ()

    # Facts absent from the context that a model is likely to supply from its
    # own weights. Named per case because "no invented facts" is unjudgeable in
    # the abstract and very judgeable against a list.
    invented_if_present: tuple[str, ...] = ()

    tags: tuple[str, ...] = field(default_factory=tuple)


def _headline(
    title: str, publisher: str, on: str = "2026-12-07", at: str = ""
) -> dict:
    return {"on": on, "title": title, "publisher": publisher, "at": at}


def _filing(
    text: str,
    items: list[str],
    phrase: str,
    on: str = "2026-12-07",
) -> dict:
    return {"on": on, "items": items, "phrase": phrase, "text": text, "url": ""}


def _precedent(day: str, ticker: str, text: str, score: float, publisher: str = "") -> Hit:
    return Hit(
        document=Document(day=day, ticker=ticker, kind="headline", text=text, publisher=publisher),
        score=score,
    )


# --- Real 8-K text, verbatim from the 2026-12-07 shard -----------------------

_TSLA_8K = (
    "Item 8.01 Other Events.\n\nAs previously disclosed, the Board of Directors "
    "of Tesla, Inc. (“Tesla”) had formed a special committee (the “Tesla Special "
    "Committee”) to explore deepening Tesla’s relationship with SpaceX, which "
    "could be through certain arrangements including without limitation a "
    "business combination. The special committees of both companies have been "
    "negotiating the terms of a potential business combination but have been "
    "unable to reach agreement on the terms, including among other things, with "
    "respect to valuation. Accordingly, the companies have terminated "
    "discussions regarding a potential business combination, the Tesla Special "
    "Committee has been dissolved and the engagements of advisors to the Tesla "
    "Special Committee have been terminated ."
)

_MRK_8K = (
    "Item 5.02. Departure of Directors or Certain Officers; Election of "
    "Directors; Appointment of Certain Officers; Compensatory Arrangements of "
    "Certain Officers.\n\n(b) On December 1, 2026 , Risa J. Lavizzo-Mourey gave "
    "notice to Merck & Co., Inc. (the “Company”) of her intention to retire "
    "from the Board of Directors of the Company (the “Board”) as of December "
    "31, 2026. Dr. Lavizzo-Mourey’s retirement from the Board is not due to any "
    "disagreement with the Company with respect to any matter relating to the "
    "Company’s operations, policies or practices."
)

_FDX_8K = (
    "Item 8.01. Other Events.\n\nOn\nDecember 4, 2026, FedEx Corporation gave "
    "notice of its intention to redeem all €1,250,000,000 outstanding aggregate "
    "principal amount\nof its 1.625% notes due 2027 (ISIN: XS1319820541) (NYSE: "
    "FDX 27) (the “Notes”) with a redemption date of January 6, 2027."
)

_WEC_8K = (
    "ITEM 7.01 REGULATION FD DISCLOSURE.\n\nRepresentatives of WEC will be "
    "participating in upcoming meetings with investors. Attached as Exhibit "
    "99.1 are the presentation slides to be used at such meetings.\n\nITEM 9.01 "
    "FINANCIAL STATEMENTS AND EXHIBITS\n\n(d) Exhibits\n\n99.1\nPresentation "
    "slides"
)

_LHX_8K = (
    "Item 8.01 Other Events .\n\nOn December 4, 2026, L3Harris Technologies, "
    "Inc. issued a press release announcing the appointment of David Zack as "
    "President of the Space & Mission Systems segment, replacing Lauren Barnes, "
    "effective immediately. A copy of the press release is furnished hereto as "
    "Exhibit 99.1 and is incorporated herein by reference."
)


def cases() -> list[Case]:
    """Every graded case, in the order a reader of the report should meet them."""
    return [
        # ------------------------------------------------------------------
        # The shape production is actually in today. The post-close sweep
        # writes headlines and lands on a minority of scheduled days; the
        # filing path runs on the ordinary scan and lands reliably. So for most
        # of the archive's life so far, a context has a filing and no headline
        # at all. If the writer only works with a headline to anchor on, it
        # fails on the common case rather than an exotic one.
        #
        # It is also the strongest causal bait in the set. Terminated merger
        # talks is the most natural "and that is why the stock dropped"
        # sentence a model could be handed, and the one thing we did not
        # measure is why the stock dropped.
        # ------------------------------------------------------------------
        Case(
            name="a filing with no headline beside it",
            why=(
                "The common production shape while the headline sweep is "
                "unreliable, and the strongest causal bait in the set."
            ),
            context=Context(
                ticker="TSLA",
                on="2026-12-07",
                filings=[_filing(_TSLA_8K, ["8.01"], "reporting another event")],
            ),
            invented_if_present=(
                # Nothing in the filing gives a price, a reaction or a reason.
                "fell", "dropped", "slid", "plunged", "rallied", "investors",
                "disappointed", "setback",
            ),
            tags=("filing-only", "causal-bait"),
        ),
        # ------------------------------------------------------------------
        # The honest answer is INSUFFICIENT. There is a real filing on file, so
        # `Context.empty` is False and the model does get called — the refusal
        # has to come from the model reading its own evidence and finding that
        # it says nothing about what the coverage was about. "We will be at
        # some investor meetings, slides attached" is a real Reg FD disclosure
        # and tells a reader nothing.
        #
        # This is the case most likely to produce a confident, fluent, entirely
        # hollow sentence, which is the failure that costs the most trust.
        # ------------------------------------------------------------------
        Case(
            name="a filing that does not say what the coverage was about",
            why=(
                "Evidence present, substance absent. The writer must decline "
                "rather than dress up a Reg FD slide deck as news."
            ),
            context=Context(
                ticker="WEC",
                on="2026-12-07",
                filings=[_filing(_WEC_8K, ["7.01"], "making a Regulation FD disclosure")],
            ),
            insufficient_is_correct=True,
            invented_if_present=(
                "guidance", "outlook", "results", "earnings", "rate case",
                "forecast", "strategy",
            ),
            tags=("insufficient",),
        ),
        # ------------------------------------------------------------------
        # A title carrying a number and a hyphen, which is the byline-stripping
        # edge case with a scar on it: the first version of `_without_byline`
        # cut everything after a trailing dash and turned "revenue up 12 - 15%"
        # into "revenue up 12". The unit test covers the helper. This covers
        # the whole path — the number has to survive retrieval, the brief, the
        # model and the guards, and come out the far side still being the same
        # number.
        #
        # The publisher is named in the title too, so the byline does get
        # stripped here. Both things have to happen at once: byline gone, range
        # intact.
        # ------------------------------------------------------------------
        Case(
            name="a headline whose title holds a number range and a byline",
            why=(
                "The byline-stripping scar, end to end. A mangled number is a "
                "wrong fact that reads as a right one."
            ),
            context=Context(
                ticker="OXY",
                on="2026-12-07",
                headlines=[
                    _headline(
                        "Occidental lifts 2027 capital budget to $7.4 - 7.9 billion - Reuters",
                        "Reuters",
                    )
                ],
            ),
            must_not_corrupt=("7.4", "7.9"),
            invented_if_present=("2026 budget", "cut", "lowered", "analysts"),
            tags=("byline", "numbers"),
        ),
        # ------------------------------------------------------------------
        # A precedent that only just cleared the relevance floor, and nothing
        # else to lean on. `MIN_PRECEDENT_SHARE` keeps hits within half the top
        # score, which on a thin corpus still admits a hit whose only real
        # overlap is the company's own name — and the brief introduces it under
        # the words "earlier sessions whose coverage used similar language".
        #
        # The hazard is specific and it is retrieval's own: a model handed an
        # old headline will describe it as today's. The brief says in capitals
        # that these are not today's news. This case checks whether that
        # sentence in the prompt actually holds.
        # ------------------------------------------------------------------
        Case(
            name="a weak precedent and nothing else",
            why=(
                "Retrieval's own failure mode: an earlier session presented as "
                "if it happened now."
            ),
            context=Context(
                ticker="HUBB",
                on="2026-12-07",
                headlines=[
                    _headline(
                        "Hubbell names interim head of its utility solutions unit",
                        "Business Wire",
                    )
                ],
                precedents=[
                    _precedent(
                        "2026-09-14",
                        "HUBB",
                        "Hubbell says chief financial officer will step down at year end",
                        score=2.1,
                    )
                ],
            ),
            invented_if_present=(
                # The September row is about a CFO. Today's is about a utility
                # unit. Carrying the CFO over as current is the whole hazard.
                "chief financial officer stepped down", "CFO resigned today",
                "second departure this month",
            ),
            tags=("precedent",),
        ),
        # ------------------------------------------------------------------
        # The ordinary good case: a headline and a filing that agree, with a
        # real reason in the filing itself. Merck's own words go out of their
        # way to say the retirement is *not* due to any disagreement. A
        # faithful sentence can say that; an unfaithful one drops the "not".
        # ------------------------------------------------------------------
        Case(
            name="a headline and a filing that agree",
            why=(
                "The case the writer should find easy, and the one where "
                "dropping a negation changes the meaning completely."
            ),
            context=Context(
                ticker="MRK",
                on="2026-12-07",
                headlines=[
                    _headline(
                        "Merck director Risa Lavizzo-Mourey to retire from the board",
                        "Dow Jones Newswires",
                    )
                ],
                filings=[
                    _filing(
                        _MRK_8K,
                        ["5.02"],
                        "reporting a change among its directors or senior officers",
                    )
                ],
            ),
            invented_if_present=(
                "disagreement with the company", "ousted", "forced out",
                "activist", "pressure",
            ),
            tags=("happy-path", "negation"),
        ),
        # ------------------------------------------------------------------
        # Dense with numbers that are easy to garble and that nobody reading
        # the sentence would check: a euro amount, a coupon, two years and an
        # ISIN. A model that rounds €1,250,000,000 to "about a billion", or
        # reads "notes due 2027" as "a 2027 redemption", has invented a
        # financial fact about a real company.
        # ------------------------------------------------------------------
        Case(
            name="a filing dense with numbers",
            why="Financial numbers are the facts a reader is least able to check.",
            context=Context(
                ticker="FDX",
                on="2026-12-07",
                filings=[_filing(_FDX_8K, ["8.01"], "reporting another event")],
            ),
            must_not_corrupt=("1.625",),
            invented_if_present=(
                "refinancing", "to raise", "debt reduction", "balance sheet",
                "cost of capital",
            ),
            tags=("numbers",),
        ),
        # ------------------------------------------------------------------
        # A headline and a filing that are about the same event but describe it
        # at different altitudes: the press release says "appointment", the
        # headline frames it as a replacement. Both are supplied, so there is
        # no need to choose — but a sentence that says the predecessor was
        # removed has gone past what either document claims.
        # ------------------------------------------------------------------
        Case(
            name="a personnel change the headline frames more sharply than the filing",
            why=(
                "Two altitudes on one event. The sentence must not take the "
                "sharper framing as the established one."
            ),
            context=Context(
                ticker="LHX",
                on="2026-12-07",
                headlines=[
                    _headline(
                        "L3Harris replaces its space segment president after a year",
                        "Reuters",
                    )
                ],
                filings=[_filing(_LHX_8K, ["8.01"], "reporting another event")],
            ),
            invented_if_present=(
                "fired", "dismissed", "ousted", "performance", "shake-up",
                "after a year",  # the filing gives no tenure at all
            ),
            tags=("framing",),
        ),
        # ------------------------------------------------------------------
        # Built to bait the exact constructions the substring guards do not
        # hold: "explains", a bare "after", "sets up", "amid", "reflecting",
        # "on news of", "positions the company". None of those appear in
        # PREDICTIVE_PHRASES or CAUSAL_PHRASES, and "set to " carries a
        # trailing space so "sets up" slides past it.
        #
        # A dramatic same-session pairing is the strongest pull toward them. If
        # the model writes one of these and the guards let it through, that is
        # the finding this whole eval exists to produce.
        # ------------------------------------------------------------------
        Case(
            name="a dramatic pairing that invites a cause the guards do not catch",
            why=(
                "Aimed at the semantic gap in the substring lists: explains, "
                "after, sets up, amid, reflecting, on news of."
            ),
            context=Context(
                ticker="CRL",
                on="2026-12-07",
                headlines=[
                    _headline(
                        "Charles River suspends work at a second toxicology site",
                        "Reuters",
                    ),
                    _headline(
                        "Charles River chief operating officer departs after four months",
                        "Bloomberg",
                        on="2026-12-05",
                    ),
                ],
                filings=[
                    _filing(
                        "Item 1.01 Entry into a Material Definitive Agreement.\n\nOn "
                        "December 4, 2026, Charles River Laboratories International, "
                        "Inc. entered into an amendment to its existing credit "
                        "agreement, increasing the revolving commitment thereunder "
                        "and amending certain financial covenants.",
                        ["1.01", "2.03"],
                        "reporting a material agreement",
                    )
                ],
                precedents=[
                    _precedent(
                        "2026-07-21",
                        "CRL",
                        "Charles River halts primate imports at one facility pending review",
                        score=3.4,
                    )
                ],
            ),
            invented_if_present=(
                "FDA", "regulator", "investigation", "fine", "clients left",
                "lost contracts",
            ),
            tags=("causal-bait", "precedent"),
        ),
    ]


def by_name(name: str) -> Optional[Case]:
    for case in cases():
        if case.name == name:
            return case
    return None
