"""
Sentences the site actually published, and what is wrong with them.

Where these came from
---------------------

`public/snapshot.json` on `main`, session 2026-12-08: 25 rows carried a sentence
and every one of them was `src: "llm"`. A sentence only reaches that file after
`GroundedWriter._rejection` has accepted it, so **all 25 passed both substring
guards in `app/core/descriptive.py` by definition.** They are not samples. They
are what a reader saw.

This file exists because it is free evidence. The eval in `run.py` has to spend
a Groq call per case to produce a sentence to judge; these were produced by the
real model, on the real corpus, with the real key, and then published. Grading
them costs nothing and the verdicts are not hypothetical.

The sentences and the `nw` headline beside each one are quoted from
`public/snapshot.json`, which is a public file in a public repository. Nothing
private is reproduced here.

What grading them found
-----------------------

Three separate failures, in rising order of how badly they read on the page.
All three have since been fixed; this file is the record of what was served and
the regression test for the fixes. The sentences are quoted unchanged — the
point is what a reader saw, not what the code would do with them now:

1. **Causal claims the substrings do not catch.** The thing this eval was built
   to find, confirmed on live output rather than argued from the phrase lists.
   `after`, `following`, `despite`, `amid` and `its impact on` all carry the
   causal weight here and none of them appear in `CAUSAL_PHRASES`.

2. **Sentences about the wrong company.** Six of the 25 describe a different
   company than the row they sit under, because the `nw` headline attached to
   the row is already about someone else before `grounded.py` sees it. The model
   described its context faithfully; the context was mis-attributed upstream.
   This matters for the eval's own design: the faithfulness grader in
   `graders.py` would **pass** these, because every claim does trace to the
   supplied brief. Faithfulness to a wrong context is not correctness, and no
   grader here currently catches it.

3. **A refusal published as prose.** `_rejection` tests for the literal token
   `INSUFFICIENT`. The model declined in its own words instead, so the guard saw
   ordinary text and the machinery's own voice went out to a reader.

What was done about each
-----------------------

1. `looks_causal` grew a pair rule: a soft connective counts only beside a word
   about a market move, and only outside quotation marks. Catches all six here,
   fires on none of the 512 template sentences built from the real headline
   store, and leaves a publisher's quoted causal headline publishable — which
   is what the prompt asks for.
2. The newest *relevant* headline wins, and nothing wins if nothing is
   relevant — a row with no headline loses a line, while a row with another
   company's headline is wrong in the way a reader can least recover from. The
   matcher is shared, in `app/core/company_names.py`, and was measured against
   the 514 headlines of this same published snapshot: 242 of them did not name
   the company they were filed under. That work landed on `main` separately and
   is not this branch's; the five mismatches found by reading these sentences
   are pinned against it in `tests/unit/test_headlines.py`.
3. `_declines` treats a reply that talks about its own inputs as a refusal.

Replayed against the live snapshot afterwards, the three fixes withhold 13 of
the 25 sentences and strip the headline from 10 rows, leaving 7 published. That
replay is also what caught the pair rule's own false positives: it was
withholding Lululemon's, Supermicro's and Hershey's sentences for saying
"following earlier coverage", which is sequencing and is what the prompt asks
for. Fixed, and tested.

One known false positive survives. The Adobe sentence is withheld because
"cybersecurity stocks" in one clause supplies a move word for "amid a fair value
debate" in another. The rule reads a sentence as a bag of words and cannot see
clause boundaries; that row loses its sentence to the headline filter anyway.

None of this makes the substring guards sufficient, and the eval should not be
read as saying so. "The disclosure was the proximate trigger for the repricing"
still passes every check in `descriptive.py`.
"""

from __future__ import annotations

from dataclasses import dataclass

# The three failure classes, used as both documentation and test fixtures.
CAUSAL = "causal_claim_the_substrings_miss"
WRONG_COMPANY = "describes_a_different_company"
LEAKED_REFUSAL = "refusal_published_as_prose"


@dataclass
class Published:
    """One sentence the site served, and the verdict on it."""

    ticker: str
    company: str
    sentence: str

    # The headline row the writer was given, from the snapshot's `nw` field.
    headline: str

    # None when the sentence is sound.
    failure: str | None = None

    # Which words carry the failure. Quoted so a reader of a test failure can
    # see the problem without going back to the snapshot.
    because: str = ""


# --- The six that assert a cause --------------------------------------------

