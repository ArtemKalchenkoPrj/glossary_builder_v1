"""Replay the CURRENT classify_traffic_message code over a finished eval run WITHOUT any API call.

    python -X utf8 tools/traffic_eval/replay_from_run.py --input gold.csv --run run1.csv --out replay.csv --cache cache.jsonl

Stage1 / extractor / gate come from the jsonl cache (a miss raises, nothing is ever sent to an API).
The codebook judge answer is taken from the earlier run csv (side / verdict / reason), so only the code AFTER the judge is re-executed.
Use it to measure changes in post-judge logic (certainty, side-mismatch rules) for free.
"""
from __future__ import annotations

import argparse
import csv
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_eval as R  # noqa: E402  (chdir to repo + dotenv)

tc = R.tc


def _blocked(*a, **k):
    raise RuntimeError("cache miss in replay: refusing to call an API")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", required=True)
    ap.add_argument("--run", required=True, help="csv produced by run_eval.py (codebook_v1 columns)")
    ap.add_argument("--out", required=True)
    ap.add_argument("--cache", required=True)
    a = ap.parse_args()

    R._cache_load(a.cache)
    tc._run_stage1, tc._run_full_llm, tc._call_gate = _blocked, _blocked, _blocked   # cache misses must fail loudly
    R._install_caches()

    rows = list(csv.DictReader(open(a.input, encoding="utf-8-sig", newline="")))
    prev = {r["id"]: r for r in csv.DictReader(open(a.run, encoding="utf-8-sig", newline=""))}
    judge_by_text: dict[str, dict] = {}
    for r in rows:
        p = prev[r["id"]]
        jr = p["judge_reason_codebook_v1"]
        raw = jr.split(" | [gate")[0].split(" | [mismatch")[0]
        uncertain_by_judge = p["label_codebook_v1"] == "uncertain" and "[gate" not in jr
        side = p["side_codebook_v1"]
        if p["label_codebook_v1"] == "not_lead":
            v = "MISTAKE"
        elif uncertain_by_judge:
            v = "UNCERTAIN"
        else:
            v = {"seller": "TRAFFIC_PROVIDER", "buyer": "TRAFFIC_LEAD"}.get(side, "MISTAKE")
        judge_by_text[r["text"]] = {"verdict": v, "judge_reason": raw, "_role": side,
                                    "_uncertainty_reason": p["uncertainty_codebook_v1"] or "other"}

    tc._run_judge_codebook = lambda text, username, ext, cfg: judge_by_text[text]

    pipe = {"glossary": tc.load_traffic_glossary(str(R.TrafficExtractionConfig().pre_filter_db_path)), "llm": None}
    res = {}
    for r in rows:
        res[r["id"]] = R.run_one(pipe, r["id"], r["text"], r.get("username", ""), ["codebook_v1"], False)
    with open(a.out, "w", encoding="utf-8-sig", newline="") as f:
        keys = ["id"] + [k for k in res[rows[0]["id"]] if k != "id"]
        w = csv.DictWriter(f, fieldnames=keys, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(res[r["id"]])
    R.summarize(rows, res, ["codebook_v1"])
    print("cache stats:", dict(R._stats))


if __name__ == "__main__":
    main()
