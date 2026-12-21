"""Every string the user sees.

Collected in one module so the wording can be reviewed as a whole and so the
HTML parse mode never has to be guessed at from inside a handler. Dynamic values
are escaped here, at the point of interpolation — a word the user typed must not
be able to break the markup.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime
from html import escape

from eng_remember.bot.rendering import TELEGRAM_TEXT_LIMIT, fit_text, text_units
from eng_remember.domain.answers import Verdict
from eng_remember.domain.digest import HEATMAP_DAYS
from eng_remember.domain.digest import heatmap as digest_heatmap
from eng_remember.domain.enums import CardDirection
from eng_remember.domain.gamification import StreakState, StreakTransition
from eng_remember.domain.languages import (
    DEFAULT_LANGUAGE,
    LANGUAGES,
    SUPPORTED_LANGUAGES,
    language_badge,
    language_for_code,
)
from eng_remember.domain.praise import render
from eng_remember.models.card import Card
from eng_remember.repositories.cards import CardDraft
from eng_remember.services.cards import ImportOutcome, UserStats
from eng_remember.services.csv_io import CsvRow
from eng_remember.services.discovery import DiscoveryResult
from eng_remember.services.reminders import WeeklyDigest
from eng_remember.utils.time import ensure_utc, humanize_interval, utcnow

# How many imported rows the preview shows before it starts counting.
PREVIEW_ROWS = 10
# Rendering caps: a big batch must stay one readable message, but confirmation
# still saves every draft — only the preview is shortened.
PREVIEW_DRAFTS = 30
PREVIEW_DECKS = 50
PREVIEW_PAUSED = 20
# Deck names are typed in a chat window; the limit is short enough to read whole
# in a button and in the list line, long enough for a topic name.
DECK_NAME_LIMIT = 64


def _joined_length(lines: Sequence[str]) -> int:
    """Length of the one message these lines join to, in Telegram's units.

    Newlines take one UTF-16 unit each; the content is measured with
    :func:`text_units`, so emoji cannot quietly eat the budget.
    """
    return sum(text_units(line) for line in lines) + max(0, len(lines) - 1)


def _fit_entries(
    head: Sequence[str],
    entries: Sequence[Sequence[str]],
    tail: Sequence[str],
    *,
    total: int,
    footer: Callable[[int], str],
    limit: int = TELEGRAM_TEXT_LIMIT,
) -> list[str]:
    """Keep whole entries while the message still fits, then say what was cut.

    ``entries`` are groups of lines: a draft's term, translation and example
    must never be split, or the preview stops matching the card that will be
    saved. ``head`` and ``tail`` are always shown; ``footer`` renders the
    honest count of hidden entries and is added only when something is hidden,
    so the result stays inside Telegram's limit no matter how long the content
    is. ``total`` is the real batch size, which can exceed ``len(entries)`` when
    a count cap already trimmed the list.
    """
    chosen: list[str] = []
    shown = 0
    for entry in entries:
        next_shown = shown + 1
        candidate = [*head, *chosen, *entry]
        hidden = total - next_shown
        expected = [*candidate, footer(next_shown)] if hidden > 0 else candidate
        if _joined_length([*expected, *tail]) > limit:
            break
        chosen.extend(entry)
        shown = next_shown

    lines = [*head, *chosen]
    if shown < total:
        lines.append(footer(shown))
    lines.extend(tail)
    return lines


def _drafts_footer(total: int) -> Callable[[int], str]:
    def footer(shown: int) -> str:
        return f"Показаны {shown} из {total} — сохранение добавит все"

    return footer


def _more_footer(total: int) -> Callable[[int], str]:
    def footer(shown: int) -> str:
        return f"…и ещё {total - shown}"

    return footer


__all__ = [
    "BTN_ADD",
    "BTN_DECKS",
    "BTN_HELP",
    "BTN_REVIEW",
    "BTN_STATS",
    "BTN_SUGGEST_ACCEPT",
    "BTN_SUGGEST_ANOTHER",
    "BTN_SUGGEST_DISMISS",
    "MAIN_MENU_BUTTONS",
    "already_checking",
    "answer_accepted",
    "answer_result",
    "answer_too_early",
    "badge",
    "budget_alert",
    "cannot_parse",
    "card_back",
    "card_edit_cancelled",
    "card_edit_example",
    "card_edit_notes",
    "card_edit_saved",
    "card_edit_translation",
    "card_front",
    "card_unavailable",
    "clarification",
    "clarification_answered",
    "clarification_skipped",
    "deck_default_undeletable",
    "deck_delete_cancelled",
    "deck_delete_confirm",
    "deck_deleted",
    "deck_list",
    "deck_name_invalid",
    "deck_name_taken",
    "deck_rename_cancelled",
    "deck_rename_prompt",
    "deck_renamed",
    "deck_unavailable",
    "discovery_empty",
    "discovery_needs_context",
    "discovery_preview",
    "discovery_unavailable",
    "duplicate_message",
    "empty_answer",
    "evening_reminder",
    "explain",
    "file_export_caption",
    "file_import_cancelled",
    "file_import_empty",
    "file_import_pending",
    "file_import_preview",
    "file_import_prompt",
    "file_import_result",
    "file_import_too_big",
    "file_import_unreadable",
    "global_error",
    "heatmap_grid",
    "help_text",
    "hint_unavailable",
    "import_cancelled",
    "import_preview",
    "import_result",
    "leech_example_done",
    "leech_left",
    "leech_mnemonic_done",
    "leech_offer",
    "leech_paused",
    "leech_preparing",
    "level_invalid",
    "level_menu",
    "level_reset",
    "level_set",
    "llm_failed",
    "llm_required",
    "looking_for_more",
    "model_busy",
    "more_failed",
    "more_found_nothing",
    "more_needs_topic",
    "more_quota_exceeded",
    "more_unavailable",
    "no_cards_yet",
    "nothing_due",
    "nothing_to_save",
    "paused_empty",
    "paused_list",
    "practice_correct",
    "practice_finished",
    "practice_question",
    "practice_unavailable",
    "practice_wrong",
    "praise_line",
    "queue_reminder",
    "review_finished",
    "stale_button",
    "stale_callback",
    "stats",
    "streak_notes",
    "streak_summary",
    "suggestion_accepted",
    "suggestion_another_failed",
    "suggestion_dismissed",
    "suggestion_duplicate",
    "suggestion_offer",
    "suggestion_translation_empty",
    "suggestion_translation_prompt",
    "too_many_requests",
    "unknown_command",
    "unsupported_content",
    "weekly_digest",
    "welcome_back",
    "welcome_new",
]

BTN_ADD = "➕ Добавить слова"
BTN_REVIEW = "🎯 Повторять"
BTN_PRACTICE = "🏋️ Тренировка"
BTN_DECKS = "📚 Колоды"
BTN_STATS = "📊 Статистика"
BTN_HELP = "❓ Помощь"
BTN_SUGGEST_ACCEPT = "✅ Добавить"
BTN_SUGGEST_ANOTHER = "🔄 Другое слово"
BTN_SUGGEST_DISMISS = "❌ Не сейчас"

MAIN_MENU_BUTTONS = (BTN_ADD, BTN_REVIEW, BTN_PRACTICE, BTN_DECKS, BTN_STATS, BTN_HELP)

# A translation is a few words; anything longer is a paste, and showing a
# paragraph of it helps nobody. The whole text still goes to grading — only
# the revealed line is capped.
ANSWER_DISPLAY_LIMIT = 200

_SUPPORTED_LANGUAGE_NAMES = ", ".join(language.name_ru for language in SUPPORTED_LANGUAGES)


def welcome_new(first_name: str | None, deck_name: str) -> str:
    name = f", {escape(first_name)}" if first_name else ""
    return (
        f"Привет{name}! 👋\n\n"
        "Я помогу запоминать иностранные слова с интервальным повторением: "
        "слово возвращается ровно тогда, когда вы почти готовы его забыть.\n\n"
        f"Колода «{escape(deck_name)}» уже создана.\n\n"
        "<b>Как добавлять слова</b>\n"
        "Просто напишите мне сообщение в свободной форме — я разберу его сам:\n"
        "• <code>bonjour — здравствуйте</code>\n"
        "• <code>书 — книга</code>\n"
        "• <code>ubiquitous — вездесущий</code>\n"
        "• <code>добавь слова resilient и thorough</code>\n\n"
        "Язык определяется по слову и сообщению; если язык не удалось "
        "определить, латиница считается английской. Если язык определён "
        "неверно, укажите его словами: «французское слово hotel — отель».\n\n"
        f"<b>Языки:</b> {_SUPPORTED_LANGUAGE_NAMES}.\n\n"
        f"Дальше — «{BTN_REVIEW}», и я буду показывать то, что пора повторить.\n\n"
        "Если слово никак не даётся, я сам предложу помощь, а приостановленные "
        "слова ждут в /paused. Хочется просто погонять слова — /practice.\n"
        "Выгрузить или загрузить свой список файлом — /export и /import."
    )


def help_text() -> str:
    """The single help screen behind ``/help`` and the «Помощь» button.

    Every command the bot answers has a line here: a command missing from the
    help is a command the learner never finds.
    """
    return (
        "❓ <b>Помощь</b>\n\n"
        "<b>Учёба</b>\n"
        f"/review — повторить слова, которые пора вспомнить "
        f"(кнопка «{BTN_REVIEW}»)\n"
        "/practice — тренировка: выбрать перевод из четырёх\n"
        "/add — добавить слова\n"
        "/stats — статистика и серия\n"
        "/decks — колоды\n"
        "/paused — слова на паузе\n\n"
        "<b>Слова файлом</b>\n"
        "/import — загрузить CSV со словами\n"
        "/export — выгрузить коллекцию в CSV\n\n"
        "<b>Настройки</b>\n"
        "/level — уровень языка (A1–C2)\n"
        "/remind — напоминания\n"
        "/tz — часовой пояс\n"
        "/limit — сколько новых слов в день\n"
        "/settings — текущие настройки\n\n"
        "<b>Прочее</b>\n"
        "/start — приветствие и главное меню\n"
        "/cancel — отменить текущее действие\n"
        "/help — эта справка\n\n"
        "Можно просто написать слово с переводом: <code>bonjour — здравствуйте</code>."
    )


def welcome_back(
    first_name: str | None,
    stats: UserStats,
    streak: StreakState | None = None,
) -> str:
    name = f", {escape(first_name)}" if first_name else ""
    if stats.total_cards == 0:
        tail = "Слов пока нет — напишите первое сообщение со словом."
    else:
        tail = f"К повторению сейчас: <b>{stats.due_now}</b>."

    lines = [f"С возвращением{name}! {tail}"]
    if streak is not None and streak.is_alive:
        lines.append("")
        lines.append(streak_summary(streak))
    return "\n".join(lines)


def cannot_parse(engine_is_llm: bool) -> str:
    if engine_is_llm:
        return (
            "Не разобрал сообщение. 🤔\n\n"
            "Напишите слово и перевод, например:\n"
            "<code>bonjour — здравствуйте</code>\n\n"
            "Или просто пришлите иностранное слово — перевод добавлю сам."
        )
    return (
        "Не разобрал сообщение. 🤔\n\n"
        "Без подключённой модели я понимаю только пары «слово — перевод»:\n"
        "<code>bonjour — здравствуйте</code>"
    )


def no_cards_yet() -> str:
    return "В колоде пока нет слов. Добавьте первое — просто напишите его мне."


def nothing_due(next_due_at: datetime | None) -> str:
    if next_due_at is None:
        return no_cards_yet()
    return (
        "🎉 На сейчас всё повторено.\n\n"
        f"Следующая карточка будет через <b>{humanize_interval(_seconds_until(next_due_at))}</b>."
    )


def review_finished(answered: int) -> str:
    # Both branches open with the same words: a user who tapped "finish" and a
    # user who ran out of cards should read the same confirmation.
    if answered == 0:
        return "Повторение завершено. Отвеченных карточек нет."
    word = _plural(answered, "карточку", "карточки", "карточек")
    return f"Повторение завершено. Повторили {answered} {word}. 👍"


def card_front(card: Card, *, hint: str | None = None) -> str:
    language = language_for_code(card.language) or LANGUAGES[DEFAULT_LANGUAGE]
    if card.direction is CardDirection.REVERSE:
        lines = [
            f"{language.flag} <i>{language.name_ru} · напишите слово {language.name_ru_in}</i>",
            "",
            f"<b>{escape(card.translation)}</b>",
        ]
    else:
        lines = [
            f"{language.flag} <i>{language.name_ru} · переведите на русский</i>",
            "",
            f"<b>{escape(card.term)}</b>",
        ]
        if card.part_of_speech:
            lines.append(f"<i>{escape(card.part_of_speech)}</i>")
    lines.append("")
    lines.append(f"<i>{card.state.label} · повторений: {card.reps}</i>")
    if hint:
        lines.append("")
        lines.append(f"💡 <i>{escape(hint)}</i>")
    return "\n".join(lines)


def answer_accepted(
    praise: str,
    interval_text: str,
    *,
    streak: int = 0,
    notes: Sequence[str] = (),
    hint_used: bool = False,
) -> str:
    """The line after a graded card: praise first, then the schedule.

    Praise goes above the schedule on purpose — the encouraging sentence is what
    makes the tap feel answered, and the interval is reference material.
    """
    lines = [praise, ""]
    tail = f"Дальше через <b>{interval_text}</b>"
    if hint_used:
        tail += " · 💡 подсказка"
    if streak > 0:
        tail += f" · 🔥 <b>{streak}</b>"
    lines.append(f"<i>{tail}</i>")
    for note in notes:
        lines.append("")
        lines.append(note)
    return "\n".join(lines)


def card_edit_translation(card: Card) -> str:
    """The first question of an edit: the translation, the field worth fixing.

    The term and the language are named as fixed here, where the learner can
    still see what they are about to change.
    """
    return (
        f"✏️ Правка <b>{escape(card.term)}</b>\n\n"
        f"Перевод сейчас: <b>{escape(card.translation)}</b>\n\n"
        "Пришлите новый перевод — или пропустите шаг.\n"
        f"<i>Слово и язык ({language_badge(card.language)}) не меняются.</i>"
    )


def card_edit_example(card: Card, *, example: str | None = None) -> str:
    shown = example if example is not None else card.example
    if shown:
        return (
            f"Пример сейчас:\n<i>{escape(shown)}</i>\n\nПришлите новый пример — или пропустите шаг."
        )
    return "Примера пока нет. Пришлите его — или пропустите шаг."


def card_edit_notes(card: Card) -> str:
    if card.notes:
        return (
            f"Заметки: {escape(card.notes)}\n\nПришлите новый текст заметок — или пропустите шаг."
        )
    return "Заметок пока нет. Пришлите их — или пропустите шаг."


def card_edit_saved(card: Card, *, truncated: bool = False) -> str:
    note = (
        "\n\n✂️ Текст был длиннее лимита и обрезан — правка сохранена не целиком."
        if truncated
        else ""
    )
    return f"✅ Карточка обновлена.\n\n{card_back(card)}{note}"


def card_edit_cancelled() -> str:
    return "Правка отменена — карточка не изменена."


def card_back(card: Card, *, example: str | None = None) -> str:
    lines = [f"<b>{escape(card.term)}</b>"]
    if card.transcription:
        lines.append(f"<code>{escape(card.transcription)}</code>")
    level = badge(card.cefr, card.frequency)
    if level:
        lines.append(f"<i>{level}</i>")
    lines.append("")
    lines.append(f"🇷🇺 <b>{escape(card.translation)}</b>")
    shown = example if example is not None else card.example
    if shown:
        lines.append("")
        lines.append(f"<i>{escape(shown)}</i>")
    if card.notes:
        lines.append("")
        lines.append(f"💡 {escape(card.notes)}")
    return "\n".join(lines)


def answer_result(
    card: Card,
    *,
    verdict: Verdict,
    typed: str | None,
    praise: str,
    interval_text: str,
    streak: int = 0,
    notes: Sequence[str] = (),
    hint_used: bool = False,
    example: str | None = None,
) -> str:
    """The revealed card: how close the answer came, then the answer itself.

    The verdict leads on purpose — the correction is what the learner is here
    for, and it must not be harder to find than the word. ``typed is None``
    means the «Не знаю» button, which gets its own first line instead.
    """
    lines = ["🤷 Не помню" if typed is None else f"{verdict.emoji} {verdict.label}"]
    if typed is not None:
        lines.append(f"<i>Ваш ответ:</i> <code>{escape(_display_answer(typed))}</code>")
    lines.append("")
    lines.append(card_back(card, example=example))
    lines.append("")
    lines.append(
        answer_accepted(praise, interval_text, streak=streak, notes=notes, hint_used=hint_used)
    )
    return "\n".join(lines)


def stale_button() -> str:
    return "Кнопка устарела — начните повторение заново."


def stale_callback() -> str:
    """A button no router recognised: nothing belongs to it any more."""
    return "Кнопка устарела. Начните действие заново."


def already_checking() -> str:
    return "Секунду — уже проверяю предыдущий ответ."


def answer_too_early() -> str:
    """A message sent before the card appeared: not graded, but not ignored.

    Dropping it in silence looks like the answer was lost, so the learner would
    type it again — and the second copy *would* be graded against the card.
    """
    return "Этот ответ пришёл раньше карточки — не засчитываю. Напишите перевод ещё раз."


def empty_answer() -> str:
    return "Пустой ответ не засчитываю — напишите перевод слова."


def unsupported_content() -> str:
    """The message carries no text: a photo, a voice note, a sticker.

    The bot cannot look at any of them, and silence would read as a broken bot.
    """
    return (
        "Я понимаю текст и CSV-файлы. 📄\n\n"
        "Напишите слово с переводом — например <code>bonjour — здравствуйте</code> — "
        "или пришлите список слов файлом <code>.csv</code>."
    )


def too_many_requests() -> str:
    return "Слишком часто. Подождите минуту и попробуйте снова."


def duplicate_message() -> str:
    return "Это сообщение уже отправлено — второй раз не обрабатываю."


def model_busy() -> str:
    return "Модель временно недоступна — попробуйте позже."


def card_unavailable() -> str:
    return "Карточка больше не доступна."


def hint_unavailable() -> str:
    return "Для этой карточки подсказки нет."


def leech_offer(card: Card) -> str:
    return f"🪤 <b>{escape(card.term)}</b> не даётся: {card.again_count}-й провал. Что сделаем?"


def leech_mnemonic_done(card: Card, mnemonic: str) -> str:
    return (
        f"🧠 Мнемоника для <b>{escape(card.term)}</b>:\n\n"
        f"<i>{escape(mnemonic)}</i>\n\n"
        "Сохранена в заметки к карточке."
    )


def leech_example_done(card: Card, example: str) -> str:
    return f"✍️ Свежий пример для <b>{escape(card.term)}</b>:\n\n<i>{escape(example)}</i>"


def leech_paused(card: Card) -> str:
    return (
        f"⏸ <b>{escape(card.term)}</b> на паузе — из повторений выпало. "
        "Вернуть можно командой /paused."
    )


def leech_preparing() -> str:
    """Shown while the model works: the buttons must not be tappable twice."""
    return "🧠 Готовлю… Это займёт несколько секунд."


def leech_already_preparing() -> str:
    return "Уже готовлю — секунду."


def leech_left(card: Card) -> str:
    return f"Ок, оставляю <b>{escape(card.term)}</b> как есть."


def llm_required() -> str:
    return "Для этого нужна подключённая модель."


def llm_failed() -> str:
    return "Модель не ответила — попробуйте ещё раз позже."


def paused_list(cards: Sequence[Card], total: int) -> str:
    header = f"⏸ На паузе {total} {_plural(total, 'слово', 'слова', 'слов')}"
    entries = [
        [f"• <b>{escape(card.term)}</b> — {escape(card.translation)}"]
        for card in list(cards)[:PREVIEW_PAUSED]
    ]
    shown_total = max(total, len(entries))
    lines = _fit_entries(
        [header, ""],
        entries,
        ["", "<i>Нажмите на слово, чтобы вернуть его в повторения.</i>"],
        total=shown_total,
        footer=_more_footer(shown_total),
    )
    return fit_text("\n".join(lines))


def paused_empty() -> str:
    return "На паузе ничего нет."


CEFR_LEVELS = ("A1", "A2", "B1", "B2", "C1", "C2")

FREQUENCY_LABELS = {"common": "частое", "uncommon": "обычное", "rare": "редкое"}


def badge(cefr: str | None, frequency: str | None) -> str | None:
    """The level/rarity line, when at least one known value is present.

    Only known values render: a junk string written past the validators must
    degrade to "no badge", never to markup or noise.
    """
    safe_cefr = cefr if cefr in CEFR_LEVELS else None
    safe_frequency = FREQUENCY_LABELS.get(frequency or "")
    parts = [escape(part) for part in (safe_cefr, safe_frequency) if part]
    return " · ".join(parts) or None


def level_menu(current: str | None) -> str:
    shown = escape(current) if current else "не указан"
    return (
        f"🎚 Ваш уровень: <b>{shown}</b>\n\n"
        "Выберите кнопкой или напишите, например <code>/level B1</code>."
    )


def level_set(level: str) -> str:
    return f"🎚 Уровень сохранён: <b>{escape(level)}</b>. Подбор слов будет держаться около него."


def level_reset() -> str:
    return "🎚 Уровень сброшен — подбираю слова как раньше."


def level_invalid(argument: str) -> str:
    return (
        f"Не знаю такого уровня: <code>{escape(argument)}</code>\n"
        "Напишите от A1 до C2, например <code>/level B1</code>."
    )


def practice_question(term: str) -> str:
    return f"<b>{escape(term)}</b>\n\nВыберите перевод:"


def practice_correct(translation: str) -> str:
    return f"✅ Верно: <b>{escape(translation)}</b>"


def practice_wrong(translation: str) -> str:
    return f"❌ Правильно: <b>{escape(translation)}</b>"


def practice_finished(correct: int, total: int) -> str:
    return f"Тренировка завершена: <b>{correct}</b> из <b>{total}</b> верно. 👍"


def practice_unavailable() -> str:
    return "Для тренировки нужно хотя бы 4 слова в повторениях."


def file_export_caption(shown: int, total: int, *, part: int = 1, parts: int = 1) -> str:
    """What the file holds; a capped export says plainly what was left out."""
    if parts > 1:
        caption = f"📄 Часть {part} из {parts}."
        if part == 1:
            caption += f"\nВсего выгружено {shown} из {total} слов."
        return caption
    if total > shown:
        word = _plural(total, "слова", "слов", "слов")
        return f"📄 Показаны {shown} из {total} {word}: остальные не поместились в файл."
    word = _plural(total, "слово", "слова", "слов")
    return f"📄 В файле {total} {word}."


def file_import_prompt() -> str:
    return (
        "Пришлите CSV-файл со словами — разберу и покажу, что нашёл.\n\n"
        "Колонки: <code>term;translation;transcription;part_of_speech;example;notes;tags;deck;language</code>.\n"
        "Обязательна только <code>term</code>; переводы, если их нет, дополнит модель.\n"
        "Необязательная <code>language</code> — ISO-код языка: <code>eng</code>, "
        "<code>fra</code>, <code>cmn</code> и другие из списка.\n"
        "Разделитель — <code>;</code>, <code>,</code> или табуляция; заголовок необязателен."
    )


def file_import_preview(
    rows: Sequence[CsvRow],
    *,
    duplicates: int,
    untranslated: int,
    skipped: int,
    filled: int,
) -> str:
    word = _plural(len(rows), "слово", "слова", "слов")
    entries = [
        [
            f"• {language_badge(row.language or DEFAULT_LANGUAGE)} "
            f"<b>{escape(row.term)}</b> — {escape(row.translation or '')}"
        ]
        for row in list(rows)[:PREVIEW_ROWS]
    ]

    notes: list[str] = []
    if duplicates:
        notes.append(f"уже было: {duplicates}")
    if untranslated:
        notes.append(f"без перевода пропущено: {untranslated}")
    if skipped:
        notes.append(f"нераспознанных строк: {skipped}")
    if filled:
        notes.append(f"переводов добавила модель: {filled}")
    tail = ["", "<i>(" + "; ".join(notes) + ")</i>"] if notes else []

    lines = _fit_entries(
        [f"📄 Нашёл {len(rows)} {word} для импорта.", ""],
        entries,
        tail,
        total=len(rows),
        footer=lambda shown: f"… и ещё {len(rows) - shown}",
    )
    return fit_text("\n".join(lines))


def file_import_result(outcome: ImportOutcome) -> str:
    word = _plural(len(outcome.added), "слово", "слова", "слов")
    lines = [f"✅ Импортировано: {len(outcome.added)} {word}."]
    if outcome.total_skipped:
        lines.append(f"Пропущено дублей: {outcome.total_skipped}.")
    return "\n".join(lines)


def file_import_cancelled() -> str:
    return "Импорт отменён."


def file_import_pending() -> str:
    """A message typed over a preview that is waiting for its own decision.

    Handing the text to the parser would start a new batch and silently drop
    the import the learner already prepared.
    """
    return "Сначала подтвердите или отмените импорт — файл ждёт решения."


def file_import_empty() -> str:
    return "В файле не нашлось слов с переводом."


def file_import_too_big() -> str:
    return "Файл слишком большой — пришлите CSV до 1 МБ."


def file_import_unreadable() -> str:
    return "Не удалось прочитать файл — сохраните его в UTF-8."


def import_preview(
    drafts: list[CardDraft],
    engine: str,
    *,
    found: DiscoveryResult | None = None,
    note: str | None = None,
) -> str:
    """The batch waiting for confirmation.

    ``found`` adds the words the search produced for the same message — the
    learner asked for both at once, so they are offered as one batch with one
    save button. ``note`` carries what could not be done, so a partial result is
    never read as the whole answer.
    """
    own = list(drafts)
    more = list(found.drafts) if found is not None else []
    total = len(own) + len(more)

    head = [f"Разобрал <b>{len(own)}</b> {_plural(len(own), 'слово', 'слова', 'слов')}:", ""]
    entries = [_draft_lines(draft) for draft in own]
    if found is not None and more:
        found_entries = [_draft_lines(draft) for draft in more]
        # The heading belongs to the first found draft: showing it alone when
        # none of the section fits would promise words that are not visible.
        found_entries[0] = ["", _more_words_head(found), "", *found_entries[0]]
        entries.extend(found_entries)
    # The cap is per message, not per section: own and found share it.
    entries = entries[:PREVIEW_DRAFTS]

    tail: list[str] = []
    if found is not None and found.drafts:
        footnotes = _discovery_footnotes(found)
        if footnotes:
            tail.extend(["", *footnotes])
    if note:
        tail.extend(["", note])
    tail.append("")
    if engine != "rules":
        tail.append(
            "<i>Если язык определён неверно, укажите его в сообщении: "
            "«французское слово hotel — отель».</i>"
        )
        tail.append(f"<i>Разобрано моделью {escape(engine)}</i>")
    else:
        tail.append(
            "<i>Без модели язык определяется по письменности; латиница считается английской.</i>"
        )
        tail.append("<i>Разобрано без модели. Проверьте переводы.</i>")

    lines = _fit_entries(head, entries, tail, total=total, footer=_drafts_footer(total))
    return fit_text("\n".join(lines))


def _more_words_head(found: DiscoveryResult) -> str:
    count = found.found
    words = _plural(count, "слово", "слова", "слов")
    if found.topic:
        return f"🔍 Ещё <b>{count}</b> {words} по теме «{escape(found.topic)}»:"
    return f"🔍 Ещё <b>{count}</b> {words}:"


def _discovery_footnotes(result: DiscoveryResult) -> list[str]:
    """What was dropped and where the count fell short, in the wording used
    everywhere a suggestion batch is shown."""
    dropped: list[str] = []
    if result.dropped_out_of_text:
        dropped.append(f"отброшено {result.dropped_out_of_text} — этих слов нет в тексте")
    if result.dropped_known:
        dropped.append(f"{result.dropped_known} уже есть в коллекции")
    if result.dropped_repeated:
        dropped.append(f"{result.dropped_repeated} повторились")

    lines: list[str] = []
    if dropped:
        lines.append(f"<i>Отсеяно: {'; '.join(dropped)}.</i>")
    if result.short_by:
        lines.append(
            f"<i>Просили {result.requested}, нашлось {result.found} — "
            f"честно больше не набралось.</i>"
        )
    return lines


def _draft_lines(draft: CardDraft) -> list[str]:
    """One draft's lines, kept together so a preview never splits a card."""
    head = f"• {language_badge(draft.language)} <b>{escape(draft.term)}</b>"
    if draft.transcription:
        head += f" <code>{escape(draft.transcription)}</code>"
    level = badge(draft.cefr, draft.frequency)
    if level:
        head += f" · <i>{level}</i>"
    lines = [head, f"   {escape(draft.translation)}"]
    if draft.example:
        lines.append(f"   <i>{escape(draft.example)}</i>")
    return lines


