# Структура проекта

## Обзор

Проект — FastAPI-сервис классификации сообщений из Telegram-групп
iGaming/payments тематики. Выделяет бизнес-сигналы (лиды, провайдеры,
трафик, крипто-карты) и записывает результаты в PostgreSQL.

Код делится на две части:
- **Runtime** — webhook-сервер и классификаторы, обрабатывающие сообщения в реальном времени
- **Offline tooling** — CLI-инструменты для сборки глоссариев и batch-обработки

> Проверено по коду (импорты из `webhook.py`, содержимое файлов). Пометка
> «не используется webhook'ом» означает, что `webhook.py` не импортирует модуль
> ни напрямую, ни транзитивно через другие runtime-модули.

## Дерево директорий

```
glossary_builder_v1/
│
├── webhook.py                          # Главная точка входа: FastAPI app, POST /classify
├── scam_detector.py                    # Pre-classification: скам-детектор (keyword + LLM)
├── banned_usernames_cache.py           # Pre-classification: кеш забаненных юзернеймов
├── ignored_usernames.txt               # Стартовый список банов для banned_usernames_cache
├── merchant_classifier.py              # Runtime: is_merchant gate для buyer-лидов (Haiku), не меняет is_lead/verdict
├── buyer_anti_filter.py                # Runtime: anti-фильтр buyer-пайплайна (стоп-слова из data/buyer_stopwords.json)
├── recovery_stopwords.py               # Shared: стоп-слова recovery/chargeback для фильтров traffic и provider
├── vertical_enum.py                    # Shared: закрытый перечень вертикалей (VERTICAL_RULES, normalize_verticals)
├── check_env.py                        # Утилита: сверка .env с .env.example (и с env-переменными, которые читает код)
├── requirements.txt                    # Python-зависимости
├── pyproject.toml / uv.lock / README.md # Артефакты `uv init`; в .gitignore. В pyproject.toml только
│                                       #   pymupdf и scikit-learn, requires-python >=3.14 — зависимости рантайма
│                                       #   описывает requirements.txt, не pyproject
├── .gitignore
│
├── data/                               # Данные (часть — в .gitignore, см. .gitignore)
│   ├── buyer_stopwords.json            #   стоп-слова buyer_anti_filter (webhook.py читает при старте)
│   ├── group_context/                  #   group_context_prior.json, group_id_to_name.json (контекст групп для buyer)
│   ├── input/                          #   входные корпуса/датасеты (csv)
│   ├── output/                         #   glossary.db, glossary.json, glossary_primary_sense_only.json, ...
│   └── rag/chroma                      #   ChromaDB-индекс buyer-пайплайна (+ chroma_backup_v1)
│
├── glossary_builder/                   # Buyer pipeline + offline glossary tooling
│   ├── single_classifier.py            #   Runtime: классификатор одного сообщения (extract → judge)
│   ├── lead_extraction.py              #   Runtime: LeadExtractor, LeadDecision, glossary-injected RAG
│   ├── lead_prompt_versions.py         #   Runtime: версии промптов для lead extraction
│   ├── signal_normalizer.py            #   Runtime: geo-пайплайн (process_geo, normalize_geo, expand_geo,
│   │                                   #            apply_payment_geo, log_unknown_payment_methods)
│   ├── llm.py                          #   Shared: LLM-клиент (Anthropic / OpenAI / OpenRouter), make_anthropic_llm
│   ├── config.py                       #   Shared: конфиги (LLMConfig, PipelineConfig, CandidateConfig)
│   ├── loader.py                       #   Shared: Message dataclass, загрузка .xlsx
│   ├── rag.py                          #   Runtime: RagIndex (ChromaDB) для few-shot
│   ├── fusion.py                       #   Runtime (опционально): FusionExtractor — панель моделей; импортируется
│   │                                   #            lead_extraction.py, включается флагом --fusion в CLI
│   ├── cli.py                          #   Offline CLI (click): build, list, show, export, extract-leads,
│   │                                   #            judge-leads, build-rag. ВАЖНО: webhook.py импортирует из него
│   │                                   #            JUDGE_PROMPTS_BY_VERSION — модуль нужен и в рантайме
│   ├── pipeline.py                     #   Offline: оркестратор полного pipeline сборки глоссария
│   ├── candidates.py                   #   Offline: Stage 1 — rule-based кандидаты-термины
│   ├── phrases.py                      #   Offline: Stage 1b — LLM-извлечение фраз
│   ├── gazetteer.py                    #   Offline: Stage 1c — сканирование gazetteer'а
│   ├── brand_mining.py                 #   Offline: Stage 1d — извлечение брендов
│   ├── self_definitions.py             #   Offline: Stage 2 — самоопределения из корпуса
│   ├── inference.py                    #   Offline: Stage 3 — LLM-определения для терминов
│   ├── research.py                     #   Offline: Stage 4 — веб-поиск (Tavily), по умолчанию выключен
│   ├── validator.py                    #   Offline: Stage 5 — adversarial validation + обогащение/дедуп senses
│   ├── dedup.py                        #   Offline: Stage 5c/5e — дедупликация senses и parent-child
│   ├── lemma.py                        #   Offline: лемматизация и кластеризация кандидатов (cluster_candidates)
│   ├── storage.py                      #   Offline/Shared: SQLite GlossaryStore (таблицы terms, senses)
│   ├── main.py                         #   Пример ручного запуска single_classifier (create_classifier), не точка входа сервиса
│   ├── webhook.py                      #   ПУСТОЙ файл (0 байт), нигде не импортируется
│   └── domain_data/
│       └── payments_igaming.py         #   Справочник доменных терминов для payments/iGaming
│
├── PSP_providers_glossary_builder/     # Provider pipeline (PSP supply)
│   ├── provider_classifier.py          #   Runtime: classify_provider_message, ProviderExtractor, AnthropicChainLLM
│   ├── provider_prompt.py              #   Runtime: промпты (Stage1, extractor, judge)
│   ├── provider_decision.py            #   Runtime: ProviderDecision dataclass + ProviderExtractionConfig
│   ├── provider_judge_codebook.py      #   Runtime: судья по кодбуку (LEAD / UNCERTAIN / NOT_LEAD), PROVIDER_JUDGE_PROMPT=codebook
│   ├── eval_prefilter.py               #   Offline: оценка prefilter'а на размеченном датасете
│   ├── production_run.ipynb, quick_scan.ipynb  # Offline: ноутбуки
│   ├── week_default_classified.csv     #   Offline: выгрузка результатов
│   ├── __init__.py
│   └── data/
│       ├── provider_glossary.db        #   SQLite: глоссарий провайдерских терминов
│       ├── seller_keywords.txt
│       ├── input/, output/             #   размеченные наборы, результаты оценки
│       └── rag/                        #   пустая директория; см. «RAG-индексы» ниже
│
├── Traffic_glossary_builder/           # Traffic pipeline (buyers + sellers)
│   ├── traffic_classifier.py           #   Runtime: classify_traffic_message, load_traffic_glossary
│   ├── traffic_prompt.py               #   Runtime: промпты
│   ├── traffic_decision.py             #   Runtime: TrafficDecision dataclass + TrafficExtractionConfig (в т.ч. env gate'ов)
│   ├── traffic_type.py                 #   Runtime: аннотация traffic_type (live_traffic / database / infra), TRAFFIC_TYPE_MODE
│   ├── traffic_gate_prompt.py          #   Runtime: certainty gate (TRAFFIC_GATE_ENABLED)
│   ├── traffic_merchant_prompt.py      #   Runtime: is_merchant gate для seeking_traffic (TRAFFIC_MERCHANT_GATE_ENABLED)
│   ├── __init__.py
│   └── data/
│       └── traffic_glossary.db         #   SQLite: глоссарий трафик-терминов
│
├── Crypto_cards_glossary_builder/      # Crypto Cards pipeline
│   ├── crypto_cards_classifier.py      #   Runtime: classify_crypto_cards_message, load_crypto_cards_glossary
│   ├── crypto_cards_prompt.py          #   Runtime: промпты (Stage1, Stage3, Stage4)
│   ├── crypto_cards_decision.py        #   Runtime: CryptoCardsDecision dataclass + CryptoCardsExtractionConfig
│   ├── intent_filter_crypto_cards.py   #   Runtime: keyword prefilter
│   └── __init__.py                     #   (папки data/ нет — см. «Глоссарий Crypto Cards» ниже)
│
├── Casino_platforms_classifier/        # Cascade: casino platform seekers
│   └── casino_classifier.py            #   Runtime: run_casino_classifier
│
├── IBAN_classifier/                    # Cascade: IBAN/banking seekers
│   └── iban_lead_classifier.py         #   Runtime: run_iban_lead_classifier
│
├── glossary_builder_crypto_buyers/     # Cascade: crypto buyers (glossary-based) — то, что использует webhook
│   ├── crypto_buyer_classifier.py      #   Runtime: classify_crypto_buyer_single_message
│   ├── lead_extraction.py              #   Форк glossary_builder/lead_extraction.py (импортирует intent_filter_crypto_buyers)
│   ├── lead_prompt_versions.py         #   Версии промптов (отличаются от buyer)
│   ├── single_classifier.py, cli.py, llm.py, config.py  # Форки с правками под crypto
│   ├── geo_pipeline.py                 #   Geo-пайплайн (форк-аналог glossary_builder/signal_normalizer.py)
│   ├── requirements.txt                #   Собственные зависимости подпакета
│   ├── ... (остальные модули — копии glossary_builder/, см. «Дупликация кода»)
│   └── domain_data/
│       └── crypto_otc_buyers.py        #   Справочник доменных терминов
│
├── PSP_providers_classifier/           # Legacy: старый keyword-based provider-классификатор
│   └── psp_provider_classifier.py      #   run_psp_provider_classifier — webhook НЕ импортирует
│
├── Crypto_buyers_classifier/           # Legacy: старый keyword-based crypto buyers — webhook НЕ импортирует
│   ├── crypto_buyer_classifier.py      #   run_crypto_buyer_classifier
│   └── vertical/                       #   keywords.txt, anti_keywords.txt, stage3_prompt.txt, stage4_prompt.txt
│
├── Deduper/                            # Дедупликация сообщений
│   ├── deduplication.py                #   Runtime: is_duplicate (time-based + text-hash)
│   └── test_deduplication.py           #   Ручной тест: подключается к реальной БД, не pytest-юнит
│
├── intent_filter.py                    # Buyer keyword prefilter (glossary + intent signals)
├── intent_filter_psp_providers.py      # Provider keyword prefilter
├── intent_filter_traffic.py            # Traffic keyword prefilter
├── intent_filter_crypto_buyers.py      # Crypto buyers keyword prefilter (по умолчанию читает data/output/glossary.db)
│
├── payments_igaming_providers.py       # Домен-данные для run_provider_glossary.py (phrase_seed_block)
├── traffic_domain_data.py              # Домен-данные для run_traffic_glossary.py (phrase_seed_block)
├── crypto_cards_domain_data.py         # Справочник крипто-карт; ни один скрипт его не импортирует
│
├── run.py                              # CLI entry: python run.py → glossary_builder.cli
├── run_crypto_buyers.py                # CLI entry: → glossary_builder_crypto_buyers.cli
├── run_stage1b.py                      # Batch: Stage 1b (buyer) → таблица intent_glossary
├── run_stage1b_crypto_buyers.py        # Batch: Stage 1b (crypto buyers) — те же дефолты, что у buyer
├── run_provider_glossary.py            # Batch: Stage 1b для provider glossary
├── run_provider_inference.py           # Batch: Stage 3 enrichment для provider
├── run_traffic_glossary.py             # Batch: Stage 1b для traffic glossary
├── run_traffic_inference.py            # Batch: Stage 3 enrichment для traffic
├── build_provider_rag.py               # Batch: сборка Chroma-индекса примеров для provider (см. «RAG-индексы»)
└── retry_failed_leads.py               # Утилита: перезапуск сообщений с 'extraction failed' (читает jsonl прошлого прогона)

tests/                                  # pytest: test_anthropic_fallback, test_provider_anthropic_codebook,
                                        #   test_provider_models_and_stopwords, test_provider_webhook_certainty,
                                        #   test_traffic_anthropic_extractor, test_traffic_gate, test_traffic_merchant_gate,
                                        #   test_traffic_startup_config, test_traffic_type, test_merchant_classifier,
                                        #   test_log_unknown_payment_methods (+ _integration)
impovements/                            # Рабочие материалы улучшений; не runtime. Имя папки с опечаткой — так в репозитории.
                                        #   old_improvements/{seeking_providers,seeking_psp,seeking_psp2,seeking_traffic}
                                        #   (методология, gold-наборы, eval-скрипты, кодбуки);
                                        #   regular improvements/first iteration (отчёты W48); свои pyproject.toml и uv.lock
```

