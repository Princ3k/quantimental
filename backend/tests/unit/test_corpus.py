"""
The corpus: what gets kept, how it is read back, and what is written from it.

The tests that matter most here are the refusals. An archive that quietly
accepts an empty sweep loses a session; a sentence writer that quietly accepts a
causal claim publishes something we did not measure. Both are tested by trying
to make them do it.
"""

from __future__ import annotations

import json

import pytest

from app.core.descriptive import looks_causal, looks_predictive
from app.services.corpus import (
    filing_archive,
    headline_archive,
    retrieve,
    search,
    shards,
)
from app.services.corpus.grounded import GroundedWriter, template
from app.services.corpus.retrieve import Context
from app.services.ingestion.filings import filing_text


def headline(title: str, publisher: str = "Reuters", at: str = "") -> dict:
    return {"title": title, "publisher": publisher, "at": at}


class TestTheShardStore:
    def test_a_session_round_trips(self, tmp_path):
        shards.write(tmp_path, "2026-12-01", "headlines", {"NVDA": headline("Something")})
        assert shards.read(tmp_path, "2026-12-01", "headlines")["NVDA"]["title"] == "Something"

    def test_an_empty_session_is_refused(self, tmp_path):
        # A sweep that measured nothing is a broken sweep, not a quiet day. The
        # shard must simply not appear.
        assert shards.write(tmp_path, "2026-12-01", "headlines", {}) is None
        assert shards.days(tmp_path) == []

    def test_a_session_with_no_date_is_refused(self, tmp_path):
        assert shards.write(tmp_path, "", "headlines", {"NVDA": headline("x")}) is None

    def test_a_second_write_replaces_rather_than_merges(self, tmp_path):
        # Re-sweeping happens when the first attempt was cut short, so the later
        # reading is the better one.
        shards.write(tmp_path, "2026-12-01", "headlines", {"NVDA": headline("First")})
        shards.write(tmp_path, "2026-12-01", "headlines", {"AAPL": headline("Second")})
        entries = shards.read(tmp_path, "2026-12-01", "headlines")
        assert set(entries) == {"AAPL"}

    def test_a_missing_shard_reads_as_an_empty_session(self, tmp_path):
        assert shards.read(tmp_path, "2026-12-01", "headlines") == {}

    def test_a_corrupt_shard_reads_as_an_empty_session(self, tmp_path):
        (tmp_path / "2026-12-01.json").write_text("{not json")
        assert shards.read(tmp_path, "2026-12-01", "headlines") == {}

    def test_a_shard_of_the_wrong_shape_reads_as_empty(self, tmp_path):
        (tmp_path / "2026-12-01.json").write_text(json.dumps({"headlines": []}))
        assert shards.read(tmp_path, "2026-12-01", "headlines") == {}

    def test_a_missing_directory_has_no_sessions(self, tmp_path):
        assert shards.days(tmp_path / "nothing-here") == []

    def test_files_that_are_not_shards_are_ignored(self, tmp_path):
        shards.write(tmp_path, "2026-12-01", "headlines", {"NVDA": headline("x")})
        (tmp_path / "README.md").write_text("notes")
        (tmp_path / "latest.json").write_text("{}")
        (tmp_path / "2026-12-02.json.tmp").write_text("{}")
        assert shards.days(tmp_path) == ["2026-12-01"]

    def test_a_window_counts_sessions_not_calendar_days(self, tmp_path):
        # Two sessions a fortnight apart are two sessions. Counting calendar
        # days would silently return nothing over a long gap.
        for day in ("2026-11-02", "2026-11-16"):
            shards.write(tmp_path, day, "headlines", {"NVDA": headline(day)})
        found = shards.window(tmp_path, "headlines", "NVDA", end="2026-11-16", days_back=2)
        assert [entry["on"] for entry in found] == ["2026-11-16", "2026-11-02"]


