"""Persistence and lookups for auto word suggestions."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from eng_remember.domain.enums import CardDirection, SuggestionStatus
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
from eng_remember.repositories.users import TelegramProfile, UserRepository
from eng_remember.utils.time import utcnow
from tests.factories import schedule

DRAFT = CardDraft(
    term="revenue",
    translation="выручка",
    transcription="ˈrevənuː",
    part_of_speech="noun",
    example="Revenue grew.",
    examples=("Revenue grew.", "Annual revenue is up."),
    notes="business term",
    tags=("business", "money"),
    cefr="B2",
    frequency="common",
    language="eng",
)


@pytest.fixture
def suggestions(session: AsyncSession) -> SuggestionRepository:
    return SuggestionRepository(session)


@pytest.fixture
def cards(session: AsyncSession) -> CardRepository:
    return CardRepository(session)


@pytest.fixture
async def deck(session: AsyncSession, user: User) -> int:
    default = await DeckRepository(session).get_or_create_default(user.id, name="Основная колода")
    await session.commit()
    return default.id


async def other_user(session: AsyncSession, telegram_id: int = 999) -> User:
    created, _ = await UserRepository(session).get_or_create(
        TelegramProfile(telegram_id=telegram_id)
    )
    await session.commit()
    return created


async def add_card(
    cards: CardRepository,
    session: AsyncSession,
    user: User,
    deck_id: int,
    term: str,
    *,
    language: str = "eng",
    direction: CardDirection = CardDirection.FORWARD,
) -> Card:
    card = await cards.add(
        user_id=user.id,
        deck_id=deck_id,
        draft=CardDraft(term=term, translation=f"{term} по-русски", language=language),
        schedule=schedule(),
        direction=direction,
    )
    await session.commit()
    return card


async def resolved(
    suggestions: SuggestionRepository,
    user_id: int,
    term: str,
    status: SuggestionStatus,
    *,
    at: datetime,
    language: str = "eng",
) -> WordSuggestion:
    suggestion = await suggestions.add(
        user_id=user_id,
        draft=CardDraft(term=term, translation=term, language=language),
        now=at - timedelta(minutes=10),
    )
    await suggestions.resolve(suggestion, status, at=at)
    return suggestion


def test_repositories_package_exports_the_suggestion_api() -> None:
    from eng_remember import repositories

    assert "SuggestionRepository" in repositories.__all__
    assert "draft_from_dict" in repositories.__all__
    assert "draft_to_dict" in repositories.__all__
    assert repositories.SuggestionRepository is SuggestionRepository
    assert repositories.draft_from_dict is draft_from_dict
    assert repositories.draft_to_dict is draft_to_dict


class TestDraftSerialization:
    def test_draft_to_dict_keeps_every_field_with_json_lists(self) -> None:
        encoded = draft_to_dict(DRAFT)

        assert encoded["term"] == "revenue"
        assert encoded["translation"] == "выручка"
        assert encoded["transcription"] == "ˈrevənuː"
        assert encoded["part_of_speech"] == "noun"
        assert encoded["example"] == "Revenue grew."
        assert encoded["examples"] == ["Revenue grew.", "Annual revenue is up."]
        assert encoded["notes"] == "business term"
        assert encoded["tags"] == ["business", "money"]
        assert encoded["cefr"] == "B2"
        assert encoded["frequency"] == "common"
        assert encoded["language"] == "eng"

    def test_draft_from_dict_restores_and_normalizes_a_draft(self) -> None:
        restored = draft_from_dict(draft_to_dict(DRAFT))
        assert restored == DRAFT.normalized()

        cleaned = draft_from_dict(
            {
                "term": "  run ",
                "translation": " бежать ",
                "examples": ["Run home.", "Run fast."],
                "tags": [" it ", ""],
            }
        )
        assert cleaned == CardDraft(
            term="run",
            translation="бежать",
            example="Run home.",
            examples=("Run home.", "Run fast."),
            tags=("it",),
            language="eng",
        )


class TestSuggestionRepository:
    async def test_add_and_get_round_trip_every_draft_field(
        self,
        suggestions: SuggestionRepository,
        session: AsyncSession,
        user: User,
    ) -> None:
        now = utcnow()
        suggestion = await suggestions.add(
            user_id=user.id,
            draft=DRAFT,
            topic="бизнес",
            frequency_rank=412,
            now=now,
        )
        suggestion_id = suggestion.id
        user_id = user.id
        await session.commit()
        session.expire_all()

        loaded = await suggestions.get(suggestion_id, user_id=user_id)

        assert loaded is not None
        assert loaded.term == "revenue"
        assert loaded.language == "eng"
        assert loaded.status is SuggestionStatus.OFFERED
        assert loaded.topic == "бизнес"
        assert loaded.frequency_rank == 412
        assert loaded.created_at == now
        assert loaded.responded_at is None
        assert loaded.card_id is None
        assert loaded.draft["examples"] == ["Revenue grew.", "Annual revenue is up."]
        assert loaded.draft["tags"] == ["business", "money"]
        assert draft_from_dict(loaded.draft) == DRAFT.normalized()

    async def test_get_is_scoped_to_the_owner(
        self,
        suggestions: SuggestionRepository,
        session: AsyncSession,
        user: User,
    ) -> None:
        stranger = await other_user(session)
        suggestion = await suggestions.add(
            user_id=user.id,
            draft=DRAFT,
            topic=None,
            frequency_rank=None,
        )
        await session.commit()

        assert await suggestions.get(suggestion.id, user_id=user.id) is not None
        assert await suggestions.get(suggestion.id, user_id=stranger.id) is None

    async def test_count_since_counts_only_this_users_recent_rows(
        self,
        suggestions: SuggestionRepository,
        session: AsyncSession,
        user: User,
    ) -> None:
        stranger = await other_user(session)
        now = utcnow()
        since = now - timedelta(hours=1)
        for user_id, moment in (
            (user.id, now - timedelta(hours=2)),
            (user.id, since),
            (user.id, now),
            (stranger.id, now),
        ):
            await suggestions.add(
                user_id=user_id,
                draft=CardDraft(term=f"word-{moment.timestamp()}", translation="слово"),
                now=moment,
            )
        await session.commit()

        assert await suggestions.count_since(user.id, since=since) == 2
        assert await suggestions.count_since(stranger.id, since=since) == 1
        assert await suggestions.count_since(user.id, since=now + timedelta(minutes=1)) == 0

    async def test_had_dismissed_since_matches_only_dismissed_in_the_window(
        self,
        suggestions: SuggestionRepository,
        session: AsyncSession,
        user: User,
    ) -> None:
        stranger = await other_user(session)
        now = utcnow()
        since = now - timedelta(hours=1)
        await resolved(
            suggestions,
            user.id,
            "rejected",
            SuggestionStatus.REJECTED,
            at=now - timedelta(minutes=5),
        )
        await resolved(
            suggestions,
            user.id,
            "duplicate",
            SuggestionStatus.DUPLICATE,
            at=now - timedelta(minutes=5),
        )
        await resolved(
            suggestions, user.id, "old", SuggestionStatus.DISMISSED, at=now - timedelta(days=2)
        )
        await suggestions.add(
            user_id=user.id,
            draft=CardDraft(term="offered", translation="предложено"),
            now=now,
        )
        await resolved(
            suggestions,
            stranger.id,
            "foreign",
            SuggestionStatus.DISMISSED,
            at=now - timedelta(minutes=5),
        )
        await session.commit()

        assert await suggestions.had_dismissed_since(user.id, since=since) is False

        await resolved(
            suggestions,
            user.id,
            "dismissed",
            SuggestionStatus.DISMISSED,
            at=now - timedelta(minutes=1),
        )
        await session.commit()

        assert await suggestions.had_dismissed_since(user.id, since=since) is True

    async def test_terms_for_language_scopes_by_user_and_language_across_statuses(
        self,
        suggestions: SuggestionRepository,
        session: AsyncSession,
        user: User,
    ) -> None:
        stranger = await other_user(session)
        now = utcnow()
        await suggestions.add(
            user_id=user.id,
            draft=CardDraft(term="run", translation="бежать"),
            now=now,
        )
        accepted = await suggestions.add(
            user_id=user.id,
            draft=CardDraft(term="jump", translation="прыгать"),
            now=now,
        )
        await suggestions.resolve(accepted, SuggestionStatus.ACCEPTED, at=now)
        dismissed = await suggestions.add(
            user_id=user.id,
            draft=CardDraft(term="Skip", translation="пропустить"),
            now=now,
        )
        await suggestions.resolve(dismissed, SuggestionStatus.DISMISSED, at=now)
        await suggestions.add(
            user_id=user.id,
            draft=CardDraft(term="bonjour", translation="привет", language="fra"),
            now=now,
        )
        await suggestions.add(
            user_id=stranger.id,
            draft=CardDraft(term="foreign", translation="чужое"),
            now=now,
        )
        await session.commit()

        assert await suggestions.terms_for_language(user.id, language="eng") == {
            "run",
            "jump",
            "skip",
        }
        assert await suggestions.terms_for_language(user.id, language="fra") == {"bonjour"}
        assert await suggestions.terms_for_language(stranger.id, language="eng") == {"foreign"}
        assert await suggestions.terms_for_language(user.id, language="deu") == set()

    async def test_resolve_sets_status_responded_at_and_card(
        self,
        suggestions: SuggestionRepository,
        cards: CardRepository,
        session: AsyncSession,
        user: User,
        deck: int,
    ) -> None:
        now = utcnow()
        suggestion = await suggestions.add(
            user_id=user.id,
            draft=DRAFT,
            topic="бизнес",
            frequency_rank=10,
            now=now,
        )
        card = await add_card(cards, session, user, deck, "revenue")
        at = now + timedelta(minutes=1)

        result = await suggestions.resolve(
            suggestion,
            SuggestionStatus.ACCEPTED,
            card_id=card.id,
            at=at,
        )
        suggestion_id = suggestion.id
        user_id = user.id
        card_id = card.id
        await session.commit()
        session.expire_all()

        loaded = await suggestions.get(suggestion_id, user_id=user_id)
        assert result is suggestion
        assert loaded is not None
        assert loaded.status is SuggestionStatus.ACCEPTED
        assert loaded.responded_at == at
        assert loaded.card_id == card_id

    async def test_claim_only_transitions_an_offered_row_once(
        self,
        suggestions: SuggestionRepository,
        session: AsyncSession,
        user: User,
    ) -> None:
        at = datetime(2026, 5, 14, 12, 0, tzinfo=UTC)
        suggestion = await suggestions.add(
            user_id=user.id,
            draft=DRAFT,
            topic=None,
            frequency_rank=None,
            now=at - timedelta(minutes=1),
        )
        await session.commit()

        assert await suggestions.claim(suggestion, SuggestionStatus.ACCEPTED, at=at) is True
        await session.commit()
        assert suggestion.status is SuggestionStatus.ACCEPTED
        assert suggestion.responded_at == at

        assert await suggestions.claim(suggestion, SuggestionStatus.DISMISSED, at=at) is False
        await session.commit()
        loaded = await suggestions.get(suggestion.id, user_id=user.id)
        assert loaded is not None
        assert loaded.status is SuggestionStatus.ACCEPTED
        assert loaded.responded_at == at

    async def test_resolve_defaults_responded_at_to_now(
        self,
        suggestions: SuggestionRepository,
        session: AsyncSession,
        user: User,
    ) -> None:
        suggestion = await suggestions.add(
            user_id=user.id,
            draft=DRAFT,
            topic=None,
            frequency_rank=None,
        )
        before = utcnow()
        await suggestions.resolve(suggestion, SuggestionStatus.REJECTED)
        after = utcnow()

        assert suggestion.status is SuggestionStatus.REJECTED
        assert suggestion.responded_at is not None
        assert before <= suggestion.responded_at <= after
        assert suggestion.card_id is None


class TestCardLanguageHelpers:
    async def test_most_common_language_returns_none_without_cards(
        self, cards: CardRepository, user: User
    ) -> None:
        assert await cards.most_common_language(user.id) is None

    async def test_most_common_language_counts_forward_cards_only(
        self,
        cards: CardRepository,
        session: AsyncSession,
        user: User,
        deck: int,
    ) -> None:
        await add_card(cards, session, user, deck, "run", language="eng")
        for term in ("english-reverse-1", "english-reverse-2", "english-reverse-3"):
            await add_card(
                cards,
                session,
                user,
                deck,
                term,
                language="eng",
                direction=CardDirection.REVERSE,
            )
        await add_card(cards, session, user, deck, "courir", language="fra")
        await add_card(cards, session, user, deck, "manger", language="fra")

        assert await cards.most_common_language(user.id) == "fra"

    async def test_most_common_language_breaks_ties_alphabetically(
        self,
        cards: CardRepository,
        session: AsyncSession,
        user: User,
        deck: int,
    ) -> None:
        await add_card(cards, session, user, deck, "courir", language="fra")
        await add_card(cards, session, user, deck, "run", language="eng")

        assert await cards.most_common_language(user.id) == "eng"

    async def test_most_common_cefr_returns_none_without_forward_cards(
        self,
        cards: CardRepository,
        user: User,
    ) -> None:
        assert await cards.most_common_cefr(user.id, language="eng") is None

    async def test_most_common_cefr_filters_by_language_direction_and_ignores_null(
        self,
        cards: CardRepository,
        session: AsyncSession,
        user: User,
        deck: int,
    ) -> None:
        async def add_level(
            term: str,
            *,
            language: str,
            cefr: str | None,
            direction: CardDirection = CardDirection.FORWARD,
        ) -> None:
            card = await cards.add(
                user_id=user.id,
                deck_id=deck,
                draft=CardDraft(
                    term=term,
                    translation="x",
                    language=language,
                    cefr=cefr,
                ),
                schedule=schedule(),
                direction=direction,
            )
            assert card is not None

        await add_level("one", language="eng", cefr="B1")
        await add_level("two", language="eng", cefr="B1")
        await add_level("three", language="eng", cefr="A2")
        await add_level("reverse", language="eng", cefr="C2", direction=CardDirection.REVERSE)
        await add_level("none", language="eng", cefr=None)
        await add_level("french", language="fra", cefr="C1")
        await session.commit()

        assert await cards.most_common_cefr(user.id, language="eng") == "B1"
        assert await cards.most_common_cefr(user.id, language="deu") is None

    async def test_forward_cards_for_language_filters_and_orders_newest_first(
        self,
        cards: CardRepository,
        session: AsyncSession,
        user: User,
        deck: int,
    ) -> None:
        stranger = await other_user(session)
        stranger_deck = await DeckRepository(session).create(stranger.id, "Чужая колода")
        await session.commit()
        first = await add_card(cards, session, user, deck, "one", language="eng")
        second = await add_card(cards, session, user, deck, "two", language="eng")
        third = await add_card(cards, session, user, deck, "three", language="eng")
        await add_card(cards, session, user, deck, "quatre", language="fra")
        await add_card(
            cards,
            session,
            user,
            deck,
            "newest-reverse",
            language="eng",
            direction=CardDirection.REVERSE,
        )
        await add_card(cards, session, stranger, stranger_deck.id, "foreign", language="eng")

        limited = await cards.forward_cards_for_language(user.id, language="eng", limit=2)
        everything = await cards.forward_cards_for_language(user.id, language="eng")

        assert [card.id for card in limited] == [third.id, second.id]
        assert [card.id for card in everything] == [third.id, second.id, first.id]