## Границы проекта

**Входит в проект:**
- Приём сообщений через webhook (`POST /classify`)
- Классификация по 7 сигналам (4 параллельных + 3 каскадных)
- Запись результатов в PostgreSQL
- Оффлайн-инструменты для сборки глоссариев

**НЕ входит в проект (внешние сервисы):**
- Парсинг Telegram-групп — отдельный сервис, отправляющий JSON на `/classify`
- Доставка результатов клиенту — отдельный проект, читающий из `client_ready_leads`
- PostgreSQL и ChromaDB — внешние БД, не поднимаются из этого репозитория
- OpenRouter / OpenAI / Anthropic — внешние LLM API

## RAG-индексы

- **Buyer:** `data/rag/chroma` (переопределяется `BUYER_RAG_PATH`). Строится командой
  `python run.py build-rag` ([glossary_builder/cli.py](../glossary_builder/cli.py), команда `build-rag`).
  Загружается при старте в [webhook.py](../webhook.py) и передаётся только в `classify_single_message`.
  Если индекс пуст — `RuntimeError`.
- **Provider:** [build_provider_rag.py](../build_provider_rag.py) строит *отдельный* индекс
  (по умолчанию `PSP_providers_glossary_builder/data/rag/chroma`, коллекция `provider_examples`).
  `ProviderExtractor` умеет принимать `rag_index`, но `webhook.py` создаёт его **без** `rag_index`
  — в рантайме provider RAG сейчас не используется. Директория `data/rag/` в репозитории пуста.
