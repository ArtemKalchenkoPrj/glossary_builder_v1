"""Parity check: buyer judge generated from buyer_codebook vs the production bp-v4 judge, on the SAME extractor output.

    python -X utf8 tools/buyer_eval/judge_parity.py --n 200 --out-dir <dir> [--seed 7]

Runs the real eval harness (impovements/old_improvements/seeking_psp2/eval_pipeline.py) on a stratified subset of its dataset
with the production bp-v4 judge, and wraps `_run_judge` so that several codebook-prompt variants are called on the very same
decision (stage1 / extractor are shared; only the judge prompt differs). The production judge is called twice = noise baseline.
Gate is off (judged separately).

Variants:  cur   = codebook prompt as generated (labels [Bn], "name the ids", JSON has "rules")
           plain = same text, labels and the rules field stripped (isolates the effect of ids)
           last  = labels kept, rules requested only AFTER the verdict is decided
           layout = last + production-like layout (framed headings, bullets)
Outputs: <out-dir>/parity.csv (one row per decision that reached the judge) + printed summary.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import json
import random
import re
import sys
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
EVAL_DIR = REPO / "impovements" / "old_improvements" / "seeking_psp2"
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(EVAL_DIR))
csv.field_size_limit(10**9)


def make_subset(n: int, seed: int, path: Path, exclude: set | None = None):
    rows = list(csv.DictReader(open(EVAL_DIR / "dataset.csv", encoding="utf-8-sig", newline=""), delimiter=";"))
    by = {}
    for r in rows:
        if exclude and r["message_id"] in exclude:
            continue
        by.setdefault(r["dataset_source"], []).append(r)
    rnd = random.Random(seed)
    share = {"buyer_positive": 0.35, "buyer_mistake": 0.35, "psp_provider": 0.1, "traffic_provider": 0.1, "traffic_buyer": 0.1}
    pick = []
    for k, f in share.items():
        pool = by.get(k, [])
        pick += rnd.sample(pool, min(len(pool), round(n * f)))
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()), delimiter=";")
        w.writeheader()
        w.writerows(pick)
    print("subset:", len(pick), dict(Counter(r["dataset_source"] for r in pick)))


BAR = "═" * 55


def to_prod_layout(text: str) -> str:
    """Re-layout the generated prompt like the production one: framed section headings, a title line, one bullet per sentence."""
    out = []
    for line in text.split("\n"):
        m = re.match(r"^=== (.*) ===$", line)
        if m:
            out += [BAR, m.group(1) + ":", BAR]
            continue
        m = re.match(r"^(\[B\d+\]) (.*)$", line)
        if m and ":" in m.group(2):
            title, rest = m.group(2).split(":", 1)
            if title.isupper() or title.startswith("MISTAKE") or len(title) < 60:
                out.append(f"{m.group(1)} {title}:")
                out += ["  - " + x for x in re.split(r"(?<=[.)'\]]) (?=[A-Z][a-z]|[А-Я])", rest.strip())]
                continue
        out.append(line)
    return "\n".join(out)


def build_variants(bc):
    base = bc.render_judge_system()
    id_sent = " Every rule has a stable id; name the ids of the rules that decided your verdict."
    out_ids = base[base.index("Return strict JSON only"):]
    out_plain = ('Return strict JSON only: {"verdict": "REAL_LEAD" | "MISTAKE", "reason": "<one short sentence, English>", '
                 '"uncertainty_reason": null | "<category_id>"}.')
    out_last = ('Return strict JSON only: {"verdict": "REAL_LEAD" | "MISTAKE", "reason": "<one short sentence, English>", '
                '"uncertainty_reason": null | "<category_id>", "rules": ["<rule id>", ...]}. '
                'Decide the verdict first, exactly as you would without ids; only afterwards fill "rules" with the ids of the rules '
                'that determined it (first id = decisive); use ["none"] if no rule fits.')
    sys_plain = re.sub(r"\[B\d+\] ", "", base.replace(id_sent, "")).replace(out_ids, out_plain)
    sys_last = base.replace(id_sent, "").replace(out_ids, out_last)
    rules_line = ',\n  "rules": ["<rule id>", ...]'
    plain_user = bc.USER_TEMPLATE.replace(rules_line, "")
    assert plain_user != bc.USER_TEMPLATE and sys_plain != base and sys_last != base
    return {"cur": (base, bc.USER_TEMPLATE), "plain": (sys_plain, plain_user), "last": (sys_last, bc.USER_TEMPLATE),
            "layout": (to_prod_layout(sys_last), bc.USER_TEMPLATE)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=200)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--extractor-model", default="openai/gpt-4.1-mini")
    ap.add_argument("--variants", default="cur", help="comma list of codebook prompt variants to run (cur,plain,last,layout)")
    ap.add_argument("--exclude-from", default="", help="subset.csv (; separated) whose message_ids are left out of the new subset (hold-out)")
    ap.add_argument("--truth", default="", help="csv with message_id,truth (REAL_LEAD|MISTAKE): metrics against it, all rows + judge-reached rows")
    a = ap.parse_args()
    out = Path(a.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    subset = out / "subset.csv"
    excl = set()
    if a.exclude_from:
        excl = {r["message_id"] for r in csv.DictReader(open(a.exclude_from, encoding="utf-8-sig", newline=""), delimiter=";")}
    make_subset(a.n, a.seed, subset, excl)

    import eval_pipeline as ep                         # noqa: E402
    from glossary_builder import buyer_codebook as bc  # noqa: E402
    from glossary_builder import single_classifier as sc  # noqa: E402

    VARS = {k: v for k, v in build_variants(bc).items() if k in a.variants.split(",")}
    orig = ep._run_judge
    side: dict = {}

    def wrapped(decision, llm, judge_system):
        res = orig(decision, llm, judge_system)     # production bp-v4 judge
        rec = {}   # (the production judge is deterministic: a 2nd call gave 0/125 differences, so no noise baseline is run any more)
        kw = dict(message_id=decision.message_id or "?", username=decision.username or "anon", timestamp=decision.timestamp or "?",
                  text=(decision.text or "").replace("\n", " ").strip()[:500], lead_type=decision.lead_type, intent=decision.intent,
                  interest_level=decision.interest_level, vertical=decision.vertical, geo=decision.geo,
                  methods=decision.payment_methods_mentioned, evidence_quote=(decision.evidence_quote or "")[:200],
                  rationale=(decision.rationale or "")[:200])
        for name, (sysp, tmpl) in VARS.items():
            try:
                data, _ = llm.complete_json(sysp, tmpl.format(**kw), max_tokens=300)
                v = str(data.get("verdict", "")).strip().upper()
                unc = data.get("uncertainty_reason")
                rec[name + "_verdict"] = v if v in ("REAL_LEAD", "MISTAKE") else "REVIEW"
                rec[name + "_reason"] = str(data.get("reason", ""))
                rec[name + "_rules"] = ",".join(map(str, data.get("rules") or []))
                rec[name + "_unc"] = unc if unc in sc._VALID_UNCERTAINTY_REASONS else ""
            except Exception as e:  # noqa: BLE001
                rec[name + "_verdict"] = "ERROR"
                rec[name + "_reason"] = str(e)[:200]
                rec[name + "_rules"] = ""
                rec[name + "_unc"] = ""
        side[decision.message_id] = rec
        return res

    ep._run_judge = wrapped
    sys.argv = ["eval_pipeline", "--dataset", str(subset), "--output-dir", str(out / "eval"), "--no-bio",
                "--gate-model", "none", "--extractor-model", a.extractor_model, "--concurrency", "8"]
    asyncio.run(ep.main())

    res_files = sorted((out / "eval").glob("results_*.jsonl"), key=lambda p: p.stat().st_mtime)
    prod = {}
    for line in open(res_files[-1], encoding="utf-8"):
        o = json.loads(line)
        if o.get("judge_verdict"):
            prod[o["message_id"]] = o
    rows = []
    for mid, o in prod.items():
        s_ = side.get(mid, {})
        r = {"message_id": mid, "label": o["label"], "source": o["dataset_source"], "prod_verdict": o["judge_verdict"],
             "prod2_verdict": s_.get("prod2", ""), "prod_reason": o.get("judge_reason", "")}
        for nm in VARS:
            for k in ("verdict", "reason", "rules", "unc"):
                r[f"{nm}_{k}"] = s_.get(f"{nm}_{k}", "")
        r["text"] = (o.get("text") or "").replace("\n", " ")[:400]
        rows.append(r)
    with open(out / "parity.csv", "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)

    n = len(rows)
    print(f"\n== parity: {n} decisions reached the judge ==")
    for nm in VARS:
        k = nm + "_verdict"
        same = sum(r["prod_verdict"] == r[k] for r in rows)
        to_real = sum(r["prod_verdict"] == "MISTAKE" and r[k] == "REAL_LEAD" for r in rows)
        to_mis = sum(r["prod_verdict"] == "REAL_LEAD" and r[k] == "MISTAKE" for r in rows)
        tp = sum(r[k] == "REAL_LEAD" and r["label"] == 1 for r in rows)
        fp = sum(r[k] == "REAL_LEAD" and r["label"] == 0 for r in rows)
        fn = sum(r[k] != "REAL_LEAD" and r["label"] == 1 for r in rows)
        print(f"[{nm:5}] same as prod {same}/{n} | prod MISTAKE->REAL {to_real}, prod REAL->MISTAKE {to_mis} | vs label TP={tp} FP={fp} FN={fn}")
    tp = sum(r["prod_verdict"] == "REAL_LEAD" and r["label"] == 1 for r in rows)
    fp = sum(r["prod_verdict"] == "REAL_LEAD" and r["label"] == 0 for r in rows)
    fn = sum(r["prod_verdict"] != "REAL_LEAD" and r["label"] == 1 for r in rows)
    print(f"[prod ] vs label TP={tp} FP={fp} FN={fn}")
    print("saved:", out / "parity.csv")

    if a.truth:
        truth = {r["message_id"]: r["truth"] for r in csv.DictReader(open(a.truth, encoding="utf-8-sig", newline=""))}
        allrows = [json.loads(line) for line in open(res_files[-1], encoding="utf-8")]
        byid = {str(r["message_id"]): r for r in rows}

        def pred(o, who):
            r = byid.get(str(o["message_id"]))
            if r is None:                      # never reached the judge = not a lead
                return "MISTAKE"
            return r["prod_verdict"] if who == "prod" else r[who + "_verdict"]

        def conf(sel, who):
            tp = fp = fn = tn = 0
            for o in sel:
                t = truth.get(str(o["message_id"]))
                if t is None:
                    continue
                p = pred(o, who)
                tp += p == "REAL_LEAD" and t == "REAL_LEAD"
                fp += p == "REAL_LEAD" and t == "MISTAKE"
                fn += p != "REAL_LEAD" and t == "REAL_LEAD"
                tn += p != "REAL_LEAD" and t == "MISTAKE"
            pr = tp / (tp + fp) if tp + fp else 0
            rc = tp / (tp + fn) if tp + fn else 0
            return f"TP={tp} FP={fp} FN={fn} TN={tn} | P={pr:.1%} R={rc:.1%} F1={2 * pr * rc / (pr + rc) if pr + rc else 0:.1%}"

        reached = [o for o in allrows if str(o["message_id"]) in byid]
        print(f"\n== against truth ({a.truth}) ==")
        for who in ["prod"] + list(VARS):
            print(f"[{who:6}] whole pipeline, all {len(allrows)} rows: {conf(allrows, who)}")
            print(f"[{who:6}] rows that reached the judge ({len(reached)}): {conf(reached, who)}")


if __name__ == "__main__":
    main()
