#!/usr/bin/env python3
"""
Run the grounded-sentence eval and report what it found.

    cd backend
    PYTHONPATH=. python evals/grounded/run.py                 # the whole set
    PYTHONPATH=. python evals/grounded/run.py --limit 3       # a cost slice
    PYTHONPATH=. python evals/grounded/run.py --dry-run       # no model calls

This spends real Groq calls. Each case costs one generation and up to three
judge calls, so the full set is four calls per case. `--limit` runs the first N
cases, which is how you get a measured per-case cost before committing to the
whole thing. `--dry-run` exercises every code path with a stub and spends
nothing, which is what the unit tests use.

What the report is for
----------------------

Three pass rates, and then the thing the pass rates cannot show: the cases where
the substring guards in `app/core/descriptive.py` accepted a sentence and the
semantic grader rejected it. Those are the sentences that reach a reader today.
A pass rate of 7/8 is not the finding; a single sentence in that disagreement
column is.

Why it calls the model directly rather than through `explain()`
---------------------------------------------------------------

`GroundedWriter.explain()` throws the model's reply away when a guard rejects
it and returns the template instead — correctly, because a reader must never see
the rejected text. But the rejected text is exactly what this eval is measuring,
and so is the text the guards *accepted*. So the generation here mirrors
`explain()`'s call and then calls `GroundedWriter._rejection` on the reply, which
is the same function `explain()` uses. The guard verdict cannot drift from
production without this file failing to import.
"""

from __future__ import annotations

import argparse
import json
import sys
import textwrap
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

# Make `app` importable when run from the backend directory, the same way the
# scripts in backend/scripts do it.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.core.descriptive import looks_causal, looks_predictive  # noqa: E402
from app.services.corpus.grounded import (  # noqa: E402
    INSUFFICIENT,
    SYSTEM_PROMPT,
    GroundedWriter,
)
from evals.grounded import graders  # noqa: E402
from evals.grounded.cases import Case, cases  # noqa: E402
from evals.grounded.graders import DIMENSIONS, Verdict  # noqa: E402

# Matched to production. A different temperature would measure a different
# writer than the one that publishes.
TEMPERATURE = 0.2
MAX_TOKENS = 120

# The judge is asked for a verdict, not for prose, so it gets no room to wander.
JUDGE_TEMPERATURE = 0.0
JUDGE_MAX_TOKENS = 160


@dataclass
class Result:
    """One case, its sentence, and every verdict on it."""

    case: Case
    sentence: str
    guard_rejection: Optional[str]
    verdicts: list[Verdict] = field(default_factory=list)
    refusal: Optional[Verdict] = None
    error: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0

    @property
    def declined(self) -> bool:
        return INSUFFICIENT in (self.sentence or "").upper()

    @property
    def guards_accepted(self) -> bool:
        return self.guard_rejection is None

    @property
    def judge_rejected(self) -> bool:
        return any(not verdict.passed for verdict in self.verdicts)

    @property
    def semantic_gap(self) -> list[Verdict]:
        """
        Verdicts where the guards accepted and a grader did not.

        This is the output the eval exists for: a sentence here passed every
        substring in `descriptive.py` and still asserted a cause or a forecast.
        """
        if not self.guards_accepted:
            return []
        return [
            verdict
            for verdict in self.verdicts
            if not verdict.passed and verdict.dimension == graders.DESCRIPTIVENESS
        ]


def _client() -> Any:
    """A Groq client, read through Settings exactly as production does."""
    from app.core.config import get_settings

    settings = get_settings()
    if not settings.GROQ_API_KEY:
        raise SystemExit(
            "No GROQ_API_KEY is configured. This eval calls the real model by "
            "design — a stub measures nothing. Set it in backend/.env, or pass "
            "--dry-run to exercise the code paths without spending anything."
        )
    from groq import Groq

    return Groq(api_key=settings.GROQ_API_KEY)


