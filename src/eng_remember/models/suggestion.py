from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, Enum, ForeignKey, Index, Integer, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from eng_remember.db.base import Base, TimestampMixin, UtcDateTime
from eng_remember.domain.enums import SuggestionStatus
from eng_remember.domain.languages import DEFAULT_LANGUAGE

_SUGGESTION_STATUS_TYPE = Enum(
    SuggestionStatus,
    name="suggestion_status",
    native_enum=False,
    length=16,
    values_callable=lambda enum: [member.name.lower() for member in enum],
)


class WordSuggestion(Base, TimestampMixin):
    """A new-word candidate offered to a learner, with its outcome.

    The full ``CardDraft`` is kept as JSON so accepting the suggestion does not
    ask the model again, and so later analysis can compare topics, frequency
    ranks and outcomes without joining the card that may or may not exist.
    """

    __tablename__ = "word_suggestions"
    __table_args__ = (Index("ix_word_suggestions_user_id_created_at", "user_id", "created_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    language: Mapped[str] = mapped_column(
        String(8),
        default=DEFAULT_LANGUAGE,
        server_default=DEFAULT_LANGUAGE,
    )
    term: Mapped[str] = mapped_column(String(255))
    draft: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"),
        default=dict,
    )
    topic: Mapped[str | None] = mapped_column(String(160))
    frequency_rank: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[SuggestionStatus] = mapped_column(
        _SUGGESTION_STATUS_TYPE,
        default=SuggestionStatus.OFFERED,
        server_default=SuggestionStatus.OFFERED.name.lower(),
    )
    card_id: Mapped[int | None] = mapped_column(ForeignKey("cards.id", ondelete="SET NULL"))
    responded_at: Mapped[datetime | None] = mapped_column(UtcDateTime)

    def __repr__(self) -> str:
        return f"<WordSuggestion id={self.id} term={self.term!r} status={self.status}>"
