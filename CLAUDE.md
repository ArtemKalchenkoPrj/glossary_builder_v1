# Glossary Builder v1 — Project Map

## What this project is

FastAPI service that classifies Telegram messages from iGaming/payments groups
into business signals (leads, providers, traffic, crypto cards). Receives JSON
via `POST /classify`, runs parallel classification pipelines, writes results to
PostgreSQL.

**Not in scope:** Telegram parsing (external), client delivery (separate project).

## Detailed documentation

- [docs/01-project-structure.md](docs/01-project-structure.md) — Directory map, runtime vs offline code
- [docs/02-request-lifecycle.md](docs/02-request-lifecycle.md) — Full request path from POST /classify to DB write
- [docs/03-keyword-filters.md](docs/03-keyword-filters.md) — Stage 1: keyword/intent filters per pipeline
- [docs/04-llm-classification.md](docs/04-llm-classification.md) — Stages 2-4: LLM prefilter, extractor, judge
- [docs/05-database-schema.md](docs/05-database-schema.md) — Stage 5: PostgreSQL schema, geo pipeline, persistence
- [docs/06-glossary-building.md](docs/06-glossary-building.md) — Offline tooling: glossary construction pipeline
- [docs/07-known-issues.md](docs/07-known-issues.md) — Найденные баги и открытые вопросы (требуют прояснения по проду)

## Stack

- Python 3.11+, FastAPI, asyncpg (PostgreSQL), SQLite (glossaries), ChromaDB (RAG)
- LLMs: provider/traffic/crypto cards/casino/IBAN call OpenRouter directly (httpx), default `openai/gpt-4.1-nano`;
  buyer uses `glossary_builder/llm.py` (`LLMClient`: anthropic / openai(+OpenRouter base_url) / ollama), default `claude-sonnet-4-5`
  (`gpt-4o-mini` on the openai backend). `GLOSSARY_MODEL` env overrides explicit models. See [docs/04](docs/04-llm-classification.md).
- Entry point: `uvicorn webhook:app --host 0.0.0.0 --port 8000 --reload`

## Request lifecycle (`POST /classify`)

```
Message JSON
  → Deduplication (Deduper/deduplication.py — time + text hash)
  → Banned usernames check (banned_usernames_cache.py)
  → Scam detector (scam_detector.py — keyword + LLM)
  → 4 parallel pipelines (asyncio.gather + to_thread):
      1. Buyer pipeline
      2. Provider pipeline
      3. Traffic pipeline
      4. Crypto Cards pipeline
  → Persist results to PostgreSQL
```

## Pipelines

### 1. Buyer (PSP demand) — `glossary_builder/`

Classifier: `glossary_builder/single_classifier.py`
Keyword filter: `intent_filter.py` (SQLite `glossary.db` + hardcoded intent signals)
Extractor: `glossary_builder/lead_extraction.py` (glossary-injected RAG, few-shot)
Judge: built into `single_classifier.py` (REAL_LEAD / MISTAKE); optional `BUYER_JUDGE_PROMPT=codebook_v1` (default `legacy`) = judge
generated from `glossary_builder/buyer_codebook.py` (rules B1–B26, `judge_reason="[bb1] B23, B1: ..."`); gate is unchanged. See [docs/04](docs/04-llm-classification.md)
Config: `glossary_builder/lead_prompt_versions.py`, version from env `BUYER_PROMPT_VERSION` (code default `bp-v4`; prod value is in `.env`)
DB target: `classified_messages_dirty` (pipeline="buyer"), always written (leads and non-leads)

**Cascade** — if buyer says NOT a lead (`not is_lead or verdict == "MISTAKE"`) and the buyer row was written (`db_write_status == "ok"`),
runs sequentially, stops at first hit:
- Crypto Buyer → `glossary_builder_crypto_buyers/crypto_buyer_classifier.py` — `UPDATE` of the buyer row in
  `classified_messages_dirty` (`lead_type='crypto_buyer'`, `verdict='REAL_LEAD'`, `pipeline` stays `buyer`)
- Casino → `Casino_platforms_classifier/casino_classifier.py` — `INSERT` into `client_ready_leads` (`seeking_casino_platform`)
- IBAN → `IBAN_classifier/iban_lead_classifier.py` — `INSERT` into `client_ready_leads` (`seeking_iban`)

### 2. Provider (PSP supply) — `PSP_providers_glossary_builder/`

Classifier: `PSP_providers_glossary_builder/provider_classifier.py`
Keyword filter: `intent_filter_psp_providers.py` (`NOT anti AND (term OR signal)`)
Stage1: micro-LLM YES/NO
Extractor: structured fields (company, position, geo, methods, vertical)
Judge: REAL_PROVIDER / MISTAKE
DB target: `classified_messages_dirty` (lead_type="psp_provider")

### 3. Traffic (buyers + sellers) — `Traffic_glossary_builder/`

