"""Behaviour that differs between PostgreSQL and the SQLite used elsewhere.

SQLite is enough for most of the suite, but three things are its own: it has no
``timestamptz``, no ``json`` type and no enforced foreign keys. Those are exactly
the places where a test that passes locally can still fail in production, so the
suite exercises them against a real PostgreSQL.

Run with ``make test-integration``; without ``TEST_DATABASE_URL`` the module is
skipped.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import pytest
from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

import eng_remember.models  # noqa: F401  — registers tables on Base.metadata
from eng_remember.bot.callbacks import DeckCB
from eng_remember.bot.dispatcher import build_dispatcher
from eng_remember.config import ReminderSettings, Settings
from eng_remember.db import Base, create_engine, create_session_factory
from eng_remember.domain.enums import CardDirection, CardState, ReviewRating, SuggestionStatus
from eng_remember.errors import ScheduleConflictError
from eng_remember.models.card import Card
from eng_remember.models.deck import Deck
from eng_remember.models.review import Review
from eng_remember.models.suggestion import WordSuggestion
from eng_remember.models.user import User
from eng_remember.repositories.cards import CardDraft, CardRepository
from eng_remember.repositories.users import TelegramProfile
from eng_remember.services.container import Services, build_services
from eng_remember.utils.time import utcnow
from tests.conftest import TEST_TOKEN, RecordingSession
from tests.factories import schedule
from tests.helpers import tap

pytestmark = pytest.mark.integration

DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "")


@pytest.fixture
async def pg_engine() -> AsyncIterator[AsyncEngine]:
    if not DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL is not set")

    settings = Settings(_env_file=None, database_url=DATABASE_URL)
    engine = create_engine(settings)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.drop_all)
            await connection.run_sync(Base.metadata.create_all)
        yield engine
    finally:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.drop_all)
        await engine.dispose()


@pytest.fixture
def pg_session_factory(pg_engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return create_session_factory(pg_engine)


@pytest.fixture
async def pg_session(
    pg_session_factory: async_sessionmaker[AsyncSession],
) -> AsyncIterator[AsyncSession]:
    async with pg_session_factory() as session:
        yield session


@pytest.fixture
async def pg_services(pg_session: AsyncSession) -> Services:
    return build_services(pg_session, Settings(_env_file=None, database_url=DATABASE_URL))


@pytest.fixture
async def pg_user(pg_session: AsyncSession) -> User:
    from eng_remember.repositories.users import UserRepository

    user, _ = await UserRepository(pg_session).get_or_create(
        TelegramProfile(telegram_id=100500, first_name="Tester")
    )
    await pg_session.commit()
    return user


async def test_timestamps_come_back_timezone_aware(
    pg_services: Services, pg_session: AsyncSession, pg_user: User
) -> None:
    """``timestamptz`` is the reason this module exists."""
    card = await pg_services.card_service.add_draft(
        pg_user, CardDraft(term="ubiquitous", translation="вездесущий")
    )
    await pg_session.commit()

    reloaded = await pg_services.cards.get(card.id, user_id=pg_user.id)

    assert reloaded is not None
    assert reloaded.due_at.tzinfo is not None
    assert reloaded.created_at.tzinfo is not None
    assert reloaded.schedule.due_at.tzinfo is not None


async def test_the_unique_constraint_includes_the_language(
    pg_services: Services, pg_session: AsyncSession, pg_user: User
) -> None:
    """``hotel`` may be English and French, but not twice in the same language."""
    french = await pg_services.card_service.add_draft(
        pg_user, CardDraft(term="hotel", translation="отель", language="fra")
    )
    english = await pg_services.card_service.add_draft(
        pg_user, CardDraft(term="hotel", translation="отель", language="eng")
    )
    await pg_session.commit()

    assert {french.language, english.language} == {"fra", "eng"}

    with pytest.raises(IntegrityError):
        await pg_services.cards.add(
            user_id=pg_user.id,
            deck_id=french.deck_id,
            draft=CardDraft(term="hotel", translation="отель", language="fra"),
            schedule=schedule(0),
            direction=CardDirection.FORWARD,
        )
    await pg_session.rollback()


async def test_case_insensitive_duplicate_rejected_by_db(
    pg_services: Services, pg_session: AsyncSession, pg_user: User
) -> None:
    """``run`` и ``Run`` — одно слово даже для базы, а не только для сервиса.

    The service already folds the case, so the card is inserted through the
    repository, which does no duplicate lookup: only the unique index stands
    between a race of two imports and two spellings of one word.
    """
    card = await pg_services.card_service.add_draft(
        pg_user, CardDraft(term="run", translation="бегать")
    )
    await pg_session.commit()

    with pytest.raises(IntegrityError):
        await pg_services.cards.add(
            user_id=pg_user.id,
            deck_id=card.deck_id,
            draft=CardDraft(term="Run", translation="бегать"),
            schedule=schedule(0),
            direction=CardDirection.FORWARD,
        )
    await pg_session.rollback()


async def test_the_review_flow_survives_a_real_scheduler(
    pg_services: Services, pg_session: AsyncSession, pg_user: User
) -> None:
    outcome = await pg_services.card_service.add_drafts(
        pg_user,
        [CardDraft(term=f"word{i}", translation=f"слово{i}") for i in range(3)],
    )
    await pg_session.commit()

    # A word added today is scheduled for the learner's next day: that is when it
    # is waiting, and a timestamptz round trip must survive that wait.
    arrives = outcome.added[0].due_at
    queue = await pg_services.review_service.build_queue(pg_user, now=arrives)
    assert len(queue.cards) == 3

    for card in queue.cards:
        await pg_services.review_service.answer(pg_user, card, ReviewRating.GOOD, now=arrives)
    await pg_session.commit()

    assert await pg_services.review_service.get_next(pg_user) is None
    today = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    assert await pg_services.reviews.count_since(pg_user.id, since=today) == 3


async def test_concurrent_answers_log_one_review(
    pg_session_factory: async_sessionmaker[AsyncSession],
    pg_services: Services,
    pg_session: AsyncSession,
    pg_user: User,
) -> None:
    """Two sessions answer the same card from one read state; only one may land.

    The loser must learn it lost rather than overwrite the winner's schedule,
    and the journal must keep exactly one answer.
    """
    card = await pg_services.card_service.add_draft(
        pg_user, CardDraft(term="race", translation="гонка")
    )
    await pg_session.commit()
    card_id = card.id
    user_id = pg_user.id
    settings = Settings(_env_file=None, database_url=DATABASE_URL)

    async def open_row(session: AsyncSession) -> tuple[User, Card]:
        user = await session.get(User, user_id)
        assert user is not None
        stale = await CardRepository(session).get(card_id, user_id=user_id)
        assert stale is not None
        return user, stale

    async with pg_session_factory() as first, pg_session_factory() as second:
        first_services = build_services(first, settings)
        second_services = build_services(second, settings)
        first_user, first_card = await open_row(first)
        second_user, second_card = await open_row(second)
        second_read = second_card.schedule

        await first_services.review_service.answer(first_user, first_card, ReviewRating.GOOD)
        second_write = asyncio.create_task(
            second_services.review_service.answer(second_user, second_card, ReviewRating.GOOD)
        )
        await first.commit()

        with pytest.raises(ScheduleConflictError):
            await second_write
        # The rejected UPDATE must not repaint the losing session's object: the
        # card there still shows exactly what it read, not the value it tried to
        # write and not the winner's schedule.
        assert second_card.schedule == second_read
        await second.rollback()

    async with pg_session_factory() as check:
        assert await check.scalar(select(func.count(Review.id))) == 1


async def test_word_suggestion_jsonb_round_trip_and_cascades(
    pg_services: Services, pg_session: AsyncSession, pg_user: User
) -> None:
    card = await pg_services.card_service.add_draft(
        pg_user, CardDraft(term="run", translation="бежать")
    )
    suggestion = await pg_services.suggestions.add(
        user_id=pg_user.id,
        draft=CardDraft(
            term="house",
            translation="дом",
            examples=("A house.", "The house is big."),
            tags=("home", "city"),
            cefr="A1",
            language="eng",
        ),
        topic="быт",
        frequency_rank=42,
        now=utcnow(),
    )
    await pg_services.suggestions.resolve(
        suggestion,
        SuggestionStatus.ACCEPTED,
        card_id=card.id,
        at=utcnow(),
    )
    await pg_session.commit()
    suggestion_id = suggestion.id
    card_id = card.id
    user_id = pg_user.id
    pg_session.expunge_all()

    loaded = await pg_services.suggestions.get(suggestion_id, user_id=user_id)

    assert loaded is not None
    assert loaded.draft["examples"] == ["A house.", "The house is big."]
    assert loaded.draft["tags"] == ["home", "city"]
    assert loaded.draft["language"] == "eng"
    assert loaded.draft["cefr"] == "A1"
    assert loaded.created_at.tzinfo is not None
    assert loaded.responded_at is not None and loaded.responded_at.tzinfo is not None
    assert loaded.card_id == card_id

    await pg_session.delete(card)
    await pg_session.commit()
    pg_session.expire_all()
    after_card_delete = await pg_services.suggestions.get(suggestion_id, user_id=user_id)
    assert after_card_delete is not None
    assert after_card_delete.card_id is None

    await pg_session.delete(pg_user)
    await pg_session.commit()
    remaining = await pg_session.scalar(
        select(func.count(WordSuggestion.id)).where(WordSuggestion.user_id == user_id)
    )
    assert remaining == 0


async def test_json_tags_round_trip(
    pg_services: Services, pg_session: AsyncSession, pg_user: User
) -> None:
    card = await pg_services.card_service.add_draft(
        pg_user,
        CardDraft(term="revenue", translation="выручка", tags=("business", "money")),
    )
    await pg_session.commit()
    pg_session.expunge_all()

    reloaded = await pg_services.cards.get(card.id, user_id=pg_user.id)

    assert reloaded is not None
    assert reloaded.tags == ["business", "money"]


async def test_normalized_draft_truncates_to_column_widths(
    pg_services: Services, pg_session: AsyncSession, pg_user: User
) -> None:
    """A 40-character part of speech must not fail at INSERT (the column is 32)."""
    part_of_speech = "adjective" * 5
    card = await pg_services.card_service.add_draft(
        pg_user,
        CardDraft(
            term="ubiquitous",
            translation="вездесущий",
            transcription="/" + "ɪ" * 200 + "/",
            part_of_speech=part_of_speech,
        ),
    )
    await pg_session.commit()
    pg_session.expunge_all()

    reloaded = await pg_services.cards.get(card.id, user_id=pg_user.id)

    assert reloaded is not None
    assert reloaded.part_of_speech == part_of_speech[:32]
    assert len(reloaded.transcription or "") == 128


async def test_the_state_check_constraint_is_enforced(
    pg_session: AsyncSession, pg_user: User
) -> None:
    """The enum is stored as text with a CHECK; Postgres actually enforces it."""
    with pytest.raises(IntegrityError):
        await pg_session.execute(
            text(
                "INSERT INTO cards (user_id, deck_id, term, translation, due_at, state, "
                "reps, lapses, is_suspended, created_at, updated_at) "
                "VALUES (:uid, 1, 'x', 'y', now(), 'nonsense', 0, 0, false, now(), now())"
            ),
            {"uid": pg_user.id},
        )


async def test_deleting_a_user_removes_its_data(
    pg_services: Services, pg_session: AsyncSession, pg_user: User
) -> None:
    """Cascades rely on the database; SQLite does not enforce them by default."""
    card = await pg_services.card_service.add_draft(
        pg_user, CardDraft(term="run", translation="бежать")
    )
    queue = await pg_services.review_service.build_queue(pg_user, now=card.due_at)
    await pg_services.review_service.answer(pg_user, queue.cards[0], ReviewRating.GOOD)
    await pg_session.commit()
    deck_id = card.deck_id

    await pg_session.delete(pg_user)
    await pg_session.commit()

    for table, column, value in (
        ("cards", "id", card.id),
        ("decks", "id", deck_id),
        ("reviews", "user_id", pg_user.id),
    ):
        remaining = await pg_session.scalar(
            text(f"SELECT count(*) FROM {table} WHERE {column} = :value"),
            {"value": value},
        )
        assert remaining == 0, f"{table} still has rows"


async def test_concurrent_get_or_create_reports_one_user(
    pg_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Two updates from an unknown account must not race into an IntegrityError.

    Telegram can deliver the first two messages of a new learner almost together;
    a check-then-insert turns that pair into a unique-constraint violation. The
    upsert must leave exactly one row, and exactly one caller may call itself the
    creator.
    """
    from eng_remember.repositories.users import UserRepository

    profile = TelegramProfile(telegram_id=100600, first_name="Racer")

    async def contact() -> tuple[User, bool]:
        async with pg_session_factory() as session:
            user, created = await UserRepository(session).get_or_create(profile)
            await session.commit()
            return user, created

    results = await asyncio.gather(contact(), contact())

    assert results[0][0].id == results[1][0].id
    assert {created for _, created in results} == {True, False}
    async with pg_session_factory() as check:
        rows = await check.scalar(
            select(func.count(User.id)).where(User.telegram_id == profile.telegram_id)
        )
    assert rows == 1


