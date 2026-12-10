"""
Sentiment Data Fetcher

Fetches sentiment-related data from news and social sources.

Sources, in order of how much we rely on them:

- Yahoo Finance news (via yfinance) — no credentials, works for every market
  yfinance already covers, including non-US listings like RACE.MI or SHOP.TO.
  This is the source that makes the feature work out of the box.
- Reddit (r/stocks, r/investing, r/wallstreetbets) — no credentials, via the
  public RSS feeds. See ``_fetch_reddit`` for why RSS and not ``.json``.
- MarketAux — optional, needs ``MARKETAUX_API_KEY``. Adds publisher-scored
  sentiment per entity.
- Twitter/X via ScrapeBadger — optional, needs ``TWITTER_API_KEY``.

Design philosophy:
- Async everything (non-blocking I/O)
- Framework-agnostic (no FastAPI dependencies)
- Light normalization only (no analysis)
- A source that fails says so. Returning ``[]`` for "the API rejected our key"
  and for "this company genuinely has no news" made a broken deployment look
  like a quiet news day, which cost us a lot of time.
"""

import asyncio
import html
import logging
import os
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass, field
from typing import Any, Optional, Callable, Awaitable

import httpx
import trafilatura

from app.core.company_names import names_company
from app.core.config import get_settings
from app.core.redaction import safe_detail
from app.core.source_health import source_health
from app.utils.ttl_cache import PersistentTTLCache as _PersistentTTLCache
from app.utils.ttl_cache import TTLCache as _TTLCache

logger = logging.getLogger(__name__)

# Reddit's RSS feeds, which unlike the JSON API still serve unauthenticated
# clients. See ``_fetch_reddit``.
REDDIT_BASE_URL = "https://www.reddit.com"
REDDIT_USER_AGENT = "python:quantimental-sentiment:v1.0.0 (by /u/_PrinceK_)"
REDDIT_TARGET_SUBREDDITS = ["stocks", "investing", "wallstreetbets"]
# Reddit accepts several subreddits in one path, which turns three requests
# into one. Each entry carries a <category label="r/stocks"> saying where it
# came from, so nothing is lost by combining them.
REDDIT_MULTI = "+".join(REDDIT_TARGET_SUBREDDITS)
ATOM_NS = {"a": "http://www.w3.org/2005/Atom"}

MARKETAUX_BASE_URL = "https://api.marketaux.com/v1/news/all"
# Two providers resell Twitter/X search, and this project has referred to both:
# the code called ScrapeBadger while env.example told you to sign up at
# twitterapi.io. A key from one is rejected by the other, which presents as a
# flat 401 with nothing to suggest the provider is the problem — so both are
# supported and `TWITTER_API_PROVIDER` picks one.
#
# They differ in host, header casing, the query-type parameter name, and the
# key the tweet list arrives under. All four are captured here rather than
# branching through the fetch.
TWITTER_PROVIDERS: dict[str, dict[str, str]] = {
    "scrapebadger": {
        "host": "scrapebadger.com",
        "url": "https://scrapebadger.com/api/v1/twitter/tweets/advanced_search",
        "header": "x-api-key",
        "query_type_param": "query_type",
        "results_key": "data",
    },
    "twitterapi.io": {
        "host": "api.twitterapi.io",
        "url": "https://api.twitterapi.io/twitter/tweet/advanced_search",
        "header": "X-API-Key",
        "query_type_param": "queryType",
        "results_key": "tweets",
    },
}
DEFAULT_TWITTER_PROVIDER = "twitterapi.io"

# Kept for callers that imported it directly.
TWITTER_BASE_URL = TWITTER_PROVIDERS[DEFAULT_TWITTER_PROVIDER]["url"]

# HTTP configuration
DEFAULT_TIMEOUT = 30.0
REDDIT_TIMEOUT = 8.0
MAX_RETRIES = 2

# Reddit throttles unauthenticated clients hard — roughly ten requests a minute
# per IP. One combined request per ticker plus a shared gate keeps us under it,
# and the cache means a dashboard refresh does not re-spend the budget.
REDDIT_REQUEST_SPACING = 3.0
REDDIT_CACHE_TTL = 1800.0

# Measured, not guessed: after a 90-second cooldown a single anonymous request
# succeeds and every request for the next minute is refused. Once Reddit says
# 429 there is nothing to gain by asking again soon, so we stop asking at all
# for a while. Configured credentials bypass this entirely — see _reddit_token.
REDDIT_COOLDOWN_AFTER_429 = 300.0
REDDIT_TOKEN_URL = "https://www.reddit.com/api/v1/access_token"
REDDIT_OAUTH_URL = "https://oauth.reddit.com"

# Yahoo is generous by comparison, but there is no reason to re-fetch the same
# headlines for every visitor within the same few minutes.
YAHOO_CACHE_TTL = 300.0

# MarketAux was the only source here without a cache, and the only one with a
# hard daily quota — which is exactly backwards. The free tier is 100 requests
# a day and every visitor asking for the same ticker spent one, so a weekend of
# traffic from a single Discord server exhausted it by Sunday lunchtime.
#
# Six hours. Thirty minutes was not enough: a ticker costs ceil(86400/TTL)
# calls a day in the worst case, so half an hour put the ceiling at 48 calls
# for a single popular name and the 100-a-day budget was gone by the second
# one. At six hours it is four, which keeps roughly 25 distinct tickers a day
# inside the quota — and these are publisher-scored news articles, where the
# set for one company does not meaningfully turn over inside a morning.
#
# This is half the fix. The other half was that the stock page asked for full
# depth on every mount, so a visitor who never scrolled to the news still spent
# a request; it now asks for `fast` and fetches sentiment on demand. See the
# `/analyze` route.
#
# The cache also survives a redeploy when MARKETAUX_CACHE_PATH points at
# persistent storage — see _marketaux_cache below. Without it a redeploy empties
# the cache and the next visitor to each ticker spends the quota again, which is
# the other half of the original problem.
MARKETAUX_CACHE_TTL = 21600.0