- **Crypto Buyers:** `LeadExtractor(..., rag_index=None)` — без RAG.

## Глоссарий Crypto Cards

`webhook.py` и `crypto_cards_decision.py` ожидают БД по пути
`Crypto_cards_classifier/data/crypto_cards_glossary.db`. Такой директории в репозитории **нет**
(классификатор лежит в `Crypto_cards_glossary_builder/`), и скрипта сборки этого глоссария тоже нет.
Если файла нет, `load_crypto_cards_glossary` возвращает `[]` и пишет warning («pre-filter will be skipped
gracefully»). Нужно ли это исправить в коде или БД лежит вне репозитория — по коду определить нельзя.

Аналогичные устаревшие пути по умолчанию: `intent_filter_traffic.DEFAULT_DB`, `run_traffic_glossary.py`,
`run_traffic_inference.py` указывают на `Traffic_classifier/data/traffic_glossary.db`
(реально: `Traffic_glossary_builder/data/`); `webhook.py` для traffic использует корректный путь.

## Дупликация кода

`glossary_builder_crypto_buyers/` — форк `glossary_builder/`. Сравнение файлов (`diff`):

- **Идентичны:** `brand_mining.py`, `candidates.py`, `dedup.py`, `fusion.py`, `inference.py`,
  `lemma.py`, `loader.py`, `main.py`, `pipeline.py`, `rag.py`, `research.py`, `self_definitions.py`,
  `storage.py`, `validator.py`.
