"""The new-word suggestion message and its buttons, driven through the dispatcher."""

from __future__ import annotations

from typing import Any

import pytest
from aiogram import Bot, Dispatcher
from aiogram.methods import AnswerCallbackQuery, EditMessageText
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from eng_remember.bot import keyboards, texts
from eng_remember.bot.callbacks import SuggestAction, SuggestCB
from eng_remember.bot.dispatcher import build_dispatcher
from eng_remember.config import Settings
from eng_remember.domain.enums import CardDirection, SuggestionStatus
from eng_remember.errors import LlmResponseError
from eng_remember.models.card import Card
from eng_remember.models.suggestion import WordSuggestion
from eng_remember.models.user import User
from eng_remember.repositories.cards import CardDraft
from eng_remember.repositories.suggestions import draft_from_dict
from eng_remember.repositories.users import TelegramProfile
from eng_remember.services.container import Services
from eng_remember.services.suggestions import SuggestionOffer
from eng_remember.utils.time import local_day_start, next_local_day_start, utcnow
from tests.conftest import RecordingSession
from tests.factories import (
    TEST_USER_ID,
    ScriptedClient,
    card_payload,
    expansion_payload,
)
from tests.helpers import send, tap


def last_callback_answer(recording: RecordingSession) -> AnswerCallbackQuery:
    answers = [m for m in recording.requests if isinstance(m, AnswerCallbackQuery)]
    assert answers, recording.requests
    return answers[-1]


async def seed_suggestion(
    services: Services,
    user: User,
    *,
    term: str = "house",
    translation: str = "дом",
    language: str = "eng",
    topic: str | None = "быт",
) -> WordSuggestion:
    record = await services.suggestions.add(
        user_id=user.id,
        draft=CardDraft(term=term, translation=translation, language=language),
        topic=topic,
    )
    await services.commit()
    return record


async def offer_from_llm(
    services: Services,
    llm: ScriptedClient,
    user: User,
    *,
    cards: list[dict[str, Any]],
    language: str = "eng",
    topic: str = "быт",
) -> SuggestionOffer:
    llm.push_expand(expansion_payload(cards, topic=topic))
    offer = await services.suggestion_service.offer(user, language=language)
    assert offer is not None
    await services.commit()
    return offer


def test_suggestion_actions_include_another_when_allowed() -> None:
    markup = keyboards.suggestion_actions(42, allow_another=True)
    rows = markup.inline_keyboard
    assert [len(row) for row in rows] == [1, 1, 1]
    buttons = [button for row in rows for button in row]
    assert [button.text for button in buttons] == [
        texts.BTN_SUGGEST_ACCEPT,
        texts.BTN_SUGGEST_ANOTHER,
        texts.BTN_SUGGEST_DISMISS,
    ]
    assert [button.callback_data for button in buttons] == [
        SuggestCB(action="accept", suggestion_id=42).pack(),
        SuggestCB(action="another", suggestion_id=42).pack(),
        SuggestCB(action="dismiss", suggestion_id=42).pack(),
    ]


def test_suggestion_actions_hide_another_when_not_allowed() -> None:
    markup = keyboards.suggestion_actions(42, allow_another=False)
    rows = markup.inline_keyboard
    assert [len(row) for row in rows] == [1, 1]
    buttons = [button for row in rows for button in row]
    assert [button.text for button in buttons] == [
        texts.BTN_SUGGEST_ACCEPT,
        texts.BTN_SUGGEST_DISMISS,
    ]
    callback_data = [button.callback_data or "" for button in buttons]
    assert not any(data.startswith("sg:another:") for data in callback_data)
    assert SuggestCB(action="accept", suggestion_id=42).pack() in callback_data
    assert SuggestCB(action="dismiss", suggestion_id=42).pack() in callback_data


def test_suggestion_offer_renders_the_card_and_escapes_the_topic() -> None:
    draft = CardDraft(
        term="<b>house</b>",
        translation="дом",
        transcription="haʊs",
        example="The house is big.",
        cefr="A1",
        frequency="common",
        language="eng",
    )

    text = texts.suggestion_offer(draft, topic="<i>быт</i>")

    assert "🌟 Вы делаете успехи — почти всё выучено!" in text
    assert "Добавить новое слово?" in text
    assert "&lt;b&gt;house&lt;/b&gt;" in text
    assert "<b>house</b>" not in text
    assert "дом" in text
    assert "The house is big." in text
    assert "🇬🇧 Английский" in text
    assert "A1 · частое" in text
    assert "<i>Тема: &lt;i&gt;быт&lt;/i&gt;</i>" in text
    assert "<i>быт</i>" not in text