async def test_the_daily_new_card_budget_uses_real_timestamps(
    pg_services: Services, pg_session: AsyncSession, pg_user: User
) -> None:
    pg_user.new_cards_per_day = 1
    outcome = await pg_services.card_service.add_drafts(
        pg_user, [CardDraft(term=f"w{i}", translation=f"с{i}") for i in range(4)]
    )
    await pg_session.commit()

    # The budget is counted in the learner's days, so the whole scenario happens
    # on the day the words arrive rather than on the day they were typed in.
    arrives = outcome.added[0].due_at
    first = await pg_services.review_service.build_queue(pg_user, now=arrives)
    assert len(first.cards) == 1

    await pg_services.review_service.answer(pg_user, first.cards[0], ReviewRating.GOOD, now=arrives)
    await pg_session.commit()

    second = await pg_services.review_service.build_queue(pg_user, now=arrives)
    assert second.cards == []


async def test_introduced_counts_handles_several_boundaries(
    pg_services: Services, pg_session: AsyncSession, pg_user: User
) -> None:
    """Batched introduction counting against per-learner midnights.

    The query compares a collection of ``timestamptz`` values and applies
    ``HAVING min(reviewed_at)``; SQLite is more forgiving about those types, so
    the real column is exercised here.
    """
    from eng_remember.repositories.users import UserRepository

    other, _ = await UserRepository(pg_session).get_or_create(
        TelegramProfile(telegram_id=100501, first_name="Other")
    )
    now = utcnow()

    async def introduce(learner: User, term: str, hours_ago: float) -> None:
        deck = await pg_services.card_service.default_deck(learner)
        card = await pg_services.cards.add(
            user_id=learner.id,
            deck_id=deck.id,
            draft=CardDraft(term=term, translation="слово"),
            schedule=schedule(0),
        )
        await pg_services.reviews.add(
            Review(
                card_id=card.id,
                user_id=learner.id,
                rating=ReviewRating.GOOD,
                reviewed_at=now - timedelta(hours=hours_ago),
                state_before=CardState.LEARNING,
                state_after=CardState.LEARNING,
            )
        )

    # A fresh card each; the second card was already known before that learner's
    # own boundary, so it is not an introduction for them.
    await introduce(pg_user, "fresh", 0.1)
    await introduce(pg_user, "known", 30)
    await introduce(other, "fresh", 0.1)
    await introduce(other, "known", 2)
    await pg_session.commit()

    counted = await pg_services.reviews.introduced_counts(
        [pg_user.id, other.id],
        since_by_user={
            pg_user.id: now - timedelta(hours=12),
            other.id: now - timedelta(hours=1),
        },
    )

    assert counted == {pg_user.id: 1, other.id: 1}


