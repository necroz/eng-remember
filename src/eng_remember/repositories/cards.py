from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field, fields
from datetime import datetime
from typing import Any, cast

from sqlalchemy import (
    CursorResult,
    Select,
    and_,
    case,
    delete,
    exists,
    func,
    select,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy.sql.elements import ColumnElement

from eng_remember.domain.enums import CardDirection
from eng_remember.domain.examples import merge_examples
from eng_remember.domain.languages import DEFAULT_LANGUAGE, resolve_target_language
from eng_remember.domain.srs import CardSchedule
from eng_remember.domain.term_match import fold_term
from eng_remember.errors import ScheduleConflictError
from eng_remember.models.card import Card
from eng_remember.utils.time import ensure_utc

__all__ = ["COLUMN_WIDTHS", "CardDraft", "CardRepository", "QueueCounts"]

# Declared widths of the String fields a ``CardDraft`` carries. Text columns
# the draft also fills (translation, example, notes) are unbounded, so nothing
# is cut there; ``source``, ``direction`` and the scheduler's ``state`` are set
# by the repository, not the parser, and are not in the table.
# ``CardDraft.normalized()`` is the last stop before persistence: a value that
# slipped past its own layer — a CSV row, a model answer, a future caller — is
# cut to fit here instead of failing at INSERT time.
COLUMN_WIDTHS: dict[str, int] = {
    "term": 255,
    "language": 8,
    "transcription": 128,
    "part_of_speech": 32,
    "cefr": 2,
    "frequency": 8,
}

# Columns a :class:`CardSchedule` owns. ``update_schedule`` copies them onto the
# ORM object as committed values after the conditional write, so a successful
# answer needs no second UPDATE. Derived from the domain object so a new field
# cannot be written to the row and forgotten in the identity map.
_SCHEDULE_FIELDS = tuple(item.name for item in fields(CardSchedule))


@dataclass(frozen=True, slots=True)
class QueueCounts:
    """How much work waits for one learner."""

    due: int = 0
    new: int = 0

    @property
    def total(self) -> int:
        return self.due + self.new


@dataclass(frozen=True, slots=True)
class CardDraft:
    """Content of a card, before it is persisted.

    Deliberately separate from both the LLM output schema and the ORM model: the
    parser produces it, the repository consumes it, and neither has to know about
    the other.
    """

    term: str
    translation: str
    transcription: str | None = None
    part_of_speech: str | None = None
    example: str | None = None
    examples: tuple[str, ...] = field(default_factory=tuple)
    notes: str | None = None
    tags: tuple[str, ...] = field(default_factory=tuple)
    cefr: str | None = None
    frequency: str | None = None
    language: str = DEFAULT_LANGUAGE

    def normalized(self) -> CardDraft:
        """Trim whitespace; a trailing space must not create a duplicate card.

        The example list keeps its invariant here: the main example is the
        first element, so rotation always starts with the sentence the learner
        may have pinned themselves. Widths of the String columns are enforced
        here too, as the last stop before persistence.
        """
        examples = tuple(merge_examples(self.example, self.examples))
        return CardDraft(
            term=_fit(self.term, "term") or "",
            translation=self.translation.strip(),
            transcription=_fit(self.transcription, "transcription"),
            part_of_speech=_fit(self.part_of_speech, "part_of_speech"),
            example=examples[0] if examples else None,
            examples=examples,
            notes=_clean(self.notes),
            tags=tuple(tag.strip() for tag in self.tags if tag.strip()),
            cefr=_fit(self.cefr, "cefr"),
            frequency=_fit(self.frequency, "frequency"),
            language=_fit(resolve_target_language(self.language), "language") or DEFAULT_LANGUAGE,
        )


def _clean(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def _fit(value: str | None, column: str) -> str | None:
    """Trim and cut a value to the declared width of the column storing it."""
    cleaned = _clean(value)
    if cleaned is None:
        return None
    return cleaned[: COLUMN_WIDTHS[column]].rstrip() or None


def _unburied(since: datetime) -> ColumnElement[bool]:
    sibling = aliased(Card)
    return ~exists().where(
        sibling.user_id == Card.user_id,
        sibling.id != Card.id,
        func.lower(sibling.term) == func.lower(Card.term),
        sibling.language == Card.language,
        sibling.reps > 0,
        sibling.last_review_at >= since,
    )


class CardRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(
        self,
        *,
        user_id: int,
        deck_id: int,
        draft: CardDraft,
        schedule: CardSchedule,
        source: str = "manual",
        direction: CardDirection = CardDirection.FORWARD,
    ) -> Card:
        # Normalised here as well as in the service: this is the last point
        # before persistence, so no caller can store an untrimmed term and
        # quietly defeat duplicate detection.
        cleaned = draft.normalized()
        card = Card(
            user_id=user_id,
            deck_id=deck_id,
            term=cleaned.term,
            translation=cleaned.translation,
            language=cleaned.language,
            transcription=cleaned.transcription,
            part_of_speech=cleaned.part_of_speech,
            example=cleaned.example,
            examples=list(cleaned.examples),
            notes=cleaned.notes,
            tags=list(cleaned.tags),
            cefr=cleaned.cefr,
            frequency=cleaned.frequency,
            source=source,
            direction=direction,
            due_at=schedule.due_at,
        )
        card.apply_schedule(schedule)
        self._session.add(card)
        await self._session.flush()
        return card

    async def get(self, card_id: int, *, user_id: int) -> Card | None:
        stmt = select(Card).where(Card.id == card_id, Card.user_id == user_id)
        return await self._session.scalar(stmt)

    async def refresh(self, card: Card) -> Card | None:
        """Re-read a card's stored state, replacing what this session holds.

        Someone else may have committed an edit while a slow task kept its
        snapshot: the enrichment worker only learns about a sentence the learner
        added during the model call by asking the database again.
        ``populate_existing`` is what makes the query overwrite the identity-mapped
        instance instead of handing the stale object back.
        """
        stmt = (
            select(Card)
            .where(Card.id == card.id, Card.user_id == card.user_id)
            .execution_options(populate_existing=True)
        )
        return await self._session.scalar(stmt)

    async def find_by_term(
        self, user_id: int, term: str, language: str = DEFAULT_LANGUAGE
    ) -> Card | None:
        stmt = select(Card).where(
            Card.user_id == user_id,
            func.lower(Card.term) == term.strip().lower(),
            Card.language == resolve_target_language(language),
        )
        return await self._session.scalar(stmt)

    async def find_twin(self, card: Card) -> Card | None:
        """The same word in the other direction, if it exists."""
        stmt = select(Card).where(
            Card.user_id == card.user_id,
            Card.deck_id == card.deck_id,
            Card.term == card.term,
            Card.language == card.language,
            Card.direction == card.direction.flipped,
        )
        return await self._session.scalar(stmt)

    async def most_common_language(self, user_id: int) -> str | None:
        """Language of most forward cards; ties pick the alphabetically first."""
        stmt = (
            select(Card.language, func.count(Card.id))
            .where(
                Card.user_id == user_id,
                Card.direction == CardDirection.FORWARD,
            )
            .group_by(Card.language)
            .order_by(func.count(Card.id).desc(), Card.language.asc())
            .limit(1)
        )
        row = (await self._session.execute(stmt)).first()
        return str(row[0]) if row is not None else None

    async def most_common_cefr(self, user_id: int, *, language: str) -> str | None:
        """Most frequent CEFR label among forward cards of one language."""
        stmt = (
            select(Card.cefr, func.count(Card.id))
            .where(
                Card.user_id == user_id,
                Card.direction == CardDirection.FORWARD,
                Card.language == resolve_target_language(language),
                Card.cefr.is_not(None),
            )
            .group_by(Card.cefr)
            .order_by(func.count(Card.id).desc(), Card.cefr.asc())
            .limit(1)
        )
        row = (await self._session.execute(stmt)).first()
        return str(row[0]) if row is not None else None

    async def forward_cards_for_language(
        self,
        user_id: int,
        *,
        language: str,
        limit: int = 500,
    ) -> list[Card]:
        stmt = (
            select(Card)
            .where(
                Card.user_id == user_id,
                Card.direction == CardDirection.FORWARD,
                Card.language == resolve_target_language(language),
            )
            .order_by(Card.id.desc())
            .limit(limit)
        )
        return list((await self._session.scalars(stmt)).all())

    async def all_terms(
        self, user_id: int, *, limit: int = 5000, language: str | None = None
    ) -> set[str]:
        """Every term the learner has, case-folded.

        Used to filter suggestions. Personal collections are in the hundreds, so
        reading them once per discovery is cheaper than a per-suggestion query
        and gives exact de-duplication instead of approximate. A language limits
        the set to the words that would collide with a new card.
        """
        stmt = select(func.lower(Card.term)).where(Card.user_id == user_id)
        if language is not None:
            stmt = stmt.where(Card.language == resolve_target_language(language))
        stmt = stmt.limit(limit)
        return {fold_term(term) for term in (await self._session.scalars(stmt)).all()}

    async def existing_terms(
        self,
        user_id: int,
        terms: Sequence[str],
        language: str | None = None,
    ) -> set[str]:
        """Case-folded terms the user already has, for bulk duplicate filtering."""
        if not terms:
            return set()
        lowered = [term.strip().lower() for term in terms]
        stmt = select(func.lower(Card.term)).where(
            Card.user_id == user_id,
            func.lower(Card.term).in_(lowered),
        )
        if language is not None:
            stmt = stmt.where(Card.language == resolve_target_language(language))
        return {fold_term(term) for term in (await self._session.scalars(stmt)).all()}

    async def list_due(
        self,
        user_id: int,
        *,
        now: datetime,
        limit: int,
        deck_id: int | None = None,
    ) -> list[Card]:
        """Cards already in rotation whose interval has elapsed, earliest first."""
        stmt = self._queue_stmt(user_id, deck_id=deck_id).where(
            Card.reps > 0,
            Card.due_at <= now,
        )
        return list(
            (await self._session.scalars(stmt.order_by(Card.due_at, Card.id).limit(limit))).all()
        )

    async def list_new(
        self,
        user_id: int,
        *,
        now: datetime,
        limit: int,
        deck_id: int | None = None,
        bury_reviewed_since: datetime | None = None,
    ) -> list[Card]:
        """Cards that have never been answered and are not postponed.

        The ``due_at`` filter is what makes "later" work on a brand-new card:
        without it the card is postponed and handed straight back.

        ``bury_reviewed_since`` drops a new card whose sibling was answered
        after that moment: the second direction of a word practised today is
        not new material. The exclusion lives in SQL so a run of buried twins
        cannot exhaust a small candidate window.
        """
        if limit <= 0:
            return []
        stmt = self._queue_stmt(user_id, deck_id=deck_id).where(
            Card.reps == 0,
            Card.due_at <= now,
        )
        if bury_reviewed_since is not None:
            stmt = stmt.where(_unburied(bury_reviewed_since))
        return list((await self._session.scalars(stmt.order_by(Card.id).limit(limit))).all())

    async def queue_counts(
        self,
        user_ids: Sequence[int],
        *,
        now: datetime,
        bury_reviewed_since: datetime,
    ) -> dict[int, QueueCounts]:
        """Due and eligible new counts for learners sharing a local day boundary.

        Count due repetitions individually, and count at most one new direction
        per word and language. The caller applies each learner's daily budget.
        """
        if not user_ids:
            return {}

        due = case((Card.reps > 0, 1), else_=0)
        new = case((and_(Card.reps == 0, _unburied(bury_reviewed_since)), 1), else_=0)
        by_word = (
            select(Card.user_id, func.sum(due).label("due"), func.max(new).label("new"))
            .where(
                Card.user_id.in_(list(user_ids)),
                Card.is_suspended.is_(False),
                Card.due_at <= now,
            )
            .group_by(Card.user_id, func.lower(Card.term), Card.language)
            .subquery()
        )
        stmt = select(by_word.c.user_id, func.sum(by_word.c.due), func.sum(by_word.c.new)).group_by(
            by_word.c.user_id
        )
        rows = (await self._session.execute(stmt)).all()
        counted = {
            int(user_id): QueueCounts(due=int(due or 0), new=int(new or 0))
            for user_id, due, new in rows
        }
        return {user_id: counted.get(user_id, QueueCounts()) for user_id in user_ids}

    async def count_due(self, user_id: int, *, now: datetime, deck_id: int | None = None) -> int:
        stmt = select(func.count(Card.id)).where(
            Card.user_id == user_id,
            Card.is_suspended.is_(False),
            Card.reps > 0,
            Card.due_at <= now,
        )
        if deck_id is not None:
            stmt = stmt.where(Card.deck_id == deck_id)
        return int(await self._session.scalar(stmt) or 0)

    async def next_due_at(self, user_id: int, *, now: datetime) -> datetime | None:
        """When the earliest scheduled card comes back — for the empty-queue screen.

        Unseen cards count too: a word added today is scheduled for tomorrow, and
        that is exactly what a learner staring at an empty queue should be told.
        """
        stmt = select(func.min(Card.due_at)).where(
            Card.user_id == user_id,
            Card.is_suspended.is_(False),
            Card.due_at > now,
        )
        return ensure_utc(await self._session.scalar(stmt))

    async def count_new(self, user_id: int, *, now: datetime, deck_id: int | None = None) -> int:
        """New words waiting *now* — postponed ones are not in the queue.

        Counted per forward card: bury introduces one direction per word a day,
        so advertising both twins would promise twice the work a session can
        serve.
        """
        stmt = select(func.count(Card.id)).where(
            Card.user_id == user_id,
            Card.is_suspended.is_(False),
            Card.reps == 0,
            Card.due_at <= now,
            Card.direction == CardDirection.FORWARD,
        )
        if deck_id is not None:
            stmt = stmt.where(Card.deck_id == deck_id)
        return int(await self._session.scalar(stmt) or 0)

    async def count_for_user(
        self,
        user_id: int,
        *,
        deck_id: int | None = None,
        direction: CardDirection | None = None,
    ) -> int:
        stmt = select(func.count(Card.id)).where(Card.user_id == user_id)
        if deck_id is not None:
            stmt = stmt.where(Card.deck_id == deck_id)
        if direction is not None:
            stmt = stmt.where(Card.direction == direction)
        return int(await self._session.scalar(stmt) or 0)

    async def count_by_deck(self, user_id: int) -> dict[int, int]:
        stmt = (
            select(Card.deck_id, func.count(Card.id))
            .where(Card.user_id == user_id)
            .group_by(Card.deck_id)
        )
        return dict((await self._session.execute(stmt)).all())

    async def list_for_user(
        self,
        user_id: int,
        *,
        deck_id: int | None = None,
        direction: CardDirection | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[Card]:
        stmt = select(Card).where(Card.user_id == user_id)
        if deck_id is not None:
            stmt = stmt.where(Card.deck_id == deck_id)
        if direction is not None:
            stmt = stmt.where(Card.direction == direction)
        stmt = stmt.order_by(Card.term).offset(offset).limit(limit)
        return list((await self._session.scalars(stmt)).all())

    async def list_seen(
        self,
        user_id: int,
        *,
        limit: int = 500,
        direction: CardDirection | None = CardDirection.FORWARD,
    ) -> list[Card]:
        """Cards already in rotation. Order is deliberately whatever the
        database returns; the practice service does its own sampling."""
        stmt = select(Card).where(
            Card.user_id == user_id,
            Card.is_suspended.is_(False),
            Card.reps > 0,
        )
        if direction is not None:
            stmt = stmt.where(Card.direction == direction)
        return list((await self._session.scalars(stmt.limit(limit))).all())

    async def update_schedule(self, card: Card, schedule: CardSchedule) -> None:
        """Persist a schedule only if the card has not moved since it was read.

        The write is conditional on the ``reps`` the caller saw: two answers
        logged from the same read state both carry the same value, and only the
        first may land. The loser gets :class:`ScheduleConflictError` instead of
        silently overwriting the winner's schedule.

        The ORM object is updated only after the write succeeds, and through
        committed values: reassigning plain attributes would queue a second
        unconditional UPDATE for the next flush, which is exactly the write this
        check exists to prevent. For the same reason synchronization is disabled
        on the statement itself — the automatic strategies copy the new values
        onto an in-memory card even when the conditional UPDATE matched no row.
        """
        expected_reps = card.reps
        stmt = (
            update(Card)
            .where(Card.id == card.id, Card.reps == expected_reps)
            .values(
                due_at=schedule.due_at,
                state=schedule.state,
                step=schedule.step,
                stability=schedule.stability,
                difficulty=schedule.difficulty,
                last_review_at=schedule.last_review_at,
                reps=schedule.reps,
                lapses=schedule.lapses,
            )
        )
        result = await self._session.execute(stmt.execution_options(synchronize_session=False))
        if cast("CursorResult[Any]", result).rowcount == 0:
            # The conditional UPDATE matched nothing: the card was answered from
            # another flow, or it was deleted. Distinguish the two for the log;
            # the caller answers both with the stale-card page.
            still_there = await self._session.scalar(select(Card.id).where(Card.id == card.id))
            if still_there is None:
                raise ScheduleConflictError(card.id, deleted=True)
            raise ScheduleConflictError(card.id)
        for name in _SCHEDULE_FIELDS:
            set_committed_value(card, name, getattr(schedule, name))

    async def update_content(self, card: Card, draft: CardDraft) -> None:
        """Replace the editable text of a card; the schedule stays as it is.

        Normalised here, like :meth:`add`: an edit is the other way a value can
        reach the row, and it must not be the way an untrimmed or over-long one
        does. The term and the language are not assigned: the queue, the
        duplicate index and the reverse twin are keyed on them.
        """
        cleaned = draft.normalized()
        card.translation = cleaned.translation
        card.transcription = cleaned.transcription
        card.part_of_speech = cleaned.part_of_speech
        card.example = cleaned.example
        card.examples = list(cleaned.examples)
        card.notes = cleaned.notes
        card.tags = list(cleaned.tags)
        card.cefr = cleaned.cefr
        card.frequency = cleaned.frequency
        await self._session.flush()

    async def update_examples(self, card: Card, examples: list[str]) -> None:
        card.examples = list(examples)
        card.example = examples[0] if examples else None
        await self._session.flush()

    async def update_notes(self, card: Card, notes: str | None) -> None:
        card.notes = notes
        await self._session.flush()

    async def list_suspended(self, user_id: int, *, limit: int = 20) -> list[Card]:
        """Paused words once each — the forward card stands for its pair."""
        stmt = (
            select(Card)
            .where(
                Card.user_id == user_id,
                Card.is_suspended.is_(True),
                Card.direction == CardDirection.FORWARD,
            )
            .order_by(Card.term)
            .limit(limit)
        )
        return list((await self._session.scalars(stmt)).all())

    async def count_suspended(self, user_id: int) -> int:
        stmt = select(func.count(Card.id)).where(
            Card.user_id == user_id,
            Card.is_suspended.is_(True),
            Card.direction == CardDirection.FORWARD,
        )
        return int(await self._session.scalar(stmt) or 0)

    async def count_added_since(
        self,
        user_id: int,
        *,
        since: datetime,
        until: datetime | None = None,
        direction: CardDirection | None = None,
    ) -> int:
        stmt = select(func.count(Card.id)).where(
            Card.user_id == user_id,
            Card.created_at >= since,
        )
        if until is not None:
            stmt = stmt.where(Card.created_at < until)
        if direction is not None:
            stmt = stmt.where(Card.direction == direction)
        return int(await self._session.scalar(stmt) or 0)

    async def weakest(self, user_id: int, *, limit: int = 3) -> list[Card]:
        """The words that failed most, for the weekly digest.

        Forward cards only: a word is one entry, not two, however often each
        of its sides has been failed.
        """
        stmt = (
            select(Card)
            .where(
                Card.user_id == user_id,
                Card.again_count > 0,
                Card.direction == CardDirection.FORWARD,
            )
            .order_by(Card.again_count.desc(), Card.term)
            .limit(limit)
        )
        return list((await self._session.scalars(stmt)).all())

    async def count_due_within(self, user_id: int, *, now: datetime, until: datetime) -> int:
        """Cards already in rotation that come due in a window after ``now``."""
        stmt = select(func.count(Card.id)).where(
            Card.user_id == user_id,
            Card.is_suspended.is_(False),
            Card.reps > 0,
            Card.due_at > now,
            Card.due_at <= until,
        )
        return int(await self._session.scalar(stmt) or 0)

    async def set_suspended(self, card: Card, *, suspended: bool) -> None:
        card.is_suspended = suspended
        await self._session.flush()

    async def delete(self, card: Card) -> None:
        await self._session.delete(card)
        await self._session.flush()

    async def delete_all(self, user_id: int, *, deck_id: int | None = None) -> int:
        stmt = delete(Card).where(Card.user_id == user_id)
        if deck_id is not None:
            stmt = stmt.where(Card.deck_id == deck_id)
        result = await self._session.execute(stmt)
        return int(cast("CursorResult[Any]", result).rowcount or 0)

    @staticmethod
    def _queue_stmt(user_id: int, *, deck_id: int | None) -> Select[Card]:
        stmt = select(Card).where(
            Card.user_id == user_id,
            Card.is_suspended.is_(False),
        )
        if deck_id is not None:
            stmt = stmt.where(Card.deck_id == deck_id)
        return stmt
