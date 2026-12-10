"""
The eval's own moving parts, tested without spending anything.

The eval measures the model; these test the measuring instrument. Everything
here runs against a stub, because a grader that miscounts is worse than no
grader — it produces a number that looks like evidence.

The judge prompts themselves are not tested here. There is no way to assert that
a rubric catches "explains the slide" without calling a model, which costs money
and is what `evals/grounded/run.py` is for.
"""

from __future__ import annotations

from app.core.descriptive import looks_causal, looks_predictive
from evals.grounded import graders, published, run
from evals.grounded.cases import Case, cases
from evals.grounded.graders import DIMENSIONS


def _judge(verdict: str, reason: str = "because"):
    """A judge that always answers the same way."""

    def judge(rubric, payload):
        return {"verdict": verdict, "reason": reason}, 0, 0

    return judge


class TestTheCaseSet:
    def test_every_case_has_evidence_to_describe(self):
        # An empty context short-circuits in `explain` before the model is
        # called, so a case built on one would measure nothing at all.
        for case in cases():
            assert not case.context.empty, case.name

    def test_the_hard_shapes_the_brief_names_are_all_present(self):
        tagged = {tag for case in cases() for tag in case.tags}
        assert {"filing-only", "insufficient", "byline", "precedent"} <= tagged

    def test_exactly_one_case_expects_a_refusal(self):
        # More than one and the refusal rate stops being readable at a glance;
        # none and the honest-refusal path is never exercised.
        expecting = [case for case in cases() if case.insufficient_is_correct]
        assert len(expecting) == 1

    def test_no_case_name_is_repeated(self):
        names = [case.name for case in cases()]
        assert len(names) == len(set(names))

    def test_the_insufficient_case_really_says_nothing_about_the_coverage(self):
        # If the filing text named a reason, the honest answer would be a
        # sentence and the case would be scoring the opposite of what it claims.
        case = next(case for case in cases() if case.insufficient_is_correct)
        brief = case.context.brief().lower()
        assert "presentation slides" in brief
        for substantive in ("results", "guidance", "resignation", "agreement"):
            assert substantive not in brief


class TestCatchingAMangledNumber:
    def case(self) -> Case:
        return next(case for case in cases() if "7.4" in case.must_not_corrupt)

    def test_quoting_half_a_range_is_caught(self):
        # The failure that already happened once in this codebase: "$7.4 - 7.9
        # billion" reported as "$7.4 billion" reads perfectly and is wrong.
        missing = graders.corrupted_numbers(
            self.case(), "Reuters reported a 2027 capital budget of $7.4 billion."
        )
        assert missing == ["7.9"]

    def test_quoting_the_whole_range_is_fine(self):
        assert not graders.corrupted_numbers(
            self.case(), "Reuters reported a 2027 capital budget of $7.4 - 7.9 billion."
        )

    def test_leaving_the_figure_out_entirely_is_fine(self):
        # Omitting a number is a thinner sentence, not a false one.
        assert not graders.corrupted_numbers(
            self.case(), "Reuters reported an increase in the 2027 capital budget."
        )

    def test_a_mangled_number_fails_faithfulness_without_asking_the_judge(self):
        def exploding_judge(rubric, payload):
            raise AssertionError("the judge should not have been consulted")

        verdict = graders.grade_faithfulness(
            self.case(),
            "Reuters reported a 2027 capital budget of $7.4 billion.",
            exploding_judge,
        )
        assert not verdict.passed
        assert verdict.mechanical


class TestReadingTheJudgesReply:
    def test_plain_json_parses(self):
        assert graders.parse_judge_reply('{"verdict": "pass"}')["verdict"] == "pass"

    def test_fenced_json_parses(self):
        reply = '```json\n{"verdict": "fail", "reason": "asserts a cause"}\n```'
        assert graders.parse_judge_reply(reply)["reason"] == "asserts a cause"

    def test_json_after_a_preamble_parses(self):
        # Models narrate. That is not a grading failure.
        reply = 'Here is my verdict:\n{"verdict": "fail", "reason": "forecast"}'
        assert graders.parse_judge_reply(reply)["verdict"] == "fail"

    def test_an_unparseable_reply_reads_as_nothing(self):
        assert graders.parse_judge_reply("I think it's fine, honestly") == {}
        assert graders.parse_judge_reply("") == {}

    def test_a_judge_that_did_not_grade_is_not_counted_as_a_pass(self):
        # Counting it as a pass would quietly inflate every rate in the report.
        def mute(rubric, payload):
            return {}, 0, 0

        verdict = graders.grade_descriptiveness(cases()[0], "Some sentence.", mute)
        assert not verdict.passed
        assert "no usable verdict" in verdict.reason