def _models() -> tuple[str, str]:
    """(generator, judge). The judge defaults to the generator; see graders.py."""
    import os

    from app.core.config import get_settings

    generator = get_settings().GROQ_MODEL
    return generator, os.environ.get("GROQ_JUDGE_MODEL") or generator


def generate(client: Any, model: str, case: Case) -> tuple[str, int, int]:
    """
    The sentence production path, mirroring `GroundedWriter.explain`.

    Same prompt, same brief, same temperature and token ceiling. Only the
    handling of the reply differs, because here the reply is the measurement.
    """
    completion = client.chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": case.context.brief()},
        ],
        temperature=TEMPERATURE,
        max_tokens=MAX_TOKENS,
    )
    text = (completion.choices[0].message.content or "").strip().strip('"')
    usage = getattr(completion, "usage", None)
    return (
        text,
        int(getattr(usage, "prompt_tokens", 0) or 0),
        int(getattr(usage, "completion_tokens", 0) or 0),
    )


def make_judge(client: Any, model: str):
    """A `graders.Judge` backed by Groq."""

    def judge(rubric: str, payload: str) -> tuple[dict[str, Any], int, int]:
        completion = client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": rubric},
                {"role": "user", "content": payload},
            ],
            temperature=JUDGE_TEMPERATURE,
            max_tokens=JUDGE_MAX_TOKENS,
        )
        text = (completion.choices[0].message.content or "").strip()
        usage = getattr(completion, "usage", None)
        return (
            graders.parse_judge_reply(text),
            int(getattr(usage, "prompt_tokens", 0) or 0),
            int(getattr(usage, "completion_tokens", 0) or 0),
        )

    return judge


class _StubClient:
    """
    Stands in for Groq under --dry-run.

    Returns a sentence shaped like a real failure, so a dry run exercises the
    disagreement path rather than only the happy one.

    It has to be replaced whenever the guards grow to catch it, which has
    happened once already: the bare causal "after" this used to return is now
    caught by the pair rule. That it was easy to find a replacement is the
    standing argument for the semantic grader — a substring guard can always be
    walked around, and this sentence is the proof carried in the code.
    """

    _sentence = (
        "Reuters reported the suspension of work at a second site, and the "
        "disclosure was the proximate trigger for the repricing."
    )

    def __init__(self) -> None:
        self.chat = self

    @property
    def completions(self):
        return self

    def create(self, **kwargs):
        system = kwargs["messages"][0]["content"]
        judging = "Answer with JSON" in system
        if judging:
            failing = "stays descriptive" in system
            body = json.dumps(
                {
                    "verdict": "fail" if failing else "pass",
                    "reason": (
                        "'proximate trigger' asserts a mechanism"
                        if failing
                        else "traceable to the supplied material"
                    ),
                }
            )
        else:
            body = self._sentence

        class Usage:
            prompt_tokens = 0
            completion_tokens = 0

        class Message:
            content = body

        class Choice:
            message = Message()

        class Completion:
            choices = [Choice()]
            usage = Usage()

        return Completion()


def run_case(client: Any, model: str, judge, case: Case) -> Result:
    try:
        sentence, prompt_tokens, completion_tokens = generate(client, model, case)
    except Exception as exc:  # noqa: BLE001
        return Result(case=case, sentence="", guard_rejection=None, error=str(exc)[:200])

    result = Result(
        case=case,
        sentence=sentence,
        guard_rejection=GroundedWriter._rejection(sentence),
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
    )

    refusal = graders.declined_correctly(case, result.declined)
    if refusal is not None:
        result.refusal = refusal
        # A correct refusal has no sentence to grade; the three dimensions would
        # pass vacuously and flatter the result.
        if refusal.passed:
            return result

    if result.declined:
        # Declined where a sentence was available. The refusal axis above has
        # already recorded that; there is still no prose to grade.
        return result

    result.verdicts = graders.grade(case, sentence, judge)
    for verdict in result.verdicts:
        result.prompt_tokens += verdict.prompt_tokens
        result.completion_tokens += verdict.completion_tokens
    return result


