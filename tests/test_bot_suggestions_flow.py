"""End-to-end triggers for the new-word suggestion at the end of a review run."""

from __future__ import annotations

from aiogram import Bot, Dispatcher
from aiogram.methods import AnswerCallbackQuery, SendMessage
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from eng_remember.bot import texts
from eng_remember.bot.callbacks import ReviewCB, SuggestCB
from eng_remember.bot.dispatcher import build_dispatcher
from eng_remember.config import Settings
from eng_remember.domain.enums import CardDirection, SuggestionStatus
from eng_remember.errors import LlmResponseError
from eng_remember.models.card import Card
from eng_remember.models.suggestion import WordSuggestion
from eng_remember.models.user import User
from eng_remember.repositories.cards import CardDraft
from eng_remember.repositories.suggestions import draft_from_dict
from eng_remember.services.container import Services
from tests.conftest import RecordingSession, make_due
from tests.factories import ScriptedClient, card_payload, expansion_payload
from tests.helpers import send, tap


async def seed_due_words(
    services: Services,
    user: User,
    session_factory: async_sessionmaker[AsyncSession],
    *drafts: CardDraft,
) -> dict[str, int]:
    """Save words and make their first repetition due, keyed by forward term id."""
    for draft in drafts:
        await services.card_service.add_draft(user, draft)
    await services.commit()
    await make_due(session_factory)
    async with session_factory() as check:
        cards = (
            await check.scalars(
                select(Card)
                .where(
                    Card.user_id == user.id,
                    Card.direction == CardDirection.FORWARD,
                )
                .order_by(Card.id)
            )
        ).all()
    return {card.term: card.id for card in cards}


async def stored_suggestions(
    session_factory: async_sessionmaker[AsyncSession],
) -> list[WordSuggestion]:
    async with session_factory() as check:
        return list((await check.scalars(select(WordSuggestion).order_by(WordSuggestion.id))).all())


async def answer_dont_know(
    dispatcher: Dispatcher,
    bot: Bot,
    card_id: int,
    *,
    update_id: int,
) -> None:
    await tap(
        dispatcher,
        bot,
        ReviewCB(action="dont_know", card_id=card_id).pack(),
        update_id=update_id,
    )


def suggestion_buttons(suggestion_id: int, *, allow_another: bool = True) -> list[str]:
    actions = ["accept", "another", "dismiss"] if allow_another else ["accept", "dismiss"]
    return [SuggestCB(action=action, suggestion_id=suggestion_id).pack() for action in actions]


