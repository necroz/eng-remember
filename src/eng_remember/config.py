"""Application settings.

Everything tunable lives here and is read from environment variables (optionally
via a ``.env`` file). Nested sections use a double underscore, so the LLM key is
``LLM__API_KEY`` and the retention target is ``SRS__DESIRED_RETENTION``.

Settings are passed around explicitly instead of being imported as a global
singleton: the bot builds them once in ``__main__``, tests build their own.
"""

from __future__ import annotations

from datetime import time
from functools import lru_cache
from typing import Literal

from pydantic import BaseModel, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ParseModeName = Literal["HTML", "MarkdownV2", "Markdown"]

# The engine is async, so each URL must name an async driver: a bare
# ``postgresql://`` would hand SQLAlchemy the synchronous psycopg2 and fail at
# the first query instead of at startup. SQLite needs no driver for the sync
# form used by tooling.
ALLOWED_DATABASE_SCHEMES = ("postgresql+asyncpg://", "sqlite+aiosqlite://", "sqlite://")

LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


class BotSettings(BaseModel):
    """How the Telegram side behaves."""

    # Every text the bot sends is HTML: values are escaped where they are
    # interpolated and the emphasis is written as tags. Another parse mode would
    # show those tags to the learner, so it is a startup error rather than an
    # option. The type stays wide for compatibility; the validator narrows it.
    parse_mode: ParseModeName = "HTML"
    default_deck_name: str = "Основная колода"
    default_timezone: str = "UTC"
    new_cards_per_day: int = Field(default=20, ge=0)
    # One review run is a short portion, not the whole backlog: the size is
    # picked at random inside this range every time the learner starts.
    review_session_min_cards: int = Field(default=15, ge=1)
    review_session_max_cards: int = Field(default=20, ge=1)
    practice_size: int = Field(default=10, ge=4, le=50, description="Questions per practice quiz")
    request_timeout_seconds: float = Field(default=10.0, gt=0)
    drop_pending_updates: bool = False
    tasks_concurrency_limit: int = Field(
        default=20,
        ge=1,
        description="Maximum updates processed concurrently per bot process",
    )
    user_concurrency_limit: int = Field(
        default=3,
        ge=1,
        description="Maximum updates from one learner processed at once",
    )
    messages_per_minute: int = Field(
        default=30,
        ge=1,
        description="Inbound messages allowed per learner in any rolling minute",
    )
    callbacks_per_minute: int = Field(
        default=30,
        ge=1,
        description="Inbound button presses allowed per learner in any rolling minute",
    )
    duplicate_message_ttl_seconds: float = Field(
        default=60.0,
        ge=0,
        description="Ignore identical text from one learner for this many seconds; 0 disables",
    )
    admin_chat_id: int | None = Field(
        default=None,
        description="Telegram chat that receives global budget alerts",
    )

    @model_validator(mode="after")
    def _session_range_is_ordered(self) -> BotSettings:
        if self.review_session_min_cards > self.review_session_max_cards:
            raise ValueError("review_session_min_cards must not exceed review_session_max_cards")
        return self

    @field_validator("parse_mode")
    @classmethod
    def _html_only(cls, value: ParseModeName) -> ParseModeName:
        if value != "HTML":
            raise ValueError("bot texts are HTML-only: parse_mode must be 'HTML'")
        return value


