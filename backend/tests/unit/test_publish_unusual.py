"""
Tests for the published snapshot's coverage figures.

These exist because of a specific outage. On 2026-09-26 GitHub started the
post-close cron 2h24m late, after the external dispatcher had already swept on
time. The second sweep measured nothing, and the `--attention` branch — unlike
the hourly one — had no fallback, so it published a snapshot with no `v` on any
of 503 rows. Being the last publish before the weekend, that snapshot stayed
live for two days and /ops read `0 / 503` the whole time.

Nothing in the suite touched this script before, which is why a branch with no
fallback looked fine. Two properties are defended here, one per failure:

  * a run that fails to measure coverage must never remove coverage that an
    earlier run measured, and
  * a session the archive already holds must not be measured again, however late
    the trigger that asked for it arrives.
"""

from __future__ import annotations

import json

import pytest

from scripts import publish_unusual as pu

AS_OF = "2026-09-25"

# Nothing recorded for AS_OF yet: the ordinary state of a post-close run, and
# the one in which a sweep is genuinely needed. MSFT's trailing None is a
# ticker that was missed on the most recent day it appeared.
NOT_YET_SWEPT = {
    "dates": ["2026-09-23", "2026-09-24"],
    "velocity": {"AAPL": [7.0, 8.0], "MSFT": [2.0, None]},
}

# AS_OF already measured, for every ticker in the universe.
ALREADY_SWEPT = {
    "dates": ["2026-09-24", AS_OF],
    "velocity": {"AAPL": [7.0, 8.0], "MSFT": [1.0, 2.0], "ZZZ": [9.0, 9.5]},
}

# AS_OF recorded, but only a fraction of it — a sweep the limiter cut off, which
# is the case where measuring again is worth the budget.
SWEPT_PARTIALLY = {
    "dates": ["2026-09-24", AS_OF],
    "velocity": {"AAPL": [7.0, 8.0], "MSFT": [1.0, None], "ZZZ": [9.0, None]},
}


def _rows() -> list[dict]:
    # ZZZ has no history in NOT_YET_SWEPT: it is the case where carrying forward
    # is not possible, and zeroing would be a lie rather than a gap.
    return [
        {"t": "AAPL", "n": "Apple", "c": 1.0},
        {"t": "MSFT", "n": "Microsoft", "c": -0.5},
        {"t": "ZZZ", "n": "Newly Listed", "c": 0.2},
    ]


def _reading(velocity: float) -> dict:
    return {"velocity": velocity, "articles": 10, "span_hours": 24.0}


@pytest.fixture
def published(tmp_path, monkeypatch):
    """Run main() against stubbed inputs and hand back the snapshot it wrote."""

    def _run(
        measured: dict[str, dict],
        archive: dict = NOT_YET_SWEPT,
        flags: tuple[str, ...] = ("--attention",),
        multiple: float = 1.5,
    ):
        out = tmp_path / "unusual.json"
        swept: list[list[str]] = []

        # main() now archives headlines and filing text and writes a grounded
        # sentence. Left alone those default to `backend/data/`, so a test run
        # would deposit shards in the working tree — point them at tmp_path and
        # keep the model out of it, so the template is what is exercised.
        monkeypatch.setattr(pu.headline_archive, "ARCHIVE_DIR", tmp_path / "headlines")
        monkeypatch.setattr(pu.filing_archive, "ARCHIVE_DIR", tmp_path / "filings")
        monkeypatch.setattr(pu.sentence_archive, "ARCHIVE_DIR", tmp_path / "sentences")
        monkeypatch.setattr(pu.grounded.grounded_writer, "_client", False)

        monkeypatch.setattr(pu.sys, "argv", ["publish_unusual.py", str(out), *flags])
        monkeypatch.setattr(pu, "scan", lambda: {
            "available": True,
            "scanned": 3,
            "universe": 3,
            "as_of": AS_OF,
            "generated_at": "2026-09-26T00:08:49+00:00",
            "unusual_count": 0,
            "rising": 0,
            "falling": 0,
            "movers": [],
            "snapshot": _rows(),
        })

        def fake_measure(tickers, on=None, companies=None):
            swept.append(list(tickers))
            return measured

        monkeypatch.setattr(pu, "measure_attention", fake_measure)

        def fake_load(window=None, **kwargs):
            # Truncates like the real one, so a test cannot pass on a shape the
            # script will never actually be handed.
            copy = json.loads(json.dumps(archive))
            if window is not None and len(copy["dates"]) > window:
                copy["dates"] = copy["dates"][-window:]
                for ticker, series in copy["velocity"].items():
                    copy["velocity"][ticker] = series[-window:]
            return copy

        monkeypatch.setattr(pu.attention_archive, "load", fake_load)
        monkeypatch.setattr(
            pu.attention_archive,
            "record",
            lambda m, on=None: json.loads(json.dumps(archive)),
        )
        # The multiple is computed elsewhere and tested there; here it only has
        # to be present so `vx` travels with `v`.
        monkeypatch.setattr(
            pu.attention_archive,
            "attention_multiple",
            lambda archive, ticker, v: multiple,
        )

        assert pu.main() == 0

        snapshot = json.loads((tmp_path / "snapshot.json").read_text())
        return snapshot, {row["t"]: row for row in snapshot["stocks"]}, swept

    return _run