def cards_listing(drafts: Sequence[CardDraft]) -> list[str]:
    """Render cards the same way everywhere they are previewed."""
    lines: list[str] = []
    for draft in drafts:
        lines.extend(_draft_lines(draft))
    return lines


def clarification(question: str) -> str:
    return f"❓ {escape(question)}"


def clarification_answered(answer: str) -> str:
    return f"❓ — {escape(answer)}\n\nИщу слова…"


def clarification_skipped() -> str:
    return "🤷 Хорошо, решу сам."


def looking_for_more() -> str:
    return "🔄 Ищу другие слова…"


def nothing_to_save() -> str:
    return "Уже нечего сохранять — пришлите слова заново."


def import_cancelled() -> str:
    return "Отменил, ничего не сохранял."


def unknown_command() -> str:
    return "Не знаю такой команды. Напишите слово — или посмотрите /help."


def unknown_timezone(argument: str) -> str:
    """The zone the user typed is not an IANA name.

    The argument is echoed back escaped: it is whatever the user typed, and a
    live ``<`` in it would otherwise be parsed as markup by Telegram.
    """
    return (
        f"Не знаю такой пояс: <code>{escape(argument)}</code>\n"
        "Нужен идентификатор IANA, например <code>Europe/Berlin</code>."
    )