class LlmSettings(BaseModel):
    """OpenAI-compatible chat completions endpoint.

    The same code talks to OpenAI, OpenRouter, DeepSeek, vLLM or Ollama — only
    ``base_url``, ``api_key`` and ``model`` differ. With no key the bot falls
    back to the rule-based parser and stays fully usable offline.
    """

    enabled: bool = True
    base_url: str = "https://api.openai.com/v1"
    api_key: SecretStr | None = None
    model: str = "gpt-4o-mini"
    # Optional standby endpoint used when the primary fails: a dead key, an
    # exhausted provider quota or an outage. Empty ``fallback_api_key`` disables
    # it. The standby inherits every policy setting (limits, timeouts, retries)
    # from this object; only the wire destination and the model change.
    fallback_base_url: str = ""
    fallback_api_key: SecretStr | None = None
    fallback_model: str = ""
    # Extra HTTP headers sent with every request. Some gateways route on a
    # header of their own (OpenCode Go requires ``x-opencode-session``), while
    # OpenRouter likes attribution headers. Kept as a mapping so provider quirks
    # stay configuration, not code.
    extra_headers: dict[str, str] = Field(default_factory=dict)
    # The standby route usually lives on a different host, so it does not
    # inherit the primary's headers: a session or attribution header meant for
    # one provider should not leak to another. When the standby has no endpoint
    # of its own it is the same host, and the primary's headers are reused.
    fallback_extra_headers: dict[str, str] = Field(default_factory=dict)
    temperature: float = Field(default=0.0, ge=0.0, le=2.0)
    # Structured JSON tasks do not need chain-of-thought, but not every provider
    # knows this parameter: "none" is a 400 on gpt-4o-mini. It is therefore
    # unset by default and not sent at all, letting the provider apply its own
    # default; a provider that rejects it once is remembered for the process.
    # Set to "none" to spend the whole output budget on the answer, or to
    # "low"/"medium"/"high" to keep some thinking.
    reasoning_effort: str | None = Field(default=None)
    # Reasoning models spend part of this timeout thinking before they write a
    # single character; a discovery batch of 28 cards takes tens of seconds.
    timeout_seconds: float = Field(default=120.0, gt=0)
    max_output_tokens: int = Field(
        default=8000,
        ge=1,
        description="Output cap, reasoning tokens included",
    )
    retries: int = Field(default=2, ge=0, description="Extra attempts after a bad answer")
    max_calls_per_day: int = Field(
        default=60,
        ge=0,
        description="Interactive model calls per learner in any rolling 24 hours",
    )
    max_example_calls_per_day: int = Field(
        default=30,
        ge=0,
        description="Example-generation calls per learner in any rolling 24 hours",
    )
    max_tokens_per_day: int = Field(
        default=100_000,
        ge=0,
        description="Tokens per learner in any rolling 24 hours; 0 disables the check",
    )
    max_tokens_per_day_global: int = Field(
        default=2_000_000,
        ge=0,
        description="Tokens across all learners in any rolling 24 hours; 0 disables the check",
    )
    global_alert_percent: int = Field(
        default=80,
        ge=1,
        le=100,
        description="Send an admin alert when the global token budget reaches this percentage",
    )

    @property
    def primary_configured(self) -> bool:
        if not self.enabled or self.api_key is None:
            return False
        return bool(self.api_key.get_secret_value().strip())

    @property
    def fallback_configured(self) -> bool:
        if not self.enabled or self.fallback_api_key is None:
            return False
        return bool(self.fallback_api_key.get_secret_value().strip())

    @property
    def is_configured(self) -> bool:
        """The bot has at least one usable model route."""
        return self.primary_configured or self.fallback_configured

    def fallback_copy(self) -> LlmSettings:
        """The same policy pointed at the standby destination.

        Only call this when :attr:`fallback_configured` is true. The copy keeps
        the primary's retry/deadline/quota policy and inherits its endpoint and
        model when the standby does not name its own.
        """
        own_endpoint = self.fallback_base_url.strip()
        if self.fallback_extra_headers:
            headers = self.fallback_extra_headers
        elif own_endpoint:
            headers = {}
        else:
            headers = self.extra_headers
        return self.model_copy(
            update={
                "base_url": own_endpoint or self.base_url,
                "api_key": self.fallback_api_key,
                "model": self.fallback_model.strip() or self.model,
                "extra_headers": headers,
                "fallback_api_key": None,
                "fallback_extra_headers": {},
            }
        )


class SrsSettings(BaseModel):
    """Tuning knobs of the FSRS scheduler.

    ``desired_retention`` is the probability of recall the scheduler aims at when
    it picks the next interval: 0.9 means "show it again when the chance of
    remembering drops to 90%". Higher values mean shorter intervals, more work,
    better retention.
    """

    desired_retention: float = Field(default=0.9, gt=0.7, le=0.99)
    maximum_interval_days: int = Field(default=365, ge=1)
    enable_fuzzing: bool = True
    learning_steps_minutes: tuple[int, ...] = (1, 10)
    relearning_steps_minutes: tuple[int, ...] = (10,)


class ReviewSettings(BaseModel):
    """How a typed answer turns into a grade."""

    easy_threshold_seconds: float = Field(
        default=10.0,
        gt=0,
        description="A correct answer faster than this earns the easy grade",
    )
    leech_threshold: int = Field(
        default=4,
        ge=2,
        description="Failed answers before the treatment menu is offered",
    )
    examples_per_card: int = Field(
        default=3,
        ge=1,
        le=5,
        description="Example sentences kept per card; prompts ask for up to three",
    )


class StreakSettings(BaseModel):
    """Rules of the daily streak and its freezes.

    A day counts as soon as the learner answers one card; the bar is deliberately
    low, because the mechanic rewards coming back daily, not volume.
    """

    enabled: bool = True
    freeze_initial: int = Field(default=1, ge=0, le=10)
    freeze_max: int = Field(default=3, ge=0, le=10)
    freeze_every_days: int = Field(default=7, ge=0, description="0 disables earning")
    milestones: tuple[int, ...] = (3, 7, 14, 30, 50, 100, 200, 365)


class DiscoverySettings(BaseModel):
    """How many extra words to look for, and how long to keep asking."""

    default_count: int = Field(default=10, ge=1, le=50)
    max_count: int = Field(default=30, ge=1, le=100)
    # Suggestions are filtered against the collection and, for text-based
    # discovery, against the text itself — so ask for more than was requested.
    oversample: float = Field(default=1.4, ge=1.0, le=3.0)
    max_clarification_rounds: int = Field(default=2, ge=0, le=5)
    context_text_min_length: int = Field(
        default=200,
        ge=0,
        description="A message at least this long is treated as source text, not a topic",
    )


