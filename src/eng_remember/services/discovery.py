"""Finding more words for a topic, or inside a text the learner pasted.

The model proposes, this service disposes. Everything the model cannot know is
checked here:

* words the learner already has are dropped, exactly rather than approximately;
* when a source text was given, a suggestion that does not actually occur in it
  is dropped — that check is the difference between "10 words from your
  paragraph" and "10 words the model made up";
* the result is cut to the number that was asked for.

Suggestions are requested with a margin, because both checks above only ever
remove entries.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field

import structlog

from eng_remember.config import DiscoverySettings
from eng_remember.domain.languages import DEFAULT_LANGUAGE, resolve_target_language
from eng_remember.domain.term_match import contains_term, fold_term
from eng_remember.models.user import User
from eng_remember.repositories.cards import CardDraft, CardRepository
from eng_remember.services.llm.explorer import WordExplorer

__all__ = ["DiscoveryResult", "DiscoveryService", "appears_in_text"]

log = structlog.get_logger(__name__)

# Terms named in the prompt as already known.
_KNOWN_HINTS = 40


@dataclass(slots=True)
class DiscoveryResult:
    """Suggestions plus the accounting behind them."""

    topic: str = ""
    language: str = DEFAULT_LANGUAGE
    drafts: list[CardDraft] = field(default_factory=list)
    requested: int = 0
    engine: str = ""
    dropped_known: int = 0
    dropped_repeated: int = 0
    dropped_out_of_text: int = 0

    @property
    def found(self) -> int:
        return len(self.drafts)

    @property
    def short_by(self) -> int:
        """How many of the requested words are missing."""
        return max(0, self.requested - self.found)


class DiscoveryService:
    def __init__(
        self,
        *,
        cards: CardRepository,
        explorer: WordExplorer,
        settings: DiscoverySettings,
    ) -> None:
        self._cards = cards
        self._explorer = explorer
        self._settings = settings

    @property
    def available(self) -> bool:
        return self._explorer.available

    def resolve_count(self, requested: int | None) -> int:
        """Clamp a requested number into the configured range."""
        if requested is None:
            return self._settings.default_count
        return max(1, min(requested, self._settings.max_count))

    async def expand(
        self,
        user: User,
        *,
        topic: str | None = None,
        context_text: str | None = None,
        seeds: Sequence[str] = (),
        count: int | None = None,
        exclude: Sequence[str] = (),
        language: str = DEFAULT_LANGUAGE,
        level: str | None = None,
        prefer_frequent: bool = False,
        purpose: str = "expand_words",
        user_id: int | None = None,
    ) -> DiscoveryResult:
        """Ask the model for words and keep only the ones that hold up.

        ``exclude`` drops terms without mentioning them to the model — used when
        the learner asks for another round from a batch still on screen, where
        naming the rejected words would only anchor the next answer to them.
        ``language`` scopes both the known-word check and the source-text check.
        ``level`` overrides ``user.level`` when the caller derived a profile level
        from the learner's cards.
        """
        target = resolve_target_language(language)
        wanted = self.resolve_count(count)
        topic = (topic or "").strip()
        context = (context_text or "").strip() or None

        existing = await self._cards.all_terms(user.id, language=target)
        seed_terms = [seed.strip() for seed in seeds if seed.strip()]
        excluded = (
            existing
            | {fold_term(seed) for seed in seed_terms}
            | {fold_term(term) for term in exclude if term.strip()}
        )

        ask_for = min(
            self._settings.max_count + _KNOWN_HINTS,
            max(wanted, math.ceil(wanted * self._settings.oversample)),
        )

        response = await self._explorer.expand(
            count=ask_for,
            topic=topic or None,
            context_text=context,
            seeds=seed_terms,
            known=sorted(existing)[:_KNOWN_HINTS],
            level=level if level is not None else user.level,
            language=target,
            prefer_frequent=prefer_frequent,
            purpose=purpose,
            user_id=user_id if user_id is not None else user.id,
        )

        result = DiscoveryResult(
            topic=(response.topic or topic).strip(),
            language=target,
            requested=wanted,
            engine=self._explorer.engine,
        )
        seen: set[str] = set()

        for draft in response.to_drafts():
            key = fold_term(draft.term)
            if key in excluded:
                result.dropped_known += 1
                continue
            if key in seen:
                result.dropped_repeated += 1
                continue
            if context is not None and not appears_in_text(draft.term, context, target):
                result.dropped_out_of_text += 1
                continue

            seen.add(key)
            result.drafts.append(draft)
            if len(result.drafts) >= wanted:
                break

        if result.dropped_out_of_text:
            # A lot of these means the model is inventing words rather than
            # reading the text, which is worth seeing in the logs.
            log.warning(
                "discovery_out_of_text",
                dropped=result.dropped_out_of_text,
                kept=result.found,
                topic=result.topic,
            )
        return result


def appears_in_text(term: str, text: str, language: str = DEFAULT_LANGUAGE) -> bool:
    """Whether the term — or a plausible form of it — occurs in the text.

    Matching follows the language's script: Latin and Cyrillic use the same
    four-character stem rule as before, CJK terms are substrings, and other
    scripts use normalized Unicode token containment. A word that is not in the
    text is worse than one word short of the requested count.
    """
    return contains_term(text, term, language)
