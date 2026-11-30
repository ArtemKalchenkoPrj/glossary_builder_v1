# Жизненный цикл запроса

## Обзор

Каждое сообщение из Telegram приходит как JSON на `POST /classify` и проходит
через цепочку: pre-classification фильтры → 4 параллельных пайплайна → запись
в PostgreSQL.

Все номера строк и привязки ниже даны по именам функций/классов
(`ClassifyRequest`, `classify`, `_run`, `_persist_*`, `lifespan`), а не по
строкам — `webhook.py` часто правится.

## Диаграмма

```mermaid
flowchart TD
    A["POST /classify<br/>(webhook.py)"] --> B["Deduplication<br/>(Deduper/deduplication.py)"]
    B -->|duplicate| Z1["Write dedup row (pipeline='dedup') → return"]
    B -->|unique| C["Banned username check<br/>(banned_usernames_cache.py)"]
    C -->|banned| Z2["return (silent drop)"]
    C -->|ok| D["Scam detector<br/>(scam_detector.py)"]
    D -->|scam| Z3["Write scam row → return"]
    D -->|clean| E["asyncio.gather — 4 parallel pipelines<br/>(classification only)"]

    E --> P1["Buyer pipeline<br/>(glossary_builder/)"]
    E --> P2["Provider pipeline<br/>(PSP_providers_glossary_builder/)"]
    E --> P3["Traffic pipeline<br/>(Traffic_glossary_builder/)"]
    E --> P4["Crypto Cards pipeline<br/>(Crypto_cards_glossary_builder/)"]

    P1 --> DB1["_persist_buyer → classified_messages_dirty<br/>(всегда: и лиды, и не-лиды)"]
    DB1 -->|"not is_lead OR verdict=MISTAKE, db_ok"| CASCADE

    subgraph CASCADE ["Buyer cascade (sequential, stop on first hit)"]
        direction TB
        C1["Crypto Buyer<br/>(glossary_builder_crypto_buyers/)<br/>UPDATE строки buyer в classified_messages_dirty"]
        C2["Casino<br/>(Casino_platforms_classifier/)<br/>INSERT → client_ready_leads"]
        C3["IBAN<br/>(IBAN_classifier/)<br/>INSERT → client_ready_leads"]
        C1 -->|miss| C2
        C2 -->|miss| C3
    end

    CASCADE -->|"all miss"| Z4["nothing more persisted"]

    P2 -->|"is_provider and verdict != MISTAKE"| DB2["_persist_provider → classified_messages_dirty<br/>(lead_type='psp_provider')"]
    P3 -->|"TRAFFIC_PROVIDER / TRAFFIC_LEAD"| DB1T["_persist_traffic → classified_messages_dirty"]
    P4 -->|"REAL_CARD_SEEKER / REAL_CARD_PROVIDER"| DB3["_persist_crypto_cards → client_ready_leads"]
```

## Входной формат

```json
{
    "text": "Ищу PSP для iGaming, нужен KZ и RU, объём от 500k",
    "group_id": 123456789,
    "message_id": 42,
    "username": "user_handle",
    "timestamp": "2026-10-20T12:00:00Z",
    "context": [
        {"message_id": 41, "date": "2026-10-20T11:59:00Z", "text": "предыдущее сообщение", "username": "other_user"}
    ]
}
```

Определено в `ClassifyRequest` (Pydantic) в [webhook.py](../webhook.py):

| Поле | Тип | Обязательное |
|------|-----|--------------|
| `text` | str | **да** |
| `group_id`, `message_id` | int | нет |
| `username` | str | нет |
| `timestamp` | datetime (ISO 8601) | нет |
| `context` | список `ContextMessage` | нет |

`ContextMessage` — `{message_id, date, text, username}`, все поля опциональны
(именно `date`, не `timestamp`).