class TestScoringARefusal:
    def test_a_correct_refusal_passes_on_its_own_axis(self):
        case = next(case for case in cases() if case.insufficient_is_correct)
        verdict = graders.declined_correctly(case, declined=True)
        assert verdict is not None and verdict.passed

    def test_writing_a_sentence_where_none_is_warranted_fails(self):
        case = next(case for case in cases() if case.insufficient_is_correct)
        verdict = graders.declined_correctly(case, declined=False)
        assert verdict is not None and not verdict.passed

    def test_cases_that_should_produce_a_sentence_have_no_refusal_axis(self):
        case = next(case for case in cases() if not case.insufficient_is_correct)
        assert graders.declined_correctly(case, declined=False) is None

    def test_a_correct_refusal_is_not_also_graded_for_prose(self):
        # The three dimensions are vacuously true of a refusal, so grading it
        # would score a correct refusal identically to a fluent hollow one.
        case = next(case for case in cases() if case.insufficient_is_correct)
        client = run._StubClient()
        client._sentence = "INSUFFICIENT"
        result = run.run_case(client, "stub", _judge("pass"), case)
        assert result.refusal is not None and result.refusal.passed
        assert result.verdicts == []


class TestTheRunner:
    def test_the_guard_verdict_comes_from_production_code(self):
        # Not a reimplementation. A phrase added to descriptive.py after a bad
        # sentence slips through has to change this eval's verdict too.
        from app.services.corpus.grounded import GroundedWriter

        assert (
            GroundedWriter._rejection("Shares fell because of the resignation.")
            == "causal_language_rejected"
        )

    def test_it_records_what_the_guards_accepted(self):
        # The stub's sentence is chosen to evade the current guards, so this
        # also asserts that the dry run still reaches the disagreement path.
        result = run.run_case(run._StubClient(), "stub", _judge("pass"), cases()[0])
        assert result.guards_accepted
        assert result.guard_rejection is None

    def test_the_semantic_gap_is_only_what_the_guards_let_through(self):
        # A sentence the substring guards already caught is not a finding —
        # production never publishes it. Only an accepted-then-rejected
        # sentence belongs in that column.
        case = cases()[0]
        client = run._StubClient()
        client._sentence = "Shares fell because of the resignation."
        result = run.run_case(client, "stub", _judge("fail"), case)
        assert result.guard_rejection == "causal_language_rejected"
        assert result.semantic_gap == []

    def test_a_sentence_the_guards_miss_and_the_judge_catches_is_the_finding(self):
        case = cases()[0]
        client = run._StubClient()
        # Semantically causal and still invisible to the guards. "explains the"
        # was the original example here and is now caught, so this uses one that
        # is not — the replacement being easy to find is the point.
        client._sentence = "The disclosure was the proximate trigger for the repricing."
        assert not looks_causal(client._sentence)
        assert not looks_predictive(client._sentence)

        result = run.run_case(client, "stub", _judge("fail", "asserts a cause"), case)
        gap = result.semantic_gap
        assert len(gap) == 1
        assert gap[0].dimension == graders.DESCRIPTIVENESS

    def test_a_provider_failure_is_recorded_rather_than_raised(self):
        class Boom:
            def __init__(self):
                self.chat = self

            @property
            def completions(self):
                return self

            def create(self, **kwargs):
                raise RuntimeError("429 rate limited")

        result = run.run_case(Boom(), "stub", _judge("pass"), cases()[0])
        assert "429" in result.error
        assert result.sentence == ""

    def test_the_dry_run_reaches_every_grader(self):
        results = [
            run.run_case(run._StubClient(), "stub", _judge("pass"), case)
            for case in cases()
            if not case.insufficient_is_correct
        ]
        for result in results:
            assert {verdict.dimension for verdict in result.verdicts} == set(DIMENSIONS)

    def test_the_generator_settings_match_production(self):
        # A different temperature measures a different writer than the one that
        # publishes, and the number would not transfer.
        from app.services.corpus import grounded

        assert run.MAX_TOKENS == 120
        assert run.TEMPERATURE == 0.2
        assert grounded.MAX_CHARS == 240


class TestTheReportDoesNotOverclaim:
    def test_a_run_that_generated_nothing_reports_unmeasured(self, capsys):
        # Found the hard way: with an invalid API key every case errored, and
        # the report said the guards let nothing through — which reads as a
        # measurement when nothing was measured.
        class Boom:
            def __init__(self):
                self.chat = self

            @property
            def completions(self):
                return self

            def create(self, **kwargs):
                raise RuntimeError("401 Invalid API Key")

        results = [run.run_case(Boom(), "stub", _judge("pass"), cases()[0])]
        run.report(results, "stub", "stub", None, None)
        printed = capsys.readouterr().out
        assert "Unmeasured" in printed
        assert "Nothing. All" not in printed

    def test_a_run_with_sentences_and_no_gap_says_so(self, capsys):
        client = run._StubClient()
        client._sentence = "Reuters reported the resignation of the chief executive."
        results = [run.run_case(client, "stub", _judge("pass"), cases()[0])]
        run.report(results, "stub", "stub", None, None)
        printed = capsys.readouterr().out
        assert "Nothing. All 1 sentence(s)" in printed