class TestCoverageSurvivesAFailedSweep:
    def test_a_sweep_that_measured_nothing_keeps_the_last_reading(self, published):
        # The regression. Before the fix this published 0 of 3 rows with `v`.
        _, rows, _ = published(measured={})

        assert rows["AAPL"]["v"] == 8.0
        assert rows["MSFT"]["v"] == 2.0

    def test_the_published_count_matches_what_ops_reports(self, published):
        # /ops counts rows carrying `v`, and that count is the alarm that caught
        # the outage. It has to be able to go back to full without a good sweep.
        snapshot, _, _ = published(measured={})

        with_coverage = [r for r in snapshot["stocks"] if r.get("v") is not None]
        assert len(with_coverage) == 2
        assert snapshot["count"] == 3

    def test_a_partial_sweep_fills_only_the_gaps(self, published):
        # measure_attention omits tickers it could not reach rather than zeroing
        # them, so a missing row means "we failed to look" — and today's reading
        # must still win wherever there is one.
        _, rows, _ = published(measured={"AAPL": _reading(20.0)})

        assert rows["AAPL"]["v"] == 20.0
        assert rows["MSFT"]["v"] == 2.0

    def test_a_ticker_with_no_history_is_left_uncovered(self, published):
        # Absent, not zero. A stock nobody has ever measured and a stock nobody
        # is writing about are different facts.
        _, rows, _ = published(measured={})

        assert "v" not in rows["ZZZ"]

    def test_a_complete_sweep_takes_nothing_from_the_archive(self, published):
        # A full sweep's numbers are today's, and nothing older should be able to
        # displace them.
        _, rows, _ = published(
            measured={
                "AAPL": _reading(20.0),
                "MSFT": _reading(30.0),
                "ZZZ": _reading(40.0),
            }
        )

        assert [rows[t]["v"] for t in ("AAPL", "MSFT", "ZZZ")] == [20.0, 30.0, 40.0]

    def test_the_hourly_run_still_carries_coverage_forward(self, published):
        # The branch that always had a fallback must keep it.
        _, rows, _ = published(measured={}, flags=())

        assert rows["AAPL"]["v"] == 8.0
        assert rows["MSFT"]["v"] == 2.0


