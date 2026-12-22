"""Offering one new word after a short review run.

The model proposes candidates from the learner's own profile — level, themes,
recent words — and the frequency index ranks them so the offered word is one
the learner will actually meet. ``word_suggestions`` remembers every candidate
and its outcome for later analysis.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from dataclasses import replace as dataclass_replace
from datetime import datetime

import structlog

from eng_remember.config import SuggestionSettings
from eng_remember.domain.enums import SuggestionStatus
from eng_remember.domain.languages import DEFAULT_LANGUAGE, resolve_target_language
from eng_remember.errors import (
    DuplicateCardError,
    LlmError,
    LlmGlobalBudgetExceededError,
    LlmNotConfiguredError,
    LlmQuotaExceededError,
    LlmResponseError,
)
from eng_remember.models.card import Card
from eng_remember.models.suggestion import WordSuggestion
from eng_remember.models.user import User
from eng_remember.repositories.cards import CardDraft, CardRepository
from eng_remember.repositories.decks import DeckRepository
from eng_remember.repositories.suggestions import (
    SuggestionRepository,
    draft_from_dict,
    draft_to_dict,
)
from eng_remember.services.cards import CardService
from eng_remember.services.discovery import DiscoveryService
from eng_remember.services.frequency import (
    FrequencyIndex,
    choose_candidates,
    choose_frequency_words,
)
from eng_remember.services.llm.schema import (
    TAG_LIMIT,
    TERM_LIMIT,
    TRANSLATION_LIMIT,
    flatten_line,
)
from eng_remember.utils.time import ensure_utc, local_day_start, utcnow

__all__ = [
    "SUGGESTION_PURPOSE",
    "PreparedSuggestion",
    "SuggestionOffer",
    "SuggestionService",
]

log = structlog.get_logger(__name__)

SUGGESTION_PURPOSE = "suggest_words"

# The prompt needs a steer, not the learner's whole collection.
MAX_PROFILE_TAGS = 5
MAX_PROFILE_SEEDS = 10
# ``Deck.topic`` and ``word_suggestions.topic`` are both capped at 160.
PROFILE_TOPIC_LIMIT = 160
_CEFR_LEVELS = frozenset({"A1", "A2", "B1", "B2", "C1", "C2"})


@dataclass(slots=True)
class SuggestionOffer:
    """A persisted candidate plus whether another one still fits today."""

    record: WordSuggestion
    draft: CardDraft
    allow_another: bool


@dataclass(slots=True)
class _Profile:
    topic: str | None
    seeds: list[str]
    level: str | None


@dataclass(slots=True, frozen=True)
class PreparedSuggestion:
    """A candidate generated ahead of time, not yet stored as an offer."""

    draft: CardDraft
    topic: str | None
    frequency_rank: int | None
    language: str


def _clean_level(value: str | None) -> str | None:
    if not value:
        return None
    code = flatten_line(value, limit=8, strip_brackets=True).upper()
    return code if code in _CEFR_LEVELS else None


def _top_tags(cards: list[Card]) -> list[str]:
    counts: Counter[str] = Counter()
    spelling: dict[str, str] = {}
    for card in cards:
        seen: set[str] = set()
        for raw in card.tags or ():
            tag = flatten_line(str(raw), limit=TAG_LIMIT, strip_brackets=True)
            if not tag:
                continue
            key = tag.casefold()
            if key in seen:
                continue
            seen.add(key)
            spelling.setdefault(key, tag)
            counts[key] += 1
    ordered = sorted(counts, key=lambda key: (-counts[key], key))
    return [spelling[key] for key in ordered[:MAX_PROFILE_TAGS]]


def _seed_terms(cards: list[Card]) -> list[str]:
    seeds: list[str] = []
    seen: set[str] = set()
    for card in cards:
        term = flatten_line(card.term, limit=TERM_LIMIT, strip_brackets=True)
        if not term:
            continue
        key = term.casefold()
        if key in seen:
            continue
        seen.add(key)
        seeds.append(term)
        if len(seeds) == MAX_PROFILE_SEEDS:
            break
    return seeds


def _combine_themes(tags: list[str], deck_topics: list[str]) -> str | None:
    items: list[str] = []
    seen: set[str] = set()
    for item in (*tags, *deck_topics):
        key = item.casefold()
        if key in seen:
            continue
        seen.add(key)
        items.append(item)
    if not items:
        return None
    combined = flatten_line(", ".join(items), limit=PROFILE_TOPIC_LIMIT, strip_brackets=True)
    return combined or None


def _record_log_fields(record: WordSuggestion) -> dict[str, object]:
    return {
        "term": record.term,
        "language": record.language,
        "topic": record.topic,
        "frequency_rank": record.frequency_rank,
        "cefr": record.draft.get("cefr"),
    }


def _llm_error_reason(exc: LlmError) -> str:
    if isinstance(exc, LlmNotConfiguredError):
        return "llm_not_configured"
    if isinstance(exc, LlmQuotaExceededError):
        return "llm_quota_exceeded"
    if isinstance(exc, LlmGlobalBudgetExceededError):
        return "llm_global_budget_exceeded"
    if isinstance(exc, LlmResponseError):
        return "llm_response_error"
    return "llm_error"


class SuggestionService:
    def __init__(
        self,
        *,
        cards: CardRepository,
        decks: DeckRepository,
        suggestions: SuggestionRepository,
        card_service: CardService,
        discovery: DiscoveryService,
        frequency: FrequencyIndex,
        settings: SuggestionSettings,
    ) -> None:
        self._cards = cards
        self._decks = decks
        self._suggestions = suggestions
        self._card_service = card_service
        self._discovery = discovery
        self._frequency = frequency
        self._settings = settings

    @property
    def available(self) -> bool:
        return self._settings.enabled

    @staticmethod
    def needs_translation(suggestion: WordSuggestion) -> bool:
        """Whether the stored draft still waits for a learner-supplied translation."""
        return not str(suggestion.draft.get("translation") or "").strip()

    async def offer(
        self,
        user: User,
        *,
        language: str | None = None,
        now: datetime | None = None,
    ) -> SuggestionOffer | None:
        moment = ensure_utc(now) or utcnow()
        prepared = await self.prepare(user, language=language, count=1, now=moment)
        if not prepared:
            return None
        return await self._store_offer(user, prepared[0], moment=moment)

    async def prepare(
        self,
        user: User,
        *,
        language: str | None = None,
        count: int = 1,
        now: datetime | None = None,
    ) -> list[PreparedSuggestion]:
        """Generate up to ``count`` candidates without storing an offer.

        Background prefetch calls this in its own session; the result stays in
        memory until the review run actually ends and the first candidate is
        published.
        """
        moment = ensure_utc(now) or utcnow()
        if language is not None:
            target = resolve_target_language(language)
        else:
            target = await self._cards.most_common_language(user.id) or DEFAULT_LANGUAGE
        if not self._settings.enabled:
            self._log_skipped(user.id, reason="disabled", language=target)
            return []
        since = local_day_start(user.timezone, now=moment)
        blocked = await self._blocked_reason(user, since=since)
        if blocked is not None:
            self._log_skipped(user.id, reason=blocked, language=target)
            return []
        profile = await self._build_profile(user, language=target)
        shown = await self._suggestions.terms_for_language(user.id, language=target)
        llm_reason: str | None = None
        if not self._discovery.available:
            llm_reason = "llm_not_configured"
            self._log_skipped(
                user.id,
                reason=llm_reason,
                language=target,
                topic=profile.topic,
                cefr=profile.level,
            )
        else:
            try:
                result = await self._discovery.expand(
                    user,
                    topic=profile.topic,
                    seeds=profile.seeds,
                    count=self._settings.candidates,
                    exclude=sorted(shown),
                    language=target,
                    level=profile.level,
                    prefer_frequent=True,
                    purpose=SUGGESTION_PURPOSE,
                    user_id=user.id,
                )
            except LlmError as exc:
                llm_reason = _llm_error_reason(exc)
                self._log_skipped(
                    user.id,
                    reason=llm_reason,
                    language=target,
                    topic=profile.topic,
                    cefr=profile.level,
                )
            else:
                candidates = choose_candidates(
                    result.drafts,
                    level=profile.level,
                    index=self._frequency,
                    limit=max(1, count),
                )
                if candidates:
                    topic = profile.topic or result.topic or None
                    return [
                        PreparedSuggestion(
                            draft=candidate,
                            topic=topic,
                            frequency_rank=self._frequency.rank(candidate.term, target),
                            language=target,
                        )
                        for candidate in candidates
                    ]
                self._log_skipped(
                    user.id,
                    reason="no_candidate",
                    language=target,
                    topic=profile.topic,
                    cefr=profile.level,
                )
                return []

        existing = await self._cards.all_terms(user.id, language=target)
        fallbacks = choose_frequency_words(
            self._frequency,
            target,
            level=profile.level,
            exclude=shown | existing,
            limit=max(1, count),
        )
        if not fallbacks:
            self._log_skipped(
                user.id,
                reason="no_candidate",
                language=target,
                topic=None,
                cefr=profile.level,
            )
            return []
        prepared: list[PreparedSuggestion] = []
        for fallback in fallbacks:
            draft = CardDraft(
                term=fallback.term,
                translation="",
                language=resolve_target_language(target),
            )
            log.info(
                "suggestion_fallback",
                user_id=user.id,
                reason=llm_reason,
                term=fallback.term,
                language=draft.language,
                frequency_rank=fallback.rank,
                cefr=profile.level,
            )
            prepared.append(
                PreparedSuggestion(
                    draft=draft,
                    topic=None,
                    frequency_rank=fallback.rank,
                    language=target,
                )
            )
        return prepared

    async def publish_prepared(
        self,
        user: User,
        prepared: PreparedSuggestion,
        *,
        now: datetime | None = None,
    ) -> SuggestionOffer | None:
        """Store a prefetched candidate as the visible offer, if still allowed."""
        moment = ensure_utc(now) or utcnow()
        if not self._settings.enabled:
            self._log_skipped(user.id, reason="disabled", language=prepared.language)
            return None
        since = local_day_start(user.timezone, now=moment)
        blocked = await self._blocked_reason(user, since=since)
        if blocked is not None:
            self._log_skipped(user.id, reason=blocked, language=prepared.language)
            return None
        return await self._store_offer(user, prepared, moment=moment)

    async def replace(
        self,
        user: User,
        previous: WordSuggestion,
        *,
        now: datetime | None = None,
    ) -> SuggestionOffer | None:
        moment = ensure_utc(now) or utcnow()
        if previous.user_id != user.id or previous.status is not SuggestionStatus.OFFERED:
            return None
        language = resolve_target_language(previous.language)
        prepared = await self.prepare(user, language=language, count=1, now=moment)
        if not prepared:
            return None
        if not await self._suggestions.claim(previous, SuggestionStatus.REJECTED, at=moment):
            return None
        log.info(
            "suggestion_rejected",
            user_id=user.id,
            **_record_log_fields(previous),
        )
        return await self._store_offer(user, prepared[0], moment=moment)

    async def replace_prepared(
        self,
        user: User,
        previous: WordSuggestion,
        prepared: PreparedSuggestion,
        *,
        now: datetime | None = None,
    ) -> SuggestionOffer | None:
        """Move an offered candidate to a prefetched next one without a model call."""
        moment = ensure_utc(now) or utcnow()
        if previous.user_id != user.id or previous.status is not SuggestionStatus.OFFERED:
            return None
        language = resolve_target_language(previous.language)
        if resolve_target_language(prepared.language) != language:
            return None
        if not self._settings.enabled:
            self._log_skipped(user.id, reason="disabled", language=language)
            return None
        since = local_day_start(user.timezone, now=moment)
        blocked = await self._blocked_reason(user, since=since)
        if blocked is not None:
            self._log_skipped(user.id, reason=blocked, language=language)
            return None
        if not await self._suggestions.claim(previous, SuggestionStatus.REJECTED, at=moment):
            return None
        log.info(
            "suggestion_rejected",
            user_id=user.id,
            **_record_log_fields(previous),
        )
        return await self._store_offer(user, prepared, moment=moment)

    async def accept(
        self,
        user: User,
        suggestion: WordSuggestion,
        *,
        translation: str | None = None,
        now: datetime | None = None,
    ) -> Card | None:
        moment = ensure_utc(now) or utcnow()
        if suggestion.user_id != user.id or suggestion.status is not SuggestionStatus.OFFERED:
            return None
        draft = draft_from_dict(suggestion.draft)
        if not draft.translation:
            cleaned = flatten_line(translation or "", limit=TRANSLATION_LIMIT)
            if not cleaned:
                return None
            draft = dataclass_replace(draft, translation=cleaned).normalized()
        if not await self._suggestions.claim(suggestion, SuggestionStatus.ACCEPTED, at=moment):
            return None
        suggestion.draft = draft_to_dict(draft)
        try:
            deck = await self._card_service.default_deck(user)
            card = await self._card_service.add_draft(
                user,
                draft,
                deck=deck,
                source="suggested",
                now=moment,
            )
        except DuplicateCardError:
            await self._suggestions.resolve(
                suggestion,
                SuggestionStatus.DUPLICATE,
                at=moment,
            )
            log.info(
                "suggestion_duplicate",
                user_id=user.id,
                **_record_log_fields(suggestion),
            )
            return None
        await self._suggestions.resolve(
            suggestion,
            SuggestionStatus.ACCEPTED,
            card_id=card.id,
            at=moment,
        )
        log.info(
            "suggestion_accepted",
            user_id=user.id,
            card_id=card.id,
            **_record_log_fields(suggestion),
        )
        return card

    async def dismiss(
        self,
        user: User,
        suggestion: WordSuggestion,
        *,
        now: datetime | None = None,
    ) -> bool:
        moment = ensure_utc(now) or utcnow()
        if suggestion.user_id != user.id or suggestion.status is not SuggestionStatus.OFFERED:
            return False
        if not await self._suggestions.claim(suggestion, SuggestionStatus.DISMISSED, at=moment):
            return False
        log.info(
            "suggestion_dismissed",
            user_id=user.id,
            **_record_log_fields(suggestion),
        )
        return True

    async def _blocked_reason(self, user: User, *, since: datetime) -> str | None:
        shown_today = await self._suggestions.count_since(user.id, since=since)
        if shown_today >= self._settings.per_day:
            return "daily_limit"
        if await self._suggestions.had_dismissed_since(user.id, since=since):
            return "dismissed"
        return None

    async def _build_profile(self, user: User, *, language: str) -> _Profile:
        cards = await self._cards.forward_cards_for_language(user.id, language=language)
        level = _clean_level(user.level)
        if level is None:
            level = await self._cards.most_common_cefr(user.id, language=language)
        tags = _top_tags(cards)
        deck_topics = await self._deck_topics(user, cards)
        topic = _combine_themes(tags, deck_topics)
        seeds = _seed_terms(cards) if topic is None else []
        return _Profile(topic=topic, seeds=seeds, level=level)

    async def _deck_topics(self, user: User, cards: list[Card]) -> list[str]:
        deck_ids = {card.deck_id for card in cards}
        if not deck_ids:
            return []
        decks = await self._decks.list_for_user(user.id)
        topics: list[str] = []
        seen: set[str] = set()
        for deck in sorted(decks, key=lambda item: item.id):
            if deck.id not in deck_ids or not deck.topic:
                continue
            topic = flatten_line(
                deck.topic,
                limit=PROFILE_TOPIC_LIMIT,
                strip_brackets=True,
            )
            if not topic:
                continue
            key = topic.casefold()
            if key in seen:
                continue
            seen.add(key)
            topics.append(topic)
        return topics

    async def _store_offer(
        self,
        user: User,
        prepared: PreparedSuggestion,
        *,
        moment: datetime,
    ) -> SuggestionOffer:
        record = await self._suggestions.add(
            user_id=user.id,
            draft=prepared.draft,
            topic=prepared.topic,
            frequency_rank=prepared.frequency_rank,
            now=moment,
        )
        since = local_day_start(user.timezone, now=moment)
        shown_today = await self._suggestions.count_since(user.id, since=since)
        allow_another = shown_today < self._settings.per_day
        log.info(
            "suggestion_offered",
            user_id=user.id,
            term=record.term,
            language=record.language,
            topic=record.topic,
            frequency_rank=record.frequency_rank,
            cefr=prepared.draft.cefr,
        )
        return SuggestionOffer(
            record=record,
            draft=prepared.draft,
            allow_another=allow_another,
        )

    @staticmethod
    def _log_skipped(
        user_id: int,
        *,
        reason: str,
        language: str | None = None,
        topic: str | None = None,
        cefr: str | None = None,
    ) -> None:
        log.info(
            "suggestion_skipped",
            user_id=user_id,
            term=None,
            language=language,
            topic=topic,
            frequency_rank=None,
            cefr=cefr,
            reason=reason,
        )