Classifier: `Traffic_glossary_builder/traffic_classifier.py`
Keyword filter: `intent_filter_traffic.py`
Stage1: micro-LLM YES/NO
Extractor: structured fields + traffic_source, pricing_model, `traffic_type` (live_traffic / database / infra / unclear / none)
Judge: TRAFFIC_PROVIDER / TRAFFIC_LEAD / MISTAKE
DB target: `classified_messages_dirty` (pipeline="traffic")
Optional (env, off by default): `TRAFFIC_TYPE_MODE=off|shadow|enforce` — enforce: messages offering only a database /
only infra are not leads (MISTAKE, judge skipped); `TRAFFIC_GATE_ENABLED` (certainty gate), `TRAFFIC_MERCHANT_GATE_ENABLED`;
`TRAFFIC_JUDGE_PROMPT=legacy|codebook_v1` (codebook judge from `traffic_codebook.py`, rules T1–T24, `judge_reason="[tb1] T4, T1: ..."`).
See [docs/04](docs/04-llm-classification.md).

### 4. Crypto Cards — `Crypto_cards_glossary_builder/`

Classifier: `Crypto_cards_glossary_builder/crypto_cards_classifier.py`
Keyword filter: `intent_filter_crypto_cards.py` (via `Crypto_cards_glossary_builder/intent_filter_crypto_cards.py`)
Stage1: micro-LLM YES/NO
Stage3: role-play LLM extraction
Stage4: judge (REAL_CARD_SEEKER / REAL_CARD_PROVIDER / MISTAKE)
DB target: `client_ready_leads` (bypasses classified_messages_dirty)

## Classification stages (general pattern)

1. **Keyword filter** — SQLite glossary terms + intent signals, substring match (Casino/IBAN use regex); logic differs per pipeline, see [docs/03](docs/03-keyword-filters.md)
2. **Stage1 micro-LLM** — binary YES/NO prefilter (not all pipelines have this)
3. **Extractor LLM** — structured field extraction (geo, methods, vertical, etc.)
4. **Judge LLM** — independent verification (REAL_LEAD / MISTAKE)
5. **DB write** — upsert; cross-user text dedup (MD5) differs per pipeline and is absent for buyer and cascade, see [docs/05](docs/05-database-schema.md)

## Post-classification: Geo pipeline

`glossary_builder/signal_normalizer.py` — runs after extraction, before DB write:
normalize → LLM resolve unknowns → expand regions → infer geo from payment methods

## Database

- **PostgreSQL**: `classified_messages_dirty` (main), `client_ready_leads` (crypto cards + casino + IBAN), `dedup_log`
- **SQLite**: per-pipeline glossary DBs (`glossary.db`, `provider_glossary.db`, `traffic_glossary.db`, `crypto_cards_glossary.db`)
- **ChromaDB**: RAG index at `data/rag/chroma` (buyer pipeline only, built by `glossary_builder` CLI `build-rag`)

## Env vars (required)

- `POSTGRES_DSN` — PostgreSQL connection string
- `OPENAI_API_KEY` — for buyer pipeline LLM + RAG embeddings
- `PSP_PROVIDERS_OPENROUTER_API_KEY` — provider pipeline
- `TRAFFIC_OPENROUTER_API_KEY` — traffic pipeline
- `CRYPTO_CARDS_OPENROUTER_API_KEY` — crypto cards pipeline

Optional (provider pipeline, off by default): `ANTHROPIC_API_KEY` + `PROVIDER_STAGE1_ANTHROPIC_MODEL` /
`PROVIDER_EXTRACTOR_ANTHROPIC_MODEL` / `PROVIDER_JUDGE_ANTHROPIC_MODEL` (Haiku via Anthropic API with OpenRouter fallback),
`PROVIDER_JUDGE_PROMPT=codebook` (3-way judge, writes `certainty`; prod value) or `codebook_v4` (same contract, prompt from
`provider_codebook.py`, `judge_reason="[cb4] 17, 10: ..."`). See [docs/04](docs/04-llm-classification.md).

## Offline tooling (not part of runtime classification)

- `glossary_builder/` and `glossary_builder_crypto_buyers/` — CLI tools for building glossaries from raw chat data (pipeline.py, candidates.py, fusion.py, etc.)
- `run_*.py` scripts — batch processing, glossary building, evaluation
- `tools/traffic_eval/`, `tools/buyer_eval/` — judge eval harnesses (real pipeline functions, cached stages, gold / hold-out sets live in git-ignored `impovements/`)
- `tools/week_replay/` — `judge_replay.py` (re-run new judges on a prod week's stored extractor output, no DB writes), `replay.py` + `setup_tables.py` + `compare.py` (replay a CSV into the webhook with `TABLE_PREFIX=wk*_`)
- `build_provider_rag.py` — builds a separate provider RAG index (`PSP_providers_glossary_builder/data/rag/chroma`); not connected at runtime