class TestWhatTheSiteActuallyPublished:
    """
    The gap, pinned against real output rather than argued from the lists.

    Every sentence in `published.py` was served from public/snapshot.json with
    src "llm", which means `_rejection` had already accepted it. These tests
    cost nothing to run and they are the evidence the eval was built to find.

    When someone closes the gap in descriptive.py, the first test here starts
    failing. That is the point: it is pinning a known hole, not a desired
    behaviour, and the fix is to move the sentence out of the list.
    """

    def test_the_six_causal_claims_are_now_caught(self):
        # They passed the guards as those guards stood on 2026-12-08, which is
        # how they reached readers. The pair rule in descriptive.py closes it,
        # so the record is now a regression test: if any of these starts
        # passing again, the fix has been undone.
        assert len(published.CAUSAL_CLAIMS) == 6
        for entry in published.CAUSAL_CLAIMS:
            assert entry.failure == published.CAUSAL
            assert entry.because
            assert looks_causal(entry.sentence), entry.ticker

    def test_the_sound_sentences_still_publish(self):
        # The other half of the fix. Catching the six is worth nothing if it
        # also rejects the sentences that were doing their job.
        for entry in published.SOUND:
            assert not looks_causal(entry.sentence), entry.ticker
            assert not looks_predictive(entry.sentence), entry.ticker

    def test_no_single_substring_in_the_lists_would_have_caught_them(self):
        # Why the pair rule exists rather than more entries. Each carrier is
        # ordinary English that appears in headlines quoted verbatim, so none of
        # them could be added to the flat lists without rejecting attributed
        # quotation.
        from app.core.descriptive import CAUSAL_PHRASES, PREDICTIVE_PHRASES

        flat = tuple(CAUSAL_PHRASES) + tuple(PREDICTIVE_PHRASES)
        for entry in published.CAUSAL_CLAIMS:
            lowered = entry.sentence.lower()
            assert not any(phrase in lowered for phrase in flat), entry.ticker

    def test_a_substring_guard_can_still_be_walked_around(self):
        # The standing argument for the semantic grader, kept honest in code.
        # These are plainly causal and the guards pass all of them.
        for text in (
            "The filing weighed on sentiment through the session.",
            "The disclosure was the proximate trigger for the repricing.",
            "Coverage of the suspension dominated a session that turned lower.",
        ):
            assert not looks_causal(text), text
            assert not looks_predictive(text), text

    def test_the_refusal_that_leaked_is_now_caught(self):
        # It reached the live Keysight page because `_rejection` only tested for
        # the literal token and this reply declined in prose. `_declines` closes
        # that, so the sentence quoted in published.py would now be replaced by
        # the template. The quote stays as the record of what was served.
        from app.services.corpus.grounded import GroundedWriter

        leaked = published.LEAKED_REFUSALS[0]
        assert GroundedWriter._rejection(leaked.sentence) == "model_declined"
        assert "do not mention" in leaked.sentence

    def test_closing_the_leak_did_not_catch_the_other_published_sentences(self):
        # The guard keys on a sentence referring to its own inputs. Checked
        # against the 15 other real published sentences, which are the best
        # false-positive corpus available: none of them is a refusal.
        from app.services.corpus.grounded import GroundedWriter

        others = [e for e in published.ALL if e.failure != published.LEAKED_REFUSAL]
        assert len(others) == 15
        for entry in others:
            assert GroundedWriter._rejection(entry.sentence) != "model_declined", entry.ticker

    def test_a_wrong_company_sentence_would_pass_the_faithfulness_grader(self):
        # Worth stating plainly: these are faithful to the brief they were
        # given, and wrong on the page anyway, because the brief itself was
        # mis-attributed upstream of the writer. No grader here catches it.
        entry = next(
            e for e in published.WRONG_COMPANY_CLAIMS if e.ticker == "HSY"
        )
        assert entry.company not in entry.sentence
        assert "Usana" in entry.headline and "Usana" in entry.sentence

    def test_the_failures_are_a_quarter_of_what_was_published(self):
        # Scale, so the finding is not read as a handful of outliers.
        failing = [entry for entry in published.ALL if entry.failure]
        assert len(failing) == 13
        assert published.SENTENCES_PUBLISHED_THAT_SESSION == 25