async def test_a_card_keeps_its_instant_when_the_timezone_changes(
    pg_services: Services, pg_session: AsyncSession, pg_user: User
) -> None:
    """Shifting the daily boundary must not shift the stored instants."""
    card = await pg_services.card_service.add_draft(
        pg_user, CardDraft(term="run", translation="бежать")
    )
    await pg_session.commit()
    original_due = card.due_at
    card_id = card.id

    pg_user.timezone = "Pacific/Auckland"
    await pg_session.commit()

    reloaded: Card | None = await pg_services.cards.get(card_id, user_id=pg_user.id)
    assert reloaded is not None
    # The instance is already in the identity map; refresh forces the SELECT
    # that proves the value survived the round trip through timestamptz.
    await pg_session.refresh(reloaded)
    await pg_session.refresh(pg_user, attribute_names=["timezone"])

    assert reloaded.due_at == original_due
    assert reloaded.schedule.due_at == original_due
    assert reloaded.state is CardState.LEARNING
    assert pg_user.timezone == "Pacific/Auckland"


async def test_streak_row_round_trips_through_postgres(
    pg_services: Services, pg_session: AsyncSession, pg_user: User
) -> None:
    """``accounted_on`` is a ``date``: SQLite and Postgres both round-trip it,
    but only Postgres enforces the NOT NULL and the unique constraint."""
    transition = await pg_services.streak_service.record(pg_user)
    await pg_session.commit()

    from eng_remember.models.streak import Streak

    row = (await pg_session.scalars(select(Streak))).one()
    assert row.current == transition.state.current == 1
    assert row.accounted_on is not None


