"""FastAPI webhook for single-message lead classification.

Four parallel pipelines:
    1. Buyer pipeline       — classify_single_message → cascade (crypto, casino, iban)
    2. Provider pipeline    — classify_provider_message (glossary-based)
    3. Traffic pipeline     — classify_traffic_message (affiliate traffic buyers/sellers)
    4. Crypto Cards pipeline— classify_crypto_cards_message (crypto card seekers/providers)

Exposes two endpoints:
    POST /classify  — classify a message and persist the result to PostgreSQL
    GET  /health    — liveness check

Run locally:
    uvicorn webhook:app --host 0.0.0.0 --port 8000 --reload

Required .env variables:
    POSTGRES_DSN=postgresql://user:password@host:5432/dbname
    PSP_PROVIDERS_OPENROUTER_API_KEY=sk-or-...  (for provider pipeline)
    TRAFFIC_OPENROUTER_API_KEY=sk-or-...        (for traffic pipeline)
    CRYPTO_CARDS_OPENROUTER_API_KEY=sk-or-...   (for crypto cards pipeline)
    PROVIDER_STAGE1_MODEL=openai/gpt-4.1-mini   (optional)
    PROVIDER_JUDGE_MODEL=openai/gpt-4.1-mini    (optional)
    TRAFFIC_STAGE1_MODEL=openai/gpt-4.1-mini    (optional)
    TRAFFIC_JUDGE_MODEL=openai/gpt-4.1-mini     (optional)
    CRYPTO_CARDS_STAGE1_MODEL=openai/gpt-4.1-mini (optional)
    CRYPTO_CARDS_JUDGE_MODEL=openai/gpt-4.1-mini  (optional)

Migration (run once):
    ALTER TABLE classified_messages_dirty ADD COLUMN IF NOT EXISTS company TEXT DEFAULT NULL;
    ALTER TABLE classified_messages_dirty ADD COLUMN IF NOT EXISTS traffic_source JSONB DEFAULT NULL;
    ALTER TABLE classified_messages_dirty ADD COLUMN IF NOT EXISTS pricing_model   JSONB DEFAULT NULL;
    ALTER TABLE classified_messages_dirty ADD COLUMN IF NOT EXISTS is_merchant BOOLEAN DEFAULT NULL;
    ALTER TABLE client_ready_leads ADD COLUMN IF NOT EXISTS is_merchant BOOLEAN DEFAULT NULL;
    ALTER TABLE classified_messages_dirty ADD COLUMN IF NOT EXISTS certainty TEXT DEFAULT NULL;
    ALTER TABLE classified_messages_dirty ADD COLUMN IF NOT EXISTS gate_uncertainty_reason TEXT DEFAULT NULL;
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Optional
from scam_detector import check_scam
from banned_usernames_cache import BannedUsernamesCache

import asyncpg
from dotenv import load_dotenv

load_dotenv()

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi import Depends, HTTPException
from fastapi.security import HTTPBasic, HTTPBasicCredentials
import secrets

from vertical_enum import normalize_verticals
from Casino_platforms_classifier.casino_classifier import run_casino_classifier
from glossary_builder_crypto_buyers.crypto_buyer_classifier import classify_crypto_buyer_single_message
from IBAN_classifier.iban_lead_classifier import run_iban_lead_classifier
from glossary_builder.cli import JUDGE_PROMPTS_BY_VERSION
from glossary_builder.lead_extraction import LeadExtractionConfig, load_glossary
from glossary_builder.lead_prompt_versions import BY_VERSION
from glossary_builder.llm import LLMClient, make_anthropic_llm
from glossary_builder.loader import Message
from glossary_builder.rag import RagIndex, RagConfig
from glossary_builder.single_classifier import classify_single_message
from glossary_builder.signal_normalizer import process_geo
from Deduper.deduplication import is_duplicate
from merchant_classifier import MerchantGateConfig, classify_merchant
from buyer_anti_filter import load_stopwords, anti_filter

# Provider pipeline imports
from PSP_providers_glossary_builder.provider_classifier import (
    classify_provider_message,
    load_provider_glossary,
    make_provider_llm_client, make_provider_stage_llm, make_provider_anthropic_stage_llm, ProviderExtractor,
)
from PSP_providers_glossary_builder.provider_decision import ProviderExtractionConfig

# Traffic pipeline imports
from Traffic_glossary_builder.traffic_classifier import (
    classify_traffic_message,
    describe_traffic_config,
    load_traffic_glossary,
    make_traffic_llm_client,
)
from Traffic_glossary_builder.traffic_decision import TrafficExtractionConfig

# Crypto Cards pipeline imports
from Crypto_cards_glossary_builder.crypto_cards_classifier import (
    classify_crypto_cards_message,
    load_crypto_cards_glossary,
    make_crypto_cards_llm_client,
)
from Crypto_cards_glossary_builder.crypto_cards_decision import CryptoCardsExtractionConfig

_TABLE_PREFIX = os.getenv('TABLE_PREFIX') or ""
logger = logging.getLogger(__name__)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
# ---------------------------------------------------------------------------
# SQL — buyer upsert (updated with company column)
# ---------------------------------------------------------------------------

_UPSERT_SQL = f"""
INSERT INTO {_TABLE_PREFIX}classified_messages_dirty (
    group_id, message_id, timestamp, username, text,
    is_lead, confidence, lead_type, intent, interest_level,
    vertical, geo, payment_methods_mentioned,
    evidence_quote, rationale, glossary_terms_seen, elapsed_ms,
    verdict, judge_reason, company, position,
    pipeline,
    db_write_status, db_write_error,
    is_merchant,
    certainty, gate_uncertainty_reason,
    classified_at
) VALUES (
    $1,  $2,  $3,  $4,  $5,
    $6,  $7,  $8,  $9,  $10,
    $11, $12, $13,
    $14, $15, $16, $17,
    $18, $19, $20, $21,
    $22,
    $23, $24,
    $25,
    $26, $27,
    NOW()
)
ON CONFLICT ON CONSTRAINT {_TABLE_PREFIX}uq_group_message_leadtype DO UPDATE SET
    timestamp                 = EXCLUDED.timestamp,
    username                  = EXCLUDED.username,
    text                      = EXCLUDED.text,
    is_lead                   = EXCLUDED.is_lead,
    confidence                = EXCLUDED.confidence,
    lead_type                 = EXCLUDED.lead_type,
    intent                    = EXCLUDED.intent,
    interest_level            = EXCLUDED.interest_level,
    vertical                  = EXCLUDED.vertical,
    geo                       = EXCLUDED.geo,
    payment_methods_mentioned = EXCLUDED.payment_methods_mentioned,
    evidence_quote            = EXCLUDED.evidence_quote,
    rationale                 = EXCLUDED.rationale,
    glossary_terms_seen       = EXCLUDED.glossary_terms_seen,
    elapsed_ms                = EXCLUDED.elapsed_ms,
    verdict                   = EXCLUDED.verdict,
    judge_reason              = EXCLUDED.judge_reason,
    company                   = EXCLUDED.company,
    position                  = EXCLUDED.position,
    pipeline                  = EXCLUDED.pipeline,
    db_write_status           = EXCLUDED.db_write_status,
    db_write_error            = EXCLUDED.db_write_error,
    is_merchant               = EXCLUDED.is_merchant,
    certainty                 = EXCLUDED.certainty,
    gate_uncertainty_reason    = EXCLUDED.gate_uncertainty_reason,
    classified_at             = NOW()
