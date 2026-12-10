"""
What the coverage says, not just how much of it there is.

These exist because the attention multiple is structurally blind to the
stories that matter most. Velocity is ten articles over the span they cover,
so it saturates at 240/day; NVDA's own baseline *is* 240, which makes its
maximum possible multiple 1.00x. On 2026-11-12, the day its CEO resigned, it
read 216 — an ordinary Thursday — and on the 13th it read 169, which the
snapshot published as `vx 0.7`, below normal. Thirteen other names, GOOG,
MSFT, META and AMZN among them, cannot reach 3.0x either.

A headline is not a better counter. It is the part of the answer the counter
was never going to give.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from app.services.scan import headline_store
from app.services.scan import attention_service as service_mod
from app.services.scan.attention_service import (
    _article_entries,
    measure_one,
    names_company,
)


def _epoch_article(hours_ago: float, title: str, publisher: str = "Reuters") -> dict:
    when = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
    return {
        "providerPublishTime": str(int(when.timestamp())),
        "title": title,
        "publisher": publisher,
    }


def _nested_article(hours_ago: float, title: str, publisher: str = "WIRED") -> dict:
    when = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
    return {
        "content": {
            "pubDate": when.isoformat(),
            "title": title,
            "provider": {"displayName": publisher},
        }
    }


class TestReadingWhatTheArticlesSay:
    def test_titles_and_sources_are_read_from_both_yahoo_shapes(self):
        entries = _article_entries(
            [_epoch_article(1, "Flat shape"), _nested_article(2, "Nested shape")]
        )

        assert [e["title"] for e in entries] == ["Flat shape", "Nested shape"]
        assert [e["publisher"] for e in entries] == ["Reuters", "WIRED"]

    def test_an_undated_article_is_still_dropped(self):
        # The timestamp rule does not relax because a title is now wanted:
        # velocity is computed from these and a guessed time would corrupt it.
        entries = _article_entries(
            [_epoch_article(1, "Dated"), {"title": "Undated"}]
        )

        assert [e["title"] for e in entries] == ["Dated"]

    def test_an_untitled_article_is_counted_but_not_quotable(self):
        # Missing title is not fatal the way a missing time is — the article
        # still happened, it just cannot be shown to anyone.
        entries = _article_entries([_epoch_article(1, ""), _epoch_article(2, "Real")])

        assert len(entries) == 2
        assert [e["title"] for e in entries if e["title"]] == ["Real"]


class TestTheHeadlineMeasureOneReturns:
    def test_it_is_the_newest_one(self, monkeypatch):
        monkeypatch.setattr(
            service_mod, "_fetch_news",
            lambda t: [
                _epoch_article(9, "Older story"),
                _epoch_article(1, "Breaking story"),
                _epoch_article(5, "Middle story"),
            ],
        )
        result = measure_one("NVDA")

        assert result["headline"]["title"] == "Breaking story"
        assert result["headline"]["publisher"] == "Reuters"

    def test_a_saturated_stock_still_gets_one(self, monkeypatch):
        # The case this whole feature exists for. Ten articles inside an hour
        # is NVDA's every single day: the span clamps to MIN_SPAN_HOURS, the
        # velocity pins to the 240/day ceiling, and the multiple cannot move.
        # The headline is unaffected by any of that.
        monkeypatch.setattr(
            service_mod, "_fetch_news",
            lambda t: [_epoch_article(h / 60.0, f"Story {h}") for h in range(1, 11)],
        )
        result = measure_one("NVDA")

        ceiling = service_mod.ARTICLES_RETURNED / (service_mod.MIN_SPAN_HOURS / 24.0)
        assert result["velocity"] == pytest.approx(ceiling), (
            "expected the saturated ceiling, whatever the floor currently is"
        )
        assert result["headline"]["title"] == "Story 1"

    def test_no_titles_anywhere_is_none_not_an_empty_string(self, monkeypatch):
        monkeypatch.setattr(
            service_mod, "_fetch_news",
            lambda t: [_epoch_article(1, ""), _epoch_article(5, "")],
        )
        result = measure_one("AAPL")

        assert result is not None, "untitled articles are still a measurement"
        assert result["headline"] is None


class TestTheStore:
    def test_a_sweep_replaces_rather_than_merges(self, tmp_path):
        path = tmp_path / "headlines.json"
        headline_store.save({"AAPL": {"title": "Monday", "publisher": "A", "at": "x"}},
                            on="2026-11-12", path=path)
        headline_store.save({"MSFT": {"title": "Tuesday", "publisher": "B", "at": "y"}},
                            on="2026-11-13", path=path)

        stored = json.loads(path.read_text())
        # Last week's headline presented as today's is worse than none.
        assert stored["headlines"] == {
            "MSFT": {"title": "Tuesday", "publisher": "B", "at": "y"}
        }
        assert stored["as_of"] == "2026-11-13"

    def test_an_empty_sweep_does_not_wipe_the_store(self, tmp_path):
        # Same rule the attention archive follows: a sweep that found nothing
        # is a broken sweep, not a silent news day — and seven scans read this.
        path = tmp_path / "headlines.json"
        headline_store.save({"AAPL": {"title": "Real", "publisher": "A", "at": "x"}},
                            on="2026-11-13", path=path)
        headline_store.save({}, on="2026-11-14", path=path)

        assert headline_store.load(path)["headlines"]["AAPL"]["title"] == "Real"

    def test_a_missing_store_is_empty_not_an_error(self, tmp_path):
        assert headline_store.load(tmp_path / "nope.json") == {
            "as_of": None, "headlines": {}
        }

    def test_a_corrupt_store_costs_the_headlines_and_nothing_else(self, tmp_path):
        path = tmp_path / "headlines.json"
        path.write_text("{not json")

        assert headline_store.load(path)["headlines"] == {}

    def test_an_overlong_title_is_trimmed_and_marked(self, tmp_path):
        path = tmp_path / "headlines.json"
        headline_store.save(
            {"X": {"title": "word " * 100, "publisher": "A", "at": "x"}},
            on="2026-11-13", path=path,
        )

        title = headline_store.load(path)["headlines"]["X"]["title"]
        assert len(title) <= headline_store.MAX_TITLE_CHARS
        assert title.endswith("…")


class TestTheSpanFloorNoLongerCapsTheMeasure:
    """
    The ceiling, and why it was the ceiling.

    Velocity is ten articles over the span they cover. With the span floored
    at one hour that is 10 / (1/24) = 240 a day and nothing can exceed it, so
    any stock whose ten newest articles routinely arrive inside an hour has a
    baseline equal to the maximum — and a largest possible multiple of 1.00x.
    """

    def test_a_burst_inside_the_old_floor_now_registers(self, monkeypatch):
        # Ten articles in twenty minutes. Under the old floor this was 240.0,
        # identical to a quiet day for the same stock.
        monkeypatch.setattr(
            service_mod, "_fetch_news",
            lambda t: [_epoch_article(m / 60.0, f"Story {m}") for m in range(1, 11)],
        )
        result = measure_one("NVDA")

        assert result["velocity"] > 240.0, (
            "a burst faster than the old one-hour floor must now exceed "
            "what that floor allowed"
        )

    def test_the_burst_guard_still_holds(self, monkeypatch):
        # Ten articles sharing one timestamp is a wire service republishing a
        # single story, not infinite attention. The floor still catches it.
        monkeypatch.setattr(
            service_mod, "_fetch_news",
            lambda t: [_epoch_article(0.001, f"Syndicated {i}") for i in range(10)],
        )
        result = measure_one("NVDA")

        ceiling = service_mod.ARTICLES_RETURNED / (service_mod.MIN_SPAN_HOURS / 24.0)
        assert result["velocity"] == pytest.approx(ceiling)

    def test_an_ordinary_span_is_unchanged(self, monkeypatch):
        # The reason there is no universal archive reset: a stock whose span
        # already exceeded an hour was never clamped, so its history is as
        # valid today as it was yesterday.
        monkeypatch.setattr(
            service_mod, "_fetch_news",
            lambda t: [_epoch_article(h, f"Story {h}") for h in (1, 3, 5, 9)],
        )
        result = measure_one("KO")

        assert result["span_hours"] == pytest.approx(8.0, abs=0.1)
        assert result["velocity"] == pytest.approx(4 / (8.0 / 24.0), abs=0.1)


class TestClampedReadingsLeaveTheBaseline:
    """
    A reading that hit the old floor is the measure's ceiling, not the stock's
    coverage. Keeping it in a baseline says a stock's normal is the maximum.
    """

    @staticmethod
    def _archive(dates, values):
        return {"dates": list(dates), "velocity": {"NVDA": list(values)}}

    def test_a_clamped_reading_is_not_part_of_normal(self):
        from app.services.scan import attention_archive as arc

        days = [f"2026-10-{d:02d}" for d in range(8, 31)]
        # Half the history is the old ceiling, half is real.
        values = [arc.CLAMPED_VELOCITY if i % 2 else 100.0 for i in range(len(days))]

        got = arc.baseline(self._archive(days, values), "NVDA", exclude_last=False)

        # With the clamped half dropped there are too few left to call it a
        # baseline at all — which is the honest answer, not 170.
        assert got is None or got == pytest.approx(100.0), (
            f"baseline {got} was dragged upward by ceiling readings"
        )

    def test_the_same_value_after_the_change_is_an_ordinary_reading(self):
        # 240.0 stops being suspect once the floor moved; treating it as
        # corrupt forever would put a permanent hole in every baseline.
        from app.services.scan import attention_archive as arc

        assert arc._was_clamped("2026-11-13", arc.CLAMPED_VELOCITY) is True
        assert arc._was_clamped("2026-11-14", arc.CLAMPED_VELOCITY) is False
        assert arc._was_clamped("2026-11-13", 239.0) is False


class TestAHeadlineHasToBeAboutTheCompany:
    """Yahoo scopes its feed to the ticker; the tail drifts somewhere else.

    Every title below is a real one from the 2026-12-08 snapshot, where taking
    the newest headline unconditionally published a sentence about Tesla and
    two insurers on Copart's row, and one about an unrelated ETF's
    price-to-earnings ratio on Omnicom's.
    """

    @pytest.mark.parametrize(
        "title, ticker, company",
        [
            (
                "Elon Musk says Tesla FSD is 7x safer than humans — a long-term "
                "risk for Progressive and Allstate",
                "CPRT",
                "Copart",
            ),
            (
                "COWZ made free cash flow famous. What about its small-cap "
                "sibling CALF?",
                "OMC",
                "Omnicom Group",
            ),
            (
                "Abbott Laboratories: Medicare limits and genetic testing news",
                "DXCM",
                "Dexcom",
            ),
        ],
        ids=["copart-got-tesla", "omnicom-got-an-etf", "dexcom-got-abbott"],
    )
    def test_the_published_mistakes_are_rejected(self, title, ticker, company):
        assert names_company(title, ticker, company) is False

    @pytest.mark.parametrize(
        "title, ticker, company",
        [
            ("Is Cintas Stock Outperforming the Dow?", "CTAS", "Cintas"),
            ("RBLX Stock Heads For First Annual Decline", "RBLX", "Roblox"),
            ("Jack Henry shares up 0.9% since earnings", "JKHY", "Jack Henry & Associates"),
            ("Michael Burry questions Lululemon's prospects", "LULU", "Lululemon Athletica"),
            ("Why Walt Disney is betting on streaming", "DIS", "The Walt Disney Company"),
            ("3M raises its dividend", "MMM", "3M Company"),
        ],
        ids=["name", "ticker-in-caps", "two-word-name", "possessive",
             "name-not-first-word", "name-too-short-to-tokenise"],
    )
    def test_a_headline_about_the_company_is_kept(self, title, ticker, company):
        assert names_company(title, ticker, company) is True

    @pytest.mark.parametrize(
        "title, ticker, company",
        [
            ("We looked at all the options available", "ALL", "Allstate Corp"),
            ("It is time to rethink the market", "IT", "Gartner Inc."),
            ("Traders piled on before the close", "ON", "ON Semiconductor"),
        ],
        ids=["all", "it", "on"],
    )
    def test_a_short_ticker_does_not_match_an_ordinary_word(
        self, title, ticker, company
    ):
        # The sentiment path's equivalent check lowercases and matches
        # substrings, which makes ALL match "all" and IT match anything.
        # Requiring capitals is what separates a mention from spelling.
        assert names_company(title, ticker, company) is False

    def test_a_longer_word_containing_the_name_does_not_count(self):
        # Word boundaries, not substrings.
        assert names_company("Microsoft licensing news", "CO", "Co") is False

    def test_a_foreign_listing_matches_on_its_base_symbol(self):
        assert names_company("RACE shares climb", "RACE.MI", None) is True

    def test_an_empty_title_is_never_about_anyone(self):
        assert names_company("", "CTAS", "Cintas") is False


class TestChoosingTheHeadline:
    def test_the_newest_relevant_one_wins_over_a_newer_irrelevant_one(
        self, monkeypatch
    ):
        monkeypatch.setattr(
            service_mod, "_fetch_news",
            lambda t: [
                _epoch_article(1, "Unrelated ETF ratios explained"),
                _epoch_article(5, "Cintas raises its outlook"),
                _epoch_article(9, "Cintas names a new CFO"),
            ],
        )
        result = measure_one("CTAS", company="Cintas")

        assert result["headline"]["title"] == "Cintas raises its outlook"

    def test_nothing_relevant_means_no_headline_rather_than_a_wrong_one(
        self, monkeypatch
    ):
        # A row with no headline loses a line. A row with another company's
        # headline is wrong, and the sentence written from it is wrong
        # confidently and in detail.
        monkeypatch.setattr(
            service_mod, "_fetch_news",
            lambda t: [
                _epoch_article(1, "Elon Musk on self-driving safety"),
                _epoch_article(5, "COWZ versus CALF"),
            ],
        )
        result = measure_one("CPRT", company="Copart")

        assert result is not None
        assert result["headline"] is None

    def test_the_velocity_still_counts_every_article(self, monkeypatch):
        # Deliberate. The archive's baseline is a median of past unfiltered
        # counts, so narrowing what counts now would not make the numbers
        # better, it would make them incomparable with every reading already
        # recorded.
        monkeypatch.setattr(
            service_mod, "_fetch_news",
            lambda t: [
                _epoch_article(1, "Elon Musk on self-driving safety"),
                _epoch_article(5, "COWZ versus CALF"),
                _epoch_article(9, "Copart posts results"),
            ],
        )
        result = measure_one("CPRT", company="Copart")

        assert result["articles"] == 3
        assert result["headline"]["title"] == "Copart posts results"

    def test_without_a_company_name_it_falls_back_to_the_newest(
        self, monkeypatch
    ):
        # The ticker alone catches "RBLX Stock Slides" and misses "Roblox
        # Stock Slides", so filtering on it would discard most real headlines
        # to catch a few wrong ones.
        monkeypatch.setattr(
            service_mod, "_fetch_news",
            lambda t: [_epoch_article(1, "Breaking story"), _epoch_article(5, "Older")],
        )
        result = measure_one("NVDA")

        assert result["headline"]["title"] == "Breaking story"


class TestTheSweepSuppliesTheNames:
    def test_the_publish_script_passes_company_names_down(self, monkeypatch):
        # Without this the filter silently falls back and the wrong-company
        # headlines come straight back.
        from scripts import publish_unusual as pu

        seen: dict = {}

        def fake_measure(tickers, on=None, companies=None):
            seen["companies"] = companies
            return {}

        monkeypatch.setattr(pu, "measure_attention", fake_measure)
        pu._record_attention(
            [{"t": "CPRT", "n": "Copart"}, {"t": "OMC", "n": "Omnicom Group"}],
            "2026-12-08",
        )

        assert seen["companies"] == {"CPRT": "Copart", "OMC": "Omnicom Group"}


class TestGenericIndustryWordsAreNotEvidence:
    """A company whose name is made of ordinary business words is the hard case.

    Matching any single word of the name let a Talkspace story through as
    Universal Health Services and a prediction-markets piece through as Cboe
    Global Markets. Refusing those words outright would have thrown away
    American International Group and Dollar General, whose names are generic
    all the way through. Hence the phrase.
    """

    @pytest.mark.parametrize(
        "title, ticker, company",
        [
            (
                "Talkspace Launches Tee for Enterprise, the Clinician-Supervised "
                "AI Mental Health Service",
                "UHS",
                "Universal Health Services",
            ),
            (
                "How Prediction Markets Could Transform the Way Investors Trade",
                "CBOE",
                "Cboe Global Markets",
            ),
            (
                "Global Energy Demand Hits a Record in 2026",
                "AEP",
                "American Electric Power",
            ),
        ],
        ids=["health-and-services", "markets", "global-energy-power"],
    )
    def test_one_generic_word_is_not_enough(self, title, ticker, company):
        assert names_company(title, ticker, company) is False

    @pytest.mark.parametrize(
        "title, ticker, company",
        [
            (
                "Is American International Stock Underperforming the S&P 500?",
                "AIG",
                "American International Group",
            ),
            (
                "Dollar General Plans 450 U.S. Stores in 2027 as CEO Changes",
                "DG",
                "Dollar General",
            ),
            (
                "Illinois American Water Urges Customers to Prepare for Cold",
                "AWK",
                "American Water Works",
            ),
        ],
        ids=["american-international", "dollar-general", "american-water"],
    )
    def test_the_two_word_phrase_still_identifies_the_company(
        self, title, ticker, company
    ):
        assert names_company(title, ticker, company) is True

    def test_punctuation_between_the_words_does_not_break_the_phrase(self):
        # "Mettler-Toledo" and "Mettler Toledo" are the same company.
        assert names_company(
            "Mettler-Toledo International Stock: Analyst Ratings",
            "MTD",
            "Mettler Toledo",
        ) is True

    def test_a_distinctive_word_alone_is_still_enough(self):
        # The common case, and it must not have been made stricter: most
        # company names contain one word that belongs to nobody else.
        assert names_company("Copart posts quarterly results", "CPRT", "Copart") is True