def test_suggestion_offer_omits_the_topic_line_without_a_topic() -> None:
    text = texts.suggestion_offer(CardDraft(term="house", translation="дом"))

    assert "Тема:" not in text


def test_suggestion_offer_renders_frequency_fallback_without_translation() -> None:
    text = texts.suggestion_offer(CardDraft(term="<b>house</b>", translation="", language="eng"))

    assert "🌟 Вы делаете успехи — почти всё выучено!" in text
    assert "Модель недоступна" in text
    assert "частотност" in text
    assert "&lt;b&gt;house&lt;/b&gt;" in text
    assert "<b>house</b>" not in text
    assert "Нажмите «Добавить» и напишите перевод" in text


def test_suggestion_outcome_texts_are_exact_and_escape_terms() -> None:
    assert (
        texts.suggestion_accepted("<b>house</b>")
        == "✅ Добавил «&lt;b&gt;house&lt;/b&gt;» в колоду. "
        "Первое повторение — завтра."
    )
    assert (
        texts.suggestion_duplicate("<b>house</b>")
        == "«&lt;b&gt;house&lt;/b&gt;» уже есть в колоде."
    )
    assert texts.suggestion_dismissed() == "Хорошо, в другой раз."
    assert (
        texts.suggestion_another_failed()
        == "Не получилось подобрать другое слово — попробуйте позже."
    )


