"""
The rule that the product describes and does not predict, as code.

Why this is in `core`
---------------------

It started as a private method on the Signal Desk's narrative generator, which
was the only thing generating prose. It is not a property of the Signal Desk: it
is the product's central claim, and the reason for it is on the record — the
buy/sell version of this engine was measured over five years and 3,792
observations, came out 48.5% directionally accurate, and its only two
significant buckets pointed the wrong way. What survived that test is
description. Anything that writes a sentence has to be held to it, so the test
lives in one place and every generator imports it.

Two tests, not one
------------------

`looks_predictive` rejects forecasting and advice. That is enough for a
generator working from numbers alone.

`looks_causal` rejects the claim that one thing *caused* another, and exists
because retrieval makes that failure much more likely. Hand a model a price
move and a same-day headline and the natural sentence is "the stock fell
because of X" — but what we measured is that the two coincided. Co-occurrence
is the finding; causation is an inference we have not made, about a mechanism
we did not observe. So the retrieval-grounded path runs both tests.
"""

from __future__ import annotations

import re

# Forecasting and advice. Matched as substrings against lowercased text, so
# entries with a trailing space ("set to ") are deliberate: they avoid firing on
# "asset", "offset", "settore".
PREDICTIVE_PHRASES = (
    "will likely", "expect", "should buy", "should sell", "we recommend",
    "going forward", "poised to", "set to ", "outlook", "forecast",
    "could push", "may push", "likely to",
    # Forecasts that read as description. Each was measured against the 512
    # headlines in the real store first: all four fire on none of them, so they
    # cost nothing in exchange for closing an obvious hole. "heading into" was
    # considered and rejected — it fires on 8 of the 512 and is a statement
    # about the calendar rather than about what will happen.
    "sets up", "sets the stage", "positions the company", "on track to",
)

# Causal attribution. These are the constructions that turn "these two things
# happened on the same day" into "this one produced that one".
CAUSAL_PHRASES = (
    "because of", "because the", "due to", "caused by", "caused the",
    "as a result of", "resulted in", "led to", "drove the", "driven by",
    "triggered by", "triggered the", "in response to", "on the back of",
    "thanks to", "blamed on", "attributed to", "sent the stock",
    "sent shares", "after reports that", "which pushed", "prompting a",
)


# Causal attribution that needs no company of a price move to be causal. These
# assert a mechanism outright, so they are matched on their own.
CAUSAL_PHRASES_ALWAYS = (
    "explains the", "explains why", "accounts for the", "behind the move",
    "behind the drop", "behind the rise", "the reason for the",
    "on news of", "in the wake of", "stemming from", "owing to",
)

# Words that are only causal when they are linking something to a market move.
#
# Every one of these is ordinary English and several appear in headlines we
# quote verbatim — "Nvidia CEO resigns amid allegations" is a title, not a
# claim. Matching them unconditionally would reject the writer's sentence and
# fall back to a template that publishes the same words anyway, which costs the
# better sentence and fixes nothing. So they count only in the company of a
# move.
_SOFT_CONNECTIVES = (
    "after", "following", "amid", "despite", "reflecting", "citing",
    "impact on", "propelled", "weighed on", "buoyed",
)

# The move half of that pair: a price, a reaction, or the people having it. A
# sentence describing what coverage was about has no need of these, and a
# sentence that has both is tying an event to a market outcome.
# "after" and "following" do double duty. Beside a move they assert a cause;
# introducing earlier coverage they do the job the prompt asks for — "the
# second such departure this year" needs to be sayable. Found by replaying this
# rule over the 25 sentences the live site was serving: it withheld Lululemon's
# "following Michael Burry's earlier questioning", Supermicro's "following prior
# coverage of a claim" and Hershey's "following earlier coverage of an $180
# million windfall", none of which claims anything caused anything.
#
# Only these two connectives are exempt-eligible, and only when a word about
# coverage or recency follows closely. Extending it to the rest would cancel
# real findings: Monster Beverage's "its impact on investors" is followed, two
# clauses later, by "a prior article", and that sentence is a genuine catch.
_SEQUENCING_CONNECTIVES = ("after", "following")
_COVERAGE_WORDS = (
    "earlier", "prior", "previous", "coverage", "report", "reports",
    "reported", "reporting", "article", "articles", "story", "stories",
    "session",
)
_LOOKAHEAD_CHARS = 44