# Where to keep the MarketAux cache across restarts. Unset — the default, and
# what every test and local run sees — means memory only, exactly as before.
#
# This is deliberately not a Settings field: Settings is read once per process
# via @lru_cache and is the shape /health reports on, and a cache location is
# neither a credential nor something /health should claim is "working". It is
# read once here because a path that changed under a running process would
# silently split the cache across two files.
#
# Only MarketAux gets this. Reddit and Yahoo need no key and have no daily
# ceiling, so for them a restart costs one request, not a share of a budget —
# persisting them would be filesystem writes bought for nothing.
MARKETAUX_CACHE_PATH = os.getenv("MARKETAUX_CACHE_PATH", "").strip()

# A 402 means the day's quota is gone. Nothing is gained by asking again, and
# continuing to hammer an endpoint that can only refuse is how a key gets
# flagged — so stop until the quota resets. MarketAux resets on UTC midnight,
# and the breaker is set to expire then rather than after a fixed interval,
# because a fixed cooldown would either give up too early or keep asking all
# night.
MARKETAUX_QUOTA_MESSAGE = (
    "MarketAux daily quota is spent; not asking again until it resets at UTC midnight"
)

# How much of the leading *other* company's match_score our symbol has to
# carry before MarketAux counts as vouching for the article being about it.
#
# A share, not a threshold. MarketAux documents match_score only as "the
# overall strength of the matching for the identified entity" and gives no
# range; the values in its own examples run from 12.13 to 82.04. So an
# absolute cutoff would be a number I made up. A ratio against another entity
# in the same article needs no scale: at a half it says "this company is one
# of the ones the article is about", and an article led by someone else at
# twice our score is one we are incidental to.
#
# Against *another* entity specifically, because we send
# `filter_entities=true`, which asks MarketAux to return only the entities
# matching the query. So the usual response lists our symbol and nothing
# else, and comparing it to the highest score present would compare it to
# itself — true for every article ever returned, which would quietly disable
# the name filter rather than adding to it.
MARKETAUX_LEAD_SHARE = 0.5

# Content Fetching configuration
MAX_ARTICLE_LENGTH = 5000  # Truncate articles longer than this

# Yahoo news is scoped to a ticker by Yahoo, but the tail of the list drifts
# into general market stories, and on the worst feeds the drift is most of the
# list: of nine titled stories Yahoo returned for AAPL, two named Apple.
#
# This used to keep only the matching articles once three or more of them
# matched, and otherwise keep everything — which gave up on relevance exactly
# where relevance mattered most. AAPL's two matches fell under the threshold,
# so all nine were scored, seven of them about other companies.
#
# Now any match is enough to prefer the matches. The whole feed is kept only
# when nothing matches at all, because a loose story about the sector still
# beats no sentiment whatsoever for a thinly covered listing — but that is a
# last resort, not the behaviour two good articles get.

_TAG_RE = re.compile(r"<[^>]+>")


class _RequestGate:
    """
    Spaces out calls to one host across all concurrent requests.

    An asyncio.Lock held across the sleep is what makes this work: two tickers
    analysed at once would otherwise each see "enough time has passed" and fire
    simultaneously, which is exactly the burst Reddit rejects.
    """

    def __init__(self, min_interval: float) -> None:
        self._min_interval = min_interval
        self._last = 0.0
        self._lock = asyncio.Lock()

    async def wait(self) -> None:
        async with self._lock:
            delay = self._min_interval - (time.monotonic() - self._last)
            if delay > 0:
                await asyncio.sleep(delay)
            self._last = time.monotonic()


_reddit_cache = _TTLCache(REDDIT_CACHE_TTL)
_reddit_gate = _RequestGate(REDDIT_REQUEST_SPACING)
_yahoo_cache = _TTLCache(YAHOO_CACHE_TTL)
_marketaux_cache = _PersistentTTLCache(MARKETAUX_CACHE_TTL, MARKETAUX_CACHE_PATH)

# Set when MarketAux answers 402. Like the Reddit one this is shared across
# every ticker, because the quota is per account, not per symbol.
_marketaux_blocked_until = 0.0

# When the anonymous feed rate-limits us, every ticker backs off, not just the
# one that happened to hit it. The limit is per IP, so it is shared state.
_reddit_blocked_until = 0.0

# OAuth tokens last an hour; ask for a new one a minute early.
_reddit_token_cache: dict[str, Any] = {"token": None, "expires_at": 0.0}
_reddit_token_lock = asyncio.Lock()


@dataclass
class SourceOutcome:
    """
    What one source returned, and why it returned that.

    ``status`` is one of:
      ok        — items were returned
      empty     — the source answered, and had nothing for this ticker
      disabled  — no credentials configured, so we never asked
      error     — the source was asked and failed; ``detail`` says how
    """

    items: list[dict] = field(default_factory=list)
    status: str = "empty"
    detail: Optional[str] = None

    @property
    def count(self) -> int:
        return len(self.items)


# Query parameters whose values are credentials. MarketAux takes its key as
# `api_token` in the URL, and httpx puts the full URL in some exception
# messages — which would otherwise travel into `source_status.detail` and out
# through the public API response.
def _safe_detail(exc: Exception) -> str:
    """
    Describe a failure without quoting anything secret.

    Source details are published on every analyse response, so an exception
    message that happens to contain the request URL would put a live API key
    into a public payload. Truncated as well: a provider stack trace is not
    something to broadcast either.
    """
    return safe_detail(exc)


def _title_key(title: str) -> str:
    """
    A headline reduced to something comparable across publishers.

    Syndicators reformat punctuation and spacing, so the same story arrives
    with curly quotes from one and straight from another. Letters and digits
    only, which is crude and exactly enough to catch a republished headline.
    """
    return re.sub(r"[^a-z0-9]+", "", (title or "").lower())