class TestTheHeadlineArchive:
    def test_it_keeps_every_session_rather_than_the_latest(self, tmp_path):
        # The whole point of the archive, and the one thing the store it sits
        # beside deliberately does not do.
        for day in ("2026-12-01", "2026-12-02", "2026-12-03"):
            headline_archive.append({"NVDA": headline(f"News on {day}")}, day, tmp_path)
        assert headline_archive.days(tmp_path) == ["2026-12-01", "2026-12-02", "2026-12-03"]

    def test_a_window_comes_back_newest_first(self, tmp_path):
        for day in ("2026-12-01", "2026-12-02"):
            headline_archive.append({"NVDA": headline(f"News on {day}")}, day, tmp_path)
        found = headline_archive.window("NVDA", directory=tmp_path)
        assert [entry["on"] for entry in found] == ["2026-12-02", "2026-12-01"]

    def test_a_window_stops_at_the_session_asked_for(self, tmp_path):
        for day in ("2026-12-01", "2026-12-02", "2026-12-03"):
            headline_archive.append({"NVDA": headline(day)}, day, tmp_path)
        found = headline_archive.window("NVDA", end="2026-12-02", directory=tmp_path)
        assert [entry["on"] for entry in found] == ["2026-12-02", "2026-12-01"]

    def test_titles_are_trimmed_on_the_way_in(self, tmp_path):
        headline_archive.append(
            {"NVDA": headline("  lots   of   space  ")}, "2026-12-01", tmp_path
        )
        stored = headline_archive.read_day("2026-12-01", tmp_path)
        assert stored["NVDA"]["title"] == "lots of space"

    def test_an_overlong_title_is_truncated_and_marked(self, tmp_path):
        headline_archive.append(
            {"NVDA": headline("x" * 400)}, "2026-12-01", tmp_path
        )
        stored = headline_archive.read_day("2026-12-01", tmp_path)["NVDA"]["title"]
        assert len(stored) <= headline_archive.MAX_TITLE_CHARS
        assert stored.endswith("…")

    def test_entries_with_no_title_are_dropped(self, tmp_path):
        headline_archive.append(
            {"NVDA": headline("Real"), "AAPL": headline(""), "MSFT": {}},
            "2026-12-01",
            tmp_path,
        )
        assert set(headline_archive.read_day("2026-12-01", tmp_path)) == {"NVDA"}

    def test_a_sweep_that_found_nothing_archives_nothing(self, tmp_path):
        assert headline_archive.append({}, "2026-12-01", tmp_path) is None
        assert headline_archive.days(tmp_path) == []

    def test_walking_yields_every_entry_oldest_first(self, tmp_path):
        headline_archive.append({"NVDA": headline("a"), "AAPL": headline("b")}, "2026-12-01", tmp_path)
        headline_archive.append({"NVDA": headline("c")}, "2026-12-02", tmp_path)
        assert [(day, ticker) for day, ticker, _ in headline_archive.walk(tmp_path)] == [
            ("2026-12-01", "AAPL"),
            ("2026-12-01", "NVDA"),
            ("2026-12-02", "NVDA"),
        ]


class TestTheFilingArchive:
    def test_a_filing_with_no_extracted_text_is_still_kept(self, tmp_path):
        # Otherwise a document EDGAR served unparseably looks exactly like a
        # company that never filed.
        filing_archive.append(
            {"NVDA": {"items": ["5.02"], "phrase": "a leadership change", "text": ""}},
            "2026-12-01",
            tmp_path,
        )
        assert filing_archive.read_day("2026-12-01", tmp_path)["NVDA"]["items"] == ["5.02"]

    def test_a_row_with_neither_items_nor_text_is_dropped(self, tmp_path):
        assert filing_archive.append({"NVDA": {"phrase": "x"}}, "2026-12-01", tmp_path) is None

    def test_the_window_is_wider_than_the_headline_window(self, tmp_path):
        # Filings are rare; a ten-session lookback would almost never find the
        # last earnings release.
        assert filing_archive.DEFAULT_WINDOW > headline_archive.DEFAULT_WINDOW


