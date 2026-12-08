"""
API tests for the signal endpoints.

Market data is stubbed throughout: these tests assert the HTTP contract and
never touch Yahoo, so they run offline and deterministically in CI.
"""

from __future__ import annotations

import numpy as np
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services.data import market_data_service as mds_module
from app.services.signals import live_signal_service as live_module


def _fake_quote(ticker: str = "AAPL", price: float = 150.0) -> dict:
    """A complete, realistic quote built from a synthetic uptrend."""
    rng = np.random.default_rng(1)
    closes = np.cumsum(rng.normal(0.5, 0.6, 250)) + 100.0
    closes = closes / closes[-1] * price  # scale so the last close is `price`

    from app.engines.quant import quant_engine

    return {
        "ticker": ticker,
        "available": True,
        "price": float(closes[-1]),
        "previous_close": float(closes[-2]),
        "company": {"name": f"{ticker} Corp", "sector": "Technology"},
        "indicators": quant_engine.calculate_indicators(closes, closes + 1, closes - 1),
        "price_history": [round(float(c), 2) for c in closes[-30:]],
        "timestamp": "2026-01-01T00:00:00+00:00",
    }


def _unavailable_quote(ticker: str) -> dict:
    return {
        "ticker": ticker,
        "available": False,
        "reason": f"No market data available for {ticker}. Check the symbol is correct.",
        "price": None,
        "company": {"name": ticker},
        "indicators": {},
        "timestamp": "2026-01-01T00:00:00+00:00",
    }


@pytest.fixture
def client(monkeypatch) -> TestClient:
    """TestClient with market data stubbed; KNOWN symbols resolve, others don't."""

    def fake_get_quote(ticker: str) -> dict:
        if ticker.upper().startswith("BAD") or ticker.upper() == "NOSUCH":
            return _unavailable_quote(ticker.upper())
        return _fake_quote(ticker.upper())

    monkeypatch.setattr(mds_module.market_data_service, "get_quote", fake_get_quote)
    # The signal service holds its own reference to the singleton.
    monkeypatch.setattr(live_module.market_data_service, "get_quote", fake_get_quote)
    return TestClient(app)


class TestHealth:
    def test_health_reports_subsystems(self, client):
        response = client.get("/health")
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "healthy"
        assert "market_data" in body["subsystems"]

    def test_health_reports_each_sentiment_provider(self, client):
        """
        A single combined flag cannot answer "which credential is missing",
        which is the only question worth asking after a deploy.
        """
        sentiment = client.get("/health").json()["subsystems"]["sentiment"]

        for provider in ("groq", "marketaux", "reddit", "twitter", "yahoo_finance"):
            assert provider in sentiment
            assert set(sentiment[provider]) >= {"configured", "working", "last_result"}

    def test_health_separates_being_configured_from_working(self, client):
        """
        The bug this replaced: `working` was inferred from whether a key was
        set, and got both directions wrong at once — Twitter reported healthy
        while every request 401'd, Reddit reported broken while it served posts
        over a keyless path.
        """
        from app.core.source_health import source_health

        source_health.record("twitter", "error", "HTTP 401 — key rejected")
        source_health.record("reddit", "ok")
        try:
            sentiment = client.get("/health").json()["subsystems"]["sentiment"]

            assert sentiment["twitter"]["working"] is False
            assert sentiment["reddit"]["working"] is True
            # And the two facts stay distinguishable.
            assert "configured" in sentiment["twitter"]
        finally:
            source_health.reset()

    def test_an_unobserved_provider_is_unknown_not_guessed(self, client):
        from app.core.source_health import source_health

        source_health.reset()
        sentiment = client.get("/health").json()["subsystems"]["sentiment"]

        assert sentiment["marketaux"]["working"] is None
        assert sentiment["marketaux"]["last_result"] is None

    def test_health_never_leaks_a_credential(self, client):
        """Booleans and a model name only — never the key itself."""
        raw = client.get("/health").text
        for marker in ("gsk_", "sk-", "Bearer "):
            assert marker not in raw

    def test_root_points_at_docs(self, client):
        assert client.get("/").json()["docs"] == "/docs"

    def test_process_time_header_is_set(self, client):
        assert "X-Process-Time" in client.get("/health").headers


