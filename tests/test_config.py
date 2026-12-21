"""Defaults that protect the public bot from accidental load spikes."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from eng_remember.config import (
    BotSettings,
    LlmSettings,
    ReviewSettings,
    Settings,
    SuggestionSettings,
)


def test_twenty_updates_may_be_in_flight_per_process() -> None:
    assert BotSettings().tasks_concurrency_limit == 20


def test_free_tier_llm_limits_are_daily() -> None:
    llm = LlmSettings()

    assert llm.max_calls_per_day == 60
    assert llm.max_example_calls_per_day == 30
    assert llm.max_tokens_per_day == 100_000
    assert llm.max_tokens_per_day_global == 2_000_000
    assert llm.global_alert_percent == 80


def test_llm_budget_fits_reasoning_and_a_full_discovery_batch() -> None:
    """Reasoning tokens count against the output limit.

    A 20-word request is oversampled to 28 cards; the model used in production
    spent about 4.5k completion tokens on that (reasoning plus JSON), so 1500
    cut it off mid-answer and every retry failed the same way.
    """
    llm = LlmSettings()

    assert llm.max_output_tokens >= 8000
    assert llm.timeout_seconds >= 90
    assert llm.reasoning_effort == "none"


def test_inbound_guards_have_safe_defaults() -> None:
    bot = BotSettings()

    assert bot.messages_per_minute == 10
    assert bot.callbacks_per_minute == 30
    assert bot.duplicate_message_ttl_seconds == 60.0
    assert bot.admin_chat_id is None


def test_a_review_run_is_a_short_random_portion() -> None:
    bot = BotSettings()

    assert bot.review_session_min_cards == 15
    assert bot.review_session_max_cards == 20


def test_the_session_range_must_be_ordered() -> None:
    with pytest.raises(ValidationError):
        BotSettings(review_session_min_cards=20, review_session_max_cards=15)


def test_the_easy_threshold_leaves_room_for_typing() -> None:
    """The grade must reward recall, not typing speed.

    Production answers showed a 5-second bar caught only 1.6% of correct
    answers: the timer runs from the card appearing to the message being sent,
    so it includes reading the front and typing the whole word on a phone.
    The median correct answer took ~14s and the fastest quartile ~10s, so the
    bar sits at the fast-quartile mark instead of below the whole distribution.
    """
    assert ReviewSettings().easy_threshold_seconds == 10.0


def test_suggestion_defaults_cover_the_planned_scenario() -> None:
    suggestions = SuggestionSettings()

    assert suggestions.enabled is True
    assert suggestions.threshold_cards == 10
    assert suggestions.per_day == 2
    assert suggestions.candidates == 8


@pytest.mark.parametrize(
    "kwargs",
    [
        {"threshold_cards": 0},
        {"per_day": -1},
        {"candidates": 0},
        {"candidates": 21},
    ],
)
def test_suggestion_limits_reject_out_of_range_values(kwargs: dict[str, int]) -> None:
    with pytest.raises(ValidationError):
        SuggestionSettings(**kwargs)


def test_suggestion_zero_per_day_is_valid_and_parsed_from_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SUGGESTIONS__PER_DAY", "0")

    settings = Settings(_env_file=None)

    assert settings.suggestions.per_day == 0
    assert settings.suggestions.enabled is True
    assert settings.suggestions.threshold_cards == 10
    assert settings.suggestions.candidates == 8