class TestReadingAFilingDocument:
    def test_it_extracts_the_item_paragraph(self):
        text = filing_text.extract(
            "<html><body><p>Item 5.02. On December 1, 2026, the Board accepted "
            "the resignation of the Chief Executive Officer of the "
            "registrant.</p></body></html>"
        )
        assert "resignation of the Chief Executive Officer" in text

    def test_it_keeps_table_contents(self):
        # An 8-K's material numbers are frequently in the table and nowhere else.
        text = filing_text.extract(
            "<html><body><p>Item 2.02. The registrant reported results for the "
            "quarter ended September 30, 2026, as set out below.</p>"
            "<table><tr><td>Revenue</td><td>$4.2 billion</td></tr></table></body></html>"
        )
        assert "4.2 billion" in text

    def test_scripts_and_styles_do_not_reach_the_text(self):
        text = filing_text.extract(
            "<html><head><style>.a{color:red}</style></head><body>"
            "<script>var x = 'leak';</script>"
            "<p>Item 8.01. The registrant announced the completion of its "
            "previously disclosed review of strategic alternatives.</p>"
            "</body></html>"
        )
        assert "leak" not in text and "color:red" not in text
        assert "strategic alternatives" in text

    def test_it_cuts_the_cover_page_and_keeps_the_disclosure(self):
        # Every 8-K carries the same registrant address and the same four
        # checkboxes about Rule 425 and Rule 13e-4(c). That boilerplate is
        # longer than a real single-item disclosure, so length cannot drop it —
        # the item heading is what separates them.
        text = filing_text.extract(
            "<html><body>"
            "<p>UNITED STATES SECURITIES AND EXCHANGE COMMISSION</p><p>FORM 8-K</p>"
            "<p>Check the appropriate box below if the Form 8-K filing is intended "
            "to simultaneously satisfy the filing obligation of the registrant "
            "under any of the following provisions:</p>"
            "<p>Item 5.02. On December 1, 2026, the Board accepted the resignation "
            "of the Chief Executive Officer of the registrant.</p>"
            "</body></html>"
        )
        assert text.startswith("Item 5.02.")
        assert "Check the appropriate box" not in text
        assert "SECURITIES AND EXCHANGE COMMISSION" not in text

    def test_an_exhibit_with_no_item_heading_is_kept_whole(self):
        # No heading means this is an exhibit rather than the filing body —
        # usually the press release — and all of it is the content.
        text = filing_text.extract(
            "<html><body><p>NVIDIA Corporation today announced financial results "
            "for the third quarter, with revenue of $4.2 billion, up from the "
            "prior year.</p></body></html>"
        )
        assert text.startswith("NVIDIA Corporation today announced")

    def test_a_document_with_no_real_text_extracts_to_nothing(self):
        # Rather than a few words of cover page dressed up as the filing.
        assert filing_text.extract("<html><body><p>8-K</p></body></html>") == ""
        assert filing_text.extract("") == ""

    def test_an_enormous_document_is_capped_and_marked(self):
        body = "The registrant entered into a material definitive agreement. " * 2000
        text = filing_text.extract(f"<html><body><p>{body}</p></body></html>")
        assert len(text) <= filing_text.MAX_TEXT_CHARS + 1
        assert text.endswith("…")

    def test_entities_are_unescaped(self):
        text = filing_text.extract(
            "<html><body><p>Item 1.01. The registrant &amp; its subsidiary "
            "entered into an agreement valued at &gt;$500 million in "
            "aggregate consideration.</p></body></html>"
        )
        assert "&amp;" not in text and "&gt;" not in text

    def test_fetching_a_url_that_fails_returns_nothing(self, monkeypatch):
        # A filing we could not read is a row without text, never a scan that
        # fails to publish.
        def boom(url, client=None):
            raise RuntimeError("EDGAR is down")

        monkeypatch.setattr(filing_text, "get_text", boom)
        assert filing_text.fetch("https://www.sec.gov/x") == ""

    def test_fetching_no_url_returns_nothing(self):
        assert filing_text.fetch("") == ""


class TestSearchingTheCorpus:
    docs = [
        search.Document("2026-03-02", "NVDA", "headline",
                        "Nvidia chief executive resigns after board review", "Reuters"),
        search.Document("2026-06-10", "AAPL", "headline",
                        "Apple unveils new chip at its developer conference", "The Verge"),
        search.Document("2026-09-01", "INTC", "headline",
                        "Intel chief executive steps down amid mounting losses", "WSJ"),
        search.Document("2026-12-01", "NVDA", "headline",
                        "Nvidia CEO resigns amid allegations", "Reuters"),
    ]

    def test_stopwords_and_short_terms_are_dropped(self):
        assert search.tokenize("The company said it will be at the conference") == [
            "company", "conference"
        ]

    def test_it_ranks_the_relevant_document_first(self):
        index = search.Index.of(self.docs)
        hits = index.search("chief executive resigns", limit=2, before="2026-12-01")
        assert hits[0].document.ticker == "NVDA"
        assert hits[0].document.day == "2026-03-02"

    def test_an_unrelated_document_does_not_match(self):
        index = search.Index.of(self.docs)
        found = [hit.document.ticker for hit in index.search("chief executive resigns")]
        assert "AAPL" not in found

    def test_the_date_bound_excludes_the_session_being_explained(self):
        # Without it the top hit is always the document the query was built from.
        index = search.Index.of(self.docs)
        hits = index.search("Nvidia CEO resigns amid allegations", before="2026-12-01")
        assert all(hit.document.day < "2026-12-01" for hit in hits)
        assert hits

    def test_it_can_be_restricted_to_one_ticker(self):
        index = search.Index.of(self.docs)
        hits = index.search("chief executive", ticker="INTC")
        assert {hit.document.ticker for hit in hits} == {"INTC"}

    def test_a_query_of_only_stopwords_matches_nothing(self):
        assert search.Index.of(self.docs).search("the and of") == []

    def test_an_empty_index_matches_nothing(self):
        assert search.Index.of([]).search("anything") == []

    def test_it_builds_from_both_archives(self, tmp_path):
        headline_archive.append({"NVDA": headline("Nvidia CEO resigns")}, "2026-12-01", tmp_path / "h")
        filing_archive.append(
            {"NVDA": {"items": ["5.02"], "text": "Item 5.02 Departure of a director or officer."}},
            "2026-12-01",
            tmp_path / "f",
        )
        index = search.build(headline_dir=tmp_path / "h", filing_dir=tmp_path / "f")
        assert len(index) == 2
        assert {doc.kind for doc in index.documents} == {"headline", "filing"}

    def test_kinds_can_be_filtered(self, tmp_path):
        headline_archive.append({"NVDA": headline("officer departure reported")}, "2026-12-01", tmp_path / "h")
        filing_archive.append(
            {"NVDA": {"items": ["5.02"], "text": "Departure of a director or officer disclosed."}},
            "2026-12-01",
            tmp_path / "f",
        )
        index = search.build(headline_dir=tmp_path / "h", filing_dir=tmp_path / "f")
        hits = index.search("officer departure", kinds=["filing"])
        assert {hit.document.kind for hit in hits} == {"filing"}