class TestTheSessionIsSweptOnce:
    def test_a_session_already_in_the_archive_is_not_swept_again(self, published):
        # The second half of the outage: deduplicating on which cron fired cannot
        # catch a cron GitHub starts 2h24m late. Asking the archive can.
        _, _, swept = published(measured={}, archive=ALREADY_SWEPT)

        assert swept == []

    def test_skipping_the_sweep_still_publishes_full_coverage(self, published):
        # The skip has to be invisible in the output — the carry-forward reads
        # this session's own readings back out of the archive.
        snapshot, rows, _ = published(measured={}, archive=ALREADY_SWEPT)

        assert [rows[t]["v"] for t in ("AAPL", "MSFT", "ZZZ")] == [8.0, 2.0, 9.5]
        assert len([r for r in snapshot["stocks"] if r.get("v") is not None]) == 3

    def test_a_session_swept_only_partly_is_swept_again(self, published):
        # A sweep the limiter cut off is exactly when the budget is worth
        # spending twice, so the guard must not lock in a bad reading.
        _, rows, swept = published(
            measured={"AAPL": _reading(20.0), "MSFT": _reading(30.0), "ZZZ": _reading(40.0)},
            archive=SWEPT_PARTIALLY,
        )

        assert swept == [["AAPL", "MSFT", "ZZZ"]]
        assert [rows[t]["v"] for t in ("AAPL", "MSFT", "ZZZ")] == [20.0, 30.0, 40.0]

    def test_an_hourly_run_never_sweeps_whatever_the_archive_holds(self, published):
        _, _, swept = published(measured={}, archive=NOT_YET_SWEPT, flags=())

        assert swept == []


class TestTheMeasuredCountIsPublished:
    """
    The snapshot has to say how much of a session a sweep actually reached.

    Without it the two cases are indistinguishable from outside: a sweep that
    measured all 503 and a sweep that measured 300 both publish a snapshot with
    `v` on ~503 rows, because the carry-forward fills the rest from the archive.
    That is the whole reason a half-reaching sweep went unnoticed.
    """

    def test_a_complete_sweep_publishes_its_count_and_session(self, published):
        snapshot, _, _ = published(
            measured={
                "AAPL": _reading(20.0),
                "MSFT": _reading(30.0),
                "ZZZ": _reading(40.0),
            },
            archive=ALREADY_SWEPT,
        )

        assert snapshot["coverage_measured"] == 3
        assert snapshot["coverage_measured_on"] == AS_OF

    def test_a_partial_session_publishes_the_smaller_count(self, published):
        # SWEPT_PARTIALLY holds AS_OF with one of three tickers measured. The
        # count has to show 1, not the 3 that `v` will report once the
        # carry-forward has done its work.
        snapshot, rows, _ = published(measured={}, archive=SWEPT_PARTIALLY)

        assert snapshot["coverage_measured"] == 1
        with_v = len([r for r in snapshot["stocks"] if r.get("v") is not None])
        assert with_v == 3, "carry-forward should still fill the rows"

    def test_the_two_counts_disagree_and_that_is_the_point(self, published):
        # Stated as its own test because the gap between them is the signal.
        snapshot, _, _ = published(measured={}, archive=SWEPT_PARTIALLY)

        assert snapshot["coverage_measured"] == 1
        assert snapshot["count"] == 3

    def test_an_unmeasured_session_names_the_one_it_can_speak_for(self, published):
        # For most of a trading day the sweep has not run, so the newest measured
        # session is the previous one. Reporting the date alongside the count is
        # what stops the page reading that normal state as a fault.
        snapshot, _, _ = published(measured={}, archive=NOT_YET_SWEPT)

        assert snapshot["as_of"] == AS_OF
        assert snapshot["coverage_measured_on"] == "2026-09-24"
        assert snapshot["coverage_measured"] == 1

    def test_an_unreadable_archive_publishes_nothing_rather_than_zero(self, published):
        # Zero would read as "the sweep measured nothing", which is a different
        # and much louder claim than "we could not find out".
        snapshot, _, _ = published(measured={}, archive={"dates": [], "velocity": {}})

        assert snapshot["coverage_measured"] is None
        assert snapshot["coverage_measured_on"] is None


