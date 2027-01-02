"""
Tests for the sentiment source fetchers.

The thing being pinned down here is not really the parsing — it is that a
source which *fails* reports failure. Every one of these sources used to
swallow its errors into an empty list, which made "MarketAux rejected our key"
and "this company had a quiet week" produce identical output.
"""

from __future__ import annotations

from datetime import datetime, timezone

import httpx
import pytest

from app.core.config import Settings
from app.services.ingestion.sentiment import sentiment_data_fetcher as fetcher
from app.services.ingestion.sentiment.sentiment_data_fetcher import (
    SourceOutcome,
    _filter_relevant,
    _normalise_yahoo_article,
    _strip_html,
)
from app.services.signals.live_signal_service import _broken_sources, _source_status


@pytest.fixture(autouse=True)
def _clear_source_caches():
    """
    The fetchers cache per ticker, including failures.

    Without this, a test that fetches AAPL successfully hands its result to the
    next test that asks for AAPL — which is the caching working correctly, and
    the tests lying to us.
    """
    fetcher._reddit_cache.clear()
    fetcher._yahoo_cache.clear()
    # MarketAux included. It was missing, and the moment a test exercised
    # that cache it handed its feed to the next test asking for the same
    # ticker — the exact lie this fixture exists to prevent.
    fetcher._marketaux_cache.clear()
    # The rate-limit breaker and the OAuth token are module-level, so a real
    # network call from an earlier test file (tests/api runs first) can leave
    # this module backing off before these tests even start.
    fetcher._reddit_blocked_until = 0.0
    fetcher._reddit_token_cache["token"] = None
    fetcher._reddit_token_cache["expires_at"] = 0.0
    # The gate spaces real requests ~1.1s apart; mocked transports need no
    # protection, and three tests paying that toll each is a slow suite.
    fetcher._reddit_gate._last = 0.0
    fetcher._reddit_gate._min_interval = 0.0
    yield
    fetcher._reddit_gate._min_interval = fetcher.REDDIT_REQUEST_SPACING


REDDIT_FEED = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <category term="stocks" label="r/stocks"/>
    <author><name>/u/someone</name></author>
    <content type="html">&lt;div&gt;Thinking about &amp;quot;AAPL&amp;quot; calls&lt;/div&gt;</content>
    <id>t3_abc123</id>
    <link href="https://www.reddit.com/r/stocks/comments/abc123/x/"/>
    <updated>2026-09-11T09:30:07+00:00</updated>
    <title>Is it too late to buy AAPL?</title>
  </entry>
