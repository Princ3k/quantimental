"""
Deciding whether a piece of coverage is actually about a company.

Both news paths need this and for a while only one of them had it. Yahoo scopes
its feed to a ticker, but the tail drifts into general market stories, so a
feed for AAPL carries a piece about SiriusXM and a feed for CPRT carries one
about Tesla's driver assistance. The attention sweep used that drift to pick a
headline (published, on the wrong row, 47% of the time); the sentiment path
averaged it into a score. Same mistake, two call sites, so the rule lives here.

What was wrong with the sentiment path's own version
---------------------------------------------------

It lowercased both sides and asked for a substring::

    needles = {ticker.lower(), first_word_of_company.lower()}
    any(n in f"{title} {description}".lower() for n in needles)

Three failures, all reachable from the S&P 500:

* **The ticker matched words.** ``ALL`` matched "The West Bank's Last
  All-Christian Town", ``IT`` matched almost everything, ``ON`` matched the
  rest. Headlines write tickers in capitals, so case is the signal.
* **The first word alone was enough.** "Universal Health Services" accepted
  anything saying "universal", "American International Group" anything saying
  "American", so a Talkspace story scored as UHS.
* **No word boundaries.** "ge" inside "general" and "Cintas" inside nothing in
  particular — the boundary is what keeps a name from matching a longer word.

The rule here keeps the ticker signal but requires capitals, and requires a
company-name word to be distinctive before it counts on its own.
"""

from __future__ import annotations

import re
from typing import Optional

# Corporate scaffolding, dropped before a company name is matched against
# coverage. Headlines write "Omnicom", not "Omnicom Group Inc.".
CORPORATE_SUFFIXES = frozenset({
    "inc", "incorporated", "corp", "corporation", "co", "company", "companies",
    "ltd", "limited", "plc", "lp", "llc", "group", "holdings", "holding",
    "trust", "class", "the", "and", "nv", "sa", "ag",
})

# Words that name an industry rather than a company. On their own they are not
# evidence: "health" and "services" let a Talkspace story through as Universal
# Health Services, "markets" let a prediction-markets piece through as Cboe
# Global Markets, and "healthcare" let an AI-inventory report through as GE
# HealthCare. All three were live. They still count inside a two-word phrase,
# where "American International" does identify AIG and "Dollar General" does
# identify Dollar General.
GENERIC_NAME_WORDS = frozenset({
    "american", "national", "international", "general", "global", "united",
    "first", "standard", "universal", "health", "healthcare", "service",
    "services", "systems", "technology", "technologies", "solutions",
    "industries", "industrial", "energy", "financial", "finance", "capital",
    "partners", "brands", "resources", "materials", "products", "enterprises",
    "worldwide", "communications", "electric", "power", "water", "works",
    "market", "markets", "information", "dollar", "public", "southern",
    "northern", "western", "eastern", "central", "pacific", "atlantic",
    "digital", "data", "media", "bank", "insurance", "motors", "motor",
    "foods", "stores", "properties", "realty", "pharmaceuticals",
    "laboratories", "management", "beauty",

    # Below here the list stops being judgement and starts being measurement.
    # A word shared by two different companies in the index cannot identify
    # either of them, and every one of these is: Johnson & Johnson against
    # Johnson Controls, Morgan Stanley against both Kinder Morgan and Stanley
    # Black & Decker, United Airlines against Southwest Airlines, Howmet
    # Aerospace against GE Aerospace. Derived from the published universe, and
    # test_the_generic_list_still_covers_the_universe re-derives it so a new
    # listing that introduces a collision shows up as a failure rather than as
    # another company's headline.
    #
    # Deliberately not here, though the same scan proposes them: "alphabet"
    # (two share classes of one company), "fedex" and "honeywell" (a parent
    # and its own divisions). Those names are shared because the companies
    # are the same, which is the opposite of ambiguous.
    "aerospace", "airlines", "america", "applied", "bancorp", "beverage",
    "brown", "charles", "constellation", "devices", "dominion", "dynamics",
    "edison", "enterprise", "henry", "huntington", "interactive", "johnson",
    "martin", "morgan", "networks", "petroleum", "property", "resorts",
    "scientific", "semiconductor", "stanley", "storage", "texas", "williams",
})

# Index names that contain a company name. "Dow Jones" is not Dow Inc., and
# it is the most-written phrase in financial news, so without this every index
# story lands on DOW's row — it did. These are blanked out of the text before
# matching, so "Dow Jones Futures Fall" no longer reads as coverage of Dow
# while "Dow raises its dividend" still does.
#
# The limit worth stating: a bare "Nasdaq" usually means the index too, and
# removing that would cost Nasdaq, Inc. its real coverage. Only the unambiguous
# multi-word forms are listed.
INDEX_PHRASES = (
    "dow jones",
    "nasdaq composite",
    "nasdaq 100",
    "russell 2000",
    "s&p 500",
)

_INDEX_RE = re.compile(
    "|".join(re.escape(p) for p in INDEX_PHRASES), re.IGNORECASE
)

