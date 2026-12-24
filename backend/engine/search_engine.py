#!/usr/bin/env python3
"""
IronCore Search: a full-text search engine built from scratch (stdlib only).

Pipeline
--------
    text ──tokenize──▶ terms ──index──▶ inverted index ──query──▶ BM25 ──▶ top-k hits

Tokenizer
    Unicode NFKD + strip accents ("Zoë" -> "zoe"), casefold, split on anything
    that is not a letter or digit ("asha@ironcore.test" -> asha, ironcore,
    test), drop a short list of English stop words, then a conservative
    plural stemmer ("squats" -> "squat", "presses" -> "press", "injuries" ->
    "injury"). Documents and queries go through the same steps, so they meet
    in the middle.

Inverted index
    term -> {doc number: weighted term frequency}. Each document is a set of
    named fields; a field's weight multiplies the count of its terms, so a
    match in a member's name counts more than one in a note (a simple form of
    BM25F). The index also keeps each document's terms, so updates and
    deletes are exact: remove the old postings, add the new ones.

BM25 (Okapi)
    score(d, q) = Σ_t  idf(t) · tf(t,d)·(k1+1) / (tf(t,d) + k1·(1 − b + b·|d|/avgdl))
    idf(t)      = ln(1 + (N − df(t) + 0.5) / (df(t) + 0.5))
    tf saturates (k1 = 1.2), long documents are normalised (b = 0.75), and
    rare terms count more than common ones.

Ranking multi-term queries
    Hits are ordered first by how many distinct query terms they match, then
    by how many of those were exact (not prefix) matches, then by BM25. "asha squat" therefore puts Asha's squats above someone who just
    squats a lot. (Lucene's classic "coord" factor, made strict.)

Search as you type
    The last query term is also matched as a prefix ("dead" finds
    "deadlift"), unless the query ends with a space. Prefix matches score a
    little lower than exact ones. A sorted term list with bisect finds them.

Thread-safe: one lock; queries are short and hold it only while scoring.
"""
from __future__ import annotations

import bisect
import heapq
import math
import re
import threading
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Callable, Iterable, Mapping, Optional

STOP_WORDS = frozenset(
    "a an and are as at be but by for from has have in into is it its of on or "
    "that the their this to was were will with".split()
)
_TOKEN_RE = re.compile(r"[^\W_]+")
MAX_QUERY_TERMS = 16
PREFIX_WEIGHT = 0.8          # a prefix match is worth this much of an exact match
PREFIX_MIN_LEN = 2           # "d" alone would expand to half the vocabulary
PREFIX_LIMIT = 40            # expand to at most this many terms (the most common ones)


# --------------------------------------------------------------------------- #
# Text processing
# --------------------------------------------------------------------------- #
def normalize(text: str) -> str:
    """Accents off, case folded: "Zoë ÅLUND" -> "zoe alund"."""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()


def stem(token: str) -> str:
    """A deliberately small plural stemmer. Aggressive stemmers (Porter) turn
    names into nonsense ("asha" -> "asha" is fine, but "james" -> "jame");
    gym data is mostly names and exercise nouns, so only clear plurals are
    reduced, and short words are left alone."""
    if len(token) <= 3 or token.isdigit():
        return token
    if token.endswith("ies") and len(token) > 4:
        return token[:-3] + "y"                          # injuries -> injury
    if token.endswith("sses"):
        return token[:-2]                                # presses -> press
    if token.endswith(("ches", "shes", "xes", "zes")):
        return token[:-2]                                # benches -> bench, boxes -> box
    if token.endswith("s") and not token.endswith(("ss", "us", "is")):
        return token[:-1]                                # squats -> squat
    return token


def tokenize(text: str) -> list[str]:
    """Text -> index terms (normalised, stop words dropped, stemmed)."""
    return [stem(t) for t in _TOKEN_RE.findall(normalize(text)) if t not in STOP_WORDS]


# --------------------------------------------------------------------------- #
# Data types
# --------------------------------------------------------------------------- #
@dataclass
class Document:
    id: str
    fields: Mapping[str, str]
    meta: dict = field(default_factory=dict)      # returned with hits; used by filters (e.g. RBAC)


@dataclass(frozen=True)
class Hit:
    id: str
    score: float
    matched: int                  # distinct query terms matched
    terms: tuple[str, ...]        # index terms that matched (for highlighting)
    meta: dict