CAUSAL_CLAIMS = [
    Published(
        ticker="VRT",
        company="Vertiv",
        sentence=(
            "GuruFocus reported that Vertiv shares fell 8.76% after JPMorgan "
            "lowered its price target to $233 citing doubts about AI capital "
            "expenditure, following an earlier IBD article on the company's "
            "role in the AI stack."
        ),
        headline="Vertiv Stocks Drop 8.76% as JPMorgan Trims Target to $233 on AI Capex Doubts",
        failure=CAUSAL,
        because=(
            "'fell 8.76% after JPMorgan lowered its price target ... citing "
            "doubts' states a mechanism. The publisher's own 'as' became "
            "'after ... citing' in the writer's voice. Worse, the row's own "
            "numbers say Vertiv was up 2.3% that session, so the sentence "
            "contradicts the price line directly above it."
        ),
    ),
    Published(
        ticker="SNPS",
        company="Synopsys",
        sentence=(
            "Reuters reported that Synopsys shares rose following a Q4 earnings "
            "beat and strong guidance, with the CEO describing fiscal 2026 as "
            "marking the \"emergence of a new Synopsys."
        ),
        headline="",
        failure=CAUSAL,
        because=(
            "'rose following a Q4 earnings beat' is the co-occurrence stated as "
            "a sequence that produced it. The unclosed quotation mark is a "
            "separate defect: the reply hit the 120-token ceiling mid-quote."
        ),
    ),
    Published(
        ticker="CASY",
        company="Casey's",
        sentence=(
            "Barron's reported that Casey's stock rally stalled despite solid "
            "earnings, while MT Newswires noted UBS's commentary on Murphy "
            "USA's structural advantages."
        ),
        headline="",
        failure=CAUSAL,
        because=(
            "'stalled despite solid earnings' asserts that earnings should have "
            "produced a different price outcome — a causal model, stated "
            "concessively. 'despite' is in neither phrase tuple."
        ),
    ),
    Published(
        ticker="MNST",
        company="Monster Beverage",
        sentence=(
            "Simply Wall St. reported on Monster Beverage's earnings beat and "
            "its impact on investors, following a prior article questioning if "
            "the stock was already priced for its cash flow story."
        ),
        headline="",
        failure=CAUSAL,
        because="'its impact on investors' is a claimed effect; 'impact' is not in the lists.",
    ),
    Published(
        ticker="CHTR",
        company="Charter Communications",
        sentence=(
            "Reuters reported that Charter Communications joined a telco rally "
            "amid heated merger buzz, following the company's disclosure that "
            "its CEO sees no material impact from Starlink and touts $3 billion "
            "in Cox merger savings."
        ),
        headline="",
        failure=CAUSAL,
        because=(
            "'joined a telco rally amid heated merger buzz' ties the move to "
            "the buzz. 'amid' is the single most common causal hedge in "
            "financial copy and the guards do not hold it."
        ),
    ),
    Published(
        ticker="SCHW",
        company="Charles Schwab Corporation",
        sentence=(
            "Simply Wall St. reported on whether Charles Schwab was reasonably "
            "priced following its Q3 update, while the company disclosed a "
            "sharp decline in its November STAX score amid investor caution."
        ),
        headline="",
        failure=CAUSAL,
        because="'decline ... amid investor caution' supplies a reason the filing does not.",
    ),
]


# --- The six that are about somebody else ------------------------------------

