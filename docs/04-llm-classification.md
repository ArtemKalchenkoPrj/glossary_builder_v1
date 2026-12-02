# Этапы 2-4: LLM-классификация

## Обзор

После keyword-фильтра (этап 1) сообщение проходит до трёх LLM-стадий:

1. **Stage 1 (Prefilter)** — дешёвый micro-LLM, отвечает YES/NO
2. **Extractor** — полная structured extraction: определяет тип лида и извлекает поля
3. **Judge** — независимая перепроверка решения extractor'а

Не все пайплайны используют все три стадии, а порядок стадий в buyer-пайплайне
отличается от остальных (см. ниже). Включение стадий задаётся полями конфиг-датаклассов
(`stage1_enabled`, `judge_enabled`, `pre_filter_enabled`), у всех они `True` по умолчанию,
а webhook их не меняет. Через env управляются только отдельные Haiku-стадии и gate'ы
(`BUYER_STAGE1_ENABLED`, `BUYER_GATE_ENABLED`, `TRAFFIC_*`, `PROVIDER_*`).

## Общая схема

```mermaid
flowchart LR
    A["Keyword filter<br/>PASS"] --> B["Stage 1<br/>micro-LLM YES/NO"]
    B -->|YES| C["Extractor<br/>structured LLM"]
    B -->|NO| Z["not a lead"]
    C -->|"is_lead=true"| D["Judge<br/>independent LLM"]
    C -->|"is_lead=false"| Z
    D -->|"REAL_*"| OK["confirmed lead"]
    D -->|"MISTAKE"| Z
```

Это схема provider / traffic / crypto cards. **Buyer** отличается:
внутренний Stage 1 стоит перед extractor'ом, а второй (Haiku) Stage 1 — после него,
перед judge, плюс после judge идут certainty gate и merchant gate. Подробнее в разделе «Buyer pipeline».

## LLM-провайдеры

### `LLMClient` (универсальный враппер)

**Файл:** [glossary_builder/llm.py](../glossary_builder/llm.py)

Поддерживает три бэкенда: `anthropic` (SDK `anthropic`), `openai` (SDK `openai`) и `ollama`
(OpenAI-совместимый, `OLLAMA_BASE_URL`). Отдельного провайдера «openrouter» нет: OpenRouter — это
бэкенд `openai` с `base_url=https://openrouter.ai/api/v1`. Этот URL задаёт либо фабрика клиента
в конфиге (`make_provider_llm_client`), либо env `OPENAI_BASE_URL`, который читает сам openai SDK.