def discovery_preview(
    result: DiscoveryResult,
    *,
    context_used: bool,
    deck_name: str,
) -> str:
    """The suggestion batch, with the accounting shown honestly.

    If words were dropped the user is told why: silently returning six words
    when ten were asked for looks like a failure, while "three were not in your
    text" reads as care.
    """
    if context_used:
        head = f"🔍 Нашёл в тексте <b>{result.found}</b>:"
    elif result.topic:
        head = (
            f"🔍 Подборка по теме «{escape(result.topic)}» — "
            f"<b>{result.found}</b> {_plural(result.found, 'слово', 'слова', 'слов')}:"
        )
    else:
        head = f"🔍 Подобрал <b>{result.found}</b> слов:"

    entries = [_draft_lines(draft) for draft in result.drafts[:PREVIEW_DRAFTS]]
    tail: list[str] = []
    footnotes = _discovery_footnotes(result)
    if footnotes:
        tail.extend(["", *footnotes])
    tail.extend(["", f"<i>Пойдёт в колоду «{escape(deck_name)}».</i>"])

    total = len(result.drafts)
    lines = _fit_entries(
        [head, ""],
        entries,
        tail,
        total=total,
        footer=_drafts_footer(total),
    )
    return fit_text("\n".join(lines))


def discovery_empty(*, context_used: bool) -> str:
    if context_used:
        return (
            "🔍 Не нашёл в этом тексте слов, которых у вас ещё нет.\n\n"
            "Пришлите текст подлиннее — или назовите тему."
        )
    return (
        "🔍 Ничего нового подобрать не удалось.\n\n"
        "Попробуйте назвать тему точнее — например «лексика для переговоров»."
    )