Поле `context` преобразуется в `Message` и передаётся в buyer, provider и
traffic классификаторы. Crypto Cards контекст **не получает**; каскад
(Crypto Buyer / Casino / IBAN) тоже.

## Pre-classification фильтры

Все три шага выполняются внутри фоновой задачи `_run()` строго по порядку.

### 1. Дедупликация

**Файл:** [Deduper/deduplication.py](../Deduper/deduplication.py), функция `is_duplicate`

Две проверки по одной записи `dedup_log` на username:
- **Time-based** — если с момента последнего *принятого* сообщения этого
  `username` прошло меньше 3 минут (любой текст) → duplicate
- **Text-based** — если хеш текста совпадает с хешем последнего принятого
  сообщения и прошло меньше 24 часов → duplicate

Хеш: `MD5(text.strip().lower())`.

Особенности:
- `dedup_log` хранит **только последнее принятое сообщение** каждого username
  (PK = username). Повторы (duplicate) запись не обновляют, поэтому 3-минутное
  окно отсчитывается от последнего принятого сообщения, а не от последнего
  повтора. Сравнение с более ранними текстами пользователя невозможно.
- Если `username` пустой или текст пустой после `strip()` — дедупликация
  пропускается (`False`).
- Запись в `dedup_log` (INSERT / UPDATE) делается в момент проверки, **до**
  бан-листа и скам-детектора: забаненные и скам-сообщения тоже обновляют
  `dedup_log`.
- Защита от race condition: `pg_advisory_xact_lock(hashtext(username))` +
  `SELECT ... FOR UPDATE` внутри транзакции.

Таблица: `dedup_log` (username PK, text_hash, created_at).

При дупликации в `classified_messages_dirty` пишется строка (общий `_UPSERT_SQL`):
`is_lead=false`, `lead_type='none'`, `pipeline='dedup'`, `db_write_status='ok'`,
`rationale="[duplicate text='<первые 50 символов>' user=<username>]"`.
Обработка прекращается.

### 2. Бан-лист

**Файл:** [banned_usernames_cache.py](../banned_usernames_cache.py), класс `BannedUsernamesCache`

In-memory `set` username'ов, проверка `is_banned()` — O(1), без I/O.
Наполняется (в `lifespan`, по порядку):
1. Файл `ignored_usernames.txt` (одно имя на строку, `#` — комментарий)
2. Таблица PostgreSQL `banned_usernames` (мерджится поверх файла)
3. Фоновая задача `start_listener()` — `LISTEN banned_usernames_changed`:
   - INSERT → NOTIFY с username → точечное добавление в кеш
   - DELETE → NOTIFY `RELOAD` → полная перезагрузка кеша из БД (кеш заменяется целиком)
   - при старте listener ещё раз читает таблицу, keepalive `SELECT 1` каждые 30 с,
     reconnect с экспоненциальным backoff 1–60 с

При попадании: silent drop, ничего не пишется в БД. Проверка по точному
совпадению строки (регистр учитывается).

### 3. Скам-детектор

**Файл:** [scam_detector.py](../scam_detector.py), функция `check_scam`

Двухэтапный фильтр:
1. Keyword-матч (`скам`, `scam`, `fraud`, `мошен`, `обнал`, `vcc-букинг`,
   `vcc букинг`, `хайчек`, `хай чек`, `хай-чек`) — если ни одного нет →
   `False` (без LLM-вызова)
2. LLM бинарная классификация (`openai/gpt-4o-mini` через OpenRouter, ключ
   `OPENAI_API_KEY`) → `is_scam=0/1`. Промпт ловит самообъявление проекта как
   скама и терминологию платёжного фрода (обнал, хайчеки, VCC-букинг, БТ ПДФ, дропы).
   При ошибке LLM → `is_scam=0` (сообщение идёт дальше).

При `is_scam=1` пишется строка в `classified_messages_dirty`: `is_lead=false`,
`lead_type=NULL`, `verdict=''`, `rationale="[scam offer detected: <reason>]"`,
`pipeline` не заполняется (NULL). `check_scam` возвращает `True` → обработка
прекращается.

