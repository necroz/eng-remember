"""Defaults that protect the public bot from accidental load spikes."""

from __future__ import annotations

import os

import pytest
from pydantic import SecretStr, ValidationError

from eng_remember.config import (
    BotSettings,
    LlmSettings,
    ReviewSettings,
    Settings,
    SuggestionSettings,
    require_bot_token,
)
from eng_remember.errors import ConfigurationError
from tests.helpers import neutralize_settings_env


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
    # Off by default: an unset parameter is not sent at all, so providers that
    # do not know it never reject a request, and a reasoning model keeps its
    # own default unless the operator asks otherwise.
    assert llm.reasoning_effort is None


def test_pool_defaults_cover_concurrency() -> None:
    """A connection slot for every in-flight update, plus room for background work.

    Each of the ``tasks_concurrency_limit`` updates may hold a session while it
    waits for a model answer, and the reminder tick, the digest and the pruner
    connect on their own. A pool smaller than that makes handlers queue on the
    pool instead of doing their work.
    """
    settings = Settings(_env_file=None)

    assert settings.db_pool_size + settings.db_max_overflow >= (
        settings.bot.tasks_concurrency_limit + 5
    )


@pytest.mark.parametrize(
    "url",
    [
        "postgresql+asyncpg://eng:eng@localhost:55432/eng_remember",
        "sqlite+aiosqlite:////tmp/eng-remember.db",
        "sqlite://",
    ],
)
def test_supported_database_urls_are_accepted(url: str) -> None:
    assert Settings(_env_file=None, database_url=url).database_url == url


@pytest.mark.parametrize(
    "url",
    [
        "mysql://eng:eng@localhost/eng_remember",
        # A synchronous driver would fail at the first query instead of at startup.
        "postgresql://eng:eng@localhost/eng_remember",
        "",
    ],
)
def test_database_url_rejects_unknown_scheme(url: str) -> None:
    with pytest.raises(ValidationError, match="database_url"):
        Settings(_env_file=None, database_url=url)


def test_the_sync_postgresql_url_names_the_async_driver() -> None:
    """The most common mistake gets an actionable message, not just "got ..."."""
    with pytest.raises(ValidationError, match="asyncpg"):
        Settings(_env_file=None, database_url="postgresql://user:pass@host/db")


def test_log_level_normalized_and_validated() -> None:
    """Operators type lower case; a typo must not silently fall back to INFO."""
    assert Settings(_env_file=None, log_level="debug").log_level == "DEBUG"
    assert Settings(_env_file=None, log_level=" Warning ").log_level == "WARNING"

    with pytest.raises(ValidationError, match="WARNING"):
        Settings(_env_file=None, log_level="verbose")


def test_inbound_guards_have_safe_defaults() -> None:
    bot = BotSettings()

    assert bot.messages_per_minute == 30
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


def test_a_standby_route_makes_the_model_configured() -> None:
    """A key on either route is enough to use the model."""
    settings = LlmSettings(fallback_api_key=SecretStr("standby-key"))

    assert settings.primary_configured is False
    assert settings.fallback_configured is True
    assert settings.is_configured is True


def test_the_standby_inherits_the_endpoint_and_model_when_omitted() -> None:
    settings = LlmSettings(
        base_url="https://primary.example/v1",
        api_key=SecretStr("primary-key"),
        model="primary-model",
        fallback_api_key=SecretStr("standby-key"),
    )

    standby = settings.fallback_copy()

    assert standby.base_url == "https://primary.example/v1"
    assert standby.model == "primary-model"
    assert standby.api_key is not None
    assert standby.api_key.get_secret_value() == "standby-key"
    assert standby.fallback_configured is False


def test_headers_stay_on_the_host_they_were_meant_for() -> None:
    """A routing header of the primary must not leak to another provider."""
    settings = LlmSettings(
        base_url="https://gateway.example/v1",
        api_key=SecretStr("primary-key"),
        model="primary-model",
        extra_headers={"x-opencode-session": "bot"},
        fallback_base_url="https://standby.example/v1",
        fallback_api_key=SecretStr("standby-key"),
    )

    standby = settings.fallback_copy()

    assert standby.extra_headers == {}


