"""Frequency lists: normalisation, ranking and candidate choice."""

from __future__ import annotations

import gzip
from importlib import resources
from pathlib import Path

import pytest

from eng_remember.repositories.cards import CardDraft
from eng_remember.services.frequency import (
    FREQUENCY_LANGUAGES,
    FrequencyCandidate,
    FrequencyIndex,
    choose_candidate,
    choose_candidates,
    choose_frequency_word,
    choose_frequency_words,
    frequency_index,
    normalize_frequency_term,
)
from eng_remember.services.stopwords import load_stopwords

EXPECTED_FREQUENCY_LANGUAGES = {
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


def _write_list(data_dir: Path, words: list[str], code: str = "eng") -> None:
    path = data_dir / f"{code}.txt.gz"
    with gzip.open(path, "wt", encoding="utf-8") as handle:
        for word in words:
            handle.write(f"{word}\n")


def _draft(term: str, *, cefr: str | None = None, language: str = "eng") -> CardDraft:
    return CardDraft(term=term, translation="перевод", cefr=cefr, language=language)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("  «Café!» ", "café"),
        ("self-esteem", "self-esteem"),
        ("l'hôtel", "l'hôtel"),
        ("Ｈｅｌｌｏ", "hello"),
        ("  New   York! ", "new york"),
    ],
)
def test_normalize_frequency_term(raw: str, expected: str) -> None:
    assert normalize_frequency_term(raw) == expected


def test_rank_reads_gzipped_list_and_resolves_phrases(tmp_path: Path) -> None:
    _write_list(tmp_path, ["the", "house", "york", "new"])
    index = FrequencyIndex(data_dir=tmp_path)

    assert index.rank("House!", "eng") == 2
    assert index.rank("new house", "eng") == 4
    assert index.rank("new york", "eng") == 4
    assert index.rank("missing house", "eng") is None
    assert index.rank("absent", "eng") is None
    assert index.rank("house", "swh") is None
    assert index.rank("house", "ru") is None
    assert index.rank("house", "fra") is None
    assert index.rank("house", "unknown") is None
    assert index.load("fra") == {}


def test_rank_accepts_language_aliases(tmp_path: Path) -> None:
    _write_list(tmp_path, ["the", "house"])
    index = FrequencyIndex(data_dir=tmp_path)

    assert index.rank("house", "en") == 2
    assert index.load("en") == {"the": 1, "house": 2}


def test_phrase_entry_beats_constituent_ranks(tmp_path: Path) -> None:
    _write_list(tmp_path, ["new york", "the", "house", "york", "new"])
    index = FrequencyIndex(data_dir=tmp_path)

    assert index.rank("new york", "eng") == 1
    assert index.rank("new house", "eng") == 5


def test_level_filter_drops_far_level_even_with_better_rank(tmp_path: Path) -> None:
    _write_list(tmp_path, ["common", "middle"])
    index = FrequencyIndex(data_dir=tmp_path)
    far = _draft("common", cefr="A1")
    near = _draft("middle", cefr="B1")

    assert choose_candidate([far, near], level="B1", index=index) is near


def test_level_filter_falls_back_when_band_is_empty(tmp_path: Path) -> None:
    _write_list(tmp_path, ["common", "other"])
    index = FrequencyIndex(data_dir=tmp_path)
    uncommon = _draft("other", cefr="C1")
    common = _draft("common", cefr="A1")

    assert choose_candidate([uncommon, common], level="B1", index=index) is common


def test_unranked_candidates_go_after_found_words(tmp_path: Path) -> None:
    _write_list(tmp_path, ["found"])
    index = FrequencyIndex(data_dir=tmp_path)
    unknown = _draft("unknown")
    found = _draft("found")

    assert choose_candidate([unknown, found], level=None, index=index) is found


def test_equal_ranks_keep_model_order(tmp_path: Path) -> None:
    _write_list(tmp_path, ["alpha", "beta"])
    index = FrequencyIndex(data_dir=tmp_path)
    first = _draft("alpha")
    second = _draft("Alpha!")
    other_first = _draft("missing one")
    other_second = _draft("missing two")

    assert choose_candidate([first, second], level=None, index=index) is first
    assert choose_candidate([other_first, other_second], level=None, index=index) is other_first


def test_choose_candidate_returns_none_for_empty_input(tmp_path: Path) -> None:
    index = FrequencyIndex(data_dir=tmp_path)

    assert choose_candidate([], level="B1", index=index) is None


def test_choose_candidates_returns_the_ranked_top_n(tmp_path: Path) -> None:
    _write_list(tmp_path, ["first", "second", "third", "fourth"])
    index = FrequencyIndex(data_dir=tmp_path)
    drafts = [
        _draft("fourth"),
        _draft("second"),
        _draft("first"),
        _draft("third"),
    ]

    picked = choose_candidates(drafts, level=None, index=index, limit=3)

    assert [draft.term for draft in picked] == ["first", "second", "third"]


def test_choose_candidate_drops_an_unlabelled_draft_when_the_band_has_a_match(
    tmp_path: Path,
) -> None:
    _write_list(tmp_path, ["labelled", "unlabelled"])
    index = FrequencyIndex(data_dir=tmp_path)
    unlabelled = _draft("unlabelled", cefr=None)
    labelled = _draft("labelled", cefr="B1")

    assert choose_candidate([unlabelled, labelled], level="B1", index=index) is labelled


