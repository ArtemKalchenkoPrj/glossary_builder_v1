"""Compare two replay runs (two table prefixes) and write the rows that differ, ready for the reviewer.

    python -X utf8 tools/week_replay/compare.py --a wkl_ --b wkc_ --out diff.csv [--label-a legacy --label-b codebook]

Reads <prefix>classified_messages_dirty (buyer / provider / traffic rows) and <prefix>client_ready_leads (crypto cards, casino, IBAN).
A row is "a lead" when is_lead and verdict is not MISTAKE.  Prints, per lead_type, how many leads each run found, how many both found,
and how many only one found, plus certainty changes; writes every differing row with both judge_reason values and an empty
`reviewer_says` column (REAL / NOT_LEAD / UNSURE) to fill in.

Noise: the extractor models are not deterministic, so two runs of the SAME configuration also differ a little. To measure that,
replay the legacy configuration twice (prefixes wkl_ and wkl2_) and run this script on those two.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import os
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
from dotenv import load_dotenv  # noqa: E402

load_dotenv(REPO / ".env")

import asyncpg  # noqa: E402


def is_lead(r) -> bool:
    return bool(r["is_lead"]) and (r["verdict"] or "") != "MISTAKE"


async def load(conn, prefix: str):
    dirty = {}
    for r in await conn.fetch(
        f"select group_id, message_id, lead_type, pipeline, is_lead, verdict, judge_reason, certainty, gate_uncertainty_reason, username, text "
        f"from {prefix}classified_messages_dirty where coalesce(pipeline,'') not in ('dedup')"
    ):
        dirty[(r["group_id"], r["message_id"], r["lead_type"])] = dict(r)
    crl = {}
    for r in await conn.fetch(f"select username, text, lead_type, certainty from {prefix}client_ready_leads"):
        crl[(r["username"], r["text"], r["lead_type"])] = dict(r)
    return dirty, crl


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--a", required=True)
    ap.add_argument("--b", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--label-a", default="A")
    ap.add_argument("--label-b", default="B")
    a = ap.parse_args()
    for p in (a.a, a.b):
        if not re.fullmatch(r"[a-z0-9_]*", p):
            sys.exit(f"bad prefix {p!r}")
    conn = await asyncpg.connect(os.environ["POSTGRES_DSN"])
    try:
        da, ca = await load(conn, a.a)
        db, cb = await load(conn, a.b)
    finally:
        await conn.close()
    la, lb = a.label_a, a.label_b
    print(f"classified_messages_dirty rows: {la}={len(da)} {lb}={len(db)} | client_ready_leads: {la}={len(ca)} {lb}={len(cb)}")

    out_rows = []
    stat = defaultdict(Counter)
    for k in sorted(set(da) | set(db), key=lambda x: (str(x[2]), x[1] or 0)):
        ra, rb = da.get(k), db.get(k)
        lt = k[2] or "none"
        la_, lb_ = bool(ra and is_lead(ra)), bool(rb and is_lead(rb))
        if la_:
            stat[lt]["leads_" + la] += 1
        if lb_:
            stat[lt]["leads_" + lb] += 1
        if la_ and lb_:
            stat[lt]["both"] += 1
            if (ra["certainty"] or "") != (rb["certainty"] or ""):
                stat[lt]["certainty_changed"] += 1
                kind = f"certainty {ra['certainty']}->{rb['certainty']}"
            else:
                continue
        elif la_ != lb_:
            stat[lt]["only_" + (la if la_ else lb)] += 1
            kind = f"only {la if la_ else lb}"
        else:
            continue
        r = ra or rb
        out_rows.append({
            "message_id": k[1], "group_id": k[0], "lead_type": lt, "diff": kind,
            f"verdict_{la}": (ra or {}).get("verdict"), f"verdict_{lb}": (rb or {}).get("verdict"),
            f"certainty_{la}": (ra or {}).get("certainty"), f"certainty_{lb}": (rb or {}).get("certainty"),
            f"judge_reason_{la}": ((ra or {}).get("judge_reason") or "").replace("\n", " ")[:300],
            f"judge_reason_{lb}": ((rb or {}).get("judge_reason") or "").replace("\n", " ")[:300],
            "username": r["username"], "text": (r["text"] or "").replace("\n", " ")[:600], "reviewer_says": "",
        })
    for k in sorted(set(ca) | set(cb), key=lambda x: str(x[2])):
        lt = k[2] or "none"
        in_a, in_b = k in ca, k in cb
        stat["crl:" + lt]["leads_" + la] += in_a
        stat["crl:" + lt]["leads_" + lb] += in_b
        if in_a and in_b:
            stat["crl:" + lt]["both"] += 1
            continue
        stat["crl:" + lt]["only_" + (la if in_a else lb)] += 1
        out_rows.append({"message_id": "", "group_id": "", "lead_type": "crl:" + lt, "diff": f"only {la if in_a else lb}",
                         "username": k[0], "text": (k[1] or "").replace("\n", " ")[:600], "reviewer_says": ""})

    print(f"\n{'lead_type':34} {'leads_'+la:>10} {'leads_'+lb:>10} {'both':>6} {'only_'+la:>10} {'only_'+lb:>10} {'cert.chg':>9}")
    for lt, c in sorted(stat.items()):
        print(f"{lt:34} {c['leads_' + la]:>10} {c['leads_' + lb]:>10} {c['both']:>6} {c['only_' + la]:>10} {c['only_' + lb]:>10} {c['certainty_changed']:>9}")
    fields = list(dict.fromkeys(k for r in out_rows for k in r))
    with open(a.out, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(out_rows)
    print(f"\n{len(out_rows)} differing rows written to {a.out}")


if __name__ == "__main__":
    asyncio.run(main())
