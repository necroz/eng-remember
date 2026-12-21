from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any, cast

from sqlalchemy import CursorResult, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from eng_remember.domain.enums import SuggestionStatus
from eng_remember.domain.languages import DEFAULT_LANGUAGE, resolve_target_language
from eng_remember.models.suggestion import WordSuggestion
from eng_remember.repositories.cards import CardDraft
from eng_remember.utils.time import ensure_utc, utcnow

__all__ = ["SuggestionRepository", "draft_from_dict", "draft_to_dict"]


def draft_to_dict(draft: CardDraft) -> dict[str, Any]:
    """Serialise a draft for the JSON column: tuples become JSON lists."""
    return {
        "term": draft.term,
        "translation": draft.translation,
        "transcription": draft.transcription,
        "part_of_speech": draft.part_of_speech,
        "example": draft.example,
        "examples": list(draft.examples),
        "notes": draft.notes,
        "tags": list(draft.tags),
        "cefr": draft.cefr,
        "frequency": draft.frequency,
        "language": draft.language,
    }


def draft_from_dict(payload: Mapping[str, Any]) -> CardDraft:
    """Rebuild a draft from the stored JSON, normalised like a fresh one."""
    return CardDraft(
        term=str(payload["term"]),
        translation=str(payload["translation"]),
        transcription=_optional_text(payload.get("transcription")),
        part_of_speech=_optional_text(payload.get("part_of_speech")),
        example=_optional_text(payload.get("example")),
        examples=tuple(str(item) for item in payload.get("examples") or ()),
        notes=_optional_text(payload.get("notes")),
        tags=tuple(str(item) for item in payload.get("tags") or ()),
        cefr=_optional_text(payload.get("cefr")),
        frequency=_optional_text(payload.get("frequency")),
        language=str(payload.get("language") or DEFAULT_LANGUAGE),
    ).normalized()


def _optional_text(value: object) -> str | None:
    return None if value is None else str(value)


class SuggestionRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(
        self,
        *,
        user_id: int,
        draft: CardDraft,
        topic: str | None = None,
        frequency_rank: int | None = None,
        now: datetime | None = None,
    ) -> WordSuggestion:
        cleaned = draft.normalized()
        suggestion = WordSuggestion(
            user_id=user_id,
            language=cleaned.language,
            term=cleaned.term,
            draft=draft_to_dict(cleaned),
            topic=topic,
            frequency_rank=frequency_rank,
            created_at=ensure_utc(now) if now is not None else utcnow(),
        )
        self._session.add(suggestion)
        await self._session.flush()
        return suggestion

    async def get(self, suggestion_id: int, *, user_id: int) -> WordSuggestion | None:
        stmt = select(WordSuggestion).where(
            WordSuggestion.id == suggestion_id,
            WordSuggestion.user_id == user_id,
        )
        return await self._session.scalar(stmt)

    async def count_since(self, user_id: int, *, since: datetime) -> int:
        """How many candidates were shown to the learner since a moment."""
        stmt = select(func.count(WordSuggestion.id)).where(
            WordSuggestion.user_id == user_id,
            WordSuggestion.created_at >= since,
        )
        return int(await self._session.scalar(stmt) or 0)

    async def had_dismissed_since(self, user_id: int, *, since: datetime) -> bool:
        """Whether "not now" was pressed in the window; other outcomes do not silence."""
        stmt = (
            select(WordSuggestion.id)
            .where(
                WordSuggestion.user_id == user_id,
                WordSuggestion.status == SuggestionStatus.DISMISSED,
                WordSuggestion.responded_at >= since,
            )
            .limit(1)
        )
        return await self._session.scalar(stmt) is not None

    async def terms_for_language(self, user_id: int, *, language: str) -> set[str]:
        """Case-folded terms in any status, for excluding already shown words."""
        stmt = select(WordSuggestion.term).where(
            WordSuggestion.user_id == user_id,
            WordSuggestion.language == resolve_target_language(language),
        )
        return {term.casefold() for term in (await self._session.scalars(stmt)).all()}

    async def claim(
        self,
        suggestion: WordSuggestion,
        status: SuggestionStatus,
        *,
        at: datetime | None = None,
    ) -> bool:
        """Atomically move an offered row to ``status``.

        Two updates handling the same button can both read the row as
        ``OFFERED``; only the one whose conditional UPDATE matches may act.
        A lost race refreshes the in-memory row so the caller can report the
        real terminal state.
        """
        moment = ensure_utc(at) if at is not None else utcnow()
        stmt = (
            update(WordSuggestion)
            .where(
                WordSuggestion.id == suggestion.id,
                WordSuggestion.user_id == suggestion.user_id,
                WordSuggestion.status == SuggestionStatus.OFFERED,
            )
            .values(status=status, responded_at=moment)
            .execution_options(synchronize_session=False)
        )
        result = await self._session.execute(stmt)
        if int(cast("CursorResult[Any]", result).rowcount or 0) == 0:
            await self._session.refresh(suggestion)
            return False
        suggestion.status = status
        suggestion.responded_at = moment
        return True

    async def resolve(
        self,
        suggestion: WordSuggestion,
        status: SuggestionStatus,
        *,
        card_id: int | None = None,
        at: datetime | None = None,
    ) -> WordSuggestion:
        suggestion.status = status
        suggestion.card_id = card_id
        suggestion.responded_at = ensure_utc(at) if at is not None else utcnow()
        await self._session.flush()
        return suggestion