def test_choose_candidate_does_not_filter_levels_when_no_level_is_known(tmp_path: Path) -> None:
    _write_list(tmp_path, ["easy"])
    index = FrequencyIndex(data_dir=tmp_path)

    assert choose_candidate([_draft("easy", cefr="C2")], level=None, index=index) is not None


def test_load_returns_a_read_only_mapping(tmp_path: Path) -> None:
    _write_list(tmp_path, ["house"])
    ranks = FrequencyIndex(data_dir=tmp_path).load("eng")

    with pytest.raises(TypeError):
        ranks["house"] = 1  # type: ignore[index]


def test_load_caches_an_unsupported_language_as_empty(tmp_path: Path) -> None:
    index = FrequencyIndex(data_dir=tmp_path)
    reads: list[str] = []
    original = index._read_bytes

    def spy(code: str) -> bytes | None:
        reads.append(code)
        return original(code)

    index._read_bytes = spy  # type: ignore[method-assign]

    assert index.load("swh") == {}
    assert index.load("sw") == {}
    assert index.load("swh") == {}
    assert reads == []


def _words(count: int) -> list[str]:
    words: list[str] = []
    for number in range(count):
        tail = ""
        value = number
        while True:
            tail = chr(ord("a") + value % 26) + tail
            value //= 26
            if value == 0:
                break
        words.append(f"w{tail}")
    return words


def test_frequency_fallback_skips_stopwords_known_and_excluded(tmp_path: Path) -> None:
    _write_list(tmp_path, ["the", "and", "house", "run", "book"])
    index = FrequencyIndex(data_dir=tmp_path)

    first = choose_frequency_word(index, "eng", stopwords={"the", "and"})
    second = choose_frequency_word(
        index,
        "eng",
        exclude={"House"},
        stopwords={"the", "and"},
    )
    third = choose_frequency_word(
        index,
        "eng",
        exclude={"HOUSE!", "run"},
        stopwords={"the", "and"},
    )

    assert first == FrequencyCandidate(term="house", rank=3)
    assert second == FrequencyCandidate(term="run", rank=4)
    assert third == FrequencyCandidate(term="book", rank=5)


def test_frequency_fallback_skips_non_words_and_tiny_tokens(tmp_path: Path) -> None:
    _write_list(tmp_path, ["a", "123", "...", "ab", "word"])
    index = FrequencyIndex(data_dir=tmp_path)

    assert choose_frequency_word(index, "eng", stopwords=set()) == FrequencyCandidate(
        term="ab", rank=3
    )


def test_frequency_fallback_returns_several_unseen_words(tmp_path: Path) -> None:
    _write_list(tmp_path, ["the", "and", "house", "run", "book"])
    index = FrequencyIndex(data_dir=tmp_path)

    picked = choose_frequency_words(
        index,
        "eng",
        exclude={"house"},
        stopwords={"the", "and"},
        limit=3,
    )

    assert picked == [
        FrequencyCandidate(term="run", rank=4),
        FrequencyCandidate(term="book", rank=5),
    ]


def test_frequency_fallback_prefers_the_level_band_with_fallback_to_all(
    tmp_path: Path,
) -> None:
    _write_list(tmp_path, _words(1200))
    index = FrequencyIndex(data_dir=tmp_path)

    beginner = choose_frequency_word(index, "eng", level="A1", stopwords=set())
    intermediate = choose_frequency_word(index, "eng", level="B1", stopwords=set())
    advanced = choose_frequency_word(index, "eng", level="C2", stopwords=set())

    assert beginner is not None and beginner.rank == 1
    assert intermediate is not None and intermediate.rank == 300
    assert advanced is not None and advanced.rank == 1


def test_frequency_fallback_rejects_latin_noise_in_a_non_latin_language(
    tmp_path: Path,
) -> None:
    _write_list(tmp_path, ["ê", "先生"], code="cmn")
    index = FrequencyIndex(data_dir=tmp_path)

    assert choose_frequency_word(index, "cmn", stopwords=set()) == FrequencyCandidate(
        term="先生", rank=2
    )


def test_frequency_fallback_returns_none_without_a_list_or_unseen_words(
    tmp_path: Path,
) -> None:
    index = FrequencyIndex(data_dir=tmp_path)
    assert choose_frequency_word(index, "eng") is None

    _write_list(tmp_path, ["the", "and", "house"])
    index = FrequencyIndex(data_dir=tmp_path)
    assert choose_frequency_word(index, "eng", exclude={"house"}) is None
    assert choose_frequency_word(index, "swh") is None


def test_frequency_fallback_on_the_real_list_uses_a_content_word_of_the_band() -> None:
    candidate = choose_frequency_word(frequency_index, "eng", level="B1")

    assert candidate is not None
    assert candidate.rank >= 300
    assert candidate.term not in load_stopwords("eng")


def test_every_frequency_language_has_a_loadable_top_list() -> None:
    assert frozenset(EXPECTED_FREQUENCY_LANGUAGES) == FREQUENCY_LANGUAGES
    assert "swh" not in FREQUENCY_LANGUAGES
    index = FrequencyIndex()

    for code in sorted(FREQUENCY_LANGUAGES):
        resource = resources.files("eng_remember").joinpath("data", "frequency", f"{code}.txt.gz")
        assert resource.is_file(), code
        assert index.load(code), code
    assert index.load("swh") == {}