async def test_praise_history_survives_the_json_column(
    pg_services: Services, pg_session: AsyncSession, pg_user: User
) -> None:
    """The no-repeat rule depends on this JSON surviving a restart."""
    from eng_remember.domain.enums import ReviewRating

    for _ in range(5):
        pg_services.praise_service.pick(pg_user, rating=ReviewRating.GOOD)
    await pg_session.commit()
    pg_session.expire_all()

    reloaded = (await pg_session.scalars(select(User))).one()
    used = reloaded.praise_history["good"]
    assert len(used) == 5
    assert len(set(used)) == 5


async def test_the_deck_topic_is_stored_and_read_back(
    pg_services: Services, pg_session: AsyncSession, pg_user: User
) -> None:
    deck = await pg_services.card_service.default_deck(pg_user)
    await pg_services.decks.set_topic(deck, "медицина")
    await pg_session.commit()
    pg_session.expire_all()

    from eng_remember.models.deck import Deck

    reloaded = (await pg_session.scalars(select(Deck))).one()
    assert reloaded.topic == "медицина"


async def test_deleting_a_user_also_removes_the_streak(
    pg_services: Services, pg_session: AsyncSession, pg_user: User
) -> None:
    await pg_services.streak_service.record(pg_user)
    await pg_session.commit()

    await pg_session.delete(pg_user)
    await pg_session.commit()

    from eng_remember.models.streak import Streak

    assert (await pg_session.scalars(select(Streak))).all() == []