# A single word has to be long enough to be a name rather than a coincidence.
MIN_DISTINCTIVE_TOKEN = 5

# Some companies have no word that clears that bar: every token is either too
# short or names an industry. "Ford Motor Company" is "ford" plus a generic
# word, and with no pattern at all the ticker F is the only thing left, which
# matches nothing. So the leading word is accepted as a last resort — but only
# from four characters up. At three it starts matching by accident: "Gen
# Digital" would claim a documentary called "Next Gen Masters", which it did.
MIN_FALLBACK_TOKEN = 4


def name_tokens(company: Optional[str]) -> list[str]:
    """A company name with the corporate scaffolding taken off."""
    if not company:
        return []
    tokens = [t for t in re.split(r"[^0-9a-zA-Z]+", company.lower()) if t]
    return [t for t in tokens if t not in CORPORATE_SUFFIXES]


def name_patterns(company: Optional[str]) -> list[str]:
    """Regexes that identify this company in a piece of coverage.

    Two kinds, because neither alone works. A single distinctive word finds
    "Copart" and "Lululemon". The first two words as a phrase find the
    companies whose every word is generic — "Dollar General", "American
    International" — which single-word matching has to reject to avoid
    matching every story that happens to say "general".
    """
    tokens = name_tokens(company)
    if not tokens:
        return []

    patterns = [
        rf"\b{re.escape(t)}\b"
        for t in tokens
        if len(t) >= MIN_DISTINCTIVE_TOKEN and t not in GENERIC_NAME_WORDS
    ]

    distinctive = bool(patterns)

    if not distinctive and len(tokens) < 2 and tokens[0] in GENERIC_NAME_WORDS:
        # Taking the scaffolding off went too far. "Northern Trust" and
        # "Southern Company" are left with one generic word each — no pattern
        # at all, since the fallback below refuses generic words and their
        # tickers (NTRS, SO) appear in no headline. They could be matched by
        # nothing. The name as written is specific even when its parts are
        # not, so the scaffolding comes back for these two.
        #
        # Only when the remaining word is generic. "Dow Inc." and "Gap Inc."
        # also strip to one word, but "Dow" and "Gap" identify them, and
        # requiring "Dow Inc" in a headline would match almost nothing.
        raw = [t for t in re.split(r"[^0-9a-zA-Z]+", (company or "").lower()) if t]
        if len(raw) >= 2:
            head = [re.escape(t) for t in raw[:2]]
            patterns.append(rf"\b{head[0]}[^0-9a-zA-Z]+{head[1]}\b")

    if len(tokens) >= 2:
        # Punctuation between the words varies: "Mettler-Toledo" and
        # "Mettler Toledo" are the same company.
        head = [re.escape(t) for t in tokens[:2]]
        patterns.append(rf"\b{head[0]}[^0-9a-zA-Z]+{head[1]}\b")

    if not distinctive:
        # No single word qualified — only the two-word phrase, if that. A
        # headline saying "Ford" without saying "Ford Motor" is still about
        # Ford, so fall back to the leading word, under two conditions.
        #
        # It must not be generic. Universal Health Services has no qualifying
        # word either, but falling back to "universal" hands it every story
        # about Universal Music; the phrase "Universal Health" is what
        # identifies it. And it must be four characters or more: at three the
        # fallback matches by accident, as "Gen Digital" claiming a
        # documentary called "Next Gen Masters" did.
        #
        # A one-word name has nothing else to offer, so length does not apply
        # to it — "3M" and "Gap" would otherwise have no pattern at all.
        lead = tokens[0]
        long_enough = len(tokens) == 1 or len(lead) >= MIN_FALLBACK_TOKEN
        if lead not in GENERIC_NAME_WORDS and long_enough:
            patterns.append(rf"\b{re.escape(lead)}\b")

    return patterns


def names_company(text: str, ticker: str, company: Optional[str] = None) -> bool:
    """Whether a piece of coverage is actually about this company.

    ``text`` is a headline on the attention path and a headline plus its
    summary on the sentiment path — the sentiment path scores the text itself,
    so a company named anywhere in what it scores counts, while a headline
    chosen for display has to name the company in the part that gets shown.

    Two signals, either of which is enough:

    * **A word from the company name**, matched on word boundaries so that
      "Lululemon's" counts and a longer word that merely contains the name
      does not.
    * **The ticker in capitals.** Case matters: lowercased matching makes the
      ticker ALL match the word "all", IT match anything at all, and ON match
      most things. Headlines write tickers in capitals, so requiring them is
      what separates a real mention from an accident of spelling.

    The honest limitation: a shared word still matches. A story about American
    Tower satisfies American Express. That is a smaller error than a story
    about another industry entirely, which is what this replaces.
    """
    if not text:
        return False

    text = _INDEX_RE.sub(" ", text)

    for pattern in name_patterns(company):
        if re.search(pattern, text, re.IGNORECASE):
            return True

    # RACE.MI and SHOP.TO should still be found by RACE and SHOP.
    base = ticker.split(".")[0].upper()
    return bool(base) and re.search(rf"\b{re.escape(base)}\b", text) is not None