def _strip_html(raw: str) -> str:
    """
    Reduce a fragment of feed HTML to readable text.

    Unescape, then strip, then unescape again. Reddit escapes the post body and
    Atom escapes it a second time, so how much decoding has already happened by
    the time we get here depends on the parser. Stripping tags first would miss
    markup that is still sitting in its escaped form, and leave it in the text.
    """
    if not raw:
        return ""
    text = _TAG_RE.sub(" ", html.unescape(raw))
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def _iso_to_epoch(value: str) -> float:
    """Best-effort ISO-8601 to POSIX seconds; 0.0 when unparseable."""
    if not value:
        return 0.0
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


# ---------------------------------------------------------------------------
# Reddit
# ---------------------------------------------------------------------------

async def _reddit_token() -> Optional[str]:
    """
    An app-only OAuth token, or None when no credentials are configured.

    Reddit's free "script" app allows about 100 requests a minute, against
    roughly one a minute for anonymous clients, so this is the difference
    between the source working and the source being decorative. Tokens last an
    hour and are shared across requests.
    """
    settings = get_settings()
    client_id = settings.REDDIT_CLIENT_ID
    client_secret = settings.REDDIT_CLIENT_SECRET
    if not (client_id and client_secret):
        return None

    async with _reddit_token_lock:
        if _reddit_token_cache["token"] and time.monotonic() < _reddit_token_cache["expires_at"]:
            return _reddit_token_cache["token"]

        try:
            async with httpx.AsyncClient(timeout=REDDIT_TIMEOUT) as client:
                response = await client.post(
                    REDDIT_TOKEN_URL,
                    auth=(client_id, client_secret),
                    data={"grant_type": "client_credentials"},
                    headers={"User-Agent": REDDIT_USER_AGENT},
                )
                response.raise_for_status()
                payload = response.json()
        except Exception as exc:  # noqa: BLE001
            # Fall back to the anonymous feed rather than failing the source.
            logger.warning("Reddit OAuth token request failed: %s", exc)
            return None

        token = payload.get("access_token")
        if not token:
            return None

        _reddit_token_cache["token"] = token
        _reddit_token_cache["expires_at"] = time.monotonic() + float(payload.get("expires_in", 3600)) - 60
        logger.info("Reddit OAuth token acquired")
        return token


def _posts_from_listing(data: dict) -> list[dict]:
    """Normalise Reddit's JSON listing shape (the authenticated response)."""
    posts = []
    for wrapper in data.get("data", {}).get("children", []):
        post = wrapper.get("data", {})
        posts.append({
            "source": "reddit",
            "subreddit": post.get("subreddit", ""),
            "post_id": post.get("id", ""),
            "created_utc": post.get("created_utc", 0),
            "author": post.get("author", "[deleted]"),
            "title": post.get("title", ""),
            "text": post.get("selftext", ""),
            "url": f"https://reddit.com{post.get('permalink', '')}",
            # Unlike RSS, the authenticated API does return scores.
            "score": post.get("score", 0),
        })
    return posts


async def _reddit_authenticated(ticker: str, limit: int, token: str) -> SourceOutcome:
    """Search via the OAuth API, which returns scores and a usable rate limit."""
    url = f"{REDDIT_OAUTH_URL}/r/{REDDIT_MULTI}/search"
    params = {
        "q": ticker,
        "restrict_sr": "1",
        "sort": "new",
        "t": "week",
        "limit": limit,
    }
    headers = {"Authorization": f"bearer {token}", "User-Agent": REDDIT_USER_AGENT}

    try:
        async with httpx.AsyncClient(timeout=REDDIT_TIMEOUT) as client:
            response = await client.get(url, params=params, headers=headers)
            if response.status_code == 401:
                # Token expired early or was revoked; drop it so the next call
                # fetches a fresh one rather than failing forever.
                _reddit_token_cache["expires_at"] = 0.0
                return SourceOutcome([], "error", "HTTP 401 — Reddit token rejected")
            response.raise_for_status()
            posts = _posts_from_listing(response.json())
    except httpx.HTTPStatusError as exc:
        return SourceOutcome([], "error", f"HTTP {exc.response.status_code}")
    except Exception as exc:  # noqa: BLE001
        logger.warning("Reddit OAuth search failed for %s: %s", ticker, exc)
        return SourceOutcome([], "error", _safe_detail(exc))

    if not posts:
        return SourceOutcome([], "empty", "no posts in the last week")

    logger.info("Reddit (authenticated): %d posts for %s", len(posts), ticker)
    return SourceOutcome(posts, "ok")


def _only_about_the_company(
    outcome: SourceOutcome, ticker: str, company_name: Optional[str]
) -> SourceOutcome:
    """
    Drop the Reddit posts that merely matched the search text.

    The search is ``q=<ticker>`` against the investing subreddits, which for a
    ticker that is also a word — ALL, IT, ON, SO, NOW, KEY — returns the
    subreddit's general chatter. Those posts were being counted as mentions
    and scored as discussion of the company.
    """
    if outcome.status != "ok":
        return outcome

    kept = _filter_relevant(
        outcome.items, ticker, company_name,
        fields=("title", "text"), fallback=False,
    )
    if len(kept) == outcome.count:
        return outcome

    logger.info(
        "Reddit: %d of %d posts mention %s", len(kept), outcome.count, ticker
    )
    if not kept:
        return SourceOutcome(
            [], "empty",
            f"posts matched a search for {ticker} but none mention the company",
        )
    return SourceOutcome(kept, "ok", outcome.detail)


async def _fetch_reddit(
    ticker: str, limit: int = 25, company_name: Optional[str] = None
) -> SourceOutcome:
    """
    Fetch recent Reddit posts about a ticker from the public RSS feeds.

    Two things about this are deliberate.

    **RSS, not JSON.** Reddit's ``/search.json`` endpoint now answers
    unauthenticated clients with HTTP 403 no matter what User-Agent is sent,
    and ``old.reddit.com`` redirects those requests to an interstitial. The
    ``.rss`` feeds are still open. The cost is that RSS carries no score, so
    every post comes back with ``score: 0``; nothing downstream weights by
    score, and a post we can read unauthenticated beats an upvote count we
    cannot.

    **One request, not three.** ``/r/a+b+c/search.rss`` searches all three
    subreddits at once and labels each entry with its origin. Fetching them
    separately tripled our request count against a limiter that allows roughly
    ten a minute, and reliably earned HTTP 429.
    """
    ticker = ticker.upper().strip()

    cached = _reddit_cache.get(ticker)
    if cached is not None:
        return cached

    token = await _reddit_token()
    if token:
        outcome = await _reddit_authenticated(ticker, limit, token)
    else:
        outcome = await _reddit_anonymous(ticker, limit)

    # Cache failures too: hammering a source that just rate-limited us is how a
    # slow hour becomes a blocked one.
    #
    # The raw feed is what gets cached, and relevance is applied after. The
    # cache is keyed by ticker alone, so storing a filtered feed would pin one
    # company's filter onto every later caller.
    _reddit_cache.set(ticker, outcome)
    return _only_about_the_company(outcome, ticker, company_name)


