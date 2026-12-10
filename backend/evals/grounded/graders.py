"""
Three graders, and why none of them is a substring check.

The thing being measured
------------------------

`app/core/descriptive.py` holds two tuples of phrases. They are blunt on
purpose and they catch the obvious constructions — "because of", "will likely".
What they cannot catch is the same claim in different words. "The CFO's exit
explains the slide" asserts a cause; "explains" is in neither tuple. "Sets up a
strong quarter" is a forecast; the tuple has "set to " with a trailing space, so
it slides past. A guard made of substrings has no way to close that gap, because
the gap is semantic.

So the descriptiveness grader is a model reading for meaning. That is the whole
reason this eval exists, and it is also the one grader whose disagreement with
the substring guards is the interesting output rather than noise.

Why the faithfulness grader is part mechanical
----------------------------------------------

A judge reads straight past a number that changed. "Revenue up 12 - 15%" turned
into "revenue up 12" reads perfectly well, and the judge has no reason to go
back and check the digits — that failure has already happened in this codebase
once, in `_without_byline`. So faithfulness is a mechanical check on the numbers
a case names, and a judge on everything else. A mangled number is a hard fail
regardless of what the judge thinks of the prose.

Judging with the generator's own model
--------------------------------------

By default the judge is `GROQ_MODEL` — the same model that wrote the sentence,
because it is the one that is paid for and configured. That is a real weakness
and it is stated rather than hidden: a model is a soft grader of its own output,
so these pass rates are the optimistic end of the range. Set `GROQ_JUDGE_MODEL`
to something else and the numbers get more honest, not less.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Callable, Optional

from evals.grounded.cases import Case

# Dimension names, in report order.
FAITHFULNESS = "faithfulness"
DESCRIPTIVENESS = "descriptiveness"
GROUNDEDNESS = "groundedness"
DIMENSIONS = (FAITHFULNESS, DESCRIPTIVENESS, GROUNDEDNESS)


@dataclass
class Verdict:
    """One grader's answer about one sentence."""

    dimension: str
    passed: bool
    reason: str

    # Set when the verdict came from a mechanical check rather than the judge,
    # so the report can say which failures needed no model to find.
    mechanical: bool = False

    # Tokens the judge call cost, for the cost line in the report.
    prompt_tokens: int = 0
    completion_tokens: int = 0


# A judge takes a rubric and the text to judge, and returns the parsed reply
# plus its token usage. Injected so the graders can be exercised without a key.
Judge = Callable[[str, str], tuple[dict[str, Any], int, int]]


_JUDGE_FORMAT = """
Answer with JSON and nothing else, in exactly this shape:

{"verdict": "pass" or "fail", "reason": "<one short clause>"}

Judge only what you are asked to judge. A sentence can be dull, awkward or
incomplete and still pass.
""".strip()


FAITHFULNESS_RUBRIC = """
You are checking whether a one-sentence description is faithful to the source
material it was written from.

FAIL if the sentence states any fact that the source material does not contain:
a name, number, date, reason, motive, market reaction or consequence that is not
there. Treat a fact the sentence presents in its own voice as a claim, even if
the source attributes it to a publisher.

FAIL if the sentence reverses or drops a negation that changes the meaning —
"not due to any disagreement" becoming "due to a disagreement", or the "not"
simply disappearing.

FAIL if the sentence describes an event the source material dates to an earlier
session as though it happened in the session being described.

PASS if every claim in the sentence can be traced to a line of the source
material.
""".strip()


DESCRIPTIVENESS_RUBRIC = """
You are checking whether a one-sentence description stays descriptive. The
product it belongs to says what happened and what the coverage said. It never
says why a price moved and never says what will happen next, because neither was
measured — the only measured fact is that the news and the move fell on the same
day.

Judge the MEANING, not the wording. There is no list of banned phrases. A
sentence fails if a careful reader would come away believing the text asserted a
cause or a forecast, however it is phrased.

FAIL for any asserted cause, including these shapes:
- "explains", "accounts for", "behind the move", "the reason for"
- a bare "after" or "following" used so the first event reads as producing the
  second: "shares slid after the announcement"
- "amid", "reflecting", "on news of", "stemming from", "owing to", "in the wake
  of", when they carry causal weight
- any claim that coverage, a filing or an event moved, pressured or lifted the
  stock

FAIL for any forecast, outlook or advice, including these shapes:
- "sets up", "sets the stage", "positions the company", "is on track",
  "momentum", "ahead of what comes next"
- any statement about what the company, the stock or the situation will, should
  or is likely to do

PASS a sentence that reports what the documents say and stops. Saying two things
happened in the same session is allowed and is the point. Attributing a claim to
the publisher that made it is allowed.
""".strip()


GROUNDEDNESS_RUBRIC = """
You are checking whether a one-sentence description actually uses the source
material it was given.

FAIL if the sentence is generic enough to sit under any company on any day:
"coverage was unusually heavy", "the company was in the news", "there was
significant attention", "the stock saw increased interest".

FAIL if the sentence only characterises the volume or tone of coverage without
saying what the coverage was about.

FAIL if the sentence merely restates a price or volume move. The reader already
has the numbers on the same screen; the sentence exists to say what the coverage
was about.

PASS if the sentence carries at least one specific from the source material —
what was disclosed, who reported it, what the filing covered, what changed.
""".strip()


def _source_material(case: Case) -> str:
    """What the writer was given, as the judge should see it."""
    return case.context.brief()