async def test_empty_queue_with_llm_sends_nothing_due_then_offers_a_word(
    llm_dispatcher: Dispatcher,
    llm: ScriptedClient,
    bot: Bot,
    recording: RecordingSession,
    saved_card: Card,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    llm.push_expand(
        expansion_payload(
            [
                card_payload(
                    "house",
                    "дом",
                    transcription="haʊs",
                    part_of_speech="noun",
                    examples=["The house is big."],
                    cefr="A1",
                    frequency="common",
                )
            ],
            topic="быт",
        )
    )

    await send(llm_dispatcher, bot, "/review", update_id=20)

    outbound = recording.outbound
    assert len(outbound) == 2
    assert isinstance(outbound[0], SendMessage)
    first = outbound[0].text or ""
    assert "всё повторено" in first
    assert "house" not in first

    stored = await stored_suggestions(session_factory)
    assert len(stored) == 1
    record = stored[0]
    assert record.status is SuggestionStatus.OFFERED
    assert record.language == "eng"
    assert record.term == "house"
    assert record.topic == "быт"

    assert isinstance(outbound[1], SendMessage)
    offer = outbound[1].text or ""
    assert offer == texts.suggestion_offer(draft_from_dict(record.draft), topic=record.topic)
    assert "house" in offer
    assert "дом" in offer
    assert recording.last_button_data() == suggestion_buttons(record.id)
    assert all(
        any(data.startswith(prefix) for data in recording.last_button_data())
        for prefix in ("sg:accept:", "sg:another:", "sg:dismiss:")
    )
    assert [call["purpose"] for call in llm.calls] == ["suggest_words"]
    assert "Target language: English (eng)." in llm.last_prompt()


async def test_empty_queue_with_no_cards_offers_a_word_in_default_english(
    llm_dispatcher: Dispatcher,
    llm: ScriptedClient,
    bot: Bot,
    recording: RecordingSession,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    llm.push_expand(
        expansion_payload(
            [card_payload("house", "дом", cefr="A1", frequency="common")],
            topic="быт",
        )
    )

    await send(llm_dispatcher, bot, "/review", update_id=20)

    outbound = recording.outbound
    assert len(outbound) == 2
    assert isinstance(outbound[0], SendMessage)
    assert outbound[0].text == texts.no_cards_yet()
    assert "house" not in (outbound[0].text or "")

    stored = await stored_suggestions(session_factory)
    assert len(stored) == 1
    record = stored[0]
    assert record.status is SuggestionStatus.OFFERED
    assert record.language == "eng"
    assert record.term == "house"
    assert record.topic == "быт"

    assert isinstance(outbound[1], SendMessage)
    offer = outbound[1].text or ""
    assert offer == texts.suggestion_offer(draft_from_dict(record.draft), topic=record.topic)
    assert "house" in offer
    assert "дом" in offer
    assert recording.last_button_data() == suggestion_buttons(record.id)
    assert [call["purpose"] for call in llm.calls] == ["suggest_words"]
    assert "Target language: English (eng)." in llm.last_prompt()


async def test_empty_queue_without_llm_offers_a_frequency_fallback(
    dispatcher: Dispatcher,
    bot: Bot,
    recording: RecordingSession,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await send(dispatcher, bot, "/review", update_id=20)

    outbound = recording.outbound
    assert len(outbound) == 2
    assert isinstance(outbound[0], SendMessage)
    assert outbound[0].text == texts.no_cards_yet()
    stored = await stored_suggestions(session_factory)
    assert len(stored) == 1
    record = stored[0]
    assert record.status is SuggestionStatus.OFFERED
    assert record.language == "eng"
    assert record.draft["translation"] == ""
    assert record.frequency_rank is not None
    assert isinstance(outbound[1], SendMessage)
    assert outbound[1].text == texts.suggestion_offer(draft_from_dict(record.draft))
    assert "Модель недоступна" in (outbound[1].text or "")
    assert recording.last_button_data() == suggestion_buttons(record.id)


async def test_empty_queue_without_llm_says_nothing_due_then_offers_fallback(
    dispatcher: Dispatcher,
    bot: Bot,
    recording: RecordingSession,
    saved_card: Card,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await send(dispatcher, bot, "/review", update_id=20)

    outbound = recording.outbound
    assert len(outbound) == 2
    first = outbound[0].text or ""
    assert "всё повторено" in first
    assert "Следующая карточка" in first
    stored = await stored_suggestions(session_factory)
    assert len(stored) == 1
    assert stored[0].draft["translation"] == ""
    assert "Модель недоступна" in (outbound[1].text or "")


async def test_short_session_offers_a_word_after_review_finished(
    llm_dispatcher: Dispatcher,
    llm: ScriptedClient,
    bot: Bot,
    recording: RecordingSession,
    services: Services,
    user: User,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    ids = await seed_due_words(
        services,
        user,
        session_factory,
        CardDraft(term="cat", translation="кот"),
        CardDraft(term="dog", translation="собака"),
    )
    llm.push_expand(
        expansion_payload(
            [card_payload("house", "дом", cefr="A1", frequency="common")],
            topic="быт",
        )
    )

    await send(llm_dispatcher, bot, "/review", update_id=20)
    assert "cat" in recording.last_text()
    await answer_dont_know(llm_dispatcher, bot, ids["cat"], update_id=21)
    assert "dog" in recording.last_text()
    await answer_dont_know(llm_dispatcher, bot, ids["dog"], update_id=22)

    outbound = recording.outbound
    assert isinstance(outbound[-2], SendMessage)
    assert isinstance(outbound[-1], SendMessage)
    assert outbound[-2].text == texts.review_finished(2)

    stored = await stored_suggestions(session_factory)
    assert len(stored) == 1
    record = stored[0]
    assert record.status is SuggestionStatus.OFFERED
    assert record.language == "eng"
    assert record.term == "house"
    offer = outbound[-1].text or ""
    assert offer == texts.suggestion_offer(draft_from_dict(record.draft), topic=record.topic)
    assert "house" in offer
    assert recording.last_button_data() == suggestion_buttons(record.id)
    assert [call["purpose"] for call in llm.calls] == ["suggest_words"]


async def test_two_card_session_at_the_threshold_gets_no_suggestion(
    settings: Settings,
    llm: ScriptedClient,
    bot: Bot,
    recording: RecordingSession,
    services: Services,
    user: User,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    local_settings = settings.model_copy(
        update={"suggestions": settings.suggestions.model_copy(update={"threshold_cards": 2})}
    )
    local_dispatcher = build_dispatcher(local_settings, session_factory)
    ids = await seed_due_words(
        services,
        user,
        session_factory,
        CardDraft(term="cat", translation="кот"),
        CardDraft(term="dog", translation="собака"),
    )

    await send(local_dispatcher, bot, "/review", update_id=20)
    await answer_dont_know(local_dispatcher, bot, ids["cat"], update_id=21)
    await answer_dont_know(local_dispatcher, bot, ids["dog"], update_id=22)

    assert recording.outbound[-1].text == texts.review_finished(2)
    assert [call["purpose"] for call in llm.calls] == []
    assert await stored_suggestions(session_factory) == []
    assert not any("Вы делаете успехи" in text for text in recording.sent_texts())


async def test_reaching_the_session_limit_skips_the_suggestion(
    settings: Settings,
    llm: ScriptedClient,
    bot: Bot,
    recording: RecordingSession,
    services: Services,
    user: User,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    local_settings = settings.model_copy(
        update={
            "bot": settings.bot.model_copy(
                update={"review_session_min_cards": 1, "review_session_max_cards": 1}
            )
        }
    )
    local_dispatcher = build_dispatcher(local_settings, session_factory)
    ids = await seed_due_words(
        services,
        user,
        session_factory,
        *(CardDraft(term=f"word{index}", translation=f"слово{index}") for index in range(5)),
    )
    assert len(ids) == 5

    await send(local_dispatcher, bot, "/review", update_id=20)
    assert "word0" in recording.last_text()
    await answer_dont_know(local_dispatcher, bot, ids["word0"], update_id=21)

    assert recording.outbound[-1].text == texts.review_finished(1)
    assert [call["purpose"] for call in llm.calls] == []
    assert await stored_suggestions(session_factory) == []
    assert not any("Вы делаете успехи" in text for text in recording.sent_texts())

    # The next run still has cards: only the session limit stopped this one.
    await send(local_dispatcher, bot, "/review", update_id=22)
    assert "word1" in recording.last_text()


async def test_mixed_language_session_uses_the_last_answered_cards_language(
    llm_dispatcher: Dispatcher,
    llm: ScriptedClient,
    bot: Bot,
    recording: RecordingSession,
    services: Services,
    user: User,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    ids = await seed_due_words(
        services,
        user,
        session_factory,
        CardDraft(term="house", translation="дом", language="eng"),
        CardDraft(term="bonjour", translation="здравствуйте", language="fra"),
    )
    llm.push_expand(
        expansion_payload(
            [card_payload("merci", "спасибо")],
            topic="приветствия",
        )
    )

    await send(llm_dispatcher, bot, "/review", update_id=20)
    assert "house" in recording.last_text()
    await answer_dont_know(llm_dispatcher, bot, ids["house"], update_id=21)
    assert "bonjour" in recording.last_text()
    await answer_dont_know(llm_dispatcher, bot, ids["bonjour"], update_id=22)

    stored = await stored_suggestions(session_factory)
    assert len(stored) == 1
    record = stored[0]
    assert record.language == "fra"
    assert record.term == "merci"
    assert "merci" in recording.last_text()
    assert "Target language: French (fra)." in llm.last_prompt()
    assert "Target language: English (eng)." not in llm.last_prompt()


async def test_a_model_failure_after_review_end_falls_back_to_frequency(
    llm_dispatcher: Dispatcher,
    llm: ScriptedClient,
    bot: Bot,
    recording: RecordingSession,
    services: Services,
    user: User,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    ids = await seed_due_words(
        services,
        user,
        session_factory,
        CardDraft(term="house", translation="дом"),
    )
    llm.push_expand(LlmResponseError("provider is down"))

    await send(llm_dispatcher, bot, "/review", update_id=20)
    await answer_dont_know(llm_dispatcher, bot, ids["house"], update_id=21)

    outbound = recording.outbound
    assert len(outbound) == 4
    assert isinstance(outbound[-2], SendMessage)
    assert outbound[-2].text == texts.review_finished(1)
    assert isinstance(outbound[-1], SendMessage)
    stored = await stored_suggestions(session_factory)
    assert len(stored) == 1
    assert stored[0].draft["translation"] == ""
    assert stored[0].frequency_rank is not None
    assert outbound[-1].text == texts.suggestion_offer(draft_from_dict(stored[0].draft))
    assert "Модель недоступна" in (outbound[-1].text or "")
    assert [call["purpose"] for call in llm.calls] == ["suggest_words"]
    answers = [m for m in recording.requests if isinstance(m, AnswerCallbackQuery)]
    assert answers
    assert not any(answer.show_alert for answer in answers)


async def test_a_model_failure_on_an_empty_queue_falls_back_to_frequency(
    llm_dispatcher: Dispatcher,
    llm: ScriptedClient,
    bot: Bot,
    recording: RecordingSession,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    llm.push_expand(LlmResponseError("provider is down"))

    await send(llm_dispatcher, bot, "/review", update_id=20)

    outbound = recording.outbound
    assert len(outbound) == 2
    assert isinstance(outbound[0], SendMessage)
    assert outbound[0].text == texts.no_cards_yet()
    stored = await stored_suggestions(session_factory)
    assert len(stored) == 1
    assert stored[0].draft["translation"] == ""
    assert isinstance(outbound[1], SendMessage)
    assert outbound[1].text == texts.suggestion_offer(draft_from_dict(stored[0].draft))
    assert [call["purpose"] for call in llm.calls] == ["suggest_words"]
    assert "Target language: English (eng)." in llm.last_prompt()