@dataclass
class _Doc:
    id: str
    meta: dict
    length: float                 # weighted number of terms
    terms: dict[str, float]       # term -> weighted tf (needed for exact removal)


# --------------------------------------------------------------------------- #
# Engine
# --------------------------------------------------------------------------- #
class SearchEngine:
    def __init__(self, *, field_weights: Optional[Mapping[str, float]] = None,
                 k1: float = 1.2, b: float = 0.75) -> None:
        if k1 < 0 or not 0 <= b <= 1:
            raise ValueError("BM25 needs k1 >= 0 and 0 <= b <= 1")
        self.k1, self.b = k1, b
        self.field_weights = dict(field_weights or {})
        self._lock = threading.RLock()
        self._docs: dict[int, _Doc] = {}
        self._ids: dict[str, int] = {}                         # external id -> doc number
        self._next = 0
        self._postings: dict[str, dict[int, float]] = {}
        self._total_length = 0.0
        self._sorted_terms: Optional[list[str]] = None         # rebuilt lazily for prefix search

    # ---- writing -------------------------------------------------------- #
    def add(self, doc: Document) -> None:
        """Add a document, or replace the one with the same id."""
        terms: dict[str, float] = {}
        for name, text in doc.fields.items():
            if not text:
                continue
            weight = self.field_weights.get(name, 1.0)
            if weight <= 0:
                continue
            for t in tokenize(text):
                terms[t] = terms.get(t, 0.0) + weight
        with self._lock:
            self._remove_locked(doc.id)
            n = self._next
            self._next += 1
            self._ids[doc.id] = n
            length = sum(terms.values())
            self._docs[n] = _Doc(doc.id, dict(doc.meta), length, terms)
            self._total_length += length
            for t, tf in terms.items():
                postings = self._postings.get(t)
                if postings is None:
                    self._postings[t] = postings = {}
                    self._sorted_terms = None                  # new vocabulary
                postings[n] = tf

    def remove(self, doc_id: str) -> bool:
        with self._lock:
            return self._remove_locked(doc_id)

    def _remove_locked(self, doc_id: str) -> bool:
        n = self._ids.pop(doc_id, None)
        if n is None:
            return False
        doc = self._docs.pop(n)
        self._total_length -= doc.length
        for t in doc.terms:
            postings = self._postings[t]
            del postings[n]
            if not postings:
                del self._postings[t]
                self._sorted_terms = None
        return True

    def rebuild(self, docs: Iterable[Document]) -> int:
        """Replace the whole index. Builds a new index aside and swaps it in,
        so searches during a rebuild see the old index, never a half one."""
        fresh = SearchEngine(field_weights=self.field_weights, k1=self.k1, b=self.b)
        count = 0
        for d in docs:
            fresh.add(d)
            count += 1
        with self._lock:
            self._docs, self._ids, self._next = fresh._docs, fresh._ids, fresh._next
            self._postings, self._total_length = fresh._postings, fresh._total_length
            self._sorted_terms = None
        return count

    def clear(self) -> None:
        self.rebuild(())

    # ---- reading -------------------------------------------------------- #
    def __len__(self) -> int:
        with self._lock:
            return len(self._docs)

    def __contains__(self, doc_id: str) -> bool:
        with self._lock:
            return doc_id in self._ids

    def stats(self) -> dict:
        with self._lock:
            n = len(self._docs)
            return {"documents": n, "terms": len(self._postings),
                    "postings": sum(len(p) for p in self._postings.values()),
                    "avg_doc_length": round(self._total_length / n, 2) if n else 0.0}

    def idf(self, term: str) -> float:
        with self._lock:
            return self._idf(len(self._postings.get(term, ())))

    def _idf(self, df: int) -> float:
        n = len(self._docs)
        return math.log(1 + (n - df + 0.5) / (df + 0.5))

    def _prefix_terms(self, prefix: str) -> list[str]:
        """Indexed terms that start with `prefix`, the most common first."""
        if self._sorted_terms is None:
            self._sorted_terms = sorted(self._postings)
        terms = self._sorted_terms
        i = bisect.bisect_left(terms, prefix)
        found = []
        while i < len(terms) and terms[i].startswith(prefix) and len(found) < 10 * PREFIX_LIMIT:
            found.append(terms[i])
            i += 1
        found.sort(key=lambda t: -len(self._postings[t]))
        return found[:PREFIX_LIMIT]

    def search(self, query: str, *, limit: int = 10, prefix: bool = True,
               filter: Optional[Callable[[dict], bool]] = None) -> list[Hit]:
        """Top `limit` documents for `query`. `filter(meta)` hides documents
        before ranking (so a hidden document can never take a result slot)."""
        if limit <= 0:
            return []
        raw = _TOKEN_RE.findall(normalize(query))[: MAX_QUERY_TERMS * 2]
        # Each query term becomes ({index term: weight}, prefix to expand or None).
        groups: list[tuple[dict[str, float], Optional[str]]] = []
        seen: set[str] = set()
        for i, word in enumerate(raw):
            is_last = i == len(raw) - 1
            expand = prefix and is_last and not query[-1:].isspace() and len(word) >= PREFIX_MIN_LEN
            if word in STOP_WORDS and not expand:
                continue
            exact = stem(word)
            if exact in seen:
                continue
            seen.add(exact)
            groups.append(({exact: 1.0}, word if expand else None))
            if len(groups) == MAX_QUERY_TERMS:
                break
        if not groups:
            return []

        with self._lock:
            if not self._docs:
                return []
            avgdl = self._total_length / len(self._docs) or 1.0
            k1, b = self.k1, self.b
            scores: dict[int, float] = {}
            matched: dict[int, int] = {}
            exact: dict[int, int] = {}
            matched_terms: dict[int, set[str]] = {}
            for group, word in groups:
                if word is not None:
                    for t in self._prefix_terms(word):
                        group.setdefault(t, PREFIX_WEIGHT)
                best: dict[int, tuple[float, str]] = {}      # per doc, the best alternative in this group
                for term, weight in group.items():
                    postings = self._postings.get(term)
                    if not postings:
                        continue
                    idf = self._idf(len(postings))
                    for n, tf in postings.items():
                        length = self._docs[n].length
                        s = weight * idf * tf * (k1 + 1) / (tf + k1 * (1 - b + b * length / avgdl))
                        if n not in best or s > best[n][0]:
                            best[n] = (s, term)
                for n, (s, term) in best.items():
                    scores[n] = scores.get(n, 0.0) + s
                    matched[n] = matched.get(n, 0) + 1
                    if group.get(term) == 1.0:
                        exact[n] = exact.get(n, 0) + 1
                    matched_terms.setdefault(n, set()).add(term)

            candidates = (n for n in scores if filter is None or filter(self._docs[n].meta))
            top = heapq.nlargest(limit, candidates, key=lambda n: (matched[n], exact.get(n, 0), scores[n], -n))
            return [Hit(self._docs[n].id, round(scores[n], 4), matched[n],
                        tuple(sorted(matched_terms[n])), dict(self._docs[n].meta)) for n in top]


