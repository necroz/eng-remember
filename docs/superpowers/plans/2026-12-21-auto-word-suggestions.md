# Автоподсказки новых слов в конце повторения — план реализации

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Когда в конце сессии повторения отвечено меньше 10 карточек или повторять нечего, бот сам предлагает одно новое слово-кандидата с переводом, примером и кнопками «Добавить / Другое слово / Не сейчас».

**Architecture:** `SuggestionService` собирает профиль (язык, уровень, темы/теги), просит LLM-подбор через существующий `DiscoveryService`/`WordExplorer`, выбирает лучшего кандидата по частотному списку FrequencyWords и хранит предложение в `word_suggestions`. Колбэки обрабатывают добавление через `CardService.add_draft(source="suggested")`; триггеры живут в `bot/routers/review.py`.

**Tech Stack:** Python 3.12, aiogram 3, SQLAlchemy 2 async, Alembic, pydantic-settings, structlog; без новых runtime-зависимостей.

**Spec:** `docs/superpowers/specs/2026-12-21-auto-word-suggestions-design.md`

## Global Constraints

- Работает только с подключённой LLM; при `LlmError`/`LlmNotConfiguredError`/квоте — тихий пропуск без сообщения пользователю.
- Языки — все 17 из `domain/languages.py`; перевод всегда русский; кандидат одного языка.
- Частотные данные: FrequencyWords 2018, top-20k на 16 языков (`eng`, `cmn`, `hin`, `spa`, `arb`, `fra`, `ben`, `por`, `ind`, `deu`, `jpn`, `vie`, `tur`, `kor`, `tha`, `ita`), атрибуция CC-BY-SA 4.0; для `swh` списка нет.
- Настройки по умолчанию: `SUGGESTIONS__ENABLED=true`, `THRESHOLD_CARDS=10`, `PER_DAY=2`, `CANDIDATES=8`; env-префикс `SUGGESTIONS__`.
- Статусы: `offered`, `accepted`, `rejected`, `dismissed`, `duplicate`; глушит день только `dismissed`; все ранее показанные термины больше не предлагаются.
- Карточки из подсказки получают `source="suggested"` и первое повторение со следующего локального дня (через существующий `CardService._first_schedule`).
- После каждого таска `make check` зелёный; коммиты на русском.

## Review Focus

1. LLM падает/тормозит при триггере — пользователь всё равно получает сообщение о завершении повторения/пустой очереди первым, без ошибки и без подсказки.
2. Смешанная коллекция языков — в конце сессии кандидат на языке последней отвеченной карточки, при пустой очереди — на самом частом языке карточек, не наоборот.
3. Переход локальной полуночи — лимит `per_day` и «Не сейчас» считаются в часовом поясе пользователя, а не по UTC.
4. Устаревшие/повторные/чужие нажатия кнопок подсказки — alert `stale_button`, никаких дублей карточек и повторных LLM-вызовов.
5. Нет частотного списка (`swh`, отсутствующий файл) или слова нет в списке — кандидат всё равно предлагается в порядке модели, без падения.

---

### Task 1: Частотные списки и ранжирование

**Files:**
- Create: `src/eng_remember/services/frequency.py`
- Create: `src/eng_remember/data/frequency/*.txt.gz` (16 файлов), `src/eng_remember/data/frequency/NOTICE.md`
- Test: `tests/test_frequency.py`

**Interfaces:**
- Produces:
  - `FREQUENCY_LANGUAGES: frozenset[str]` — 16 кодов ISO 639-3.
  - `normalize_frequency_term(term: str) -> str` — NFKC, casefold, схлопывание пробелов, обрезка внешней пунктуации/пробелов; внутренние дефисы, апострофы и диакритика сохраняются.
  - `class FrequencyIndex:` `__init__(self, data_dir: Path | None = None)`, `rank(self, term: str, language: str) -> int | None`, `load(self, language: str) -> dict[str, int]` (ленивая загрузка и кеш; файл `data/frequency/{code}.txt.gz`, одна нормализованная запись на строку, ранг с 1; отсутствующий файл/язык → `{}`/`None`).
  - `frequency_index = FrequencyIndex()` — модульный экземпляр.
  - `choose_candidate(drafts: Sequence[CardDraft], *, level: str | None, index: FrequencyIndex = frequency_index) -> CardDraft | None` — фильтр `cefr` в пределах ±1 ступени от `level` (если есть хотя бы один подходящий; иначе без фильтра), сортировка по `(rank is None, rank or 0)` стабильно (порядок модели при равенстве/None), первый или `None`.