async def _reddit_anonymous(ticker: str, limit: int) -> SourceOutcome:
    """
    The keyless RSS path, used when no Reddit credentials are configured.

    Best-effort by nature: Reddit allows anonymous clients roughly one request
    a minute, so under any real traffic most calls here will be refused. It is
    kept because it costs nothing and does work for low-volume use; configuring
    REDDIT_CLIENT_ID / REDDIT_CLIENT_SECRET is what makes the source dependable.
    """
    global _reddit_blocked_until

    if time.monotonic() < _reddit_blocked_until:
        remaining = int(_reddit_blocked_until - time.monotonic())
        return SourceOutcome(
            [], "error",
            f"rate limited by Reddit; backing off for another {remaining}s "
            "(set REDDIT_CLIENT_ID/REDDIT_CLIENT_SECRET to avoid this)",
        )

    await _reddit_gate.wait()

    url = f"{REDDIT_BASE_URL}/r/{REDDIT_MULTI}/search.rss"
    params = {
        "q": ticker,
        "restrict_sr": "1",
        "sort": "new",
        "t": "week",
        "limit": limit,
    }
    headers = {"User-Agent": REDDIT_USER_AGENT}

    try:
        async with httpx.AsyncClient(timeout=REDDIT_TIMEOUT, follow_redirects=True) as client:
            response = await client.get(url, params=params, headers=headers)
            response.raise_for_status()
            root = ET.fromstring(response.content)
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        detail = f"HTTP {status}"
        if status == 429:
            detail += (
                " — rate limited by Reddit; anonymous access allows roughly one "
                "request a minute. Set REDDIT_CLIENT_ID/REDDIT_CLIENT_SECRET."
            )
            _reddit_blocked_until = time.monotonic() + REDDIT_COOLDOWN_AFTER_429
        elif status == 403:
            detail += " — Reddit refused an unauthenticated request"
        logger.warning("Reddit failed for %s: %s", ticker, detail)
        return SourceOutcome([], "error", detail)
    except httpx.TimeoutException:
        return SourceOutcome([], "error", "request timed out")
    except ET.ParseError as exc:
        return SourceOutcome([], "error", f"unparseable feed ({exc})")
    except Exception as exc:  # noqa: BLE001 - a bad source must not break the request
        logger.warning("Reddit failed for %s: %s", ticker, exc)
        return SourceOutcome([], "error", _safe_detail(exc))

    posts: list[dict] = []
    for entry in root.findall("a:entry", ATOM_NS):
        title = (entry.findtext("a:title", default="", namespaces=ATOM_NS) or "").strip()
        content = entry.findtext("a:content", default="", namespaces=ATOM_NS) or ""
        author = entry.findtext("a:author/a:name", default="", namespaces=ATOM_NS) or ""
        updated = entry.findtext("a:updated", default="", namespaces=ATOM_NS) or ""
        link_el = entry.find("a:link", ATOM_NS)
        entry_id = entry.findtext("a:id", default="", namespaces=ATOM_NS) or ""

        category = entry.find("a:category", ATOM_NS)
        subreddit = (category.get("label", "") if category is not None else "").removeprefix("r/")

        posts.append({
            "source": "reddit",
            "subreddit": subreddit,
            "post_id": entry_id.rsplit("_", 1)[-1] if entry_id else "",
            "created_utc": _iso_to_epoch(updated),
            "author": author.removeprefix("/u/") or "[deleted]",
            "title": title,
            "text": _strip_html(content),
            "url": link_el.get("href", "") if link_el is not None else "",
            # RSS carries no score. See the docstring.
            "score": 0,
        })

    if not posts:
        return SourceOutcome([], "empty", "no posts in the last week")

    logger.info("Reddit: %d posts for %s", len(posts), ticker)
    return SourceOutcome(posts, "ok")


async def fetch_reddit_posts_for_ticker(ticker: str, limit: int = 25) -> list[dict]:
    """Backwards-compatible wrapper returning only the posts."""
    return (await _fetch_reddit(ticker, limit)).items


# ---------------------------------------------------------------------------
# Yahoo Finance news
# ---------------------------------------------------------------------------

def _yahoo_news_blocking(ticker: str) -> list[dict]:
    """yfinance is synchronous; callers run this in a thread."""
    import yfinance as yf

    return yf.Ticker(ticker).news or []


def _normalise_yahoo_article(raw: dict) -> Optional[dict]:
    """Flatten one yfinance news entry, or None if it carries no usable text."""
    content = raw.get("content") or raw
    title = (content.get("title") or "").strip()
    if not title:
        return None

    summary = (content.get("summary") or content.get("description") or "").strip()
    url = ""
    for key in ("canonicalUrl", "clickThroughUrl"):
        candidate = content.get(key) or {}
        if isinstance(candidate, dict) and candidate.get("url"):
            url = candidate["url"]
            break

    provider = content.get("provider") or {}
    published = content.get("pubDate") or content.get("displayTime") or ""

    return {
        "source": "yahoo_finance",
        "news_source": provider.get("displayName", "") if isinstance(provider, dict) else "",
        "title": title,
        "description": summary,
        "full_text": "",
        "url": url,
        "published_at": published,
        # Yahoo does not score sentiment. The ML models read the text instead;
        # a fabricated 0 here would be averaged into the simple-analysis path
        # as "neutral", so downstream must treat None as "unscored".
        "sentiment_score": None,
        "relevance_score": 0,
        "keywords": [],
        "is_cached": False,
        "entities": [],
    }