RETURNING id;
"""


# ---------------------------------------------------------------------------
# App state — loaded once at startup, reused across all requests.
# ---------------------------------------------------------------------------

class _AppState:
    # Buyer pipeline
    glossary: list[dict]
    llm: LLMClient
    cfg: LeadExtractionConfig
    rag_index: RagIndex
    judge_system: str
    buyer_stage1_llm: LLMClient | None = None
    buyer_gate_llm: LLMClient | None = None
    buyer_judge_llm: LLMClient | None = None       # JUDGE_MODEL on its own client (never mutates _state.llm)

    # Provider pipeline
    provider_glossary: list[dict]
    provider_llm: LLMClient
    provider_cfg: ProviderExtractionConfig
    provider_extractor: ProviderExtractor
    provider_stage1_llm: object | None = None      # PROVIDER_STAGE1_ANTHROPIC_MODEL (chain) or PROVIDER_STAGE1_MODEL
    provider_extractor_llm: object | None = None   # PROVIDER_EXTRACTOR_ANTHROPIC_MODEL (chain) or provider_llm
    provider_judge_llm: object | None = None       # PROVIDER_JUDGE_ANTHROPIC_MODEL (chain) or PROVIDER_JUDGE_MODEL

    # Traffic pipeline
    traffic_glossary: list[dict]
    traffic_llm: object
    traffic_cfg: TrafficExtractionConfig

    # Crypto Cards pipeline
    crypto_cards_glossary: list[dict]
    crypto_cards_llm: object
    crypto_cards_cfg: CryptoCardsExtractionConfig

    # Buyer pipeline — group context & bio
    group_context: dict = None       # type: ignore[assignment]
    group_id_to_name: dict = None    # type: ignore[assignment]

    # Merchant gate
    merchant_gate_cfg: MerchantGateConfig = None  # type: ignore[assignment]

    # Buyer anti-filter
    buyer_stopwords: tuple[str, ...] | None = None
    buyer_glossary_terms: frozenset[str] | None = None

    # Shared
    pool: asyncpg.Pool
    banned_cache: BannedUsernamesCache = None  # type: ignore[assignment]
    listener_task: asyncio.Task = None         # type: ignore[assignment]

_state = _AppState()

# ---------------------------------------------------------------------------
# Group context & bio templates (buyer pipeline enrichment)
# ---------------------------------------------------------------------------

_GROUP_CONTEXT_TEMPLATE = (
    'Дополнительный контекст (вспомогательный, не определяющий):\n'
    'Сообщение написано в группе "{group_name}". Историческое распределение '
    'сигналов в этой группе: {distribution} (на основе {total_n} подтверждённых '
    'случаев, confidence={confidence}).\n'
    'Используй эту статистику ТОЛЬКО если в самом сообщении нет явного указания '
    'на тип платежа/трафика и общий смысл неоднозначен. Если текст сообщения '
    'содержит ясный сигнал (конкретный метод оплаты, явное упоминание платёжной '
    'операции и т.д.) — полагайся на текст, а не на статистику группы.'
)

_GROUP_CONTEXT_TRAFFIC_HEAVY = (
    'Контекст группы (ВАЖНО для классификации):\n'
    'Сообщение написано в группе "{group_name}". '
    'Эта группа преимущественно про трафик/арбитраж/аффилиатов '
    '(историческое распределение: {distribution}, n={total_n}).\n\n'
    'ПРАВИЛО для этой группы: если человек ищет трафик, аффилиатов, '
    'медиабайеров, источники трафика, офферы или рекламные каналы — '
    'это НЕ buyer lead, даже если в сообщении упомянуты платежи или '
    'финансовые термины. В контексте этой группы упоминание платежей '
    'чаще всего означает условия оффера (revenue share, CPA и т.д.), '
    'а не потребность в платёжной инфраструктуре.\n'
    'Классифицируй как buyer lead ТОЛЬКО если человек ЯВНО ищет PSP, '
    'процессинг, эквайринг, платёжного провайдера или конкретный '
    'платёжный метод (P2P, СБП, карточный приём и т.д.).'
)

_BIO_CONTEXT_TEMPLATE = (
    'Био пользователя в профиле: "{bio_text}".\n'
    'Используй эту информацию ТОЛЬКО если в самом сообщении нет явного '
    'указания на тип деятельности и смысл неоднозначен. Если текст сообщения '
    'содержит ясный сигнал — полагайся на текст, а не на био.\n\n'
    'ВАЖНО: тот факт, что био описывает человека как представителя платёжной '
    'компании/провайдера, НЕ означает, что любое его сообщение — это предложение '
    'услуг. Провайдеры тоже могут ИСКАТЬ (субпроцессинг, партнёров, недостающие '
    'методы/гео, замену поставщика и т.д.). Если текст сообщения явно задаёт '
    'вопрос или ищет что-то — классифицируй по смыслу текста, даже если био '
    'указывает на provider-роль.'
)


def _build_group_block(group_id: int | None) -> str:
    """Build group context block for the buyer pipeline prompt."""
    if not group_id or not _state.group_context or not _state.group_id_to_name:
        return ""
    group_name = _state.group_id_to_name.get(str(group_id), "")
    if not group_name:
        return ""
    info = _state.group_context.get(group_name)
    if not info or info.get("confidence") != "high":
        return ""
    dist = info.get("distribution", {})
    dist_str = ", ".join(f"{k}: {v:.1%}" for k, v in dist.items())
    traffic_share = dist.get("seeking_traffic", 0) + dist.get("traffic_provider", 0)
    if traffic_share >= 0.6:
        return _GROUP_CONTEXT_TRAFFIC_HEAVY.format(
            group_name=group_name,
            distribution=dist_str,
            total_n=info["total_n"],
        )
    return _GROUP_CONTEXT_TEMPLATE.format(
        group_name=group_name,
        distribution=dist_str,
        total_n=info["total_n"],
        confidence=info["confidence"],
    )


async def _fetch_bio(username: str | None, pool: asyncpg.Pool) -> str:
    """Fetch user bio from PostgreSQL users table. Returns empty string on any failure."""
    if not username:
        return ""
    try:
        row = await asyncio.wait_for(
            pool.fetchrow("SELECT bio FROM users WHERE username = $1", username),
            timeout=0.5,
        )
        return (row["bio"] or "") if row else ""
    except Exception:
        return ""


def _log_startup_config() -> None:
    """Print a human-readable startup config summary."""
    from PSP_providers_glossary_builder.provider_prompt import (
        _PROVIDER_STAGE1_SYSTEM,
        _PROVIDER_JUDGE_SYSTEM,
        PROVIDER_DEFINITION,
    )

    sep = "=" * 65

    logger.info(sep)
    logger.info("  WEBHOOK STARTUP CONFIG")
    logger.info(sep)

    # ── Database ──────────────────────────────────────────────────────────
    logger.info("  DB prefix      : %r", _TABLE_PREFIX or "(none)")
    logger.info("  Constraint     : %suq_group_message_leadtype", _TABLE_PREFIX)

    # ── Buyer pipeline ────────────────────────────────────────────────────
    logger.info(sep)
    logger.info("  BUYER PIPELINE")
    logger.info("  LLM provider   : %s", _state.llm.provider)
    logger.info("  LLM model      : %s", _state.llm.model)
    logger.info("  Glossary       : %d entries", len(_state.glossary))
    logger.info("  RAG index      : %d examples", _state.rag_index.count())
    logger.info("  Pre-filter DB  : %s", _state.cfg.pre_filter_db_path)
    logger.info("  Lead definition: %s...", _state.cfg.lead_definition[:120].replace("\n", " "))

    # ── Provider pipeline ─────────────────────────────────────────────────
    logger.info(sep)
    logger.info("  PROVIDER PIPELINE")
    logger.info("  LLM provider   : %s", _state.provider_llm.provider)
    logger.info("  LLM model      : %s", _state.provider_llm.model)
    logger.info("  Stage1 model   : %s", _provider_stage_desc(_state.provider_stage1_llm))
    logger.info("  Extractor model: %s", _provider_stage_desc(_state.provider_extractor_llm))
    logger.info("  Judge model    : %s", _provider_stage_desc(_state.provider_judge_llm))
    logger.info("  Judge prompt   : %s", _state.provider_cfg.judge_prompt)
    logger.info("  Glossary       : %d entries", len(_state.provider_glossary))
    logger.info("  Pre-filter     : %s", _state.provider_cfg.pre_filter_enabled)
    logger.info("  Pre-filter DB  : %s", _state.provider_cfg.pre_filter_db_path)
    logger.info("  Stage1         : %s", _state.provider_cfg.stage1_enabled)
    logger.info("  Judge          : %s", _state.provider_cfg.judge_enabled)

    # ── Traffic pipeline ──────────────────────────────────────────────────
    logger.info(sep)
    logger.info("  TRAFFIC PIPELINE")
    for label, value in describe_traffic_config(_state.traffic_cfg):
        logger.info("  %-19s: %s", label, value)
    logger.info("  Glossary           : %d entries", len(_state.traffic_glossary))

    # ── Crypto Cards pipeline ─────────────────────────────────────────────
    logger.info(sep)
    logger.info("  CRYPTO CARDS PIPELINE")
    logger.info(
        "  Stage1 model   : %s",
        os.environ.get("CRYPTO_CARDS_STAGE1_MODEL", "(same as crypto_cards LLM)"),
    )
    logger.info(
        "  Judge model    : %s",
        os.environ.get("CRYPTO_CARDS_JUDGE_MODEL", "(same as crypto_cards LLM)"),
    )
    logger.info("  Glossary       : %d entries", len(_state.crypto_cards_glossary))
    logger.info("  Pre-filter     : %s", _state.crypto_cards_cfg.pre_filter_enabled)
    logger.info("  Pre-filter DB  : %s", _state.crypto_cards_cfg.pre_filter_db_path)
    logger.info("  Stage1         : %s", _state.crypto_cards_cfg.stage1_enabled)
    logger.info("  Judge          : %s", _state.crypto_cards_cfg.judge_enabled)

    # ── Prompt previews ───────────────────────────────────────────────────
    logger.info(sep)
    logger.info("  PROMPT PREVIEWS (first 200 chars)")
    logger.info(
        "  Stage1 system  : %s...",
        _PROVIDER_STAGE1_SYSTEM[:200].replace("\n", " "),
    )
    logger.info(
        "  Judge system   : %s...",
        _PROVIDER_JUDGE_SYSTEM[:200].replace("\n", " "),
    )
    logger.info(
        "  Provider def   : %s...",
        PROVIDER_DEFINITION[:200].replace("\n", " "),
    )

    logger.info(sep)

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialise heavy resources on startup; release on shutdown."""
    project_root = Path(__file__).parent

    # ── Feature flags (env vars, changeable via restart) ────────────────
    buyer_prompt_version = os.getenv("BUYER_PROMPT_VERSION", "bp-v4")
    buyer_gc_enabled = os.getenv("BUYER_GROUP_CONTEXT_ENABLED", "true").lower() == "true"
    buyer_bio_enabled = os.getenv("BUYER_BIO_CONTEXT_ENABLED", "true").lower() == "true"
    buyer_rag_path = os.getenv("BUYER_RAG_PATH", str(project_root / "data/rag/chroma"))
    buyer_af_enabled = os.getenv("BUYER_ANTI_FILTER_ENABLED", "true").lower() == "true"
    buyer_stage1_enabled = os.getenv("BUYER_STAGE1_ENABLED", "true").lower() == "true"
    buyer_gate_enabled = os.getenv("BUYER_GATE_ENABLED", "true").lower() == "true"

    logger.info("[startup] ── BUYER FEATURE FLAGS ──")
    logger.info("[startup]   BUYER_PROMPT_VERSION=%s", buyer_prompt_version)
    logger.info("[startup]   BUYER_GROUP_CONTEXT_ENABLED=%s", buyer_gc_enabled)
    logger.info("[startup]   BUYER_BIO_CONTEXT_ENABLED=%s", buyer_bio_enabled)
    logger.info("[startup]   BUYER_RAG_PATH=%s", buyer_rag_path)
    logger.info("[startup]   BUYER_ANTI_FILTER_ENABLED=%s", buyer_af_enabled)
    logger.info("[startup]   BUYER_STAGE1_ENABLED=%s", buyer_stage1_enabled)
    logger.info("[startup]   BUYER_GATE_ENABLED=%s", buyer_gate_enabled)

    # ── Buyer pipeline resources ──────────────────────────────────────────
    _state.glossary = load_glossary(
        project_root / "data/output/glossary_primary_sense_only.json"
    )
    rag_cfg = RagConfig(
        db_path=buyer_rag_path,
        api_key=os.environ["OPENAI_API_KEY"],
    )
    _state.rag_index = RagIndex(rag_cfg)
    if _state.rag_index.count() == 0:
        raise RuntimeError("RAG index is empty — run build-rag first")
    logger.info("[startup] rag=enabled path=%s examples=%d", buyer_rag_path, _state.rag_index.count())

    _state.llm = LLMClient()
    # Extractor model: BUYER_EXTRACTOR_MODEL, otherwise GLOSSARY_MODEL (LLMClient default).
    buyer_extractor_model = (os.getenv("BUYER_EXTRACTOR_MODEL") or "").strip()
    if buyer_extractor_model:
        _state.llm.model = buyer_extractor_model
    logger.info("[startup] buyer_extractor_llm=%s (%s)", _state.llm.model,
                "BUYER_EXTRACTOR_MODEL" if buyer_extractor_model else "GLOSSARY_MODEL / default")
    # Judge: separate client so JUDGE_MODEL no longer overwrites the extractor model.
    buyer_judge_model = (os.getenv("JUDGE_MODEL") or "").strip()
    if buyer_judge_model:
        _state.buyer_judge_llm = LLMClient()
        _state.buyer_judge_llm.model = buyer_judge_model
    logger.info("[startup] buyer_judge_llm=%s", buyer_judge_model or "(same as extractor)")
    _state.cfg = LeadExtractionConfig()

    if buyer_prompt_version not in BY_VERSION:
        raise RuntimeError(f"Unknown BUYER_PROMPT_VERSION={buyer_prompt_version!r}, available: {list(BY_VERSION)}")
    _state.cfg.lead_definition = BY_VERSION[buyer_prompt_version]
    logger.info("[startup] prompt_version=%s (len=%d)", buyer_prompt_version, len(_state.cfg.lead_definition))

    _state.cfg.pre_filter_db_path = str(project_root / "data/output/glossary.db")

    if buyer_prompt_version not in JUDGE_PROMPTS_BY_VERSION:
        raise RuntimeError(f"No judge for BUYER_PROMPT_VERSION={buyer_prompt_version!r}, available: {list(JUDGE_PROMPTS_BY_VERSION)}")
    _state.judge_system = JUDGE_PROMPTS_BY_VERSION[buyer_prompt_version]
    logger.info("[startup] judge_version=%s (len=%d)", buyer_prompt_version, len(_state.judge_system))
    from glossary_builder.single_classifier import buyer_judge_prompt
    logger.info("[startup] BUYER_JUDGE_PROMPT=%s (legacy = prompt above; codebook_v1 = glossary_builder/buyer_codebook.py)", buyer_judge_prompt())

    # ── Buyer stage1 + certainty gate (Anthropic haiku) ──────────────────
    buyer_stage1_model = os.getenv("BUYER_STAGE1_MODEL", "claude-haiku-5-5")
    buyer_gate_model = os.getenv("BUYER_GATE_MODEL", "claude-haiku-5-5")
    if buyer_stage1_enabled:
        _state.buyer_stage1_llm = make_anthropic_llm(buyer_stage1_model)
        logger.info("[startup] buyer_stage1_llm=%s (Anthropic)", buyer_stage1_model)
    if buyer_gate_enabled:
        _state.buyer_gate_llm = make_anthropic_llm(buyer_gate_model)
        logger.info("[startup] buyer_gate_llm=%s (Anthropic)", buyer_gate_model)

    # ── Group context ────────────────────────────────────────────────────
    if buyer_gc_enabled:
        gc_path = project_root / "data" / "group_context" / "group_context_prior.json"
        gid_path = project_root / "data" / "group_context" / "group_id_to_name.json"
        if gc_path.exists() and gid_path.exists():
            with open(gc_path, encoding="utf-8-sig") as f:
                _state.group_context = json.load(f)
            with open(gid_path, encoding="utf-8") as f:
                _state.group_id_to_name = json.load(f)
            high_conf = sum(1 for v in _state.group_context.values() if v.get("confidence") == "high")
            logger.info(
                "[startup] group_context=ON groups=%d high_confidence=%d",
                len(_state.group_context), high_conf,
            )
        else:
            logger.warning("[startup] group_context=ON but files missing: gc=%s gid=%s", gc_path.exists(), gid_path.exists())
            _state.group_context = {}
            _state.group_id_to_name = {}
    else:
        _state.group_context = {}
        _state.group_id_to_name = {}
        logger.info("[startup] group_context=OFF")

    # ── Bio availability check ───────────────────────────────────────────
    _state._buyer_bio_enabled = buyer_bio_enabled

    # ── Provider pipeline resources ───────────────────────────────────────
    provider_db_path = str(
        project_root / "PSP_providers_glossary_builder/data/provider_glossary.db"
    )
    _state.provider_glossary = load_provider_glossary(provider_db_path)
    logger.info(
        "[startup] provider glossary loaded: %d terms from %s",
        len(_state.provider_glossary), provider_db_path,
    )

    try:
        _state.provider_llm = make_provider_llm_client()
        logger.info("[startup] provider LLM: OpenRouter (separate key)")
    except ValueError:
        _state.provider_llm = LLMClient()
        logger.warning("[startup] provider LLM: fallback to main LLMClient")

    judge_prompt = (os.environ.get("PROVIDER_JUDGE_PROMPT") or "legacy").strip().lower()
    if judge_prompt not in ("legacy", "codebook", "codebook_v4"):
        logger.warning("[startup] PROVIDER_JUDGE_PROMPT=%r is not legacy|codebook|codebook_v4 - using legacy", judge_prompt)
        judge_prompt = "legacy"
    _state.provider_cfg = ProviderExtractionConfig(
        pre_filter_db_path=provider_db_path,
        judge_prompt=judge_prompt,
    )

    # Per stage: Anthropic first (PROVIDER_<STAGE>_ANTHROPIC_MODEL, ANTHROPIC_API_KEY) with the stage's
    # previous OpenRouter client as the last-resort fallback; unset flag = stage unchanged.
    base_stage1 = make_provider_stage_llm("PROVIDER_STAGE1_MODEL")
    base_judge = make_provider_stage_llm("PROVIDER_JUDGE_MODEL")
    _state.provider_stage1_llm = make_provider_anthropic_stage_llm(
        "PROVIDER_STAGE1_ANTHROPIC_MODEL", base_stage1 or _state.provider_llm, "stage1") or base_stage1
    _state.provider_extractor_llm = make_provider_anthropic_stage_llm(
        "PROVIDER_EXTRACTOR_ANTHROPIC_MODEL", _state.provider_llm, "extractor") or _state.provider_llm
    _state.provider_judge_llm = make_provider_anthropic_stage_llm(
        "PROVIDER_JUDGE_ANTHROPIC_MODEL", base_judge or _state.provider_llm, "judge") or base_judge

    _state.provider_extractor = ProviderExtractor(
        glossary=_state.provider_glossary,
        llm=_state.provider_extractor_llm,
        cfg=_state.provider_cfg,
        stage1_llm=_state.provider_stage1_llm,
    )
    logger.info(
        "[startup] provider pipeline ready: pre_filter=%s stage1=%s judge=%s judge_prompt=%s",
        _state.provider_cfg.pre_filter_enabled,
        _state.provider_cfg.stage1_enabled,
        _state.provider_cfg.judge_enabled,
        _state.provider_cfg.judge_prompt,
    )

    # ── PostgreSQL connection pool ────────────────────────────────────────
    dsn = os.environ["POSTGRES_DSN"]
    _state.pool = await asyncpg.create_pool(dsn, min_size=2, max_size=10)

    # ── Banned usernames cache ────────────────────────────────────────────
    _state.banned_cache = BannedUsernamesCache()
    _state.banned_cache.load_from_file(project_root / "ignored_usernames.txt")
    async with _state.pool.acquire() as conn:
        await _state.banned_cache.load_from_db(conn)
    _state.listener_task = asyncio.create_task(
        _state.banned_cache.start_listener(dsn)
    )
    logger.info("[startup] banned_cache ready, listener started")

    # ── Bio availability check (runs after pool is ready) ────────────────
    if buyer_bio_enabled:
        try:
            async with _state.pool.acquire() as conn:
                users_exists = await conn.fetchval(
                    "SELECT EXISTS(SELECT 1 FROM information_schema.tables WHERE table_name = 'users')"
                )
                if users_exists:
                    bio_count = await conn.fetchval("SELECT COUNT(*) FROM users WHERE bio IS NOT NULL AND bio != ''")
                    total_users = await conn.fetchval("SELECT COUNT(*) FROM users")
                    logger.info(
                        "[startup] bio=ON users_table=OK total_users=%d users_with_bio=%d (%.1f%%)",
                        total_users, bio_count,
                        (bio_count / total_users * 100) if total_users > 0 else 0,
                    )
                else:
                    logger.warning("[startup] bio=ON but table 'users' NOT FOUND — bio will return empty")
        except Exception as exc:
            logger.warning("[startup] bio=ON but check failed: %s — bio will return empty on errors", exc)
    else:
        logger.info("[startup] bio=OFF")

    logger.info(
        "Startup complete — buyer glossary: %d, provider glossary: %d",
        len(_state.glossary), len(_state.provider_glossary),
    )

    # ── Traffic pipeline resources ────────────────────────────────────────
    traffic_db_path = str(
        project_root / "Traffic_glossary_builder/data/traffic_glossary.db"
    )
    _state.traffic_glossary = load_traffic_glossary(traffic_db_path)
    logger.info(
        "[startup] traffic glossary loaded: %d terms from %s",
        len(_state.traffic_glossary), traffic_db_path,
    )

    _state.traffic_llm = make_traffic_llm_client()
    logger.info("[startup] traffic LLM: ready (TRAFFIC_OPENROUTER_API_KEY)")

    _state.traffic_cfg = TrafficExtractionConfig(
        pre_filter_db_path=traffic_db_path,
        pre_filter_enabled=bool(_state.traffic_glossary),
    )
    logger.info(
        "[startup] traffic pipeline ready: pre_filter=%s stage1=%s judge=%s",
        _state.traffic_cfg.pre_filter_enabled,
        _state.traffic_cfg.stage1_enabled,
        _state.traffic_cfg.judge_enabled,
    )

    # ── Crypto Cards pipeline resources ───────────────────────────────────
    crypto_cards_db_path = str(
        project_root / "Crypto_cards_classifier/data/crypto_cards_glossary.db"
    )
    _state.crypto_cards_glossary = load_crypto_cards_glossary(crypto_cards_db_path)
    logger.info(
        "[startup] crypto_cards glossary loaded: %d terms from %s",
        len(_state.crypto_cards_glossary), crypto_cards_db_path,
    )

    _state.crypto_cards_llm = make_crypto_cards_llm_client()
    logger.info("[startup] crypto_cards LLM: ready (CRYPTO_CARDS_OPENROUTER_API_KEY)")

    _state.crypto_cards_cfg = CryptoCardsExtractionConfig(
        pre_filter_db_path=crypto_cards_db_path,
        pre_filter_enabled=bool(_state.crypto_cards_glossary),
    )
    logger.info(
        "[startup] crypto_cards pipeline ready: pre_filter=%s stage1=%s judge=%s",
        _state.crypto_cards_cfg.pre_filter_enabled,
        _state.crypto_cards_cfg.stage1_enabled,
        _state.crypto_cards_cfg.judge_enabled,
    )

    # ── Merchant gate (Haiku classifier, post-judge) ────────────────────
    _state.merchant_gate_cfg = MerchantGateConfig()
    logger.info(
        "[startup] merchant gate ready: model=%s",
        _state.merchant_gate_cfg.model,
    )

    # ── Buyer anti-filter (stopwords + glossary double-gate) ─────────────
    if buyer_af_enabled:
        stopwords_path = str(project_root / "data" / "buyer_stopwords.json")
        _state.buyer_stopwords = load_stopwords(stopwords_path)
        from intent_filter import load_glossary_terms
        _state.buyer_glossary_terms = load_glossary_terms(_state.cfg.pre_filter_db_path)
        logger.info(
            "[startup] buyer anti-filter=ON stopwords=%d glossary_terms=%d",
            len(_state.buyer_stopwords), len(_state.buyer_glossary_terms),
        )
    else:
        _state.buyer_stopwords = None
        _state.buyer_glossary_terms = None
        logger.info("[startup] buyer anti-filter=OFF")

    _log_startup_config()

    yield

    if _state.listener_task:
        _state.listener_task.cancel()
        await asyncio.gather(_state.listener_task, return_exceptions=True)
    await _state.pool.close()