- Consumes: `CardDraft` из `repositories/cards.py`, `resolve_target_language` из `domain/languages.py`.

- [ ] **Step 1: Write failing tests** в `tests/test_frequency.py`:
  - `normalize_frequency_term("  «Café!» ") == "café"`, `"self-esteem"` и `"l'hôtel"` не теряют внутренние знаки, `"Ｈｅｌｌｏ"` → `"hello"`.
  - Через `tmp_path` и gzip-файл `eng.txt.gz` (`_write_list(tmp_path, ["the", "house", "york", "new"])`): `FrequencyIndex(data_dir=tmp_path).rank("House!", "eng") == 2`; фраза `"new house"` → `max(rank new=4, rank house=2) == 4`; `"new york"` при наличии отдельной строки фразы берёт её ранг; отсутствующая фраза/слово → `None`; `swh` → `None`; отсутствующий файл `fra` → `None`.
  - `choose_candidate`: при `level="B1"` кандидат `cefr="A1"` отбрасывается в пользу `cefr="B1"` даже с лучшим рангом; если в полосе ±1 никого нет — выбирается самый частый из всех; `rank=None` идут после найденных; при равных рангах сохраняется порядок модели; пустой список → `None`.
  - Smoke-тест: для всех 16 `FREQUENCY_LANGUAGES` файл существует через `importlib.resources.files("eng_remember").joinpath("data", "frequency", f"{code}.txt.gz")` и `FrequencyIndex().load(code)` непуст.

- [ ] **Step 2: Run tests → FAIL** (`uv run pytest tests/test_frequency.py -q`).

- [ ] **Step 3: Implement** `services/frequency.py`: нормализация, `load`/`rank`/фразы, `choose_candidate`; кеш словарей в экземпляре (не глобальный mutable без нужды — `frequency_index` один на процесс). Для `rank`: канонический код через `resolve_target_language`, неизвестный/`swh` → `None`; фраза (`" "` в ключе) — точный поиск, иначе худший ранг слов, только если все найдены.

- [ ] **Step 4: Add data files.** Сгенерировать `src/eng_remember/data/frequency/{code}.txt.gz` из `https://raw.githubusercontent.com/hermitdave/FrequencyWords/master/content/2018/{dir}/{dir}_50k.txt`:
  - соответствие: `eng→en`, `cmn→zh_cn+zh_tw`, `hin→hi`, `spa→es`, `arb→ar`, `fra→fr`, `ben→bn`, `por→pt+pt_br`, `ind→id`, `deu→de`, `jpn→ja`, `vie→vi`, `tur→tr`, `kor→ko`, `tha→th`, `ita→it`;
  - для одиночного списка — первые 20 000 строк; для `cmn` и `por` — сложить counts одинаковых слов из двух списков, отсортировать по убыванию counts и взять 20 000; в gz писать только слово (по одному на строку, UTF-8);
  - `NOTICE.md`: источник, ссылка на репозиторий, лицензия содержимого CC-BY-SA 4.0.

- [ ] **Step 5: Run tests + `make check` → PASS.**

- [ ] **Step 6: Commit** `feat: частотные списки и выбор кандидата по частоте`.

---

### Task 2: Настройки, модель предложения, репозиторий

**Files:**
- Modify: `src/eng_remember/config.py`, `src/eng_remember/domain/enums.py`, `src/eng_remember/models/__init__.py`, `src/eng_remember/repositories/cards.py`
- Create: `src/eng_remember/models/suggestion.py`, `src/eng_remember/repositories/suggestions.py`, миграция в `alembic/versions/` (head после `b7c1d9e4f2a3`)
- Test: `tests/test_config.py`, `tests/test_suggestion_repository.py`

