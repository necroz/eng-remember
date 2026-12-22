"""Frequency ranks from compact FrequencyWords top lists.

The lists are packaged with the bot as gzipped UTF-8 files, one normalised
term per line, most frequent first. Loading is lazy and cached per index, so a
process only reads the languages it actually sees.
"""

from __future__ import annotations

import gzip
import importlib.resources
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

from eng_remember.domain.languages import language_for_code
from eng_remember.repositories.cards import CardDraft
from eng_remember.services.stopwords import load_stopwords

__all__ = [
    "FALLBACK_LEVEL_BANDS",
    "FREQUENCY_LANGUAGES",
    "FrequencyCandidate",
    "FrequencyIndex",
    "choose_candidate",
    "choose_candidates",
    "choose_frequency_word",
    "choose_frequency_words",
    "frequency_index",
    "normalize_frequency_term",
]

FREQUENCY_LANGUAGES: frozenset[str] = frozenset(
    {
        "eng",
        "cmn",
        "hin",
        "spa",
        "arb",
        "fra",
        "ben",
        "por",
        "ind",
        "deu",
        "jpn",
        "vie",
        "tur",
        "kor",
        "tha",
        "ita",
    }
)

_CEFR_ORDER = ("A1", "A2", "B1", "B2", "C1", "C2")
_CEFR_INDEX = {level: position for position, level in enumerate(_CEFR_ORDER)}

# Rank windows keep the fallback from offering the most basic words to an
# advanced learner. They are estimates from the frequency ordering, not CEFR
# data; when a window has nothing usable the whole list is scanned.
FALLBACK_LEVEL_BANDS: Mapping[str, tuple[int, int]] = MappingProxyType(
    {
        "A1": (1, 1500),
        "A2": (1, 3000),
        "B1": (300, 6000),
        "B2": (1000, 10000),
        "C1": (2500, 15000),
        "C2": (5000, 20000),
    }
)
_DEFAULT_FALLBACK_BAND = (1, 8000)
_SINGLE_CHAR_LANGUAGES = frozenset({"cmn", "jpn", "kor", "tha"})


@dataclass(frozen=True, slots=True)
class FrequencyCandidate:
    """A word picked straight from the frequency list, without a model."""

    term: str
    rank: int


def normalize_frequency_term(term: str) -> str:
    """Canonical lookup form: NFKC casefold with outer punctuation trimmed.

    Inner hyphens, apostrophes and diacritics are part of a word's spelling
    and stay; only punctuation at the edges and repeated whitespace goes.
    """
    normalized = unicodedata.normalize("NFKC", term).casefold()
    collapsed = " ".join(normalized.split())
    start = 0
    end = len(collapsed)
    while start < end and _is_outer_punctuation(collapsed[start]):
        start += 1
    while end > start and _is_outer_punctuation(collapsed[end - 1]):
        end -= 1
    return collapsed[start:end]


def _is_outer_punctuation(char: str) -> bool:
    return char.isspace() or unicodedata.category(char).startswith("P")


class FrequencyIndex:
    """Lazy, per-instance cache of read-only ranks for the packaged top lists."""

    def __init__(self, data_dir: Path | None = None) -> None:
        self._data_dir = data_dir
        self._cache: dict[str, Mapping[str, int]] = {}

    def load(self, language: str) -> Mapping[str, int]:
        resolved = language_for_code(language)
        key = resolved.code if resolved is not None else language.strip().casefold()
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        if resolved is None or resolved.code not in FREQUENCY_LANGUAGES:
            empty: Mapping[str, int] = MappingProxyType({})
            self._cache[key] = empty
            return empty
        ranks: Mapping[str, int] = MappingProxyType(self._read_ranks(key))
        self._cache[key] = ranks
        return ranks

    def rank(self, term: str, language: str) -> int | None:
        key = normalize_frequency_term(term)
        if not key:
            return None
        ranks = self.load(language)
        if not ranks:
            return None
        if " " in key:
            exact = ranks.get(key)
            if exact is not None:
                return exact
            worst = 0
            for word in key.split(" "):
                word_rank = ranks.get(word)
                if word_rank is None:
                    return None
                worst = max(worst, word_rank)
            return worst
        return ranks.get(key)

    def _read_ranks(self, code: str) -> dict[str, int]:
        payload = self._read_bytes(code)
        if payload is None:
            return {}
        text = gzip.decompress(payload).decode("utf-8")
        ranks: dict[str, int] = {}
        for line in text.splitlines():
            term = normalize_frequency_term(line)
            if not term or term in ranks:
                continue
            ranks[term] = len(ranks) + 1
        return ranks

    def _read_bytes(self, code: str) -> bytes | None:
        filename = f"{code}.txt.gz"
        if self._data_dir is not None:
            path = self._data_dir / filename
            return path.read_bytes() if path.is_file() else None
        resource = importlib.resources.files("eng_remember").joinpath("data", "frequency", filename)
        return resource.read_bytes() if resource.is_file() else None


