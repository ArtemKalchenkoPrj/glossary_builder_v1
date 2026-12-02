"""Run the REAL traffic pipeline on a CSV and compare judge variants on the SAME extractor output.

    python -X utf8 tools/traffic_eval/run_eval.py --input in.csv --out out.csv --judges legacy,codebook_v1 \
        [--cache cache.jsonl] [--workers 6] [--prefilter] [--limit N]

in.csv: columns id,text[,username][,truth]; truth (optional) in {seller, buyer, none} enables the error summary.

How it stays cheap and fair: the production function traffic_classifier.classify_traffic_message is called once per judge variant,
but the expensive deterministic stages are cached by text across variants and across runs (--cache):
  * stage1 micro-LLM, * full extractor, * certainty gate / mismatch resolver (keyed by model + text).
So a judge experiment pays only for the judge itself (plus gate calls the other variant has not made yet).
Variants differ only in TrafficExtractionConfig.judge_prompt(); the merchant gate is switched off (it never changes is_lead / verdict).

out.csv: one row per id: for each variant label / lead_type / certainty / uncertainty / rule (first) / rules / judge_reason.
label: lead | uncertain | not_lead   (not_lead = is_lead False at any stage)
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import logging
import os
import sys
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
os.chdir(REPO)
from dotenv import load_dotenv  # noqa: E402

load_dotenv(REPO / ".env")
csv.field_size_limit(10**9)

from Traffic_glossary_builder import traffic_classifier as tc  # noqa: E402
from Traffic_glossary_builder.traffic_decision import TrafficExtractionConfig  # noqa: E402

VARIANTS = ("legacy", "codebook_v1")

# ---- caches (thread-safe, optionally persisted as jsonl) ----------------------------------------------------------
_CACHE: dict[str, dict] = {}
_CACHE_PATH: str | None = None
_lock = threading.Lock()
_stats = Counter()


def _key(kind: str, *parts: str) -> str:
    return kind + ":" + hashlib.md5("\x1f".join(parts).encode("utf-8")).hexdigest()


def _cache_load(path: str):
    global _CACHE_PATH
    _CACHE_PATH = path
    if path and os.path.exists(path):
        for line in open(path, encoding="utf-8"):
            try:
                o = json.loads(line)
                _CACHE[o["k"]] = o["v"]
            except Exception:  # noqa: BLE001
                pass
    print(f"cache: {len(_CACHE)} entries loaded from {path}")


def _cached(kind: str, parts: tuple, fn):
    k = _key(kind, *parts)
    with _lock:
        if k in _CACHE:
            _stats[f"{kind}_hit"] += 1
            return _CACHE[k]
    v = fn()
    _stats[f"{kind}_call"] += 1
    if not (isinstance(v, dict) and v.get("_error")) and v != "_error":      # never cache failures
        with _lock:
            _CACHE[k] = v
            if _CACHE_PATH:
                with open(_CACHE_PATH, "a", encoding="utf-8") as f:
                    f.write(json.dumps({"k": k, "v": v}, ensure_ascii=False) + "\n")
    return v


def _install_caches():
    """Wrap the expensive, variant-independent stages of the production module."""
    orig_stage1, orig_full, orig_gate = tc._run_stage1, tc._run_full_llm, tc._call_gate

    def stage1(text, username, llm, cfg):
        return _cached("stage1", (text, username or ""), lambda: orig_stage1(text, username, llm, cfg))

    def full(text, username, llm, glossary_terms):
        return _cached("extractor", (text, username or "", ",".join(glossary_terms)),
                       lambda: orig_full(text, username, llm, glossary_terms))

    def gate(text, username, model):
        return _cached("gate", (text, username or "", model), lambda: orig_gate(text, username, model))

    tc._run_stage1, tc._run_full_llm, tc._call_gate = stage1, full, gate


class _Cfg(TrafficExtractionConfig):
    """Production config + a fixed judge variant, merchant gate off (does not affect the label)."""
    variant: str = "legacy"
    use_prefilter: bool = False

    def judge_prompt(self) -> str:                      # noqa: D401
        return self.variant

    def merchant_gate_enabled(self) -> bool:
        return False


def _cfg(variant: str, prefilter: bool) -> _Cfg:
    c = _Cfg()
    c.variant = variant
    c.pre_filter_enabled = prefilter
    return c


def _label(d: dict) -> str:
    if not d.get("is_lead"):
        return "not_lead"
    return "uncertain" if d.get("certainty") == "UNCERTAIN" else "lead"


def _side(d: dict) -> str:
    return {"traffic_provider": "seller", "seeking_traffic": "buyer"}.get(d.get("lead_type") or "", "")


def _rules(reason: str) -> str:
    if reason.startswith("[tb") and "]" in reason and ":" in reason:
        return reason.split("]", 1)[1].split(":", 1)[0].strip()
    return ""


def run_one(pipe: dict, rid: str, text: str, username: str, variants: list[str], prefilter: bool) -> dict:
    out = {"id": rid}
    for v in variants:
        d = tc.classify_traffic_message(
            text, pipe["glossary"], pipe["llm"], _cfg(v, prefilter),
            message_id=None, username=username or "anon",
        )
        jr = (d.get("judge_reason") or "").replace("\n", " ")
        rules = _rules(jr)
        out.update({
            f"label_{v}": _label(d),
            f"side_{v}": _side(d),
            f"verdict_{v}": d.get("verdict") or "",
            f"certainty_{v}": d.get("certainty") or "",
            f"uncertainty_{v}": d.get("gate_uncertainty_reason") or "",
            f"first_rule_{v}": rules.split(",")[0].strip() if rules else "",
            f"rules_{v}": rules,
            f"judge_reason_{v}": jr,
            f"gate_reason_{v}": (d.get("gate_reason") or "").replace("\n", " ")[:300],
            f"traffic_type_{v}": d.get("traffic_type") or "",
            f"rationale_{v}": (d.get("rationale") or "").replace("\n", " ")[:300],
        })
    return out


def summarize(rows: list[dict], res: dict[str, dict], variants: list[str]):
    truth = {r["id"]: (r.get("truth") or "").strip().lower() for r in rows}
    tiers = {r["id"]: (r.get("tier") or "all") for r in rows}
    # truth: seller | buyer | none | uncertain_ok (UNCERTAIN or not_lead are both fine; a CERTAIN lead is junk)
    have = {i: t for i, t in truth.items() if t in ("seller", "buyer", "none", "uncertain_ok")}
    print("\n== summary ==")
    for v in variants:
        print(f"labels[{v}]:", {k: sum(1 for r in res.values() if r.get(f'label_{v}') == k) for k in ("lead", "uncertain", "not_lead")})
    if not have:
        return
    groups = [("ALL", set(have))] + [(f"tier={t}", {i for i in have if tiers[i] == t}) for t in sorted(set(tiers.values())) if t != "all"]
    for name, ids in groups:
        if not ids:
            continue
        print(f"\n== against truth: {name} ({len(ids)} rows) ==")
        for v in variants:
            junk_lead = junk_unc = lost = lost_unc = side_wrong = ok = 0
            for rid in ids:
                t, r = have[rid], res.get(rid) or {}
                lab, side = r.get(f"label_{v}"), r.get(f"side_{v}")
                if t == "uncertain_ok":
                    if lab == "lead":
                        junk_lead += 1
                    else:
                        ok += 1
                elif t == "none":
                    if lab == "lead":
                        junk_lead += 1
                    elif lab == "uncertain":
                        junk_unc += 1
                    else:
                        ok += 1
                elif lab == "not_lead":
                    lost += 1
                elif lab == "uncertain":
                    lost_unc += 1
                    ok += int(side == t)
                elif side != t:
                    side_wrong += 1
                else:
                    ok += 1
            print(f"[{v}] ok={ok} | junk passed: CERTAIN={junk_lead} UNCERTAIN={junk_unc} | "
                  f"real lead: lost={lost} only-UNCERTAIN={lost_unc} | wrong side (CERTAIN)={side_wrong}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--judges", default="legacy,codebook_v1", help="comma list of legacy|codebook_v1")
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--prefilter", action="store_true", help="run the lexical pre-filter too (for pool / dev sets, not for rows that already passed it)")
    ap.add_argument("--cache", default="", help="jsonl cache of stage1 / extractor / gate results (shared by the variants and by later runs)")
    a = ap.parse_args()
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    variants = [v.strip() for v in a.judges.split(",") if v.strip()]
    for v in variants:
        assert v in VARIANTS, v
    if a.cache:
        _cache_load(a.cache)
    _install_caches()

    rows = list(csv.DictReader(open(a.input, encoding="utf-8-sig", newline="")))
    if a.limit:
        rows = rows[: a.limit]
    print(f"input rows: {len(rows)} | judges: {variants} | workers: {a.workers} | prefilter: {a.prefilter}")
    for line in tc.describe_traffic_config(_cfg(variants[-1], a.prefilter)):
        print("  ", *line)

    db = str(TrafficExtractionConfig().pre_filter_db_path)
    pipe = {"glossary": tc.load_traffic_glossary(db), "llm": tc.make_traffic_llm_client()}
    res: dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=a.workers) as ex:
        futs = {ex.submit(run_one, pipe, r["id"], r["text"], r.get("username", ""), variants, a.prefilter): r["id"] for r in rows}
        for i, f in enumerate(as_completed(futs), 1):
            rid = futs[f]
            try:
                res[rid] = f.result()
            except Exception as e:  # noqa: BLE001
                res[rid] = {"id": rid, **{f"label_{v}": "error" for v in variants}, "err": str(e)[:200]}
            if i % 25 == 0:
                print(f"  {i}/{len(futs)}")

    per = [f"{k}_{v}" for v in variants for k in
           ("label", "side", "verdict", "certainty", "uncertainty", "first_rule", "rules", "judge_reason", "gate_reason", "traffic_type", "rationale")]
    with open(a.out, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["id"] + per + ["err"], extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(res.get(r["id"], {"id": r["id"], "err": "missing"}))
    summarize(rows, res, variants)
    print("\ncache stats:", dict(_stats))
    print("saved:", a.out)


if __name__ == "__main__":
    main()
