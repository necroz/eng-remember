"""Frequency lists: normalisation, ranking and candidate choice."""

from __future__ import annotations

import gzip
from importlib import resources
from pathlib import Path

import pytest

from eng_remember.repositories.cards import CardDraft
from eng_remember.services.frequency import (
    FREQUENCY_LANGUAGES,
    FrequencyIndex,
    choose_candidate,
    normalize_frequency_term,
)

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


def test_every_frequency_language_has_a_loadable_top_list() -> None:
    assert frozenset(EXPECTED_FREQUENCY_LANGUAGES) == FREQUENCY_LANGUAGES
    assert "swh" not in FREQUENCY_LANGUAGES
    index = FrequencyIndex()

    for code in sorted(FREQUENCY_LANGUAGES):
        resource = resources.files("eng_remember").joinpath("data", "frequency", f"{code}.txt.gz")
        assert resource.is_file(), code
        assert index.load(code), code
    assert index.load("swh") == {}