class TestAssemblingTheContext:
    def test_it_gathers_headlines_and_filings_for_one_session(self, tmp_path):
        headline_archive.append({"NVDA": headline("Nvidia CEO resigns")}, "2026-12-01", tmp_path / "h")
        filing_archive.append(
            {"NVDA": {"items": ["5.02"], "phrase": "a change among its officers",
                      "text": "Item 5.02. The Board accepted a resignation."}},
            "2026-12-01",
            tmp_path / "f",
        )
        context = retrieve.context_for(
            "NVDA", "2026-12-01", headline_dir=tmp_path / "h", filing_dir=tmp_path / "f"
        )
        assert not context.empty
        assert context.newest_headline["title"] == "Nvidia CEO resigns"
        assert context.filings[0]["items"] == ["5.02"]

    def test_a_stock_with_nothing_archived_is_empty(self, tmp_path):
        context = retrieve.context_for(
            "NVDA", "2026-12-01", headline_dir=tmp_path / "h", filing_dir=tmp_path / "f"
        )
        assert context.empty

    def test_every_line_of_the_brief_is_dated_and_attributed(self, tmp_path):
        # This is what lets the sentence say who reported something rather than
        # asserting it, and what makes a wrong sentence traceable.
        headline_archive.append({"NVDA": headline("Nvidia CEO resigns", "Reuters")}, "2026-12-01", tmp_path / "h")
        context = retrieve.context_for("NVDA", "2026-12-01", headline_dir=tmp_path / "h", filing_dir=tmp_path / "f")
        brief = context.brief()
        assert "[2026-12-01, Reuters] Nvidia CEO resigns" in brief
        assert "Session being described: 2026-12-01" in brief

    def test_precedents_come_from_before_the_session(self, tmp_path):
        for day, title in (
            ("2026-03-02", "Nvidia chief executive resigns after review"),
            ("2026-12-01", "Nvidia CEO resigns amid allegations"),
        ):
            headline_archive.append({"NVDA": headline(title)}, day, tmp_path / "h")
        index = search.build(headline_dir=tmp_path / "h", filing_dir=tmp_path / "f")
        context = retrieve.context_for(
            "NVDA", "2026-12-01", index=index,
            headline_dir=tmp_path / "h", filing_dir=tmp_path / "f",
        )
        assert [hit.document.day for hit in context.precedents] == ["2026-03-02"]

    def test_the_brief_says_precedents_are_not_current(self, tmp_path):
        # The hazard retrieval introduces: a model handed an old headline will
        # happily describe it as today's.
        for day, title in (
            ("2026-03-02", "Nvidia chief executive resigns after review"),
            ("2026-12-01", "Nvidia CEO resigns amid allegations"),
        ):
            headline_archive.append({"NVDA": headline(title)}, day, tmp_path / "h")
        index = search.build(headline_dir=tmp_path / "h", filing_dir=tmp_path / "f")
        context = retrieve.context_for(
            "NVDA", "2026-12-01", index=index,
            headline_dir=tmp_path / "h", filing_dir=tmp_path / "f",
        )
        assert "NOT today's news" in context.brief()

    def test_a_weak_match_is_not_presented_as_a_precedent(self, tmp_path):
        # Within a ticker-filtered search the company's own name carries no
        # information, so on a thin corpus an unrelated story still scores above
        # zero — and "earlier sessions with similar coverage" would be a lie.
        for day, title in (
            ("2026-03-02", "Nvidia chief executive resigns after board review"),
            ("2026-08-20", "Nvidia beats on data centre revenue as orders accelerate"),
            ("2026-12-01", "Nvidia CEO resigns amid allegations"),
        ):
            headline_archive.append({"NVDA": headline(title)}, day, tmp_path / "h")
        index = search.build(headline_dir=tmp_path / "h", filing_dir=tmp_path / "f")
        context = retrieve.context_for(
            "NVDA", "2026-12-01", index=index,
            headline_dir=tmp_path / "h", filing_dir=tmp_path / "f",
        )
        assert [hit.document.day for hit in context.precedents] == ["2026-03-02"]

    def test_the_prompt_forbids_presenting_a_precedent_as_current(self):
        from app.services.corpus.grounded import SYSTEM_PROMPT

        assert "recurrence only" in SYSTEM_PROMPT


