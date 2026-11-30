"""Run the real provider pipeline on a CSV of messages and compare judge prompts on the SAME extractor output.

    python -X utf8 tools/provider_eval/run_eval.py --input in.csv --out out.csv --judges codebook,codebook_v4 [--workers 6]

Per message: prefilter -> stage1 -> extractor run ONCE; then every judge variant in --judges
(legacy | codebook | codebook_v4) is applied to that single decision. This removes extractor noise from the A/B comparison and
costs far less than running the whole pipeline once per variant.

in.csv: columns id,text.  out.csv: one row per id, columns label_<judge>, rules_<judge>, reason_<judge>, ... per judge.

Model routing (same as webhook.py): each stage is Anthropic-first (claude-haiku-5-5); on 400/429 AnthropicLLMClient switches
itself (sticky) to the same Haiku on OpenRouter; any other failure falls to the stage's previous client (gpt-4.1-nano).
The harness records the answering model for every call. Rows where a stage was answered by a non-Haiku model are marked
degraded=1 and re-run (up to --retries rounds), so a silent fallback to a weaker model cannot contaminate the comparison.
"""
from __future__ import annotations

import argparse
import csv
import dataclasses
import hashlib
import json
import logging
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
os.chdir(REPO)
from dotenv import load_dotenv  # noqa: E402

load_dotenv(REPO / ".env")
csv.field_size_limit(10**9)

from PSP_providers_glossary_builder import provider_classifier as pc  # noqa: E402
from PSP_providers_glossary_builder.provider_decision import ProviderExtractionConfig  # noqa: E402

_tl = threading.local()

# ---- extractor-decision cache: judge-prompt experiments must not pay for stage1 + extractor again ----
_CACHE: dict[str, dict] = {}
_CACHE_PATH: str | None = None
_cache_lock = threading.Lock()