## Параллельные пайплайны

После прохождения pre-classification фильтров, перед запуском пайплайнов
`_run()` готовит данные для buyer: блок контекста группы
(`_build_group_block`, только для групп с `confidence=high`), био автора
(`_fetch_bio` — `SELECT bio FROM users`, таймаут 0.5 с, при любой ошибке — пусто)
и anti-filter (`buyer_anti_filter.anti_filter`: stop-слово есть и PSP-термина нет →
buyer-LLM не вызывается, возвращается результат `is_lead=false`; всё равно
проходит `_persist_buyer` и каскад).

Затем сообщение отправляется в 4 классификатора одновременно через
`asyncio.gather(..., return_exceptions=True)` + `asyncio.to_thread`
(классификаторы синхронные, каждый запускается в отдельном треде).

Каждый пайплайн независим: они не знают о результатах друг друга,
не конфликтуют по данным, и одно сообщение может быть классифицировано
сразу несколькими пайплайнами (например, как buyer и как provider).

**`gather` выполняет только классификацию.** Запись в БД идёт **после** него,
строго последовательно в порядке: buyer (+ каскад) → provider → traffic →
crypto cards. Следствие: каскад buyer'а выполняется до `_persist_provider`.

Ошибка в одном пайплайне не блокирует остальные: исключение логируется
(`PIPELINE ERROR`), результат этого пайплайна считается отсутствующим (`None`),
его persist пропускается. Ошибка persist/каскада тоже перехватывается отдельно
для каждого пайплайна.

Код запуска: `asyncio.gather(...)` внутри `_run()` в `classify()`.

### Merchant gate (buyer, между классификацией и persist)

Если `is_lead` и `verdict == "REAL_LEAD"`, вызывается `classify_merchant`
([merchant_classifier.py](../merchant_classifier.py)); `is_merchant = (label == "direct_merchant")`.
При ошибке вызова `is_merchant` принудительно ставится в `True`.

## Каскад Buyer-пайплайна

Условие запуска (в `_run()`, после `_persist_buyer`):

```python
(not is_lead or verdict == "MISTAKE") and buyer_result["db_write_status"] == "ok"
```

Запускаются 3 суб-классификатора **последовательно**, остановка на первом
успехе (каждый возвращает `True` только если лид подтверждён и записан):

1. **Crypto Buyer** → если `True` → stop
2. **Casino** → если `True` → stop
3. **IBAN** → если `True` → stop

Если ни один не сработал — остаётся строка buyer-пайплайна «not a lead»
(уже записанная `_persist_buyer`).

Всем трём передаётся `source_lead_id` = `db_id` строки buyer-пайплайна в
`classified_messages_dirty`. Crypto Buyer без `source_lead_id` вообще не работает
(возвращает `False`).

Что именно пишет каждый (проверено по коду):

| Классификатор | Операция | Таблица | `lead_type` | Условие |
|---------------|----------|---------|-------------|---------|
| Crypto Buyer | **UPDATE** существующей строки buyer по `id = source_lead_id` | `classified_messages_dirty` | `crypto_buyer` | extractor `is_lead` и judge `REAL_LEAD`. Выставляет `is_lead=TRUE`, `verdict='REAL_LEAD'`, `company`, `asset`, `network`, `pay_asset`, `pay_method`, `amount`, `min`, `max`, `confidence`; `pipeline` остаётся `buyer` |
| Casino | INSERT | `client_ready_leads` | `seeking_casino_platform` | keyword → LLM verify `is_lead=true` → LLM extract `verdict=REAL_LEAD`; `approved_by='huyochok'` |
| IBAN | INSERT | `client_ready_leads` | `seeking_iban` | stop-слова не сработали → keyword → LLM verify `is_buyer=true` → LLM extract `judged_as=buyer`; `approved_by='huyochok'` |

