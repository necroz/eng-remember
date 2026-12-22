"""Background preparation of new-word suggestions.

A review run that will end below the suggestion threshold starts generating
candidates as soon as its first card is shown. The model call happens in its own
session, so the review handler never waits for it while the learner is still
answering; when the run ends, only the first candidate is persisted and shown
immediately. The rest serve «Другое слово» without another model call until the
learner accepts one.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass

import structlog

from eng_remember.config import Settings
from eng_remember.db.engine import SessionFactory, session_scope
from eng_remember.domain.languages import resolve_target_language
from eng_remember.services.llm.client import LlmTransport
from eng_remember.services.suggestions import PreparedSuggestion

__all__ = ["PREFETCH_VARIANTS", "SuggestionPrefetcher"]

log = structlog.get_logger(__name__)

# Three candidates are prepared together: one shown at the end of the run and
# two instant replacements for «Другое слово».
PREFETCH_VARIANTS = 3


@dataclass(slots=True)
class _Pending:
    token: str
    language: str
    task: asyncio.Task[list[PreparedSuggestion]]


@dataclass(slots=True)
class _OfferPool:
    suggestion_id: int
    candidates: list[PreparedSuggestion]


def _consume_result(task: asyncio.Task[list[PreparedSuggestion]]) -> None:
    """Retrieve a finished task's outcome so cancellation or failure never warns."""
    if task.cancelled():
        return
    with contextlib.suppress(BaseException):
        task.exception()


class SuggestionPrefetcher:
    """Process-wide cache of in-flight and ready suggestion candidates.

    One instance is shared by every update and the background tasks it starts.
    Results live in memory only: if the process restarts before the learner
    presses a button, the callback falls back to the ordinary model path.
    """

    def __init__(
        self,
        *,
        session_factory: SessionFactory,
        settings: Settings,
        llm_transport: LlmTransport | None = None,
        llm_fallback_transport: LlmTransport | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings
        self._llm_transport = llm_transport
        self._llm_fallback_transport = llm_fallback_transport
        self._pending: dict[int, _Pending] = {}
        self._pools: dict[int, _OfferPool] = {}

    def start(self, *, user_id: int, token: str, language: str) -> None:
        """Begin preparing candidates for one review run without blocking."""
        previous = self._pending.pop(user_id, None)
        if previous is not None:
            previous.task.cancel()
        target = resolve_target_language(language)
        task = asyncio.create_task(
            self._prepare(user_id=user_id, language=target),
            name=f"suggestion-prefetch-{user_id}",
        )
        task.add_done_callback(_consume_result)
        self._pending[user_id] = _Pending(token=token, language=target, task=task)

    async def _prepare(self, *, user_id: int, language: str) -> list[PreparedSuggestion]:
        try:
            async with session_scope(self._session_factory) as session:
                # Imported lazily to keep container -> prefetcher -> container
                # from becoming an import cycle.
                from eng_remember.services.container import build_services

                services = build_services(
                    session,
                    self._settings,
                    llm_transport=self._llm_transport,
                    llm_fallback_transport=self._llm_fallback_transport,
                )
                user = await services.users.get(user_id)
                if user is None:
                    return []
                return await services.suggestion_service.prepare(
                    user,
                    language=language,
                    count=PREFETCH_VARIANTS,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning(
                "suggestion_prefetch_failed",
                user_id=user_id,
                language=language,
                error=str(exc),
            )
            return []

    async def take(
        self,
        *,
        user_id: int,
        token: str,
        language: str | None = None,
    ) -> list[PreparedSuggestion] | None:
        """Wait for this run's prepared candidates, or ``None`` if none were started.

        An empty list means preparation ran and found nothing (disabled, daily
        limit, or a failed model call); ``None`` means the caller should use the
        ordinary synchronous offer path.
        """
        entry = self._pending.get(user_id)
        if entry is None or entry.token != token:
            return None
        self._pending.pop(user_id, None)
        if language is not None and entry.language != resolve_target_language(language):
            entry.task.cancel()
            return None
        try:
            return await entry.task
        except asyncio.CancelledError:
            if entry.task.cancelled():
                return None
            raise

    def store_pool(
        self,
        user_id: int,
        suggestion_id: int,
        candidates: list[PreparedSuggestion],
    ) -> None:
        """Keep the remaining candidates tied to the currently offered row."""
        if not candidates:
            self._pools.pop(user_id, None)
            return
        self._pools[user_id] = _OfferPool(
            suggestion_id=suggestion_id,
            candidates=list(candidates),
        )

    def take_pool(self, user_id: int, suggestion_id: int) -> list[PreparedSuggestion] | None:
        """Remove and return the prepared remainder for one visible offer."""
        pool = self._pools.get(user_id)
        if pool is None or pool.suggestion_id != suggestion_id:
            return None
        self._pools.pop(user_id, None)
        return pool.candidates

    def discard_pool(self, user_id: int, suggestion_id: int | None = None) -> None:
        """Drop prepared replacements once an offer is accepted, dismissed or stale."""
        pool = self._pools.get(user_id)
        if pool is None:
            return
        if suggestion_id is None or pool.suggestion_id == suggestion_id:
            self._pools.pop(user_id, None)

    async def close(self) -> None:
        """Cancel outstanding prefetches on shutdown."""
        tasks = [entry.task for entry in self._pending.values()]
        self._pending.clear()
        self._pools.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