_MOVE_WORDS = (
    "shares", "share price", "stock", "stocks", "investors", "rally",
    "selloff", "sell-off", "slide", "slid", "fell", "rose", "dropped",
    "jumped", "sank", "plunged", "climbed", "declined", "decline",
    "tumbled", "surged", "stalled", "gained", "soared", "slumped",
)


def _has_word(lowered: str, phrase: str) -> bool:
    """Substring match on a word boundary, so "after" misses "afterwards"."""
    return re.search(rf"\b{re.escape(phrase)}", lowered) is not None


# A quoted span, in any of the marks a headline arrives wearing. Only balanced
# pairs match, so an unclosed quotation leaves its text in place.
_QUOTED = re.compile(r"“[^”]*”|\"[^\"]*\"|‘[^’]*’")


def _outside_quotes(text: str) -> str:
    """
    The text with quoted spans removed, for the pair rule only.

    Publishers write causal headlines — "Akamai Technologies Shares Rise After
    HSBC Upgrade" — and quoting one is what the prompt asks for: attribute the
    claim, do not state it in your own voice. The pair rule cannot tell the two
    apart on words alone, and applied to the whole string it rejected 16 of 512
    template sentences built from real headlines, every one of them a properly
    attributed quotation.

    So the pair rule reads only what the sentence asserts itself. A causal claim
    outside the quotation marks is the writer's own and is still caught.
    """
    return _QUOTED.sub(" ", text or "")



def _asserts_with(asserted: str, phrase: str) -> bool:
    """
    Whether this connective is doing causal work somewhere in the text.

    Every occurrence is checked, because one sentence can both sequence
    coverage and assert a cause — the Vertiv sentence did exactly that, with
    "fell 8.76% after JPMorgan lowered its price target" alongside a harmless
    "following an earlier IBD article".
    """
    exemptible = phrase in _SEQUENCING_CONNECTIVES
    for match in re.finditer(rf"\b{re.escape(phrase)}", asserted):
        if not exemptible:
            return True
        ahead = asserted[match.end():match.end() + _LOOKAHEAD_CHARS]
        if not any(_has_word(ahead, word) for word in _COVERAGE_WORDS):
            return True
    return False


def looks_predictive(text: str) -> bool:
    """True when the text forecasts or advises despite being told not to."""
    lowered = (text or "").lower()
    return any(phrase in lowered for phrase in PREDICTIVE_PHRASES)


def looks_causal(text: str) -> bool:
    """
    True when the text asserts that one thing caused another.

    Deliberately blunt. A false positive costs one sentence, which falls back to
    a template that says the same thing more carefully; a false negative puts a
    causal claim the data does not support in front of a reader.
    """
    lowered = (text or "").lower()
    if any(phrase in lowered for phrase in CAUSAL_PHRASES):
        return True
    if any(phrase in lowered for phrase in CAUSAL_PHRASES_ALWAYS):
        return True

    # The pair rule. Six sentences published on 2026-12-08 asserted a cause
    # through one of these and reached readers because no single substring in
    # the list above matched: "fell 8.76% after JPMorgan lowered its price
    # target", "rose following a Q4 earnings beat", "rally stalled despite
    # solid earnings", "its impact on investors", "joined a telco rally amid
    # heated merger buzz", "decline ... amid investor caution".
    asserted = _outside_quotes(lowered)
    if not any(_has_word(asserted, word) for word in _MOVE_WORDS):
        return False
    return any(_asserts_with(asserted, phrase) for phrase in _SOFT_CONNECTIVES)


__all__ = [
    "CAUSAL_PHRASES",
    "CAUSAL_PHRASES_ALWAYS",
    "PREDICTIVE_PHRASES",
    "looks_causal",
    "looks_predictive",
]
