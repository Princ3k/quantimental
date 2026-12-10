"""
One sentence saying what a stock's unusual attention was about.

This is the generation half. It is built to the same shape as the Signal Desk's
narrative service, for the same reasons and with the same order of preference:

- **A deterministic template**, always. Built from the retrieved evidence, never
  wrong, just plainer. This is the product; the model is an upgrade to it, not a
  dependency of it.
- **Groq on top**, when a key is set and the reply passes both guards.

Why the guards are stricter here
--------------------------------

The Signal Desk's generator sees numbers. This one sees a price move and a
same-day headline, and the natural sentence to write from that pair is "the
stock fell because of X". We did not measure that. We measured that the two
coincided — which is a real finding, published as such, and the reader can draw
their own inference. So `looks_causal` runs alongside `looks_predictive`, and a
sentence that fails either is dropped in favour of the template.

Where this runs
---------------

In the scheduled sweep, not in the API. The corpus is private and the Railway
container never has it; what reaches the public snapshot is the finished
sentence. A reader's page view costs nothing and triggers no model call.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Optional

from app.core.descriptive import looks_causal, looks_predictive
from app.services.corpus.retrieve import Context

logger = logging.getLogger(__name__)

# A description, not a paragraph. This sits under a headline on a stock page;
# anything longer competes with the numbers it is explaining.
MAX_CHARS = 240

SYSTEM_PROMPT = """You describe what a company's news coverage was about.

Reply with ONE sentence, under 240 characters, and nothing else.

RULES:
- Describe only what the supplied headlines and filing text say.
- NEVER say or imply that the news caused the price move, or the move caused the
  news. They happened on the same day. That is all we know.
- NEVER predict or forecast. NEVER advise buying, selling or holding.
- Attribute: "Reuters reported..." or "the company disclosed...". Do not state a
  claim from a headline as established fact in your own voice.
- Do not invent any fact, number, name or date that is not supplied to you.
- Earlier sessions are supplied for recurrence only. You may write "the second
  such departure this year"; you may not present an earlier session's events as
  if they happened now.
- If the supplied material does not say what the coverage was about, reply
  exactly: INSUFFICIENT