async def test_the_reminder_tick_works_against_postgres(
    pg_services: Services, pg_session: AsyncSession, pg_user: User
) -> None:
    """The candidate query mixes a date comparison, EXISTS and a time column —
    the parts where SQLite is most likely to be quietly more forgiving."""
    from eng_remember.services.reminders import build_reminder_service
    from tests.test_services_reminders import RecordingNotifier, give_streak, give_work, moment

    await give_work(pg_services, pg_user, due=2)
    await give_streak(pg_services, pg_session, pg_user, days=4)

    notifier = RecordingNotifier()
    service = build_reminder_service(pg_session, pg_services.settings, notifier)

    morning = await service.run(now=moment(9, 0))
    await pg_session.commit()
    assert morning.sent_count == 1

    evening = await service.run(now=moment(20, 0))
    await pg_session.commit()
    assert evening.sent_count == 1
    assert notifier.sent[-1].kind.value == "evening"

    pg_session.expire_all()
    reloaded = (await pg_session.scalars(select(User))).one()
    assert reloaded.last_reminder_on is not None
    assert reloaded.last_evening_reminder_on is not None


async def test_reminder_time_survives_the_postgres_time_column(
    pg_services: Services, pg_session: AsyncSession, pg_user: User
) -> None:
    """``time without time zone`` round-trips as a naive clock, which is what the
    comparison against the learner's local clock expects."""
    from datetime import time

    pg_user.reminder_time = time(6, 45)
    pg_user.evening_reminder_time = time(21, 15)
    await pg_session.commit()
    pg_session.expire_all()

    reloaded = (await pg_session.scalars(select(User))).one()
    assert reloaded.reminder_time == time(6, 45)
    assert reloaded.evening_reminder_time == time(21, 15)