def _entity_standing(article: dict, ticker: str) -> dict:
    """
    Where MarketAux placed our symbol among the companies it found.

    Three things come back. ``in_title`` is categorical and needs no scale:
    MarketAux reports, per mention, whether it found the entity in the title
    or the body, and a company named in the title is what the article is
    about. ``score`` is our symbol's match_score, and ``rival_lead`` is the
    highest score among the *other* companies in the article — which is what
    tells "one of the companies this is about" from "mentioned in passing".

    ``rival_lead`` is 0 when MarketAux listed no other company, which is the
    normal case because we ask it to filter entities to our query. A zero
    there means "no comparison available", not "our symbol dominates".
    """
    score = 0.0
    rival_lead = 0.0
    in_title = False

    for entity in article.get("entities") or []:
        if not isinstance(entity, dict):
            continue
        try:
            value = float(entity.get("match_score") or 0.0)
        except (TypeError, ValueError):
            value = 0.0

        if (entity.get("symbol") or "").upper() == ticker:
            score = value
            in_title = any(
                isinstance(h, dict) and (h.get("highlighted_in") or "") == "title"
                for h in (entity.get("highlights") or [])
            )
        else:
            rival_lead = max(rival_lead, value)

    return {"score": score, "rival_lead": rival_lead, "in_title": in_title}


def _marketaux_vouches_for_it(article: dict) -> bool:
    """
    Whether MarketAux places this article's subject on our symbol.

    This only ever rescues an article the name rule rejected — a title like
    "iPhone maker cuts orders" names no company our rule knows, while
    MarketAux has found AAPL and can say where. It is deliberately not
    allowed to overrule a name match: the case that would want vetoing is the
    market-research filler that lists ten companies, and there our symbol is
    in the title, so MarketAux agrees with the name rule rather than
    contradicting it. There is nothing for a veto to catch and it could only
    throw away real coverage.

    In practice the title signal is the one that fires, since `filter_entities`
    leaves most responses with no other company to compare against. The ratio
    is kept because it is correct when one is there.
    """
    standing = article.get("entity_match") or {}

    if standing.get("in_title"):
        return True

    score = standing.get("score") or 0.0
    rival_lead = standing.get("rival_lead") or 0.0
    if not rival_lead:
        return False

    return score >= MARKETAUX_LEAD_SHARE * rival_lead


def _marketaux_relevant(
    articles: list[dict], ticker: str, company_name: Optional[str]
) -> list[dict]:
    """
    Apply both relevance signals to a MarketAux feed, and record which spoke.

    The counts are logged because the title signal is the one part of this
    that cannot be checked from a developer machine. Whether MarketAux still
    returns `highlights` when we send `filter_entities=true` is undocumented,
    and if it does not, `in_title` is simply never true: the name rule carries
    the filter alone and nothing fails loudly. "provider vouched 0" in the log
    is what that looks like, and it is the difference between this signal
    working and quietly doing nothing.
    """
    kept = _filter_relevant(
        articles, ticker, company_name, also=_marketaux_vouches_for_it
    )

    vouched = [a for a in kept if _marketaux_vouches_for_it(a)]
    by_title = sum(
        1 for a in vouched if (a.get("entity_match") or {}).get("in_title")
    )
    comparable = sum(
        1 for a in articles if (a.get("entity_match") or {}).get("rival_lead")
    )

    logger.info(
        "MarketAux relevance for %s: kept %d of %d; provider vouched %d "
        "(%d by a title mention, %d by score); %d article(s) listed another "
        "company to compare against",
        ticker, len(kept), len(articles), len(vouched),
        by_title, len(vouched) - by_title, comparable,
    )
    return kept


def _filter_relevant(
    items: list[dict],
    ticker: str,
    company_name: Optional[str],
    fields: tuple[str, ...] = ("title", "description"),
    fallback: bool = True,
    also: Optional[Callable[[dict], bool]] = None,
) -> list[dict]:
    """
    Keep the items that actually name the company.

    The matching rule is shared with the attention sweep — see
    ``app.core.company_names``, which documents what this function's own
    previous rule got wrong. In short: it lowercased the ticker and
    substring-matched it, so ALL matched the word "all" and IT matched
    anything, and it accepted the first word of the company name on its own,
    so any story saying "universal" scored as Universal Health Services.

    Matching runs over every field named rather than the title alone. These
    paths score the text they keep, so a company named anywhere in that text
    is being written about; the attention sweep matches on the headline alone
    because it picks one headline to display.

    ``also`` is a second, independent way for an item to qualify, used by
    MarketAux to let the provider's own entity matching speak. It can only
    add items, never remove one the name matched.

    ``fallback`` says what to do when nothing matches, and the two sources
    that set it differently have different reasons:

    * **Keep everything** for Yahoo and MarketAux. Both scope their feed to
      the symbol themselves, so an article that fails to name the company is
      usually drift at the tail of a feed that is still broadly about it. A
      loose story beats no sentiment at all for a thinly covered listing.
    * **Keep nothing** for Reddit, because there the noise is the query. A
      bare text search for "ALL" inside r/stocks returns posts containing the
      word "all", which is most of them; they are not weak evidence about
      Allstate, they are evidence about nothing. "No discussion found" is the
      honest answer and the service already reports it.
    """
    kept = [
        item for item in items
        if names_company(
            ". ".join(str(item.get(f) or "") for f in fields), ticker, company_name
        )
        or (also is not None and also(item))
    ]

    if kept or not fallback:
        return kept

    # Nothing in the feed names the company. Sector-adjacent sentiment is
    # thin evidence, so say so in the log rather than letting it pass as a
    # clean reading.
    logger.info(
        "no article names %s; scoring %d unmatched article(s)",
        ticker, len(items),
    )
    return items


