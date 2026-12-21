"""Bundled stopword lists used by the frequency fallback."""

from __future__ import annotations

from importlib import resources

from eng_remember.domain.languages import SUPPORTED_CODES
from eng_remember.services.stopwords import load_stopwords


def test_every_supported_language_has_stopwords() -> None:
    for code in SUPPORTED_CODES:
        assert load_stopwords(code), code


def test_stopwords_are_normalized_and_alias_aware() -> None:
    assert "the" in load_stopwords("eng")
    assert "der" in load_stopwords("deu")
    assert load_stopwords("en") == load_stopwords("eng")
    assert load_stopwords("ru") == frozenset()
    assert load_stopwords("unknown") == frozenset()
    resource = resources.files("eng_remember").joinpath("data", "stopwords", "stopwords.json.gz")
    assert resource.is_file()