security = HTTPBasic()
DOCS_USER = os.environ.get("DOCS_USER", "admin")
DOCS_PASS = os.environ.get("DOCS_PASS", "changeme")

import secrets
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.openapi.utils import get_openapi

security = HTTPBasic()

DOCS_LOGIN = os.getenv("DOCS_LOGIN")
DOCS_PASSWORD = os.getenv("DOCS_PASSWORD")

def require_auth(credentials: HTTPBasicCredentials = Depends(security)):
    ok_user = secrets.compare_digest(credentials.username, DOCS_LOGIN)
    ok_pass = secrets.compare_digest(credentials.password, DOCS_PASSWORD)
    if not (ok_user and ok_pass):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unauthorized",
            headers={"WWW-Authenticate": "Basic"},
        )

app = FastAPI(
    title="Lead Classifier",
    description="Parallel buyer + provider classification via glossary pipelines.",
    version="2.0.0",
    lifespan=lifespan,
    #docs_url=None,       # Отключает /docs (Swagger UI)
    #redoc_url=None,      # Отключает /redoc
    #openapi_url=None,    # Отключает /openapi.json (схему API)
)


#@app.get("/docs", include_in_schema=False)
#async def custom_docs(credentials: HTTPBasicCredentials = Depends(security)):
#    require_auth(credentials)
#    return get_swagger_ui_html(openapi_url="/openapi.json", title="API Docs")

