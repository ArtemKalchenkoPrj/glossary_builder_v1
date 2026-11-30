# БД и персистенция

## Обзор

Проект использует три типа хранилищ:
- **PostgreSQL** — runtime БД для результатов классификации и дедупликации
- **SQLite** — offline-built глоссарии терминов для keyword-фильтров
- **ChromaDB** — RAG-индекс для few-shot примеров (только buyer pipeline)

Дамп PostgreSQL-схемы: [pg_schema.sql](pg_schema.sql).

> **Дамп снят 2026-11-30** (`pg_dump --schema-only`, PostgreSQL 15.19) и покрывает только таблицы этого проекта.
> БД общая с другими сервисами (outreach, дашборд и др.), их таблицы в дамп не входят.
> Функции триггеров (`notify_*`) в дамп не попадают — они живут только в БД.
> Миграции схемы код **не выполняет**: `webhook.py` при старте не делает ни `CREATE TABLE`, ни `ALTER TABLE`. В докстринге
> [webhook.py:28-35](../webhook.py#L28-L35) лежит список `ALTER TABLE ... ADD COLUMN IF NOT EXISTS`, который нужно прогнать вручную один раз
> (`company`, `traffic_source`, `pricing_model`, `is_merchant`, `certainty`, `gate_uncertainty_reason` в `classified_messages_dirty` и
> `is_merchant` в `client_ready_leads`). Колонки `asset`…`max` описаны аналогично в докстринге `Crypto_buyers_classifier/crypto_buyer_classifier.py:62-70`.
> Если в БД этих колонок нет, `INSERT`/`UPDATE` из webhook упадёт, а не создаст их.
> Порядок колонок в `CREATE TABLE` ниже логический (по группам), а не порядок из дампа; состав колонок, типы, `NOT NULL` и `DEFAULT` сверены с дампом.
> `traffic_type` в БД не пишется (используется только внутри пайплайна для решения лид / не лид).
> `TABLE_PREFIX` — см. раздел «TABLE_PREFIX» ниже.

---

## PostgreSQL

### `classified_messages_dirty`

Основная таблица результатов классификации. Пишут: Buyer, Provider, Traffic (INSERT … ON CONFLICT DO UPDATE),
дедупликатор и скам-детектор (строки-«отказы»), а также Crypto Buyer — он делает `UPDATE` уже записанной строки buyer'а
(см. «Какой пайплайн куда пишет»).

```sql
CREATE TABLE classified_messages_dirty (
    id                        BIGINT NOT NULL DEFAULT nextval('classified_messages_dirty_id_seq'),
    group_id                  BIGINT,
    message_id                BIGINT,
    "timestamp"               TIMESTAMPTZ,
    username                  TEXT,
    text                      TEXT,

    -- Classification result
    is_lead                   BOOLEAN,
    confidence                DOUBLE PRECISION,
    lead_type                 TEXT,           -- buyer: 'seeking_psp'|'seeking_method'|'seeking_acquiring'|'seeking_other'|'none'; provider: 'psp_provider';
                                              --   traffic: 'traffic_provider'|'seeking_traffic'; crypto buyer (UPDATE строки buyer'а): 'crypto_buyer';
                                              --   дубликат (dedup): 'none'; скам: NULL
    intent                    TEXT,           -- 'buying', 'comparing', 'researching', 'complaining', 'other'
    interest_level            TEXT,           -- 'high', 'medium', 'low'

    -- Extracted fields (buyer/provider/traffic)
    vertical                  JSONB,
    geo                       JSONB,
    payment_methods_mentioned JSONB,
    company                   TEXT,
    "position"                TEXT,

    -- Traffic-specific
    traffic_source            JSONB,
    pricing_model             JSONB,

    -- Crypto buyer-specific
    asset                     JSONB,
    network                   JSONB,
    pay_asset                 JSONB,
    pay_method                JSONB,
    amount                    DOUBLE PRECISION,
    min                       DOUBLE PRECISION,
    max                       DOUBLE PRECISION,

    -- Evidence
    evidence_quote            TEXT,
    rationale                 TEXT,
    glossary_terms_seen       JSONB,

    -- Judge stage
    verdict                   TEXT,           -- buyer: 'REAL_LEAD'|'MISTAKE'|'REVIEW'|NULL (anti-filter); provider: 'REAL_PROVIDER' (или 'MISTAKE' у cross-user дубликата);
                                              --   traffic: 'TRAFFIC_PROVIDER'|'TRAFFIC_LEAD'; dedup: NULL; скам: '' (пустая строка)
    judge_reason              TEXT,

    -- Pipeline metadata
    pipeline                  TEXT,           -- 'buyer', 'provider', 'traffic', 'dedup'; у скам-строк NULL (scam_detector не заполняет)
    elapsed_ms                DOUBLE PRECISION,
    db_write_status           TEXT NOT NULL DEFAULT 'ok',   -- во всех INSERT кода пишется 'ok'; 'failed'/'skipped' бывают только в result-dict/логах
    db_write_error            TEXT,
    classified_at             TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    -- Certainty / merchant (колонки добавляются ручной миграцией из докстринга webhook.py, см. примечание вверху)
    is_merchant               BOOLEAN,        -- buyer / seeking_traffic: direct_merchant → true; NULL если gate выключен
    certainty                 TEXT,           -- 'CERTAIN' | 'UNCERTAIN' (gate / codebook judge); NULL если gate выключен
    gate_uncertainty_reason   TEXT,           -- напр. 'judge_uncertain', 'gate_api_error'

    -- Manual review (используется внешним проектом доставки)
    manual_approval           TEXT,           -- 'pending', 'True', NULL

    -- Traffic delivery tracking (используется внешним проектом)
    traffic_notified_at       TIMESTAMPTZ,    -- COMMENT из БД: когда строка доставлена в traffic feed; NULL = ещё в очереди (именно её переигрывает boot catch-up)
    traffic_sent_at           TIMESTAMPTZ,    -- COMMENT из БД: когда реально доставлена (migration 031); NULL при заданном traffic_notified_at =
                                              --   обработана без отправки (дубликат подавлен или пропущена политикой backfill)

    PRIMARY KEY (id),
    CONSTRAINT uq_group_message_leadtype UNIQUE (group_id, message_id, lead_type)
);
```

`UNIQUE (group_id, message_id, lead_type)` — это то, по чему идёт `ON CONFLICT ON CONSTRAINT uq_group_message_leadtype DO UPDATE` у buyer / provider / traffic
и у скам-детектора. Для скам-строк `lead_type` = NULL, а NULL в UNIQUE не конфликтуют, поэтому повторный скам по тому же сообщению создаёт новую строку.
Для строки дубликата (`lead_type='none'`) конфликт возможен.

**Индексы (все из дампа):**
```sql
-- Traffic delivery workflow
CREATE INDEX ix_cmd_traffic_pending          ON classified_messages_dirty (verdict, id) WHERE traffic_notified_at IS NULL;
CREATE INDEX ix_cmd_traffic_approved_unsent  ON classified_messages_dirty (verdict, id) WHERE manual_approval = 'True' AND traffic_sent_at IS NULL;
CREATE INDEX ix_cmd_traffic_in_review        ON classified_messages_dirty (verdict) WHERE manual_approval = 'pending';
CREATE INDEX ix_cmd_traffic_sent             ON classified_messages_dirty (verdict, traffic_sent_at) WHERE traffic_sent_at IS NOT NULL;
-- Недельная выборка (news)
CREATE INDEX ix_news_weekly_lookup           ON classified_messages_dirty (lead_type, manual_approval, "timestamp");
```

**Триггеры (NOTIFY → внешний проект доставки).** `*_on_insert` срабатывает `AFTER INSERT` при выполнении условия `WHEN`;
`*_on_update` — `AFTER UPDATE` при том же условии **и** `old.verdict IS DISTINCT FROM new.verdict`:
- `real_lead_on_insert/update` → `notify_real_lead()` — `verdict='REAL_LEAD'` и `lead_type IS DISTINCT FROM` каждого из значений
  `psp_provider`, `seeking_casino_platform`, `seeking_iban`, `crypto_buyer`, `card_seeker`, `card_provider`
- `psp_provider_lead_on_insert/update` → `notify_psp_provider_lead()` — `verdict='REAL_PROVIDER'` и `lead_type='psp_provider'`
- `crypto_lead_on_insert/update` → `notify_crypto_lead()` — `verdict='REAL_LEAD'` и `lead_type='crypto_buyer'`
- `traffic_lead_on_insert/update` → `notify_traffic_lead()` — `verdict='TRAFFIC_LEAD'` и `lead_type='seeking_traffic'`
- `traffic_provider_on_insert/update` → `notify_traffic_provider_lead()` — `verdict='TRAFFIC_PROVIDER'` и `lead_type='traffic_provider'`

Следствие: crypto buyer доставляется через `UPDATE` (смена `verdict` на `REAL_LEAD` и `lead_type` на `crypto_buyer` у строки buyer'а срабатывает `crypto_lead_on_update`).

---

### `client_ready_leads`

Финальная таблица «готовых лидов» — подхватывается внешним проектом для
доставки клиенту. Runtime пишет сюда Crypto Cards, Casino и IBAN (только `INSERT`, без `ON CONFLICT`).
Crypto Buyer сюда **не** пишет (он обновляет строку в `classified_messages_dirty`).

```sql
CREATE TABLE client_ready_leads (
    id                        BIGINT NOT NULL DEFAULT nextval('client_ready_leads_id_seq'),
    source_lead_id            BIGINT NOT NULL,     -- Casino/IBAN: classified_messages_dirty.id строки buyer'а (FK-like, без FOREIGN KEY);
                                                   --   Crypto Cards: НЕ id, а Telegram message_id (или 0 если его нет) — webhook.py:1204
    username                  TEXT,
    text                      TEXT,
    msg_timestamp             TIMESTAMPTZ,
    lead_type                 TEXT,                 -- runtime пишет: 'card_seeker', 'card_provider' (Crypto Cards), 'seeking_casino_platform', 'seeking_iban';
                                                    --   'psp_provider' в триггерах есть, но пишет его только legacy PSP_providers_classifier (webhook его не вызывает)
    vertical                  JSONB,
    geo                       JSONB,
    payment_methods_mentioned JSONB,
    company                   TEXT,
    "position"                TEXT,
    notes                     TEXT,                 -- "[confidence: high | warmth] \"quote\" — Stage4 notes"
    approved_by               TEXT,                 -- константа 'huyochok' во всех runtime-записях (Crypto Cards, Casino, IBAN)
    current_provider          TEXT,                 -- IBAN: текущий провайдер клиента
    platform                  JSONB,                -- Casino: запрашиваемая платформа
    traffic_source            JSONB,
    pricing_model             JSONB,
    created_at                TIMESTAMPTZ DEFAULT NOW(),

    -- Delivery tracking (используется внешним проектом)
    psp_notified_at           TIMESTAMPTZ,
    psp_approval_sent_at      TIMESTAMPTZ,
    psp_approved              BOOLEAN,
    psp_approved_by           TEXT,
    psp_decided_at            TIMESTAMPTZ,
    casino_notified_at        TIMESTAMPTZ,
    iban_notified_at          TIMESTAMPTZ,
    card_notified_at          TIMESTAMPTZ,
    is_merchant               BOOLEAN,        -- в дампе есть; runtime-код в client_ready_leads её не пишет (все INSERT без неё)
    certainty                 TEXT,           -- в дампе есть; runtime-код не пишет
    gate_uncertainty_reason   TEXT,           -- в дампе есть; runtime-код не пишет

    PRIMARY KEY (id),
    CONSTRAINT client_ready_leads_source_lead_id_key UNIQUE (source_lead_id)
);
```

`UNIQUE (source_lead_id)` + `INSERT` без `ON CONFLICT` означает, что повторная вставка с тем же `source_lead_id` упадёт с ошибкой
(она ловится и логируется). Для Crypto Cards `source_lead_id` — это Telegram `message_id`, для Casino/IBAN — `id` из `classified_messages_dirty`;
значения из двух разных пространств могут теоретически совпасть.

**Триггеры (NOTIFY → внешний проект доставки).** `*_on_insert` — `AFTER INSERT` при условии `WHEN`; `*_on_update` — `AFTER UPDATE` при том же условии
и `old.lead_type IS DISTINCT FROM new.lead_type`:
- `psp_lead_on_insert/update` → `notify_psp_lead()` — lead_type='psp_provider'
- `casino_lead_on_insert/update` → `notify_casino_lead()` — lead_type='seeking_casino_platform'
- `iban_lead_on_insert/update` → `notify_iban_lead()` — lead_type='seeking_iban'
- `card_lead_on_insert/update` → `notify_card_lead()` — lead_type IN ('card_seeker', 'card_provider')

---

### `dedup_log`

Дедупликация сообщений (pre-classification). Одна запись на username: если строки нет — `INSERT`, иначе после проверки окон — `UPDATE`
(`text_hash`, `created_at`). `text_hash` = `md5(text.strip().lower())`. Окна: 3 минуты (любое сообщение) и 24 часа (тот же хеш).
Всё под `pg_advisory_xact_lock(hashtext(username))` и `SELECT … FOR UPDATE` ([Deduper/deduplication.py](../Deduper/deduplication.py)).
Сообщения без `username` дедупликацией не проверяются. Само дубликатное сообщение пишется в `classified_messages_dirty`
(`pipeline='dedup'`, `lead_type='none'`, `is_lead=false`, `verdict=NULL`, `rationale="[duplicate text='…' user=…]"`).

```sql
CREATE TABLE dedup_log (
    username    TEXT NOT NULL PRIMARY KEY,
    text_hash   TEXT NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
```

---

### `messages`

Все сообщения из Telegram-групп, записываемые парсером. Таблица принадлежит парсеру и лежит в той же PostgreSQL.
**Код этого репозитория её не читает и не пишет** (поиск по `FROM messages` / `JOIN messages` пуст); описание дано по дампу.

```sql
CREATE TABLE messages (
    id              SERIAL PRIMARY KEY,
    message_id      BIGINT,
    export_date     TIMESTAMP,
    reply_to_msg_id BIGINT,                -- ID сообщения, на которое отвечает (reply)
    top_msg_id      BIGINT,                -- ID верхнего сообщения в треде
    text            TEXT,
    date            TIMESTAMP,
    media_path      TEXT,
    media_type      TEXT,
    group_id        BIGINT,
    user_id         BIGINT,
    topic_id        BIGINT,
    is_post         BOOLEAN,
    CONSTRAINT unique_msg_in_group UNIQUE (group_id, message_id)
);
-- Индексы (из дампа): BRIN ix_messages_date_brin (date), BRIN ix_messages_export_date_brin (export_date),
-- btree ix_messages_group_date (group_id, date), ix_messages_group_topic_id (group_id, topic_id),
-- ix_messages_group_user_id (group_id, user_id), ix_messages_topic_id (topic_id), ix_messages_user_id (user_id)
```

---

### `users`

Telegram-пользователи с био. Таблица парсера, доступна из той же PostgreSQL. Из этого репозитория только читается, и только поле `bio`:
buyer-пайплайн делает `SELECT bio FROM users WHERE username = $1` ([webhook.py:300](../webhook.py#L300), при `BUYER_BIO_CONTEXT_ENABLED=true`),
а на старте считает статистику (`COUNT(*)`, `COUNT` с непустым `bio`). `username` в таблице не уникален (уникален только `user_id`), а имя таблицы
не получает `TABLE_PREFIX`.

```sql
CREATE TABLE users (
    id              SERIAL PRIMARY KEY,
    user_id         BIGINT,
    username        TEXT,
    first_name      TEXT,
    last_name       TEXT,
    phone           TEXT,
    message_count   INTEGER,
    bio             TEXT,                   -- Telegram bio пользователя
    bio_fetched_at  TIMESTAMPTZ,
    CONSTRAINT users_user_id_key UNIQUE (user_id)
);
-- Индексы (из дампа): ix_users_message_count (message_count); ix_users_bio_pending (message_count DESC) WHERE bio_fetched_at IS NULL
```

---

### `banned_usernames`

Забаненные юзернеймы. В дампе на таблице два триггера: `banned_usernames_notify` (`AFTER INSERT OR DELETE`,
`notify_banned_usernames_changed()`) и `trg_banned_username_added` (`AFTER INSERT`, `notify_banned_username_added()`).
Тела функций в дамп не входят. Кеш слушает канал `banned_usernames_changed` ([banned_usernames_cache.py:40](../banned_usernames_cache.py#L40)):
по NOTIFY он перечитывает всю таблицу (`SELECT username FROM banned_usernames`). Имя таблицы `TABLE_PREFIX` не получает.

```sql
CREATE TABLE banned_usernames (
    username    TEXT NOT NULL PRIMARY KEY,
    added_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
```

---

### Geo-таблицы

Используются [signal_normalizer.py](../glossary_builder/signal_normalizer.py) для
нормализации и расширения гео-кодов. Имена таблиц там **без** `TABLE_PREFIX`. Состав колонок, PK и `DEFAULT` совпадают с дампом.

```sql
-- Raw value (в нижнем регистре, после strip) → canonical ISO code. Пополняется LLM-резолвером автоматически
-- (INSERT … ON CONFLICT DO NOTHING).
CREATE TABLE geo_normalization_map (
    raw_value   TEXT NOT NULL PRIMARY KEY,    -- e.g. 'казахстан', 'kazakhstan', 'kz'
    normalized  TEXT NOT NULL,                -- e.g. 'KZ'
    created_at  TIMESTAMP DEFAULT NOW(),
    updated_at  TIMESTAMP DEFAULT NOW()
);

-- Region → child codes. Статический справочник.
CREATE TABLE geo_expansion_map (
    parent      TEXT NOT NULL,                -- e.g. 'EU', 'CIS', 'LATAM'
    child       TEXT NOT NULL,                -- e.g. 'DE', 'FR', 'IT'
    created_at  TIMESTAMP DEFAULT NOW(),
    PRIMARY KEY (parent, child)
);

-- Лог неразрешённых гео-значений (для ручного review).
CREATE TABLE geo_unknown_values (
    raw_value   TEXT NOT NULL,
    message_id  INTEGER NOT NULL,
    created_at  TIMESTAMP DEFAULT NOW(),
    PRIMARY KEY (raw_value, message_id)
);
```

---

### Payment-таблицы

`payment_options` используется signal_normalizer (Stage 5 и 6) для инференса гео из платёжных методов и нормализации методов.
`payment_unknown_values` пишется Stage 6. `payment_geo_map` **runtime не читается**: из неё читает только
[glossary_builder_crypto_buyers/geo_pipeline.py](../glossary_builder_crypto_buyers/geo_pipeline.py), который из webhook не вызывается
(webhook импортирует `process_geo` из `glossary_builder.signal_normalizer`). Состав колонок и ограничения совпадают с дампом.

```sql
-- Справочник платёжных методов с иерархией и локальной привязкой к гео.
CREATE TABLE payment_options (
    token                TEXT NOT NULL PRIMARY KEY,    -- e.g. 'visa', 'monobank', 'pix'
    display_name         TEXT NOT NULL,
    category             TEXT,                         -- e.g. 'card', 'bank_transfer', 'crypto'
    aliases              TEXT[] NOT NULL DEFAULT '{}',  -- альтернативные написания
    sort_order           INTEGER DEFAULT 0,
    parent_token         TEXT REFERENCES payment_options(token) ON DELETE SET NULL,
    is_local_method      BOOLEAN NOT NULL DEFAULT FALSE,
    local_method_country TEXT[] NOT NULL DEFAULT '{}',  -- e.g. '{UA}' для monobank
    CONSTRAINT payment_options_parent_not_self CHECK (parent_token IS NULL OR parent_token <> token)
);
CREATE INDEX ix_payment_options_local  ON payment_options (is_local_method);
CREATE INDEX ix_payment_options_parent ON payment_options (parent_token);

-- Маппинг payment method → geo code. В runtime не используется (см. выше); читается только модулем glossary_builder_crypto_buyers/geo_pipeline.py.
CREATE TABLE payment_geo_map (
    payment_method TEXT NOT NULL,
    geo_code       TEXT NOT NULL,
    created_at     TIMESTAMP DEFAULT NOW(),
    PRIMARY KEY (payment_method, geo_code)
);

-- Лог неизвестных платёжных методов (для ручного review).
CREATE TABLE payment_unknown_values (
    raw_value   TEXT,
    message_id  BIGINT,
    created_at  TIMESTAMPTZ DEFAULT NOW(),
    CONSTRAINT uq_payment_unknown UNIQUE (raw_value, message_id)
);
```

---

## Какой пайплайн куда пишет

Сверено с SQL в коде ([webhook.py](../webhook.py), [scam_detector.py](../scam_detector.py), [Deduper/deduplication.py](../Deduper/deduplication.py),
каскадные классификаторы).

| Источник | Операция и таблица | `pipeline` | `lead_type` | `verdict` | Условие записи |
|----------|--------------------|------------|-------------|-----------|----------------|
| Banned username | — | — | — | — | Ничего не пишется (silent drop) |
| Dedup | `INSERT … ON CONFLICT DO UPDATE` → `classified_messages_dirty` (тем же `_UPSERT_SQL`, что у buyer) | `dedup` | `none` | NULL | `is_duplicate()` вернул True; `is_lead=false`, `rationale="[duplicate text='…' user=…]"` |
| Скам-детектор | `INSERT … ON CONFLICT DO UPDATE` → `classified_messages_dirty` (набор колонок меньше: без `company`/`position`/`pipeline`/`is_merchant`/`certainty`/…) | NULL (не заполняется) | NULL | `''` | Только если сработало keyword-совпадение **и** LLM вернул `is_scam=1`; `is_lead=false`, `confidence=1.0`, `rationale="[scam offer detected: …]"`. При конфликте обновляет только `is_lead`, `rationale`, `db_write_status`, `classified_at` |
| Buyer | `INSERT … ON CONFLICT DO UPDATE` → `classified_messages_dirty` | `buyer` | `result.lead_type` или `none` | `REAL_LEAD` / `MISTAKE` / `REVIEW` / NULL (blocked by anti-filter) | Всегда (лиды и не-лиды), если пайплайн не упал с исключением. Anti-filter пишет строку `lead_type='none'`, `verdict=NULL`. `is_merchant` ставится только для `REAL_LEAD` |
| Provider | `INSERT … ON CONFLICT DO UPDATE` → `classified_messages_dirty` (тем же `_UPSERT_SQL`, что у buyer) | `provider` | `psp_provider` | `REAL_PROVIDER` (при cross-user дубликате `MISTAKE`, строка всё равно пишется) | На входе пропускается всё, где не `is_provider=True` или `verdict == MISTAKE`. `is_lead=true`; `intent`/`interest_level` = NULL |
| Traffic | `INSERT … ON CONFLICT DO UPDATE` → `classified_messages_dirty` (`_TRAFFIC_UPSERT_SQL`) | `traffic` | `traffic_provider` / `seeking_traffic` | `TRAFFIC_PROVIDER` / `TRAFFIC_LEAD` | Только `verdict ∈ {TRAFFIC_PROVIDER, TRAFFIC_LEAD}`. `confidence` = 0.9 / 0.6 / 0.3 из high / medium / low; `judge_reason` = `judge_reason | gate_reason`; пишет `traffic_source`, `pricing_model`, `is_merchant`, `certainty`, `gate_uncertainty_reason`; без `intent`/`interest_level`/`company`/`position`/`payment_methods_mentioned` |
| Crypto Cards | `INSERT` (без `ON CONFLICT`) → `client_ready_leads` | — (колонки нет) | `card_seeker` / `card_provider` | — (колонки нет) | Только `verdict ∈ {REAL_CARD_SEEKER, REAL_CARD_PROVIDER}`; `vertical=["crypto_cards"]`, `geo=[]`, `approved_by='huyochok'`, `source_lead_id` = Telegram `message_id` (или 0) |
| Crypto Buyer (каскад) | `UPDATE … WHERE id = source_lead_id` → `classified_messages_dirty` | остаётся `buyer` | меняется на `crypto_buyer` | меняется на `REAL_LEAD` | Только если buyer не лид (или `MISTAKE`) и запись buyer'а прошла (`db_ok`); затем extractor → judge = `REAL_LEAD`. Обновляет `is_lead=TRUE`, `judge_reason`, `rationale`, `company`, `asset`, `network`, `pay_asset`, `pay_method`, `amount`, `min`, `max`, `confidence`. **Не** трогает `geo`, `classified_at`; geo-пайплайн не запускается |
| Casino (каскад) | `INSERT` (без `ON CONFLICT`) → `client_ready_leads` | — | `seeking_casino_platform` | — | После Crypto Buyer miss, keyword-фильтра и положительной LLM-верификации; `platform`, `vertical`, `geo`, `notes`, `approved_by='huyochok'`, `source_lead_id` = `id` строки buyer'а |
| IBAN (каскад) | `INSERT` (без `ON CONFLICT`) → `client_ready_leads` | — | `seeking_iban` | — | После Casino miss; положительная LLM-верификация (`is_buyer`) и извлечение; в `payment_methods_mentioned` кладутся **валюты**; также `company`, `position`, `notes`, `current_provider`, `approved_by='huyochok'`, `source_lead_id` = `id` строки buyer'а |

Колонка `db_write_status` в БД всегда `ok` (при ошибке записи строки просто нет). Значения `failed` и `skipped` существуют только в
`result`-словаре и логах.

Cascade-классификаторы (Casino/IBAN/Crypto Buyer) принимают `conn_pool` и пишут/обновляют сами, без `process_geo`.

## Cross-user text deduplication

Дедуп по тексту между разными пользователями выполняют **три** persist-функции: provider, traffic, crypto cards. Сравнение — SQL
`md5(lower(trim(text))) = $хеш`, где хеш считается в Python как `md5(text.lower().encode())` (без `strip()` в Python — совпадает только если текст уже
без крайних пробелов). Запрос ищет **любую** существующую строку с тем же `lead_type` (без фильтра по пользователю, `verdict` и без исключения
собственной строки), `LIMIT 1`.

| Функция | Таблица для поиска | Порог | Что происходит при совпадении |
|---------|--------------------|-------|-------------------------------|
| `_persist_provider` ([webhook.py:865](../webhook.py#L865)) | `classified_messages_dirty`, `lead_type='psp_provider'` | только если `len(text.strip()) > 100` | `verdict` → `MISTAKE`, `certainty`/`gate_uncertainty_reason` → NULL, `judge_reason` и `rationale` = `[multiacc duplicate of id=N]`; **выполнение продолжается и строка всё равно upsert'ится** (с `verdict='MISTAKE'`) |
| `_persist_traffic` ([webhook.py:1037](../webhook.py#L1037)) | `classified_messages_dirty`, `lead_type` из результата | любой непустой текст | В `result` ставятся `verdict=MISTAKE`, маркер `[multiacc duplicate of id=N]`, `db_write_status='skipped'`; **в БД ничего не пишется** (маркер в БД не попадает) |
| `_persist_crypto_cards` ([webhook.py:1169](../webhook.py#L1169)) | `client_ready_leads`, `lead_type` из результата | любой непустой текст | `db_write_status='skipped'`, `db_id` = id найденной строки; маркера нет, **в БД ничего не пишется** |

Buyer cross-user dedup **не выполняет** — он пишет все результаты, включая не-лиды (они нужны для каскада). Каскадные классификаторы
(Crypto Buyer, Casino, IBAN) тоже не дедуплицируют по тексту.

## TABLE_PREFIX

`TABLE_PREFIX` (env, по умолчанию пусто) добавляется к именам таблиц `classified_messages_dirty`, `client_ready_leads`, `dedup_log` и к имени ограничения
`uq_group_message_leadtype` в `ON CONFLICT ON CONSTRAINT` (то есть в префиксной схеме ограничение должно называться `<prefix>uq_group_message_leadtype`).
Читают его: [webhook.py:104](../webhook.py#L104), `scam_detector.py`, `Deduper/deduplication.py`, `Casino_platforms_classifier/casino_classifier.py`,
`IBAN_classifier/iban_lead_classifier.py`, `glossary_builder_crypto_buyers/crypto_buyer_classifier.py`, а также legacy-модули.
**Не** префиксуются: `banned_usernames`, `users`, `messages`, `geo_*`, `payment_*`. `webhook.py` логирует префикс на старте и в `/debug`.

## NOTIFY: связь с внешним проектом доставки

Все trigger-функции (`notify_real_lead()`, `notify_psp_provider_lead()` и т.д.)
отсутствуют в этом репозитории — они живут в PostgreSQL и вызываются
триггерами при INSERT/UPDATE. Внешний проект доставки слушает эти NOTIFY-каналы
и отправляет лиды клиентам.

---

## Geo pipeline

**Файл:** [glossary_builder/signal_normalizer.py](../glossary_builder/signal_normalizer.py)

Точка входа `process_geo(message_id, raw_geo_list, payment_methods, conn) -> (geo, known_payment_methods)`. Вызывается из трёх persist-функций
webhook.py, после classification и перед записью в БД:

| Pipeline | Когда вызывается | Что подставляется |
|----------|------------------|-------------------|
| Buyer | только при `verdict == "REAL_LEAD"` ([webhook.py:778](../webhook.py#L778)) | `result["geo"]` и `result["payment_methods_mentioned"]` |
| Provider | после cross-user проверки, перед upsert | `geo_processed or geo_list` → `geo`; `known_methods` → `payment_methods_mentioned` (вход — поле `methods`) |
| Traffic | после cross-user проверки, перед upsert | `geo_processed or geo_list` → `geo`; `payment_methods=[]` |

Не вызывается для Crypto Cards, Crypto Buyer, Casino и IBAN. Если и список гео, и список методов пусты, функция сразу возвращает `([], [])`.
Карты (`geo_normalization_map`, `geo_expansion_map`, `payment_options`) загружаются из БД на **каждый** вызов, без кеша.

```
raw_geo_list (от LLM extractor)
  → Stage 1: load_maps / load_local_method_geo_map (geo_normalization_map, geo_expansion_map, payment_options)
  → Stage 2: _pre_normalize (strip + lowercase)
  → Stage 3: normalize_geo (raw → canonical via geo_normalization_map)
  → Stage 3.5: _llm_resolve_geo (для неизвестных; при успехе INSERT в geo_normalization_map; иначе → geo_unknown_values)
  → Stage 4: expand_geo (region → child codes via geo_expansion_map)
  → Stage 5: apply_payment_geo (payment_options.aliases → local_method_country; коды Stage 5 повторно не расширяются)
  → Stage 6: log_unknown_payment_methods (по payment_options.aliases; известные → канонический token, неизвестные → payment_unknown_values и отбрасываются)
```

LLM Stage 3.5: модуль-уровневый `LLMClient(LLMConfig(model="gpt-4.1-nano", max_tokens=50, temperature=0.0))`, ответ — один код из текущих значений
`geo_normalization_map.normalized` или `garbage`; вызов синхронный. Нумерация стадий здесь — внутренняя для geo-пайплайна и не совпадает
с «Stage 5» из общего паттерна классификации (там это запись в БД). Файл `signal_normalizer.py` в докстринге называет `process_geo` «Stage 7».

---

## SQLite: глоссарии

### `intent_glossary` (есть в каждой glossary DB)

Базовая таблица терминов. Создаётся `CREATE TABLE IF NOT EXISTS` в `run_stage1b.py`, `run_stage1b_crypto_buyers.py`, `run_provider_glossary.py`
и `run_traffic_glossary.py` (схема во всех четырёх одинакова; запись — `INSERT … ON CONFLICT(term) DO UPDATE`). Пути БД, которые читает runtime
(webhook.py): buyer — `data/output/glossary.db` (`pre_filter_db_path`), provider — `PSP_providers_glossary_builder/data/provider_glossary.db`,
crypto cards — `Crypto_cards_classifier/data/crypto_cards_glossary.db` (этой папки в репозитории нет, `*.db` в `.gitignore`).
Отдельно, не из SQLite: buyer extractor берёт определения терминов из `data/output/glossary_primary_sense_only.json`.

```sql
CREATE TABLE intent_glossary (
    term                TEXT PRIMARY KEY,
    kind                TEXT NOT NULL,       -- 'russian_phrase', 'ukrainian_phrase', 'mixed_phrase', 'phrase'
    language            TEXT,                -- 'ru', 'uk', 'mixed', ''
    frequency           INTEGER NOT NULL,
    surface_forms       TEXT,                -- JSON array
    example_message_ids TEXT,                -- JSON array
    examples            TEXT,                -- JSON array of {message_id, date, username, text}
    source_stage        TEXT NOT NULL,        -- 'stage1b_phrases' во всех четырёх скриптах
    created_at          TEXT NOT NULL
);
CREATE INDEX idx_intent_frequency ON intent_glossary(frequency);
```

`kind` / `language` в `run_stage1b.py` задаются мапингом `russian_phrase→ru`, `ukrainian_phrase→uk`, `mixed_phrase→mixed`, `phrase→''`.

### `provider_glossary_enriched`

Enriched-версия provider-терминов. Создаётся `run_provider_inference.py` (`source_stage='stage3_inference'`). Классификатор
(`load_provider_glossary`) читает её с `relevant=1`, а при отсутствии — `intent_glossary`; но keyword-фильтр
`intent_filter_psp_providers.py` читает только `intent_glossary`.

```sql
CREATE TABLE provider_glossary_enriched (
    term         TEXT PRIMARY KEY,
    relevant     INTEGER NOT NULL,   -- 0 или 1
    senses       TEXT,               -- JSON array of {definition, context_clues, example_message_ids}
    confidence   REAL,               -- 0.0 .. 1.0
    reasoning    TEXT,               -- LLM reasoning
    surface_forms TEXT,              -- JSON array (из intent_glossary)
    frequency    INTEGER,
    kind         TEXT,
    source_stage TEXT NOT NULL,
    created_at   TEXT NOT NULL
);
CREATE INDEX idx_enriched_relevant   ON provider_glossary_enriched(relevant);
CREATE INDEX idx_enriched_confidence ON provider_glossary_enriched(confidence);
```

### `traffic_glossary_enriched`

Enriched-версия traffic-терминов. Создаётся `run_traffic_inference.py`.

```sql
CREATE TABLE traffic_glossary_enriched (
    term            TEXT PRIMARY KEY,
    surface_forms   TEXT,       -- JSON array
    frequency       INTEGER,
    relevant        INTEGER,    -- 0 или 1 (LLM decision)
    senses          TEXT,       -- JSON array of {definition, context_clues}
    confidence      REAL,       -- 0.0 .. 1.0
    reasoning       TEXT,
    enriched_at     TEXT NOT NULL
);
CREATE INDEX idx_enriched_relevant ON traffic_glossary_enriched(relevant);
```

### `crypto_cards_glossary_enriched`

Enriched-версия crypto cards терминов. Скрипта создания в репозитории нет (`run_crypto_cards_inference.py` и любых упоминаний
`CREATE TABLE … crypto_cards_glossary_enriched` не найдено; есть только `crypto_cards_domain_data.py`). Код (`crypto_cards_classifier.py`,
`intent_filter_crypto_cards.py`) читает таблицу с `relevant = 1`, фильтр дополнительно по `confidence`, и падает на `intent_glossary`, если её нет.
Фактическая схема в репозитории не зафиксирована; утверждение «аналогична `traffic_glossary_enriched`» подтвердить нельзя.

### `terms` + `senses` (полный glossary store, только buyer offline pipeline)

Создаётся [glossary_builder/storage.py](../glossary_builder/storage.py) при полном
запуске `python run.py build`.

```sql
CREATE TABLE terms (
    term            TEXT PRIMARY KEY,
    relevant        INTEGER NOT NULL,    -- 0 или 1
    confidence      REAL NOT NULL,       -- 0.0 .. 1.0
    source_stage    TEXT NOT NULL,
    reasoning       TEXT,
    critique        TEXT,                -- adversarial validation результат
    critique_severity TEXT,
    surface_forms   TEXT,                -- JSON array
    frequency       INTEGER,
    updated_at      TEXT NOT NULL
);
CREATE INDEX idx_terms_relevant   ON terms(relevant);
CREATE INDEX idx_terms_confidence ON terms(confidence);

CREATE TABLE senses (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    term            TEXT NOT NULL REFERENCES terms(term) ON DELETE CASCADE,
    definition      TEXT NOT NULL,
    context_clues   TEXT,                -- JSON array
    example_message_ids TEXT             -- JSON array
);
CREATE INDEX idx_senses_term ON senses(term);
```

---

## ChromaDB: RAG-индекс

Код индекса — [glossary_builder/rag.py](../glossary_builder/rag.py) (`RagIndex`, `chromadb.PersistentClient`, косинусное расстояние `hnsw:space=cosine`,
метаданные `{"is_lead": 0|1}`). Embeddings: `perplexity/pplx-embed-v1-0.6b` через OpenAI SDK с `base_url=https://openrouter.ai/api/v1`.

**Buyer-индекс (используется в runtime):**
- Путь: env `BUYER_RAG_PATH`, по умолчанию `data/rag/chroma` (в `.gitignore`; рядом лежит `data/rag/chroma_backup_v1`); коллекция `lead_examples`.
- Строит команда `build-rag` в [glossary_builder/cli.py:949](../glossary_builder/cli.py#L949) (`python run.py build-rag -i <csv>`; CSV с колонками `text`, `label`; дедуп по нормализованному тексту).
- Читает buyer-пайплайн: при классификации берёт k=2 LEAD + k=2 NOT_LEAD ближайших примеров. API-ключ — `OPENAI_API_KEY`
  (webhook.py:422, cli.py:1014), а `base_url` по умолчанию OpenRouter.
- Если при старте индекс пуст — сервер не запускается (`RuntimeError("RAG index is empty — run build-rag first")`, [webhook.py:425](../webhook.py#L425)).

**Provider-индекс (отдельный, в runtime не подключён):**
- [build_provider_rag.py](../build_provider_rag.py) строит **другой** индекс: путь `PSP_providers_glossary_builder/data/rag/chroma`, коллекция `provider_examples`,
  ключ `PSP_PROVIDERS_OPENROUTER_API_KEY` (запасной — `OPENAI_API_KEY`). Скрипт к buyer-индексу отношения не имеет.
- `ProviderExtractor` умеет принимать `rag_index`, но `webhook.py` создаёт его без `rag_index` (по умолчанию `None`), то есть provider-RAG в runtime не используется.

**Crypto Buyer:** `rag_index=None` ([crypto_buyer_classifier.py:338](../glossary_builder_crypto_buyers/crypto_buyer_classifier.py#L338)), индекс не используется.

---

## Env-переменные (БД-related)

```bash
POSTGRES_DSN=postgresql://user:password@host:5432/dbname   # обязателен (os.environ), пул asyncpg min_size=2, max_size=10
TABLE_PREFIX=                # опциональный префикс таблиц/ограничения, см. раздел «TABLE_PREFIX» (e.g. "staging_")
BUYER_RAG_PATH=              # путь к buyer ChromaDB; по умолчанию <repo>/data/rag/chroma
OPENAI_API_KEY=sk-...        # обязателен при старте (os.environ): ключ для RAG embeddings (ChromaDB), см. раздел ChromaDB
PSP_PROVIDERS_OPENROUTER_API_KEY=  # только build_provider_rag.py (embeddings provider-индекса), запасной вариант — OPENAI_API_KEY
```