class TestTheDescriptiveRule:
    @pytest.mark.parametrize(
        "text",
        [
            "The stock is poised to rally.",
            "Analysts expect further weakness.",
            "We recommend holding through the quarter.",
            "The outlook is unchanged.",
        ],
    )
    def test_forecasting_and_advice_are_caught(self, text):
        assert looks_predictive(text)

    @pytest.mark.parametrize(
        "text",
        [
            "Shares fell because of the resignation.",
            "The move was driven by the earnings miss.",
            "The filing triggered the selloff.",
            "Coverage spiked in response to the announcement.",
            "The news sent shares lower.",
        ],
    )
    def test_causal_claims_are_caught(self, text):
        assert looks_causal(text)

    @pytest.mark.parametrize(
        "text",
        [
            "Reuters reported the resignation of the chief executive.",
            "The company disclosed a leadership change in an 8-K the same day.",
            "Coverage centred on the quarterly results it filed that session.",
        ],
    )
    def test_description_passes_both(self, text):
        assert not looks_predictive(text)
        assert not looks_causal(text)

    def test_the_signal_desk_uses_the_same_test(self):
        # One copy, so a phrase added after a bad sentence slips through is
        # added for every generator at once.
        from app.services.data.narrative_service import narrative_service

        assert narrative_service._looks_predictive("The stock is poised to rally.")