#@app.get("/openapi.json", include_in_schema=False)
#async def custom_openapi(credentials: HTTPBasicCredentials = Depends(security)):
#    require_auth(credentials)
#    return get_openapi(title="Lead Classifier", version="2.0.0", routes=app.routes)

# ---------------------------------------------------------------------------
# Request / response schemas
# ---------------------------------------------------------------------------

class ContextMessage(BaseModel):
    """One surrounding message passed as context."""

    message_id: Optional[int] = None
    date: Optional[datetime] = None
    text: Optional[str] = None
    username: Optional[str] = None

    def to_message(self) -> Message:
        return Message(
            message_id=self.message_id,
            date=self.date,
            text=self.text,
            username=self.username,
            group_id=None,
            user_id=None,
            first_name=None,
            last_name=None,
        )


class ClassifyRequest(BaseModel):
    """Body for POST /classify."""

    text: str = Field(..., description="Raw message text to classify.")
    group_id: Optional[int] = Field(None, description="Telegram group / chat identifier.")
    message_id: Optional[int] = Field(None, description="Upstream message identifier.")
    username: Optional[str] = Field(None, description="Sender handle.")
    timestamp: Optional[datetime] = Field(None, description="Message datetime (ISO 8601).")
    context: Optional[list[ContextMessage]] = Field(
        None,
        description=(
            "Optional surrounding messages (e.g. a few before/after). "
            "When omitted the classifier runs with no surrounding context."
        ),
    )


# ---------------------------------------------------------------------------
# DB helpers
# ---------------------------------------------------------------------------

def _jsonb(value) -> str:
    """Serialise list fields to JSON strings for asyncpg JSONB params."""
    return json.dumps(value, ensure_ascii=False)