class SuggestionSettings(BaseModel):
    """When and how often the bot offers a new word after a review run."""

    enabled: bool = True
    threshold_cards: int = Field(
        default=10,
        ge=1,
        description="Offer a word only after a session shorter than this many cards",
    )
    per_day: int = Field(
        default=2,
        ge=0,
        description="Shown candidates per learner's local day; 0 disables suggestions",
    )
    candidates: int = Field(
        default=8,
        ge=1,
        le=20,
        description="Candidate words requested from the model per suggestion",
    )


class ReminderSettings(BaseModel):
    """When the bot is allowed to write first.

    Reminders are dispatched by a periodic tick that catches up rather than by
    exact-time scheduling: a bot that was down at 08:00 still sends the morning
    reminder when it starts at 09:00, and nobody gets a message at 03:00 because
    a timer drifted.
    """

    enabled: bool = True
    tick_seconds: int = Field(default=600, ge=30, le=3600)
    default_time: time = time(8, 0)
    default_streak_time: time = time(18, 0)
    digest_weekday: int = Field(
        default=0,
        ge=0,
        le=6,
        description="Weekday of the weekly digest; 0 is Monday, as date.weekday() counts",
    )
    digest_enabled: bool = Field(
        default=True,
        description="Global switch for the digest; learners can also switch theirs off",
    )
    # How many learners are fetched and decided at once. A tick always walks the
    # whole candidate list — a ceiling here would mean accounts past it never got
    # looked at, because every tick restarts from the lowest id.
    batch_size: int = Field(default=200, ge=1, le=2000)


class Settings(BaseSettings):
    """Root settings object."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_nested_delimiter="__",
        case_sensitive=False,
        extra="ignore",
    )

    bot_token: SecretStr | None = None
    # Port matches the mapping published by docker-compose.yml.
    database_url: str = "postgresql+asyncpg://eng:eng@localhost:55432/eng_remember"
    db_echo: bool = False
    # Every concurrent update may hold a session while it waits for the model,
    # and the reminder tick, the digest and the pruner connect on their own.
    # The pool therefore has to cover BOT__TASKS_CONCURRENCY_LIMIT plus
    # background work; a smaller pool queues requests here instead of running
    # them. 10 + 15 = 25 for the default limit of 20.
    db_pool_size: int = Field(default=10, ge=1)
    db_max_overflow: int = Field(default=15, ge=0)

    log_level: str = "INFO"
    log_json: bool = True
    log_llm_payloads: bool = False
    llm_call_retention_days: int = Field(
        default=90,
        ge=0,
        description="Prune LLM audit rows older than this many days; 0 keeps them forever",
    )

    bot: BotSettings = BotSettings()
    llm: LlmSettings = LlmSettings()
    srs: SrsSettings = SrsSettings()
    review: ReviewSettings = ReviewSettings()
    streak: StreakSettings = StreakSettings()
    discovery: DiscoverySettings = DiscoverySettings()
    suggestions: SuggestionSettings = SuggestionSettings()
    reminders: ReminderSettings = ReminderSettings()

    @property
    def is_sqlite(self) -> bool:
        return self.database_url.startswith("sqlite")

    @field_validator("database_url")
    @classmethod
    def _known_database_scheme(cls, value: str) -> str:
        url = value.strip()
        if not url:
            raise ValueError(
                "database_url is empty; use one of " + ", ".join(ALLOWED_DATABASE_SCHEMES)
            )
        if not url.startswith(ALLOWED_DATABASE_SCHEMES):
            scheme = url.split(":", 1)[0]
            hint = (
                " (PostgreSQL needs the async driver: postgresql+asyncpg://)"
                if scheme == "postgresql"
                else ""
            )
            raise ValueError(
                f"database_url must start with one of {', '.join(ALLOWED_DATABASE_SCHEMES)}; "
                f"got {scheme}{hint}"
            )
        return url

    @field_validator("log_level")
    @classmethod
    def _known_log_level(cls, value: str) -> str:
        level = value.strip().upper()
        if level not in LOG_LEVELS:
            raise ValueError(f"log_level must be one of {', '.join(LOG_LEVELS)}; got {value!r}")
        return level


def require_bot_token(settings: Settings) -> str:
    """The token, or a message explaining how to get one.

    Both entry points need it, and both should fail the same readable way rather
    than with a traceback through the event loop.
    """
    from eng_remember.errors import ConfigurationError

    token = settings.bot_token
    value = token.get_secret_value().strip() if token is not None else ""
    if not value:
        raise ConfigurationError(
            "BOT_TOKEN is not set. Copy .env.example to .env and paste the token "
            "you got from @BotFather."
        )
    return value


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Cached settings for process entrypoints (bot, CLI)."""
    return Settings()