**Interfaces:**
- Produces:
  - `SuggestionSettings(enabled=True, threshold_cards=10, per_day=2, candidates=8)`; `Settings.suggestions: SuggestionSettings`.
  - `SuggestionStatus(StrEnum)`: `OFFERED="offered"`, `ACCEPTED="accepted"`, `REJECTED="rejected"`, `DISMISSED="dismissed"`, `DUPLICATE="duplicate"` (в `domain/enums.py`, в `__all__`).
  - `WordSuggestion` (`word_suggestions`): `id`, `user_id` FK CASCADE, `language String(8)`, `term String(255)`, `draft JSON/JSONB`, `topic String(160) nullable`, `frequency_rank Integer nullable`, `status`, `card_id FK cards.id SET NULL nullable`, `created_at/updated_at` (TimestampMixin), `responded_at UtcDateTime nullable`; индекс `(user_id, created_at)`.
  - `SuggestionRepository`: `add(*, user_id, draft: CardDraft, topic, frequency_rank, now: datetime | None = None) -> WordSuggestion` (с заполнением `created_at` из `now`/`utcnow()`), `get(suggestion_id, *, user_id) -> WordSuggestion | None`, `count_since(user_id, *, since) -> int` (по `created_at`), `had_dismissed_since(user_id, *, since) -> bool` (статус `DISMISSED` и `responded_at >= since`), `terms_for_language(user_id, *, language) -> set[str]`, `resolve(suggestion, status, *, card_id=None, at=None) -> WordSuggestion` (ставит статус, `responded_at`, `card_id`).
  - `draft_to_dict(draft: CardDraft) -> dict[str, Any]`, `draft_from_dict(payload: Mapping[str, Any]) -> CardDraft` в `repositories/suggestions.py` (examples/tags как списки, `draft_from_dict` возвращает `CardDraft`, `.normalized()`).
  - `CardRepository.most_common_language(user_id) -> str | None` (forward-карточки, порядок `count desc, language asc`) и `forward_cards_for_language(user_id, *, language, limit=500) -> list[Card]` (forward, нужный язык, `order_by(Card.id.desc())`).
- Consumes: `CardDraft`/`CardRepository`, `SuggestionStatus`, `UtcDateTime`, `TimestampMixin`.

- [ ] **Step 1: Config tests** в `tests/test_config.py`: дефолты `SuggestionSettings()` и `ValidationError` на `threshold_cards=0`, `per_day=-1`, `candidates=0`/`21`; env-парсинг `SUGGESTIONS__PER_DAY=0` через `Settings(_env_file=None, ...)` (или `SuggestionSettings` напрямую). Run → FAIL, implement `SuggestionSettings` и поле в `Settings`, run → PASS.
- [ ] **Step 2: Repository tests** в `tests/test_suggestion_repository.py`:
  - `add/get` сохраняет все поля `CardDraft` (включая примеры, теги, `cefr`, `frequency`, `language`) и `draft_from_dict` возвращает эквивалентный `CardDraft`; статус по умолчанию `OFFERED`, `topic`/`frequency_rank` сохраняются.
  - `count_since` считает только строки пользователя с `created_at >= since`; `had_dismissed_since` истинно только для `DISMISSED` с `responded_at >= since` (не для `REJECTED`/`DUPLICATE`); `terms_for_language` — только этот пользователь и язык, все статусы; `resolve` меняет статус/`responded_at`/`card_id`.
  - `most_common_language` и `forward_cards_for_language`: пара forward/reverse считается один раз (forward), язык с большинством побеждает, `limit` и порядок newest-first работают.
  - Run → FAIL.
- [ ] **Step 3: Implement** enum, модель `WordSuggestion` (+ импорт в `models/__init__.py`), `repositories/suggestions.py`, методы `CardRepository`. Run repository tests → PASS.
- [ ] **Step 4: Migration.** `make db-up && make revision m="word suggestions"` (если Postgres недоступен — вручную файл с `down_revision = "b7c1d9e4f2a3"`), проверить upgrade/downgrade (создание/удаление таблицы и индекса), `make migrate && make migrate-check`. Run `make check` → PASS.
- [ ] **Step 5: Commit** `feat: таблица word_suggestions и настройки автоподсказок`.

---

### Task 3: Сервис подсказок и промпт

**Files:**
- Modify: `src/eng_remember/services/llm/prompts.py`, `src/eng_remember/services/llm/explorer.py`, `src/eng_remember/services/discovery.py`, `src/eng_remember/services/container.py`
- Create: `src/eng_remember/services/suggestions.py`
- Test: `tests/test_discovery.py`, `tests/test_suggestions_service.py`

