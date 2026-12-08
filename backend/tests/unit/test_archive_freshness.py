"""The watchdog on the attention archive.

The sweep's own guards only speak when a sweep runs; this one speaks when one
did not. It exists because `coverage_measured_on` sat four sessions stale in
the published snapshot with every run green.

The dates below are real. 2026-11-26 is Thanksgiving and 2026-12-01 is the one
session in the archive's history that genuinely never got a reading — the cases
that distinguish those two are the whole difficulty.
"""

from __future__ import annotations

import json

import pytest

from scripts.check_archive_freshness import (
    FAILED,
    OK,
    check,
    main,
    weekdays_between,
)


def _snapshot(session: str, measured_on: str | None) -> dict:
    return {"as_of": session, "coverage_measured_on": measured_on}


class TestCountingWeekdays:
    def test_consecutive_days_have_nothing_between_them(self):
        assert weekdays_between("2026-12-07", "2026-12-08") == 0

    def test_a_weekend_does_not_count(self):
        # Friday to Monday. The normal state for most of a trading day, and the
        # single most important case not to alarm on.
        assert weekdays_between("2026-12-04", "2026-12-07") == 0

    def test_a_missed_monday_counts_as_one(self):
        # Friday reading, Tuesday session: Monday is unaccounted for.
        assert weekdays_between("2026-12-04", "2026-12-08") == 1

    def test_two_missed_sessions_count_as_two(self):
        assert weekdays_between("2026-12-04", "2026-12-09") == 2

    def test_the_same_day_has_nothing_between_it(self):
        assert weekdays_between("2026-12-07", "2026-12-07") == 0

    def test_a_long_gap_counts_only_weekdays(self):
        # Two full weeks: ten weekdays, of which nine are strictly between.
        assert weekdays_between("2026-11-20", "2026-12-04") == 9


class TestTheHealthyCases:
    def test_a_reading_for_the_current_session_is_silent(self):
        status, message = check(_snapshot("2026-12-07", "2026-12-07"))
        assert status == OK
        assert "::warning::" not in message
        assert "::error::" not in message

    def test_fridays_reading_is_current_on_monday(self):
        # The sweep runs after the close, so for most of a trading day the
        # newest session the archive can speak for is the previous one.
        status, message = check(_snapshot("2026-12-07", "2026-12-04"))
        assert status == OK
        assert "::warning::" not in message

    def test_the_state_is_always_printed_so_it_can_be_grepped(self):
        _, message = check(_snapshot("2026-12-07", "2026-12-04"))
        assert "2026-12-07" in message and "2026-12-04" in message


class TestTheAmbiguousCase:
    """One missing weekday is a holiday or a dropped sweep, and from here they
    are indistinguishable — there is no market calendar in this repository."""

    def test_one_missing_weekday_warns_but_does_not_fail(self):
        status, message = check(_snapshot("2026-12-08", "2026-12-04"))
        assert status == OK
        assert "::warning::" in message
        assert "::error::" not in message

    def test_thanksgiving_does_not_fail_the_build(self):
        # 2026-11-26 is Thanksgiving; the market was shut and no session was
        # published for it. Wednesday's reading, Friday's session.
        status, _ = check(_snapshot("2026-11-27", "2026-11-25"))
        assert status == OK

    def test_the_warning_says_a_holiday_is_the_likely_cause(self):
        # An alarm that cannot say what to do about it is an alarm people
        # learn to ignore.
        _, message = check(_snapshot("2026-12-08", "2026-12-04"))
        assert "holiday" in message.lower()


class TestTheAlarm:
    def test_two_missing_weekdays_fail_the_run(self):
        # US markets do not shut for two consecutive weekdays, so at two the
        # ambiguity is gone. Failing is the point: GitHub only mails on failure.
        status, message = check(_snapshot("2026-12-09", "2026-12-04"))
        assert status == FAILED
        assert "::error::" in message

    def test_the_four_session_gap_that_prompted_this_is_caught(self):
        status, _ = check(_snapshot("2026-12-10", "2026-12-04"))
        assert status == FAILED

    def test_the_error_names_both_dates_and_the_size_of_the_gap(self):
        _, message = check(_snapshot("2026-12-09", "2026-12-04"))
        assert "2026-12-04" in message
        assert "2026-12-09" in message
        assert "2 weekdays behind" in message

    def test_the_error_says_the_readings_cannot_be_recovered(self):
        # Whoever reads this mail has to know it is not a retry-and-forget.
        _, message = check(_snapshot("2026-12-09", "2026-12-04"))
        assert "backfilled" in message.lower()


class TestTheDegenerateCases:
    def test_no_coverage_date_warns_rather_than_failing(self):
        # A fresh archive looks like this, and so does an unreadable data
        # store — the workflow has its own step for the second case.
        status, message = check(_snapshot("2026-12-07", None))
        assert status == OK
        assert "::warning::" in message

    def test_no_session_date_fails(self):
        status, message = check({"coverage_measured_on": "2026-12-04"})
        assert status == FAILED
        assert "::error::" in message

    def test_a_reading_from_the_future_fails_rather_than_reading_as_healthy(self):
        # Nothing should produce this, and computing a negative gap would
        # report it as perfectly fine.
        status, message = check(_snapshot("2026-12-04", "2026-12-07"))
        assert status == FAILED
        assert "after the session" in message


class TestTheEntryPoint:
    def test_it_reads_a_snapshot_from_disk(self, tmp_path, capsys):
        path = tmp_path / "snapshot.json"
        path.write_text(json.dumps(_snapshot("2026-12-07", "2026-12-07")))
        assert main_with(path) == OK
        assert "2026-12-07" in capsys.readouterr().out

    def test_an_unreadable_snapshot_fails_loudly(self, tmp_path, capsys):
        path = tmp_path / "missing.json"
        assert main_with(path) == FAILED
        assert "::error::" in capsys.readouterr().out

    def test_a_corrupt_snapshot_fails_loudly(self, tmp_path, capsys):
        path = tmp_path / "snapshot.json"
        path.write_text("{not json")
        assert main_with(path) == FAILED
        assert "::error::" in capsys.readouterr().out

    def test_the_real_published_snapshot_passes(self):
        # The live file, so a shape change in publish_unusual.py shows up here
        # rather than as a red run.
        from pathlib import Path

        live = Path(__file__).resolve().parents[3] / "public" / "snapshot.json"
        assert check(json.loads(live.read_text()))[0] == OK


def main_with(path) -> int:
    import sys
    from unittest.mock import patch

    with patch.object(sys, "argv", ["check_archive_freshness.py", str(path)]):
        return main()