def discovery_needs_context() -> str:
    """What to say when there is nothing to expand from.

    Asked instead of guessing: words generated with no topic and no text would be
    random, and random vocabulary is worse than a question.
    """
    return (
        "Чтобы подобрать слова, нужно понимать контекст. 🤔\n\n"
        "Назовите тему: <code>ещё слова про медицину</code>.\n"
        "Или пришлите абзац текста — найду слова в нём."
    )


def discovery_unavailable() -> str:
    return (
        "Для подбора слов нужна подключённая модель. 🔌\n\n"
        "Пока я умею только разбирать пары «слово — перевод». "
        "Ключ добавляется в <code>LLM__API_KEY</code>."
    )


def more_needs_topic() -> str:
    """The learner asked for extra words, but their domain could not be read.

    Shown under the words that did get through: the addition is not lost, and
    the missing half is asked for instead of guessed. A word on its own does not
    name a domain — "arrangement" is договорённость, расположение or аранжировка,
    and the words around the wrong sense would be useless.
    """
    return (
        "<i>Дополнительные слова не подобрал: не понял тему. Назовите её — "
        "например, «ещё слова про оценку» — и я подберу.</i>"
    )


def more_unavailable() -> str:
    return "<i>Дополнительные слова подобрать не удалось: нужна подключённая модель.</i>"