**Interfaces:**
- Produces:
  - `build_expansion_prompt(..., prefer_frequent: bool = False)` — при `True` добавляет строку `"Prefer common, frequent words the learner will actually meet; the app will rank candidates by frequency."`.
  - `WordExplorer.expand(..., prefer_frequent: bool = False, purpose: str = "expand_words")` — передаёт в промпт и в `complete_json(purpose=...)`.
  - `DiscoveryService.expand(..., prefer_frequent: bool = False, purpose: str = "expand_words")` — пробрасывает в explorer.
  - В `services/suggestions.py`:
    - `SuggestionOffer(record: WordSuggestion, draft: CardDraft, allow_another: bool)` (dataclass slots).
    - `SuggestionService(*, cards, decks, suggestions, card_service, discovery, frequency, settings)`; `SUGGESTION_PURPOSE = "suggest_words"`.
    - `available` (enabled и discovery.available); `offer(user, *, language=None, now=None) -> SuggestionOffer | None`; `replace(user, previous, *, now=None) -> SuggestionOffer | None`; `accept(user, suggestion, *, now=None) -> Card | None`; `dismiss(user, suggestion, *, now=None) -> None`.
    - Профиль: темы = до 5 самых частых тегов forward-карточек языка + `Deck.topic` колод с карточками этого языка (дедуп, санитизация `flatten_line`, итоговая строка ≤160); если тем нет — до 10 последних терминов как `seeds`; уровень = `user.level` или самый частый `cefr` карточек, иначе `None`; нет карточек — язык `eng`, без тем/level.
    - `offer`/`replace`: лимит `per_day` по `local_day_start(user.timezone, now=moment)`, `dismissed` сегодня блокирует; `replace` наследует `previous.language`; при `LlmError` (включая not-configured/quota/global) — лог `suggestion_skipped` с причиной и `None`; выбирает через `choose_candidate(drafts, level=profile.level, index=self._frequency)`; просит `settings.candidates` штук; исключает `terms_for_language`; `allow_another = count_since(...) < per_day` после добавления строки.
    - `accept`: только если статус `OFFERED` (иначе `None`); `add_draft(user, draft_from_dict(...), deck=default_deck, source="suggested", now=moment)`; `DuplicateCardError` → `resolve(DUPLICATE)` и `None`; успех → `resolve(ACCEPTED, card_id=card.id)`.
    - `dismiss`: только `OFFERED` → `resolve(DISMISSED)`; иначе no-op.
    - Структурные логи: `suggestion_offered`, `suggestion_accepted`, `suggestion_rejected`, `suggestion_dismissed`, `suggestion_duplicate`, `suggestion_skipped` (поля `term`, `language`, `topic`, `frequency_rank`, `cefr`, `reason`).
  - `Services`: поля `suggestions: SuggestionRepository`, `suggestion_service: SuggestionService`; в `build_services` передать `frequency_index`, `settings.suggestions`.
- Consumes: Task 1 (`FrequencyIndex`, `frequency_index`, `choose_candidate`), Task 2 (модель/репозиторий/настройки), `DiscoveryService`, `CardService`.

- [ ] **Step 1: Prompt tests** в `tests/test_discovery.py` (или `tests/test_llm_*`): `build_expansion_prompt(..., prefer_frequent=True)` содержит `"Prefer common, frequent words"`, по умолчанию — нет; `discovery.expand(..., prefer_frequent=True, purpose="suggest_words")` кладёт `purpose == "suggest_words"` в `llm.calls[-1]`. Run → FAIL, implement промпт/explorer/discovery, run → PASS.
- [ ] **Step 2: Service tests** в `tests/test_suggestions_service.py` (LLM через `llm_services`/`llm`, частоты через `FrequencyIndex(tmp_path)` с детерминированным `eng.txt.gz`, сервис собирать с этим индексом):
  - `offer` возвращает кандидата с полями перевода/примера/cefr/tags, сохраняет строку `OFFERED` с `topic`/`frequency_rank`, `allow_another=True` при `per_day=2`; промпт содержит уровень/тему/`suggest_words`; язык по умолчанию `eng` без карточек, самый частый язык при карточках, явный `language` переопределяет.
  - Профиль: теги карточек и `Deck.topic` колод с карточками этого языка попадают в промпт; без тегов/тем в промпт идут до 10 последних терминов как seeds; без карточек — общая лексика без уровня.
  - `per_day=1`: второй `offer` → `None` без вызова LLM; после `dismiss` → `offer` в тот же локальный день `None`, следующий день (другие `now`) снова можно; `accept`/`duplicate` день не глушат; часовой пояс пользователя учитывается в границе суток.
  - `offer`/`replace` исключают ранее показанные термины (в т.ч. отклонённые и из прошлых дней); `replace` наследует язык предыдущего предложения (например, `fra` при английских карточках), ставит предыдущему `REJECTED`, новый `OFFERED`, `allow_another=False` при исчерпании лимита; при ошибке LLM предыдущий остаётся `OFFERED`.
  - `accept` создаёт ровно две карточки forward/reverse (`source="suggested"`, `due_at` на следующий локальный день, поля перевода/примеров сохранены), статус `ACCEPTED`, `card_id`; повторное добавление вручную → `None`, статус `DUPLICATE`, новых карточек нет.
  - `offer` при отсутствии LLM/`LlmError`/`LlmQuotaExceededError` → `None` без исключения; `swh`/пустой частотный индекс — кандидат берётся в порядке модели; level-фильтр ±1 и ранжирование проверяются через `choose_candidate` (Task 1).
  - `dismiss`/`accept` на не-`OFFERED` записи не меняют статус.
  - Run → FAIL.
