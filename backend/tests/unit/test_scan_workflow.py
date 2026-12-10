"""The scan workflow's sweep gating, checked as data rather than by eye.

The post-close sweep writes the attention archive, and that reading cannot be
backfilled from anywhere at any price — so the question "is this run a sweep?"
is the highest-stakes branch in the repository. It is also answered in YAML,
which nothing else here type-checks.

These tests exist because the sweep is declared on several schedules. The cron
list and the list the job matches against have to agree, and a drift between
them fails in the two worst ways available: a run that sweeps when it should
not, or one that silently does not when it should.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[3] / ".github/workflows/unusual-scan.yml"

HOURLY = "13 14-21 * * 1-5"


@pytest.fixture(scope="module")
def workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text())


@pytest.fixture(scope="module")
def crons(workflow) -> list[str]:
    # PyYAML resolves the bare key `on` to the boolean True, so it cannot be
    # looked up by the string "on".
    return [entry["cron"] for entry in workflow[True]["schedule"]]


@pytest.fixture(scope="module")
def is_sweep(workflow) -> str:
    return workflow["jobs"]["publish"]["env"]["IS_SWEEP"]


@pytest.fixture(scope="module")
def matched_schedules(is_sweep) -> list[str]:
    match = re.search(r"fromJSON\('(\[.*?\])'\)", is_sweep, re.S)
    assert match, f"IS_SWEEP no longer matches a JSON list: {is_sweep}"
    return json.loads(match.group(1))


class TestTheSweepSchedules:
    def test_the_matched_list_is_exactly_the_non_hourly_crons(
        self, crons, matched_schedules
    ):
        # The whole point. A sweep cron that nothing matches runs the hourly
        # scan at midnight and calls it a day's work.
        declared = [c for c in crons if c != HOURLY]
        assert sorted(matched_schedules) == sorted(declared)

    def test_the_hourly_schedule_is_not_treated_as_a_sweep(self, matched_schedules):
        # Eight sweeps a day would each take nine minutes and overwrite the
        # same reading. The archive keeps one per session for a reason.
        assert HOURLY not in matched_schedules

    def test_there_is_more_than_one_chance_at_the_sweep(self, matched_schedules):
        # GitHub started 19% of this repository's scheduled runs over the 16
        # trading days to 2026-12-08. One slot is not a schedule, it is a
        # coin toss on data that cannot be re-bought.
        assert len(matched_schedules) >= 2

    def test_no_sweep_is_scheduled_before_the_close(self, matched_schedules):
        # US equities close at 21:00 UTC. A sweep that reads a live session
        # measures a partial day and then blocks the real reading, because
        # _already_swept sees the session as done.
        for schedule in matched_schedules:
            minute, hour = schedule.split()[:2]
            assert int(hour) >= 21, schedule
            if int(hour) == 21:
                assert int(minute) > 0, schedule

    def test_every_sweep_lands_on_the_session_it_measures(self, matched_schedules):
        # Past midnight UTC the run would archive under the following date.
        for schedule in matched_schedules:
            assert int(schedule.split()[1]) <= 23, schedule

    def test_no_schedule_sits_on_the_hour(self, crons):
        # GitHub queues every workflow on the planet at :00 and drops what it
        # cannot start. This is why the minutes are odd.
        for schedule in crons:
            assert int(schedule.split()[0]) != 0, schedule

    def test_the_sweeps_are_spread_out_rather_than_clustered(self, matched_schedules):
        # Backups bunched into the same few minutes share whatever made the
        # first one get dropped.
        minutes = sorted(
            int(s.split()[1]) * 60 + int(s.split()[0]) for s in matched_schedules
        )
        gaps = [b - a for a, b in zip(minutes, minutes[1:])]
        assert all(gap >= 20 for gap in gaps), minutes

    def test_weekends_are_excluded_everywhere(self, crons):
        for schedule in crons:
            assert schedule.split()[4] == "1-5", schedule


class TestTheGatingIsDecidedInOnePlace:
    def test_a_manual_dispatch_can_still_force_a_sweep(self, is_sweep):
        assert "inputs.sweep_attention" in is_sweep

    def test_no_step_compares_a_cron_string_itself(self):
        # Five steps used to each carry their own copy of the comparison.
        # Adding a backup slot meant editing all five, and the failure mode of
        # missing one is silent.
        text = WORKFLOW.read_text()
        assert "github.event.schedule ==" not in text

    def test_every_step_that_branches_on_the_sweep_uses_the_one_variable(
        self, workflow
    ):
        # Derived rather than a pinned count, so adding a gated step does not
        # fail this for the wrong reason.
        gated = [
            step
            for step in workflow["jobs"]["publish"]["steps"]
            if "IS_SWEEP" in str(step.get("if", ""))
        ]
        assert len(gated) >= 5
        text = WORKFLOW.read_text()
        assert text.count("env.IS_SWEEP") == len(gated)

    def test_the_archive_watchdog_runs_on_the_runs_that_are_not_sweeps(
        self, workflow
    ):
        # The subtle half of the design. The sweep's own guards only speak when
        # a sweep runs, so the step that notices a sweep never ran has to be
        # gated the other way — on the hourly scans, which are both the runs
        # that happen after a missed sweep and the likelier ones to land.
        steps = workflow["jobs"]["publish"]["steps"]
        watchdog = [s for s in steps if "falling behind" in s.get("name", "")]
        assert len(watchdog) == 1, [s.get("name") for s in steps]
        assert "env.IS_SWEEP != 'true'" in watchdog[0]["if"]

    def test_the_watchdog_is_the_last_step(self, workflow):
        # Publish first, fail afterwards: the product stays up and GitHub
        # sends the mail it only sends on failure.
        steps = workflow["jobs"]["publish"]["steps"]
        assert "falling behind" in steps[-1].get("name", "")

    def test_the_list_is_written_once(self):
        # A second copy is the drift this is meant to prevent, so the sweep
        # crons must appear exactly twice: the schedule, and the matched list.
        text = WORKFLOW.read_text()
        assert text.count("43 21 * * 1-5") == 2