frequency_index = FrequencyIndex()


def choose_candidates(
    drafts: Sequence[CardDraft],
    *,
    level: str | None,
    index: FrequencyIndex = frequency_index,
    limit: int = 1,
) -> list[CardDraft]:
    """Pick the most frequent drafts, preferring the learner's CEFR band.

    The model is asked for a margin of candidates; keeping the best few lets a
    short review run show the next one without another model call.
    """
    if limit <= 0 or not drafts:
        return []
    candidates = list(drafts)
    target = _cefr_position(level)
    if target is not None:
        matching = [
            draft
            for draft in candidates
            if (position := _cefr_position(draft.cefr)) is not None and abs(position - target) <= 1
        ]
        if matching:
            candidates = matching
    candidates.sort(key=lambda draft: _ranking_key(index.rank(draft.term, draft.language)))
    return candidates[:limit]


def choose_candidate(
    drafts: Sequence[CardDraft],
    *,
    level: str | None,
    index: FrequencyIndex = frequency_index,
) -> CardDraft | None:
    """Pick the most frequent draft, preferring the learner's CEFR band."""
    picked = choose_candidates(drafts, level=level, index=index, limit=1)
    return picked[0] if picked else None


def _cefr_position(level: str | None) -> int | None:
    if level is None:
        return None
    return _CEFR_INDEX.get(level.strip().upper())


def _ranking_key(rank: int | None) -> tuple[bool, int]:
    return (rank is None, rank or 0)


def choose_frequency_words(
    index: FrequencyIndex,
    language: str,
    *,
    level: str | None = None,
    exclude: Iterable[str] = (),
    stopwords: Iterable[str] | None = None,
    limit: int = 1,
) -> list[FrequencyCandidate]:
    """Pick the next unseen content words from the frequency list.

    The level's rank window is searched first; an empty or exhausted window
    falls back to the whole list. ``stopwords`` is injectable for tests; the
    bundled language list is used by default.
    """
    if limit <= 0:
        return []
    ranks = index.load(language)
    if not ranks:
        return []
    blocked = {normalize_frequency_term(term) for term in exclude}
    blocked.discard("")
    stop = (
        {normalize_frequency_term(term) for term in stopwords}
        if stopwords is not None
        else load_stopwords(language)
    )
    resolved = language_for_code(language)
    code = resolved.code if resolved is not None else ""
    non_latin = resolved is not None and resolved.script != "latin"
    band = FALLBACK_LEVEL_BANDS.get((level or "").strip().upper(), _DEFAULT_FALLBACK_BAND)

    def acceptable(term: str) -> bool:
        if not term or term in blocked or term in stop or " " in term:
            return False
        if len(term) < 2 and code not in _SINGLE_CHAR_LANGUAGES:
            return False
        if not any(char.isalpha() for char in term):
            return False
        if any(char.isdigit() for char in term):
            return False
        if non_latin and all(unicodedata.name(char, "").startswith("LATIN") for char in term):
            return False
        return all(
            char.isalpha() or unicodedata.category(char).startswith("M") or char in "-'’"
            for char in term
        )

    picked: list[FrequencyCandidate] = []
    seen: set[str] = set()
    for low, high in (band, (1, len(ranks))):
        for term, rank in ranks.items():
            if len(picked) >= limit:
                return picked
            if low <= rank <= high and term not in seen and acceptable(term):
                seen.add(term)
                picked.append(FrequencyCandidate(term=term, rank=rank))
    return picked


def choose_frequency_word(
    index: FrequencyIndex,
    language: str,
    *,
    level: str | None = None,
    exclude: Iterable[str] = (),
    stopwords: Iterable[str] | None = None,
) -> FrequencyCandidate | None:
    """Pick the next unseen content word from the frequency list."""
    picked = choose_frequency_words(
        index,
        language,
        level=level,
        exclude=exclude,
        stopwords=stopwords,
        limit=1,
    )
    return picked[0] if picked else None
