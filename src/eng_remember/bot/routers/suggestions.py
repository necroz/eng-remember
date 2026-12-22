"""Buttons on an offered new-word candidate.

The offer message lives in the chat independently of the review session, so
every tap looks the stored suggestion up by id, checks the owner and that it is
still offered, and only then acts. Terminal outcomes edit the message in place
and clear its keyboard.
"""

from __future__ import annotations

from typing import cast

from aiogram import Bot, F, Router
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from eng_remember.bot import keyboards, rendering, texts
from eng_remember.bot.callbacks import SuggestCB
from eng_remember.bot.states import SUGGESTION_ID_KEY, Suggestion
from eng_remember.domain.enums import SuggestionStatus
from eng_remember.models.suggestion import WordSuggestion
from eng_remember.models.user import User
from eng_remember.services.container import Services


def build_router() -> Router:
    """Create the router and register its handlers."""
    router = Router(name="suggestions")

    async def offered_suggestion(
        query: CallbackQuery,
        callback_data: SuggestCB,
        user: User,
        services: Services,
    ) -> WordSuggestion | None:
        suggestion = await services.suggestions.get(
            callback_data.suggestion_id,
            user_id=user.id,
        )
        if suggestion is None or suggestion.status is not SuggestionStatus.OFFERED:
            await query.answer(texts.stale_button(), show_alert=True)
            return None
        return suggestion

    @router.callback_query(SuggestCB.filter(F.action == "accept"))
    async def accept_suggestion(
        query: CallbackQuery,
        callback_data: SuggestCB,
        bot: Bot,
        user: User,
        services: Services,
        state: FSMContext,
    ) -> None:
        suggestion = await offered_suggestion(query, callback_data, user, services)
        if suggestion is None:
            return

        prefetch = services.suggestion_prefetch
        if prefetch is not None:
            prefetch.discard_pool(user.id, suggestion.id)

        if services.suggestion_service.needs_translation(suggestion):
            await state.set_state(Suggestion.awaiting_translation)
            await state.update_data({SUGGESTION_ID_KEY: suggestion.id})
            await query.answer()
            await rendering.edit_or_send(
                query,
                texts.suggestion_translation_prompt(suggestion.term),
                bot=bot,
                reply_markup=keyboards.empty_keyboard(),
            )
            return

        card = await services.suggestion_service.accept(user, suggestion)
        if card is None and suggestion.status is not SuggestionStatus.DUPLICATE:
            await query.answer(texts.stale_button(), show_alert=True)
            return
        text = (
            texts.suggestion_accepted(suggestion.term)
            if card is not None
            else texts.suggestion_duplicate(suggestion.term)
        )
        await services.commit()
        await query.answer()
        await rendering.edit_or_send(
            query,
            text,
            bot=bot,
            reply_markup=keyboards.empty_keyboard(),
        )

    @router.message(Suggestion.awaiting_translation, F.text)
    async def translation_typed(
        message: Message,
        user: User,
        services: Services,
        state: FSMContext,
    ) -> None:
        text = (message.text or "").strip()
        if not text:
            await message.answer(texts.suggestion_translation_empty())
            return
        if text.startswith("/") or text in texts.MAIN_MENU_BUTTONS:
            await state.clear()
            raise SkipHandler
        data = await state.get_data()
        suggestion_id = data.get(SUGGESTION_ID_KEY)
        if not isinstance(suggestion_id, int):
            await state.clear()
            return
        suggestion = await services.suggestions.get(suggestion_id, user_id=user.id)
        if (
            suggestion is None
            or suggestion.status is not SuggestionStatus.OFFERED
            or not services.suggestion_service.needs_translation(suggestion)
        ):
            await state.clear()
            await message.answer(texts.stale_button(), reply_markup=keyboards.main_menu())
            return

        prefetch = services.suggestion_prefetch
        if prefetch is not None:
            prefetch.discard_pool(user.id, suggestion.id)
        card = await services.suggestion_service.accept(
            user,
            suggestion,
            translation=text,
        )
        await services.commit()
        await state.clear()
        if card is None:
            current_status = cast(SuggestionStatus, suggestion.status)
            text_out = (
                texts.suggestion_duplicate(suggestion.term)
                if current_status is SuggestionStatus.DUPLICATE
                else texts.stale_button()
            )
            await message.answer(text_out, reply_markup=keyboards.main_menu())
            return
        await message.answer(
            texts.suggestion_accepted(suggestion.term),
            reply_markup=keyboards.main_menu(),
        )

    @router.callback_query(SuggestCB.filter(F.action == "another"))
    async def another_suggestion(
        query: CallbackQuery,
        callback_data: SuggestCB,
        bot: Bot,
        user: User,
        services: Services,
    ) -> None:
        suggestion = await offered_suggestion(query, callback_data, user, services)
        if suggestion is None:
            return

        prefetch = services.suggestion_prefetch
        pool = prefetch.take_pool(user.id, suggestion.id) if prefetch is not None else None
        if pool:
            offer = await services.suggestion_service.replace_prepared(
                user,
                suggestion,
                pool[0],
            )
            if offer is None:
                if suggestion.status is not SuggestionStatus.OFFERED:
                    await query.answer(texts.stale_button(), show_alert=True)
                else:
                    await query.answer(texts.suggestion_another_failed(), show_alert=True)
                return
            if prefetch is not None:
                prefetch.store_pool(user.id, offer.record.id, pool[1:])
        else:
            offer = await services.suggestion_service.replace(user, suggestion)
            if offer is None:
                if suggestion.status is not SuggestionStatus.OFFERED:
                    await query.answer(texts.stale_button(), show_alert=True)
                else:
                    await query.answer(texts.suggestion_another_failed(), show_alert=True)
                return
            if prefetch is not None:
                prefetch.store_pool(user.id, offer.record.id, [])
        text = texts.suggestion_offer(offer.draft, topic=offer.record.topic)
        markup = keyboards.suggestion_actions(
            offer.record.id,
            allow_another=offer.allow_another,
        )
        await services.commit()
        await query.answer()
        await rendering.edit_or_send(query, text, bot=bot, reply_markup=markup)

    @router.callback_query(SuggestCB.filter(F.action == "dismiss"))
    async def dismiss_suggestion(
        query: CallbackQuery,
        callback_data: SuggestCB,
        bot: Bot,
        user: User,
        services: Services,
    ) -> None:
        suggestion = await offered_suggestion(query, callback_data, user, services)
        if suggestion is None:
            return

        if not await services.suggestion_service.dismiss(user, suggestion):
            await query.answer(texts.stale_button(), show_alert=True)
            return
        prefetch = services.suggestion_prefetch
        if prefetch is not None:
            prefetch.discard_pool(user.id, suggestion.id)
        await services.commit()
        await query.answer()
        await rendering.edit_or_send(
            query,
            texts.suggestion_dismissed(),
            bot=bot,
            reply_markup=keyboards.empty_keyboard(),
        )

    return router