def more_failed() -> str:
    return "<i>Дополнительные слова подобрать не удалось: модель не ответила.</i>"


def more_quota_exceeded() -> str:
    return "<i>Дополнительные слова не подобрал: исчерпан лимит обращений к модели.</i>"


def more_found_nothing() -> str:
    return "<i>Дополнительных слов по теме не нашлось — эти можно сохранить.</i>"


def quota_exceeded() -> str:
    """The model is fine; this learner's own budget is spent.

    Worded apart from :func:`discovery_unavailable` on purpose: "connect a
    model" would be wrong advice here, and the manual path still works.
    """
    return (
        "⏳ Лимит обращений к модели исчерпан.\n\n"
        "Пришлите пары «слово — перевод», и я разберу их без модели. "
        "Лимит настраивается в <code>LLM__MAX_CALLS_PER_DAY</code> и "
        "<code>LLM__MAX_TOKENS_PER_DAY</code>."
    )


def budget_alert(level: str, used: int, limit: int) -> str:
    """A message for the operator, not for a learner."""

    def fmt(value: int) -> str:
        return f"{value:,}".replace(",", " ")

    if level == "critical":
        return (
            "🛑 Глобальный бюджет LLM исчерпан: "
            f"<b>{fmt(used)}</b> / {fmt(limit)} токенов. "
            "Модель отключена, работает fallback."
        )
    percent = used * 100 // limit if limit else 0
    return f"⚠️ Глобальный бюджет LLM: <b>{fmt(used)}</b> / {fmt(limit)} токенов ({percent}%)."