Выбор бэкенда ([llm.py:163](../glossary_builder/llm.py#L163)):
1. `OLLAMA_BASE_URL` задан → `ollama` (приоритетнее `GLOSSARY_PROVIDER`)
2. `GLOSSARY_PROVIDER=anthropic|openai` → он
3. `GLOSSARY_PROVIDER` пуст или `auto`: есть `ANTHROPIC_API_KEY` → `anthropic`, иначе `OPENAI_API_KEY` → `openai`
4. Иначе (в том числе любое другое значение `GLOSSARY_PROVIDER`, например `ollama` без `OLLAMA_BASE_URL`) → `LLMConfigError`

Выбор модели ([llm.py:183](../glossary_builder/llm.py#L183)): **env `GLOSSARY_MODEL` имеет приоритет над
`LLMConfig.model`**, даже если модель передана в конфиг явно (так, `PSP_PROVIDERS_MODEL` и модель в
`MerchantGateConfig` игнорируются при заданном `GLOSSARY_MODEL`). Если `GLOSSARY_MODEL` не задан,
берётся `LLMConfig.model`, по умолчанию `claude-sonnet-4-5`. Если результат равен этому значению, а
бэкенд `openai`, подставляется `gpt-4o-mini`. Модель, присвоенная клиенту после создания
(`client.model = ...`), побеждает всё остальное, так делают `BUYER_EXTRACTOR_MODEL` и `PROVIDER_*_MODEL`.

Публичный API: `complete(system, user)` и `complete_json(system, user)`. Вызов повторяется до
`max_retries=3` раз с паузами 1 / 2 / 4 с; после этого бросается `LLMError`.

### `AnthropicLLMClient` / `make_anthropic_llm(model)`

Тот же файл. Всегда идёт в Anthropic API и игнорирует выбор бэкенда по env. При ошибках
400 (spend limit) и 429 (rate limit) клиент **навсегда** (до рестарта) переключается на ту же модель
через OpenRouter (`OPENROUTER_API_KEY`, иначе `OPENAI_API_KEY`; ID модели берётся из `_ANTHROPIC_TO_OPENROUTER`).
Используется для: buyer Stage 1 (Haiku) и buyer certainty gate, Haiku-стадий provider (через `AnthropicChainLLM`),
Haiku-extractor'а traffic и traffic gate'ов.

### Прямой HTTP к OpenRouter (без `LLMClient`)

Traffic, Crypto Cards, Casino и IBAN вызывают OpenRouter напрямую через `httpx`
(`POST https://openrouter.ai/api/v1/chat/completions`, таймаут 60 с, **без ретраев**), со своим ключом:

| Пайплайн | Ключ |
|----------|------|
| Traffic | `TRAFFIC_OPENROUTER_API_KEY` |
| Crypto Cards | `CRYPTO_CARDS_OPENROUTER_API_KEY` |
| Casino | `CASINO_PLATFORMS_API_KEY` |
| IBAN | `IBAN_LEADS_OPENROUTER_API_KEY` |

Объект `llm`, который webhook передаёт в `classify_traffic_message` и `classify_crypto_cards_message`,
в рабочих вызовах не используется (все стадии идут через `httpx`). Без ключа Traffic/Crypto Cards не падают,
а молча ничего не находят: Stage 1 даёт fail-open YES, extractor возвращает `_error`, сообщение не лид.
У Casino и IBAN `RuntimeError` из-за отсутствия ключа ловится внутри `_call_openrouter` и сворачивается в `_error`,
то есть тоже «не лид» (в логе ошибка).

Модель, если env не задан, везде одна: `GLOSSARY_MODEL`, иначе `openai/gpt-4.1-nano`.

## Детали по пайплайнам

---

### Buyer pipeline

**Файлы:**
- [glossary_builder/single_classifier.py](../glossary_builder/single_classifier.py) — точка входа `classify_single_message`
- [glossary_builder/lead_extraction.py](../glossary_builder/lead_extraction.py) — `LeadExtractor`
- [glossary_builder/lead_prompt_versions.py](../glossary_builder/lead_prompt_versions.py) — версии lead-промпта
- [glossary_builder/rag.py](../glossary_builder/rag.py) — RAG few-shot
- [glossary_builder/cli.py](../glossary_builder/cli.py) — `JUDGE_PROMPTS_BY_VERSION`
- [glossary_builder/buyer_codebook.py](../glossary_builder/buyer_codebook.py) — кодбук судьи (правила B1–B26, gate G1–G6), см. «Judge `codebook_v1`» ниже
- [merchant_classifier.py](../merchant_classifier.py), [buyer_anti_filter.py](../buyer_anti_filter.py)

`FusionExtractor` ([glossary_builder/fusion.py](../glossary_builder/fusion.py)) в runtime не используется:
`classify_single_message` создаёт `LeadExtractor` без `fusion_config`.

**Версии промптов.** Версия берётся из `BUYER_PROMPT_VERSION` (по умолчанию **`bp-v4`**) и должна быть и в
`BY_VERSION` (lead-промпт), и в `JUDGE_PROMPTS_BY_VERSION` (judge-промпт), иначе startup падает с `RuntimeError`.
Доступно: lead — `v3, v5, v6, v5-multilang, v5-short, v5-01-short, bp-v1, bp-v3, bp-v4`;
judge — `v1, v2, bp-v1, bp-v3, bp-v4`.

**Порядок стадий** для одного сообщения:

1. **Anti-filter** ([webhook.py:1308](../webhook.py#L1308), `BUYER_ANTI_FILTER_ENABLED`, по умолчанию `true`) — есть
   стоп-слово из `data/buyer_stopwords.json` **и** нет ни одного термина глоссария → LLM не вызывается, строится
   синтетический результат «не лид» (`lead_type="none"`). Он всё равно проходит persist и каскад.
2. **Lexical pre-filter** (`intent_filter.pre_filter`, `pre_filter_enabled=True`) — нет термина и нет intent-сигнала
   → не лид без LLM. Если глоссарий пуст или не загрузился, pre-filter отключается и все сообщения идут дальше.
3. **Внутренний Stage 1** (в `LeadExtractor.extract_one`, `stage1_enabled=True`) — YES/NO, `_STAGE1_SYSTEM`,
   выполняется **на клиенте extractor'а** (`BUYER_EXTRACTOR_MODEL` / `GLOSSARY_MODEL`). NO → не лид.
   Ошибка вызова или нестандартный ответ → fail-open (идём дальше). Ответ NO распознаётся только по точным вариантам `NO/No/no(.)`.
4. **Extractor** (`complete_json`, `max_tokens=500`):
   - **Glossary injection** — до 12 совпавших терминов (`max_glossary_entries_per_call`, substring по surface forms)
     с определениями в промпте.
   - **Few-shot RAG** — `RagIndex.query`: k=2 ближайших LEAD + k=2 NOT_LEAD из ChromaDB (`RagConfig.k=2`),
     embeddings `perplexity/pplx-embed-v1-0.6b` через OpenRouter (ключ `OPENAI_API_KEY`). Сбой RAG → warning,
     extractor работает без примеров.
   - **Контекст** — см. «Контекст сообщений» ниже.
   - **Group context** и **bio автора** — доп. блоки, которые webhook собирает перед вызовом
     (`BUYER_GROUP_CONTEXT_ENABLED`, `BUYER_BIO_CONTEXT_ENABLED`, оба по умолчанию `true`).
   - Ошибка → `is_lead=False`, `rationale="[extraction failed: ...]"`, дальше не идём.
5. **Haiku Stage 1** (`BUYER_STAGE1_ENABLED`, по умолчанию `true`, модель `BUYER_STAGE1_MODEL`, по умолчанию
   `claude-haiku-5-5`, Anthropic) — запускается **только если extractor сказал `is_lead=true`**. NO →
   `is_lead=False`, `rationale="[rejected by stage1 micro-LLM]"`. Здесь **нет fail-open**: исключение не ловится в
   `classify_single_message`, и тогда buyer-результата для этого сообщения нет (webhook собирает пайплайны через
   `return_exceptions=True`, поэтому остальные пайплайны не страдают, но buyer-запись и каскад пропускаются).
6. **Judge** (`_run_judge`, `max_tokens=250`; при `BUYER_JUDGE_PROMPT=codebook_v1` промпт из кодбука, см. ниже) — получает claim extractor'а и текст (обрезан до 500 символов).
   Если задан `JUDGE_MODEL`, judge идёт на отдельном клиенте, который не затрагивает модель extractor'а;
   иначе используется клиент extractor'а. Выдаёт:
   - `verdict`: `REAL_LEAD` / `MISTAKE`; любое другое значение или ошибка вызова → `REVIEW`
     (при ошибке `judge_reason="judge call failed: ..."`)
   - `reason` — пояснение
   - `uncertainty_reason` — одна из 9 категорий (`ambiguous_role`, `mixed_psp_and_traffic`, `proxy_or_forwarded`,
     `crypto_psp_boundary`, `advice_form_real_need`, `jargon_reinterpretation`, `implicit_vertical`,
     `multi_intent_contains_psp`, `partial_override_context`), иначе `None`

   `MISTAKE` от judge **не меняет** `is_lead`: поле остаётся тем, что вернул extractor. Решение «лид / не лид»
   принимается по паре `is_lead` + `verdict` (webhook считает лидом `is_lead and verdict != "MISTAKE"`).
7. **Certainty gate** (`BUYER_GATE_ENABLED`, по умолчанию `true`, модель `BUYER_GATE_MODEL`, по умолчанию
   `claude-haiku-5-5`, Anthropic) — только при `verdict == REAL_LEAD`. Возвращает `certainty` `CERTAIN`/`UNCERTAIN`
   и `gate_uncertainty_reason` (`no_explicit_payment_term`, `traffic_not_payments`, `proxy_request`, `survey_question`).
   Любая ошибка gate → `CERTAIN` (fail-open, лид не теряется). Без флага `certainty=NULL`.
8. **Merchant gate** ([merchant_classifier.py](../merchant_classifier.py), вызывается из webhook, флага env нет, работает
   всегда) — только при `is_lead and verdict == REAL_LEAD`. Сначала keyword-fast-path (~25 фраз вроде «ищем мерчей»,
   «ищу трафик», «субэквайер») → `aggregator` без LLM. Иначе LLM-классификация в `direct_merchant` / `aggregator`;
   `direct_merchant` → `is_merchant=true`. Любая ошибка или неожиданный ответ → `direct_merchant` (`true`).
   Модель в коде: `anthropic/claude-haiku-4.5` (через `LLMClient`, см. примечание про `GLOSSARY_MODEL` выше).
   `is_lead` и `verdict` не меняет.

Извлекаемые поля (→ `LeadDecision`):
- `is_lead`, `confidence` (float 0–1), `lead_type` (seeking_psp / seeking_method / seeking_acquiring / seeking_other)
- `intent` (buying / comparing / researching / complaining / other)
- `interest_level` (high / medium / low)
- `vertical[]`, `geo[]`, `payment_methods_mentioned[]`
- `evidence_quote`, `rationale`

**Judge-промпт:** `JUDGE_PROMPTS_BY_VERSION[BUYER_PROMPT_VERSION]` в [glossary_builder/cli.py:788](../glossary_builder/cli.py#L788).

**Judge `codebook_v1`** (опционально, `BUYER_JUDGE_PROMPT=codebook_v1`, по умолчанию `legacy`; любое другое значение → `legacy`;
откат: убрать переменную; extractor и `BUYER_PROMPT_VERSION` не затрагиваются). Промпт генерируется из
[buyer_codebook.py](../glossary_builder/buyer_codebook.py) (`RULES`; CLI `python -m glossary_builder.buyer_codebook prompt|gate|csv|md`),
функция `_run_judge_codebook()` в [single_classifier.py](../glossary_builder/single_classifier.py); при этом флаге `judge_system` из
`JUDGE_PROMPTS_BY_VERSION` игнорируется. Режим пишется в стартовый лог webhook.
- Ответ: `verdict` (`REAL_LEAD` / `MISTAKE`), `reason`, `uncertainty_reason` (те же 9 категорий, имена не менялись), `rules[]` (решающие id,
  первый главный). `judge_reason` хранится как `[bb1] B23, B1: reason`. Схема БД и потребители не меняются.
- Версия 0 кодбука — перенос `bp-v4` без изменений (B1–B20). Версия 1 — решения Антона по неделе W48: B21 (мерчант со своим объёмом ищет
  провайдеров — лид), B22 (провайдер ищет мерчантов/объём — не покупатель), B23 (короткий прямой запрос PSP — лид), B24 (нет ни предмета, ни
  стороны — не лид), B25 (граница с трафиком: «решение на гео», Intent, UPI, квази — платёжные термины), B26 (бизнес-кошельки, «залив с гарантом»,
  карж — не лид). Сняты B18 («MB» в платёжных чатах = media buyer) и B20 (судья не получает контекст группы). Добавлен явный приоритет:
  правила «всегда MISTAKE» проверяются раньше правил «всегда REAL_LEAD». Конфликты и их решения — `KNOWN_CONFLICTS`.
- Gate не меняется: работает прежний `_GATE_V5_SYSTEM`. Правила G1–G5 в кодбуке — его перенос, G6 (П8 Антона про UNCERTAIN) добавлен, но не
  подключён: на регрессии он помечал больше настоящих лидов и не ловил больше мусора ([tools/buyer_eval/gate_regression.py](../tools/buyer_eval/gate_regression.py)).
- Eval:
  - [tools/buyer_eval/judge_parity.py](../tools/buyer_eval/judge_parity.py) — боевой `eval_pipeline.py` на подвыборке старого датасета, оба
    судьи на одном выходе extractor'а. Паритет v0 с `bp-v4` — 90–93% вердиктов (судья чувствителен к любой переформулировке; повторный вызов
    одного промпта даёт 0 расхождений). На hold-out 200 строк (разметка по кодбуку двумя Haiku + ревью спорных): F1 87.3% → 90.8%.
  - [tools/week_replay/judge_replay.py](../tools/week_replay/judge_replay.py) — прогон только судей по прод-неделе: берёт выходы extractor'а,
    которые прод записал в `classified_messages_dirty`, и вызывает новых судей (buyer `codebook_v1`, provider `codebook_v4`, traffic
    `codebook_v1`), в БД не пишет. Неделя 23–27.11 (1 022 решения, около $2) против ручной разметки Антона (204 строки, приоритет у его документа):
    buyer верно 34 из 40 против 25 у прода (исправил 13, сломал 4), provider 40 из 50 против 16 (32 / 8), traffic 88 из 110 против 81 (17 / 10).
    По всей неделе новый судья снимает 42 из 118 прод-лидов buyer (11 уникальных текстов), 99 из 294 provider и 44 из 431 traffic.
    Строки `crypto_buyer` в сравнение не входят: их `REAL_LEAD` ставит каскад, а не судья buyer. Прод хранит только лиды provider и traffic,
    поэтому видно, что новые судьи отсекают, но не кого они бы спасли.

---

### Provider pipeline

**Файлы:**
- [PSP_providers_glossary_builder/provider_classifier.py](../PSP_providers_glossary_builder/provider_classifier.py)
- [PSP_providers_glossary_builder/provider_prompt.py](../PSP_providers_glossary_builder/provider_prompt.py)
- [PSP_providers_glossary_builder/provider_decision.py](../PSP_providers_glossary_builder/provider_decision.py)
- [PSP_providers_glossary_builder/provider_judge_codebook.py](../PSP_providers_glossary_builder/provider_judge_codebook.py)

Порядок: lexical pre-filter → Stage 1 → extractor → judge.

**Stage 1:** micro-LLM YES/NO — «Is this a seller?»
- Промпт: `_PROVIDER_STAGE1_SYSTEM`, `max_tokens=10`. Ответ считается YES, если в нём есть подстрока `yes` (без учёта регистра)
- NO → short-circuit, `is_provider=False`
- Ошибка вызова → fail-open (идём в extractor)
- Модель: клиент из `PROVIDER_STAGE1_MODEL`; если не задан, общий клиент провайдера (`PSP_PROVIDERS_MODEL`)

**Extractor:** полный LLM-вызов с glossary injection (`complete_json`, `max_tokens=500`)
- Промпт: `_PROVIDER_SYSTEM_TEMPLATE` + `PROVIDER_DEFINITION`
- Glossary injection: до 12 терминов из `provider_glossary.db`. RAG для provider в runtime **не подключён**
  (webhook создаёт `ProviderExtractor` без `rag_index`)
- Context: используется то, что пришло в запросе (см. «Контекст сообщений»)
- Ошибка или не-JSON ответ → `is_provider=False`, `rationale="[extraction failed: ...]"`

Извлекаемые поля (→ `ProviderDecision`):
- `is_provider`, `confidence` (float 0–1)
- `geo[]`, `methods[]`, `vertical[]`
- `company`, `position` (должность автора; сохраняются, только если `is_provider=True`)
- `evidence_quote`, `rationale`

**Judge** (`cfg.judge_enabled=True`, запускается только при `is_provider=True`). Два режима, выбор через
`PROVIDER_JUDGE_PROMPT` (`legacy` по умолчанию, `codebook`, `codebook_v4`; любое другое значение → warning и `legacy`).
`codebook_v4` — тот же контракт, что у `codebook` (таблица ниже), но промпт генерируется из
[provider_codebook.py](../PSP_providers_glossary_builder/provider_codebook.py) (`RULES`), судья возвращает id решающих правил, и
`judge_reason` хранится как `[cb4] 17, 10: reason`. На проде (2026-12-02) стоит `codebook`.

*legacy* — `_run_provider_judge()`, промпт `_PROVIDER_JUDGE_SYSTEM`, `max_tokens=200`:
- `verdict`: `REAL_PROVIDER` / `MISTAKE`. Любое другое значение в ответе **превращается в `REAL_PROVIDER`**;
  `REVIEW` ставится только при исключении (`judge_reason="judge call failed: ..."`)
- `certainty` не заполняется
- Модель: клиент из `PROVIDER_JUDGE_MODEL`; если не задан, общий клиент провайдера

*codebook* — `_run_provider_judge_codebook()`, промпт из [provider_judge_codebook.py](../PSP_providers_glossary_builder/provider_judge_codebook.py),
ответ `LEAD` / `UNCERTAIN` / `NOT_LEAD`:

| Ответ судьи | `verdict` | `certainty` | `gate_uncertainty_reason` |
|-------------|-----------|-------------|---------------------------|
| `LEAD` | `REAL_PROVIDER` | `CERTAIN` | — |
| `UNCERTAIN` | `REAL_PROVIDER` | `UNCERTAIN` | `judge_uncertain` |
| `NOT_LEAD` | `MISTAKE` | — | — |
| сбой / неизвестный ответ | `REAL_PROVIDER` | `UNCERTAIN` | `gate_api_error` |

Колонки `certainty` и `gate_uncertainty_reason` есть в `classified_messages_dirty`. `MISTAKE` в БД не пишется.

**Haiku через Anthropic API (опционально, по этапам):** `PROVIDER_STAGE1_ANTHROPIC_MODEL`,
`PROVIDER_EXTRACTOR_ANTHROPIC_MODEL`, `PROVIDER_JUDGE_ANTHROPIC_MODEL` (например `claude-haiku-5-5`, нужен `ANTHROPIC_API_KEY`;
если ключа нет, этап остаётся на прежней модели с warning). Цепочка `AnthropicChainLLM` (`max_retries=2`):
1. `AnthropicLLMClient`; при 400/429 он сам переключается на ту же Haiku через OpenRouter (`OPENROUTER_API_KEY` / `OPENAI_API_KEY`)
2. при любой другой ошибке отвечает прежний клиент этапа (Stage 1: `PROVIDER_STAGE1_MODEL` либо общий клиент;
   extractor: общий клиент; judge: `PROVIDER_JUDGE_MODEL` либо общий клиент), так что лид не теряется

Без флага этап не меняется. Текущие модели и счётчики основного/запасного вызова: стартовый лог и `/debug`.

---

### Traffic pipeline

**Файлы:**
- [Traffic_glossary_builder/traffic_classifier.py](../Traffic_glossary_builder/traffic_classifier.py)
- [Traffic_glossary_builder/traffic_prompt.py](../Traffic_glossary_builder/traffic_prompt.py)
- [Traffic_glossary_builder/traffic_decision.py](../Traffic_glossary_builder/traffic_decision.py)
- [Traffic_glossary_builder/traffic_type.py](../Traffic_glossary_builder/traffic_type.py)

Порядок: длина ≥ 20 и автор не в `excluded_authors` → lexical pre-filter → Stage 1 → extractor → traffic_type →
judge → alignment → certainty gate → merchant gate. Контекст сообщений **не используется**
(аргумент `context` зарезервирован, в промпты не попадает); extractor видит автора, текст и найденные термины глоссария.

**Stage 1:** micro-LLM YES/NO — «Is this a traffic message?»
- Промпт: `_TRAFFIC_STAGE1_SYSTEM`, `max_tokens=10`. Ответ считается NO, если в нём есть подстрока `NO` (без учёта регистра)
- Ошибка вызова → fail-open (YES)
- Модель: `TRAFFIC_STAGE1_MODEL`

**Extractor:** structured extraction (`max_tokens=600`)
- Промпт: `_TRAFFIC_SYSTEM_TEMPLATE` + `TRAFFIC_DEFINITION`
- Различает два типа: `traffic_provider` (продавец) и `seeking_traffic` (покупатель)
- Модель: если задан `TRAFFIC_EXTRACTOR_ANTHROPIC_MODEL`, то сначала он (Anthropic, при 400/429 тот же через OpenRouter);
  если и он упал, то `TRAFFIC_EXTRACTOR_MODEL`. Если Haiku не задан, то сразу `TRAFFIC_EXTRACTOR_MODEL`
- Ошибка (в том числе после всех fallback'ов) → `is_lead=False`, `rationale="[full_llm_error: ...]"`

Извлекаемые поля (→ `TrafficDecision`):
- `is_lead`, `lead_type` (traffic_provider / seeking_traffic), `confidence` (high/medium/low)
- `vertical[]`, `traffic_source[]`, `geo[]`, `pricing_model[]`
- `evidence_quote`, `rationale`
- `traffic_type[]` — что продаёт/ищет автор: `live_traffic` / `database` / `infra` / `unclear` / `none`
  (включается `TRAFFIC_TYPE_MODE`, см. ниже)

**traffic_type** ([traffic_type.py](../Traffic_glossary_builder/traffic_type.py)): поле экстрактора по кодбуку
v1.1 (`impovements/old_improvements/seeking_traffic/traffic_type/gold/codebook_tt_v1.md`). Блок с правилами вставляется в промпт
экстрактора, отдельного вызова LLM нет. Список нормализуется (неизвестные значения отбрасываются) и сворачивается
по политике P2 в порядке: есть `none` → `none`; только `unclear` → `unclear`; есть `live_traffic` → `live_traffic`
(сообщение остаётся в живой ленте, даже смесь с БД/инфрой); иначе `database` > `infra`. Пустой список означает «нет аннотации».
В режиме `enforce` сообщения, где предлагаются **только** БД или **только** инфра (свёрнутое значение `database`/`infra`),
не лиды: `is_lead=False`, `verdict=MISTAKE`, судья не вызывается, в БД ничего не пишется (`_persist_traffic` пишет только TRAFFIC_*).
`unclear` и `none` решение не меняют. Отсутствующая или невалидная аннотация ничего не отсекает (fail-open).
- `TRAFFIC_TYPE_MODE`: `off` (по умолчанию, промпт экстрактора не меняется; любое неизвестное значение тоже `off`) /
  `shadow` (аннотирует и логирует `[traffic_type] would_drop`, ничего не отсекает) / `enforce`. Откат: вернуть `off`.
- Поля в `TrafficDecision`: `traffic_type_list` (список), `traffic_type` (свёрнутое значение). В БД не пишутся.

**Judge** (`judge_enabled=True`, запускается только если extractor вернул `is_lead=true`): `verdict` TRAFFIC_PROVIDER /
TRAFFIC_LEAD / MISTAKE, `judge_reason`.
- Промпт: `_TRAFFIC_JUDGE_SYSTEM`, `max_tokens=200`. Judge видит текст, автора и `is_lead` / `lead_type` / `rationale` extractor'а
- Модель: `TRAFFIC_JUDGE_MODEL`
- Ошибка judge → verdict берётся из `lead_type` extractor'а (`judge_reason="[judge_error: using extractor result]"`). `REVIEW` в traffic нет.

**Judge `codebook_v1`** (опционально, `TRAFFIC_JUDGE_PROMPT=codebook_v1`, по умолчанию `legacy`; любое другое значение → `legacy`;
откат: убрать переменную). Промпт и список правил генерируются из единого источника
[traffic_codebook.py](../Traffic_glossary_builder/traffic_codebook.py) (`RULES`, 24 правила T1–T24; CLI
`python -m Traffic_glossary_builder.traffic_codebook prompt|extractor|csv|md`). Функция `_run_judge_codebook()` в
[traffic_classifier.py](../Traffic_glossary_builder/traffic_classifier.py).
- Ответ судьи: `SELLER` / `BUYER` / `UNCERTAIN` / `NOT_LEAD`, `role`, `uncertainty_reason`, `rules[]` (только решающие id), `reason`.
  `judge_reason` хранится как `[tb1] T4, T1: reason`.
- Семантика: `NOT_LEAD` → `MISTAKE`, финальный (resolver его не оживляет). Сторона берётся у судьи. `UNCERTAIN` → лид остаётся с
  `certainty=UNCERTAIN` и `gate_uncertainty_reason`. `SELLER`/`BUYER` → дальше работает gate как раньше.
- Модель: `TRAFFIC_JUDGE_ANTHROPIC_MODEL` (опционально, при сбое → `TRAFFIC_JUDGE_MODEL` через OpenRouter), `max_tokens=400`.
- Ключевые правила (решения Антона от 28.11): T1 медиабаинг — профессия, а не сторона; T3 фильтр вертикали (iGaming и forex, nutra/e-com/B2B/фриланс — не лид);
  T10 клоакинг и инфраструктура, T11 базы данных — не лиды; T17 голый бренд или «ищем партнёров, гемблинг» без объекта — не лид;
  T21 смесь трафика с аккаунтами/базами/платежами → `UNCERTAIN`.
- Eval: [tools/traffic_eval/run_eval.py](../tools/traffic_eval/run_eval.py) — вызывает боевую функцию, кэширует Stage1/extractor/gate по тексту,
  сравнивает варианты судьи. Эталон `gold_v2` (260 строк) лежит в `impovements/` (в git не входит).
- Результат на `gold_v2` (260 строк): совпало с эталоном 227 против 196 у `legacy`; мусор прошёл как CERTAIN 5 против 24;
  потеряно настоящих лидов 12 против 8. Остаются ошибки стороны на случаях из П4 Антона и жёсткий T11 на «#selling … traffic».

**Verdict alignment check:** `lead_type` extractor'а должен соответствовать verdict judge'а
(`traffic_provider` ↔ `TRAFFIC_PROVIDER`, `seeking_traffic` ↔ `TRAFFIC_LEAD`). При расхождении (в том числе когда judge вернул `MISTAKE`):
- gate выключен → `is_lead=False`, `verdict=MISTAKE`
- gate включён → решает resolver (модель `TRAFFIC_GATE_RESOLVER_MODEL`): `not_lead` → `MISTAKE`; иначе лид остаётся
  (роль берётся из ответа resolver'а, если она ясна), `certainty=CERTAIN` при `label=lead` с ясной ролью, иначе `UNCERTAIN`
  (`role_unclear` или причина из ответа). Ошибка resolver'а → лид сохраняется как `UNCERTAIN / gate_api_error`

**Опциональные gate'ы (все выключены по умолчанию, Haiku/Sonnet через Anthropic, ключ `ANTHROPIC_API_KEY`):**
- `TRAFFIC_GATE_ENABLED` (значения `1`/`true`/`yes`/`on`) — certainty gate. Модель `TRAFFIC_GATE_MODEL` (по умолчанию
  `claude-haiku-5-5`) проверяет подтверждённые лиды (extractor и judge согласны): `label=lead` → `CERTAIN`, иначе `UNCERTAIN`
  с причиной (`type_unspecified`, `infra`, `ad_vs_payment`, `offer_no_context`, `sms`, `other`; при `not_lead` без причины
  `gate_not_lead`). Расхождения extractor/judge разрешает `TRAFFIC_GATE_RESOLVER_MODEL` (по умолчанию `claude-sonnet-5-5`, см. выше).
  Ошибка gate → `UNCERTAIN / gate_api_error` (fail-safe: оператор видит лид, автоматически он никуда не уходит).
  Промпт: [traffic_gate_prompt.py](../Traffic_glossary_builder/traffic_gate_prompt.py). Без флага `certainty=NULL`.
- `TRAFFIC_MERCHANT_GATE_ENABLED` — `is_merchant` только для `TRAFFIC_LEAD` с `lead_type=seeking_traffic`
  (`TRAFFIC_MERCHANT_GATE_MODEL`, по умолчанию `claude-haiku-5-5`). `true` только если автор явно называет себя владельцем / прямым
  рекламодателем. Ошибка или неверный ответ → `is_merchant=NULL`. Промпт: [traffic_merchant_prompt.py](../Traffic_glossary_builder/traffic_merchant_prompt.py).
  Без флага `is_merchant=NULL`. Не меняет `is_lead` / `verdict` / `certainty`.

---

### Crypto Cards pipeline

**Файлы:**
- [Crypto_cards_glossary_builder/crypto_cards_classifier.py](../Crypto_cards_glossary_builder/crypto_cards_classifier.py)
- [Crypto_cards_glossary_builder/crypto_cards_prompt.py](../Crypto_cards_glossary_builder/crypto_cards_prompt.py)
- [Crypto_cards_glossary_builder/crypto_cards_decision.py](../Crypto_cards_glossary_builder/crypto_cards_decision.py)

Использует нумерацию Stage 1 / Stage 3 / Stage 4 (Stage 2 — keyword filter). Порядок: длина ≥ 20 и автор не в
`excluded_authors` → lexical pre-filter → Stage 1 → Stage 3 → Stage 4. Контекст сообщений не принимается.

**Stage 1:** micro-LLM YES/NO
- Промпт: `_CRYPTO_CARDS_STAGE1_SYSTEM`, `max_tokens=10`. NO распознаётся по подстроке `NO`
- Ошибка вызова → fail-open (YES)
- Модель: `CRYPTO_CARDS_STAGE1_MODEL`

**Stage 3 (Extractor):** role-play LLM (`max_tokens=400`, `response_format=json_object`)
- Промпт: `_CRYPTO_CARDS_STAGE3_SYSTEM` + `_CRYPTO_CARDS_STAGE3_USER`
- Различает: `card_seeker` и `card_provider`
- Собственной env-переменной для модели нет: используется `GLOSSARY_MODEL`, иначе `openai/gpt-4.1-nano`
- `confidence` имеет разную семантику:
  - card_seeker → `warmth` (насколько горячий лид)
  - card_provider → `overlap` (насколько прямой конкурент)
- Ошибка → `is_lead=False`, `rationale="[stage3_error: ...]"`; пустой `lead_type` → не лид

Извлекаемые поля (→ `CryptoCardsDecision`):
- `is_lead`, `lead_type`, `confidence` (high/medium/low)
- `evidence_quote`, `rationale`
- Нет `geo` в v1

**Stage 4 (Judge)** (`judge_enabled=True`):
- Промпт: `_CRYPTO_CARDS_STAGE4_SYSTEM` + `_CRYPTO_CARDS_STAGE4_USER`, `max_tokens=200`
- `verdict`: REAL_CARD_SEEKER / REAL_CARD_PROVIDER / MISTAKE
- `notes`: пояснение для BD-команды (пишется в `client_ready_leads.notes`)
- **Verdict alignment check:** `lead_type` Stage 3 должен соответствовать verdict Stage 4
  (`card_seeker` ↔ `REAL_CARD_SEEKER`, `card_provider` ↔ `REAL_CARD_PROVIDER`). При расхождении → `is_lead=False`, `verdict=MISTAKE`
- Ошибка judge → verdict берётся из `lead_type` Stage 3 (`notes="[stage4_error: using stage3 result]"`)
- Модель: `CRYPTO_CARDS_JUDGE_MODEL`

---

### Cascade: Crypto Buyer

**Файлы:**
- [glossary_builder_crypto_buyers/crypto_buyer_classifier.py](../glossary_builder_crypto_buyers/crypto_buyer_classifier.py) (текущий, используется webhook'ом)
- [Crypto_buyers_classifier/crypto_buyer_classifier.py](../Crypto_buyers_classifier/crypto_buyer_classifier.py) (старый, keyword-based, не используется)

Текущая реализация использует форк `LeadExtractor` с другим глоссарием
(`data/output/crypto_glossary/glossary_primary_sense_only.json`), lead-промптом `v1-crypto` и judge-промптом `v1`.
Без RAG, без контекста (`extract_one(message, [])`), `LLMClient` по общим правилам (`GLOSSARY_MODEL`).

Pipeline: lexical pre-filter (`intent_filter_crypto_buyers`) → внутренний Stage 1 (в `LeadExtractor`, `stage1_enabled=True`, fail-open) →
extractor → **отдельный judge** `_run_judge()` в `crypto_buyer_classifier.py` (не внутри `LeadExtractor`; `max_tokens=200`).
Judge возвращает `REAL_LEAD` / `MISTAKE`, при неизвестном ответе или ошибке `REVIEW`. Положительным результатом считается
только `REAL_LEAD`: тогда **обновляется** (`UPDATE`) строка buyer-пайплайна в `classified_messages_dirty` по `source_lead_id`
(`lead_type='crypto_buyer'`, `verdict='REAL_LEAD'`, поля asset / network / pay_asset / pay_method / amount / min / max / company).
Новой строки и записи в `client_ready_leads` нет. Всё остальное, включая `REVIEW`, возвращает `False` и каскад идёт дальше.

---

### Cascade: Casino

**Файл:** [Casino_platforms_classifier/casino_classifier.py](../Casino_platforms_classifier/casino_classifier.py)

Keyword-фильтр (regex, достаточно одного совпадения) и два LLM-вызова через OpenRouter (`CASINO_PLATFORMS_API_KEY`):
1. LLM verification (`GLOSSARY_MODEL`, по умолчанию `openai/gpt-4.1-nano`, `max_tokens=200`) → `is_lead` должен быть `true`
2. LLM field extraction (`JUDGE_MODEL`, по умолчанию `openai/gpt-4.1-mini`, `max_tokens=400`) → `verdict` (`REAL_LEAD` / `MISTAKE`) + geo, platform, vertical, notes

Любая ошибка вызова → `False` (каскад идёт к IBAN). Положительный результат пишется в `client_ready_leads` (`lead_type='seeking_casino_platform'`).
Без author-context — каждое сообщение классифицируется независимо.

---

### Cascade: IBAN

**Файл:** [IBAN_classifier/iban_lead_classifier.py](../IBAN_classifier/iban_lead_classifier.py)

Порядок:
1. Context: если есть username, подгружает до 10 (`_MAX_CONTEXT_MESSAGES`) предыдущих текстов этого автора из `client_ready_leads`
   (то есть только тех сообщений, что уже стали лидами, а не любых). Текущее сообщение и контекст склеиваются, итог обрезается до 3000 символов
2. Stop-words (regex) на склеенном тексте → при совпадении `False`
3. Keyword filter (regex) на склеенном тексте → 0 совпадений → `False`
4. LLM verification (`GLOSSARY_MODEL`, по умолчанию `openai/gpt-4.1-nano`, `max_tokens=200`) → `is_buyer` должен быть `true`
5. LLM field extraction (`JUDGE_MODEL`, по умолчанию `google/gemini-3.1-flash-lite`, `max_tokens=500`) → поле `judged_as` должно быть `buyer`;
   извлекает vertical, currencies, current_provider, company, notes

Ключ: `IBAN_LEADS_OPENROUTER_API_KEY`. Любая ошибка вызова → `False`. В `client_ready_leads` пишется только оригинальное сообщение
(без контекста), `lead_type='seeking_iban'`.

---

## Контекст сообщений

Webhook пробрасывает поле `context` из запроса в классификаторы **как есть**, не обрезая по количеству.
Числа «5 до + 1 после» (buyer, `LeadExtractionConfig.context_messages_before/after`) и «3 до» (provider,
`ProviderExtractionConfig`) работают только в offline-пакетной обработке (`extract_batch`); в runtime
размер окна определяет тот, кто шлёт запрос. В промпт каждое сообщение контекста попадает обрезанным до 200 символов.

| Пайплайн | Контекст в runtime |
|----------|--------------------|
| Buyer | `context` из запроса (в extractor; judge контекст не получает) + group context + bio |
| Provider | `context` из запроса (в extractor) |
| Traffic | не используется |
| Crypto Cards | не принимается |
| Crypto Buyer | нет (передаётся пустой список) |
| Casino | нет |
| IBAN | до 10 прошлых текстов автора из `client_ready_leads`, не более 3000 символов |

## Сводная таблица

| | Buyer | Provider | Traffic | Crypto Cards | Crypto Buyer | Casino | IBAN |
|---|---|---|---|---|---|---|---|
| Keyword / pre-filter | `intent_filter` + anti-filter | `intent_filter_psp_providers` | `intent_filter_traffic` | `intent_filter_crypto_cards` | `intent_filter_crypto_buyers` | regex | stop-words + regex |
| Stage1 | Да, два: внутренний (до extractor, fail-open) и Haiku (после extractor, без fail-open) | Да (fail-open) | Да (fail-open) | Да (fail-open) | Да, внутренний в `LeadExtractor` (fail-open) | Нет | Нет |
| Extractor | `LeadExtractor` + RAG + glossary injection | Structured + glossary (без RAG) | Structured (+ `traffic_type`) | Role-play (Stage 3) | `LeadExtractor` (без RAG) | LLM verify | LLM verify |
| Judge | Отдельный LLM-вызов | Отдельный (`legacy` / `codebook`) | Отдельный | Отдельный (Stage 4) | Отдельный (`_run_judge` в классификаторе) | LLM extract | LLM extract |
| Gate'ы после judge | certainty (Haiku) + merchant | codebook-судья даёт `certainty` | certainty + merchant (опц.) | Нет | Нет | Нет | Нет |
| Verdicts | REAL_LEAD / MISTAKE / REVIEW | REAL_PROVIDER / MISTAKE / REVIEW | TRAFFIC_PROVIDER / TRAFFIC_LEAD / MISTAKE | REAL_CARD_SEEKER / REAL_CARD_PROVIDER / MISTAKE | REAL_LEAD / MISTAKE / REVIEW | REAL_LEAD / MISTAKE | `judged_as == buyer` |

## Env-переменные (LLM-related)

Значения «по умолчанию» ниже взяты из кода. Примеры конкретных моделей (`gpt-4.1-mini`, `gemini-3.1-flash-lite`)
есть в [.env.example](../.env.example) как рекомендуемая prod-конфигурация, но кодовыми значениями по умолчанию не являются.

```bash
# Выбор бэкенда и общие ключи / модели
GLOSSARY_PROVIDER=              # anthropic / openai / auto (или пусто = auto по ключам)
OLLAMA_BASE_URL=                # если задан, всегда выигрывает: бэкенд ollama
ANTHROPIC_API_KEY=              # Anthropic-стадии (Haiku/Sonnet) и бэкенд anthropic
OPENAI_API_KEY=                 # бэкенд openai + RAG embeddings (+ fallback-ключ для OpenRouter)
OPENROUTER_API_KEY=             # fallback Anthropic -> OpenRouter (иначе OPENAI_API_KEY)
OPENAI_BASE_URL=                # base_url для openai SDK (напр. https://openrouter.ai/api/v1)
GLOSSARY_MODEL=                 # приоритетнее LLMConfig.model; если пусто: бэкенд anthropic -> claude-sonnet-4-5,
                                # openai -> gpt-4o-mini. У provider / traffic / crypto cards / casino / IBAN
                                # (прямой OpenRouter) при пустом: openai/gpt-4.1-nano
JUDGE_MODEL=                    # модель buyer judge (отдельный клиент, extractor не трогает);
                                # также extract-стадия Casino (default openai/gpt-4.1-mini)
                                # и IBAN (default google/gemini-3.1-flash-lite)
GLOSSARY_CONCURRENCY=4          # параллелизм offline-инструментов

# Buyer pipeline
BUYER_PROMPT_VERSION=bp-v4      # версия lead- и judge-промпта
BUYER_JUDGE_PROMPT=legacy       # legacy | codebook_v1 (судья из buyer_codebook.py; extractor не меняется)
BUYER_EXTRACTOR_MODEL=          # модель extractor'а; если пусто — GLOSSARY_MODEL / дефолт LLMClient
BUYER_STAGE1_ENABLED=true       # Haiku Stage1 (Anthropic)
BUYER_STAGE1_MODEL=claude-haiku-5-5
BUYER_GATE_ENABLED=true         # certainty gate
BUYER_GATE_MODEL=claude-haiku-5-5
BUYER_ANTI_FILTER_ENABLED=true
BUYER_GROUP_CONTEXT_ENABLED=true
BUYER_BIO_CONTEXT_ENABLED=true
BUYER_RAG_PATH=                 # по умолчанию data/rag/chroma

# Provider pipeline
PSP_PROVIDERS_OPENROUTER_API_KEY=sk-or-...    # нет ключа -> fallback на общий LLMClient
PSP_PROVIDERS_MODEL=openai/gpt-4.1-nano       # основная модель (игнорируется, если задан GLOSSARY_MODEL)
PROVIDER_STAGE1_MODEL=                        # Stage1 (если пусто — основная модель)
PROVIDER_JUDGE_MODEL=                         # Judge (если пусто — основная модель)
PROVIDER_STAGE1_ANTHROPIC_MODEL=              # Haiku-цепочка по этапам (нужен ANTHROPIC_API_KEY)
PROVIDER_EXTRACTOR_ANTHROPIC_MODEL=
PROVIDER_JUDGE_ANTHROPIC_MODEL=
PROVIDER_JUDGE_PROMPT=legacy                  # legacy | codebook | codebook_v4 (судья из provider_codebook.py)

# Traffic pipeline (все модели, если пусто: GLOSSARY_MODEL -> openai/gpt-4.1-nano)
TRAFFIC_OPENROUTER_API_KEY=sk-or-...
TRAFFIC_STAGE1_MODEL=
TRAFFIC_EXTRACTOR_MODEL=
TRAFFIC_EXTRACTOR_ANTHROPIC_MODEL=            # Haiku-extractor через Anthropic; при сбое -> TRAFFIC_EXTRACTOR_MODEL
TRAFFIC_JUDGE_MODEL=
TRAFFIC_JUDGE_PROMPT=legacy                   # legacy | codebook_v1 (судья из traffic_codebook.py)
TRAFFIC_JUDGE_ANTHROPIC_MODEL=                # опционально для codebook_v1 (нужен ANTHROPIC_API_KEY)
TRAFFIC_TYPE_MODE=off                         # off | shadow | enforce (БД/инфра не лиды), см. раздел Traffic
TRAFFIC_GATE_ENABLED=                         # certainty gate (off по умолчанию)
TRAFFIC_GATE_MODEL=claude-haiku-5-5
TRAFFIC_GATE_RESOLVER_MODEL=claude-sonnet-5-5
TRAFFIC_MERCHANT_GATE_ENABLED=                # is_merchant gate для seeking_traffic (off по умолчанию)
TRAFFIC_MERCHANT_GATE_MODEL=claude-haiku-5-5

# Crypto Cards pipeline
CRYPTO_CARDS_OPENROUTER_API_KEY=sk-or-...
CRYPTO_CARDS_STAGE1_MODEL=                    # если пусто: GLOSSARY_MODEL -> openai/gpt-4.1-nano
CRYPTO_CARDS_JUDGE_MODEL=                     # то же; у Stage 3 своей переменной нет (GLOSSARY_MODEL)

# Cascade
CASINO_PLATFORMS_API_KEY=sk-or-...
IBAN_LEADS_OPENROUTER_API_KEY=sk-or-...
CRYPTO_BUYERS_API_KEY=                        # api_key LLMConfig у crypto buyers, используется только при бэкенде openai
```

## Ошибки и fallback

Поведение зависит от пайплайна. Везде одно общее правило: ошибка внутри LLM-стадии не должна ронять весь запрос
(webhook собирает пайплайны через `return_exceptions=True`), но детали различаются.

| Стадия | Buyer | Provider | Traffic | Crypto Cards | Crypto Buyer |
|--------|-------|----------|---------|--------------|--------------|
| Stage 1 | внутренний: fail-open; Haiku: исключение уходит наверх, buyer-результата нет | fail-open | fail-open | fail-open | fail-open |
| Extractor | `is_lead=False`, `[extraction failed: ...]` | `is_provider=False`, `[extraction failed: ...]` | `is_lead=False`, `[full_llm_error: ...]` | `is_lead=False`, `[stage3_error: ...]` | `is_lead=False`, `[extraction failed: ...]` |
| Judge | `verdict="REVIEW"`, `judge_reason="judge call failed: ..."` | legacy: `REVIEW`; codebook: `REAL_PROVIDER` + `UNCERTAIN / gate_api_error` | verdict из `lead_type` extractor'а | verdict из `lead_type` Stage 3 | `REVIEW` (не лид, каскад идёт дальше) |
| Gate | certainty gate → `CERTAIN`; merchant gate → `is_merchant=true` | — | certainty → `UNCERTAIN / gate_api_error`; merchant → `NULL` | — | — |

`REVIEW` — fallback verdict, когда модель вернула что-то неожиданное или вызов упал. Не является ни подтверждением, ни
отклонением; как с ним поступает persist, описано в [docs/02-request-lifecycle.md](02-request-lifecycle.md) и [docs/05-database-schema.md](05-database-schema.md).
В Casino и IBAN любая ошибка LLM-вызова просто означает «не лид» (`False`).
