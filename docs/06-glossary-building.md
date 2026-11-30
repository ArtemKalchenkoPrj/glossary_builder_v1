# Offline: сборка глоссариев

## Назначение

Глоссарии — основа keyword-фильтров (этап 1 classification). Они строятся
offline из реальных данных чатов и хранятся в SQLite. Процесс сборки —
это отдельный pipeline, не связанный с runtime-классификацией.

> Проверено по коду: `glossary_builder/pipeline.py`, `cli.py`, `storage.py`, `run_*.py`, `build_provider_rag.py`.

## Два типа offline tooling

### 1. Полный glossary pipeline (buyer)

CLI-инструмент для сборки полноценного глоссария с определениями, валидацией
и (опционально) web-research.

**Точка входа:** `python run.py build` → [glossary_builder/cli.py](../glossary_builder/cli.py) → `run_pipeline()` в [glossary_builder/pipeline.py](../glossary_builder/pipeline.py)

**Остальные команды CLI** (`python run.py <команда>`): `list`, `show`, `export`,
`extract-leads`, `judge-leads`, `build-rag`.

**Стадии (в порядке выполнения, как в `run_pipeline`):**

```
Stage 1    — Rule-based кандидаты (candidates.py)
             Акронимы, латиница, частотный анализ. Фильтры hard_skip, min_frequency.

Stage 1b   — LLM-извлечение фраз (phrases.py)       [cfg.phrases.enabled, пропускается при --dry-run]
             Многословные фразы и русские/украинские термины.

Stage 1c   — Gazetteer (gazetteer.py)               [cfg.gazetteer.enabled]
             Сканирование по словарю платёжных рельсов (domain_data/*.gazetteer).

Stage 1d   — Brand mining (brand_mining.py)         [cfg.brand_mining.enabled, пропускается при --dry-run]
             Извлечение названий PSP/брендов.

             Затем кандидаты всех пулов объединяются и кластеризуются (lemma.py: cluster_candidates);
             при совпадении приоритет пулов: Stage 1 > 1c > 1b > 1d.

Stage 2    — Самоопределения (self_definitions.py)
             «X — это…», «X (расшифровка)», «X = …».

             --dry-run останавливается здесь (без LLM-стадий дальше).

Stage 3    — LLM inference (inference.py)
             Определение, senses, relevant, confidence для каждого кандидата.

Stage 4    — Внешний research (research.py, Tavily)   [ВЫКЛЮЧЕН по умолчанию; включается --enable-research]

Stage 5    — Adversarial validation (validator.py)
Stage 5b   — Polysemy enrichment: дозаполнение пропущенных senses (validator.py)
Stage 5c   — Структурная чистка senses (dedup.py: prune_redundant_senses)
Stage 5d   — Семантический дедуп senses через LLM (validator.py: dedupe_paraphrase_senses)
Stage 5e   — Parent-child дедупликация (dedup.py: dedupe_parent_child)

Persist    — запись в SQLite + экспорт JSON
```

**Артефакты:** промежуточные JSON пишутся в выходную директорию (`data/output/`):
`01_corpus_stats.json`, `02_candidates.json`, `02b_phrase_candidates.json`,
`02c_gazetteer_candidates.json`, `02d_brand_candidates.json`, `03_self_definitions.json`,
`04_drafts.json`, `05_drafts_after_research.json` (только если Stage 4 включён),
`06_validated.json`, `07_dedup_drops.json`, `00_stats.json`; итог — `glossary.json` и
`glossary_primary_sense_only.json` (последний читает runtime buyer-пайплайна).

**Хранилище:** [glossary_builder/storage.py](../glossary_builder/storage.py) — SQLite с двумя таблицами:
`terms` и `senses` (схема — в [05-database-schema.md](05-database-schema.md)). Таблиц `examples` и `critique`
нет: результат критики хранится в колонках `terms.critique` / `terms.critique_severity`, примеры — в `example_message_ids`.

### 2. Stage 1b + inference (отдельные скрипты)

Для Provider и Traffic используется упрощённый процесс: только Stage 1b
(извлечение фраз) + Stage 3 (inference/enrichment) отдельными скриптами.
Для Crypto Cards в репозитории **нет** скриптов ни Stage 1b, ни inference.

**Этап 1: phrase extraction**

| Пайплайн | Скрипт | Domain data (seed block) | Выход (по умолчанию) |
|----------|--------|--------------------------|----------------------|
| Buyer | [run_stage1b.py](../run_stage1b.py) | `glossary_builder/domain_data/payments_igaming.py` (дефолт `PipelineConfig`) | `data/output/glossary.db` → `intent_glossary` |
| Crypto Buyers | [run_stage1b_crypto_buyers.py](../run_stage1b_crypto_buyers.py) | `glossary_builder_crypto_buyers/domain_data/crypto_otc_buyers.py` | **тот же** `data/output/glossary.db` — см. предупреждение ниже |
| Provider | [run_provider_glossary.py](../run_provider_glossary.py) | `payments_igaming_providers.py` (`phrase_seed_block`) | `PSP_providers_glossary_builder/data/provider_glossary.db` |
| Traffic | [run_traffic_glossary.py](../run_traffic_glossary.py) | `traffic_domain_data.py` (`phrase_seed_block`) | `Traffic_classifier/data/traffic_glossary.db` (устаревший путь, см. ниже) |

Все скрипты:
- Читают .xlsx корпус (Telegram-экспорт); `--input` обязателен у buyer/provider, у traffic по умолчанию `traffic_corpus.xlsx`
- Используют `phrases.extract_phrases()` с domain-specific seed block
- Пишут результат в таблицу `intent_glossary` своей SQLite БД; по умолчанию (`--replace`) предварительно делают `DELETE FROM intent_glossary`