async def test_accept_adds_a_suggested_pair_and_confirms(
    dispatcher: Dispatcher,
    bot: Bot,
    recording: RecordingSession,
    services: Services,
    user: User,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user.timezone = "Europe/Berlin"
    await services.commit()
    record = await seed_suggestion(services, user, term="house")
    before = utcnow()

    await tap(
        dispatcher,
        bot,
        SuggestCB(action="accept", suggestion_id=record.id).pack(),
        update_id=300,
    )
    after = utcnow()

    async with session_factory() as check:
        stored = await check.get(WordSuggestion, record.id)
        assert stored is not None
        assert stored.status is SuggestionStatus.ACCEPTED
        cards = list((await check.scalars(select(Card).where(Card.user_id == user.id))).all())
        assert len(cards) == 2
        assert {card.direction for card in cards} == {
            CardDirection.FORWARD,
            CardDirection.REVERSE,
        }
        assert {card.source for card in cards} == {"suggested"}
        assert {card.term for card in cards} == {"house"}
        expected_due = {
            next_local_day_start("Europe/Berlin", now=before),
            next_local_day_start("Europe/Berlin", now=after),
        }
        assert {card.due_at for card in cards} <= expected_due
        forward = next(card for card in cards if card.direction is CardDirection.FORWARD)
        assert stored.card_id == forward.id

    assert isinstance(recording.outbound[-1], EditMessageText)
    assert recording.last_text() == texts.suggestion_accepted("house")
    assert "завтра" in recording.last_text()
    assert recording.last_button_data() == []
    assert not last_callback_answer(recording).show_alert


async def test_accept_of_an_existing_word_marks_duplicate_without_new_cards(
    dispatcher: Dispatcher,
    bot: Bot,
    recording: RecordingSession,
    services: Services,
    user: User,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await services.card_service.add_draft(user, CardDraft(term="house", translation="дом"))
    await services.commit()
    record = await seed_suggestion(services, user, term="house")

    await tap(
        dispatcher,
        bot,
        SuggestCB(action="accept", suggestion_id=record.id).pack(),
        update_id=300,
    )

    async with session_factory() as check:
        stored = await check.get(WordSuggestion, record.id)
        assert stored is not None
        assert stored.status is SuggestionStatus.DUPLICATE
        assert stored.card_id is None
        assert await check.scalar(select(func.count(Card.id)).where(Card.user_id == user.id)) == 2

    assert recording.last_text() == texts.suggestion_duplicate("house")
    assert "уже есть в колоде" in recording.last_text()
    assert recording.last_button_data() == []
    assert not await services.suggestions.had_dismissed_since(
        user.id, since=local_day_start(user.timezone)
    )


async def test_fallback_accept_asks_for_translation_and_saves_the_card(
    dispatcher: Dispatcher,
    bot: Bot,
    recording: RecordingSession,
    services: Services,
    user: User,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    record = await seed_suggestion(services, user, term="house", translation="")

    await tap(
        dispatcher,
        bot,
        SuggestCB(action="accept", suggestion_id=record.id).pack(),
        update_id=300,
    )

    async with session_factory() as check:
        stored = await check.get(WordSuggestion, record.id)
        assert stored is not None
        assert stored.status is SuggestionStatus.OFFERED
        assert await check.scalar(select(func.count(Card.id))) == 0
    assert isinstance(recording.outbound[-1], EditMessageText)
    assert recording.last_text() == texts.suggestion_translation_prompt("house")
    assert recording.last_button_data() == []
    assert not last_callback_answer(recording).show_alert

    await send(dispatcher, bot, "  дом  ", update_id=301)

    cards = None
    async with session_factory() as check:
        cards = list((await check.scalars(select(Card))).all())
        stored = await check.get(WordSuggestion, record.id)
    assert cards is not None and len(cards) == 2
    assert {card.term for card in cards} == {"house"}
    assert {card.translation for card in cards} == {"дом"}
    assert stored is not None
    assert stored.status is SuggestionStatus.ACCEPTED
    assert stored.draft["translation"] == "дом"
    assert recording.last_text() == texts.suggestion_accepted("house")


async def test_fallback_translation_rejects_blank_text_and_keeps_waiting(
    dispatcher: Dispatcher,
    bot: Bot,
    recording: RecordingSession,
    services: Services,
    user: User,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    record = await seed_suggestion(services, user, term="house", translation="")
    await tap(
        dispatcher,
        bot,
        SuggestCB(action="accept", suggestion_id=record.id).pack(),
        update_id=300,
    )

    await send(dispatcher, bot, "   ", update_id=301)

    assert recording.last_text() == texts.suggestion_translation_empty()
    async with session_factory() as check:
        stored = await check.get(WordSuggestion, record.id)
        assert stored is not None and stored.status is SuggestionStatus.OFFERED

    await send(dispatcher, bot, "дом", update_id=302)
    async with session_factory() as check:
        stored = await check.get(WordSuggestion, record.id)
        assert stored is not None and stored.status is SuggestionStatus.ACCEPTED


async def test_awaiting_translation_leaves_on_a_menu_button(
    dispatcher: Dispatcher,
    bot: Bot,
    recording: RecordingSession,
    services: Services,
    user: User,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    record = await seed_suggestion(services, user, term="house", translation="")
    await tap(
        dispatcher,
        bot,
        SuggestCB(action="accept", suggestion_id=record.id).pack(),
        update_id=300,
    )

    await send(dispatcher, bot, texts.BTN_STATS, update_id=301)

    async with session_factory() as check:
        stored = await check.get(WordSuggestion, record.id)
        assert stored is not None and stored.status is SuggestionStatus.OFFERED
        assert await check.scalar(select(func.count(Card.id))) == 0
    assert texts.suggestion_accepted("house") not in recording.sent_texts()


async def test_translation_typed_after_the_offer_is_resolved_is_stale(
    dispatcher: Dispatcher,
    bot: Bot,
    recording: RecordingSession,
    services: Services,
    user: User,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    record = await seed_suggestion(services, user, term="house", translation="")
    await tap(
        dispatcher,
        bot,
        SuggestCB(action="accept", suggestion_id=record.id).pack(),
        update_id=300,
    )
    await services.suggestions.resolve(record, SuggestionStatus.DISMISSED)
    await services.commit()

    await send(dispatcher, bot, "дом", update_id=301)

    assert recording.last_text() == texts.stale_button()
    async with session_factory() as check:
        stored = await check.get(WordSuggestion, record.id)
        assert stored is not None and stored.status is SuggestionStatus.DISMISSED
        assert await check.scalar(select(func.count(Card.id))) == 0


async def test_a_repeated_accept_tap_is_stale_and_adds_no_second_pair(
    dispatcher: Dispatcher,
    bot: Bot,
    recording: RecordingSession,
    services: Services,
    user: User,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    record = await seed_suggestion(services, user, term="house")
    data = SuggestCB(action="accept", suggestion_id=record.id).pack()
    await tap(dispatcher, bot, data, update_id=300)
    outbound_before = len(recording.outbound)

    await tap(dispatcher, bot, data, update_id=301)

    answer = last_callback_answer(recording)
    assert answer.show_alert is True
    assert answer.text == texts.stale_button()
    assert len(recording.outbound) == outbound_before
    async with session_factory() as check:
        assert await check.scalar(select(func.count(Card.id))) == 2


@pytest.mark.parametrize("action", ["accept", "another", "dismiss"])
async def test_a_resolved_suggestion_button_is_stale(
    action: SuggestAction,
    dispatcher: Dispatcher,
    bot: Bot,
    recording: RecordingSession,
    services: Services,
    user: User,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    record = await seed_suggestion(services, user, term="house")
    await services.suggestions.resolve(record, SuggestionStatus.DISMISSED)
    await services.commit()

    await tap(
        dispatcher,
        bot,
        SuggestCB(action=action, suggestion_id=record.id).pack(),
        update_id=300,
    )

    answer = last_callback_answer(recording)
    assert answer.show_alert is True
    assert answer.text == texts.stale_button()
    assert recording.outbound == []
    async with session_factory() as check:
        assert await check.scalar(select(func.count(Card.id))) == 0


async def test_a_foreign_suggestion_id_is_stale(
    dispatcher: Dispatcher,
    bot: Bot,
    recording: RecordingSession,
    services: Services,
    user: User,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    other, _ = await services.users.get_or_create(
        TelegramProfile(telegram_id=TEST_USER_ID + 1, first_name="Other")
    )
    await services.commit()
    foreign = await seed_suggestion(services, other, term="run", translation="бежать")

    await tap(
        dispatcher,
        bot,
        SuggestCB(action="accept", suggestion_id=foreign.id).pack(),
        update_id=300,
    )

    answer = last_callback_answer(recording)
    assert answer.show_alert is True
    assert answer.text == texts.stale_button()
    assert recording.outbound == []
    async with session_factory() as check:
        stored = await check.get(WordSuggestion, foreign.id)
        assert stored is not None
        assert stored.status is SuggestionStatus.OFFERED
        assert await check.scalar(select(func.count(Card.id))) == 0


async def test_another_replaces_the_offer_with_a_new_candidate_of_the_same_language(
    llm_dispatcher: Dispatcher,
    llm: ScriptedClient,
    bot: Bot,
    recording: RecordingSession,
    llm_services: Services,
    user: User,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    offer = await offer_from_llm(
        llm_services,
        llm,
        user,
        cards=[card_payload("bonjour", "здравствуйте")],
        language="fra",
        topic="приветствия",
    )
    old_id = offer.record.id
    # The model repeats the rejected word; the stored exclusion must drop it at
    # the bot layer too, not just in the service unit test.
    llm.push_expand(
        expansion_payload(
            [card_payload("bonjour", "здравствуйте"), card_payload("merci", "спасибо")],
            topic="приветствия",
        )
    )

    await tap(
        llm_dispatcher,
        bot,
        SuggestCB(action="another", suggestion_id=old_id).pack(),
        update_id=300,
    )

    async with session_factory() as check:
        previous = await check.get(WordSuggestion, old_id)
        assert previous is not None
        assert previous.status is SuggestionStatus.REJECTED
        fresh = await check.scalar(
            select(WordSuggestion).where(
                WordSuggestion.user_id == user.id,
                WordSuggestion.status == SuggestionStatus.OFFERED,
            )
        )
        assert fresh is not None
        assert fresh.id != old_id
        assert fresh.language == "fra"
        assert fresh.term == "merci"
        new_id = fresh.id
        new_draft = fresh.draft
        new_topic = fresh.topic

    assert "Target language: French (fra)." in llm.last_prompt()
    assert "bonjour" not in llm.last_prompt()
    assert llm.calls[-1]["purpose"] == "suggest_words"
    text = recording.last_text()
    assert isinstance(recording.outbound[-1], EditMessageText)
    assert text == texts.suggestion_offer(draft_from_dict(new_draft), topic=new_topic)
    assert "merci" in text
    assert "bonjour" not in text
    assert [button.text for button in recording.last_buttons()] == [
        texts.BTN_SUGGEST_ACCEPT,
        texts.BTN_SUGGEST_ANOTHER,
        texts.BTN_SUGGEST_DISMISS,
    ]
    assert recording.last_button_data() == [
        SuggestCB(action="accept", suggestion_id=new_id).pack(),
        SuggestCB(action="another", suggestion_id=new_id).pack(),
        SuggestCB(action="dismiss", suggestion_id=new_id).pack(),
    ]
    assert not last_callback_answer(recording).show_alert


async def test_another_falls_back_to_frequency_when_the_model_fails(
    llm_dispatcher: Dispatcher,
    llm: ScriptedClient,
    bot: Bot,
    recording: RecordingSession,
    llm_services: Services,
    user: User,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    offer = await offer_from_llm(
        llm_services,
        llm,
        user,
        cards=[card_payload("house", "дом")],
    )
    llm.push_expand(LlmResponseError("model down"))

    await tap(
        llm_dispatcher,
        bot,
        SuggestCB(action="another", suggestion_id=offer.record.id).pack(),
        update_id=300,
    )

    async with session_factory() as check:
        previous = await check.get(WordSuggestion, offer.record.id)
        assert previous is not None
        assert previous.status is SuggestionStatus.REJECTED
        fresh = await check.scalar(
            select(WordSuggestion).where(
                WordSuggestion.user_id == user.id,
                WordSuggestion.status == SuggestionStatus.OFFERED,
            )
        )
        assert fresh is not None
        assert fresh.language == "eng"
        assert fresh.draft["translation"] == ""
        assert fresh.frequency_rank is not None
        fresh_id = fresh.id
        fresh_draft = fresh.draft
    answer = last_callback_answer(recording)
    assert not answer.show_alert
    assert isinstance(recording.outbound[-1], EditMessageText)
    assert recording.last_text() == texts.suggestion_offer(draft_from_dict(fresh_draft))
    assert [button.text for button in recording.last_buttons()] == [
        texts.BTN_SUGGEST_ACCEPT,
        texts.BTN_SUGGEST_ANOTHER,
        texts.BTN_SUGGEST_DISMISS,
    ]
    assert recording.last_button_data() == [
        SuggestCB(action="accept", suggestion_id=fresh_id).pack(),
        SuggestCB(action="another", suggestion_id=fresh_id).pack(),
        SuggestCB(action="dismiss", suggestion_id=fresh_id).pack(),
    ]


async def test_another_alerts_without_calling_the_llm_when_the_daily_limit_is_spent(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    llm: ScriptedClient,
    llm_services: Services,
    user: User,
    bot: Bot,
    recording: RecordingSession,
) -> None:
    local_settings = settings.model_copy(
        update={"suggestions": settings.suggestions.model_copy(update={"per_day": 1})}
    )
    local_dispatcher = build_dispatcher(local_settings, session_factory)
    record = await seed_suggestion(llm_services, user, term="house")
    calls_before = len(llm.calls)
    llm.push_expand(expansion_payload([card_payload("run", "бежать")]))

    await tap(
        local_dispatcher,
        bot,
        SuggestCB(action="another", suggestion_id=record.id).pack(),
        update_id=300,
    )

    assert len(llm.calls) == calls_before
    assert len(llm.expand_queue) == 1
    answer = last_callback_answer(recording)
    assert answer.show_alert is True
    assert answer.text == texts.suggestion_another_failed()
    assert recording.outbound == []
    async with session_factory() as check:
        stored = await check.get(WordSuggestion, record.id)
        assert stored is not None
        assert stored.status is SuggestionStatus.OFFERED


async def test_dismiss_marks_dismissed_and_closes_the_message(
    dispatcher: Dispatcher,
    bot: Bot,
    recording: RecordingSession,
    services: Services,
    user: User,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    record = await seed_suggestion(services, user, term="house")

    await tap(
        dispatcher,
        bot,
        SuggestCB(action="dismiss", suggestion_id=record.id).pack(),
        update_id=300,
    )

    async with session_factory() as check:
        stored = await check.get(WordSuggestion, record.id)
        assert stored is not None
        assert stored.status is SuggestionStatus.DISMISSED
        assert stored.responded_at is not None
        assert stored.card_id is None

    assert isinstance(recording.outbound[-1], EditMessageText)
    assert recording.last_text() == texts.suggestion_dismissed()
    assert "в другой раз" in recording.last_text()
    assert recording.last_button_data() == []
    assert not last_callback_answer(recording).show_alert