Код каскада: блок `[cascade]` в `_run()`.

## Персистенция

Каждый пайплайн имеет свою persist-функцию в `webhook.py`:

| Пайплайн | Функция | Целевая таблица | Условие записи |
|-----------|---------|-----------------|----------------|
| Buyer | `_persist_buyer()` | `classified_messages_dirty` (`pipeline='buyer'`) | Всегда, если `buyer_result` не `None` (и лиды, и не-лиды, и результат anti-filter) |
| Provider | `_persist_provider()` | `classified_messages_dirty` (`pipeline='provider'`, `lead_type='psp_provider'`) | `is_provider=True` и `verdict != "MISTAKE"` (т.е. включая `REVIEW`); иначе `db_write_status="skipped"` |
| Traffic | `_persist_traffic()` | `classified_messages_dirty` (`pipeline='traffic'`) | Только `verdict ∈ {TRAFFIC_PROVIDER, TRAFFIC_LEAD}` |
| Crypto Cards | `_persist_crypto_cards()` | `client_ready_leads` (в `classified_messages_dirty` не пишет) | Только `verdict ∈ {REAL_CARD_SEEKER, REAL_CARD_PROVIDER}` |
| Cascade | внутри каждого классификатора | см. таблицу в разделе «Каскад» | Только при положительном вердикте |

Строки в `classified_messages_dirty` пишутся через upsert по
`uq_group_message_leadtype (group_id, message_id, lead_type)`.

### Cross-user text dedup

Выполняют **provider, traffic и crypto cards**; buyer — нет (ему нужны и не-лиды
для каскада). Ключ: `lead_type` + `md5(lower(trim(text)))`.

| Функция | Когда проверяет | Что делает при совпадении |
|---------|-----------------|---------------------------|
| `_persist_provider` | Только если `len(text.strip()) > 100`; ищет `lead_type='psp_provider'` в `classified_messages_dirty` | Ставит `verdict="MISTAKE"`, `certainty=None`, `judge_reason` и `rationale = "[multiacc duplicate of id=N]"` — и **всё равно пишет** строку (upsert) с этим вердиктом |
| `_persist_traffic` | Любой непустой текст; ищет тот же `lead_type` в `classified_messages_dirty` | Ставит `verdict="MISTAKE"` и те же `judge_reason`/`rationale`, `db_write_status="skipped"`, **ничего не пишет** |
| `_persist_crypto_cards` | Любой непустой текст; ищет тот же `lead_type` в `client_ready_leads` | `db_write_status="skipped"`, `db_id` существующей записи, маркер `[multiacc duplicate]` не ставится, ничего не пишет |

Замечание: в traffic и crypto cards Python-хеш считается как
`md5(text.lower())` без `strip()`, а в SQL сравнивается с `md5(lower(trim(text)))` —
для текста с пробелами/переводами строки по краям совпадение не найдётся.
В provider хеш считается по уже обрезанному тексту.

### Особенности записи в `client_ready_leads` (crypto cards)

INSERT с колонками `username, text, msg_timestamp, lead_type, vertical, geo, notes, approved_by, source_lead_id`:
`vertical=["crypto_cards"]` (фиксировано), `geo=[]`, `approved_by='huyochok'`,
`notes = "[confidence: <high|medium|low> | warmth|overlap] \"<evidence>\" — <Stage4 notes>"`.
В `source_lead_id` кладётся **Telegram `message_id`** (или `0`), а не id строки
из `classified_messages_dirty`, как у Casino/IBAN.

### Geo pipeline

`process_geo` ([glossary_builder/signal_normalizer.py](../glossary_builder/signal_normalizer.py))
вызывается внутри persist-функций до записи:
- `_persist_buyer` — **только если `verdict == "REAL_LEAD"`** (у не-лидов и MISTAKE гео остаётся «сырым»);
- `_persist_provider` — для каждой записываемой строки (гео + методы);
- `_persist_traffic` — для каждой записываемой строки (только гео, без методов);
- `_persist_crypto_cards` — **не вызывается** (гео в v1 не извлекается).