- [ ] **Step 3: Implement** `services/suggestions.py` и проводку в `container.py` (репозиторий и сервис в `Services`). Run service tests → PASS, `make check` → PASS.
- [ ] **Step 4: Commit** `feat: сервис автоподсказок с ранжированием по частоте`.

---

### Task 4: UI подсказки и обработчики кнопок

**Files:**
- Modify: `src/eng_remember/bot/callbacks.py`, `src/eng_remember/bot/keyboards.py`, `src/eng_remember/bot/texts.py`, `src/eng_remember/bot/dispatcher.py`
- Create: `src/eng_remember/bot/routers/suggestions.py`
- Test: `tests/test_bot_suggestions.py`

**Interfaces:**
- Produces:
  - `SuggestAction = Literal["accept", "another", "dismiss"]`; `SuggestCB(CallbackData, prefix="sg")`: `action: SuggestAction`, `suggestion_id: int = 0`.
  - `texts`: константы `BTN_SUGGEST_ACCEPT="✅ Добавить"`, `BTN_SUGGEST_ANOTHER="🔄 Другое слово"`, `BTN_SUGGEST_DISMISS="❌ Не сейчас"`; `suggestion_offer(draft, *, topic=None) -> str` (заголовок «🌟 Вы делаете успехи — почти всё выучено!», «Добавить новое слово?», `cards_listing([draft])`, при теме `<i>Тема: {escape(topic)}</i>`); `suggestion_accepted(term) -> str` (`✅ Добавил «{term}» в колоду. Первое повторение — завтра.`); `suggestion_duplicate(term) -> str` (`«{term}» уже есть в колоде.`); `suggestion_dismissed() -> str` (`Хорошо, в другой раз.`); `suggestion_another_failed() -> str` (`Не получилось подобрать другое слово — попробуйте позже.`).
  - `keyboards.suggestion_actions(suggestion_id: int, *, allow_another: bool) -> InlineKeyboardMarkup`: «Добавить» всегда, «Другое слово» только при `allow_another`, «Не сейчас» всегда; `adjust(1)`.
  - Роутер `suggestions` (`build_router()`), включён в `build_dispatcher` до `capture`; колбэки:
    - `accept`: запись должна принадлежать пользователю и быть `OFFERED`, иначе `stale_button` alert; `suggestion_service.accept`, `services.commit()`, ответ/edit: `suggestion_accepted(term)` или `suggestion_duplicate(term)`.
    - `another`: та же проверка; `suggestion_service.replace`; при `None` — `query.answer(texts.suggestion_another_failed(), show_alert=True)` без редактирования; при успехе — `commit`, edit сообщения на нового кандидата с `suggestion_actions(..., allow_another=offer.allow_another)`.
    - `dismiss`: проверка; `suggestion_service.dismiss`, `commit`, edit на `suggestion_dismissed()`.
- Consumes: `SuggestionService`, `SuggestionRepository`, `SuggestionStatus`, `rendering.edit_or_send`.

- [ ] **Step 1: Write failing tests** в `tests/test_bot_suggestions.py`:
  - `suggestion_actions(id, allow_another=True/False)` содержит/не содержит `sg:another:...`.
  - Хелпер: засидить `WordSuggestion` через `build_services` с `llm` + `ScriptedClient.push_expand(...)` (или напрямую `SuggestionRepository.add` с `CardDraft`), затем `tap(dispatcher, bot, SuggestCB(...).pack())`.
  - `accept` добавляет пару карточек `source="suggested"`, статус `ACCEPTED`, сообщение содержит термин и «завтра»; повторный тап/чужой id → `stale_button`, дублей нет.
  - `accept` при уже существующем слове → статус `DUPLICATE`, новых карточек нет, текст «уже есть в колоде».
  - `another`: второй `push_expand`; старый статус `REJECTED`, новый `OFFERED` с тем же языком, сообщение заменено на новый термин; при `LlmResponseError` старый остаётся `OFFERED`, alert; при `per_day=1` — alert и LLM не вызывается (счётчик `llm.calls` не вырос).
  - `dismiss`: статус `DISMISSED`, сообщение «в другой раз».
  - Run → FAIL.