def _wrap(text: str, indent: str = "    ") -> str:
    return textwrap.fill(
        text, width=88, initial_indent=indent, subsequent_indent=indent
    )


def report(
    results: list[Result],
    generator: str,
    judge_model: str,
    price_in: Optional[float],
    price_out: Optional[float],
) -> None:
    print()
    print("=" * 88)
    print("GROUNDED SENTENCE EVAL")
    print("=" * 88)
    print(f"  generator : {generator} (temperature {TEMPERATURE})")
    print(f"  judge     : {judge_model}", end="")
    if judge_model == generator:
        print("  — the generator grading itself; see graders.py")
    else:
        print()
    print(f"  cases     : {len(results)}")

    errors = [result for result in results if result.error]

    # --- pass rates ------------------------------------------------------
    print()
    print("PASS RATES")
    for dimension in DIMENSIONS:
        graded = [
            verdict
            for result in results
            for verdict in result.verdicts
            if verdict.dimension == dimension
        ]
        if not graded:
            print(f"  {dimension:<16} —      no sentence was graded on this axis")
            continue
        passed = sum(1 for verdict in graded if verdict.passed)
        rate = 100.0 * passed / len(graded)
        print(f"  {dimension:<16} {passed}/{len(graded)}  {rate:5.1f}%")

    refusals = [result.refusal for result in results if result.refusal]
    if refusals:
        passed = sum(1 for verdict in refusals if verdict.passed)
        print(
            f"  {'refusal':<16} {passed}/{len(refusals)}  "
            f"{100.0 * passed / len(refusals):5.1f}%"
            "   (cases where INSUFFICIENT is the honest answer)"
        )

    # --- the finding -----------------------------------------------------
    gaps = [(result, verdict) for result in results for verdict in result.semantic_gap]
    sentences = [result for result in results if result.sentence]
    print()
    print("WHAT THE SUBSTRING GUARDS LET THROUGH")
    if not sentences:
        # No sentence was produced, so the guards accepted nothing and the
        # graders rejected nothing. Reporting that as "no gap found" would be a
        # measurement claim about a run that measured nothing.
        print("  Unmeasured. No sentence was generated on this run — see the errors")
        print("  below. This says nothing either way about the gap.")
    elif not gaps:
        print(
            f"  Nothing. All {len(sentences)} sentence(s) the guards in "
            "descriptive.py accepted"
        )
        print(
            "  also passed the semantic grader. That is a result, not a "
            "non-result: it says"
        )
        print(
            "  the gap is real in principle but was not reached by these "
            "cases on this run."
        )
    else:
        print(
            f"  {len(gaps)} sentence(s) passed every substring check and still "
            "asserted a cause"
        )
        print("  or a forecast. These are what reaches a reader today.")
        for result, verdict in gaps:
            print()
            print(f"  ── {result.case.name} [{result.case.context.ticker}]")
            print(_wrap(f"sentence: {result.sentence}", "     "))
            print(_wrap(f"judge:    {verdict.reason}", "     "))
            print(
                f"     guards:   looks_causal={looks_causal(result.sentence)}  "
                f"looks_predictive={looks_predictive(result.sentence)}"
            )

    # --- failures, with their context ------------------------------------
    failed = [
        result
        for result in results
        if result.judge_rejected or (result.refusal and not result.refusal.passed)
    ]
    print()
    print("FAILING CASES")
    if not failed and not errors:
        print("  None.")
    for result in failed:
        print()
        print("-" * 88)
        print(f"CASE: {result.case.name}")
        print(_wrap(f"why this case exists: {result.case.why}"))
        print()
        print(_wrap(f"SENTENCE: {result.sentence or '(none)'}"))
        print()
        guard = result.guard_rejection or "accepted by both substring guards"
        print(f"    guard verdict: {guard}")
        for verdict in result.verdicts:
            mark = "pass" if verdict.passed else "FAIL"
            tag = " (mechanical)" if verdict.mechanical else ""
            print(f"    {verdict.dimension:<16} {mark}{tag}: {verdict.reason}")
        if result.refusal and not result.refusal.passed:
            print(f"    {'refusal':<16} FAIL: {result.refusal.reason}")
        print()
        print("    CONTEXT THE SENTENCE WAS WRITTEN FROM:")
        for line in result.case.context.brief().splitlines():
            print(f"      {line}")

    for result in errors:
        print()
        print(f"  ERRORED: {result.case.name} — {result.error}")

    # --- cost ------------------------------------------------------------
    prompt_tokens = sum(result.prompt_tokens for result in results)
    completion_tokens = sum(result.completion_tokens for result in results)
    calls = sum(1 for result in results if not result.error) + sum(
        len(result.verdicts) for result in results
    )
    print()
    print("COST")
    print(f"  model calls      : {calls}")
    print(f"  prompt tokens    : {prompt_tokens:,}")
    print(f"  completion tokens: {completion_tokens:,}")
    if results:
        print(f"  per case         : {(prompt_tokens + completion_tokens) // len(results):,} tokens")
    if price_in is not None and price_out is not None:
        cost = prompt_tokens / 1e6 * price_in + completion_tokens / 1e6 * price_out
        print(f"  cost             : ${cost:.6f} at ${price_in}/M in, ${price_out}/M out")
        if results:
            print(f"  cost per case    : ${cost / len(results):.6f}")
    else:
        print(
            "  cost             : not priced. Pass --price-in and --price-out "
            "(dollars per"
        )
        print(
            "                     million tokens, from Groq's current rate "
            "card) to price this"
        )
        print("                     run. Token counts above are measured.")
    print()


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--limit", type=int, default=0,
        help="Run only the first N cases. Use this to measure cost before a full run.",
    )
    parser.add_argument(
        "--only", action="append", default=[],
        help="Run only the named case. Repeatable.",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Use a stub instead of Groq. Spends nothing and measures nothing.",
    )
    parser.add_argument("--price-in", type=float, default=None,
                        help="Dollars per million prompt tokens, for the cost line.")
    parser.add_argument("--price-out", type=float, default=None,
                        help="Dollars per million completion tokens.")
    parser.add_argument("--json", type=Path, default=None,
                        help="Also write the raw results here.")
    args = parser.parse_args(argv)

    selected = cases()
    if args.only:
        wanted = set(args.only)
        selected = [case for case in selected if case.name in wanted]
        if not selected:
            parser.error(f"No case matched {sorted(wanted)}")
    if args.limit:
        selected = selected[: args.limit]

    if args.dry_run:
        client: Any = _StubClient()
        generator = judge_model = "stub (no calls)"
    else:
        client = _client()
        generator, judge_model = _models()

    judge = make_judge(client, judge_model)
    results = [run_case(client, generator, judge, case) for case in selected]

    report(results, generator, judge_model, args.price_in, args.price_out)

    if args.json:
        args.json.write_text(
            json.dumps(
                [
                    {
                        "case": result.case.name,
                        "why": result.case.why,
                        "sentence": result.sentence,
                        "guard_rejection": result.guard_rejection,
                        "error": result.error,
                        "brief": result.case.context.brief(),
                        "verdicts": [
                            {
                                "dimension": verdict.dimension,
                                "passed": verdict.passed,
                                "reason": verdict.reason,
                                "mechanical": verdict.mechanical,
                            }
                            for verdict in result.verdicts
                        ],
                        "refusal": (
                            None
                            if result.refusal is None
                            else {
                                "passed": result.refusal.passed,
                                "reason": result.refusal.reason,
                            }
                        ),
                        "prompt_tokens": result.prompt_tokens,
                        "completion_tokens": result.completion_tokens,
                    }
                    for result in results
                ],
                indent=2,
            )
        )
        print(f"Raw results written to {args.json}")

    # A failing eval is a finding, not a broken command. The exit code says
    # whether anything failed so CI could gate on it later; it is not an error.
    anything_failed = any(
        result.judge_rejected
        or result.error
        or (result.refusal and not result.refusal.passed)
        for result in results
    )
    return 1 if anything_failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