class TestWritingTheSentence:
    def context(self) -> Context:
        return Context(
            ticker="NVDA",
            on="2026-12-01",
            headlines=[{"on": "2026-12-01", "title": "Nvidia CEO resigns amid allegations",
                        "publisher": "Reuters", "at": ""}],
            filings=[{"on": "2026-12-01", "items": ["5.02"],
                      "phrase": "a change among its officers", "text": "Item 5.02.", "url": ""}],
        )

    def test_the_template_attributes_and_quotes(self):
        text = template(self.context())
        assert text.startswith("Reuters reported:")
        assert "Nvidia CEO resigns amid allegations" in text
        assert "8-K on 2026-12-01" in text

    def test_the_template_says_nothing_causal_or_predictive(self):
        text = template(self.context())
        assert not looks_causal(text)
        assert not looks_predictive(text)

    def test_the_template_strips_a_publishers_own_byline(self):
        context = self.context()
        context.headlines[0]["title"] = "Nvidia CEO resigns amid allegations - Reuters"
        text = template(context)
        assert text.count("Reuters") == 1
        assert "allegations - Reuters" not in text

    @pytest.mark.parametrize(
        "title,publisher,expected",
        [
            # A byline we can name is dropped — it is attributed on the next
            # clause already, so carrying it twice reads as a stutter.
            ("Nvidia CEO resigns - Reuters", "Reuters", "Nvidia CEO resigns"),
            ("Nvidia CEO resigns | Reuters", "Reuters", "Nvidia CEO resigns"),
            ("Intel cuts outlook — Bloomberg", "bloomberg", "Intel cuts outlook"),
            # And one we cannot is left alone. The first version of this stripped
            # anything after a trailing dash, which turned "revenue up 12 - 15%"
            # into "revenue up 12" — a title mangled into a different number.
            ("Revenue up 12 - 15% on strong orders", "Reuters",
             "Revenue up 12 - 15% on strong orders"),
            ("Apple names new CFO - what changes", "WSJ",
             "Apple names new CFO - what changes"),
            ("Coca-Cola lifts guidance", "WSJ", "Coca-Cola lifts guidance"),
            # Nothing would be left, so nothing is removed.
            ("- Reuters", "Reuters", "- Reuters"),
            ("Nvidia CEO resigns", None, "Nvidia CEO resigns"),
        ],
    )
    def test_a_byline_is_removed_only_when_it_can_be_named(
        self, title, publisher, expected
    ):
        from app.services.corpus.grounded import _without_byline

        assert _without_byline(title, publisher) == expected

    def test_an_unattributed_headline_is_not_given_a_source(self):
        context = self.context()
        context.headlines[0]["publisher"] = ""
        assert "The latest headline was:" in template(context)

    def test_nothing_retrieved_means_nothing_written(self):
        result = GroundedWriter().explain(Context(ticker="NVDA", on="2026-12-01"))
        assert result == {"text": "", "source": "none", "reason": "no_evidence"}

    def test_without_a_key_it_falls_back_to_the_template(self, monkeypatch):
        writer = GroundedWriter()
        writer._client = False
        result = writer.explain(self.context())
        assert result["source"] == "template"
        assert result["reason"] == "no_api_key"
        assert "Reuters reported" in result["text"]

    @pytest.mark.parametrize(
        "reply,reason",
        [
            ("", "empty_response"),
            ("INSUFFICIENT", "model_declined"),
            ("x" * 300, "too_long"),
            ("The stock is poised to recover.", "predictive_language_rejected"),
            ("Shares fell because of the resignation.", "causal_language_rejected"),
            # Refusals in the model's own words. The token test alone let the
            # first of these onto the live Keysight page on 2026-12-08.
            ("The supplied headlines do not mention Keysight Technologies (KEYS) "
             "or describe any news coverage about the company.", "model_declined"),
            ("The provided material does not describe what the coverage was about.",
             "model_declined"),
            ("There is no information about this company in the headlines.",
             "model_declined"),
            ("Insufficient information to describe the coverage.", "model_declined"),
            ("The cause of the move cannot be determined from these documents.",
             "model_declined"),
        ],
    )
    def test_a_reply_that_breaks_the_rules_is_replaced_by_the_template(self, reply, reason):
        writer = GroundedWriter()
        writer._client = _FakeGroq(reply)
        result = writer.explain(self.context())
        assert result["source"] == "template"
        assert result["reason"] == reason
        assert "Reuters reported" in result["text"]

    def test_a_good_reply_is_published(self):
        writer = GroundedWriter()
        writer._client = _FakeGroq("Reuters reported the resignation of the chief executive.")
        result = writer.explain(self.context())
        assert result == {
            "text": "Reuters reported the resignation of the chief executive.",
            "source": "llm",
        }

    def test_a_provider_failure_falls_back_rather_than_raising(self):
        writer = GroundedWriter()
        writer._client = _FakeGroq(None, raises=RuntimeError("429 rate limited"))
        result = writer.explain(self.context())
        assert result["source"] == "template"
        assert "429" in result["reason"]

    def test_a_refusal_in_prose_does_not_reach_a_reader(self):
        # The Keysight row, verbatim from public/snapshot.json for 2026-12-08.
        # The model declined for the right reason — its headline was about HYCU
        # and matched on the words "API Keys" — but said so in prose, so the
        # token test passed it and the prompt's own vocabulary was published.
        writer = GroundedWriter()
        writer._client = _FakeGroq(
            "The supplied headlines do not mention Keysight Technologies (KEYS) "
            "or describe any news coverage about the company."
        )
        result = writer.explain(self.context())
        assert result["reason"] == "model_declined"
        assert "supplied headlines" not in result["text"]

    @pytest.mark.parametrize(
        "reply",
        [
            # A published sentence refers to the company, never to the material
            # it was written from — but it may quote a document that itself
            # says something was not the case, and that must still publish.
            "Reuters reported the resignation of the chief executive.",
            # A document's own denial, which must still publish. Note that the
            # longer 8-K formula — "not due to any disagreement" — is rejected
            # by looks_causal instead, on the bare substring "due to". That is
            # a pre-existing false positive in the causal guard, not a refusal.
            "The company disclosed that the retirement followed no disagreement "
            "over its operations, policies or practices.",
            "MT Newswires reported that Deutsche Bank cut its price target on "
            "LyondellBasell Industries to $60 from $70 while maintaining a Hold "
            "rating.",
            "The company disclosed in an 8-K that it amended its credit "
            "agreement to increase revolving commitments by $500 million.",
        ],
    )
    def test_a_real_description_is_not_mistaken_for_a_refusal(self, reply):
        writer = GroundedWriter()
        writer._client = _FakeGroq(reply)
        assert writer.explain(self.context())["source"] == "llm"

    def test_a_failure_reason_does_not_echo_a_credential(self):
        writer = GroundedWriter()
        writer._client = _FakeGroq(None, raises=RuntimeError("bad key gsk_abcdef123456"))
        result = writer.explain(self.context())
        assert "gsk_abcdef123456" not in result["reason"]
        assert "gsk_***" in result["reason"]