</feed>
"""


class TestStripHtml:
    def test_unescapes_doubly_escaped_feed_content(self):
        # Reddit escapes once, Atom escapes again, so a single unescape leaves
        # &quot; visible in the post body.
        assert _strip_html("&lt;p&gt;&amp;quot;hi&amp;quot;&lt;/p&gt;") == '"hi"'

    def test_empty_input(self):
        assert _strip_html("") == ""


class TestRedditRss:
    @pytest.mark.asyncio
    async def test_parses_posts_from_the_rss_feed(self, monkeypatch):
        requests: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request.url.path)
            return httpx.Response(200, content=REDDIT_FEED.encode())

        _patch_httpx(monkeypatch, handler)

        outcome = await fetcher._fetch_reddit("AAPL")

        assert outcome.status == "ok"
        # One combined request covering every subreddit, not one request each.
        assert outcome.count == 1
        assert requests == [f"/r/{fetcher.REDDIT_MULTI}/search.rss"]

        post = outcome.items[0]
        assert post["subreddit"] == "stocks"  # taken from the category label
        assert post["title"] == "Is it too late to buy AAPL?"
        assert post["author"] == "someone"  # the /u/ prefix is stripped
        assert post["post_id"] == "abc123"
        assert '"AAPL"' in post["text"]
        assert post["created_utc"] > 0

    @pytest.mark.asyncio
    async def test_403_is_reported_as_an_error_not_as_no_posts(self, monkeypatch):
        # This is the regression that started all of this: Reddit began
        # rejecting unauthenticated JSON requests, and the app reported it as
        # "no recent posts about this stock".
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(403, content=b"blocked")

        _patch_httpx(monkeypatch, handler)

        outcome = await fetcher._fetch_reddit("AAPL")

        assert outcome.status == "error"
        assert outcome.count == 0
        assert "403" in outcome.detail

    @pytest.mark.asyncio
    async def test_a_repeat_lookup_is_served_from_cache(self, monkeypatch):
        # Reddit allows roughly ten requests a minute. A dashboard refreshing
        # six tickers must not spend six of them every time.
        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request.url.path)
            return httpx.Response(200, content=REDDIT_FEED.encode())

        _patch_httpx(monkeypatch, handler)

        first = await fetcher._fetch_reddit("AAPL")
        second = await fetcher._fetch_reddit("AAPL")

        assert len(calls) == 1
        assert second is first

    @pytest.mark.asyncio
    async def test_rate_limit_failures_are_cached_too(self, monkeypatch):
        # Retrying into a limiter that just refused us is how a slow minute
        # becomes a blocked hour.
        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request.url.path)
            return httpx.Response(429, content=b"slow down")

        _patch_httpx(monkeypatch, handler)

        first = await fetcher._fetch_reddit("AAPL")
        await fetcher._fetch_reddit("AAPL")

        assert len(calls) == 1
        assert first.status == "error"
        assert "rate limited" in first.detail


class TestRedditOAuth:
    """
    Credentials switch Reddit from best-effort to dependable.

    Anonymous access allows roughly one request a minute; a free Reddit app
    allows about a hundred. The point of these tests is that configuring
    credentials actually changes which code path runs.
    """

    @pytest.mark.asyncio
    async def test_uses_the_oauth_api_when_credentials_are_set(self, monkeypatch):
        _patch_settings(monkeypatch, reddit=("id", "secret"))

        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(str(request.url))
            if request.url.path.endswith("/access_token"):
                return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
            return httpx.Response(200, json={
                "data": {"children": [{"data": {
                    "id": "abc",
                    "subreddit": "stocks",
                    "title": "AAPL thoughts",
                    "selftext": "body",
                    "author": "someone",
                    "score": 42,
                    "created_utc": 1_760_000_000,
                    "permalink": "/r/stocks/comments/abc/x/",
                }}]}
            })

        _patch_httpx(monkeypatch, handler)

        outcome = await fetcher._fetch_reddit("AAPL")

        assert outcome.status == "ok"
        assert any("oauth.reddit.com" in url for url in seen)
        # The authenticated API returns scores; RSS does not.
        assert outcome.items[0]["score"] == 42
        assert outcome.items[0]["subreddit"] == "stocks"

    @pytest.mark.asyncio
    async def test_falls_back_to_rss_when_the_token_request_fails(self, monkeypatch):
        _patch_settings(monkeypatch, reddit=("id", "secret"))

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/access_token"):
                return httpx.Response(500, text="nope")
            return httpx.Response(200, content=REDDIT_FEED.encode())

        _patch_httpx(monkeypatch, handler)

        outcome = await fetcher._fetch_reddit("AAPL")

        # A broken token endpoint should degrade to the keyless path, not kill
        # the source outright.
        assert outcome.status == "ok"
        assert outcome.items[0]["title"] == "Is it too late to buy AAPL?"

    @pytest.mark.asyncio
    async def test_a_rejected_token_is_discarded_so_the_next_call_refreshes(self, monkeypatch):
        _patch_settings(monkeypatch, reddit=("id", "secret"))

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/access_token"):
                return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
            return httpx.Response(401, json={"message": "Unauthorized"})

        _patch_httpx(monkeypatch, handler)

        outcome = await fetcher._fetch_reddit("AAPL")

        assert outcome.status == "error"
        assert "401" in outcome.detail
        # Holding a token the server rejects would fail every later call too.
        assert fetcher._reddit_token_cache["expires_at"] == 0.0


class TestRedditBackoff:
    @pytest.mark.asyncio
    async def test_a_429_stops_us_asking_again_for_other_tickers(self, monkeypatch):
        # The limit is per IP, so one ticker hitting it means every ticker is
        # blocked. Asking anyway extends the block.
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(str(request.url))
            return httpx.Response(429, content=b"slow down")

        _patch_httpx(monkeypatch, handler)

        await fetcher._fetch_reddit("AAPL")
        second = await fetcher._fetch_reddit("TSLA")

        assert len(calls) == 1  # TSLA never left the building
        assert second.status == "error"
        assert "backing off" in second.detail
        assert "REDDIT_CLIENT_ID" in second.detail


class TestTwitterProviders:
    """
    Two resellers, non-interchangeable keys, and a bare 401 either way.

    The code called scrapebadger.com while env.example told you to sign up at
    twitterapi.io, so a key obtained by following the documentation was
    guaranteed to be rejected — and the error said only "HTTP 401".
    """

    @pytest.mark.asyncio
    async def test_blipbird_search_uses_only_its_own_key(self, monkeypatch):
        settings = Settings(_env_file=None, TWITTER_API_PROVIDER=" Blipbird ",
                            TWITTER_API_KEY="legacy", BLIPBIRD_API_KEY="separate")
        monkeypatch.setattr(fetcher, "get_settings", lambda: settings)
        seen = []

        def handler(request):
            seen.append(request)
            return httpx.Response(200, json={"tweets": [
                {"id": "1", "isRetweet": True}, {"id": "2", "text": "$MSFT"},
                {"id": "3", "text": "extra"},
            ], "has_next_page": True, "next_cursor": "more"})

        _patch_httpx(monkeypatch, handler)
        outcome = await fetcher._fetch_twitter("msft", limit=1)
        assert [row["tweet_id"] for row in outcome.items] == ["2"]
        request, = seen
        assert request.url.host == "api.blipbird.com"
        assert request.headers["x-api-key"] == "separate"
        assert dict(request.url.params) == {"query": "$MSFT lang:en", "queryType": "Latest"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("provider,legacy,new", [
        ("blipbird", "old", None), ("twitterapi.io", None, "new"),
        ("scrapebadger", None, "new"),
    ])
    async def test_no_cross_provider_key_fallback(self, monkeypatch, provider, legacy, new):
        settings = Settings(_env_file=None, TWITTER_API_PROVIDER=provider,
                            TWITTER_API_KEY=legacy, BLIPBIRD_API_KEY=new)
        monkeypatch.setattr(fetcher, "get_settings", lambda: settings)
        _patch_httpx(monkeypatch, lambda r: pytest.fail("unexpected HTTP request"))
        assert (await fetcher._fetch_twitter("TSLA")).status == "disabled"

    @pytest.mark.asyncio
    async def test_retirement_is_permanent_and_not_retried(self, monkeypatch):
        _patch_settings(monkeypatch, twitter="old")
        calls = []

        def handler(request):
            calls.append(request.url.host)
            return httpx.Response(410, json={"code": "service_discontinued"})

        _patch_httpx(monkeypatch, handler)
        outcome = await fetcher._fetch_twitter("AAPL")
        assert calls == ["api.twitterapi.io"]
        assert outcome.status == "error"
        assert "discontinued" in outcome.detail

    @pytest.mark.asyncio
    async def test_provider_error_is_not_a_quiet_ticker(self, monkeypatch):
        _patch_settings(monkeypatch, twitter="old")
        _patch_httpx(monkeypatch, lambda r: httpx.Response(200, json={"status": "error", "tweets": []}))
        assert (await fetcher._fetch_twitter("AAPL")).status == "error"

    @pytest.mark.asyncio
    async def test_each_provider_is_called_at_its_own_host(self, monkeypatch):
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request.url.host)
            return httpx.Response(200, json={"data": [], "tweets": []})

        _patch_httpx(monkeypatch, handler)

        for provider, host in [
            ("twitterapi.io", "api.twitterapi.io"),
            ("scrapebadger", "scrapebadger.com"),
        ]:
            seen.clear()
            _patch_settings(monkeypatch, twitter="k", twitter_provider=provider)
            await fetcher._fetch_twitter("AAPL")
            assert seen == [host]

    @pytest.mark.asyncio
    async def test_each_provider_gets_its_own_header_and_param_spelling(self, monkeypatch):
        captured: dict[str, httpx.Request] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["r"] = request
            return httpx.Response(200, json={"data": [], "tweets": []})

        _patch_httpx(monkeypatch, handler)

        _patch_settings(monkeypatch, twitter="k", twitter_provider="twitterapi.io")
        await fetcher._fetch_twitter("AAPL")
        assert captured["r"].headers.get("x-api-key") == "k"
        assert "queryType" in str(captured["r"].url)

        _patch_settings(monkeypatch, twitter="k", twitter_provider="scrapebadger")
        await fetcher._fetch_twitter("AAPL")
        assert "query_type" in str(captured["r"].url)

    @pytest.mark.asyncio
    async def test_a_401_names_the_host_and_the_alternative(self, monkeypatch):
        # The fix for the original bug: the error has to make the provider
        # mismatch visible, since that is the likeliest cause.
        _patch_settings(monkeypatch, twitter="k", twitter_provider="scrapebadger")
        _patch_httpx(monkeypatch, lambda r: httpx.Response(401, json={"detail": "nope"}))

        outcome = await fetcher._fetch_twitter("AAPL")

        assert outcome.status == "error"
        assert "scrapebadger.com rejected this key" in outcome.detail
        assert "twitterapi.io" in outcome.detail
        assert "TWITTER_API_PROVIDER" in outcome.detail

    @pytest.mark.asyncio
    async def test_an_unknown_provider_falls_back_rather_than_crashing(self, monkeypatch):
        _patch_settings(monkeypatch, twitter="k", twitter_provider="not-a-provider")
        _patch_httpx(monkeypatch, lambda r: httpx.Response(200, json={"tweets": []}))

        outcome = await fetcher._fetch_twitter("AAPL")
        assert outcome.status == "empty"

    @pytest.mark.asyncio
    async def test_tweets_normalise_from_either_field_spelling(self, monkeypatch):
        _patch_settings(monkeypatch, twitter="k", twitter_provider="twitterapi.io")
        _patch_httpx(monkeypatch, lambda r: httpx.Response(200, json={
            "tweets": [{
                "id": "123",
                "text": "AAPL looks interesting",
                "createdAt": "2026-09-12",
                "author": {"userName": "someone"},
                "likeCount": 5,
            }]
        }))

        outcome = await fetcher._fetch_twitter("AAPL")

        assert outcome.status == "ok"
        tweet = outcome.items[0]
        assert tweet["author"] == "someone"
        assert tweet["likes"] == 5
        assert tweet["url"] == "https://twitter.com/someone/status/123"

    @pytest.mark.asyncio
    async def test_retweets_are_skipped_under_either_spelling(self, monkeypatch):
        _patch_settings(monkeypatch, twitter="k", twitter_provider="twitterapi.io")
        _patch_httpx(monkeypatch, lambda r: httpx.Response(200, json={
            "tweets": [
                {"id": "1", "text": "rt", "isRetweet": True},
                {"id": "2", "text": "rt", "is_retweet": True},
            ]
        }))

        assert (await fetcher._fetch_twitter("AAPL")).status == "empty"


class TestMarketaux:
    @pytest.mark.asyncio
    async def test_missing_key_is_disabled_not_error(self, monkeypatch):
        _patch_settings(monkeypatch, marketaux=None)
        outcome = await fetcher._fetch_marketaux("AAPL")
        assert outcome.status == "disabled"
        assert "MARKETAUX_API_KEY" in outcome.detail

    @pytest.mark.asyncio
    async def test_401_explains_that_the_token_was_rejected(self, monkeypatch):
        _patch_settings(monkeypatch, marketaux="key")

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                401,
                json={"error": {"code": "invalid_api_token", "message": "bad token"}},
            )

        _patch_httpx(monkeypatch, handler)

        outcome = await fetcher._fetch_marketaux("AAPL")

        assert outcome.status == "error"
        assert "401" in outcome.detail
        assert "token" in outcome.detail.lower()

    @pytest.mark.asyncio
    async def test_error_envelope_returned_with_http_200(self, monkeypatch):
        # MarketAux does not always use the status code to say no.
        _patch_settings(monkeypatch, marketaux="key")

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={"error": {"code": "usage_limit_reached", "message": "no quota"}},
            )

        _patch_httpx(monkeypatch, handler)

        outcome = await fetcher._fetch_marketaux("AAPL")

        assert outcome.status == "error"
        assert "usage_limit_reached" in outcome.detail


class TestYahooNews:
    def test_normalises_a_nested_article(self):
        article = _normalise_yahoo_article({
            "content": {
                "title": "Apple beats expectations",
                "summary": "Revenue up.",
                "pubDate": "2026-09-12T10:00:00Z",
                "provider": {"displayName": "Reuters"},
                "canonicalUrl": {"url": "https://example.com/a"},
            }
        })

        assert article["source"] == "yahoo_finance"
        assert article["news_source"] == "Reuters"
        assert article["url"] == "https://example.com/a"
        # Yahoo does not score sentiment, and inventing a 0 would read as a
        # genuine "neutral" vote downstream.
        assert article["sentiment_score"] is None

    def test_untitled_articles_are_dropped(self):
        assert _normalise_yahoo_article({"content": {"title": "   "}}) is None

    def test_keeps_only_direct_matches_when_there_are_enough(self):
        articles = [
            _make_article("Apple launches a phone"),
            _make_article("Apple and its suppliers"),
            _make_article("Apple stock climbs"),
            _make_article("Sirius XM announces a deal"),
        ]

        kept = _filter_relevant(articles, "AAPL", "Apple Inc.")

        titles = [a["title"] for a in kept]
        assert "Sirius XM announces a deal" not in titles
        assert len(kept) == 3

    def test_keeps_everything_when_nothing_names_the_company(self):
        # A thinly covered listing should not end up with zero news just
        # because headlines name the company differently. This is the last
        # resort, though — any match at all now wins instead.
        articles = [_make_article("Sector rallies"), _make_article("Rates fall")]
        assert _filter_relevant(articles, "AAPL", "Apple Inc.") == articles

    def test_matches_on_the_root_of_an_international_symbol(self):
        articles = [
            _make_article("RACE posts record deliveries"),
            _make_article("RACE upgraded"),
            _make_article("RACE margin outlook"),
            _make_article("Unrelated market wrap"),
        ]

        kept = _filter_relevant(articles, "RACE.MI", None)

        assert len(kept) == 3
        assert all("RACE" in a["title"] for a in kept)


class TestNewsDeduplication:
    @pytest.mark.asyncio
    async def test_a_syndicated_story_is_not_listed_twice(self, monkeypatch):
        """
        The same piece reaches us from both providers at different URLs — one
        credited "Insider Monkey", the other "insidermonkey.com" — so a
        URL-only key let it through and the card stacked the identical
        headline on itself.
        """
        title = "Nvidia's 2 GW Australia AI Push Could Deepen Its Advantage"

        async def yahoo(*args, **kwargs):
            return SourceOutcome(
                [{"title": title, "url": "https://finance.yahoo.com/a", "source": "yahoo_finance"}],
                "ok",
            )

        async def marketaux(*args, **kwargs):
            return SourceOutcome(
                [{"title": title, "url": "https://insidermonkey.com/b", "source": "marketaux"}],
                "ok",
            )

        async def empty(*args, **kwargs):
            return SourceOutcome([], "empty")

        monkeypatch.setattr(fetcher, "_fetch_yahoo_news", yahoo)
        monkeypatch.setattr(fetcher, "_fetch_marketaux", marketaux)
        monkeypatch.setattr(fetcher, "_fetch_reddit", empty)
        monkeypatch.setattr(fetcher, "_fetch_twitter", empty)

        result = await fetcher.fetch_all_sentiment_sources("NVDA")

        assert len(result["news_articles"]) == 1

    def test_titles_match_across_publisher_punctuation(self):
        # Syndicators reformat quotes and dashes; the story is the same.
        assert fetcher._title_key("Nvidia’s “Big” Push — Explained") == fetcher._title_key(
            "Nvidia's \"Big\" Push - Explained"
        )

    def test_distinct_headlines_are_kept(self):
        assert fetcher._title_key("Apple rises") != fetcher._title_key("Apple falls")


class TestSourceStatusReporting:
    def test_prefers_the_detailed_status_when_present(self):
        data = {"source_status": {"reddit": {"status": "error", "count": 0, "detail": "HTTP 403"}}}
        assert _source_status(data)["reddit"]["detail"] == "HTTP 403"

    def test_falls_back_to_counts_from_the_breakdown(self):
        data = {"breakdown": {"reddit": {"mentions": 4}, "news": {"mentions": 0}}}
        status = _source_status(data)
        assert status["reddit"] == {"status": "ok", "count": 4, "detail": None}
        assert status["news"]["status"] == "empty"

    def test_broken_sources_lists_only_failures(self):
        status = {
            "reddit": {"status": "error", "count": 0, "detail": "HTTP 403"},
            "twitter": {"status": "disabled", "count": 0, "detail": "no key"},
            "yahoo_finance": {"status": "ok", "count": 8, "detail": None},
            "marketaux": {"status": "error", "count": 0, "detail": "HTTP 401"},
        }
        # A source we never configured is not "broken" — nothing is wrong with
        # choosing not to run Twitter.
        assert _broken_sources(status) == ["marketaux", "reddit"]


class TestUnscoredArticles:
    def test_yahoo_articles_count_as_mentions_but_not_as_neutral_votes(self):
        from app.services.data.real_time_sentiment_service import RealTimeSentimentService

        service = RealTimeSentimentService.__new__(RealTimeSentimentService)

        articles = [
            {"sentiment_score": None},   # Yahoo: unscored
            {"sentiment_score": None},
            {"sentiment_score": 0.8},    # MarketAux: genuinely bullish
        ]

        result = service._simple_news_analysis(articles)

        assert result["mentions"] == 3
        # Averaging the two None values in as 0.0 would have pulled this to 63.
        assert result["score"] == 90

    def test_all_unscored_is_neutral_without_pretending_to_know(self):
        from app.services.data.real_time_sentiment_service import RealTimeSentimentService

        service = RealTimeSentimentService.__new__(RealTimeSentimentService)
        result = service._simple_news_analysis([{"sentiment_score": None}] * 4)

        assert result["mentions"] == 4
        assert result["score"] == 50


def _make_article(title: str, description: str = "") -> dict:
    return {"title": title, "description": description, "source": "yahoo_finance"}


def _patch_httpx(monkeypatch, handler) -> None:
    """Route every AsyncClient request in the fetcher through `handler`."""
    transport = httpx.MockTransport(handler)
    original = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = transport
        return original(*args, **kwargs)

    monkeypatch.setattr(fetcher.httpx, "AsyncClient", factory)


def _patch_settings(
    monkeypatch, *, marketaux=None, twitter=None, reddit=(None, None), twitter_provider=None
) -> None:
    settings = Settings(
        _env_file=None, MARKETAUX_API_KEY=marketaux, TWITTER_API_KEY=twitter,
        TWITTER_API_PROVIDER=twitter_provider, REDDIT_CLIENT_ID=reddit[0],
        REDDIT_CLIENT_SECRET=reddit[1],
    )
    monkeypatch.setattr(fetcher, "get_settings", lambda: settings)


class TestMarketauxQuotaProtection:
    """MarketAux was the only source with a hard quota and no cache."""

    @pytest.fixture(autouse=True)
    def _reset(self):
        fetcher._marketaux_cache.clear()
        fetcher._marketaux_blocked_until = 0.0
        yield
        fetcher._marketaux_cache.clear()
        fetcher._marketaux_blocked_until = 0.0

    @staticmethod
    def _article():
        return {
            "uuid": "1",
            "title": "Something happened",
            "url": "https://example.com/1",
            "published_at": "2026-09-20T10:00:00.000000Z",
            "source": "example",
            "entities": [{"symbol": "AAPL", "sentiment_score": 0.2}],
        }

    def test_the_ttl_keeps_a_days_traffic_inside_the_quota(self):
        # The arithmetic rather than the number: one ticker costs at most
        # ceil(86400 / TTL) calls a day. At the old thirty minutes that was 48,
        # so two popular names exhausted the 100-a-day free tier on their own —
        # which is exactly what kept happening.
        import math

        free_tier_per_day = 100
        worst_case_per_ticker = math.ceil(86_400 / fetcher.MARKETAUX_CACHE_TTL)

        assert worst_case_per_ticker <= 4, (
            "a single ticker can spend more than 4 requests a day; "
            "that is under 25 distinct tickers before the quota is gone"
        )
        assert free_tier_per_day // worst_case_per_ticker >= 25

    def test_the_breaker_expires_at_the_reset_not_after_a_fixed_delay(self):
        # A fixed cooldown is wrong in both directions: too short and it
        # resumes hammering a spent quota, too long and it sits out a fresh day.
        after = datetime(2026, 9, 20, 0, 1, tzinfo=timezone.utc)
        before = datetime(2026, 9, 20, 23, 59, tzinfo=timezone.utc)
        assert fetcher._seconds_until_utc_midnight(after) > 23 * 3600
        assert fetcher._seconds_until_utc_midnight(before) < 120
        # Never zero, which would make the breaker a no-op.
        assert fetcher._seconds_until_utc_midnight(
            datetime(2026, 9, 20, 0, 0, tzinfo=timezone.utc)
        ) > 0

    @pytest.mark.asyncio
    async def test_a_repeat_request_is_served_from_cache(self, monkeypatch):
        _patch_settings(monkeypatch, marketaux="key")
        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(str(request.url))
            return httpx.Response(200, json={"data": [self._article()]})

        _patch_httpx(monkeypatch, handler)

        first = await fetcher._fetch_marketaux("AAPL", skip_full_text=True)
        second = await fetcher._fetch_marketaux("AAPL", skip_full_text=True)

        assert first.status == "ok" and second.status == "ok"
        assert len(calls) == 1, "the second request should not reach MarketAux"

    @pytest.mark.asyncio
    async def test_a_402_stops_every_ticker_not_just_the_one_that_hit_it(self, monkeypatch):
        _patch_settings(monkeypatch, marketaux="key")
        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(str(request.url))
            return httpx.Response(402, json={"error": {"message": "limit"}})

        _patch_httpx(monkeypatch, handler)

        first = await fetcher._fetch_marketaux("AAPL")
        assert first.status == "error" and "quota" in first.detail.lower()

        # The quota is per account, so a different ticker must back off too.
        second = await fetcher._fetch_marketaux("NVDA")
        assert second.status == "error"
        assert len(calls) == 1, "nothing should reach MarketAux once the quota is spent"

    @pytest.mark.asyncio
    async def test_a_failure_is_not_cached(self, monkeypatch):
        # Caching an empty result would turn one bad minute into half an hour
        # of nothing.
        _patch_settings(monkeypatch, marketaux="key")
        _patch_httpx(monkeypatch, lambda r: httpx.Response(500, json={}))
        await fetcher._fetch_marketaux("AAPL", skip_full_text=True)
        assert fetcher._marketaux_cache.get("AAPL:10:1") is None

    @pytest.mark.asyncio
    async def test_different_limits_do_not_share_a_cache_entry(self, monkeypatch):
        _patch_settings(monkeypatch, marketaux="key")
        seen = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request.url.params.get("limit"))
            return httpx.Response(200, json={"data": []})

        _patch_httpx(monkeypatch, handler)
        await fetcher._fetch_marketaux("AAPL", limit=3, skip_full_text=True)
        await fetcher._fetch_marketaux("AAPL", limit=10, skip_full_text=True)
        assert seen == ["3", "10"], "a request for ten must not be served from three"


class TestDiscussionsLinkBack:
    """The Reddit threads behind the buzz count, sent back to Reddit."""

    @staticmethod
    def _service():
        from app.services.data.real_time_sentiment_service import RealTimeSentimentService
        return RealTimeSentimentService

    def _post(self, **over):
        post = {
            "source": "reddit",
            "subreddit": "stocks",
            "title": "Why did GNRC move today?",
            "text": "a long body that is scored and then discarded",
            "url": "https://reddit.com/r/stocks/comments/abc/why/",
            "author": "someone",
            "score": 42,
        }
        post.update(over)
        return post

    def test_title_and_permalink_are_carried(self):
        out = self._service()._discussions([self._post()])
        assert out[0]["title"] == "Why did GNRC move today?"
        assert out[0]["url"].startswith("https://reddit.com/r/stocks/comments/")
        assert out[0]["subreddit"] == "r/stocks"

    def test_the_body_and_author_are_never_carried(self):
        # Reddit requires deleted content to be purged from anything we hold.
        # Holding none of it is the surest way to comply.
        out = self._service()._discussions([self._post()])
        blob = str(out)
        assert "discarded" not in blob
        assert "someone" not in blob
        assert set(out[0]) == {"title", "url", "subreddit"}

    def test_a_post_without_a_link_is_dropped(self):
        # A discussion we cannot link back to gives the reader nothing and
        # gives Reddit nothing, which is the whole point of showing these.
        assert self._service()._discussions([self._post(url="")]) == []

    def test_an_untitled_post_is_dropped(self):
        assert self._service()._discussions([self._post(title="  ")]) == []

    def test_a_missing_subreddit_is_empty_not_a_stray_prefix(self):
        out = self._service()._discussions([self._post(subreddit="")])
        assert out[0]["subreddit"] == ""

    def test_the_limit_is_honoured(self):
        posts = [self._post(url=f"https://reddit.com/x/{i}") for i in range(12)]
        assert len(self._service()._discussions(posts)) == 5

    def test_no_posts_is_an_empty_list_not_an_error(self):
        assert self._service()._discussions([]) == []


class TestTheSentimentFeedIsFilteredProperly:
    """
    The rule that decides which Yahoo articles get scored.

    The version this replaces lowercased both sides and asked for a substring,
    which is wrong in three directions at once, and only tightened once three
    or more articles matched — so the feeds that needed filtering most, where
    almost nothing was on topic, were the ones it let through whole.
    """

    def test_a_ticker_that_is_also_a_word_does_not_match_the_word(self):
        # Allstate's live row carried this. Lowercased substring matching sees
        # "all" inside "All-Christian" and calls it coverage of ALL.
        articles = [
            _make_article("The West Bank's Last All-Christian Town Fears for Its Future"),
            _make_article("Allstate raises its dividend"),
        ]

        kept = _filter_relevant(articles, "ALL", "Allstate Corporation")

        assert [a["title"] for a in kept] == ["Allstate raises its dividend"]

    def test_a_two_letter_ticker_does_not_match_everything(self):
        # IT is Gartner. As a lowercased substring it appears in "its",
        # "with", "limit" — practically every headline ever written.
        articles = [
            _make_article("With its margins under pressure, retail limits hiring"),
            _make_article("Gartner lifts full-year guidance"),
        ]

        kept = _filter_relevant(articles, "IT", "Gartner Inc.")

        assert [a["title"] for a in kept] == ["Gartner lifts full-year guidance"]

    def test_a_generic_first_word_is_not_enough(self):
        # The old rule took the first word of the company name and accepted
        # any article containing it, so every story saying "universal" or
        # "american" scored as UHS or AIG.
        articles = [
            _make_article("Universal Music signs a streaming deal"),
            _make_article("Universal Health Services beats on revenue"),
        ]

        kept = _filter_relevant(articles, "UHS", "Universal Health Services Inc.")

        assert [a["title"] for a in kept] == [
            "Universal Health Services beats on revenue"
        ]

    def test_two_relevant_articles_beat_nine_mixed_ones(self):
        # The measured AAPL feed: nine titled stories, two naming Apple. Under
        # the old threshold of three, two matches meant all nine were scored —
        # seven of them about other companies.
        articles = [
            _make_article("Why Is Apple Inc. (AAPL) Attracting Billionaire Investors"),
            _make_article("Apple suppliers lift guidance"),
        ] + [
            _make_article(f"Why Did Bitcoin Fall Harder Than Ethereum, part {i}")
            for i in range(7)
        ]

        kept = _filter_relevant(articles, "AAPL", "Apple Inc.")

        assert len(kept) == 2
        assert all("Apple" in a["title"] for a in kept)

    def test_one_relevant_article_is_enough_to_drop_the_rest(self):
        articles = [
            _make_article("Copart posts quarterly results"),
            _make_article("Tesla's driver assistance draws scrutiny"),
            _make_article("An ETF's price-to-earnings ratio, explained"),
        ]

        kept = _filter_relevant(articles, "CPRT", "Copart Inc.")

        assert [a["title"] for a in kept] == ["Copart posts quarterly results"]

    def test_the_summary_counts_not_just_the_headline(self):
        # This path scores the text it keeps, so a company named in the
        # summary is being written about. The attention sweep is stricter
        # because it picks a headline to display.
        articles = [
            _make_article(
                "Three retailers to watch this quarter",
                description="Lululemon Athletica led the group on margins.",
            ),
            _make_article("Unrelated market wrap", description="Rates fell."),
        ]

        kept = _filter_relevant(articles, "LULU", "Lululemon Athletica Inc.")

        assert [a["title"] for a in kept] == ["Three retailers to watch this quarter"]

    def test_the_fallback_is_logged_rather_than_passing_silently(self, caplog):
        articles = [_make_article("Sector rallies"), _make_article("Rates fall")]

        with caplog.at_level("INFO"):
            kept = _filter_relevant(articles, "AAPL", "Apple Inc.")

        assert kept == articles
        assert any("no article names AAPL" in r.getMessage() for r in caplog.records)

    def test_an_empty_feed_stays_empty(self):
        assert _filter_relevant([], "AAPL", "Apple Inc.") == []


class TestBothPathsShareOneRule:
    """
    The attention sweep and the sentiment fetcher had separate matchers, which
    is how one of them came to be three kinds of wrong. There is one now, and
    this is what stops a second from growing back.
    """

    def test_the_sweep_and_the_fetcher_import_the_same_function(self):
        from app.core.company_names import names_company as canonical
        from app.services.ingestion.sentiment import sentiment_data_fetcher
        from app.services.scan import attention_service

        assert sentiment_data_fetcher.names_company is canonical
        assert attention_service.names_company is canonical

    def test_neither_module_defines_a_matcher_of_its_own(self):
        import inspect

        from app.services.ingestion.sentiment import sentiment_data_fetcher
        from app.services.scan import attention_service

        for module in (sentiment_data_fetcher, attention_service):
            source = inspect.getsource(module)
            assert "def names_company" not in source, module.__name__
            assert "def _name_patterns" not in source, module.__name__


def _marketaux_payload(*titles: str) -> dict:
    return {
        "data": [
            {
                "title": t,
                "description": "",
                "url": f"https://example.com/{i}",
                "published_at": f"2026-12-0{i + 1}T00:00:00Z",
                "source": "example.com",
                "entities": [{"symbol": "UHS", "sentiment_score": 0.9, "match_score": 80}],
            }
            for i, t in enumerate(titles)
        ]
    }


class TestMarketauxIsFilteredToo:
    """
    MarketAux was the half of the news pool that nothing checked.

    It matters more than the article count suggests. Yahoo articles arrive
    with ``sentiment_score`` None, so in the no-ML fallback the news score is
    an average over MarketAux's scores alone — the unfiltered half was the
    only half that moved the number.
    """

    @pytest.mark.asyncio
    async def test_an_article_about_another_company_is_dropped(self, monkeypatch):
        _patch_settings(monkeypatch, marketaux="key")
        _patch_httpx(monkeypatch, lambda request: httpx.Response(
            200, json=_marketaux_payload(
                "Talkspace launches an AI mental health tool",
                "Universal Health Services beats on revenue",
            ),
        ))

        outcome = await fetcher._fetch_marketaux(
            "UHS", company_name="Universal Health Services Inc."
        )

        assert [a["title"] for a in outcome.items] == [
            "Universal Health Services beats on revenue"
        ]

    @pytest.mark.asyncio
    async def test_the_quota_cache_is_not_company_specific(self, monkeypatch):
        # The cache protects a 100-request daily quota, so it stores the raw
        # feed and relevance is applied after. One fetch, two readings.
        _patch_settings(monkeypatch, marketaux="key")
        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            if "marketaux" in request.url.host:
                calls.append(request.url)
            return httpx.Response(200, json=_marketaux_payload(
                "Talkspace launches an AI mental health tool",
                "Universal Health Services beats on revenue",
            ))

        _patch_httpx(monkeypatch, handler)

        first = await fetcher._fetch_marketaux("UHS", company_name="Universal Health Services")
        second = await fetcher._fetch_marketaux("UHS", company_name=None)

        assert len(calls) == 1, "the second call should have been served from cache"
        assert len(first.items) == 1
        # With no name to match on, nothing names the company and the feed is
        # kept whole rather than thrown away.
        assert len(second.items) == 2

    @pytest.mark.asyncio
    async def test_a_feed_that_names_nothing_is_still_kept(self, monkeypatch):
        _patch_settings(monkeypatch, marketaux="key")
        _patch_httpx(monkeypatch, lambda request: httpx.Response(
            200, json=_marketaux_payload("Sector rallies", "Rates fall"),
        ))

        outcome = await fetcher._fetch_marketaux("UHS", company_name="Universal Health Services")

        assert outcome.status == "ok"
        assert len(outcome.items) == 2


class TestRedditPostsThatOnlyMatchedTheSearch:
    """
    Reddit is searched with ``q=<ticker>`` against the investing subreddits.
    For a ticker that is also a word the result is the subreddit's general
    chatter, which was being counted as mentions and scored as discussion of
    the company.

    Unlike the news feeds this one does not fall back to keeping everything,
    because the noise here is the query rather than drift at the tail of a
    feed someone else scoped. A post containing the word "all" is not weak
    evidence about Allstate.
    """

    def _outcome(self, *titles: str) -> SourceOutcome:
        return SourceOutcome(
            [{"title": t, "text": "", "source": "reddit"} for t in titles], "ok"
        )

    def test_the_word_is_not_the_company(self):
        kept = fetcher._only_about_the_company(
            self._outcome(
                "Does anyone else hold all of their cash in T-bills?",
                "ALL earnings next week, thoughts?",
            ),
            "ALL", "Allstate Corporation",
        )

        assert [p["title"] for p in kept.items] == ["ALL earnings next week, thoughts?"]

    def test_nothing_relevant_reports_empty_rather_than_keeping_the_noise(self):
        kept = fetcher._only_about_the_company(
            self._outcome(
                "What are you all buying this week?",
                "Is it worth holding through earnings?",
            ),
            "ALL", "Allstate Corporation",
        )

        assert kept.items == []
        assert kept.status == "empty"
        assert "none mention the company" in kept.detail

    def test_the_body_counts_not_just_the_title(self):
        outcome = SourceOutcome(
            [{"title": "Thoughts on this insurer?", "text": "Allstate looks cheap to me"}],
            "ok",
        )

        assert fetcher._only_about_the_company(outcome, "ALL", "Allstate").count == 1

    def test_a_failed_fetch_is_passed_through_untouched(self):
        # A rate limit must not be reported as "nothing mentions the company".
        failed = SourceOutcome([], "error", "HTTP 429")
        assert fetcher._only_about_the_company(failed, "ALL", "Allstate") is failed


class TestEverySourceDeepDiveReadsIsFiltered:
    """
    The point of all of it. DeepDive is the only live caller that supplies a
    company name, and it reaches the fetchers through
    fetch_all_sentiment_sources — so this is where an unfiltered source would
    show up.
    """

    @pytest.mark.asyncio
    async def test_the_company_name_reaches_every_source_that_needs_it(self, monkeypatch):
        got: dict[str, object] = {}

        async def fake_reddit(ticker, limit=25, company_name=None):
            got["reddit"] = company_name
            return SourceOutcome([], "empty")

        async def fake_yahoo(ticker, company_name=None, limit=15):
            got["yahoo"] = company_name
            return SourceOutcome([], "empty")

        async def fake_marketaux(ticker, limit=10, url_filter_func=None,
                                 skip_full_text=False, company_name=None):
            got["marketaux"] = company_name
            return SourceOutcome([], "empty")

        async def fake_twitter(ticker, limit=20):
            got["twitter"] = "searched by cashtag"
            return SourceOutcome([], "empty")

        monkeypatch.setattr(fetcher, "_fetch_reddit", fake_reddit)
        monkeypatch.setattr(fetcher, "_fetch_yahoo_news", fake_yahoo)
        monkeypatch.setattr(fetcher, "_fetch_marketaux", fake_marketaux)
        monkeypatch.setattr(fetcher, "_fetch_twitter", fake_twitter)

        await fetcher.fetch_all_sentiment_sources("UHS", company_name="Universal Health Services")

        assert got["reddit"] == "Universal Health Services"
        assert got["yahoo"] == "Universal Health Services"
        assert got["marketaux"] == "Universal Health Services"
        assert got["twitter"] == "searched by cashtag"


class TestWhatMarketauxItselfSaysTheArticleIsAbout:
    """
    MarketAux reports, per mention, whether it found an entity in the title
    or in the body. A company named in the title is what the article is
    about — categorical, so no threshold and no scale are needed.

    The match_score ratio that used to sit beside this is gone. It compared
    our symbol against the leading *other* company in the article, which was
    correct in principle and never fired: `filter_entities=true` means the
    response almost never carries another company. Production counted it at
    zero on every fetch. The numbers below are MarketAux's own documented
    examples, kept to show scores are present and still decide nothing.
    """

    def _article(self, *entities: dict) -> dict:
        return {"title": "", "description": "", "entities": list(entities)}

    def _entity(self, symbol, score, in_title=False):
        entity = {"symbol": symbol, "match_score": score}
        if in_title:
            entity["highlights"] = [{"highlighted_in": "title", "highlight": "..."}]
        return entity

    def test_an_entity_found_in_the_title_is_what_the_article_is_about(self):
        # 34.292408 with highlighted_in "title" is MarketAux's own AMZN example.
        article = self._article(self._entity("AMZN", 34.292408, in_title=True))
        article["named_in_title"] = fetcher._named_in_title(article, "AMZN")

        assert fetcher._marketaux_vouches_for_it(article) is True

    def test_a_body_mention_is_not_enough(self):
        article = self._article(self._entity("AMZN", 34.292408))
        article["entities"][0]["highlights"] = [
            {"highlighted_in": "main_text", "highlight": "..."}
        ]
        article["named_in_title"] = fetcher._named_in_title(article, "AMZN")

        assert fetcher._marketaux_vouches_for_it(article) is False

    def test_a_high_score_alone_does_not_vouch(self):
        # The trap the ratio was removed over. filter_entities=true means our
        # symbol is usually the only entity listed, so any comparison against
        # "the highest score present" compares it to itself and vouches for
        # everything — disabling the name filter instead of adding to it.
        # A score, however large, now decides nothing on its own.
        article = self._article(self._entity("UHS", 82.04055))
        article["named_in_title"] = fetcher._named_in_title(article, "UHS")

        assert fetcher._marketaux_vouches_for_it(article) is False

    def test_another_companys_title_mention_is_not_ours(self):
        # The flag has to be read off our own entity, not any entity.
        article = self._article(
            self._entity("ETHUSD", 65.22654, in_title=True),
            self._entity("TSLA", 12.133104),
        )
        article["named_in_title"] = fetcher._named_in_title(article, "TSLA")

        assert fetcher._marketaux_vouches_for_it(article) is False

    def test_our_symbol_is_found_wherever_it_is_listed(self):
        # The sentiment lookup beside this one breaks out of its loop on
        # finding our symbol; this must not depend on position.
        article = self._article(
            self._entity("ETHUSD", 65.22654),
            self._entity("TSLA", 12.133104, in_title=True),
        )

        assert fetcher._named_in_title(article, "TSLA") is True

    def test_junk_entities_do_not_vouch_or_crash(self):
        for entities in (
            [{"symbol": "UHS"}],
            [{"symbol": "UHS", "highlights": None}],
            [{"symbol": "UHS", "highlights": ["not a dict"]}],
            ["this is not an entity at all"],
            [],
        ):
            article = {"title": "", "description": "", "entities": entities}
            article["named_in_title"] = fetcher._named_in_title(article, "UHS")
            assert fetcher._marketaux_vouches_for_it(article) is False, entities

    def test_an_article_cached_before_this_existed_still_works(self):
        # Entries persisted by an older build carry no flag — including the
        # ones on the volume right now, written with the old entity_match
        # shape. They read False and the name rule carries the filter alone.
        assert fetcher._marketaux_vouches_for_it({"title": "x", "description": ""}) is False
        assert fetcher._marketaux_vouches_for_it(
            {"title": "x", "entity_match": {"score": 80.0, "in_title": True}}
        ) is False


class TestTheProviderRescuesWhatTheNameRuleMisses:
    @pytest.mark.asyncio
    async def test_a_title_that_names_no_company_is_kept_on_the_providers_word(
        self, monkeypatch
    ):
        _patch_settings(monkeypatch, marketaux="key")
        _patch_httpx(monkeypatch, lambda request: httpx.Response(200, json={"data": [
            {
                "title": "iPhone maker cuts component orders",
                "description": "", "url": "https://example.com/a",
                "published_at": "2026-12-08T00:00:00Z", "source": "example.com",
                "entities": [{
                    "symbol": "AAPL", "sentiment_score": -0.3, "match_score": 41.5,
                    "highlights": [{"highlighted_in": "title", "highlight": "iPhone maker"}],
                }],
            },
            {
                "title": "Samsung lifts memory guidance",
                "description": "", "url": "https://example.com/b",
                "published_at": "2026-12-07T00:00:00Z", "source": "example.com",
                "entities": [
                    {"symbol": "SSNLF", "sentiment_score": 0.5, "match_score": 60.0},
                    {"symbol": "AAPL", "sentiment_score": 0.1, "match_score": 4.0},
                ],
            },
        ]}))

        outcome = await fetcher._fetch_marketaux("AAPL", company_name="Apple Inc.")

        # The first names no company our rule knows, but MarketAux found AAPL
        # in the title. The second is Samsung's story, which AAPL is a
        # footnote to, and it goes.
        assert [a["title"] for a in outcome.items] == [
            "iPhone maker cuts component orders"
        ]

    @pytest.mark.asyncio
    async def test_the_provider_cannot_overrule_a_name_match(self, monkeypatch):
        # The market-research filler that lists ten companies does name ours,
        # and the name rule keeps it. The provider signal is additive, so a
        # low match_score must not take it away.
        _patch_settings(monkeypatch, marketaux="key")
        _patch_httpx(monkeypatch, lambda request: httpx.Response(200, json={"data": [{
            "title": "Elevator Market Forecast, Profiling Otis, Schindler & 7 Others",
            "description": "", "url": "https://example.com/a",
            "published_at": "2026-12-08T00:00:00Z", "source": "example.com",
            "entities": [
                {"symbol": "OTIS", "sentiment_score": 0.0, "match_score": 3.0},
                {"symbol": "SIEGY", "sentiment_score": 0.0, "match_score": 70.0},
            ],
        }]}))

        outcome = await fetcher._fetch_marketaux("OTIS", company_name="Otis Worldwide")

        assert outcome.count == 1


class TestTheProviderSignalIsObservable:
    """
    Whether the title signal fires in production cannot be checked from here,
    so the one place that applies it says what it did. A line reading
    "0 vouched for" across every ticker is how we would learn that
    `filter_entities=true` suppresses `highlights`.
    """

    def test_the_log_says_how_many_the_provider_vouched_for(self, caplog):
        articles = [
            {
                "title": "iPhone maker cuts orders", "description": "",
                "named_in_title": True,
            },
            {
                "title": "Apple lifts guidance", "description": "",
                "named_in_title": False,
            },
            {
                "title": "Samsung lifts memory guidance", "description": "",
                "named_in_title": False,
            },
        ]

        with caplog.at_level("INFO"):
            kept = fetcher._marketaux_relevant(articles, "AAPL", "Apple Inc.")

        assert len(kept) == 2
        line = next(
            r.getMessage() for r in caplog.records if "MarketAux relevance" in r.getMessage()
        )
        assert "kept 2 of 3" in line
        assert "1 vouched for by a title mention" in line

    def test_a_feed_the_provider_never_vouches_for_is_visible_as_zero(self, caplog):
        # What a suppressed `highlights` field would look like in the log.
        articles = [
            {"title": "Apple lifts guidance", "description": "", "named_in_title": False},
        ]

        with caplog.at_level("INFO"):
            fetcher._marketaux_relevant(articles, "AAPL", "Apple Inc.")

        line = next(
            r.getMessage() for r in caplog.records if "MarketAux relevance" in r.getMessage()
        )
        assert "0 vouched for" in line