class TestPriceHistory:
    """
    Dated closes live at their own endpoint rather than in the signal payload.
    A year of points is ~5KB: nothing for one stock, 300KB for a sixty-ticker
    dashboard batch.
    """

    @pytest.fixture(autouse=True)
    def _stub_history(self, monkeypatch):
        import pandas as pd

        from app.api.routes import market as market_routes

        index = pd.date_range("2025-09-12", periods=251, freq="B")
        frame = pd.DataFrame({"Close": np.linspace(100.0, 200.0, len(index))}, index=index)

        def fake(ticker, *args, **kwargs):
            return None if ticker.upper() == "NOSUCH" else frame

        monkeypatch.setattr(
            market_routes.market_data_service, "get_historical_data", fake
        )

    def test_returns_dated_closes(self, client):
        body = client.get("/api/v1/market/history/AAPL").json()

        assert body["available"] is True
        assert body["points"]
        point = body["points"][0]
        assert set(point) == {"d", "c"}
        assert len(point["d"]) == 10  # YYYY-MM-DD

    @pytest.mark.parametrize("range_,expected", [("1m", 21), ("3m", 63), ("6m", 126)])
    def test_ranges_slice_one_cached_year(self, client, range_, expected):
        # Switching range must not cost an upstream request.
        body = client.get(f"/api/v1/market/history/AAPL?range={range_}").json()
        assert len(body["points"]) == expected

    def test_a_full_year_is_the_default(self, client):
        assert len(client.get("/api/v1/market/history/AAPL").json()["points"]) == 251

    def test_an_unsupported_range_is_rejected(self, client):
        assert client.get("/api/v1/market/history/AAPL?range=10y").status_code == 422

    def test_an_unknown_symbol_reports_unavailable_rather_than_failing(self, client):
        body = client.get("/api/v1/market/history/NOSUCH").json()
        assert body["available"] is False
        assert "NOSUCH" in body["reason"]

    def test_points_are_chronological(self, client):
        points = client.get("/api/v1/market/history/AAPL?range=3m").json()["points"]
        assert [p["d"] for p in points] == sorted(p["d"] for p in points)


class TestAnalyze:
    def test_returns_a_complete_signal(self, client):
        response = client.post("/api/v1/signals/analyze", json={"ticker": "AAPL"})
        assert response.status_code == 200

        signal = response.json()["signal"]
        for field in (
            "ticker", "company_name", "price", "signal", "hybrid_score",
            "technical_rating", "recommendation", "technical_analysis",
            "sentiment_analysis", "metadata",
        ):
            assert field in signal, f"missing {field}"

    def test_lowercase_ticker_is_normalised(self, client):
        response = client.post("/api/v1/signals/analyze", json={"ticker": "aapl"})
        assert response.json()["signal"]["ticker"] == "AAPL"

    def test_unknown_symbol_is_404_not_500(self, client):
        response = client.post("/api/v1/signals/analyze", json={"ticker": "NOSUCH"})
        assert response.status_code == 404
        assert "NOSUCH" in response.json()["detail"]

    @pytest.mark.parametrize("bad", ["", "   ", "TOOLONGTICKER", "AA PL", "<script>", "1"])
    def test_malformed_tickers_are_rejected(self, client, bad):
        response = client.post("/api/v1/signals/analyze", json={"ticker": bad})
        assert response.status_code == 422

    def test_missing_body_is_rejected(self, client):
        assert client.post("/api/v1/signals/analyze", json={}).status_code == 422

    def test_recommendation_is_human_readable(self, client):
        recommendation = client.post(
            "/api/v1/signals/analyze", json={"ticker": "AAPL"}
        ).json()["signal"]["recommendation"]

        assert recommendation["label"][0].isupper()
        assert "_" not in recommendation["label"]
        assert len(recommendation["summary"]) > 30
        assert isinstance(recommendation["reasons"], list) and recommendation["reasons"]
        assert 0 <= recommendation["confidence"] <= 95


class TestAnalyzeDepth:
    """
    The depth parameter on `/analyze`.

    It exists because the stock page called this on every mount and the only
    option was the full pipeline, which spends a MarketAux request from a free
    tier of 100 a day — on every visitor to every stock page, most of whom
    never scroll as far as the news.
    """

    def test_the_default_is_still_the_full_pipeline(self, client):
        # The parameter is additive. Anything already calling this endpoint
        # keeps the behaviour it was written against.
        plain = client.post("/api/v1/signals/analyze", json={"ticker": "AAPL"})
        explicit = client.post(
            "/api/v1/signals/analyze?depth=full", json={"ticker": "AAPL"}
        )
        assert plain.status_code == explicit.status_code == 200
        assert (
            plain.json()["signal"]["sentiment_analysis"]["reason"]
            == explicit.json()["signal"]["sentiment_analysis"]["reason"]
        )

    def test_fast_skips_sentiment_entirely(self, client):
        response = client.post(
            "/api/v1/signals/analyze?depth=fast", json={"ticker": "AAPL"}
        )
        assert response.status_code == 200

        sentiment = response.json()["signal"]["sentiment_analysis"]
        assert sentiment["available"] is False
        # The reason the page keys off to show the "Add news & social
        # sentiment" control rather than an error.
        assert "detailed single-stock analysis" in sentiment["reason"]

    def test_fast_still_returns_prices_and_technicals(self, client):
        # The point of the change is that the page loses nothing it renders
        # above the fold.
        signal = client.post(
            "/api/v1/signals/analyze?depth=fast", json={"ticker": "AAPL"}
        ).json()["signal"]

        assert signal["price"] > 0
        assert signal["technical_analysis"]["notes"]

    def test_an_unknown_depth_is_rejected(self, client):
        response = client.post(
            "/api/v1/signals/analyze?depth=deep", json={"ticker": "AAPL"}
        )
        assert response.status_code == 422