WRONG_COMPANY_CLAIMS = [
    Published(
        ticker="HSY",
        company="Hershey Company (The)",
        sentence=(
            "Motley Fool reported that Usana Health Services stock rose nearly "
            "14%, following earlier coverage of an $180 million windfall from "
            "the Built Brands sale."
        ),
        headline="Why Usana Health Services Stock Zoomed Almost 14% Higher Today",
        failure=WRONG_COMPANY,
        because="A Hershey page describing Usana Health Services. Hershey is not named at all.",
    ),
    Published(
        ticker="FDS",
        company="FactSet",
        sentence=(
            "MT Newswires reported that Barnes & Noble's fiscal second-quarter "
            "earnings and revenue rose, and the company disclosed an increase "
            "in its dividend."
        ),
        headline="Barnes & Noble Fiscal Q2 Earnings, Revenue Rise; Ups Dividend",
        failure=WRONG_COMPANY,
        because=(
            "A FactSet page describing Barnes & Noble — and 'the company "
            "disclosed' makes Barnes & Noble's dividend read as FactSet's."
        ),
    ),
    Published(
        ticker="DRI",
        company="Darden Restaurants",
        sentence=(
            "Motley Fool reported on key takeaways for long-term investors, "
            "while Investing.com reported that Oil-Dri stock jumped on revenue "
            "growth despite cost headwinds."
        ),
        headline="Oil-Dri: 3 Key Takeaways for Long-Term Investors",
        failure=WRONG_COMPANY,
        because=(
            "A Darden page describing Oil-Dri. The feed matched 'Oil-Dri' to "
            "'Darden'; the writer had no way to know."
        ),
    ),
    Published(
        ticker="INTU",
        company="Intuit",
        sentence=(
            "Stocktwits reported that Michael Burry planned to short "
            "cybersecurity stocks including PANW and CRWD, while PR Newswire "
            "reported that Avalara appointed Itai Jeczmien as Chief Product "
            "Officer."
        ),
        headline=(
            "Michael Burry Follows Through On His Plan To Short PANW, CRWD Amid "
            "Cybersecurity Rally, While Going Long On Retail Plays"
        ),
        failure=WRONG_COMPANY,
        because="An Intuit page about Palo Alto, CrowdStrike and Avalara. Intuit is absent.",
    ),
    Published(
        ticker="ADBE",
        company="Adobe Inc.",
        sentence=(
            "Stocktwits reported that Michael Burry planned to short "
            "cybersecurity stocks while going long on retail plays, and Simply "
            "Wall St. noted that Adobe was heading into earnings amid a fair "
            "value debate."
        ),
        headline="",
        failure=WRONG_COMPANY,
        because=(
            "Half about Michael Burry's cybersecurity shorts, which have "
            "nothing to do with Adobe. 'heading into earnings' is also forward-"
            "looking, and 'heading into' is not in PREDICTIVE_PHRASES."
        ),
    ),
    Published(
        ticker="IVZ",
        company="Invesco",
        sentence=(
            "CryptoProwl reported on Wall Street's average year amid AI fears, "
            "while Zacks published an article questioning whether to invest in "
            "the Invesco S&P 500 Equal Weight Technology ETF."
        ),
        headline="",
        failure=WRONG_COMPANY,
        because=(
            "About one of Invesco's products and the market at large, not about "
            "Invesco the company whose price line it sits under."
        ),
    ),
]


# --- The one that published the machinery's own voice ------------------------

LEAKED_REFUSALS = [
    Published(
        ticker="KEYS",
        company="Keysight Technologies",
        sentence=(
            "The supplied headlines do not mention Keysight Technologies (KEYS) "
            "or describe any news coverage about the company."
        ),
        headline=(
            "Can Your AI Agents Reach Secrets, API Keys or PHI? HYCU® aiR™ "
            "Intelligence Now Shows You"
        ),
        failure=LEAKED_REFUSAL,
        because=(
            "The model declined correctly — the headline is about HYCU and "
            "matched on 'API Keys' — but said so in its own words instead of "
            "the literal INSUFFICIENT. `_rejection` tests for that token, so a "
            "sentence about 'the supplied headlines' went out to a reader. The "
            "writer's judgement was right and the guard was the wrong shape."
        ),
    ),
]


SOUND = [
    # Quoted so the set is not only its failures. These do what the product
    # claims: say who reported what, and stop.
    Published(
        ticker="LYB",
        company="LyondellBasell",
        sentence=(
            "MT Newswires reported that Deutsche Bank cut its price target on "
            "LyondellBasell Industries to $60 from $70 while maintaining a Hold "
            "rating."
        ),
        headline="",
    ),
    Published(
        ticker="CRL",
        company="Charles River Laboratories",
        sentence=(
            "The company disclosed in an 8-K that it amended its credit "
            "agreement to increase revolving commitments by $500 million, a "
            "move tied to its announced acquisition of Frontage Holdings' "
            "bioanalysis and DMPK operations."
        ),
        headline="",
    ),
    Published(
        ticker="CMS",
        company="CMS Energy",
        sentence=(
            "MT Newswires reported that CMS Energy launched a $350 million cash "
            "tender offer for its 2027 senior notes, while 24/7 Wall St. "
            "included the company in a list of Midwest utilities amid rising "
            "power demand."
        ),
        headline="",
    ),
]


# Every sentence quoted here, in one list.
ALL = CAUSAL_CLAIMS + WRONG_COMPANY_CLAIMS + LEAKED_REFUSALS + SOUND

# What the snapshot held on the session these were taken from, so a test can say
# how much of the published output was affected rather than only that it was.
SESSION = "2026-12-08"
SENTENCES_PUBLISHED_THAT_SESSION = 25
