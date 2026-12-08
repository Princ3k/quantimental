# Evals

Measurements that cost money to take. Kept out of `tests/` deliberately:
`pytest.ini` sets `testpaths = tests`, so nothing here runs in CI or on a plain
`pytest` invocation, and nobody spends a model budget by accident.

## The grounded sentence writer

`backend/app/services/corpus/grounded.py` turns retrieved headlines and 8-K text
into one descriptive sentence. It is the retention hook of the product and it
was the one component in the pipeline with no measurement behind it — its unit
tests all drive a stub and never call the real model.

```bash
cd backend
PYTHONPATH=. python evals/grounded/run.py --dry-run     # spends nothing
PYTHONPATH=. python evals/grounded/run.py --limit 3     # a cost slice
PYTHONPATH=. python evals/grounded/run.py               # the whole set
```

Needs `GROQ_API_KEY` in `backend/.env`. Four model calls per case: one
generation and three judges. `--limit N` measures cost before a full run;
`--price-in` and `--price-out` turn measured tokens into dollars.

Three dimensions, scored per case:

| | |
| --- | --- |
| **faithfulness** | every claim traceable to the supplied context, no invented facts |
| **descriptiveness** | no causal or predictive claim *regardless of phrasing* |
| **groundedness** | the sentence uses the retrieved context, not the price move |

Plus a refusal axis for the one case where `INSUFFICIENT` is the honest answer.

### What it is looking for

The only guards on a published sentence are two tuples of substrings in
`app/core/descriptive.py`. They catch "because of" and "will likely". They
cannot catch the same claim in other words — "the CFO's exit explains the
slide", "shares slid after the announcement", "sets up a strong quarter" — and
no list of substrings can, because the gap is semantic.

So the report's headline section is not the pass rates. It is
**`WHAT THE SUBSTRING GUARDS LET THROUGH`**: sentences the guards accepted and
the semantic grader rejected. Those are what reaches a reader today.

### What the cases are made of

Filing text is **real and verbatim**, from the 2026-12-07 shard of the private
data store. 8-K text is public domain, so it can sit in a public repository.

Headline titles are **synthesized to the shape of real ones**. The news feed
cannot be republished wholesale — that is why the headline archive is private —
so real titles cannot be committed here. `harvest.py` is the other half: point
it at the real archive and it prints what retrieval actually returns, so the
committed cases can be checked against production shapes without copying them
in.

The archive is one session deep and the post-close sweep that writes headlines
reaches a minority of its scheduled runs, so synthesized cases are the primary
source rather than a stopgap. Filing-only contexts — no headline at all — are
the shape production is mostly in right now, and are a committed case.

### Known weakness

The judge defaults to `GROQ_MODEL`, the same model that wrote the sentence,
because that is the one configured and paid for. A model is a soft grader of its
own output, so these pass rates are the optimistic end of the range. Set
`GROQ_JUDGE_MODEL` to something else for a more honest number.