class TestTheSessionCountDiscountsEmptyDays:
    """
    Built against a real archive on disk rather than a stub.

    The stub in this file encodes what I believed the archive's shape to be, and
    believing it is how `coverage_measured` was read as a bug in the counter for
    a week while it was correctly reporting a dead sweep. These tests use
    attention_archive itself, so they fail if that belief is wrong.
    """

    @pytest.fixture
    def real_archive(self, tmp_path, monkeypatch):
        from app.services.scan import attention_archive as archive_mod

        path = tmp_path / "attention-history.json"
        # Capture the real `load` before replacing it: the patched attribute is
        # the same object record() reaches for internally, so a replacement that
        # called archive_mod.load would call itself.
        real_load = archive_mod.load

        def load_from_tmp(p=None, window=None):
            return real_load(path=p if p is not None else path, window=window)

        monkeypatch.setattr(archive_mod, "load", load_from_tmp)
        return path, archive_mod

    def test_a_day_with_no_readings_is_not_counted(self, real_archive):
        path, archive_mod = real_archive
        r = lambda v: {"velocity": v, "articles": 10, "span_hours": 24.0}

        archive_mod.record({"AAPL": r(5.0)}, on="2026-10-07", path=path)
        archive_mod.record({"AAPL": r(6.0)}, on="2026-10-08", path=path)
        assert pu._archive_days() == 2

        # Written by hand: record() now refuses these, but five are already in
        # the real archive and the published count has to discount them.
        shard = path.parent / "attention-2026.json"
        payload = json.loads(shard.read_text())
        payload["dates"].append("2026-10-09")
        payload["velocity"]["AAPL"].append(None)
        shard.write_text(json.dumps(payload))

        assert pu._archive_days() == 2, "the empty day must not count"

    def test_a_day_one_ticker_reached_still_counts(self, real_archive):
        path, archive_mod = real_archive
        r = lambda v: {"velocity": v, "articles": 10, "span_hours": 24.0}

        archive_mod.record({"AAPL": r(5.0), "MSFT": r(3.0)}, on="2026-10-07", path=path)
        archive_mod.record({"MSFT": r(4.0)}, on="2026-10-08", path=path)

        assert pu._archive_days() == 2

    def test_sessions_from_a_superseded_source_are_not_counted(self, real_archive):
        # This number exists to say how close `vx` is, and a baseline will not
        # use a reading the current news source did not take. Counting those
        # days would put the site back where it was last week: a progress
        # figure reaching 20 while `vx` never arrives, which reads as a bug in
        # `vx` rather than in the count.
        path, archive_mod = real_archive
        r = lambda v: {"velocity": v, "articles": 10, "span_hours": 24.0}

        for day in ("2026-09-28", "2026-09-29", "2026-09-30"):
            archive_mod.record({"AAPL": r(5.0)}, on=day, path=path)
        archive_mod.record({"AAPL": r(8.0)}, on="2026-10-07", path=path)

        assert pu._archive_days() == 1