class TestBatch:
    def test_analyzes_several_tickers(self, client):
        response = client.post(
            "/api/v1/signals/batch", json={"tickers": ["AAPL", "MSFT", "NVDA"]}
        )
        assert response.status_code == 200
        body = response.json()
        assert body["total_processed"] == 3
        assert len(body["signals"]) == 3
        assert body["failed"] == []

    def test_unresolvable_tickers_are_reported_not_dropped(self, client):
        """
        A ticker that cannot be priced must come back with a reason. The old
        implementation silently substituted randomly generated mock data.
        """
        response = client.post("/api/v1/signals/batch", json={"tickers": ["AAPL", "BADONE"]})
        body = response.json()

        assert len(body["signals"]) == 1
        assert len(body["failed"]) == 1
        assert body["failed"][0]["ticker"] == "BADONE"
        assert body["failed"][0]["reason"]

    def test_duplicates_are_collapsed(self, client):
        response = client.post(
            "/api/v1/signals/batch", json={"tickers": ["AAPL", "aapl", "AAPL"]}
        )
        assert response.json()["total_processed"] == 1

    def test_empty_list_is_rejected(self, client):
        assert client.post("/api/v1/signals/batch", json={"tickers": []}).status_code == 422

    def test_oversized_batch_is_rejected(self, client):
        """A batch fans out to one upstream call per ticker, so it is capped."""
        from app.schemas.api import MAX_BATCH_SIZE

        tickers = [f"TCK{i}" for i in range(MAX_BATCH_SIZE + 1)]
        assert client.post("/api/v1/signals/batch", json={"tickers": tickers}).status_code == 422

    def test_batch_at_the_cap_is_accepted(self, client):
        from app.schemas.api import MAX_BATCH_SIZE

        tickers = [f"TCK{i}" for i in range(MAX_BATCH_SIZE)]
        assert client.post("/api/v1/signals/batch", json={"tickers": tickers}).status_code == 200

    def test_fast_depth_marks_sentiment_unavailable(self, client):
        signal = client.post(
            "/api/v1/signals/batch?depth=fast", json={"tickers": ["AAPL"]}
        ).json()["signals"][0]

        sentiment = signal["sentiment_analysis"]
        assert sentiment["available"] is False
        assert sentiment["rating"] is None  # never a fabricated 50
        assert sentiment["reason"]

    def test_invalid_depth_is_rejected(self, client):
        response = client.post(
            "/api/v1/signals/batch?depth=nonsense", json={"tickers": ["AAPL"]}
        )
        assert response.status_code == 422


class TestNoFabricatedData:
    """The product must never present invented numbers as analysis."""

    def test_response_is_stable_across_identical_requests(self, client):
        first = client.post("/api/v1/signals/batch", json={"tickers": ["AAPL"]}).json()
        second = client.post("/api/v1/signals/batch", json={"tickers": ["AAPL"]}).json()

        a, b = first["signals"][0], second["signals"][0]
        assert a["hybrid_score"] == b["hybrid_score"]
        assert a["recommendation"]["confidence"] == b["recommendation"]["confidence"]
        assert a["technical_rating"] == b["technical_rating"]

    def test_data_sources_are_declared_honestly(self, client):
        signal = client.post("/api/v1/signals/batch", json={"tickers": ["AAPL"]}).json()["signals"][0]
        sources = signal["metadata"]["data_sources"]

        assert "yahoo_finance" in sources
        assert "mock_data" not in sources
        # Fast depth does not query social sources, so it must not claim them.
        assert "reddit" not in sources

    def test_data_quality_is_exposed(self, client):
        metadata = client.post(
            "/api/v1/signals/batch", json={"tickers": ["AAPL"]}
        ).json()["signals"][0]["metadata"]
        assert metadata["data_quality"]["bars"] > 0


class TestSearch:
    def test_empty_query_returns_suggestions(self, client):
        results = client.get("/api/v1/signals/search").json()["results"]
        assert len(results) > 0
        assert all("ticker" in r and "name" in r for r in results)

    def test_respects_the_limit(self, client):
        results = client.get("/api/v1/signals/search?q=&limit=3").json()["results"]
        assert len(results) <= 3

    def test_rejects_an_out_of_range_limit(self, client):
        assert client.get("/api/v1/signals/search?q=a&limit=500").status_code == 422