Good: Reuters and the WSJ reported the resignation of the chief executive, and
the company disclosed a leadership change in an 8-K the same day.
Good: Coverage centred on the company's quarterly results, which it filed on
the same session.
Bad: The stock fell because its CEO resigned.
Bad: Shares are likely to stay volatile while the search for a successor runs."""

# The model's own way of saying it has nothing. Treated as a refusal rather than
# as prose, so it never reaches a reader.
INSUFFICIENT = "INSUFFICIENT"

# A refusal in the model's own words rather than the token it was asked for.
#
# This is not hypothetical tidying. On 2026-12-08 the Keysight row published
# "The supplied headlines do not mention Keysight Technologies (KEYS) or
# describe any news coverage about the company." The model was right — its
# headline was about HYCU and had matched on the words "API Keys" — and it
# declined for exactly the reason the prompt gives. It just declined in prose,
# so the token test saw ordinary text and a sentence about the prompt's own
# inputs went out to a reader.
#
# What these all have in common is that the sentence is talking about the
# material it was handed instead of about the company. A published sentence has
# no business referring to its own inputs, so the meta-reference is the signal
# and it is a safer one than trying to enumerate ways of saying "I don't know".
_META_REFERENCES = (
    "supplied headline", "supplied material", "supplied filing",
    "supplied text", "provided headline", "provided material",
    "the supplied", "the provided", "the context provided",
    "no headlines", "do not mention", "does not mention",
    "do not describe", "does not describe", "do not provide",
    "does not provide", "no information about", "cannot determine",
    "cannot be determined", "unable to determine",
)


def _declines(text: str) -> bool:
    """
    True when the reply is a refusal wearing prose.

    `INSUFFICIENT` already catches the token it was asked for, and catches
    "insufficient information" with it, since the test is a substring of the
    uppercased reply.
    """
    lowered = (text or "").lower()
    return any(marker in lowered for marker in _META_REFERENCES)

# Separators publishers use before their own name in a title.
_BYLINE_SEPARATORS = ("-", "–", "—", "|", "·")


def _model() -> str:
    from app.core.config import get_settings

    return get_settings().GROQ_MODEL


def _safe_error(exc: Exception) -> str:
    """Summarise a failure without echoing anything shaped like a credential."""
    detail = f"{type(exc).__name__}: {exc}"[:200]
    return re.sub(r"(gsk_|sk-|Bearer\s+)\S+", r"\1***", detail)


def _record(status: str, detail: Optional[str] = None) -> None:
    try:
        from app.core.source_health import source_health

        source_health.record("groq", status, detail)
    except Exception:  # noqa: BLE001
        # Health reporting is observability, never a reason a sweep fails.
        logger.debug("Could not record Groq health.", exc_info=True)


def _without_byline(title: str, publisher: Optional[str]) -> str:
    """
    Drop a trailing " - Reuters" when Reuters is the attributed publisher.

    Matched against the publisher's actual name rather than by shape. The first
    attempt stripped anything after a trailing dash, which also ate the second
    half of "revenue up 12 - 15%" — a title mangled into a different number. A
    byline is only removed when we can name it.
    """
    title = (title or "").strip().rstrip(" .")
    if not publisher:
        return title

    wanted = publisher.strip().casefold()
    for separator in _BYLINE_SEPARATORS:
        head, found, tail = title.rpartition(separator)
        if found and head.strip() and tail.strip().casefold() == wanted:
            return head.strip().rstrip(" .,")
    return title


def template(context: Context) -> str:
    """
    The evidence as a sentence, with no model involved.

    Says who reported what and when, and stops. It is less fluent than the
    model's version and it is never wrong about what the sources say, which is
    the right way round for the fallback.
    """
    parts: list[str] = []

    headline = context.newest_headline
    if headline:
        source = headline.get("publisher")
        title = _without_byline(headline["title"], source)
        if source:
            parts.append(f"{source} reported: “{title}”")
        else:
            parts.append(f"The latest headline was: “{title}”")

    filing = context.filings[0] if context.filings else None
    if filing:
        phrase = (filing.get("phrase") or "").strip().rstrip(".")
        if phrase:
            parts.append(f"the company filed an 8-K on {filing['on']} reporting {phrase}")
        else:
            items = ", ".join(filing.get("items") or [])
            parts.append(
                f"the company filed an 8-K on {filing['on']}"
                + (f" under item {items}" if items else "")
            )

    if not parts:
        return ""

    sentence = parts[0] if len(parts) == 1 else f"{parts[0]}; {parts[1]}"
    return sentence.rstrip(".") + "."


class GroundedWriter:
    """Writes the grounded sentence, with the template underneath it."""

    def __init__(self) -> None:
        self._client: Any = None

    @property
    def client(self) -> Any:
        """Groq client, or False when unavailable. Built on first use."""
        if self._client is None:
            # Read through Settings, not os.getenv: pydantic-settings loads .env
            # into the Settings object without ever touching os.environ, so
            # os.getenv returns None for a key that is configured correctly.
            from app.core.config import get_settings

            api_key = get_settings().GROQ_API_KEY
            if not api_key:
                self._client = False
            else:
                try:
                    from groq import Groq

                    self._client = Groq(api_key=api_key)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Groq unavailable (%s); templating instead.", exc)
                    self._client = False
        return self._client

    def explain(self, context: Context) -> dict[str, Any]:
        """
        Describe what one stock's coverage was about.

        Returns ``{"text", "source", "reason"}``. ``text`` is empty only when
        there was no evidence to describe — in which case nothing should be
        published for this stock, because a sentence with nothing behind it is
        worse than a row without one.
        """
        if context.empty:
            return {"text": "", "source": "none", "reason": "no_evidence"}

        fallback = template(context)

        client = self.client
        if not client:
            return {"text": fallback, "source": "template", "reason": "no_api_key"}

        try:
            completion = client.chat.completions.create(
                model=_model(),
                messages=[
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": context.brief()},
                ],
                temperature=0.2,
                max_tokens=120,
            )
            text = (completion.choices[0].message.content or "").strip().strip('"')

            reason = self._rejection(text)
            if reason is None:
                _record("ok")
                return {"text": text, "source": "llm"}

            logger.info(
                "Rejected the grounded sentence for %s (%s); templating.",
                context.ticker, reason,
            )
            return {"text": fallback, "source": "template", "reason": reason}

        except Exception as exc:  # noqa: BLE001
            reason = _safe_error(exc)
            logger.warning("Grounded generation failed for %s: %s", context.ticker, reason)
            _record("error", reason)
            return {"text": fallback, "source": "template", "reason": reason}

    @staticmethod
    def _rejection(text: str) -> Optional[str]:
        """Why this reply must not be published, or None if it may be."""
        if not text:
            return "empty_response"
        if INSUFFICIENT in text.upper() or _declines(text):
            return "model_declined"
        if len(text) > MAX_CHARS:
            return "too_long"
        if looks_predictive(text):
            return "predictive_language_rejected"
        if looks_causal(text):
            return "causal_language_rejected"
        return None


grounded_writer = GroundedWriter()
