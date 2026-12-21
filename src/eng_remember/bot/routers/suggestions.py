"""Buttons on an offered new-word candidate.

The offer message lives in the chat independently of the review session, so
every tap looks the stored suggestion up by id, checks the owner and that it is
still offered, and only then acts. Terminal outcomes edit the message in place
and clear its keyboard.
"""

from __future__ import annotations

from aiogram import Bot, F, Router
from aiogram.types import CallbackQuery

from eng_remember.bot import keyboards, rendering, texts
from eng_remember.bot.callbacks import SuggestCB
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
    ) -> None:
        suggestion = await offered_suggestion(query, callback_data, user, services)
        if suggestion is None:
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

        offer = await services.suggestion_service.replace(user, suggestion)
        if offer is None:
            if suggestion.status is not SuggestionStatus.OFFERED:
                await query.answer(texts.stale_button(), show_alert=True)
            else:
                await query.answer(texts.suggestion_another_failed(), show_alert=True)
            return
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

        await services.suggestion_service.dismiss(user, suggestion)
        if suggestion.status is not SuggestionStatus.DISMISSED:
            await query.answer(texts.stale_button(), show_alert=True)
            return
        await services.commit()
        await query.answer()
        await rendering.edit_or_send(
            query,
            texts.suggestion_dismissed(),
            bot=bot,
            reply_markup=keyboards.empty_keyboard(),
        )

    return router
