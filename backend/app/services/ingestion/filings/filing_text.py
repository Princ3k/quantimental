"""
The text of an 8-K, not just its item codes.

Why bother
----------

`filing_fetcher` already gives a reader the item codes and a link. Codes are
thin: Item 8.01 is "Other Events", it is a quarter of everything filed, and it
means nothing at all — only the document says what happened. The link closes
that gap for a human with a spare click and not at all for anything that has to
summarize what a filing said.

Why this is the corpus worth keeping
------------------------------------

It is the only long-form text in the project we can store without a licensing
question. EDGAR filings are public-domain government records; a news article's
body is the publisher's. So the news side of the archive keeps titles, and the
paragraphs come from here.

Costs
-----

One extra request per filing, through the same paced client as everything else
in this package — the SEC's limit is 10 requests a second, and the sweep touches
a few dozen filings a day. There is no quota to exhaust.
"""

from __future__ import annotations

import html
import logging
import re
from typing import Optional

import httpx

from app.services.ingestion.filings.edgar_client import EdgarBlocked, get_text

logger = logging.getLogger(__name__)

# An 8-K body runs a few thousand characters; the long ones are exhibits —
# credit agreements, full press releases, pages of pro-forma tables. Enough to
# hold any filing's actual items, short enough that one pathological document
# cannot dominate a shard or a prompt.
MAX_TEXT_CHARS = 20_000

# Below this there is nothing at all — a stray "8-K", a blank document. It is a
# floor against emptiness and nothing more: length cannot tell a filing from its
# boilerplate, because the cover page's checkbox paragraph is *longer* than a
# real single-item disclosure (171 characters against 116). What separates them
# is the item heading, which is what ITEM_HEADING below is for.
MIN_TEXT_CHARS = 40

# "Item 5.02", "ITEM 2.02" — how an 8-K says what it is about. Everything before
# the first one is the cover page: the registrant's address, the telephone
# number, and the four checkboxes about Rule 425 and Rule 13e-4(c) that every
# filing carries identically. Cutting to the heading drops all of it and keeps
# the disclosure, which is the only part worth storing or quoting.
ITEM_HEADING = re.compile(r"(?i)\bitem\s+\d{1,2}\.\d{2}\b")

_SCRIPTISH = re.compile(r"(?is)<(script|style|head)\b.*?</\1\s*>")
_TAG = re.compile(r"(?s)<[^>]+>")
_SPACE = re.compile(r"[ \t\r\f\v ]+")
_BLANK = re.compile(r"\n{3,}")


def _strip_markup(markup: str) -> str:
    """
    Plain text from HTML.

    Deliberately not trafilatura, which the project uses for news articles and
    which is the wrong tool here. It is an article extractor, and it drops small
    tables as page furniture no matter how `include_tables` is set — measured:
    a two-row results table disappears entirely. On a news page that is right.
    On an 8-K the table frequently *is* the disclosure, so the thing it discards
    is the thing we came for.

    An EDGAR document is also a standalone filing rather than a page, so there is
    no navigation, no advertising and no comment section to strip — which is
    most of what an extractor buys. What boilerplate it does carry is the cover
    page, and ITEM_HEADING removes that far more reliably than any heuristic.
    """
    text = _SCRIPTISH.sub(" ", markup)
    text = re.sub(r"(?i)<br\s*/?>|</p\s*>|</div\s*>|</tr\s*>", "\n", text)
    text = _TAG.sub(" ", text)
    text = html.unescape(text)
    text = _SPACE.sub(" ", text)
    text = "\n".join(line.strip() for line in text.split("\n"))
    return _BLANK.sub("\n\n", text).strip()


def extract(markup: str) -> str:
    """
    The readable text of a filing document, trimmed to MAX_TEXT_CHARS.

    Returns "" when there is nothing worth keeping, rather than a few words of
    cover page dressed up as the filing.
    """
    if not markup:
        return ""

    text = _strip_markup(markup).strip()

    # Cut to the first item heading when there is one. When there is not, this
    # is an exhibit rather than the filing body — a press release, usually —
    # and the whole of it is the content, so it is kept as it stands.
    heading = ITEM_HEADING.search(text)
    if heading:
        text = text[heading.start():].strip()

    if len(text) < MIN_TEXT_CHARS:
        return ""
    if len(text) > MAX_TEXT_CHARS:
        # Cut on a boundary when there is one nearby, so the stored text does
        # not end mid-word and read as corruption.
        cut = text.rfind("\n", 0, MAX_TEXT_CHARS)
        if cut < MAX_TEXT_CHARS // 2:
            cut = text.rfind(" ", 0, MAX_TEXT_CHARS)
        text = text[: cut if cut > 0 else MAX_TEXT_CHARS].rstrip() + "…"
    return text


def fetch(url: str, client: Optional[httpx.Client] = None) -> str:
    """
    Download one filing and return its text, or "" if that did not work.

    Never raises, EdgarBlocked included. A filing we could not read is a row
    without text on it; it is not a scan that fails to publish.
    """
    if not url:
        return ""
    try:
        markup = get_text(url, client=client)
    except EdgarBlocked as exc:
        logger.warning("EDGAR refused a filing document: %s", exc)
        return ""
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not fetch %s: %s", url, exc)
        return ""

    text = extract(markup)
    if not text:
        logger.info("No usable text in %s", url)
    return text
