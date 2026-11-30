# Этап 1: Keyword-фильтры

## Назначение

Keyword-фильтр — первый этап классификации, выполняется локально и бесплатно
(без LLM-вызовов). Цель — быстро отсечь заведомо нерелевантные сообщения
до вызова LLM. Каждый пайплайн имеет свой фильтр с собственным набором
терминов и сигналов.

> Все числа в этом документе (количество сигналов, стоп-слов) посчитаны по коду
> на 2026-11-30. При правках списков пересчитайте.

## Общий принцип

Фильтр проверяет наличие совпадений в тексте:

1. **Domain terms** — термины из SQLite-глоссария (построенного offline tooling).
   Каждый термин имеет основную форму (`term`) и набор поверхностных форм
   (`surface_forms`). Загружаются один раз и кешируются через `@lru_cache`
   (по пути к БД).

2. **Intent signals** — захардкоженный список фраз-сигналов, указывающих
   на намерение (покупки, продажи, поиска). Мультиязычный: русский, украинский,
   английский.

3. **Stop words / anti-signals** (не у всех) — если найдено, сообщение
   отсекается безусловно, до проверки терминов и сигналов.

Матчинг в `intent_filter*.py` — **lowercase substring containment**
(`s in text.lower()`), без regex и без границ слов. Намеренно
морфологически-толерантный: «ищу», «ищут», «ищется» все совпадают по подстроке «ищ».
Исключение — Casino, IBAN и старый Crypto Buyers: там настоящие regex
(`re.search`, `re.IGNORECASE`).

Окончательное решение «пропустить / отсечь» принимает `pre_filter(text, db_path)`.
Фильтр подключается внутри экстракторов (`LeadExtractor.extract_one`,
`ProviderExtractor.extract_one`, `classify_*_message`), а не в `webhook.py`
напрямую. Исключение — buyer anti-filter (см. ниже), он вызывается из `webhook.py`.

## Логика по пайплайнам