def test_a_standby_on_the_same_host_reuses_the_headers() -> None:
    settings = LlmSettings(
        base_url="https://gateway.example/v1",
        api_key=SecretStr("primary-key"),
        model="primary-model",
        extra_headers={"x-opencode-session": "bot"},
        fallback_api_key=SecretStr("standby-key"),
        fallback_model="standby-model",
    )

    standby = settings.fallback_copy()

    assert standby.extra_headers == {"x-opencode-session": "bot"}


def test_explicit_standby_headers_win() -> None:
    settings = LlmSettings(
        base_url="https://gateway.example/v1",
        api_key=SecretStr("primary-key"),
        extra_headers={"x-opencode-session": "bot"},
        fallback_base_url="https://standby.example/v1",
        fallback_api_key=SecretStr("standby-key"),
        fallback_extra_headers={"x-standby": "1"},
    )

    standby = settings.fallback_copy()

    assert standby.extra_headers == {"x-standby": "1"}


def test_the_standby_uses_its_own_endpoint_and_model() -> None:
    settings = LlmSettings(
        base_url="https://primary.example/v1",
        api_key=SecretStr("primary-key"),
        model="primary-model",
        fallback_base_url="https://standby.example/v1",
        fallback_api_key=SecretStr("standby-key"),
        fallback_model="standby-model",
    )

    standby = settings.fallback_copy()

    assert standby.base_url == "https://standby.example/v1"
    assert standby.model == "standby-model"


def test_parse_mode_markdown_rejected() -> None:
    """The bot's texts are HTML; another parse mode would show raw tags."""
    with pytest.raises(ValidationError):
        BotSettings(parse_mode="MarkdownV2")


def test_parse_mode_html_is_the_only_accepted_value() -> None:
    assert BotSettings().parse_mode == "HTML"


class TestBotToken:
    """The one setting without a default: both entry points refuse to start without it."""

    def test_a_missing_token_explains_where_to_get_one(self) -> None:
        settings = Settings(_env_file=None)

        with pytest.raises(ConfigurationError) as excinfo:
            require_bot_token(settings)

        message = str(excinfo.value)
        assert "BOT_TOKEN" in message
        assert "@BotFather" in message

    @pytest.mark.parametrize("token", ["", "   ", "\n\t "])
    def test_an_empty_or_blank_token_is_rejected(self, token: str) -> None:
        settings = Settings(_env_file=None, bot_token=SecretStr(token))

        with pytest.raises(ConfigurationError, match="BOT_TOKEN"):
            require_bot_token(settings)

    def test_a_configured_token_is_returned_trimmed(self) -> None:
        """Whitespace around the value is a copy-paste artefact, not part of the token."""
        settings = Settings(_env_file=None, bot_token=SecretStr(" 42:TEST-TOKEN\n"))

        assert require_bot_token(settings) == "42:TEST-TOKEN"


class TestEnvironmentIsolation:
    """Exported variables must not change what the suite measures.

    The autouse fixture removes every settings prefix before each test, so any
    test that builds ``Settings`` starts from a clean environment. The guard
    below proves the neutraliser itself removes the prefixes and keeps unrelated
    variables; the fixture's ordering is exercised by every other test in the
    suite, not by a test that could only see its after-state.
    """

    def test_neutralisation_removes_settings_variables_and_keeps_the_rest(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LLM__API_KEY", "sk-test")
        monkeypatch.setenv("BOT_TOKEN", "42:TEST-TOKEN")
        monkeypatch.setenv("REMINDERS__BATCH_SIZE", "5")
        monkeypatch.setenv("UNRELATED_SETTING", "keep")

        neutralize_settings_env(monkeypatch)

        assert "LLM__API_KEY" not in os.environ
        assert "BOT_TOKEN" not in os.environ
        assert "REMINDERS__BATCH_SIZE" not in os.environ
        assert os.environ["UNRELATED_SETTING"] == "keep"