class _FakeGroq:
    """A Groq client that returns one reply, or raises."""

    def __init__(self, reply, raises: Exception | None = None):
        self._reply = reply
        self._raises = raises
        self.chat = self

    @property
    def completions(self):
        return self

    def create(self, **kwargs):
        if self._raises:
            raise self._raises

        class Message:
            content = self._reply

        class Choice:
            message = Message()

        class Completion:
            choices = [Choice()]

        return Completion()


class TestChoosingAHeadlineThatIsAboutTheCompany:
    """
    Yahoo's feed is queried by ticker and answers loosely.

    On 2026-12-08 the live site showed Usana's news on the Hershey page, Barnes
    & Noble's on FactSet and Oil-Dri's on Darden, because the newest article was
    taken on trust. The sentence writer then described them — faithfully, and
    about the wrong company. These titles are the real ones.
    """

    def headlines(self):
        from app.services.scan import attention_service

        return attention_service

    def test_the_real_mismatches_are_recognised_as_other_companies(self):
        from app.services.scan.attention_service import _names_the_company

        for ticker, name, title in (
            ("HSY", "Hershey Company (The)",
             "Why Usana Health Services Stock Zoomed Almost 14% Higher Today"),
            ("FDS", "FactSet",
             "Barnes & Noble Fiscal Q2 Earnings, Revenue Rise; Ups Dividend"),
            ("DRI", "Darden Restaurants",
             "Oil-Dri: 3 Key Takeaways for Long-Term Investors"),
            ("INTU", "Intuit",
             "Michael Burry Follows Through On His Plan To Short PANW, CRWD "
             "Amid Cybersecurity Rally, While Going Long On Retail Plays"),
            ("KEYS", "Keysight Technologies",
             "Can Your AI Agents Reach Secrets, API Keys or PHI? HYCU aiR "
             "Intelligence Now Shows You"),
        ):
            assert not _names_the_company(title, ticker, name), ticker

    def test_a_headline_about_the_company_is_recognised(self):
        from app.services.scan.attention_service import _names_the_company

        for ticker, name, title in (
            ("VRT", "Vertiv",
             "Vertiv Stocks Drop 8.76% as JPMorgan Trims Target to $233"),
            # A tagged ticker, which is how most roundups name a company.
            ("CAT", "Caterpillar Inc.",
             "Caterpillar (CAT) Ranked Amongst the Worst Picks Within Dow Jones"),
            # Short names: the 4-character floor dropped these, so Aon went
            # unmatched against its own headline.
            ("AON", "Aon plc",
             "Can Rising Healthcare Costs Fuel Aon's Health Solutions Growth?"),
            ("MMM", "3M",
             "3M, Amazon Web Services Collaborate to Accelerate AI Transformation"),
        ):
            assert _names_the_company(title, ticker, name), ticker

    def test_a_lowercased_ticker_that_is_an_english_word_does_not_match(self):
        # KEY, ALL, ON, NOW and IT are ordinary English. Matching them
        # case-insensitively would mark almost every headline as relevant and
        # quietly restore the bug.
        from app.services.scan.attention_service import _names_the_company

        assert not _names_the_company(
            "ChargePoint: 3 Key Takeaways for Long-Term Investors", "KEY", "KeyCorp"
        )
        assert not _names_the_company(
            "Stock Crashes to All-Time Low", "ALL", "Allstate"
        )

    def test_it_prefers_a_naming_headline_over_a_newer_one(self):
        from datetime import datetime, timezone

        from app.services.scan.attention_service import _pick_headline

        entries = [
            {"title": "Why Usana Health Services Stock Zoomed Almost 14% Higher",
             "publisher": "Motley Fool",
             "at": datetime(2026, 12, 9, 1, 25, tzinfo=timezone.utc)},
            {"title": "Hershey lifts its dividend as protein bar deal closes",
             "publisher": "Reuters",
             "at": datetime(2026, 12, 8, 14, 0, tzinfo=timezone.utc)},
        ]
        chosen = _pick_headline(entries, "HSY", "Hershey Company (The)")
        assert "Hershey" in chosen["title"]
        assert chosen["publisher"] == "Reuters"

    def test_it_keeps_the_newest_when_nothing_names_the_company(self):
        # The residual hole, stated as behaviour rather than left implicit. A
        # generic title is real coverage and dropping it would cost the row its
        # quote for no gain — but the wrong one can still be shown.
        from datetime import datetime, timezone

        from app.services.scan.attention_service import _pick_headline

        entries = [
            {"title": "Chip stocks rally as orders accelerate",
             "publisher": "Reuters",
             "at": datetime(2026, 12, 9, 1, 0, tzinfo=timezone.utc)},
            {"title": "S&P 500 is little changed this week",
             "publisher": "WSJ",
             "at": datetime(2026, 12, 8, 1, 0, tzinfo=timezone.utc)},
        ]
        chosen = _pick_headline(entries, "NVDA", "Nvidia")
        assert chosen["title"].startswith("Chip stocks rally")

    def test_a_feed_with_no_titles_yields_no_headline(self):
        from datetime import datetime, timezone

        from app.services.scan.attention_service import _pick_headline

        entries = [{"title": "", "publisher": "x",
                    "at": datetime(2026, 12, 9, tzinfo=timezone.utc)}]
        assert _pick_headline(entries, "NVDA", "Nvidia") is None