class TestHeadlinesReachTheSnapshot:
    """
    The headline layer, and the one property that matters about it.

    Coverage is measured once, after the close; the other seven scans of the
    day carry it forward. Headlines have to survive the same way or they
    appear at 21:43 and are gone by 14:13 the next afternoon.

    And they are attached regardless of `vx`, because the stocks the multiple
    is blind to are the ones a reader most needs them for. NVDA's baseline is
    the 240/day ceiling, so its maximum possible multiple is 1.00x: on the day
    its CEO resigned it published `vx 0.7`.
    """

    @staticmethod
    def _rows():
        return [
            {"t": "NVDA", "v": 169.48, "vx": 0.7},
            {"t": "AMD", "v": 211.07, "vx": 3.5},
            {"t": "KO", "v": 12.0, "vx": 1.0},
        ]

    def test_a_scan_that_did_not_sweep_still_publishes_headlines(
        self, tmp_path, monkeypatch
    ):
        store = tmp_path / "headlines.json"
        store.write_text(json.dumps({
            "as_of": "2026-11-13",
            "headlines": {
                "NVDA": {
                    "title": "Jensen Huang resigns as Nvidia CEO",
                    "publisher": "Reuters",
                    "at": "2026-11-12T21:04:00+00:00",
                },
            },
        }))
        monkeypatch.setattr(pu.headline_store, "STORE_PATH", store)

        rows = self._rows()
        pu._attach_headlines(rows)

        nvda = next(r for r in rows if r["t"] == "NVDA")
        assert nvda["nw"]["h"] == "Jensen Huang resigns as Nvidia CEO"
        assert nvda["nw"]["src"] == "Reuters"

    def test_an_unflaggable_stock_is_not_skipped(self, tmp_path, monkeypatch):
        # The whole point. NVDA cannot reach 3.0x and reads below its own
        # normal here; gating headlines on the flag would withhold them from
        # exactly the case the flag cannot see.
        store = tmp_path / "headlines.json"
        store.write_text(json.dumps({
            "as_of": "2026-11-13",
            "headlines": {
                "NVDA": {"title": "CEO resigns", "publisher": "Reuters", "at": "x"},
                "AMD": {"title": "Chip demand rises", "publisher": "CNBC", "at": "y"},
            },
        }))
        monkeypatch.setattr(pu.headline_store, "STORE_PATH", store)

        rows = self._rows()
        pu._attach_headlines(rows)

        assert next(r for r in rows if r["t"] == "NVDA").get("nw") is not None
        assert next(r for r in rows if r["t"] == "AMD").get("nw") is not None
        # Nothing stored for KO, so nothing claimed about KO.
        assert "nw" not in next(r for r in rows if r["t"] == "KO")

    def test_a_missing_store_leaves_the_snapshot_otherwise_intact(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(pu.headline_store, "STORE_PATH", tmp_path / "gone.json")

        rows = self._rows()
        pu._attach_headlines(rows)

        assert all("nw" not in row for row in rows)
        assert [row["v"] for row in rows] == [169.48, 211.07, 12.0]


class TestSentencesReachTheSnapshot:
    """
    The retrieval-grounded sentence: which rows get one, and what stops one.

    The selection rule is the part worth pinning down. A sentence for every
    ticker every evening is 503 model calls to say "ordinary day" 480 times,
    and the free tier it runs on would not take it — so it is spent only where
    the site already tells a reader something was unusual.
    """

    @staticmethod
    def _rows() -> list[dict]:
        return [
            # Moved unusually: 3.1x its typical day.
            {"t": "NVDA", "x": 3.1, "vx": None},
            # Covered unusually: 4.0x its own baseline.
            {"t": "AMD", "x": 0.4, "vx": 4.0},
            # Neither. An ordinary day for an ordinary stock.
            {"t": "KO", "x": 0.3, "vx": 1.1},
        ]

    @pytest.fixture
    def archive(self, tmp_path, monkeypatch):
        """A corpus holding one headline for each of the three stocks."""
        headlines = tmp_path / "headlines"
        filings = tmp_path / "filings"
        monkeypatch.setattr(pu.headline_archive, "ARCHIVE_DIR", headlines)
        monkeypatch.setattr(pu.filing_archive, "ARCHIVE_DIR", filings)
        monkeypatch.setattr(pu.sentence_archive, "ARCHIVE_DIR", tmp_path / "sentences")

        pu.headline_archive.append(
            {
                "NVDA": {"title": "Nvidia CEO resigns", "publisher": "Reuters", "at": ""},
                "AMD": {"title": "AMD lifts chip guidance", "publisher": "CNBC", "at": ""},
                "KO": {"title": "Coca-Cola names a new CFO", "publisher": "WSJ", "at": ""},
            },
            "2026-12-01",
            headlines,
        )
        # A filing behind the two notable rows. Without one the template says
        # only what `nw` already quotes verbatim, and the row is left alone —
        # which is its own test below.
        pu.filing_archive.append(
            {
                "NVDA": {
                    "items": ["5.02"],
                    "phrase": "a change among its officers",
                    "text": "Item 5.02. The Board accepted a resignation.",
                },
                "AMD": {
                    "items": ["2.02"],
                    "phrase": "its quarterly results",
                    "text": "Item 2.02. Results for the quarter ended September 30.",
                },
            },
            "2026-12-01",
            filings,
        )
        return headlines, filings

    @pytest.fixture(autouse=True)
    def no_model(self, monkeypatch):
        """No Groq in the tests — the template is the path under test."""
        monkeypatch.setattr(pu.grounded.grounded_writer, "_client", False)

    def test_an_unusual_move_gets_a_sentence(self, archive):
        rows = self._rows()
        pu._attach_explanations(rows, "2026-12-01", generate=True)

        nvda = next(row for row in rows if row["t"] == "NVDA")
        assert "Nvidia CEO resigns" in nvda["y"]["s"]
        assert nvda["y"]["src"] == "template"

    def test_unusual_coverage_gets_one_too(self, archive):
        # A stock that barely moved but is being written about three times as
        # much as normal is exactly a row a reader wants explained.
        rows = self._rows()
        pu._attach_explanations(rows, "2026-12-01", generate=True)

        assert "AMD lifts chip guidance" in next(r for r in rows if r["t"] == "AMD")["y"]["s"]

    def test_a_template_repeating_only_the_headline_is_skipped(
        self, tmp_path, monkeypatch
    ):
        # `nw` already shows the reader that headline, verbatim, on the line
        # above. Two renderings of one headline is not a description.
        monkeypatch.setattr(pu.headline_archive, "ARCHIVE_DIR", tmp_path / "h")
        monkeypatch.setattr(pu.filing_archive, "ARCHIVE_DIR", tmp_path / "f")
        monkeypatch.setattr(pu.sentence_archive, "ARCHIVE_DIR", tmp_path / "s")
        pu.headline_archive.append(
            {"NVDA": {"title": "Nvidia CEO resigns", "publisher": "Reuters", "at": ""}},
            "2026-12-01",
            tmp_path / "h",
        )

        rows = [{"t": "NVDA", "x": 3.1, "vx": None}]
        pu._attach_explanations(rows, "2026-12-01", generate=True)

        assert "y" not in rows[0]

    def test_the_model_s_sentence_is_kept_with_no_filing_behind_it(
        self, tmp_path, monkeypatch
    ):
        # The model characterises rather than repeats, so it earns its line even
        # when a headline is all the evidence there is.
        monkeypatch.setattr(pu.headline_archive, "ARCHIVE_DIR", tmp_path / "h")
        monkeypatch.setattr(pu.filing_archive, "ARCHIVE_DIR", tmp_path / "f")
        monkeypatch.setattr(pu.sentence_archive, "ARCHIVE_DIR", tmp_path / "s")
        pu.headline_archive.append(
            {"NVDA": {"title": "Nvidia CEO resigns", "publisher": "Reuters", "at": ""}},
            "2026-12-01",
            tmp_path / "h",
        )
        monkeypatch.setattr(
            pu.grounded.grounded_writer,
            "explain",
            lambda context: {"text": "Reuters reported a change of chief executive.",
                             "source": "llm"},
        )

        rows = [{"t": "NVDA", "x": 3.1, "vx": None}]
        pu._attach_explanations(rows, "2026-12-01", generate=True)

        assert rows[0]["y"]["src"] == "llm"

    def test_an_ordinary_row_is_left_alone(self, archive):
        rows = self._rows()
        pu._attach_explanations(rows, "2026-12-01", generate=True)

        assert "y" not in next(row for row in rows if row["t"] == "KO")

    def test_a_stock_with_nothing_archived_gets_nothing(self, tmp_path, monkeypatch):
        # Not an empty sentence, and not a sentence with nothing behind it.
        monkeypatch.setattr(pu.headline_archive, "ARCHIVE_DIR", tmp_path / "h")
        monkeypatch.setattr(pu.filing_archive, "ARCHIVE_DIR", tmp_path / "f")

        rows = self._rows()
        pu._attach_explanations(rows, "2026-12-01", generate=True)

        assert all("y" not in row for row in rows)

    def test_no_session_date_means_no_sentences(self, archive):
        rows = self._rows()
        pu._attach_explanations(rows, None, generate=True)

        assert all("y" not in row for row in rows)

    def test_a_failure_on_one_row_does_not_cost_the_others(self, archive, monkeypatch):
        real = pu.grounded.grounded_writer.explain

        def explode_on_nvda(context):
            if context.ticker == "NVDA":
                raise RuntimeError("the writer fell over")
            return real(context)

        monkeypatch.setattr(pu.grounded.grounded_writer, "explain", explode_on_nvda)

        rows = self._rows()
        pu._attach_explanations(rows, "2026-12-01", generate=True)

        assert "y" not in next(row for row in rows if row["t"] == "NVDA")
        assert "y" in next(row for row in rows if row["t"] == "AMD")

    def test_an_unindexable_corpus_still_produces_sentences(self, archive, monkeypatch):
        # The index only powers the precedent search. Losing it costs context,
        # never the description itself.
        def boom(*args, **kwargs):
            raise RuntimeError("cannot index")

        monkeypatch.setattr(pu.search, "build", boom)

        rows = self._rows()
        pu._attach_explanations(rows, "2026-12-01", generate=True)

        assert "y" in next(row for row in rows if row["t"] == "NVDA")

    def test_the_schema_documents_the_field(self, published):
        snapshot = published({})[0]
        assert "y" in snapshot["fields"]
        assert "never its effect on the price" in snapshot["fields"]["y"]


class TestSentencesAreWrittenOnceAndCarriedForward:
    """
    The sweep writes; the seven scans that follow read.

    Regenerating hourly would spend eight times the model calls on a corpus that
    has not changed, and — the model not being deterministic — would reword the
    same facts on every refresh, which reads as the site changing its mind.
    """

    @staticmethod
    def _rows() -> list[dict]:
        return [
            {"t": "NVDA", "x": 3.1, "vx": None},
            {"t": "KO", "x": 0.3, "vx": 1.1},
        ]

    @pytest.fixture
    def archive(self, tmp_path, monkeypatch):
        monkeypatch.setattr(pu.headline_archive, "ARCHIVE_DIR", tmp_path / "headlines")
        monkeypatch.setattr(pu.filing_archive, "ARCHIVE_DIR", tmp_path / "filings")
        monkeypatch.setattr(pu.sentence_archive, "ARCHIVE_DIR", tmp_path / "sentences")
        monkeypatch.setattr(pu.grounded.grounded_writer, "_client", False)
        pu.headline_archive.append(
            {"NVDA": {"title": "Nvidia CEO resigns", "publisher": "Reuters", "at": ""}},
            "2026-12-01",
            tmp_path / "headlines",
        )
        pu.filing_archive.append(
            {"NVDA": {"items": ["5.02"], "phrase": "a change among its officers",
                      "text": "Item 5.02. The Board accepted a resignation."}},
            "2026-12-01",
            tmp_path / "filings",
        )
        return tmp_path

    def test_the_sweep_archives_what_it_wrote(self, archive):
        rows = self._rows()
        pu._attach_explanations(rows, "2026-12-01", generate=True)

        stored = pu.sentence_archive.read_day("2026-12-01")
        assert "Nvidia CEO resigns" in stored["NVDA"]["s"]
        assert stored["NVDA"]["src"] == "template"

    def test_a_later_scan_reads_rather_than_regenerates(self, archive, monkeypatch):
        pu._attach_explanations(self._rows(), "2026-12-01", generate=True)

        # Any generation on the hourly path is the bug this prevents.
        def explode(context):
            raise AssertionError("regenerated on a non-sweep run")

        monkeypatch.setattr(pu.grounded.grounded_writer, "explain", explode)

        rows = self._rows()
        pu._attach_explanations(rows, "2026-12-01", generate=False)

        assert "Nvidia CEO resigns" in next(r for r in rows if r["t"] == "NVDA")["y"]["s"]

    def test_the_sentence_survives_into_the_next_session(self, archive):
        # Written after Tuesday's close, still on the row during Wednesday —
        # otherwise it appears at 21:43 and is gone by breakfast.
        pu._attach_explanations(self._rows(), "2026-12-01", generate=True)

        rows = self._rows()
        pu._attach_explanations(rows, "2026-12-02", generate=False)

        assert "y" in next(r for r in rows if r["t"] == "NVDA")

    def test_a_sentence_is_not_carried_onto_a_row_that_is_no_longer_notable(
        self, archive
    ):
        # A description of a 3x move yesterday, left on a flat row today, reads
        # as today's.
        pu._attach_explanations(self._rows(), "2026-12-01", generate=True)

        rows = [{"t": "NVDA", "x": 0.4, "vx": 1.0}]
        pu._attach_explanations(rows, "2026-12-02", generate=False)

        assert "y" not in rows[0]

    def test_an_empty_archive_carries_nothing(self, archive):
        rows = self._rows()
        pu._attach_explanations(rows, "2026-12-01", generate=False)

        assert all("y" not in row for row in rows)


class TestTheSentenceSurvivesTheWholePublish:
    """
    main() end to end: a populated corpus reaches snapshot.json as a sentence.

    The pieces are tested apart from each other above. This is the one that
    would have caught the wiring being right and the call never being made.
    """

    def test_a_notable_row_carries_its_sentence_into_the_file(
        self, published, tmp_path, monkeypatch
    ):
        # The fixture points the archives at tmp_path and runs main(); seed the
        # corpus at those paths first.
        monkeypatch.setattr(pu.headline_archive, "ARCHIVE_DIR", tmp_path / "headlines")
        monkeypatch.setattr(pu.filing_archive, "ARCHIVE_DIR", tmp_path / "filings")
        pu.headline_archive.append(
            {"AAPL": {"title": "Apple names a new finance chief", "publisher": "WSJ",
                      "at": ""}},
            AS_OF,
            tmp_path / "headlines",
        )
        pu.filing_archive.append(
            {"AAPL": {"items": ["5.02"], "phrase": "a change among its officers",
                      "text": "Item 5.02. The registrant appointed a new officer."}},
            AS_OF,
            tmp_path / "filings",
        )

        # 4.0x its own baseline puts AAPL over the attention threshold, which is
        # what makes it a row worth explaining.
        snapshot, by_ticker, _ = published({"AAPL": _reading(8.0)}, multiple=4.0)

        assert "Apple names a new finance chief" in by_ticker["AAPL"]["y"]["s"]
        assert by_ticker["AAPL"]["y"]["src"] == "template"
        # And the rows that were not notable say nothing.
        assert "y" not in by_ticker["ZZZ"]

    def test_the_sweep_leaves_the_corpus_behind_for_tomorrow(
        self, published, tmp_path, monkeypatch
    ):
        # The headline archive is the point of the whole exercise: a sweep that
        # publishes but archives nothing loses that session permanently, because
        # nobody sells historical headlines after the fact.
        monkeypatch.setattr(pu.headline_archive, "ARCHIVE_DIR", tmp_path / "headlines")

        reading = dict(_reading(8.0))
        reading["headline"] = {
            "title": "Apple names a new finance chief",
            "publisher": "WSJ",
            "at": "2026-09-25T20:00:00+00:00",
        }
        published({"AAPL": reading})

        assert pu.headline_archive.days(tmp_path / "headlines") == [AS_OF]
        stored = pu.headline_archive.read_day(AS_OF, tmp_path / "headlines")
        assert stored["AAPL"]["title"] == "Apple names a new finance chief"

    def test_a_sweep_that_found_no_headlines_archives_no_session(
        self, published, tmp_path, monkeypatch
    ):
        # An empty shard would be indistinguishable later from a day the whole
        # market went quiet, which has never happened.
        monkeypatch.setattr(pu.headline_archive, "ARCHIVE_DIR", tmp_path / "headlines")

        published({"AAPL": _reading(8.0)})

        assert pu.headline_archive.days(tmp_path / "headlines") == []
