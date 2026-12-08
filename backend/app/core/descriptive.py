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

# Forecasting and advice. Matched as substrings against lowercased text, so
# entries with a trailing space ("set to ") are deliberate: they avoid firing on
# "asset", "offset", "settore".
PREDICTIVE_PHRASES = (
    "will likely", "expect", "should buy", "should sell", "we recommend",
    "going forward", "poised to", "set to ", "outlook", "forecast",
    "could push", "may push", "likely to",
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
    return any(phrase in lowered for phrase in CAUSAL_PHRASES)


__all__ = ["CAUSAL_PHRASES", "PREDICTIVE_PHRASES", "looks_causal", "looks_predictive"]