- [ ] **Step 2: Implement** callbacks/keyboards/texts/роутер/регистрацию в dispatcher. Run tests → PASS, `make check` → PASS.
- [ ] **Step 3: Commit** `feat: сообщение-кандидат и кнопки автоподсказок`.

---

### Task 5: Триггеры в повторении, документация, сквозные тесты

**Files:**
- Modify: `src/eng_remember/bot/states.py`, `src/eng_remember/bot/routers/review.py`, `tests/test_bot_suggestions.py` (или новый `tests/test_bot_suggestions_flow.py`), `README.md`, `.env.example`
- Test: `tests/test_bot_suggestions*.py`

**Interfaces:**
- Produces:
  - `REVIEW_LANGUAGE_KEY = "review_language"` в `states.py` (в `__all__`); `_complete` обновляет его `card.language` вместе с `ANSWERED_KEY`.
  - `_advance`: запоминает `language` из данных до `state.clear()`; после отправки `review_finished(answered)` при `not reached_goal and answered < services.settings.suggestions.threshold_cards` вызывает `_maybe_suggest(..., language=language)`.
  - `start_review`: в ветке пустой очереди после `nothing_due(...)` вызывает `_maybe_suggest(..., language=None)`.
  - `_maybe_suggest(bot, chat_id, user, services, *, language: str | None)`: `offer = await services.suggestion_service.offer(user, language=language)`; `None` → тихо выйти; иначе `await services.commit()` и `bot.send_message(chat_id, texts.suggestion_offer(offer.draft, topic=offer.record.topic), reply_markup=keyboards.suggestion_actions(offer.record.id, allow_another=offer.allow_another))`.
  - `.env.example`: секция `# --- Word suggestions ---` с 4 переменными; `README.md`: абзац про автоподсказки (триггеры, кнопки, нужна LLM) и атрибуция FrequencyWords CC-BY-SA 4.0.

- [ ] **Step 1: Write failing flow tests**:
  - `llm_dispatcher`, пустая очередь, `push_expand([card_payload("house", "дом", ...)])`: `/review` → сначала сообщение `nothing_due`, затем сообщение с `house` и кнопками `sg:accept...`/`sg:another...`/`sg:dismiss...`; в БД строка `WordSuggestion`.
  - Пустая очередь без карточек (`llm_dispatcher`): `no_cards_yet` + кандидат на `eng`; без LLM (`dispatcher`) — только `no_cards_yet`/`nothing_due`, без сообщения-подсказки.
  - Короткая сессия: 2 due-карточки, отвечать «Не знаю» (`ReviewCB(action="dont_know")`), `push_expand` → после `review_finished` приходит подсказка; при `threshold_cards=2` сессия на 2 карточки подсказки не даёт; при достижении `SESSION_LIMIT_KEY` (min=max=1, 5 due) подсказки нет.
  - Смешанный язык: английские и французская due-карточки, последняя отвеченная — французская → промпт подсказки содержит `Target language: French (fra)`.
  - `LlmResponseError` на триггере: `review_finished`/`nothing_due` отправлено, сообщения-подсказки и ошибки нет.
  - Run → FAIL.
- [ ] **Step 2: Implement** `states.py`, `review.py`, `_maybe_suggest`; обновить `.env.example` и `README.md`. Run flow tests → PASS.
- [ ] **Step 3: Final verification:** `make check`, `make test-integration` (если Postgres доступен), `make migrate-check`. Expected: зелёные.
- [ ] **Step 4: Commit** `feat: автоподсказки в конце повторения`.

## Self-Review

- Спека: решения 1–2 (триггеры/лимит) — Task 5 + Task 3; 3–4 (язык/профиль) — Task 3; 5 (LLM) — Task 3; 6–8 (частоты/выбор) — Task 1 + Task 3; 9–11 (хранение/исключения/добавление) — Task 2 + Task 3; 12–14 (кнопки/ошибки/логи) — Task 4 + Task 3; 15 (настройки/README) — Task 2 + Task 5.
- Review Focus: 1 — Task 5; 2 — Task 5 (и Task 3); 3 — Task 3; 4 — Task 4; 5 — Task 1 + Task 3.
