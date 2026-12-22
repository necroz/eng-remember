"""The review loop.

Flow: show the front of a due card → the learner types the translation (or taps
«Не знаю») → the answer is checked and graded, and the card with the verdict is
revealed in place → the next card is sent as a new message, so the previous
result stays in the chat history instead of being overwritten.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import structlog
from aiogram import Bot, F, Router
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardMarkup,
    Message,
    ReplyKeyboardMarkup,
)

from eng_remember.bot import keyboards, rendering, texts
from eng_remember.bot.callbacks import CardEditCB, CardEditStepCB, LeechCB, ReviewCB
from eng_remember.bot.rendering import callback_chat_id
from eng_remember.bot.states import (
    ANSWERED_KEY,
    ANSWERING_KEY,
    CARD_ID_KEY,
    EDIT_PREVIOUS_STATE_KEY,
    EDITED_EXAMPLE_KEY,
    EDITED_NOTES_KEY,
    EDITED_TRANSLATION_KEY,
    EXAMPLE_KEY,
    FRONT_MESSAGE_KEY,
    HINT_USED_KEY,
    REVIEW_LANGUAGE_KEY,
    SESSION_KEY,
    SESSION_LIMIT_KEY,
    SHOWN_AT_KEY,
    SHOWN_CARD_KEY,
    CardEdit,
    Review,
)
from eng_remember.domain.cloze import cloze
from eng_remember.domain.enums import ReviewRating
from eng_remember.domain.examples import pick_example
from eng_remember.domain.leech import next_level, should_offer
from eng_remember.errors import LlmError, LlmNotConfiguredError, ScheduleConflictError
from eng_remember.models.card import Card
from eng_remember.models.user import User
from eng_remember.services.container import Services
from eng_remember.utils.time import ensure_utc, utcnow

log = structlog.get_logger(__name__)

# Telegram timestamps carry whole seconds while the stored moment keeps
# microseconds, so an answer sent right after the front can look up to a second
# older than it. Anything beyond that was typed before this card appeared.
CLOCK_TOLERANCE = timedelta(seconds=1)

# The states one content edit passes through, in order. A callback is only
# allowed to act while one of them is active: a button left on an old result
# must not touch a card in the middle of another flow.
CARD_EDIT_STATES = frozenset(
    {
        CardEdit.translation.state,
        CardEdit.example.state,
        CardEdit.notes.state,
    }
)


async def _show_leech_error(
    query: CallbackQuery,
    card: Card,
    message: str,
    *,
    bot: Bot,
) -> None:
    """Replace «Готовлю…» with the explanation and the menu's buttons.

    The preparing edit takes the menu away before the model call, so every
    failure has to put it back: the message is the only place «Пауза» and
    «Оставить как есть» live, and a failed action must not strand the learner.
    """
    await rendering.edit_or_send(
        query,
        message,
        bot=bot,
        reply_markup=keyboards.leech_menu(card.id),
    )


def _edited(data: dict[str, Any], key: str) -> str | None:
    """A value the learner typed in an edit step, or ``None`` for "not edited".

    Empty and whitespace-only input is a skipped step; it must not blank the
    stored field.
    """
    value = data.get(key)
    return value if isinstance(value, str) and value else None


def build_router() -> Router:
    """Create the router and register its handlers.

    A factory rather than a module-level singleton: aiogram refuses to
    attach one Router to two Dispatchers, which would make a second
    dispatcher (a test harness, a second bot) impossible.
    """
    router = Router(name="review")

    # One model action per card at a time: a second tap on «Мнемоника» that is
    # already in flight must not buy a second call. The menu is edited away
    # before the call, and this set covers the taps that left the client before
    # that edit landed.
    preparing: set[tuple[int, str]] = set()

    @router.message(Command("review"))
    @router.message(F.text == texts.BTN_REVIEW)
    async def start_review(
        message: Message,
        bot: Bot,
        user: User,
        services: Services,
        state: FSMContext,
    ) -> None:
        await state.clear()
        session_limit = services.review_service.session_size()
        session_token = utcnow().isoformat()
        await state.update_data(
            {
                ANSWERED_KEY: 0,
                SESSION_KEY: session_token,
                SESSION_LIMIT_KEY: session_limit,
            }
        )

        queue = await services.review_service.build_queue(user, limit=session_limit)
        if not queue.cards:
            next_due = await services.cards.next_due_at(user.id, now=utcnow())
            # An empty queue is the moment practice exists for; it is only
            # offered when a quiz can actually be built.
            markup: ReplyKeyboardMarkup | InlineKeyboardMarkup
            if await services.practice.available(user):
                markup = keyboards.practice_offer()
            else:
                markup = keyboards.main_menu()
            await message.answer(texts.nothing_due(next_due), reply_markup=markup)
            await _maybe_suggest(bot, message.chat.id, user, services, language=None)
            return

        # A run that will end below the threshold is known before its first
        # card: prepare the new-word candidates while the learner answers, so
        # the suggestion does not make them wait at the end.
        if (
            len(queue.cards) < session_limit
            and len(queue.cards) < services.settings.suggestions.threshold_cards
            and services.suggestion_prefetch is not None
            and services.suggestion_service.available
            and services.settings.suggestions.per_day > 0
        ):
            services.suggestion_prefetch.start(
                user_id=user.id,
                token=session_token,
                language=queue.cards[-1].language,
            )
        await _send_front(bot, message.chat.id, queue.cards[0], state, services)

    @router.message(Review.awaiting_answer, Command("add"))
    @router.message(Review.awaiting_answer, F.text == texts.BTN_ADD)
    async def pause_for_add(_message: Message, state: FSMContext) -> None:
        """Adding words is leaving the review, not answering it.

        The state is dropped so the next typed message cannot be mistaken for an
        answer to a card that is no longer on screen, and the event is passed on
        to the capture router. The card stays due: «Повторять» brings it back.
        """
        await state.clear()
        raise SkipHandler

    @router.message(
        Review.awaiting_answer,
        F.text,
        ~F.text.startswith("/"),
        ~F.text.in_(texts.MAIN_MENU_BUTTONS),
    )
    async def answer_with_text(
        message: Message,
        bot: Bot,
        user: User,
        services: Services,
        state: FSMContext,
    ) -> None:
        text = (message.text or "").strip()
        if not text:
            await message.answer(texts.empty_answer())
            return

        data = await state.get_data()
        card_id = data.get(SHOWN_CARD_KEY)
        if not isinstance(card_id, int):
            return
        if data.get(ANSWERING_KEY) is not None:
            await message.answer(texts.already_checking())
            return

        sent_at = ensure_utc(message.date)
        shown_at = _parse_iso(data.get(SHOWN_AT_KEY))
        if sent_at is not None and shown_at is not None and sent_at + CLOCK_TOLERANCE < shown_at:
            # Typed while the previous card was still on screen: that answer was
            # already recorded, and grading this text against the new card would
            # corrupt both schedules. Saying so stops the learner from retyping.
            await message.answer(texts.answer_too_early())
            return

        await state.update_data({ANSWERING_KEY: card_id})
        card = await services.cards.get(card_id, user_id=user.id)
        if card is None:
            await message.answer(texts.card_unavailable())
            await _advance(bot, message.chat.id, user, services, state)
            return

        await _complete(
            bot=bot,
            chat_id=message.chat.id,
            user=user,
            services=services,
            state=state,
            card=card,
            typed=text,
            duration_seconds=_seconds_between(shown_at, sent_at),
        )

    @router.callback_query(ReviewCB.filter(F.action == "hint"))
    async def show_hint(
        query: CallbackQuery,
        callback_data: ReviewCB,
        bot: Bot,
        user: User,
        services: Services,
        state: FSMContext,
    ) -> None:
        """Reveal the example with the term blanked, and remember it was used.

        The tap only makes sense while its own card is on screen — the same
        freshness check as «Не знаю» keeps a leftover button in the chat history
        from putting a hint on someone else's card.
        """
        data = await state.get_data()
        if (
            await state.get_state() != Review.awaiting_answer.state
            or data.get(SHOWN_CARD_KEY) != callback_data.card_id
            or data.get(ANSWERING_KEY) is not None
        ):
            await query.answer(texts.stale_button(), show_alert=True)
            return
        if data.get(HINT_USED_KEY):
            await query.answer()
            return

        example = data.get(EXAMPLE_KEY)
        card = await services.cards.get(callback_data.card_id, user_id=user.id)
        if card is None or not isinstance(example, str) or not example:
            await query.answer(texts.hint_unavailable(), show_alert=True)
            return

        await query.answer()
        await state.update_data({HINT_USED_KEY: True})
        # The keyboard is passed back explicitly: an edit without one drops the
        # front's buttons, and «Не знаю» must survive the hint.
        await rendering.edit_or_send(
            query,
            texts.card_front(card, hint=cloze(example, card.term, card.language)),
            bot=bot,
            reply_markup=keyboards.review_prompt(card.id, hint=True),
        )

    @router.callback_query(ReviewCB.filter(F.action == "dont_know"))
    async def dont_know(
        query: CallbackQuery,
        callback_data: ReviewCB,
        bot: Bot,
        user: User,
        services: Services,
        state: FSMContext,
    ) -> None:
        data = await state.get_data()
        if (
            await state.get_state() != Review.awaiting_answer.state
            or data.get(SHOWN_CARD_KEY) != callback_data.card_id
            or data.get(ANSWERING_KEY) is not None
        ):
            await query.answer(texts.stale_button(), show_alert=True)
            return

        shown_at = _parse_iso(data.get(SHOWN_AT_KEY))
        await state.update_data({ANSWERING_KEY: callback_data.card_id})

        card = await services.cards.get(callback_data.card_id, user_id=user.id)
        if card is None:
            await query.answer(texts.card_unavailable(), show_alert=True)
            await _advance(bot, callback_chat_id(query), user, services, state)
            return

        await query.answer()
        await _complete(
            bot=bot,
            chat_id=callback_chat_id(query),
            user=user,
            services=services,
            state=state,
            card=card,
            typed=None,
            duration_seconds=_seconds_between(shown_at, utcnow()),
        )

    # Registered last and matched by the raw prefix: buttons left in the chat
    # history by the previous flow no longer parse into ReviewCB, and an
    # unanswered spinner is exactly the silence the rest of the bot avoids.
    @router.callback_query(F.data.startswith("rv:"))
    async def legacy_button(query: CallbackQuery) -> None:
        await query.answer(texts.stale_button(), show_alert=True)

    @router.callback_query(LeechCB.filter(F.action == "mnemonic"))
    @router.callback_query(LeechCB.filter(F.action == "example"))
    async def treat_with_the_model(
        query: CallbackQuery,
        callback_data: LeechCB,
        bot: Bot,
        user: User,
        services: Services,
    ) -> None:
        """The two actions that only a configured model can fulfil."""
        key = (callback_data.card_id, callback_data.action)
        if key in preparing:
            await query.answer(texts.leech_already_preparing(), show_alert=True)
            return
        preparing.add(key)
        try:
            await _treat(query, callback_data, bot=bot, user=user, services=services)
        finally:
            preparing.discard(key)

    async def _treat(
        query: CallbackQuery,
        callback_data: LeechCB,
        *,
        bot: Bot,
        user: User,
        services: Services,
    ) -> None:
        card = await services.cards.get(callback_data.card_id, user_id=user.id)
        if card is None:
            await query.answer(texts.card_unavailable(), show_alert=True)
            return
        # Say the work has started and take the buttons away before the model is
        # asked: the menu promised one tap per action, and a second tap must not
        # start a second call.
        await rendering.edit_or_send(
            query,
            texts.leech_preparing(),
            bot=bot,
            reply_markup=keyboards.empty_keyboard(),
        )
        try:
            if callback_data.action == "mnemonic":
                mnemonic = await services.enrichment.add_mnemonic(card=card, user_id=user.id)
                confirmation = texts.leech_mnemonic_done(card, mnemonic)
            else:
                example = await services.enrichment.add_example(card=card, user_id=user.id)
                confirmation = texts.leech_example_done(card, example)
        except LlmNotConfiguredError:
            await query.answer(texts.llm_required(), show_alert=True)
            await _show_leech_error(query, card, texts.llm_required(), bot=bot)
            return
        except LlmError as exc:
            log.warning(
                "leech_enrichment_failed",
                card_id=card.id,
                action=callback_data.action,
                error=str(exc),
            )
            await query.answer(texts.llm_failed(), show_alert=True)
            await _show_leech_error(query, card, texts.llm_failed(), bot=bot)
            return
        except Exception:
            # Not a failure the bot knows how to explain: the global handler
            # apologises. Before it does, the message must stop saying
            # «Готовлю…» and give the menu's decisions back.
            await _show_leech_error(query, card, texts.llm_failed(), bot=bot)
            raise

        await services.commit()
        await query.answer()
        await rendering.edit_or_send(query, confirmation, bot=bot)

    @router.callback_query(LeechCB.filter(F.action == "pause"))
    async def pause_leech(
        query: CallbackQuery,
        callback_data: LeechCB,
        bot: Bot,
        user: User,
        services: Services,
    ) -> None:
        card = await services.card_service.suspend(user, callback_data.card_id)
        if card is None:
            await query.answer(texts.card_unavailable(), show_alert=True)
            return
        await services.commit()
        await query.answer()
        await rendering.edit_or_send(query, texts.leech_paused(card), bot=bot)

    @router.callback_query(LeechCB.filter(F.action == "leave"))
    async def leave_leech(
        query: CallbackQuery,
        callback_data: LeechCB,
        bot: Bot,
        user: User,
        services: Services,
    ) -> None:
        card = await services.cards.get(callback_data.card_id, user_id=user.id)
        if card is None:
            await query.answer(texts.card_unavailable(), show_alert=True)
            return
        await query.answer()
        await rendering.edit_or_send(query, texts.leech_left(card), bot=bot)

    @router.callback_query(CardEditCB.filter())
    async def start_editing(
        query: CallbackQuery,
        callback_data: CardEditCB,
        bot: Bot,
        user: User,
        services: Services,
        state: FSMContext,
    ) -> None:
        """Open the edit dialogue on the card the result message belongs to.

        The review may still be waiting for the answer to the *next* card, so
        the state it stands in is remembered and put back when the edit is
        done: correcting a word must not cost the learner the rest of the run.
        """
        card = await services.cards.get(callback_data.card_id, user_id=user.id)
        if card is None:
            await query.answer(texts.card_unavailable(), show_alert=True)
            return

        # Read before the state changes: this is the flow to return to.
        previous = await state.get_state()
        # A second tap (callbacks are not deduplicated) would otherwise record
        # CardEdit itself as the flow to return to; leaving then restores a
        # zombie edit state that swallows the answer to the waiting card.
        if previous in CARD_EDIT_STATES:
            await query.answer(texts.stale_button(), show_alert=True)
            return
        await state.set_state(CardEdit.translation)
        await state.update_data(
            {
                CARD_ID_KEY: card.id,
                EDIT_PREVIOUS_STATE_KEY: previous,
                EDITED_TRANSLATION_KEY: None,
                EDITED_EXAMPLE_KEY: None,
                EDITED_NOTES_KEY: None,
            }
        )
        await query.answer()
        await bot.send_message(
            callback_chat_id(query),
            rendering.fit_text(texts.card_edit_translation(card)),
            reply_markup=keyboards.card_edit_step(card.id),
        )

    @router.message(
        CardEdit.translation,
        F.text,
        ~F.text.startswith("/"),
        ~F.text.in_(texts.MAIN_MENU_BUTTONS),
    )
    async def translation_typed(
        message: Message,
        bot: Bot,
        user: User,
        services: Services,
        state: FSMContext,
    ) -> None:
        # An empty message is a skipped step, not an empty translation: the
        # resume button is «Пропустить», and typing nothing does the same.
        value = (message.text or "").strip()
        if value:
            await state.update_data({EDITED_TRANSLATION_KEY: value})
        await _ask_example(message.chat.id, bot=bot, user=user, services=services, state=state)

    @router.message(
        CardEdit.example,
        F.text,
        ~F.text.startswith("/"),
        ~F.text.in_(texts.MAIN_MENU_BUTTONS),
    )
    async def example_typed(
        message: Message,
        bot: Bot,
        user: User,
        services: Services,
        state: FSMContext,
    ) -> None:
        value = (message.text or "").strip()
        if value:
            await state.update_data({EDITED_EXAMPLE_KEY: value})
        await _ask_notes(message.chat.id, bot=bot, user=user, services=services, state=state)

    @router.message(
        CardEdit.notes,
        F.text,
        ~F.text.startswith("/"),
        ~F.text.in_(texts.MAIN_MENU_BUTTONS),
    )
    async def notes_typed(
        message: Message,
        bot: Bot,
        user: User,
        services: Services,
        state: FSMContext,
    ) -> None:
        value = (message.text or "").strip()
        if value:
            await state.update_data({EDITED_NOTES_KEY: value})
        await _finish_editing(message.chat.id, bot=bot, user=user, services=services, state=state)

    @router.callback_query(CardEditStepCB.filter(F.action == "skip"))
    async def skip_edit_step(
        query: CallbackQuery,
        callback_data: CardEditStepCB,
        bot: Bot,
        user: User,
        services: Services,
        state: FSMContext,
    ) -> None:
        current = await state.get_state()
        if current not in CARD_EDIT_STATES or not await _owns_edit(state, callback_data):
            await query.answer(texts.stale_button(), show_alert=True)
            return

        await query.answer()
        chat_id = callback_chat_id(query)
        if current == CardEdit.translation.state:
            await _ask_example(chat_id, bot=bot, user=user, services=services, state=state)
        elif current == CardEdit.example.state:
            await _ask_notes(chat_id, bot=bot, user=user, services=services, state=state)
        else:
            await _finish_editing(chat_id, bot=bot, user=user, services=services, state=state)

    @router.callback_query(CardEditStepCB.filter(F.action == "finish"))
    async def finish_editing(
        query: CallbackQuery,
        callback_data: CardEditStepCB,
        bot: Bot,
        user: User,
        services: Services,
        state: FSMContext,
    ) -> None:
        if await state.get_state() not in CARD_EDIT_STATES or not await _owns_edit(
            state, callback_data
        ):
            await query.answer(texts.stale_button(), show_alert=True)
            return
        await query.answer()
        await _finish_editing(
            callback_chat_id(query), bot=bot, user=user, services=services, state=state
        )

    @router.callback_query(CardEditStepCB.filter(F.action == "cancel"))
    async def cancel_editing(
        query: CallbackQuery,
        callback_data: CardEditStepCB,
        bot: Bot,
        state: FSMContext,
    ) -> None:
        if await state.get_state() not in CARD_EDIT_STATES or not await _owns_edit(
            state, callback_data
        ):
            await query.answer(texts.stale_button(), show_alert=True)
            return
        await _leave_editing(state)
        await query.answer()
        await rendering.edit_or_send(query, texts.card_edit_cancelled(), bot=bot)

    async def _owns_edit(state: FSMContext, callback_data: CardEditStepCB) -> bool:
        """Whether this dialogue is about the card the button was drawn for."""
        data = await state.get_data()
        return data.get(CARD_ID_KEY) == callback_data.card_id

    async def _edit_card(state: FSMContext, user: User, services: Services) -> Card | None:
        """The card being edited, or ``None`` once it is gone or not ours.

        Read on every step rather than trusted from the first one: the card can
        be deleted in another flow while the questions are open.
        """
        data = await state.get_data()
        card_id = data.get(CARD_ID_KEY)
        if not isinstance(card_id, int):
            return None
        return await services.cards.get(card_id, user_id=user.id)

    async def _ask_example(
        chat_id: int, *, bot: Bot, user: User, services: Services, state: FSMContext
    ) -> None:
        card = await _edit_card(state, user, services)
        if card is None:
            await _leave_editing(state)
            await bot.send_message(chat_id, texts.card_unavailable())
            return
        await state.set_state(CardEdit.example)
        await bot.send_message(
            chat_id,
            rendering.fit_text(
                texts.card_edit_example(
                    card, example=pick_example(card.examples or [], card.example, card.reps)
                )
            ),
            reply_markup=keyboards.card_edit_step(card.id),
        )

    async def _ask_notes(
        chat_id: int, *, bot: Bot, user: User, services: Services, state: FSMContext
    ) -> None:
        card = await _edit_card(state, user, services)
        if card is None:
            await _leave_editing(state)
            await bot.send_message(chat_id, texts.card_unavailable())
            return
        await state.set_state(CardEdit.notes)
        await bot.send_message(
            chat_id,
            rendering.fit_text(texts.card_edit_notes(card)),
            reply_markup=keyboards.card_edit_step(card.id),
        )

    async def _finish_editing(
        chat_id: int, *, bot: Bot, user: User, services: Services, state: FSMContext
    ) -> None:
        data = await state.get_data()
        card_id = data.get(CARD_ID_KEY)
        card = None
        truncated = False
        if isinstance(card_id, int):
            edit = await services.card_service.update_content(
                user,
                card_id,
                translation=_edited(data, EDITED_TRANSLATION_KEY),
                example=_edited(data, EDITED_EXAMPLE_KEY),
                notes=_edited(data, EDITED_NOTES_KEY),
            )
            card, truncated = edit.card, edit.truncated
        if card is None:
            await _leave_editing(state)
            await bot.send_message(chat_id, texts.card_unavailable())
            return
        await services.commit()
        await _leave_editing(state)
        await bot.send_message(
            chat_id, rendering.fit_text(texts.card_edit_saved(card, truncated=truncated))
        )

    async def _leave_editing(state: FSMContext) -> None:
        """Drop the edit keys and return to whatever flow owned the chat."""
        data = await state.get_data()
        previous = data.get(EDIT_PREVIOUS_STATE_KEY)
        await state.update_data(
            {
                CARD_ID_KEY: None,
                EDITED_TRANSLATION_KEY: None,
                EDITED_EXAMPLE_KEY: None,
                EDITED_NOTES_KEY: None,
                EDIT_PREVIOUS_STATE_KEY: None,
            }
        )
        await state.set_state(previous if isinstance(previous, str) else None)

    async def _send_front(
        bot: Bot, chat_id: int, card: Card, state: FSMContext, services: Services
    ) -> None:
        # The example for this repetition is chosen once and remembered: the
        # hint and the revealed back must show the same sentence even though the
        # card's review counter moves between the front and the answer.
        example = pick_example(card.examples or [], card.example, card.reps)
        await state.set_state(Review.awaiting_answer)
        await state.update_data(
            {
                SHOWN_CARD_KEY: card.id,
                SHOWN_AT_KEY: utcnow().isoformat(),
                ANSWERING_KEY: None,
                EXAMPLE_KEY: example,
                HINT_USED_KEY: False,
            }
        )
        sent = await bot.send_message(
            chat_id,
            rendering.fit_text(texts.card_front(card)),
            reply_markup=keyboards.review_prompt(card.id, hint=example is not None),
        )
        await state.update_data({FRONT_MESSAGE_KEY: sent.message_id})

        # Older cards catch up on examples in the background; the current
        # repetition runs on whatever it already has.
        if services.enrichment.needs_examples(card):
            services.enrichment.enqueue(user_id=card.user_id, card_id=card.id)

    async def _complete(
        *,
        bot: Bot,
        chat_id: int,
        user: User,
        services: Services,
        state: FSMContext,
        card: Card,
        typed: str | None,
        duration_seconds: float | None,
    ) -> None:
        """Grade the answer, reveal the card and move on."""
        before = await state.get_data()
        hint_used = bool(before.get(HINT_USED_KEY))
        example = before.get(EXAMPLE_KEY)
        try:
            outcome = await services.grading_service.grade(
                user,
                card,
                typed=typed,
                duration_seconds=duration_seconds,
                hint_used=hint_used,
            )
        except ScheduleConflictError:
            # Another session answered this card first: the schedule write was
            # refused and no review was logged. That is a stale card, not a
            # broken bot — say so and move to the next one.
            log.warning("answer_conflict", user_id=user.id, card_id=card.id)
            await bot.send_message(chat_id, texts.card_unavailable())
            await _advance(bot, chat_id, user, services, state)
            return

        # While the model was checking, the learner may have paused the review,
        # restarted it or confirmed an import. The answer itself was given and is
        # recorded; re-arming this session over whatever exists now would scatter
        # a flow that started meanwhile.
        data = await state.get_data()
        if data.get(SESSION_KEY) != before.get(SESSION_KEY) or data.get(ANSWERING_KEY) != card.id:
            log.warning("answer_abandoned", user_id=user.id, card_id=card.id)
            return

        # Praise is chosen after the answer because reaching a round number
        # changes which bank it comes from.
        pick = services.praise_service.pick(
            user,
            rating=outcome.rating,
            milestone=outcome.answer.streak.milestone if outcome.answer.streak else None,
        )
        await services.commit()

        await state.update_data(
            {
                ANSWERED_KEY: int(data.get(ANSWERED_KEY, 0)) + 1,
                REVIEW_LANGUAGE_KEY: card.language,
            }
        )

        streak = outcome.answer.streak.state if outcome.answer.streak else None
        result = texts.answer_result(
            card,
            verdict=outcome.verdict,
            typed=outcome.typed,
            praise=texts.praise_line(
                pick.text,
                term=card.term,
                interval=outcome.answer.interval_text,
                streak=streak.current if streak else 0,
            ),
            interval_text=outcome.answer.interval_text,
            streak=streak.current if streak else 0,
            notes=texts.streak_notes(outcome.answer.streak),
            hint_used=hint_used,
            example=example if isinstance(example, str) else None,
        )
        front_message = data.get(FRONT_MESSAGE_KEY)
        await rendering.edit_message_or_send(
            bot,
            chat_id=chat_id,
            message_id=front_message if isinstance(front_message, int) else None,
            text=result,
            # The reveal is the moment a wrong translation becomes obvious, so
            # this is where the card offers to be corrected. The button outlives
            # the run: the message stays in the history and the card id travels
            # in the payload.
            reply_markup=keyboards.card_edit(card.id),
        )

        # A word that keeps failing earns an offer of help. The menu is a
        # message of its own so it survives the next card arriving.
        threshold = services.settings.review.leech_threshold
        if outcome.rating is ReviewRating.AGAIN and should_offer(
            card.again_count, card.leech_level, threshold=threshold
        ):
            card.leech_level = next_level(card.again_count, threshold=threshold)
            await services.commit()
            await bot.send_message(
                chat_id,
                texts.leech_offer(card),
                reply_markup=keyboards.leech_menu(card.id),
            )

        await _advance(bot, chat_id, user, services, state)

    async def _advance(
        bot: Bot, chat_id: int, user: User, services: Services, state: FSMContext
    ) -> None:
        data = await state.get_data()
        answered = int(data.get(ANSWERED_KEY, 0))
        goal = data.get(SESSION_LIMIT_KEY)
        reached_goal = isinstance(goal, int) and answered >= goal
        remembered = data.get(REVIEW_LANGUAGE_KEY)
        language = remembered if isinstance(remembered, str) else None
        session_token = data.get(SESSION_KEY)

        next_card = None if reached_goal else await services.review_service.get_next(user)
        if next_card is None:
            await state.clear()
            await bot.send_message(
                chat_id,
                texts.review_finished(answered),
                reply_markup=keyboards.main_menu(),
            )
            if not reached_goal and answered < services.settings.suggestions.threshold_cards:
                await _maybe_suggest(
                    bot,
                    chat_id,
                    user,
                    services,
                    language=language,
                    prefetch_token=session_token if isinstance(session_token, str) else None,
                )
            return
        await _send_front(bot, chat_id, next_card, state, services)

    async def _maybe_suggest(
        bot: Bot,
        chat_id: int,
        user: User,
        services: Services,
        *,
        language: str | None,
        prefetch_token: str | None = None,
    ) -> None:
        """Offer one new word after the queue is done; stay silent on failure."""
        prefetch = services.suggestion_prefetch
        prepared = None
        if prefetch is not None and prefetch_token is not None:
            prepared = await prefetch.take(
                user_id=user.id,
                token=prefetch_token,
                language=language,
            )
        if prepared is not None:
            if not prepared:
                return
            offer = await services.suggestion_service.publish_prepared(user, prepared[0])
            if offer is None:
                return
            if prefetch is not None:
                prefetch.store_pool(user.id, offer.record.id, prepared[1:])
        else:
            offer = await services.suggestion_service.offer(user, language=language)
            if offer is None:
                return
            if prefetch is not None:
                prefetch.store_pool(user.id, offer.record.id, [])
        await services.commit()
        await bot.send_message(
            chat_id,
            texts.suggestion_offer(offer.draft, topic=offer.record.topic),
            reply_markup=keyboards.suggestion_actions(
                offer.record.id,
                allow_another=offer.allow_another,
            ),
        )

    def _seconds_between(start: datetime | None, end: datetime | None) -> float | None:
        if start is None or end is None:
            return None
        return max(0.0, (end - start).total_seconds())

    def _parse_iso(value: object) -> datetime | None:
        if not isinstance(value, str):
            return None
        try:
            return ensure_utc(datetime.fromisoformat(value))
        except ValueError:
            return None

    return router
