"""Read-only stopword lists bundled for the frequency-only fallback.

The lists come from stopwords-iso (MIT), normalised at build time to the same
key form as the frequency lists so a lookup is a single set membership check.
"""

from __future__ import annotations

import gzip
import importlib.resources
import json
from collections.abc import Mapping
from functools import lru_cache

from eng_remember.domain.languages import language_for_code

__all__ = ["load_stopwords"]


@lru_cache(maxsize=1)
def _all_stopwords() -> Mapping[str, frozenset[str]]:
    resource = importlib.resources.files("eng_remember").joinpath(
        "data", "stopwords", "stopwords.json.gz"
    )
    if not resource.is_file():
        return {}
    payload = json.loads(gzip.decompress(resource.read_bytes()).decode("utf-8"))
    return {str(code): frozenset(str(word) for word in words) for code, words in payload.items()}


def load_stopwords(language: str) -> frozenset[str]:
    """Stopwords for a supported studied language, or an empty set."""
    resolved = language_for_code(language)
    if resolved is None:
        return frozenset()
    return _all_stopwords().get(resolved.code, frozenset())