def praise_line(
    template: str,
    *,
    term: str,
    interval: str,
    streak: int = 0,
) -> str:
    """Fill a praise template, escaping the one value that comes from the user."""
    return render(
        template,
        term=escape(term),
        interval=escape(interval),
        streak=str(streak) if streak else "",
    )


def streak_notes(transition: StreakTransition | None) -> list[str]:
    """Render the streak events worth spelling out."""
    if transition is None:
        return []

    notes: list[str] = []
    used = transition.freezes_used
    if used:
        notes.append(
            f"🧊 Заморозка сохранила серию — пропущено дней: {used}. "
            f"Свободных заморозок: <b>{transition.state.freezes}</b>"
        )
    if transition.lost:
        notes.append("💔 Серия прервалась. Один ответ сегодня — и начнётся новая.")
    if transition.freeze_earned:
        notes.append(f"🧊 Новая заморозка. Теперь их <b>{transition.state.freezes}</b>")
    return notes


def queue_reminder(*, due_now: int, new_available: int, streak_days: int) -> str:
    """The morning ping: what is waiting, and where the streak stands.

    Sent only when there is something to do — "you have nothing to review" is a
    notification about the absence of a notification.
    """
    lines = ["☀️ <b>Доброе утро!</b>", ""]

    parts: list[str] = []
    if due_now:
        parts.append(f"к повторению — <b>{due_now}</b>")
    if new_available:
        parts.append(f"новых — <b>{new_available}</b>")
    lines.append("Ждут: " + ", ".join(parts) + ".")

    if streak_days > 1:
        lines.append(
            f"🔥 Серия {streak_days} {_plural(streak_days, 'день', 'дня', 'дней')} — не прерывайте."
        )
    lines += ["", "<i>Нажмите «" + BTN_REVIEW + "», когда будет минута.</i>"]
    return "\n".join(lines)


