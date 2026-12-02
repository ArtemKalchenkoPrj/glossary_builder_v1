"""Judge-only replay of a production week: re-run the NEW judges on the extractor output that production already stored.

    python -X utf8 tools/week_replay/judge_replay.py --input prod_W48_dirty_not_filtered.csv --marks anton_marks_W48.csv \
        --out judge_replay.csv [--sample 20] [--verticals buyer,provider,traffic]

Why: only the judges changed (BUYER_JUDGE_PROMPT=codebook_v1, PROVIDER_JUDGE_PROMPT=codebook_v4, TRAFFIC_JUDGE_PROMPT=codebook_v1);
the judge input is exactly the extractor fields stored in classified_messages_dirty, so the expensive extractor is not re-run and
there is no extractor noise between the two sides.  Nothing is written to the database.

Rows used (from an UNFILTERED export of classified_messages_dirty):
  * buyer    : pipeline=buyer with a judge verdict (REAL_LEAD / MISTAKE), except lead_type=crypto_buyer (the cascade's UPDATE, not the judge);
  * provider : pipeline=provider, verdict REAL_PROVIDER (production stores only leads; '[multiacc' rows are dedup marks, skipped);
  * traffic  : pipeline=traffic, verdict TRAFFIC_PROVIDER / TRAFFIC_LEAD (production stores only leads).
So for provider / traffic the replay shows which production leads the new judge drops, not which rejected messages it would revive.
Gates are not run (they never change the verdict).

--sample N takes about N rows in total, split over the verticals, the reviewer-marked rows first (a cheap smoke test).
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
os.chdir(REPO)
from dotenv import load_dotenv  # noqa: E402

load_dotenv(REPO / ".env")
csv.field_size_limit(10**9)

VERTICALS = ("buyer", "provider", "traffic")
# reviewer truth_class -> which vertical it is a lead of (and the traffic side)
TRUTH_VERTICAL = {"seeking_payin": "buyer", "seeking": "buyer", "psp_provider": "provider",
                  "traffic_seller": "traffic", "traffic_buyer": "traffic"}


def jlist(s: str) -> list:
    if not s:
        return []
    try:
        v = json.loads(s)
        return v if isinstance(v, list) else [v]
    except Exception:  # noqa: BLE001
        return [x.strip() for x in s.strip("[]").replace("'", "").split(",") if x.strip()]


def fnum(s: str, default: float = 0.0) -> float:
    try:
        return float(s)
    except (TypeError, ValueError):
        return default


def select_rows(path: str) -> dict[str, list[dict]]:
    out = {v: [] for v in VERTICALS}
    for r in csv.DictReader(open(path, encoding="utf-8-sig", newline="")):
        p, v = r["pipeline"], r["verdict"]
        if p == "buyer" and v in ("REAL_LEAD", "MISTAKE") and r["lead_type"] != "crypto_buyer":   # crypto_buyer = set by the cascade, not by the buyer judge
            out["buyer"].append(r)
        elif p == "provider" and v == "REAL_PROVIDER" and not (r["judge_reason"] or "").startswith("[multiacc"):
            out["provider"].append(r)
        elif p == "traffic" and v in ("TRAFFIC_PROVIDER", "TRAFFIC_LEAD"):
            out["traffic"].append(r)
    return out


# ---- judges ----------------------------------------------------------------------------------------------------------

def make_judges():
    os.environ["BUYER_JUDGE_PROMPT"] = "codebook_v1"
    os.environ["TRAFFIC_JUDGE_PROMPT"] = "codebook_v1"
    from glossary_builder.llm import LLMClient
    from glossary_builder.lead_extraction import LeadDecision
    from glossary_builder import single_classifier as sc
    from PSP_providers_glossary_builder import provider_classifier as pc
    from PSP_providers_glossary_builder.provider_decision import ProviderDecision
    from Traffic_glossary_builder import traffic_classifier as tc
    from Traffic_glossary_builder.traffic_decision import TrafficExtractionConfig

    buyer_llm = LLMClient()
    if os.getenv("JUDGE_MODEL"):
        buyer_llm.model = os.environ["JUDGE_MODEL"]
    prov_base = pc.make_provider_llm_client()
    prov_judge = pc.make_provider_anthropic_stage_llm(
        "PROVIDER_JUDGE_ANTHROPIC_MODEL", pc.make_provider_stage_llm("PROVIDER_JUDGE_MODEL") or prov_base, "judge"
    ) or pc.make_provider_stage_llm("PROVIDER_JUDGE_MODEL") or prov_base
    tcfg = TrafficExtractionConfig()
    assert tcfg.judge_prompt() == "codebook_v1"

    def buyer(r):
        d = LeadDecision(
            message_id=int(r["message_id"]) if r["message_id"] else None, timestamp=r["timestamp"], username=r["username"] or None,
            text=r["text"], is_lead=True, confidence=fnum(r["confidence"], 0.0), lead_type=r["lead_type"], intent=r["intent"],
            interest_level=r["interest_level"], vertical=jlist(r["vertical"]), geo=jlist(r["geo"]),
            payment_methods_mentioned=jlist(r["payment_methods_mentioned"]), evidence_quote=r["evidence_quote"] or "",
            rationale=r["rationale"] or "", glossary_terms_seen=[], elapsed_ms=0.0,
        )
        verdict, reason, unc = sc._run_judge_codebook(d, buyer_llm)
        return {"new_verdict": verdict, "new_certainty": "", "new_uncertainty": unc or "", "new_judge_reason": reason}

    def provider(r):
        d = ProviderDecision(
            message_id=int(r["message_id"]) if r["message_id"] else None, timestamp=r["timestamp"], username=r["username"] or None,
            text=r["text"], is_provider=True, confidence=fnum(r["confidence"], 0.0), geo=jlist(r["geo"]),
            methods=jlist(r["payment_methods_mentioned"]), vertical=jlist(r["vertical"]), company=r["company"] or None,
            evidence_quote=r["evidence_quote"] or "", rationale=r["rationale"] or "", glossary_terms_seen=[],
        )
        verdict, reason, cert, gate = pc._run_provider_judge_codebook(d, prov_judge, version="codebook_v4")
        return {"new_verdict": verdict, "new_certainty": cert or "", "new_uncertainty": gate or "", "new_judge_reason": reason}

    def traffic(r):
        ext = {"lead_type": r["lead_type"], "confidence": r["confidence"], "vertical": jlist(r["vertical"]),
               "traffic_source": jlist(r["traffic_source"]), "geo": jlist(r["geo"]),
               "evidence_quote": r["evidence_quote"], "rationale": r["rationale"]}
        j = tc._run_judge_codebook(r["text"], r["username"], ext, tcfg)
        if j.get("_error"):
            return {"new_verdict": "ERROR", "new_certainty": "", "new_uncertainty": "", "new_judge_reason": str(j["_error"])[:200]}
        v = j["verdict"]
        if v == "UNCERTAIN":   # same mapping as traffic_classifier: lead kept, side from the judge's role, flagged UNCERTAIN
            v = tc._CB_ROLE_TO_VERDICT.get(j.get("_role", "")) or tc._lead_type_to_verdict(r["lead_type"])
            return {"new_verdict": v, "new_certainty": "UNCERTAIN", "new_uncertainty": j.get("_uncertainty_reason") or "",
                    "new_judge_reason": j["judge_reason"]}
        return {"new_verdict": v, "new_certainty": "", "new_uncertainty": "", "new_judge_reason": j["judge_reason"]}

    usage = lambda: {"buyer_judge_tokens": (buyer_llm.usage.input_tokens, buyer_llm.usage.output_tokens)}  # noqa: E731
    return {"buyer": buyer, "provider": provider, "traffic": traffic}, usage


# ---- evaluation against the reviewer ---------------------------------------------------------------------------------

def correct(vertical: str, verdict: str, truth: str) -> bool | None:
    """Is a verdict right given the reviewer's truth_class? None = no usable truth."""
    if not truth:
        return None
    lead = verdict in ("REAL_LEAD", "REAL_PROVIDER", "TRAFFIC_PROVIDER", "TRAFFIC_LEAD")
    if TRUTH_VERTICAL.get(truth) != vertical:
        return not lead
    if not lead:
        return False
    if vertical == "traffic":
        return verdict == ("TRAFFIC_PROVIDER" if truth == "traffic_seller" else "TRAFFIC_LEAD")
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", required=True)
    ap.add_argument("--marks", default="")
    ap.add_argument("--out", required=True)
    ap.add_argument("--sample", type=int, default=0)
    ap.add_argument("--verticals", default=",".join(VERTICALS))
    ap.add_argument("--workers", type=int, default=6)
    a = ap.parse_args()
    verts = [v for v in a.verticals.split(",") if v in VERTICALS]

    marks = {}
    if a.marks:
        for m in csv.DictReader(open(a.marks, encoding="utf-8-sig", newline=""), delimiter=";"):
            marks[m["id"]] = m
    rows = select_rows(a.input)
    print("rows to judge:", {v: len(rows[v]) for v in VERTICALS}, "| reviewer marks:", len(marks))
    todo = []
    for v in verts:
        rs = sorted(rows[v], key=lambda r: (r["id"] not in marks, int(r["id"])))
        if a.sample:
            rs = rs[: max(1, round(a.sample / len(verts)))]
        todo += [(v, r) for r in rs]
    print("judging now:", Counter(v for v, _ in todo))

    judges, usage = make_judges()
    t0 = time.time()

    def run(item):
        v, r = item
        try:
            res = judges[v](r)
        except Exception as e:  # noqa: BLE001
            res = {"new_verdict": "ERROR", "new_certainty": "", "new_uncertainty": "", "new_judge_reason": repr(e)[:200]}
        m = marks.get(r["id"], {})
        truth = (m.get("truth_class") or "").strip()
        return {
            "id": r["id"], "vertical": v, "prod_verdict": r["verdict"], "prod_certainty": r["certainty"],
            "prod_judge_reason": (r["judge_reason"] or "").replace("\n", " ")[:300],
            **res, "changed": res["new_verdict"] != r["verdict"],
            "truth_class": truth, "truth_src": m.get("truth_src", ""),
            "prod_ok": correct(v, r["verdict"], truth), "new_ok": correct(v, res["new_verdict"], truth),
            "text": (r["text"] or "").replace("\n", " ")[:500],
        }

    with ThreadPoolExecutor(max_workers=a.workers) as ex:
        out = list(ex.map(run, todo))
    print(f"done in {time.time() - t0:.0f}s | {usage()}")

    with open(a.out, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(out[0]))
        w.writeheader()
        w.writerows(out)

    print("\n== verdict changes (prod -> new) ==")
    for v in verts:
        sub = [o for o in out if o["vertical"] == v]
        print(f"[{v}] {len(sub)} rows | errors {sum(o['new_verdict'] == 'ERROR' for o in sub)} | "
              f"{dict(Counter((o['prod_verdict'], o['new_verdict']) for o in sub))} | new UNCERTAIN: {sum(o['new_certainty'] == 'UNCERTAIN' for o in sub)}")
    print("\n== against the reviewer (rows with truth_class) ==")
    for v in verts:
        sub = [o for o in out if o["vertical"] == v and o["new_ok"] is not None]
        if not sub:
            continue
        fixed = sum((not o["prod_ok"]) and o["new_ok"] for o in sub)
        broke = sum(o["prod_ok"] and (not o["new_ok"]) for o in sub)
        print(f"[{v}] {len(sub)} marked | prod right {sum(o['prod_ok'] for o in sub)} | new right {sum(o['new_ok'] for o in sub)} "
              f"| fixed {fixed} | broke {broke}")
    print("\nsaved:", a.out)


if __name__ == "__main__":
    main()