Дефолты, которые стоит знать: у `run_stage1b.py` / `run_stage1b_crypto_buyers.py`
`--sheet "PSP Judjes"`, `--sample-limit 500` (то есть без явного `--sample-limit` обрабатываются
только 500 сообщений); у `run_provider_glossary.py` `--sheet corpus`, лимита нет, `--min-frequency 2`.

> **Предупреждение.** `run_stage1b_crypto_buyers.py` без явного `--db` пишет в `data/output/glossary.db`
> и стирает там `intent_glossary` buyer'а. `intent_filter_crypto_buyers.py` по умолчанию тоже читает этот файл.
> Для crypto buyers передавайте `--db` явно.

> **Устаревшие пути по умолчанию.** `run_traffic_glossary.py` и `run_traffic_inference.py` указывают
> `Traffic_classifier/data/traffic_glossary.db`, а runtime читает `Traffic_glossary_builder/data/traffic_glossary.db`.
> `run_provider_inference.py` указывает `PSP_provider_glossary_builder/...` (опечатка: нет «s»).
> Передавайте `--db` явно.

**Этап 2: LLM enrichment (inference)**

| Пайплайн | Скрипт | Выход |
|----------|--------|-------|
| Provider | [run_provider_inference.py](../run_provider_inference.py) | `provider_glossary_enriched` |
| Traffic | [run_traffic_inference.py](../run_traffic_inference.py) | `traffic_glossary_enriched` |

Enrichment добавляет к каждому термину:
- `relevant` — настоящий доменный термин или шум
- `senses` (JSON) — определение + context clues
- `confidence`

Классификаторы Provider, Traffic и Crypto Cards предпочитают enriched-таблицу
(с `relevant = 1`) и падают на raw `intent_glossary`, если enriched нет
(`load_provider_glossary`, `load_traffic_glossary`, `load_crypto_cards_glossary`).

**Crypto Cards:** таблица `crypto_cards_glossary_enriched` читается рантаймом, но скрипта, который её
создаёт, в репозитории нет; БД по ожидаемому пути `Crypto_cards_classifier/data/crypto_cards_glossary.db`
тоже отсутствует (см. [01-project-structure.md](01-project-structure.md)).

## RAG-индексы

Два независимых индекса, строятся разными командами:

- **Buyer:** `python run.py build-rag` ([glossary_builder/cli.py](../glossary_builder/cli.py)) →
  по умолчанию `data/rag/chroma`. Это индекс, который `webhook.py` загружает при старте
  (`BUYER_RAG_PATH`) и использует в buyer-пайплайне.
- **Provider:** [build_provider_rag.py](../build_provider_rag.py) — читает .xlsx/.csv с колонками
  `text`, `label` (true/false) и строит индекс (по умолчанию `PSP_providers_glossary_builder/data/rag/chroma`,
  коллекция `provider_examples`, ключ эмбеддингов `PSP_PROVIDERS_OPENROUTER_API_KEY`).
  **В рантайме он сейчас не подключён:** `webhook.py` создаёт `ProviderExtractor` без `rag_index`.

Класс индекса общий — `glossary_builder.rag.RagIndex` (ChromaDB). Модель эмбеддингов по умолчанию в
`build-rag` / `extract-leads` — `perplexity/pplx-embed-v1-0.6b`.

## Domain data файлы

Файлы-справочники с доменными терминами и seed blocks для phrase extraction:

| Файл | Кто использует |
|------|----------------|
| [glossary_builder/domain_data/payments_igaming.py](../glossary_builder/domain_data/payments_igaming.py) | Buyer: `phrases.py`, `gazetteer.py` (дефолты) |
| [glossary_builder_crypto_buyers/domain_data/crypto_otc_buyers.py](../glossary_builder_crypto_buyers/domain_data/crypto_otc_buyers.py) | Crypto buyers: те же модули форка |
| [payments_igaming_providers.py](../payments_igaming_providers.py) | `run_provider_glossary.py` |
| [traffic_domain_data.py](../traffic_domain_data.py) | `run_traffic_glossary.py` |
| [crypto_cards_domain_data.py](../crypto_cards_domain_data.py) | Ни один скрипт в репозитории его не импортирует |

`phrase_seed_block` — примеры терминов для LLM, чтобы phrase extraction знал, что искать в домене.

## Дупликация кода

`glossary_builder_crypto_buyers/` — форк `glossary_builder/`. Точное сравнение файлов — в
[01-project-structure.md](01-project-structure.md#дупликация-кода): 14 модулей идентичны, ещё несколько
отличаются мелкими правками (импорт domain_data, дефолты), существенно разошлись только
`cli.py`, `lead_extraction.py`, `lead_prompt_versions.py`, `single_classifier.py`.

## Утилиты

- [retry_failed_leads.py](../retry_failed_leads.py) — по jsonl-файлу прошлого прогона `extract-leads`
  (`--errors`) находит сообщения, у которых в `rationale` есть `extraction failed`, и перезапускает
  только их по исходному .xlsx (`--xlsx`) с глоссарием (`--glossary`); результат пишет в `--out`.
- [run_crypto_buyers.py](../run_crypto_buyers.py) — не batch-классификатор, а точка входа в CLI
  `glossary_builder_crypto_buyers.cli` (те же команды, что у `run.py`).
- [check_env.py](../check_env.py) — сверка `.env` с `.env.example`.