def _ckey(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def _cache_load(path: str):
    global _CACHE_PATH
    _CACHE_PATH = path
    if path and os.path.exists(path):
        for line in open(path, encoding="utf-8"):
            try:
                o = json.loads(line)
                _CACHE[o["k"]] = o
            except Exception:  # noqa: BLE001
                pass
    print(f"cache: {len(_CACHE)} entries loaded from {path}")


def _cache_put(k: str, entry: dict):
    entry = dict(entry, k=k)
    with _cache_lock:
        _CACHE[k] = entry
        if _CACHE_PATH:
            with open(_CACHE_PATH, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + chr(10))


def _dec_from_dict(d: dict):
    from PSP_providers_glossary_builder.provider_decision import ProviderDecision
    names = {f.name for f in dataclasses.fields(ProviderDecision)}
    return ProviderDecision(**{k: v for k, v in d.items() if k in names})


class Recorder:
    """Transparent proxy around a stage client: records which model answered every call."""

    def __init__(self, inner, stage: str):
        self._inner, self._stage = inner, stage
        self.model = getattr(inner, "model", "?")

    def set_stage(self, s):
        return self._inner.set_stage(s)

    def _note(self, resp):
        calls = getattr(_tl, "calls", None)
        if calls is not None:
            calls.append((self._stage, getattr(resp, "model", "?")))

    def _err(self):
        calls = getattr(_tl, "calls", None)
        if calls is not None:
            calls.append((self._stage, "ERROR"))

    def complete(self, *a, **k):
        try:
            r = self._inner.complete(*a, **k)
        except Exception:
            self._err()
            raise
        self._note(r)
        return r

    def complete_json(self, *a, **k):
        try:
            data, r = self._inner.complete_json(*a, **k)
        except Exception:
            self._err()
            raise
        self._note(r)
        return data, r


def build_pipeline():
    db = str(REPO / "PSP_providers_glossary_builder/data/provider_glossary.db")
    glossary = pc.load_provider_glossary(db)
    provider_llm = pc.make_provider_llm_client()
    cfg = ProviderExtractionConfig(pre_filter_db_path=db)
    base_stage1 = pc.make_provider_stage_llm("PROVIDER_STAGE1_MODEL")
    base_judge = pc.make_provider_stage_llm("PROVIDER_JUDGE_MODEL")
    s1 = pc.make_provider_anthropic_stage_llm("PROVIDER_STAGE1_ANTHROPIC_MODEL", base_stage1 or provider_llm, "stage1") or base_stage1
    ex = pc.make_provider_anthropic_stage_llm("PROVIDER_EXTRACTOR_ANTHROPIC_MODEL", provider_llm, "extractor") or provider_llm
    jd = pc.make_provider_anthropic_stage_llm("PROVIDER_JUDGE_ANTHROPIC_MODEL", base_judge or provider_llm, "judge") or base_judge
    s1r, exr, jdr = Recorder(s1 or provider_llm, "stage1"), Recorder(ex, "extractor"), Recorder(jd or provider_llm, "judge")
    extractor = pc.ProviderExtractor(glossary=glossary, llm=exr, cfg=cfg, stage1_llm=s1r)
    return dict(extractor=extractor, s1=s1r, ex=exr, judge_llm=jdr)


def _is_haiku(model: str) -> bool:
    return "haiku" in (model or "").lower()


def _judge(variant: str, decision, llm) -> dict:
    """-> {label, verdict, certainty, gate_reason, reason, rules, first_rule, failed}"""
    if variant == "legacy":
        verdict, reason = pc._run_provider_judge(decision, llm)
        label = {"REAL_PROVIDER": "lead", "MISTAKE": "not_lead"}.get(verdict, "uncertain")
        return dict(label=label, verdict=verdict, certainty="", gate_reason="", reason=reason, rules="", first_rule="",
                    failed=int(verdict == "REVIEW"))
    verdict, reason, certainty, gate = pc._run_provider_judge_codebook(decision, llm, version=variant)
    label = "not_lead" if verdict == "MISTAKE" else ("uncertain" if certainty == "UNCERTAIN" else "lead")
    rules = ""
    if reason.startswith("[cb") and "]" in reason and ":" in reason:
        rules = reason.split("]", 1)[1].split(":", 1)[0].strip()
    return dict(label=label, verdict=verdict, certainty=certainty or "", gate_reason=gate or "", reason=reason,
                rules=rules, first_rule=rules.split(",")[0].strip() if rules else "", failed=int(gate == "gate_api_error"))


def run_one(pipe: dict, rid: str, text: str, variants: list[str]) -> dict:
    _tl.calls = []
    t0 = time.perf_counter()
    msg = pc.Message(message_id=None, date=None, text=text, username="anon", group_id=None, user_id=None,
                     first_name=None, last_name=None)
    ck = _ckey(text)
    hit = _CACHE.get(ck)
    if hit is not None:
        decision = None if hit.get("none") else _dec_from_dict(hit["decision"])
        out_cached = True
    else:
        decision = pipe["extractor"].extract_one(msg, context=[])
        out_cached = False
        pre_calls = list(_tl.calls)
        pre_degraded = any(not _is_haiku(m) for s_, m in pre_calls)
        pre_failed = bool(decision is not None and "[extraction failed" in (decision.rationale or ""))
        if not pre_degraded and not pre_failed:
            _cache_put(ck, {"none": True} if decision is None else {"decision": dataclasses.asdict(decision)})
    out = dict(id=rid, cached=int(out_cached))
    if decision is None:
        out["stage"] = "short_or_skipped"
        for v in variants:
            out[f"label_{v}"] = "not_lead"
    elif not decision.is_provider:
        r = decision.rationale or ""
        out["stage"] = ("prefilter" if "[pre-filtered" in r else "stage1" if "[stage1-filtered" in r
                        else "extraction_failed" if "[extraction failed" in r else "extractor_no")
        for v in variants:
            out[f"label_{v}"] = "not_lead"
    else:
        out["stage"] = "judge"
        out["extractor_conf"] = round(float(decision.confidence or 0), 2)
        for v in variants:
            j = _judge(v, decision, pipe["judge_llm"])
            for k in ("label", "verdict", "certainty", "gate_reason", "reason", "rules", "first_rule", "failed"):
                out[f"{k}_{v}"] = j[k] if k != "reason" else (j[k] or "").replace("\n", " ")
    calls = _tl.calls
    out["models"] = ";".join(sorted({f"{s}:{m}" for s, m in calls}))
    out["via_openrouter_haiku"] = int(any(m.startswith("anthropic/") for s, m in calls))
    out["degraded"] = int(any(not _is_haiku(m) for s, m in calls))
    out["extraction_failed"] = int(out["stage"] == "extraction_failed")
    out["judge_failed"] = int(any(out.get(f"failed_{v}") for v in variants))
    out["elapsed_s"] = round(time.perf_counter() - t0, 2)
    return out


def preflight() -> bool:
    """One tiny call per route so a dead key / model id shows up before the long run."""
    from glossary_builder.config import LLMConfig
    from glossary_builder.llm import AnthropicLLMClient
    model = os.environ.get("PROVIDER_JUDGE_ANTHROPIC_MODEL") or "claude-haiku-5-5"
    fallback_ok = False
    for label, force_or in (("anthropic direct", False), ("openrouter haiku (level-1 fallback)", True)):
        c = AnthropicLLMClient(LLMConfig(model=model, max_retries=2))
        c._fallback_active = force_or
        try:
            r = c.complete("Reply with the single word OK.", "ping", max_tokens=5)
            print(f"  [preflight] {label}: OK ({r.model})")
            fallback_ok = fallback_ok or force_or
        except Exception as e:  # noqa: BLE001
            print(f"  [preflight] {label}: FAILED {type(e).__name__}: {str(e)[:120]}")
    return fallback_ok


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--judges", default="codebook,codebook_v4", help="comma list of legacy|codebook|codebook_v4")
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--retries", type=int, default=2, help="extra rounds for degraded / failed rows")
    ap.add_argument("--skip-preflight", action="store_true")
    ap.add_argument("--cache", default="", help="jsonl file with cached stage1+extractor decisions (reused across judge variants)")
    a = ap.parse_args()
    if a.cache:
        _cache_load(a.cache)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    variants = [v.strip() for v in a.judges.split(",") if v.strip()]
    for v in variants:
        assert v in ("legacy", "codebook", "codebook_v4"), v

    rows = list(csv.DictReader(open(a.input, encoding="utf-8-sig", newline="")))
    if a.limit:
        rows = rows[: a.limit]
    print(f"input rows: {len(rows)} | judges: {variants} | workers: {a.workers}")
    if not a.skip_preflight and not preflight():
        print("PREFLIGHT FAILED: the OpenRouter Haiku fallback is not usable, aborting (--skip-preflight to override)")
        sys.exit(2)

    pipe = build_pipeline()
    results: dict[str, dict] = {}
    todo = {r["id"]: r["text"] for r in rows}
    for rnd in range(a.retries + 1):
        if not todo:
            break
        print(f"round {rnd}: {len(todo)} rows")
        with ThreadPoolExecutor(max_workers=a.workers) as ex:
            futs = {ex.submit(run_one, pipe, rid, txt, variants): rid for rid, txt in todo.items()}
            for i, f in enumerate(as_completed(futs), 1):
                rid = futs[f]
                try:
                    results[rid] = f.result()
                except Exception as e:  # noqa: BLE001
                    results[rid] = dict(id=rid, stage="harness_error", degraded=1, judge_failed=1, extraction_failed=0,
                                        **{f"label_{v}": "error" for v in variants}, err=str(e)[:200])
                if i % 50 == 0:
                    print(f"  {i}/{len(futs)}")
        todo = {rid: todo[rid] for rid, r in results.items()
                if (r.get("degraded") or r.get("judge_failed") or r.get("extraction_failed")) and rid in todo}
        if todo:
            print(f"  -> {len(todo)} rows degraded/failed" + (", will retry" if rnd < a.retries else " after all retries (kept, flagged)"))

    base = ["id", "stage", "extractor_conf", "cached"]
    per = [f"{k}_{v}" for v in variants for k in ("label", "verdict", "certainty", "gate_reason", "rules", "first_rule", "reason", "failed")]
    tail = ["models", "via_openrouter_haiku", "degraded", "extraction_failed", "judge_failed", "elapsed_s", "err"]
    with open(a.out, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=base + per + tail, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(results.get(r["id"], dict(id=r["id"], stage="missing")))
    res = list(results.values())
    n = len(res)
    print("\n== summary ==")
    print("stages:", {k: sum(1 for r in res if r.get("stage") == k) for k in sorted({r.get('stage', '?') for r in res})})
    for v in variants:
        print(f"labels[{v}]:", {k: sum(1 for r in res if r.get(f'label_{v}') == k) for k in ("lead", "uncertain", "not_lead", "error")})
    print(f"rows via OpenRouter Haiku fallback: {sum(1 for r in res if r.get('via_openrouter_haiku'))}/{n}")
    print(f"rows degraded (a stage answered by non-Haiku, e.g. nano) after retries: {sum(1 for r in res if r.get('degraded'))}/{n}")
    print(f"judge_failed: {sum(1 for r in res if r.get('judge_failed'))} | extraction_failed: {sum(1 for r in res if r.get('extraction_failed'))}")
    tot_in = tot_out = 0
    tot_cost = 0.0
    seen = set()
    for name, rec in (("stage1", pipe["s1"]), ("extractor", pipe["ex"]), ("judge", pipe["judge_llm"])):
        inner = rec._inner
        c = getattr(inner, "stats", None)
        if callable(c):
            print(f"{name} chain stats:", c())
        for cl in (getattr(inner, "primary", None), getattr(inner, "fallback", None), inner):
            u = getattr(cl, "usage", None)
            if u is not None and id(u) not in seen:
                seen.add(id(u))
                tot_in += u.input_tokens
                tot_out += u.output_tokens
                tot_cost += u.estimated_cost_usd
    print(f"tokens: input={tot_in:,} output={tot_out:,} | client-side estimated cost: ${tot_cost:.2f}")
    print("saved:", a.out)


if __name__ == "__main__":
    main()