async def _fetch_yahoo_news(
    ticker: str,
    company_name: Optional[str] = None,
    limit: int = 15,
) -> SourceOutcome:
    """Fetch ticker news from Yahoo Finance. No credentials required."""
    ticker = ticker.upper().strip()

    cache_key = f"{ticker}|{company_name or ''}|{limit}"
    cached = _yahoo_cache.get(cache_key)
    if cached is not None:
        return cached

    try:
        loop = asyncio.get_running_loop()
        raw = await loop.run_in_executor(None, _yahoo_news_blocking, ticker)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Yahoo news failed for %s: %s", ticker, exc)
        return SourceOutcome([], "error", _safe_detail(exc))

    articles = [a for a in (_normalise_yahoo_article(r) for r in raw) if a]
    if not articles:
        return SourceOutcome([], "empty", "Yahoo listed no stories for this ticker")

    articles = _filter_relevant(articles, ticker, company_name)[:limit]
    logger.info("Yahoo news: %d articles for %s", len(articles), ticker)

    outcome = SourceOutcome(articles, "ok")
    _yahoo_cache.set(cache_key, outcome)
    return outcome


# ---------------------------------------------------------------------------
# Article full text
# ---------------------------------------------------------------------------

async def fetch_article_content(url: str, timeout: float = 3.0) -> str:
    """
    Fetch and extract the main text of an article.

    Uses trafilatura to strip ads, navigation and boilerplate, and truncates to
    MAX_ARTICLE_LENGTH so the result stays cheap to feed to a model.
    """
    if not url:
        return ""

    try:
        loop = asyncio.get_event_loop()

        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get(url, follow_redirects=True)
            downloaded = response.text

        if not downloaded:
            return ""

        text = await asyncio.wait_for(
            loop.run_in_executor(
                None,
                lambda: trafilatura.extract(
                    downloaded,
                    include_comments=False,
                    include_tables=False,
                    no_fallback=True,
                ),
            ),
            timeout=3.0,
        )

        if not text:
            return ""

        if len(text) > MAX_ARTICLE_LENGTH:
            text = text[:MAX_ARTICLE_LENGTH] + "... [TRUNCATED]"

        return text

    except asyncio.TimeoutError:
        logger.warning("Timeout fetching content from %s (>%ss)", url, timeout)
        return ""
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to extract content from %s: %s", url, exc)
        return ""


# ---------------------------------------------------------------------------
# MarketAux
# ---------------------------------------------------------------------------