| Пайплайн | Файл | Логика | Anti-signals / stop | БД (путь в рантайме) |
|----------|------|--------|---------------------|----------------------|
| Buyer | [intent_filter.py](../intent_filter.py) | **OR** (term OR signal) | Нет (но есть отдельный [anti-filter](#buyer-anti-filter-buyer_anti_filterpy)) | `data/output/glossary.db` |
| Provider | [intent_filter_psp_providers.py](../intent_filter_psp_providers.py) | **OR** (term OR signal), после anti-signals | 61 `ANTI_SIGNALS` | `PSP_providers_glossary_builder/data/provider_glossary.db` |
| Traffic | [intent_filter_traffic.py](../intent_filter_traffic.py) | **OR**, после stop words | 58 `STOP_WORDS` | `Traffic_glossary_builder/data/traffic_glossary.db` |
| Crypto Cards | [intent_filter_crypto_cards.py](../Crypto_cards_glossary_builder/intent_filter_crypto_cards.py) | **OR**, после stop words | 31 `STOP_WORDS` | `Crypto_cards_classifier/data/crypto_cards_glossary.db` |
| Crypto Buyer (каскад) | [intent_filter_crypto_buyers.py](../intent_filter_crypto_buyers.py) | **OR** (term OR signal) | Нет | `data/output/crypto_glossary/glossary.sqlite`, fallback `data/output/glossary.db` |
| Casino (каскад) | `Casino_platforms_classifier/casino_classifier.py` | ≥1 regex-хит | Нет | — |
| IBAN (каскад) | `IBAN_classifier/iban_lead_classifier.py` | ≥1 regex-хит после стоп-regex | 26 стоп-regex | — |

Пути БД в рантайме задаются в [webhook.py](../webhook.py) (`lifespan`) и в
`*_decision.py`; дефолты внутри самих `intent_filter_*.py` частично устарели
(см. «Известные расхождения»).

### Buyer (intent_filter.py)

```
pre_filter(text) = has_domain_term(text) OR has_intent_signal(text)
```

- OR-логика: recall-ориентированная (по комментарию в коде, на аудите
  подтверждённых лидов recall вырос с ~44% при AND до ~85%). Модуль-docstring
  по-прежнему говорит «BOTH … AND» — он устарел, код делает OR.
- Intent signals: **75** фраз `INTENT_SIGNALS` на RU/UK/EN — buyer-сигналы
  («ищу», «нужен», «у кого есть», «шукаю», «looking for»), включая блок
  «near-miss» вариантов из аудита лидов.
- Глоссарий: таблица `intent_glossary` в `data/output/glossary.db`
  (`term` + `surface_forms`), **без** фильтра по `relevant` / `confidence`.
  Строится через `run_stage1b.py`.
- Вызывается из `LeadExtractor.extract_one` ([lead_extraction.py:503](../glossary_builder/lead_extraction.py#L503))
  после проверок «текст ≥ 20 символов» (`skip_min_text_length`) и excluded authors.
- Если БД нет или глоссарий пуст — при инициализации `LeadExtractor` pre-filter
  **отключается** (warning), все сообщения идут в LLM.
- `load_glossary_terms` этого модуля также поставляет термины для buyer anti-filter (см. ниже).

### Buyer anti-filter (buyer_anti_filter.py)

Отдельный от `pre_filter` двойной гейт, вызывается из `webhook.py`
([webhook.py:1310](../webhook.py#L1310)) **до** запуска buyer-классификатора:

```
blocked = has_stopword(text) AND NOT has_psp_glossary_term(text)
```

- Стоп-слова: `data/buyer_stopwords.json` (36 записей, `term` + `category` + `note`;
  медиабаинг, traffic-инструменты, скам), substring, lowercase.
- «PSP-термины» — те же `intent_glossary` из `data/output/glossary.db`
  (`intent_filter.load_glossary_terms`).
- Включается `BUYER_ANTI_FILTER_ENABLED` (по умолчанию `true`).
- Если заблокировано: LLM не вызывается, buyer-результат — `is_lead=false`,
  `lead_type="none"`, `rationale="[blocked by buyer anti-filter: ...]"`.
  Результат всё равно **записывается в БД и запускает каскад** (Crypto Buyer →
  Casino → IBAN), как любой «не лид».

### Provider (intent_filter_psp_providers.py)

```
pre_filter(text) = NOT has_anti_signal(text) AND (has_domain_term(text) OR has_seller_signal(text))
```

- **Фактическая логика — OR**, а не AND ([intent_filter_psp_providers.py:349](../intent_filter_psp_providers.py#L349):
  `return has_term or has_signal`). Docstring модуля, комментарии и тестовый
  harness (`Logic : AND`) описывают старую AND-версию и устарели.
  Строка `return has_term or has_signal` появилась в коммите `97811fb`.
- Anti-signals (**61** элемент, 60 уникальных — `подключу к площадке` дублируется;
  из них 16 — общий `RECOVERY_STOP_WORDS`): SIM-дроп, кардинг/«минусовые карты»,
  спам-паттерны посредников, дропперская терминология (трейдеры, мануалы),
  recovery/database scam, продажа аккаунтов (`wts sell`, `kyc service`),
  медиабаинг, WL software. Проверяются **первыми** — мгновенный reject.
  Chargeback-слова сюда **не** входят намеренно («no chargebacks» — нормальный
  аргумент настоящего PSP).
- Seller signals (**92**): «работаю по», «покрываю», «процессим», «апрув»,
  «we offer», «approval rate» — сигналы, что автор ПРЕДЛАГАЕТ услуги. Блоки
  CTA («пишите в лс», «dm me») закомментированы.
- `GENERIC_TERMS_EXCLUDE` (25 строк): термины, вычитаемые из глоссария при
  загрузке (`terms - GENERIC_TERMS_EXCLUDE`): «igaming», «gambling», «casino»,
  «betting», «forex», «crypto», «nutra», «latam», «chargeback», «чарджбэк»,
  «поддержка», «ставки» и т.п.
- Глоссарий: только `intent_glossary` из `provider_glossary.db` (enriched-таблица
  `provider_glossary_enriched` фильтром не используется), без `relevant` / `confidence`.
  Файл `provider_glossary.db` — единственный из глоссариев, лежащий в git
  (остальные `*.db` в `.gitignore`).
- Подключение: `ProviderExtractor.__init__` загружает термины; если пусто или
  БД нет — pre-filter отключается, все сообщения идут в Stage 1
  ([provider_classifier.py:475-489](../PSP_providers_glossary_builder/provider_classifier.py#L475)).
  Перед фильтром — guard «слишком короткий текст» и excluded authors.

### Traffic (intent_filter_traffic.py)

```
pre_filter(text) = NOT has_stop_word(text) AND (has_domain_term(text) OR has_intent_signal(text))
```

- OR-логика с предварительной проверкой stop words.
- Stop words (**58**, из них 16 — `RECOVERY_STOP_WORDS` и 8 — `CHARGEBACK_STOP_WORDS`
  из [recovery_stopwords.py](../recovery_stopwords.py)): P2P/арбитражные платёжные
  схемы («страховой депозит», «pay in/out», «c2c», «нспк», «набор трейдеров»,
  «мобком», «метчинг»), flash/fake BTC/USDT, recovery и chargeback,
  «платежное решение» (PSP под видом трафика).
  Вакансий и «кредитного дропа» в списке **нет**.
- Intent signals (**119**): охватывают продавцов («продаю трафик», «есть трафик»,
  «selling traffic»), покупателей («ищу трафик», «нужен трафик», «buying traffic»),
  роли («арбитражник», «вебмастер», «media buyer»), модели оплаты («ревшар», «ftd»,
  «cpa offer») и связки «ниша + трафик». Сигнал `крипт` — одиночная подстрока,
  пропускает любое сообщение со словом «крипта/криптовалюта…».
- Доменные термины: `traffic_glossary_enriched` с
  `WHERE relevant = 1 AND confidence >= GLOSSARY_CONFIDENCE_THRESHOLD`
  (`0.70`); если enriched-таблицы нет или она пустая — fallback на **все** строки
  `intent_glossary`.
- Если БД нет — `load_glossary_terms` возвращает пустое множество, а в
  `webhook.py` `pre_filter_enabled = bool(traffic_glossary)` → фильтр
  выключен целиком (включая stop words).

### Crypto Cards (intent_filter_crypto_cards.py)

```
pre_filter(text) = NOT has_stop_word(text) AND (has_domain_term(text) OR has_intent_signal(text))
```

- OR-логика с предварительной проверкой stop words.
- Stop words (**31**; общий `recovery_stopwords.py` здесь **не** используется):
  P2P-обменники («p2p обмен», «обменяю usdt»), flash/fake crypto, PSP/gateway
  («payment gateway», «эквайринг»), scam/recovery («chargeback», «recovery leads»),
  вакансии.
- Intent signals: список из **263** строк (218 уникальных — много дублей между
  блоками). Проверка — **substring**, как у остальных фильтров.
  74 из них записаны как regex-паттерны (`r"\bкрипто[\s\-]?карт"`,
  `r"\bwirex\b"`) — но поскольку сравнение идёт `s in low`, эти строки
  содержат литеральные `\b`, `[\s\-]?` и **никогда не совпадут**.
  Реально работают только 189 «простых» строк. (Проверено:
  `pre_filter("binance card please")` → `False`.)
- Доменные термины: `crypto_cards_glossary_enriched` с
  `relevant = 1 AND confidence >= 0.70`, fallback на все строки `intent_glossary`
  — аналогично Traffic.
- БД в рантайме: `Crypto_cards_classifier/data/crypto_cards_glossary.db`
  ([webhook.py:610](../webhook.py#L610), [crypto_cards_decision.py:89](../Crypto_cards_glossary_builder/crypto_cards_decision.py#L89)).
  Этой папки в репозитории нет, `*.db` в `.gitignore`. Если файл на сервере
  отсутствует, `pre_filter_enabled = bool(crypto_cards_glossary)` становится
  `False` и фильтр (вместе со stop words) не работает вовсе.

### Cascade: Crypto Buyer

В рантайме webhook вызывает `classify_crypto_buyer_single_message` из
`glossary_builder_crypto_buyers/crypto_buyer_classifier.py`. Он использует
`LeadExtractor` из `glossary_builder_crypto_buyers/lead_extraction.py`, а тот
подключает [intent_filter_crypto_buyers.py](../intent_filter_crypto_buyers.py):

```
pre_filter(text) = has_domain_term(text) OR has_intent_signal(text)
```

- OR-логика (docstring модуля, как и у buyer, по-прежнему говорит AND — устарел).
- Intent signals: **84** — те же 75, что у buyer, плюс 9 «business / recurring volume»
  («ежедневно», «долгосрочно», «long-term», «regular basis», «our company»).
- Глоссарий, два источника по порядку:
  1. `data/output/crypto_glossary/glossary.sqlite`, таблица `terms`,
     `relevant = 1 AND confidence >= 0.75`;
  2. fallback — `intent_glossary` в `pre_filter_db_path`
     (в `crypto_buyer_classifier.py` не переопределяется, остаётся дефолт
     `data/output/glossary.db`, относительный путь от cwd).
  Если нет ни того, ни другого — `FileNotFoundError`, `LeadExtractor`
  отключает pre-filter.
- Anti-keywords нет.

**Не используется в рантайме:** `Crypto_buyers_classifier/crypto_buyer_classifier.py`
(старый классификатор) — там `filter(text) = has_keyword AND NOT has_anti_keyword`,
построчные regex из `vertical/keywords.txt` (92 паттерна) и
`vertical/anti_keywords.txt` (39 паттернов, hard block). Webhook его не импортирует.

### Cascade: Casino

Фильтр встроен в [casino_classifier.py](../Casino_platforms_classifier/casino_classifier.py):

```
pass = хотя бы один из 36 regex (_CASINO_KEYWORDS) совпал  (re.search, IGNORECASE)
```

- Намеренно широкий: любое казино/iGaming-упоминание (`\bcasino\b`, `\bказин[оуіа]\b`,
  `\bgambling\b`, `\bbookmaker\w*\b`, `white.?label`, связки «платформа … казино»
  и т.п.); отсев делает LLM-верификация.
- Stop-слов и anti-фильтра нет. Анализируется только текст текущего сообщения.

### Cascade: IBAN

Фильтр встроен в [iban_lead_classifier.py](../IBAN_classifier/iban_lead_classifier.py).
Порядок:

1. Текущее сообщение + до 10 предыдущих сообщений автора из `client_ready_leads`
   склеиваются (максимум 3000 символов) → `combined_text`.
2. **Stop-regex** (26 шт., `_STOP_KEYWORDS`) — любое совпадение на `combined_text`
   даёт мгновенный reject: дроп-схемы (`WTB`, «куплю счет»), RU/РФ (`\bRUB\b`, `qiwi`),
   F2F/наличные (`\bcash\b`), Индия (`\bINR\b`, `\bUPI\b`), базы IBAN.
3. **Keyword-regex** (97 шт., `_BUYER_KEYWORDS`) — нужен ≥1 хит на `combined_text`.

Оба шага — `re.search` с `re.IGNORECASE`. Из-за контекста автора stop-слово из
*прошлого* сообщения тоже блокирует текущее.

## Структура SQLite-глоссариев

Все глоссарии, читаемые `intent_filter*.py`, имеют таблицу `intent_glossary`:

```sql
CREATE TABLE intent_glossary (
    term TEXT PRIMARY KEY,
    surface_forms TEXT,  -- JSON array дополнительных форм
    ...                  -- kind, language, frequency, examples... (см. docs/05)
);
```

Фильтры читают только `term` и `surface_forms`. Обогащённые таблицы
(`traffic_glossary_enriched`, `crypto_cards_glossary_enriched`) используются
Traffic и Crypto Cards с условием `relevant = 1 AND confidence >= 0.70`.
У Provider enriched-таблица существует (`provider_glossary_enriched`), но
`pre_filter` её не читает.

Глоссарии строятся offline-инструментами (`run_stage1b.py`, `run_provider_glossary.py`,
`run_traffic_glossary.py`) — см. [docs/06-glossary-building.md](06-glossary-building.md).

## Известные расхождения (код vs. комментарии)

- **Provider**: код — OR, docstring/harness — AND (см. выше).
- **Buyer, Crypto Buyer**: docstring модуля говорит «BOTH … AND», код — OR.
- **Crypto Cards**: 74 из 263 intent-сигналов — regex-строки, которые при
  substring-матчинге не срабатывают.
- **Дефолтные пути БД внутри модулей** неверны, но перекрываются в рантайме:
  `intent_filter_psp_providers.DEFAULT_PROVIDER_GLOSSARY_DB` указывает на
  `PSP_provider_glossary_builder/...` (папки с таким именем нет),
  `intent_filter_traffic.DEFAULT_DB` — на `Traffic_classifier/...`.
  Реальные пути передаются из `webhook.py` / `*_decision.py` через `cfg.pre_filter_db_path`.
- `recovery_stopwords.contains_recovery()` нигде не вызывается; используются
  только сами списки (Provider — recovery; Traffic — recovery + chargeback).

## Тестирование

Встроенный `__main__`-harness есть у:

| Фильтр | Запуск | Что делает |
|--------|--------|-----------|
| `intent_filter.py` | `python intent_filter.py [-i xlsx] [--sheet] [-n 20] [--seed 42] [--db]` | N случайных сообщений из .xlsx (по умолчанию `data/input/PSP_Judjes_3_months.xlsx`, лист `PSP Judjes`) |
| `intent_filter_crypto_buyers.py` | то же, что у buyer | то же |
| `intent_filter_psp_providers.py` | `python intent_filter_psp_providers.py [-i xlsx] [-n 30] ...` | по умолчанию `PSP_providers_glossary_builder/data/seller_corpus.xlsx`, лист `corpus`; рядом [eval_prefilter.py](../PSP_providers_glossary_builder/eval_prefilter.py) для оценки на размеченном датасете |
| `intent_filter_traffic.py` | `python intent_filter_traffic.py [db]` | **не** .xlsx: 8 захардкоженных примеров |
| `intent_filter_crypto_cards.py` | `python intent_filter_crypto_cards.py [db]` | **не** .xlsx: 11 захардкоженных примеров (в т.ч. заведомо блокируемых) |

У Casino, IBAN и `buyer_anti_filter.py` harness нет.