def heatmap_grid(days: Sequence[int]) -> str:
    """The 28-day heatmap as four rows of seven, oldest first."""
    cells = digest_heatmap(days)
    return "\n".join("".join(cells[index : index + 7]) for index in range(0, HEATMAP_DAYS, 7))


def weekly_digest(
    digest: WeeklyDigest,
    *,
    streak_days: int,
    new_available: int = 0,
) -> str:
    """The Monday summary: the week's figures, the hard words, the heatmap.

    It takes the morning slot, so it also carries that slot's job: what is
    waiting right now and the call to review it.
    """
    lines = ["📅 <b>Итоги недели</b>", ""]
    lines.append(f"Отвечено: <b>{digest.total}</b> · верно: <b>{digest.correct}</b>")
    lines.append(f"Новых слов: <b>{digest.new_words}</b>")
    if streak_days > 1:
        lines.append(f"🔥 Серия: <b>{streak_days}</b>")
    if digest.weak:
        weak = ", ".join(f"<b>{escape(term)}</b> ({count})" for term, count in digest.weak)
        lines += ["", f"Трудные слова: {weak}"]

    queue = f"К повторению сейчас: <b>{digest.due_now}</b>"
    if new_available:
        queue += f" · новых в очереди: <b>{new_available}</b>"
    queue += f" · в ближайшую неделю: <b>{digest.due_week}</b>"
    lines += ["", queue]
    if digest.due_now or new_available:
        lines.append(f"<i>Нажмите «{BTN_REVIEW}», когда будет минута.</i>")

    lines += [
        "",
        heatmap_grid(digest.days),
        "<i>Ответы за последние 4 недели.</i>",
    ]
    return "\n".join(lines)


def evening_reminder(
    *,
    streak_days: int,
    due_now: int,
    new_available: int,
    streak_warning: bool,
) -> str:
    """The evening slot: the queue remainder and, when due, the streak warning.

    One message for the rest of the day — the warning and the remainder are the
    same ask, so splitting them would be two notifications for one action.
    """
    total = due_now + new_available
    if streak_warning:
        lines = [
            f"🔥 <b>Серия {streak_days} "
            f"{_plural(streak_days, 'день', 'дня', 'дней')} под угрозой.</b>",
            "",
            "Сегодня ещё ни одной карточки. Пара минут — и день засчитан.",
        ]
    else:
        lines = ["🌙 <b>Вечерняя проверка</b>"]

    if total:
        lines.append("")
        lines.append(
            f"<i>Ждут {total} {_plural(total, 'карточка', 'карточки', 'карточек')}. "
            f"Нажмите «{BTN_REVIEW}».</i>"
        )
    return "\n".join(lines)


def streak_summary(state: StreakState) -> str:
    if not state.is_alive:
        head = "🔥 Серия: <b>не начата</b>"
    else:
        head = f"🔥 Серия: <b>{state.current}</b> {_plural(state.current, 'день', 'дня', 'дней')}"
        if state.longest > state.current:
            head += f" · лучшая {state.longest}"

    parts = [head]
    if state.freezes:
        parts.append(f"🧊 Заморозки: <b>{state.freezes}</b>")
    if state.missed_days:
        parts.append(f"Пропущено дней: <b>{state.missed_days}</b>")
    return "\n".join(parts)


def suggestion_offer(draft: CardDraft, *, topic: str | None = None) -> str:
    """Offer one new-word candidate after a review run."""
    if not draft.translation.strip():
        lines = [
            "🌟 Вы делаете успехи — почти всё выучено!",
            "",
            "Модель недоступна — слово выбрано по частотности:",
            "",
            f"• {language_badge(draft.language)} <b>{escape(draft.term)}</b>",
            "",
            "<i>Нажмите «Добавить» и напишите перевод — сохраню карточку.</i>",
        ]
        if topic:
            lines += ["", f"<i>Тема: {escape(topic)}</i>"]
        return "\n".join(lines)
    lines = [
        "🌟 Вы делаете успехи — почти всё выучено!",
        "",
        "Добавить новое слово?",
        "",
        *cards_listing([draft]),
    ]
    if topic:
        lines += ["", f"<i>Тема: {escape(topic)}</i>"]
    return "\n".join(lines)