async def test_llm_calls_has_the_user_created_index(pg_session: AsyncSession) -> None:
    rows = await pg_session.execute(
        text("SELECT indexname FROM pg_indexes WHERE tablename = 'llm_calls'")
    )

    assert "ix_llm_calls_user_id_created_at" in {row[0] for row in rows}


async def test_reviews_covering_index_exists(pg_session: AsyncSession) -> None:
    """Первые ответы группируются по карточке, ни разу не заглядывая в таблицу."""
    rows = await pg_session.execute(
        text(
            "SELECT indexdef FROM pg_indexes "
            "WHERE tablename = 'reviews' AND indexname = 'ix_reviews_user_id_card_id_reviewed_at'"
        )
    )

    definition = rows.scalar_one_or_none()
    assert definition is not None
    assert definition.endswith("(user_id, card_id, reviewed_at)")


async def test_the_llm_quota_window_uses_real_timestamps(
    pg_session: AsyncSession, pg_user: User
) -> None:
    """The budget gate counts only what is inside the rolling window.

    ``llm_calls.created_at`` is ``timestamptz`` against an aware cutoff — the
    comparison SQLite is most forgiving about. Rows older than the window must
    not count towards the limit, and fresh ones must.
    """
    from datetime import timedelta

    from eng_remember.config import LlmSettings
    from eng_remember.errors import LlmQuotaExceededError
    from eng_remember.models.llm_call import LlmCall
    from eng_remember.repositories.llm_calls import LlmCallRepository
    from eng_remember.services.llm.quota import QuotaLimitedClient
    from eng_remember.services.llm.schema import ParseResponse
    from tests.test_llm_quota import RecordingModel

    now = utcnow()
    recent = [
        LlmCall(
            user_id=pg_user.id,
            purpose="parse_message",
            provider_model="m",
            created_at=now - timedelta(minutes=5),
        )
        for _ in range(2)
    ]
    stale = [
        LlmCall(
            user_id=pg_user.id,
            purpose="parse_message",
            provider_model="m",
            created_at=now - timedelta(days=2),
        )
        for _ in range(3)
    ]
    pg_session.add_all([*recent, *stale])
    await pg_session.commit()

    async def call(limit: int) -> None:
        client = QuotaLimitedClient(
            RecordingModel(),
            calls=LlmCallRepository(pg_session),
            settings=LlmSettings(max_calls_per_day=limit, max_tokens_per_day=0),
        )
        await client.complete_json(
            purpose="parse_message",
            system="system",
            user="user",
            schema=ParseResponse,
            user_id=pg_user.id,
        )

    # Two calls happened within the day: a limit of two already refuses.
    with pytest.raises(LlmQuotaExceededError):
        await call(2)
    # A limit of three passes, so the two-day-old rows did not leak in.
    await call(3)


async def test_delete_older_than_prunes_only_old_on_postgres(
    pg_session: AsyncSession,
) -> None:
    """The retention DELETE compares ``timestamptz`` against an aware cutoff."""
    from datetime import timedelta

    from eng_remember.models.llm_call import LlmCall
    from eng_remember.repositories.llm_calls import LlmCallRepository

    now = utcnow()
    pg_session.add_all(
        [
            LlmCall(
                purpose="parse_message",
                provider_model="m",
                created_at=now - timedelta(days=91),
            ),
            LlmCall(
                purpose="parse_message",
                provider_model="m",
                created_at=now - timedelta(days=89),
            ),
        ]
    )
    await pg_session.commit()

    removed = await LlmCallRepository(pg_session).delete_older_than(now - timedelta(days=90))
    await pg_session.commit()

    assert removed == 1
    remaining = (await pg_session.scalars(select(func.count(LlmCall.id)))).one()
    assert remaining == 1