def _parse_dt(value) -> Optional[datetime]:
    """Convert ISO string timestamp from classifier output back to datetime."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None


async def _persist_buyer(group_id: Optional[int], result: dict) -> dict:
    """Write buyer classification result to PostgreSQL."""
    try:
        async with _state.pool.acquire() as conn:
            # Normalize only confirmed leads; MISTAKE / non-lead rows keep raw values.
            if result.get("verdict") == "REAL_LEAD":
                result["geo"], result["payment_methods_mentioned"] = await process_geo(
                    message_id=result.get("message_id"),
                    raw_geo_list=result.get("geo") or [],
                    payment_methods=result.get("payment_methods_mentioned") or [],
                    conn=conn,
                )
            row = await conn.fetchrow(
                _UPSERT_SQL,
                group_id,  # $1
                result.get("message_id"),  # $2
                _parse_dt(result.get("timestamp")),  # $3
                result.get("username"),  # $4
                result.get("text"),  # $5
                result.get("is_lead"),  # $6
                result.get("confidence"),  # $7
                result.get("lead_type") or "none",  # $8
                result.get("intent"),  # $9
                result.get("interest_level"),  # $10
                _jsonb(normalize_verticals(result.get("vertical") or [])),  # $11
                _jsonb(result.get("geo") or []),  # $12
                _jsonb(result.get("payment_methods_mentioned") or []),  # $13
                result.get("evidence_quote"),  # $14
                result.get("rationale"),  # $15
                _jsonb(result.get("glossary_terms_seen") or []),  # $16
                result.get("elapsed_ms"),  # $17
                result.get("verdict"),  # $18
                result.get("judge_reason"),  # $19
                None,  # $20 company
                None,  # $21 position
                "buyer",  # $22 pipeline
                "ok",  # $23 db_write_status
                None,  # $24 db_write_error
                result.get("is_merchant"),  # $25 is_merchant
                result.get("certainty"),  # $26 certainty
                result.get("gate_uncertainty_reason"),  # $27 gate_uncertainty_reason
            )
        result["db_write_status"] = "ok"
        result["db_write_error"] = None
        result["db_id"] = row["id"] if row else None

    except Exception as exc:
        error_msg = str(exc)
        logger.error("DB write failed for message_id=%s: %s", result.get("message_id"), error_msg)
        result["db_write_status"] = "failed"
        result["db_write_error"] = error_msg

    return result


def _provider_stage_desc(client) -> str:
    """Human-readable model of a provider stage for the startup log / status endpoint."""
    if client is None:
        return "(same as provider LLM)"
    if hasattr(client, "stats"):
        st = client.stats()
        return (f"{st['model']} via Anthropic API (fallback: {st['fallback_model']}; "
                f"served primary={st['primary_calls']} fallback={st['fallback_calls']})")
    return str(client.model)


async def _persist_provider(group_id: Optional[int], result: dict, source_lead_id: Optional[int] = None) -> dict:
    """Write provider classification result to PostgreSQL.

    Reuses the same classified_messages_dirty table with lead_type='psp_provider'.
    Only writes confirmed providers (is_provider=True, verdict != MISTAKE).
    """
    is_provider = result.get("is_provider")
    verdict = result.get("verdict")

    if not is_provider or verdict == "MISTAKE":
        result["db_write_status"] = "skipped"
        result["db_write_error"] = None
        result["db_id"] = None
        return result

    # Parse list fields from comma-separated strings back to lists
    def _to_list(val):
        if isinstance(val, list):
            return val
        if isinstance(val, str) and val.strip():
            return [x.strip() for x in val.split(",") if x.strip()]
        return []

    try:
        async with _state.pool.acquire() as conn:

            # ── Cross-user text dedup ─────────────────────────────────────────
            text = (result.get("text") or "").strip()
            if len(text) > 100:
                import hashlib
                text_hash = hashlib.md5(text.lower().encode()).hexdigest()
                existing = await conn.fetchrow(
                    f"""
                    SELECT id FROM {_TABLE_PREFIX}classified_messages_dirty
                    WHERE lead_type = 'psp_provider'
                    AND md5(lower(trim(text))) = $1
                    LIMIT 1
                    """,
                    text_hash,
                )
                if existing:
                    logger.info(
                        "[provider] cross-user duplicate message_id=%s existing_id=%s",
                        result.get("message_id"), existing["id"],
                    )
                    # Записуємо як MISTAKE з поясненням
                    result["verdict"] = "MISTAKE"
                    result["certainty"] = None
                    result["gate_uncertainty_reason"] = None
                    result["judge_reason"] = f"[multiacc duplicate of id={existing['id']}]"
                    result["rationale"] = f"[multiacc duplicate of id={existing['id']}]"
                    result["db_id"] = existing["id"]

            # ── Persist ───────────────────────────────────────────────────────
            geo_list = _to_list(result.get("geo"))
            methods_list = _to_list(result.get("methods"))

            geo_processed, known_methods = await process_geo(
                message_id=result.get("message_id"),
                raw_geo_list=geo_list,
                payment_methods=methods_list,
                conn=conn,
            )

            row = await conn.fetchrow(
                _UPSERT_SQL,
                group_id,
                result.get("message_id"),
                _parse_dt(result.get("timestamp")),
                result.get("username"),
                result.get("text"),
                True,
                result.get("confidence"),
                "psp_provider",
                None,
                None,
                _jsonb(normalize_verticals(_to_list(result.get("vertical")))),
                _jsonb(geo_processed or geo_list),
                _jsonb(known_methods),
                result.get("evidence_quote"),
                result.get("rationale"),
                _jsonb(_to_list(result.get("glossary_terms_seen"))),
                result.get("elapsed_ms"),
                result.get("verdict"),
                result.get("judge_reason"),
                result.get("company"),
                result.get("position"),
                "provider",
                "ok",
                None,
                None,  # $25 is_merchant (N/A for provider pipeline)
                result.get("certainty"),                  # $26 certainty (codebook judge: CERTAIN | UNCERTAIN)
                result.get("gate_uncertainty_reason"),    # $27 judge_uncertain | gate_api_error
            )
        result["db_write_status"] = "ok"
        result["db_write_error"] = None
        result["db_id"] = row["id"] if row else None

    except Exception as exc:
        error_msg = str(exc)
        logger.error(
            "Provider DB write failed for message_id=%s: %s",
            result.get("message_id"), error_msg,
        )
        result["db_write_status"] = "failed"
        result["db_write_error"] = error_msg

    return result


# ---------------------------------------------------------------------------
# SQL — traffic upsert (separate from buyer/provider — has traffic_source, pricing_model)
# ---------------------------------------------------------------------------

def _to_list(value) -> list:
    """Coerce None / str / list to a plain list (used by all persist helpers)."""
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]

_TRAFFIC_UPSERT_SQL = f"""
INSERT INTO {_TABLE_PREFIX}classified_messages_dirty (
    group_id, message_id, timestamp, username, text,
    is_lead, confidence, lead_type,
    vertical, geo,
    traffic_source, pricing_model,
    evidence_quote, rationale, glossary_terms_seen, elapsed_ms,
    verdict, judge_reason,
    pipeline,
    db_write_status, db_write_error,
    certainty, gate_uncertainty_reason,
    is_merchant,
    classified_at
) VALUES (
    $1,  $2,  $3,  $4,  $5,
    $6,  $7,  $8,
    $9,  $10,
    $11, $12,
    $13, $14, $15, $16,
    $17, $18,
    $19,
    $20, $21,
    $22, $23,
    $24,
    NOW()
)
ON CONFLICT ON CONSTRAINT {_TABLE_PREFIX}uq_group_message_leadtype DO UPDATE SET
    timestamp             = EXCLUDED.timestamp,
    username              = EXCLUDED.username,
    text                  = EXCLUDED.text,
    is_lead               = EXCLUDED.is_lead,
    confidence            = EXCLUDED.confidence,
    lead_type             = EXCLUDED.lead_type,
    vertical              = EXCLUDED.vertical,
    geo                   = EXCLUDED.geo,
    traffic_source        = EXCLUDED.traffic_source,
    pricing_model         = EXCLUDED.pricing_model,
    evidence_quote        = EXCLUDED.evidence_quote,
    rationale             = EXCLUDED.rationale,
    glossary_terms_seen   = EXCLUDED.glossary_terms_seen,
    elapsed_ms            = EXCLUDED.elapsed_ms,
    verdict               = EXCLUDED.verdict,
    judge_reason          = EXCLUDED.judge_reason,
    pipeline              = EXCLUDED.pipeline,
    db_write_status       = EXCLUDED.db_write_status,
    db_write_error        = EXCLUDED.db_write_error,
    certainty             = EXCLUDED.certainty,
    gate_uncertainty_reason = EXCLUDED.gate_uncertainty_reason,
    is_merchant           = EXCLUDED.is_merchant,
    classified_at         = NOW()
