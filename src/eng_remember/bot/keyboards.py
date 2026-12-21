"""Keyboards.

The main menu is a reply keyboard because it is the fastest path on mobile; the
per-card actions are inline, because they belong to one message and must not
linger as a sticky button.
"""

from __future__ import annotations

from collections.abc import Sequence

from aiogram.types import (
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

from eng_remember.bot import texts
from eng_remember.bot.callbacks import (
    ClarifyCB,
    FileImportCB,
    ImportCB,
    LeechCB,
    LevelCB,
    PauseCB,
    PracticeCB,
    ReviewCB,
    SuggestCB,
)
from eng_remember.models.card import Card

__all__ = [
    "clarification",
    "empty_keyboard",
    "file_import_confirm",
    "import_confirm",
    "leech_menu",
    "level_menu",
    "main_menu",
    "paused_cards",
    "practice_offer",
    "practice_options",
    "review_prompt",
    "suggestion_actions",
]


def main_menu() -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton(text=texts.BTN_ADD), KeyboardButton(text=texts.BTN_REVIEW)],
        [KeyboardButton(text=texts.BTN_PRACTICE), KeyboardButton(text=texts.BTN_DECKS)],
        [KeyboardButton(text=texts.BTN_STATS), KeyboardButton(text=texts.BTN_HELP)],
    ]
    return ReplyKeyboardMarkup(
        keyboard=rows,
        resize_keyboard=True,
        input_field_placeholder="Слово или фраза — разберу сам",
    )


def import_confirm(count: int, *, offer_more: bool = False) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text=f"✅ Сохранить ({count})", callback_data=ImportCB(action="confirm"))
    if offer_more:
        builder.button(text="🔄 Ещё слова", callback_data=ImportCB(action="more"))
    builder.button(text="❌ Отмена", callback_data=ImportCB(action="cancel"))
    builder.adjust(1)
    return builder.as_markup()


def clarification(options: list[str]) -> InlineKeyboardMarkup:
    """Answer buttons for a question the model asked.

    The escape hatch is always last and always present: forcing a choice is a
    worse outcome than a slightly vaguer suggestion, and the model does not
    always offer a usable option.
    """
    builder = InlineKeyboardBuilder()
    for index, option in enumerate(options):
        builder.button(text=option, callback_data=ClarifyCB(action="option", index=index))
    builder.button(text="🤷 Реши сам", callback_data=ClarifyCB(action="skip"))
    builder.adjust(1)
    return builder.as_markup()


def file_import_confirm() -> InlineKeyboardMarkup:
    """Confirmation of a CSV batch: exactly the same yes/no shape as capture."""
    builder = InlineKeyboardBuilder()
    builder.button(text="✅ Сохранить", callback_data=FileImportCB(action="confirm"))
    builder.button(text="❌ Отмена", callback_data=FileImportCB(action="cancel"))
    builder.adjust(1)
    return builder.as_markup()


def empty_keyboard() -> InlineKeyboardMarkup:
    """An explicit empty markup: an edit without one keeps the old buttons."""
    return InlineKeyboardMarkup(inline_keyboard=[])


def level_menu(current: str | None) -> InlineKeyboardMarkup:
    """All six CEFR levels, with the current one marked, plus a reset."""
    builder = InlineKeyboardBuilder()
    for level in texts.CEFR_LEVELS:
        mark = "• " if level == current else ""
        builder.button(text=f"{mark}{level}", callback_data=LevelCB(action="set", level=level))
    builder.button(text="Сбросить", callback_data=LevelCB(action="reset"))
    builder.adjust(3, 3, 1)
    return builder.as_markup()


def review_prompt(card_id: int, *, hint: bool = False) -> InlineKeyboardMarkup:
    """The affordances on the front: context in one tap, giving up honestly in one.

    The answer itself is typed, not tapped, so a rating button would invite
    grading without the recall the flow exists for. The hint only appears when
    the card actually has an example to show.
    """
    builder = InlineKeyboardBuilder()
    if hint:
        builder.button(
            text="💡 Подсказка",
            callback_data=ReviewCB(action="hint", card_id=card_id),
        )
    builder.button(
        text="🤷 Не знаю",
        callback_data=ReviewCB(action="dont_know", card_id=card_id),
    )
    builder.adjust(2 if hint else 1)
    return builder.as_markup()


def leech_menu(card_id: int) -> InlineKeyboardMarkup:
    """What to try about a word that keeps failing.

    Every tap on this menu ends it: the message is edited into the outcome, so
    the same card cannot collect three mnemonics from one offer.
    """
    builder = InlineKeyboardBuilder()
    builder.button(
        text="🧠 Мнемоника",
        callback_data=LeechCB(action="mnemonic", card_id=card_id),
    )
    builder.button(
        text="✍️ Свежий пример",
        callback_data=LeechCB(action="example", card_id=card_id),
    )
    builder.button(
        text="⏸ Пауза",
        callback_data=LeechCB(action="pause", card_id=card_id),
    )
    builder.button(
        text="✅ Оставить",
        callback_data=LeechCB(action="leave", card_id=card_id),
    )
    builder.adjust(2, 2)
    return builder.as_markup()


def paused_cards(cards: Sequence[Card]) -> InlineKeyboardMarkup:
    """One button per paused word, labelled with the word itself."""
    builder = InlineKeyboardBuilder()
    for card in cards:
        builder.button(
            text=f"▶️ {card.term[:26]}",
            callback_data=PauseCB(action="resume", card_id=card.id),
        )
    builder.adjust(1)
    return builder.as_markup()


def practice_offer() -> InlineKeyboardMarkup:
    """The invitation on a review screen with nothing to do."""
    builder = InlineKeyboardBuilder()
    builder.button(text="🏋️ Потренироваться", callback_data=PracticeCB(action="start"))
    return builder.as_markup()


def practice_options(options: Sequence[str], *, token: int, question: int) -> InlineKeyboardMarkup:
    """One button per translation; the payload carries indices, not text."""
    builder = InlineKeyboardBuilder()
    for index, option in enumerate(options):
        builder.button(
            text=option[:40],
            callback_data=PracticeCB(action="answer", token=token, question=question, option=index),
        )
    builder.adjust(1)
    return builder.as_markup()


def suggestion_actions(suggestion_id: int, *, allow_another: bool) -> InlineKeyboardMarkup:
    """What to do with a new-word candidate offered after review.

    «Другое слово» is shown only while the daily cap still has room; accepting
    and dismissing stay available on every offer.
    """
    builder = InlineKeyboardBuilder()
    builder.button(
        text=texts.BTN_SUGGEST_ACCEPT,
        callback_data=SuggestCB(action="accept", suggestion_id=suggestion_id),
    )
    if allow_another:
        builder.button(
            text=texts.BTN_SUGGEST_ANOTHER,
            callback_data=SuggestCB(action="another", suggestion_id=suggestion_id),
        )
    builder.button(
        text=texts.BTN_SUGGEST_DISMISS,
        callback_data=SuggestCB(action="dismiss", suggestion_id=suggestion_id),
    )
    builder.adjust(1)
    return builder.as_markup()