async def test_crash_mid_tick_keeps_committed_watermarks_on_postgres(
    pg_session: AsyncSession,
    pg_session_factory: async_sessionmaker[AsyncSession],
    pg_services: Services,
    pg_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A crash while fetching page two leaves page one's watermark committed.

    The unit suite proves this against SQLite; here the same batches cross real
    ``timestamptz`` columns and a second connection must see the first commit.
    """
    from datetime import time

    from eng_remember.repositories.users import UserRepository
    from eng_remember.services.reminders import build_reminder_service
    from tests.test_reminder_loop import RecordingNotifier

    settings = Settings(
        _env_file=None,
        database_url=DATABASE_URL,
        reminders=ReminderSettings(digest_enabled=False),
    )
    settings.reminders.batch_size = 1
    second, _ = await UserRepository(pg_session).get_or_create(
        TelegramProfile(telegram_id=100501, first_name="Second")
    )
    for learner in (pg_user, second):
        learner.reminder_time = time(0, 0)
        # Due yesterday, not next day: the tick below uses a simulated "today at
        # 09:00", and a card added through ``add_draft`` would not arrive until
        # tomorrow, leaving the learner with no work at that hour.
        deck = await pg_services.card_service.default_deck(learner)
        await pg_services.cards.add(
            user_id=learner.id,
            deck_id=deck.id,
            draft=CardDraft(term=f"due-{learner.id}", translation="повтор"),
            schedule=schedule(-1),
        )
    await pg_session.commit()

    notifier = RecordingNotifier()
    service = build_reminder_service(pg_session, settings, notifier)
    now = utcnow().replace(hour=9, minute=0, second=0, microsecond=0)

    original = UserRepository.list_reminder_candidates
    calls = 0

    async def flaky(self: UserRepository, **kwargs: Any) -> list[User]:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("database went away")
        return await original(self, **kwargs)

    monkeypatch.setattr(UserRepository, "list_reminder_candidates", flaky)

    with pytest.raises(RuntimeError):
        await service.run(now=now)

    async with pg_session_factory() as fresh:
        rows = (await fresh.scalars(select(User).order_by(User.id))).all()
    assert [row.id for row in rows] == [pg_user.id, second.id]
    assert rows[0].last_reminder_on is not None
    assert rows[1].last_reminder_on is None


async def test_deleting_a_deck_through_the_bot_removes_its_cards(
    pg_session_factory: async_sessionmaker[AsyncSession],
    pg_services: Services,
    pg_session: AsyncSession,
    pg_user: User,
) -> None:
    """Deleting a deck through the bot takes its cards with it.

    The repository deletes the cards explicitly (SQLite does not enforce FK
    cascades), so the assertion covers the handler and the repository statement;
    PostgreSQL's ``ON DELETE CASCADE`` is the schema-level backstop.
    """
    deck = await pg_services.decks.create(pg_user.id, "Книги")
    await pg_services.card_service.add_draft(
        pg_user, CardDraft(term="tome", translation="фолиант"), deck=deck
    )
    await pg_session.commit()

    settings = Settings(_env_file=None, database_url=DATABASE_URL)
    recording = RecordingSession()
    bot = Bot(
        token=TEST_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
        session=recording,
    )
    dispatcher = build_dispatcher(settings, pg_session_factory)

    await tap(dispatcher, bot, DeckCB(action="dl", deck_id=deck.id).pack())
    assert "Удалить колоду" in recording.last_text()
    await tap(dispatcher, bot, DeckCB(action="ok", deck_id=deck.id).pack(), update_id=11)

    async with pg_session_factory() as check:
        assert await check.get(Deck, deck.id) is None
        assert await check.scalar(select(func.count(Card.id)).where(Card.deck_id == deck.id)) == 0