class TestTheCausalRuleAfterTheLivePostMortem:
    """
    The six sentences that reached readers on 2026-12-08, and the cost of
    catching them.

    Every one asserted a mechanism and passed the guard, because no single
    substring in CAUSAL_PHRASES matched. The words doing the work — after,
    following, despite, amid, impact on — are ordinary English that appears in
    headlines quoted verbatim, so they count only alongside a market move, and
    only outside quotation marks.
    """

    @pytest.mark.parametrize(
        "text",
        [
            "GuruFocus reported that Vertiv shares fell 8.76% after JPMorgan "
            "lowered its price target to $233 citing doubts about AI capital "
            "expenditure.",
            "Reuters reported that Synopsys shares rose following a Q4 earnings beat.",
            "Barron's reported that Casey's stock rally stalled despite solid earnings.",
            "Simply Wall St. reported on Monster Beverage's earnings beat and its "
            "impact on investors.",
            "Reuters reported that Charter Communications joined a telco rally amid "
            "heated merger buzz.",
            "The company disclosed a sharp decline in its November STAX score amid "
            "investor caution.",
        ],
    )
    def test_the_sentences_that_reached_readers_are_now_caught(self, text):
        assert looks_causal(text)

    @pytest.mark.parametrize(
        "text",
        [
            # A connective with no market move is ordinary prose about events.
            "Reuters reported the resignation of the chief executive after a board review.",
            "The company disclosed a leadership change amid a wider reorganisation.",
            # A move with no connective is the price line, which is fine.
            "Coverage centred on the quarterly results, and the shares were among "
            "the session's most active.",
            # The three real sentences from 2026-12-08 that were sound.
            "MT Newswires reported that Deutsche Bank cut its price target on "
            "LyondellBasell Industries to $60 from $70 while maintaining a Hold rating.",
            "The company disclosed in an 8-K that it amended its credit agreement to "
            "increase revolving commitments by $500 million.",
        ],
    )
    def test_description_is_not_caught_by_the_pair_rule(self, text):
        assert not looks_causal(text)

    def test_a_publishers_causal_headline_may_still_be_quoted(self):
        # The prompt asks for exactly this: attribute the claim, do not state it
        # in your own voice. Applied to the whole string the pair rule rejected
        # 16 of 512 template sentences built from real headlines, every one a
        # properly attributed quotation.
        assert not looks_causal(
            "MT Newswires reported: “Akamai Technologies Shares Rise After HSBC Upgrade”."
        )
        assert not looks_causal(
            "Trefis reported: “Can Autodesk Stock Rally 50% After This Dip?”."
        )

    def test_a_cause_outside_the_quotation_is_still_the_writers_own(self):
        assert looks_causal(
            "MT Newswires reported: “Akamai Technologies Shares Rise After HSBC "
            "Upgrade”, and the shares fell after the downgrade landed."
        )

    def test_an_unclosed_quotation_does_not_hide_a_claim(self):
        # The Synopsys reply hit the token ceiling mid-quote, so its quotation
        # never closed. Stripping balanced pairs only means the text stays.
        assert looks_causal(
            "Reuters reported that Synopsys shares rose following a Q4 earnings "
            "beat, with the CEO describing fiscal 2026 as marking the \"emergence"
        )

    @pytest.mark.parametrize(
        "text",
        [
            "The deal sets up a stronger fourth quarter.",
            "The appointment sets the stage for a turnaround.",
            "The agreement positions the company for the AI build-out.",
            "The company is on track to complete the offering.",
        ],
    )
    def test_the_added_forecasts_are_caught(self, text):
        assert looks_predictive(text)