- **Отличаются мелко (импорт domain_data, дефолты, список стоп-слов):** `gazetteer.py`, `phrases.py`
  (плюс другая обработка ответа LLM), `config.py` (`api_key` из `CRYPTO_BUYERS_API_KEY`,
  другой `domain_brief` и стоп-слова), `llm.py`.
- **Отличаются существенно:** `cli.py`, `lead_extraction.py`, `lead_prompt_versions.py`, `single_classifier.py`.
- **Только в crypto_buyers:** `crypto_buyer_classifier.py`, `geo_pipeline.py`, `requirements.txt`, `domain_data/crypto_otc_buyers.py`.
- **Только в glossary_builder:** `signal_normalizer.py`, `webhook.py` (пустой), `domain_data/payments_igaming.py`.

Runtime-классификатор `classify_crypto_buyer_single_message` из `glossary_builder_crypto_buyers/`
заменил старый `run_crypto_buyer_classifier` из `Crypto_buyers_classifier/` — `webhook.py` импортирует только новый.
Он читает глоссарий из `data/output/crypto_glossary/glossary_primary_sense_only.json`; такой папки
в `data/output/` сейчас нет.

## Известные расхождения в коде

- `tests/test_log_unknown_payment_methods*.py` импортируют `glossary_builder.geo_pipeline`, которого нет
  (функция `log_unknown_payment_methods` сейчас в `glossary_builder/signal_normalizer.py`;
  `geo_pipeline.py` есть только в `glossary_builder_crypto_buyers/`). Эти тесты, судя по импортам, не запустятся.
- `run_stage1b_crypto_buyers.py` и `intent_filter_crypto_buyers.py` по умолчанию работают с тем же
  `data/output/glossary.db`, что и buyer-пайплайн; при `--replace` (по умолчанию) запуск без явного `--db`
  сотрёт таблицу `intent_glossary` buyer'а.
- `run_provider_inference.py` по умолчанию указывает `PSP_provider_glossary_builder/...` (опечатка в имени папки).
