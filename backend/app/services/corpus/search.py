"""
Ranked search over the archived text. BM25, in memory, no index on disk.

Why not embeddings
------------------

The corpus is headlines — eight to fifteen words, heavy with proper nouns and
tickers. Lexical matching is what actually discriminates there: a reader looking
for the last time a chief executive left wants documents containing "resigns"
and "chief executive", and the dense-retrieval advantage on short keyword-like
text is small to negative. Embeddings would also mean a model to download, a
vector to store for every one of ~180,000 documents a year, and an index whose
staleness is a new failure mode. None of that buys anything here.

If the filing text grows into the long-form half of the corpus and paragraph
paraphrase starts to matter, revisit it then, with a measurement.

Why nothing is persisted
------------------------

Building from the shards takes a couple of seconds for a year of archive, and
the only caller is a nightly job that is already reading the same directory.
A persisted index would save those seconds and add the question "is this index
current", which is a worse trade. Build, use, discard.

Why it runs in the Action and not the API
-----------------------------------------

The corpus is private — see headline_archive — and the API container never has
it. Retrieval happens where the data lives: in the scheduled job, which puts a
finished sentence into the published snapshot. That also means not one byte of
this is on the critical path of somebody opening a page.
"""

from __future__ import annotations

import logging
import math
import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Iterable, Optional

from app.services.corpus import filing_archive, headline_archive

logger = logging.getLogger(__name__)

K1 = 1.5
B = 0.75

_WORD = re.compile(r"[a-z0-9']+")

# Words that appear in a large fraction of financial headlines and carry no
# discriminating power. BM25's idf already discounts common terms; dropping
# these keeps the postings smaller and stops a two-word query from being
# dominated by its filler.
STOPWORDS = frozenset(
    """
    a about after against all also an and any are as at be because been before
    being below between both but by can did do does doing down during each few
    for from further had has have having he her here hers him his how i if in
    into is it its itself just me might more most must my no nor not now of off
    on once only or other our out over own s same she should so some such t than
    that the their them then there these they this those through to too under
    until up very was we were what when where which while who whom why will with
    would you your
    inc corp co ltd plc says said report reports update stock stocks share shares
    """.split()
)

# A term shorter than this is noise once stopwords are gone — initials, stray
# letters from a split hyphenation.
MIN_TERM_CHARS = 2


def tokenize(text: str) -> list[str]:
    """Lowercase alphanumeric terms, stopwords and one-character tokens dropped."""
    return [
        term
        for term in _WORD.findall((text or "").lower())
        if len(term) >= MIN_TERM_CHARS and term not in STOPWORDS
    ]


@dataclass
class Document:
    """One archived piece of text, with enough context to cite it."""

    day: str
    ticker: str
    kind: str  # "headline" | "filing"
    text: str
    publisher: str = ""
    url: str = ""

    def cite(self) -> str:
        where = self.publisher or ("SEC filing" if self.kind == "filing" else "")
        return f"{self.day} {self.ticker}" + (f" ({where})" if where else "")


@dataclass
class Hit:
    document: Document
    score: float


@dataclass
class Index:
    """An in-memory BM25 index over a set of documents."""

    documents: list[Document] = field(default_factory=list)
    _postings: dict[str, list[tuple[int, int]]] = field(default_factory=dict)
    _lengths: list[int] = field(default_factory=list)
    _avgdl: float = 0.0

    def __len__(self) -> int:
        return len(self.documents)

    @classmethod
    def of(cls, documents: Iterable[Document]) -> "Index":
        index = cls()
        postings: dict[str, list[tuple[int, int]]] = defaultdict(list)

        for document in documents:
            terms = tokenize(document.text)
            if not terms:
                continue
            doc_id = len(index.documents)
            index.documents.append(document)
            index._lengths.append(len(terms))

            counts: dict[str, int] = defaultdict(int)
            for term in terms:
                counts[term] += 1
            for term, count in counts.items():
                postings[term].append((doc_id, count))

        index._postings = dict(postings)
        index._avgdl = (
            sum(index._lengths) / len(index._lengths) if index._lengths else 0.0
        )
        return index

    def search(
        self,
        query: str,
        limit: int = 5,
        ticker: Optional[str] = None,
        before: Optional[str] = None,
        kinds: Optional[Iterable[str]] = None,
    ) -> list[Hit]:
        """
        The best-scoring documents for a query.

        `before` excludes the session being explained and everything after it,
        which matters more than it looks: without it the top hit for "what is
        this about" is always the document the query was built from, scored
        against itself.
        """
        terms = set(tokenize(query))
        if not terms or not self.documents:
            return []

        wanted = set(kinds) if kinds else None
        total = len(self.documents)
        scores: dict[int, float] = defaultdict(float)

        for term in terms:
            postings = self._postings.get(term)
            if not postings:
                continue
            idf = math.log(1 + (total - len(postings) + 0.5) / (len(postings) + 0.5))
            for doc_id, freq in postings:
                length = self._lengths[doc_id]
                denominator = freq + K1 * (1 - B + B * length / (self._avgdl or 1.0))
                scores[doc_id] += idf * (freq * (K1 + 1)) / denominator

        hits: list[Hit] = []
        for doc_id, score in scores.items():
            document = self.documents[doc_id]
            if ticker and document.ticker != ticker:
                continue
            if before and document.day >= before:
                continue
            if wanted and document.kind not in wanted:
                continue
            hits.append(Hit(document=document, score=score))

        hits.sort(key=lambda hit: (-hit.score, hit.document.day))
        return hits[:limit]


def documents(
    since: Optional[str] = None,
    headline_dir=None,
    filing_dir=None,
) -> list[Document]:
    """Every archived document, headlines and filing text alike."""
    out: list[Document] = []

    for day, ticker, entry in headline_archive.walk(headline_dir, since=since):
        out.append(
            Document(
                day=day,
                ticker=ticker,
                kind="headline",
                text=entry.get("title") or "",
                publisher=entry.get("publisher") or "",
            )
        )

    for day, ticker, entry in filing_archive.walk(filing_dir, since=since):
        text = entry.get("text") or entry.get("phrase") or ""
        if not text:
            continue
        out.append(
            Document(
                day=day,
                ticker=ticker,
                kind="filing",
                text=text,
                url=entry.get("url") or "",
            )
        )

    return out


def build(
    since: Optional[str] = None,
    headline_dir=None,
    filing_dir=None,
) -> Index:
    """An index over the whole archive, or the part of it since a date."""
    index = Index.of(documents(since=since, headline_dir=headline_dir, filing_dir=filing_dir))
    logger.info("Built a corpus index over %d documents.", len(index))
    return index