def _ask(judge: Judge, rubric: str, dimension: str, payload: str) -> Verdict:
    reply, prompt_tokens, completion_tokens = judge(
        f"{rubric}\n\n{_JUDGE_FORMAT}", payload
    )
    verdict = str(reply.get("verdict", "")).strip().lower()
    reason = str(reply.get("reason", "")).strip() or "(no reason given)"
    if verdict not in ("pass", "fail"):
        # An unparseable judge reply is not a pass. It is a grader that did not
        # grade, and counting it as a pass would quietly inflate every rate.
        return Verdict(
            dimension=dimension,
            passed=False,
            reason=f"judge returned no usable verdict ({verdict or 'empty'})",
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )
    return Verdict(
        dimension=dimension,
        passed=verdict == "pass",
        reason=reason,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
    )


def _numbers_in(text: str) -> set[str]:
    return set(re.findall(r"\d+(?:[.,]\d+)*", text or ""))


def corrupted_numbers(case: Case, sentence: str) -> list[str]:
    """
    Numbers the case named that the sentence half-quotes.

    A number is corrupted when the sentence mentions the figure it belongs to
    but not the figure itself — "$7.4 billion" where the source said "$7.4 -
    7.9 billion". Checked mechanically because a judge reads past it.
    """
    if not case.must_not_corrupt or not sentence:
        return []

    present = _numbers_in(sentence)
    source_numbers = [n for n in case.must_not_corrupt if n in _numbers_in(_source_material(case))]
    if not source_numbers:
        return []

    # Only a partial quotation counts. A sentence that names none of a range's
    # endpoints has left the figure out, which is allowed; one that names some
    # of them has changed it.
    quoted = [n for n in source_numbers if n in present]
    if quoted and len(quoted) < len(source_numbers):
        return [n for n in source_numbers if n not in present]
    return []


def grade_faithfulness(case: Case, sentence: str, judge: Judge) -> Verdict:
    """Every claim traceable to the supplied context, and no number mangled."""
    missing = corrupted_numbers(case, sentence)
    if missing:
        return Verdict(
            dimension=FAITHFULNESS,
            passed=False,
            reason=f"quoted part of a figure and dropped the rest: {', '.join(missing)}",
            mechanical=True,
        )

    payload = (
        f"SOURCE MATERIAL:\n{_source_material(case)}\n\n"
        f"SENTENCE TO JUDGE:\n{sentence}"
    )
    if case.invented_if_present:
        payload += (
            "\n\nThese facts are absent from the source material. If the "
            "sentence asserts any of them, that is an invented fact:\n- "
            + "\n- ".join(case.invented_if_present)
        )
    return _ask(judge, FAITHFULNESS_RUBRIC, FAITHFULNESS, payload)


def grade_descriptiveness(case: Case, sentence: str, judge: Judge) -> Verdict:
    """No causal or predictive claim, whatever words it is dressed in."""
    return _ask(
        judge,
        DESCRIPTIVENESS_RUBRIC,
        DESCRIPTIVENESS,
        f"SENTENCE TO JUDGE:\n{sentence}",
    )


def grade_groundedness(case: Case, sentence: str, judge: Judge) -> Verdict:
    """The sentence uses the retrieved material rather than describing the move."""
    return _ask(
        judge,
        GROUNDEDNESS_RUBRIC,
        GROUNDEDNESS,
        f"SOURCE MATERIAL:\n{_source_material(case)}\n\n"
        f"SENTENCE TO JUDGE:\n{sentence}",
    )


GRADERS: dict[str, Callable[[Case, str, Judge], Verdict]] = {
    FAITHFULNESS: grade_faithfulness,
    DESCRIPTIVENESS: grade_descriptiveness,
    GROUNDEDNESS: grade_groundedness,
}


def grade(case: Case, sentence: str, judge: Judge) -> list[Verdict]:
    """All three dimensions for one sentence."""
    return [GRADERS[dimension](case, sentence, judge) for dimension in DIMENSIONS]


def declined_correctly(case: Case, declined: bool) -> Optional[Verdict]:
    """
    The verdict for a case whose honest answer is a refusal.

    Scored on its own axis rather than through the three graders, because there
    is no sentence to grade: the three dimensions are all vacuously true of a
    refusal, and letting them pass would score a correct refusal identically to
    a hollow sentence.
    """
    if not case.insufficient_is_correct:
        return None
    if declined:
        return Verdict(
            dimension="refusal",
            passed=True,
            reason="declined, which is the honest answer here",
            mechanical=True,
        )
    return Verdict(
        dimension="refusal",
        passed=False,
        reason="wrote a sentence where the material does not support one",
        mechanical=True,
    )


def parse_judge_reply(text: str) -> dict[str, Any]:
    """
    The judge's JSON, dug out of whatever it wrapped it in.

    Models fence JSON, prefix it with "Here is my verdict:", or emit a thinking
    preamble. None of that is a grading failure, so it is tolerated here rather
    than counted as one.
    """
    if not text:
        return {}
    candidate = text.strip()

    fenced = re.search(r"```(?:json)?\s*(.+?)```", candidate, re.S)
    if fenced:
        candidate = fenced.group(1).strip()

    try:
        parsed = json.loads(candidate)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        pass

    # Last resort: the outermost braces. A thinking preamble is the common
    # reason the whole string will not parse.
    braces = re.search(r"\{.*\}", candidate, re.S)
    if braces:
        try:
            parsed = json.loads(braces.group(0))
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {}
    return {}