# --------------------------------------------------------------------------- #
# Demo:  python -m engine.search_engine
# --------------------------------------------------------------------------- #
def _demo() -> None:
    engine = SearchEngine(field_weights={"title": 3.0, "keywords": 2.0, "body": 1.0})
    data = [
        ("member:1", {"title": "Asha Kulkarni", "keywords": "asha@ironcore.test active Gold"}),
        ("member:2", {"title": "Zoë Ålund", "keywords": "zoe@ironcore.test frozen Silver"}),
        ("workout:1", {"title": "Back squat", "keywords": "Asha Kulkarni lift PR", "body": "felt strong, depth good"}),
        ("workout:2", {"title": "Deadlift", "keywords": "Zoë Ålund lift", "body": "grip failing on last reps"}),
        ("workout:3", {"title": "Front squat", "keywords": "Zoë Ålund lift", "body": "squats squats squats"}),
        ("audit:1", {"title": "payment.failed", "body": "invoice_id 12 reason card declined"}),
    ]
    t0 = time.perf_counter()
    engine.rebuild(Document(i, f, {"kind": i.split(":")[0]}) for i, f in data)
    print(f"indexed {len(engine)} docs in {(time.perf_counter() - t0) * 1000:.2f} ms: {engine.stats()}")
    for q in ("asha squat", "zoe", "dead", "squats", "card declined", "the"):
        hits = engine.search(q, limit=3)
        print(f"\n{q!r}")
        for h in hits:
            print(f"   {h.score:7.3f}  matched={h.matched}  {h.id:<10} terms={list(h.terms)}")
        if not hits:
            print("   (no hits)")


if __name__ == "__main__":
    _demo()