RETURNING id;
"""


async def _persist_traffic(group_id: Optional[int], result: dict) -> dict:
    """Write traffic classification result to PostgreSQL.

    Only writes rows where verdict is TRAFFIC_PROVIDER or TRAFFIC_LEAD.
    Skips MISTAKE and non-leads to keep the table clean.
    Also performs cross-user text dedup: same text from different users
    in the same lead_type → mark as multiacc duplicate.
    """
    import hashlib

    verdict = result.get("verdict")
    lead_type = result.get("lead_type")

    # Only persist confirmed traffic leads
    if verdict not in ("TRAFFIC_PROVIDER", "TRAFFIC_LEAD"):
        result["db_write_status"] = "skipped"
        result["db_write_error"] = None
        return result

    try:
        async with _state.pool.acquire() as conn:

            # ── Cross-user text dedup ─────────────────────────────────────────
            text = result.get("text") or ""
            if text.strip():
                text_hash = hashlib.md5(text.lower().encode()).hexdigest()
                existing = await conn.fetchrow(
                    f"""
                    SELECT id FROM {_TABLE_PREFIX}classified_messages_dirty
                    WHERE lead_type = $1
                    AND md5(lower(trim(text))) = $2
                    LIMIT 1
                    """,
                    lead_type,
                    text_hash,
                )
                if existing:
                    logger.info(
                        "[traffic] cross-user duplicate message_id=%s existing_id=%s",
                        result.get("message_id"), existing["id"],
                    )
                    result["verdict"] = "MISTAKE"
                    result["judge_reason"] = f"[multiacc duplicate of id={existing['id']}]"
                    result["rationale"]    = f"[multiacc duplicate of id={existing['id']}]"
                    result["db_id"] = existing["id"]
                    result["db_write_status"] = "skipped"
                    result["db_write_error"]  = None
                    return result

            # ── Geo normalisation ─────────────────────────────────────────────
            geo_list = _to_list(result.get("geo"))
            geo_processed, _ = await process_geo(
                message_id=result.get("message_id"),
                raw_geo_list=geo_list,
                payment_methods=[],
                conn=conn,
            )

            # ── Write ─────────────────────────────────────────────────────────
            row = await conn.fetchrow(
                _TRAFFIC_UPSERT_SQL,
                group_id,                                           # $1
                result.get("message_id"),                           # $2
                _parse_dt(result.get("timestamp")),                 # $3
                result.get("username"),                             # $4
                result.get("text"),                                 # $5
                result.get("is_lead", False),                       # $6
                {"high": 0.9, "medium": 0.6, "low": 0.3}.get(result.get("confidence") or "", None),  # $7
                lead_type,                                          # $8
                _jsonb(normalize_verticals(_to_list(result.get("vertical")))),  # $9
                _jsonb(geo_processed or geo_list),                  # $10
                _jsonb(_to_list(result.get("traffic_source"))),     # $11
                _jsonb(_to_list(result.get("pricing_model"))),      # $12
                result.get("evidence_quote"),                       # $13
                result.get("rationale"),                            # $14
                _jsonb(_to_list(result.get("glossary_terms_seen"))),# $15
                result.get("elapsed_ms"),                           # $16
                result.get("verdict"),                              # $17
                " | ".join(filter(None, [result.get("judge_reason"),
                                         result.get("gate_reason")])) or None,  # $18
                "traffic",                                          # $19 pipeline
                "ok",                                               # $20
                None,                                               # $21
                result.get("certainty"),                            # $22 certainty
                result.get("gate_uncertainty_reason"),              # $23 gate_uncertainty_reason
                result.get("is_merchant"),                          # $24 is_merchant
            )

        result["db_write_status"] = "ok"
        result["db_write_error"]  = None
        result["db_id"] = row["id"] if row else None

    except Exception as exc:
        error_msg = str(exc)
        logger.error(
            "Traffic DB write failed for message_id=%s: %s",
            result.get("message_id"), error_msg,
        )
        result["db_write_status"] = "failed"
        result["db_write_error"]  = error_msg

    return result


# ---------------------------------------------------------------------------
# SQL — crypto cards direct write to client_ready_leads
# ---------------------------------------------------------------------------

_CRYPTO_CARDS_UPSERT_SQL = f"""
INSERT INTO {_TABLE_PREFIX}client_ready_leads (
    username, text, msg_timestamp,
    lead_type, vertical, geo,
    notes, approved_by, source_lead_id
) VALUES (
    $1, $2, $3,
    $4, $5, $6,
    $7, $8, $9
)
RETURNING id;
"""


async def _persist_crypto_cards(group_id: Optional[int], result: dict) -> dict:
    """Write crypto cards lead directly to client_ready_leads.

    Bypasses classified_messages_dirty entirely.
    Only writes REAL_CARD_SEEKER and REAL_CARD_PROVIDER verdicts.
    notes format: [confidence: high | warmth] "quote" — Stage4 notes
    """
    import hashlib

    verdict   = result.get("verdict")
    lead_type = result.get("lead_type")

    if verdict not in ("REAL_CARD_SEEKER", "REAL_CARD_PROVIDER"):
        result["db_write_status"] = "skipped"
        result["db_write_error"]  = None
        return result

    # Build combined notes field
    conf_label   = result.get("confidence") or "low"
    warmth_label = "warmth" if lead_type == "card_seeker" else "overlap"
    evidence     = result.get("evidence_quote") or ""
    stage4_notes = result.get("notes") or ""
    notes_combined = (
        f"[confidence: {conf_label} | {warmth_label}] "
        f"\"{evidence}\" — {stage4_notes}"
    )

    conf_numeric = {"high": 0.9, "medium": 0.6, "low": 0.3}.get(conf_label, 0.3)

    try:
        async with _state.pool.acquire() as conn:

            # ── Cross-user text dedup ─────────────────────────────────────────
            text = result.get("text") or ""
            if text.strip():
                text_hash = hashlib.md5(text.lower().encode()).hexdigest()
                existing = await conn.fetchrow(
                    f"""
                    SELECT id FROM {_TABLE_PREFIX}client_ready_leads
                    WHERE lead_type = $1
                    AND md5(lower(trim(text))) = $2
                    LIMIT 1
                    """,
                    lead_type,
                    text_hash,
                )
                if existing:
                    logger.info(
                        "[crypto_cards] cross-user duplicate message_id=%s existing_id=%s",
                        result.get("message_id"), existing["id"],
                    )
                    result["db_id"]           = existing["id"]
                    result["db_write_status"] = "skipped"
                    result["db_write_error"]  = None
                    return result

            # ── Write ─────────────────────────────────────────────────────────
            row = await conn.fetchrow(
                _CRYPTO_CARDS_UPSERT_SQL,
                result.get("username"),             # $1
                text,                               # $2
                _parse_dt(result.get("timestamp")), # $3
                lead_type,                          # $4
                _jsonb(["crypto_cards"]),            # $5 vertical (fixed)
                _jsonb([]),                          # $6 geo (not extracted v1)
                notes_combined,                     # $7
                "huyochok",                         # $8 approved_by
                result.get("message_id") or 0,                               # $9 source_lead_id
            )

        result["db_write_status"] = "ok"
        result["db_write_error"]  = None
        result["db_id"] = row["id"] if row else None

    except Exception as exc:
        error_msg = str(exc)
        logger.error(
            "Crypto Cards DB write failed for message_id=%s: %s",
            result.get("message_id"), error_msg,
        )
        result["db_write_status"] = "failed"
        result["db_write_error"]  = error_msg

    return result


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@app.post("/classify")
async def classify(body: ClassifyRequest) -> dict:
    cfg = _state.cfg

    context: list[Message] | None = None
    if body.context is not None:
        context = [msg.to_message() for msg in body.context]

    async def _run():
        import time
        t_start = time.perf_counter()
        try:
            logger.info(
                "[classify] ━━━ START message_id=%s username=%r "
                "group_id=%s text_len=%d ━━━",
                body.message_id, body.username,
                body.group_id, len(body.text or ""),
            )
            logger.debug("[classify] text preview: %r",
                         (body.text or "")[:120].replace("\n", " "))

            # ── Dedup ─────────────────────────────────────────────────────
            async with _state.pool.acquire() as conn:
                is_dup = await is_duplicate(
                    body.username, body.text, body.timestamp, conn
                )
                if is_dup:
                    logger.info(
                        "[classify] DUPLICATE skipped message_id=%s username=%r",
                        body.message_id, body.username,
                    )
                    await conn.execute(
                        _UPSERT_SQL,
                        body.group_id, body.message_id, body.timestamp,  # $1, $2, $3
                        body.username, body.text,  # $4, $5
                        False, None, "none", None, None,  # $6, $7, $8, $9, $10
                        _jsonb([]), _jsonb([]), _jsonb([]),  # $11, $12, $13
                        None,  # $14 evidence_quote
                        f"[duplicate text='{(body.text or '').strip()[:50]}'"
                        f" user={body.username}]",  # $15 rationale
                        _jsonb([]), None, None, None,  # $16, $17, $18, $19
                        None,  # $20 company
                        None,  # $21 position
                        "dedup",  # $22 pipeline
                        "ok",  # $23 db_write_status
                        None,  # $24 db_write_error
                        None,  # $25 is_merchant
                        None,  # $26 certainty
                        None,  # $27 gate_uncertainty_reason
                    )
                    return

            if _state.banned_cache.is_banned(body.username):
                logger.info("[classify] banned username=%r message_id=%s", body.username, body.message_id)
                return

            if await check_scam(
                    text=body.text,
                    group_id=body.group_id,
                    message_id=body.message_id,
                    timestamp=body.timestamp,
                    username=body.username,
                    conn_pool=_state.pool,
            ):
                logger.info("[classify] scam detected, pipeline stopped message_id=%s", body.message_id)
                return

            logger.info(
                "[classify] dedup=ok → starting parallel pipelines message_id=%s",
                body.message_id,
            )

            # ── Buyer pipeline enrichment (group context + bio) ──────────
            group_context_block = _build_group_block(body.group_id)
            bio_block = ""
            if getattr(_state, "_buyer_bio_enabled", False):
                bio_text = await _fetch_bio(body.username, _state.pool)
                if bio_text:
                    bio_block = _BIO_CONTEXT_TEMPLATE.format(bio_text=bio_text.strip())

            # ── Buyer anti-filter (stopword + no PSP term → block) ───────
            buyer_blocked_by_af = False
            if _state.buyer_stopwords is not None:
                buyer_blocked_by_af = anti_filter(
                    body.text, _state.buyer_stopwords, _state.buyer_glossary_terms,
                )
                if buyer_blocked_by_af:
                    logger.info(
                        "[buyer] ANTI-FILTER blocked message_id=%s",
                        body.message_id,
                    )

            async def _af_blocked_result():
                return {
                    "message_id": body.message_id,
                    "username": body.username,
                    "timestamp": str(body.timestamp) if body.timestamp else None,
                    "text": body.text,
                    "is_lead": False,
                    "confidence": None,
                    "lead_type": "none",
                    "intent": None,
                    "interest_level": None,
                    "vertical": [],
                    "geo": [],
                    "payment_methods_mentioned": [],
                    "evidence_quote": None,
                    "rationale": "[blocked by buyer anti-filter: stopword present, no PSP term]",
                    "glossary_terms_seen": [],
                    "elapsed_ms": 0,
                    "verdict": None,
                    "judge_reason": None,
                    "certainty": None,
                    "gate_uncertainty_reason": None,
                }

            # ── Classify all four pipelines in parallel ────────────────────
            _raw = await asyncio.gather(
                _af_blocked_result() if buyer_blocked_by_af else asyncio.to_thread(
                    classify_single_message,
                    text=body.text,
                    glossary=_state.glossary,
                    llm=_state.llm,
                    cfg=cfg,
                    message_id=body.message_id,
                    username=body.username,
                    timestamp=body.timestamp,
                    context=context,
                    rag_index=_state.rag_index,
                    judge_system=_state.judge_system,
                    group_context_block=group_context_block,
                    bio_block=bio_block,
                    stage1_llm=_state.buyer_stage1_llm,
                    gate_llm=_state.buyer_gate_llm,
                    judge_llm=_state.buyer_judge_llm,
                ),
                asyncio.to_thread(
                    classify_provider_message,
                    text=body.text,
                    glossary=_state.provider_glossary,
                    llm=_state.provider_llm,
                    cfg=_state.provider_cfg,
                    message_id=body.message_id,
                    username=body.username,
                    timestamp=body.timestamp,
                    context=context,
                    extractor=_state.provider_extractor,
                    judge_llm=_state.provider_judge_llm,
                ),
                asyncio.to_thread(
                    classify_traffic_message,
                    body.text,
                    _state.traffic_glossary,
                    _state.traffic_llm,
                    _state.traffic_cfg,
                    message_id=body.message_id,
                    username=body.username,
                    timestamp=body.timestamp,
                    context=context,
                ),
                asyncio.to_thread(
                    classify_crypto_cards_message,
                    body.text,
                    _state.crypto_cards_glossary,
                    _state.crypto_cards_llm,
                    _state.crypto_cards_cfg,
                    message_id=body.message_id,
                    username=body.username,
                    timestamp=body.timestamp,
                ),
                return_exceptions=True,
            )

            buyer_result        = _raw[0] if not isinstance(_raw[0], BaseException) else None
            provider_result     = _raw[1] if not isinstance(_raw[1], BaseException) else None
            traffic_result      = _raw[2] if not isinstance(_raw[2], BaseException) else None
            crypto_cards_result = _raw[3] if not isinstance(_raw[3], BaseException) else None

            if isinstance(_raw[0], BaseException):
                logger.error("[buyer] PIPELINE ERROR message_id=%s: %s",
                             body.message_id, _raw[0], exc_info=_raw[0])
            if isinstance(_raw[1], BaseException):
                logger.error("[provider] PIPELINE ERROR message_id=%s: %s",
                             body.message_id, _raw[1], exc_info=_raw[1])
            if isinstance(_raw[2], BaseException):
                logger.error("[traffic] PIPELINE ERROR message_id=%s: %s",
                             body.message_id, _raw[2], exc_info=_raw[2])
            if isinstance(_raw[3], BaseException):
                logger.error("[crypto_cards] PIPELINE ERROR message_id=%s: %s",
                             body.message_id, _raw[3], exc_info=_raw[3])

            # ── Buyer Result & Persist ────────────────────────────────────
            if buyer_result is not None:
                is_lead = buyer_result.get("is_lead")
                verdict = buyer_result.get("verdict")
                lead_type = buyer_result.get("lead_type")
                conf = buyer_result.get("confidence")
                elapsed = buyer_result.get("elapsed_ms", 0)
                logger.info(
                    "[buyer] done message_id=%s is_lead=%s lead_type=%s "
                    "verdict=%s confidence=%s elapsed=%.0fms",
                    body.message_id, is_lead, lead_type,
                    verdict, conf, elapsed or 0,
                )
                if is_lead and verdict != "MISTAKE":
                    logger.info(
                        "[buyer] LEAD ✓ message_id=%s vertical=%s geo=%s methods=%s certainty=%s",
                        body.message_id,
                        buyer_result.get("vertical"),
                        buyer_result.get("geo"),
                        buyer_result.get("payment_methods_mentioned"),
                        buyer_result.get("certainty"),
                    )
                else:
                    logger.info(
                        "[buyer] not a lead message_id=%s rationale=%s",
                        body.message_id,
                        (buyer_result.get("rationale") or "")[:100],
                    )

                # ── Merchant gate (post-judge, pre-persist) ──────────────
                if is_lead and verdict == "REAL_LEAD":
                    try:
                        mg_label, _ = await asyncio.to_thread(
                            classify_merchant,
                            text=body.text,
                            username=body.username or "",
                            group_context_block=group_context_block,
                            bio_block=bio_block,
                            config=_state.merchant_gate_cfg,
                        )
                        buyer_result["is_merchant"] = mg_label == "direct_merchant"
                        logger.info(
                            "[merchant_gate] message_id=%s label=%s is_merchant=%s",
                            body.message_id, mg_label, buyer_result["is_merchant"],
                        )
                    except Exception as exc:
                        logger.error(
                            "[merchant_gate] FAILED message_id=%s: %s — defaulting to True",
                            body.message_id, exc,
                        )
                        buyer_result["is_merchant"] = True

                # Buyer Persist + Cascades
                try:
                    buyer_result = await _persist_buyer(
                        body.group_id, buyer_result
                    )
                    db_ok = buyer_result.get("db_write_status") == "ok"
                    logger.info(
                        "[buyer] persisted message_id=%s db_ok=%s db_id=%s",
                        body.message_id, db_ok, buyer_result.get("db_id"),
                    )

                    is_lead = buyer_result.get("is_lead")
                    verdict = buyer_result.get("verdict")

                    if (not is_lead or verdict == "MISTAKE") and db_ok:
                        source = buyer_result.get("db_id")

                        # Crypto buyer
                        logger.info("[cascade] crypto_buyer start message_id=%s", body.message_id)
                        crypto_ok = await classify_crypto_buyer_single_message(
                            text=body.text,
                            source_lead_id=source,
                            message_id=body.message_id,
                            username=body.username,
                            conn_pool=_state.pool,
                        )
                        logger.info("[cascade] crypto_buyer done message_id=%s classified=%s", body.message_id, crypto_ok)

                        if not crypto_ok:
                            # Casino
                            logger.info("[cascade] casino start message_id=%s", body.message_id)
                            casino_ok = await run_casino_classifier(
                                text=body.text,
                                source_lead_id=source,
                                message_id=body.message_id,
                                username=body.username,
                                timestamp=body.timestamp,
                                conn_pool=_state.pool,
                            )
                            logger.info("[cascade] casino done message_id=%s classified=%s", body.message_id, casino_ok)

                            if not casino_ok:
                                # IBAN
                                logger.info("[cascade] iban start message_id=%s", body.message_id)
                                iban_ok = await run_iban_lead_classifier(
                                    text=body.text,
                                    source_lead_id=source,
                                    message_id=body.message_id,
                                    username=body.username,
                                    timestamp=body.timestamp,
                                    conn_pool=_state.pool,
                                )
                                logger.info("[cascade] iban done message_id=%s classified=%s", body.message_id, iban_ok)

                                if not iban_ok:
                                    logger.info("[cascade] no classifier matched message_id=%s", body.message_id)

                except Exception as exc:
                    logger.error(
                        "[buyer] persist/cascade FAILED message_id=%s: %s",
                        body.message_id, exc, exc_info=True,
                    )

            # ── 2. Provider Result & Persist ─────────────────────────────
            if provider_result is not None:
                is_prov = provider_result.get("is_provider")
                verdict = provider_result.get("verdict")
                conf = provider_result.get("confidence")
                elapsed = provider_result.get("elapsed_ms", 0)
                rationale = provider_result.get("rationale", "")

                logger.info(
                    "[provider] done message_id=%s is_provider=%s "
                    "verdict=%s certainty=%s confidence=%s elapsed=%.0fms",
                    body.message_id, is_prov, verdict, provider_result.get("certainty"), conf, elapsed or 0,
                )

                if is_prov and verdict == "REAL_PROVIDER":
                    logger.info(
                        "[provider] PROVIDER ✓ message_id=%s certainty=%s reason=%s "
                        "company=%r position=%r geo=%s vertical=%s methods=%s",
                        body.message_id,
                        provider_result.get("certainty"),
                        provider_result.get("gate_uncertainty_reason"),
                        provider_result.get("company"),
                        provider_result.get("position"),
                        provider_result.get("geo"),
                        provider_result.get("vertical"),
                        provider_result.get("methods"),
                    )
                    logger.info(
                        "[provider] evidence: %r",
                        provider_result.get("evidence_quote", "")[:120],
                    )
                    logger.info(
                        "[provider] judge_reason: %s",
                        provider_result.get("judge_reason", ""),
                    )
                elif is_prov and verdict == "MISTAKE":
                    logger.info(
                        "[provider] judge REJECTED message_id=%s "
                        "judge_reason=%s",
                        body.message_id,
                        provider_result.get("judge_reason", ""),
                    )
                else:
                    logger.info(
                        "[provider] not a provider message_id=%s "
                        "rationale=%s",
                        body.message_id,
                        (rationale or "")[:100],
                    )

                # Provider Persist
                try:
                    provider_result = await _persist_provider(
                        body.group_id, provider_result,
                        source_lead_id=(
                            buyer_result.get("db_id") if buyer_result else None
                        ),
                    )
                    logger.info(
                        "[provider] persisted message_id=%s "
                        "db_status=%s db_id=%s",
                        body.message_id,
                        provider_result.get("db_write_status"),
                        provider_result.get("db_id"),
                    )
                except Exception as exc:
                    logger.error(
                        "[provider] persist FAILED message_id=%s: %s",
                        body.message_id, exc, exc_info=True,
                    )

            # ── 3. Traffic Result & Persist ───────────────────────────────
            if traffic_result is not None:
                verdict  = traffic_result.get("verdict")
                lead_type = traffic_result.get("lead_type")
                conf     = traffic_result.get("confidence")
                elapsed  = traffic_result.get("elapsed_ms", 0)

                logger.info(
                    "[traffic] done message_id=%s verdict=%s lead_type=%s "
                    "confidence=%s elapsed=%.0fms",
                    body.message_id, verdict, lead_type, conf, elapsed or 0,
                )

                if verdict in ("TRAFFIC_PROVIDER", "TRAFFIC_LEAD"):
                    logger.info(
                        "[traffic] LEAD ✓ message_id=%s lead_type=%s "
                        "vertical=%s geo=%s traffic_source=%s pricing_model=%s",
                        body.message_id,
                        lead_type,
                        traffic_result.get("vertical"),
                        traffic_result.get("geo"),
                        traffic_result.get("traffic_source"),
                        traffic_result.get("pricing_model"),
                    )
                    logger.info(
                        "[traffic] evidence: %r",
                        (traffic_result.get("evidence_quote") or "")[:120],
                    )
                    logger.info(
                        "[traffic] judge_reason: %s",
                        traffic_result.get("judge_reason", ""),
                    )
                    logger.info(
                        "[traffic] gate certainty=%s reason=%s | %s",
                        traffic_result.get("certainty"),
                        traffic_result.get("gate_uncertainty_reason"),
                        (traffic_result.get("gate_reason") or "")[:200],
                    )
                else:
                    logger.info(
                        "[traffic] not a lead message_id=%s rationale=%s",
                        body.message_id,
                        (traffic_result.get("rationale") or "")[:100],
                    )

                try:
                    traffic_result = await _persist_traffic(
                        body.group_id, traffic_result,
                    )
                    logger.info(
                        "[traffic] persisted message_id=%s db_status=%s db_id=%s",
                        body.message_id,
                        traffic_result.get("db_write_status"),
                        traffic_result.get("db_id"),
                    )
                except Exception as exc:
                    logger.error(
                        "[traffic] persist FAILED message_id=%s: %s",
                        body.message_id, exc, exc_info=True,
                    )

            # ── 4. Crypto Cards Result & Persist ──────────────────────────
            if crypto_cards_result is not None:
                verdict   = crypto_cards_result.get("verdict")
                lead_type = crypto_cards_result.get("lead_type")
                conf      = crypto_cards_result.get("confidence")
                elapsed   = crypto_cards_result.get("elapsed_ms", 0)

                logger.info(
                    "[crypto_cards] done message_id=%s verdict=%s lead_type=%s "
                    "confidence=%s elapsed=%.0fms",
                    body.message_id, verdict, lead_type, conf, elapsed or 0,
                )

                if verdict in ("REAL_CARD_SEEKER", "REAL_CARD_PROVIDER"):
                    logger.info(
                        "[crypto_cards] LEAD ✓ message_id=%s lead_type=%s "
                        "evidence=%r notes=%s",
                        body.message_id,
                        lead_type,
                        (crypto_cards_result.get("evidence_quote") or "")[:120],
                        (crypto_cards_result.get("notes") or "")[:100],
                    )
                else:
                    logger.info(
                        "[crypto_cards] not a lead message_id=%s rationale=%s",
                        body.message_id,
                        (crypto_cards_result.get("rationale") or "")[:100],
                    )

                try:
                    crypto_cards_result = await _persist_crypto_cards(
                        body.group_id, crypto_cards_result,
                    )
                    logger.info(
                        "[crypto_cards] persisted message_id=%s db_status=%s db_id=%s",
                        body.message_id,
                        crypto_cards_result.get("db_write_status"),
                        crypto_cards_result.get("db_id"),
                    )
                except Exception as exc:
                    logger.error(
                        "[crypto_cards] persist FAILED message_id=%s: %s",
                        body.message_id, exc, exc_info=True,
                    )

            t_total = (time.perf_counter() - t_start) * 1000
            logger.info("[classify] ━━━ DONE message_id=%s total=%.0fms ━━━", body.message_id, t_total)

        except Exception as exc:
            logger.error(
                "[classify] UNHANDLED ERROR message_id=%s: %s",
                body.message_id, exc, exc_info=True,
            )

    asyncio.create_task(_run())
    return {"status": "accepted", "message_id": body.message_id}

@app.get("/health")
async def health() -> dict:
    """Liveness check — also verifies DB connectivity."""
    try:
        async with _state.pool.acquire() as conn:
            await conn.fetchval("SELECT 1")
        db_status = "ok"
    except Exception as exc:
        db_status = f"error: {exc}"

    return {
        "status": "ok",
        "glossary_entries": len(_state.glossary),
        "provider_glossary_entries": len(_state.provider_glossary),
        "traffic_glossary_entries": len(_state.traffic_glossary),
        "crypto_cards_glossary_entries": len(_state.crypto_cards_glossary),
        "db": db_status,
    }

@app.get("/debug")
async def debug() -> dict:
    """Debug endpoint — shows current config and prompt previews."""
    import sys
    from PSP_providers_glossary_builder.provider_prompt import (
        _PROVIDER_STAGE1_SYSTEM,
        _PROVIDER_JUDGE_SYSTEM,
        PROVIDER_DEFINITION,
    )
    import PSP_providers_glossary_builder.provider_classifier as pc
    import PSP_providers_glossary_builder.provider_prompt as pp

    src = open(pc.__file__).read()

    return {
        "models": {
            "buyer_llm":           _state.llm.model,   # extractor
            "buyer_judge_llm":     _state.buyer_judge_llm.model if _state.buyer_judge_llm else _state.llm.model,
            "buyer_stage1_llm":    _state.buyer_stage1_llm.model if _state.buyer_stage1_llm else None,
            "buyer_gate_llm":      _state.buyer_gate_llm.model if _state.buyer_gate_llm else None,
            "provider_llm":        _state.provider_llm.model,
            "stage1_model":        _provider_stage_desc(_state.provider_stage1_llm),
            "extractor_model":     _provider_stage_desc(_state.provider_extractor_llm),
            "judge_model":         _provider_stage_desc(_state.provider_judge_llm),
            "judge_prompt":        _state.provider_cfg.judge_prompt,
            "traffic_stage1":      os.environ.get("TRAFFIC_STAGE1_MODEL", "(same as traffic_llm)"),
            "traffic_judge":       os.environ.get("TRAFFIC_JUDGE_MODEL", "(same as traffic_llm)"),
            "crypto_cards_stage1": os.environ.get("CRYPTO_CARDS_STAGE1_MODEL", "(same as crypto_cards_llm)"),
            "crypto_cards_judge":  os.environ.get("CRYPTO_CARDS_JUDGE_MODEL", "(same as crypto_cards_llm)"),
            "glossary_model":      os.environ.get("GLOSSARY_MODEL", "(not set)"),
        },
        "config": {
            "pre_filter_enabled":              _state.provider_cfg.pre_filter_enabled,
            "pre_filter_db_path":              _state.provider_cfg.pre_filter_db_path,
            "stage1_enabled":                  _state.provider_cfg.stage1_enabled,
            "judge_enabled":                   _state.provider_cfg.judge_enabled,
            "traffic_pre_filter_enabled":      _state.traffic_cfg.pre_filter_enabled,
            "traffic_pre_filter_db_path":      _state.traffic_cfg.pre_filter_db_path,
            "traffic_stage1_enabled":          _state.traffic_cfg.stage1_enabled,
            "traffic_judge_enabled":           _state.traffic_cfg.judge_enabled,
            "crypto_cards_pre_filter_enabled": _state.crypto_cards_cfg.pre_filter_enabled,
            "crypto_cards_pre_filter_db_path": _state.crypto_cards_cfg.pre_filter_db_path,
            "crypto_cards_stage1_enabled":     _state.crypto_cards_cfg.stage1_enabled,
            "crypto_cards_judge_enabled":      _state.crypto_cards_cfg.judge_enabled,
            "db_prefix":                       _TABLE_PREFIX or "(none)",
            "constraint":                      f"{_TABLE_PREFIX}uq_group_message_leadtype",
        },
        "glossary": {
            "buyer_entries":        len(_state.glossary),
            "provider_entries":     len(_state.provider_glossary),
            "traffic_entries":      len(_state.traffic_glossary),
            "crypto_cards_entries": len(_state.crypto_cards_glossary),
        },
        "prompt_files": {
            "provider_prompt_file":     pp.__file__,
            "provider_classifier_file": pc.__file__,
        },
        "prompt_previews": {
            "stage1_first_300":     _PROVIDER_STAGE1_SYSTEM[:300].replace("\n", " "),
            "judge_first_300":      _PROVIDER_JUDGE_SYSTEM[:300].replace("\n", " "),
            "definition_first_300": PROVIDER_DEFINITION[:300].replace("\n", " "),
        },
        "code_checks": {
            "PROVIDER_JUDGE_MODEL_in_code": "PROVIDER_JUDGE_MODEL" in src,
            "_run_provider_judge_in_code":  "_run_provider_judge" in src,
            "judge_enabled_in_code":        "judge_enabled" in src,
        },
        "loaded_modules": sorted([
            k for k in sys.modules
            if "provider" in k.lower() or "psp" in k.lower()
            or "traffic" in k.lower() or "crypto_cards" in k.lower()
        ]),
    }