def _seconds_until_utc_midnight(now: Optional[datetime] = None) -> float:
    """How long until MarketAux's daily quota resets.

    A fixed cooldown would be wrong in both directions: too short and it
    resumes hammering a spent quota, too long and it sits out the first hours
    of a fresh day. The reset is a wall-clock event, so the breaker expires at
    that event.
    """
    moment = now or datetime.now(timezone.utc)
    tomorrow = (moment + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return max(1.0, (tomorrow - moment).total_seconds())


async def _fetch_marketaux(
    ticker: str,
    limit: int = 10,
    url_filter_func: Optional[Callable[[str], Awaitable[bool]]] = None,
    skip_full_text: bool = False,
    company_name: Optional[str] = None,
) -> SourceOutcome:
    """
    Fetch financial news from MarketAux, which scores sentiment per entity.

    The key is read from Settings rather than ``os.getenv`` at import time, so
    that this agrees with the /health readout. They disagreed before: health
    reported the key as present while this module had captured an empty string.
    """
    global _marketaux_blocked_until

    ticker = ticker.upper().strip()
    api_key = get_settings().MARKETAUX_API_KEY

    if not api_key:
        return SourceOutcome([], "disabled", "MARKETAUX_API_KEY is not set")

    if time.monotonic() < _marketaux_blocked_until:
        return SourceOutcome([], "error", MARKETAUX_QUOTA_MESSAGE)

    # Cached per ticker and per limit: a request for ten articles must not be
    # served from an entry that only holds three.
    # Relevance is applied after the cache, not before it: the cache exists to
    # protect a 100-request daily quota across redeploys, and keying it by
    # company name as well would halve its hit rate for no gain.
    cache_key = f"{ticker}:{limit}:{int(bool(skip_full_text))}"
    cached = _marketaux_cache.get(cache_key)
    if cached is not None:
        return SourceOutcome(
            _marketaux_relevant(list(cached), ticker, company_name), "ok"
        )

    async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as client:
        try:
            params = {
                "api_token": api_key,
                "symbols": ticker,
                "limit": limit,
                "filter_entities": "true",
                "language": "en",
                "sort": "published_desc",
            }

            response = await client.get(MARKETAUX_BASE_URL, params=params)
            response.raise_for_status()
            data = response.json()

            # MarketAux can answer 200 with an error envelope rather than data.
            if isinstance(data, dict) and data.get("error"):
                err = data["error"]
                detail = f"{err.get('code', 'error')}: {err.get('message', '')}".strip()
                logger.warning("MarketAux rejected the request for %s: %s", ticker, detail)
                return SourceOutcome([], "error", detail)

            articles = data.get("data", [])

            async def process_article(article: dict) -> dict:
                url = article.get("url", "")
                full_text = ""
                is_cached = False

                if url_filter_func and url and not skip_full_text:
                    try:
                        if await url_filter_func(url):
                            is_cached = True
                    except Exception as exc:  # noqa: BLE001
                        logger.error("Error in url_filter_func: %s", exc)

                if url and not is_cached and not skip_full_text:
                    full_text = await fetch_article_content(url)

                ticker_sentiment = 0
                ticker_relevance = 0
                for entity in article.get("entities", []):
                    if entity.get("symbol", "").upper() == ticker:
                        ticker_sentiment = entity.get("sentiment_score", 0)
                        ticker_relevance = entity.get("match_score", 0)
                        break

                standing = _entity_standing(article, ticker)

                return {
                    "source": "marketaux",
                    "news_source": article.get("source", ""),
                    "title": article.get("title", ""),
                    "description": article.get("description", "") or article.get("snippet", ""),
                    "full_text": full_text,
                    "url": url,
                    "published_at": article.get("published_at", ""),
                    "sentiment_score": ticker_sentiment,
                    "relevance_score": ticker_relevance,
                    # Our symbol's standing among the entities MarketAux
                    # found, carried so the relevance filter can read it.
                    "entity_match": standing,
                    "keywords": article.get("keywords", "").split(",") if article.get("keywords") else [],
                    "is_cached": is_cached,
                    "entities": [
                        {
                            "symbol": e.get("symbol"),
                            "name": e.get("name"),
                            "sentiment": e.get("sentiment_score", 0),
                            "match_score": e.get("match_score", 0),
                        }
                        for e in article.get("entities", [])[:5]
                    ],
                }

            news_articles = list(await asyncio.gather(*[process_article(a) for a in articles]))
            if not news_articles:
                return SourceOutcome([], "empty", "MarketAux had no articles for this symbol")

            logger.info("MarketAux: %d articles for %s", len(news_articles), ticker)
            # Only successes are cached. Caching an empty or failed result
            # would turn one bad minute into half an hour of nothing.
            _marketaux_cache.set(cache_key, list(news_articles))
            return SourceOutcome(
                _marketaux_relevant(news_articles, ticker, company_name), "ok"
            )

        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code
            # These are the ones worth telling a human apart.
            known = {
                401: "invalid or missing API token",
                402: "plan limit reached — MarketAux wants an upgrade",
                429: "rate limit exceeded (free tier is 100 requests/day)",
            }
            detail = f"HTTP {code}"
            if code in known:
                detail += f" — {known[code]}"
            if code in (402, 429):
                # The quota is per account, so every ticker backs off, not just
                # the one that happened to hit the wall.
                _marketaux_blocked_until = (
                    time.monotonic() + _seconds_until_utc_midnight()
                )
                logger.warning(
                    "MarketAux quota exhausted (%s); pausing until UTC midnight", detail
                )
                return SourceOutcome([], "error", f"{detail} — {MARKETAUX_QUOTA_MESSAGE}")
            logger.warning("MarketAux failed for %s: %s", ticker, detail)
            return SourceOutcome([], "error", detail)
        except httpx.TimeoutException:
            return SourceOutcome([], "error", "request timed out")
        except Exception as exc:  # noqa: BLE001
            logger.error("Unexpected MarketAux error for %s: %s", ticker, exc)
            return SourceOutcome([], "error", _safe_detail(exc))


async def fetch_marketaux_news(
    ticker: str,
    limit: int = 10,
    url_filter_func: Optional[Callable[[str], Awaitable[bool]]] = None,
    skip_full_text: bool = False,
) -> list[dict]:
    """Backwards-compatible wrapper returning only the articles."""
    outcome = await _fetch_marketaux(ticker, limit, url_filter_func, skip_full_text)
    return outcome.items


# ---------------------------------------------------------------------------
# Twitter / X
# ---------------------------------------------------------------------------

def _twitter_provider() -> dict[str, str]:
    """The configured provider, falling back to the documented default."""
    name = (get_settings().TWITTER_API_PROVIDER or DEFAULT_TWITTER_PROVIDER).strip().lower()
    provider = TWITTER_PROVIDERS.get(name)
    if provider is None:
        logger.warning(
            "Unknown TWITTER_API_PROVIDER %r; using %s. Valid: %s",
            name, DEFAULT_TWITTER_PROVIDER, ", ".join(TWITTER_PROVIDERS),
        )
        return TWITTER_PROVIDERS[DEFAULT_TWITTER_PROVIDER]
    return provider


def _normalise_tweet(tweet: dict) -> dict:
    """
    Flatten one tweet from either provider.

    The two disagree on field names, so both spellings are tried. Reading a
    missing field as 0 is fine here — engagement counts are used for weighting,
    not reported as facts.
    """
    username = tweet.get("username") or (tweet.get("author") or {}).get("userName", "")
    tweet_id = str(tweet.get("id") or tweet.get("id_str") or "")

    return {
        "source": "twitter",
        "tweet_id": tweet_id,
        "text": tweet.get("full_text") or tweet.get("text", ""),
        "created_at": tweet.get("created_at") or tweet.get("createdAt", ""),
        "author": username,
        "followers": 0,  # Not provided in search results by either provider.
        "likes": tweet.get("favorite_count") or tweet.get("likeCount", 0),
        "retweets": tweet.get("retweet_count") or tweet.get("retweetCount", 0),
        "replies": tweet.get("reply_count") or tweet.get("replyCount", 0),
        "views": tweet.get("view_count") or tweet.get("viewCount", 0),
        "url": f"https://twitter.com/{username or 'i'}/status/{tweet_id}",
    }


async def _fetch_twitter(ticker: str, limit: int = 20) -> SourceOutcome:
    """Fetch recent tweets about a ticker from the configured provider."""
    ticker = ticker.upper().strip()
    cashtag = f"${ticker}"
    api_key = get_settings().TWITTER_API_KEY

    if not api_key:
        return SourceOutcome([], "disabled", "TWITTER_API_KEY is not set")

    provider = _twitter_provider()
    url = provider["url"]
    params = {"query": f"{cashtag} lang:en", provider["query_type_param"]: "Latest"}
    headers = {provider["header"]: api_key}

    async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as client:
        try:
            response = await client.get(url, params=params, headers=headers)

            if response.status_code == 429:
                retry_after = int(response.headers.get("Retry-After", 15))
                logger.warning("Twitter 429 for %s — waiting %ss then retrying", ticker, retry_after)
                await asyncio.sleep(retry_after)
                response = await client.get(url, params=params, headers=headers)

            response.raise_for_status()
            data = response.json()

            tweets = data.get(provider["results_key"]) or []
            normalized: list[dict] = []

            for tweet in tweets:
                if tweet.get("is_retweet") or tweet.get("isRetweet"):
                    continue
                normalized.append(_normalise_tweet(tweet))
                if len(normalized) >= limit:
                    break

            if not normalized:
                return SourceOutcome([], "empty", "no matching tweets")

            logger.info("Twitter: %d tweets for %s via %s", len(normalized), ticker, provider["host"])
            return SourceOutcome(normalized, "ok")

        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code
            detail = f"HTTP {code}"
            if code in (401, 403):
                # Naming the host is the whole point: a key bought from the
                # other provider produces this exact error, and without the
                # host there is nothing to suggest that is what happened.
                others = [n for n in TWITTER_PROVIDERS if n != _provider_name()]
                detail += (
                    f" — {provider['host']} rejected this key. If you signed up with "
                    f"{' or '.join(others)}, set TWITTER_API_PROVIDER to it."
                )
            elif code == 429:
                detail += f" — rate limited by {provider['host']}"
            logger.warning("Twitter failed for %s: %s", ticker, detail)
            return SourceOutcome([], "error", detail)
        except Exception as exc:  # noqa: BLE001
            logger.error("Error fetching tweets for %s: %s", ticker, exc)
            return SourceOutcome([], "error", _safe_detail(exc))


def _provider_name() -> str:
    name = (get_settings().TWITTER_API_PROVIDER or DEFAULT_TWITTER_PROVIDER).strip().lower()
    return name if name in TWITTER_PROVIDERS else DEFAULT_TWITTER_PROVIDER


async def fetch_twitter_posts(ticker: str, limit: int = 20, min_followers: int = 50) -> list[dict]:
    """Backwards-compatible wrapper returning only the tweets."""
    return (await _fetch_twitter(ticker, limit)).items


# ---------------------------------------------------------------------------
# Aggregate
# ---------------------------------------------------------------------------

async def fetch_all_sentiment_sources(
    ticker: str,
    url_filter_func: Optional[Callable[[str], Awaitable[bool]]] = None,
    skip_full_text: bool = False,
    company_name: Optional[str] = None,
) -> dict[str, Any]:
    """
    Fetch sentiment data from every available source, in parallel.

    Returns a dict with:
        ticker          — the symbol queried
        reddit_posts    — list of Reddit post dicts
        news_articles   — Yahoo Finance plus MarketAux, newest first
        marketaux_news  — alias of ``news_articles`` (kept for older callers)
        twitter_posts   — list of tweet dicts
        source_status   — per-source {status, count, detail}, so a caller can
                          tell "no coverage" apart from "credentials rejected"
    """
    ticker = ticker.upper().strip()

    results = await asyncio.gather(
        _fetch_reddit(ticker, company_name=company_name),
        _fetch_yahoo_news(ticker, company_name=company_name),
        _fetch_marketaux(
            ticker,
            url_filter_func=url_filter_func,
            skip_full_text=skip_full_text,
            company_name=company_name,
        ),
        # Twitter is searched by cashtag ($AAPL), which is unambiguous, so it
        # needs no name filter.
        _fetch_twitter(ticker),
        return_exceptions=True,
    )

    names = ("reddit", "yahoo_finance", "marketaux", "twitter")
    outcomes: dict[str, SourceOutcome] = {}
    for name, result in zip(names, results):
        if isinstance(result, BaseException):
            logger.error("%s fetch raised for %s: %s", name, ticker, result)
            outcomes[name] = SourceOutcome(
                [], "error", _safe_detail(result if isinstance(result, Exception) else Exception(str(result)))
            )
        else:
            outcomes[name] = result

    # Yahoo and MarketAux both produce articles in the same shape, so the
    # analysers treat them as one pool. Newest first, and deduplicated by URL
    # because the two providers do syndicate the same stories.
    news: list[dict] = []
    seen: set[str] = set()
    for article in outcomes["yahoo_finance"].items + outcomes["marketaux"].items:
        # Deduplicated on URL *and* title. A syndicated story reaches us from
        # both providers at different URLs — the same Insider Monkey piece
        # arrived as "Insider Monkey" from one and "insidermonkey.com" from the
        # other — so a URL-only key let it through twice and the card showed
        # the identical headline stacked on itself.
        url = (article.get("url") or "").strip().lower()
        title = _title_key(article.get("title", ""))

        if (url and url in seen) or (title and title in seen):
            continue
        if url:
            seen.add(url)
        if title:
            seen.add(title)
        news.append(article)
    news.sort(key=lambda a: a.get("published_at") or "", reverse=True)

    source_status = {
        name: {
            "status": outcome.status,
            "count": outcome.count,
            "detail": outcome.detail,
        }
        for name, outcome in outcomes.items()
    }

    # Remember what actually happened, so /health can report observed reality
    # rather than inferring it from which keys are set.
    source_health.record_all(source_status)

    result = {
        "ticker": ticker,
        "reddit_posts": outcomes["reddit"].items,
        "news_articles": news,
        "marketaux_news": news,
        "twitter_posts": outcomes["twitter"].items,
        "source_status": source_status,
    }

    logger.info(
        "Sentiment fetch for %s: %d reddit, %d news (%d yahoo + %d marketaux), %d tweets",
        ticker,
        len(result["reddit_posts"]),
        len(news),
        outcomes["yahoo_finance"].count,
        outcomes["marketaux"].count,
        len(result["twitter_posts"]),
    )

    return result


async def main() -> None:
    """Manual smoke test: python -m app.services.ingestion.sentiment.sentiment_data_fetcher"""
    import json
    import sys

    ticker = sys.argv[1] if len(sys.argv) > 1 else "AAPL"
    data = await fetch_all_sentiment_sources(ticker, skip_full_text=True)

    print(f"\n=== {ticker} ===")
    for name, status in data["source_status"].items():
        mark = {"ok": "✅", "empty": "—", "disabled": "○", "error": "❌"}.get(status["status"], "?")
        line = f"{mark} {name:<14} {status['status']:<9} {status['count']:>3}"
        if status["detail"]:
            line += f"  ({status['detail']})"
        print(line)

    print("\nSample news:")
    for article in data["news_articles"][:5]:
        print(f"  [{article['source']}] {article['published_at'][:10]} {article['title'][:70]}")

    print("\nSample Reddit:")
    for post in data["reddit_posts"][:5]:
        print(f"  r/{post['subreddit']}: {post['title'][:70]}")


if __name__ == "__main__":
    asyncio.run(main())