def suggestion_accepted(term: str) -> str:
    return f"✅ Добавил «{escape(term)}» в колоду. Первое повторение — завтра."


def suggestion_duplicate(term: str) -> str:
    return f"«{escape(term)}» уже есть в колоде."


def suggestion_dismissed() -> str:
    return "Хорошо, в другой раз."


def suggestion_another_failed() -> str:
    return "Не получилось подобрать другое слово — попробуйте позже."


def suggestion_translation_prompt(term: str) -> str:
    return (
        f"✍️ Напишите перевод слова <b>{escape(term)}</b> одним сообщением.\n\n"
        "<i>Чтобы выйти, отправьте /review или любую команду.</i>"
    )


def suggestion_translation_empty() -> str:
    return "Перевод не может быть пустым — напишите перевод слова одним сообщением."


def import_result(outcome: ImportOutcome, deck_name: str) -> str:
    lines: list[str] = []
    if outcome.added:
        word = _plural(len(outcome.added), "слово", "слова", "слов")
        lines.append(f"✅ Добавил {len(outcome.added)} {word} в «{escape(deck_name)}».")
    else:
        lines.append("Новых слов не добавилось.")

    if outcome.skipped_existing:
        lines.append("")
        lines.append(f"Уже были в колоде: {_terms(outcome.skipped_existing)}")
    if outcome.skipped_in_batch:
        lines.append(f"Повторились в сообщении: {_terms(outcome.skipped_in_batch)}")
    if outcome.added:
        lines.append("")
        lines.append("Первое повторение — завтра: в день добавления слова не показываются.")
    return "\n".join(lines)


def deck_list(rows: list[tuple[str, int]], total: int) -> str:
    entries = [[f"• {escape(name)} — {count}"] for name, count in rows[:PREVIEW_DECKS]]
    deck_total = len(rows)
    lines = _fit_entries(
        [f"📚 <b>Колоды</b> — всего слов: {total}", ""],
        entries,
        ["", "<i>✏️ — переименовать, 🗑 — удалить колоду.</i>"],
        total=deck_total,
        footer=_more_footer(deck_total),
    )
    return fit_text("\n".join(lines))


def deck_delete_confirm(name: str, cards: int) -> str:
    word = _plural(cards, "карточка", "карточки", "карточек")
    return f"🗑 Удалить колоду «{escape(name)}»? В ней {cards} {word}. Это необратимо."


def deck_deleted(name: str) -> str:
    # Shown as a callback toast, which has no parse_mode: raw text, no escaping.
    return f"Колода «{name}» удалена."


def deck_rename_stale() -> str:
    return "Переименование уже открыто — введите имя или нажмите «Отмена»."


def deck_delete_cancelled() -> str:
    return "Удаление отменено — колода на месте."


def deck_default_undeletable() -> str:
    """The refusal: the default deck is where uncategorised words land."""
    return "Основную колоду удалить нельзя — в неё попадают новые слова."


def deck_rename_prompt(name: str) -> str:
    return (
        f"✏️ Новое имя для колоды «{escape(name)}»?\n\n"
        f"Напишите его одним сообщением — до {DECK_NAME_LIMIT} символов."
    )


def deck_renamed(old_name: str, new_name: str) -> str:
    return f"✅ Колода «{escape(old_name)}» теперь «{escape(new_name)}»."


def deck_rename_cancelled() -> str:
    return "Переименование отменено."


def deck_name_invalid() -> str:
    return f"Имя колоды не может быть пустым или длиннее {DECK_NAME_LIMIT} символов."


def deck_name_taken(name: str) -> str:
    return f"Колода «{escape(name)}» уже есть — напишите другое имя."


def deck_unavailable() -> str:
    return "Колода больше не доступна — откройте список заново."


def stats(
    user_stats: UserStats,
    timezone_name: str,
    retention: float,
    *,
    streak: StreakState | None = None,
    heatmap: Sequence[int] | None = None,
) -> str:
    lines = [
        "📊 <b>Статистика</b>",
        "",
        f"Всего слов: <b>{user_stats.total_cards}</b>",
        f"К повторению сейчас: <b>{user_stats.due_now}</b>",
        f"Новых в очереди: <b>{user_stats.new_cards}</b>",
        f"Повторений сегодня: <b>{user_stats.reviews_today}</b>",
        f"Новых слов сегодня: <b>{user_stats.new_today}</b>",
    ]
    if streak is not None:
        lines += ["", streak_summary(streak)]
    if heatmap is not None:
        lines += ["", heatmap_grid(heatmap), "<i>Ответы за последние 4 недели.</i>"]
    lines += [
        "",
        f"<i>Часовой пояс: {escape(timezone_name)} · целевая вероятность "
        f"вспоминания: {retention:.0%}</i>",
    ]
    return "\n".join(lines)


def explain(answer: str) -> str:
    return f"💬 {escape(answer)}\n\n<i>Чтобы сохранить слово, отправьте его перевод через тире.</i>"


def global_error() -> str:
    return "Что-то сломалось на моей стороне. Уже записал в лог — попробуйте ещё раз."


def _display_answer(typed: str) -> str:
    if len(typed) <= ANSWER_DISPLAY_LIMIT:
        return typed
    return typed[:ANSWER_DISPLAY_LIMIT].rstrip() + "…"


def _terms(terms: list[str]) -> str:
    shown = terms[:10]
    text = ", ".join(f"<code>{escape(term)}</code>" for term in shown)
    if len(terms) > len(shown):
        text += f" и ещё {len(terms) - len(shown)}"
    return text


def _plural(count: int, one: str, few: str, many: str) -> str:
    if count % 10 == 1 and count % 100 != 11:
        return one
    if 2 <= count % 10 <= 4 and not 12 <= count % 100 <= 14:
        return few
    return many


def _seconds_until(moment: datetime) -> float:
    target = ensure_utc(moment) or utcnow()
    return (target - utcnow()).total_seconds()