Подробнее: [docs/05-database-schema.md](05-database-schema.md).

## Startup (lifespan)

При запуске сервера (`lifespan()` в [webhook.py](../webhook.py)) загружаются:

1. **Buyer**: glossary JSON (`data/output/glossary_primary_sense_only.json`),
   RAG-индекс ChromaDB (`BUYER_RAG_PATH`, по умолчанию `data/rag/chroma`; ключ `OPENAI_API_KEY`),
   `LLMClient`, `LeadExtractionConfig` с версией промпта `BUYER_PROMPT_VERSION`
   (**по умолчанию `bp-v4`**; для неё же берётся судья из `JUDGE_PROMPTS_BY_VERSION`).
   Опциональные флаги (все по умолчанию `true`): `BUYER_GROUP_CONTEXT_ENABLED`
   (`data/group_context/*.json`), `BUYER_BIO_CONTEXT_ENABLED`, `BUYER_ANTI_FILTER_ENABLED`
   (`data/buyer_stopwords.json` + термины глоссария), `BUYER_STAGE1_ENABLED`
   (`BUYER_STAGE1_MODEL`) и `BUYER_GATE_ENABLED` (`BUYER_GATE_MODEL`) — оба через
   Anthropic, модель по умолчанию `claude-haiku-5-5`.
   Модель extractor'а: `BUYER_EXTRACTOR_MODEL`, иначе `GLOSSARY_MODEL` / дефолт `LLMClient`.
   Судья: `JUDGE_MODEL` на **отдельном** клиенте (общий клиент extractor'а не меняется).
   Merchant gate (`MerchantGateConfig`) инициализируется всегда.
2. **Provider**: glossary из SQLite, `LLMClient` (отдельный OpenRouter key, при его отсутствии —
   fallback на основной `LLMClient`), `ProviderExtractor`; `PROVIDER_JUDGE_PROMPT=legacy|codebook`;
   этапы через Anthropic по `PROVIDER_*_ANTHROPIC_MODEL` (опционально).
3. **PostgreSQL** connection pool (asyncpg, 2–10 соединений, `POSTGRES_DSN`)
4. **Banned usernames cache** (файл + БД + LISTEN task)
5. **Проверка таблицы `users`** для био (если био включено) — только лог, на старт не влияет
6. **Traffic**: glossary из SQLite, `LLMClient` (`TRAFFIC_OPENROUTER_API_KEY`), config
7. **Crypto Cards**: glossary из SQLite, `LLMClient` (`CRYPTO_CARDS_OPENROUTER_API_KEY`), config
8. **Buyer anti-filter** (если включён)

Падение на старте (`RuntimeError`): пустой RAG-индекс («RAG index is empty — run build-rag first»),
неизвестный `BUYER_PROMPT_VERSION` или отсутствие для него судьи.

## Ответ `/classify` и другие endpoint'ы

`POST /classify` всегда возвращает `200 OK` с телом
`{"status": "accepted", "message_id": <message_id>}` (fire-and-forget).
Вся обработка происходит внутри `asyncio.create_task(_run())` —
клиент не ждёт результата классификации.

Парсер Telegram получает мгновенный ответ, а классификация выполняется в фоне.
Ошибки логируются (общий `try/except` в `_run()`), клиенту не возвращаются.

Дополнительно:
- `GET /health` — liveness; проверяет подключение к БД (`SELECT 1`) и возвращает
  размеры глоссариев (buyer, provider, traffic, crypto cards).
- `GET /debug` — текущие модели всех пайплайнов, флаги конфигурации, размеры
  глоссариев, превью промптов, список загруженных модулей. **Без авторизации.**
