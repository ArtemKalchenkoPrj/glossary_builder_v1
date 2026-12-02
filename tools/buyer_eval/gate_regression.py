"""Local regression for the buyer certainty gate: current gate v5 vs the codebook gate (G1-G5) vs the codebook gate with G6.

    python -X utf8 tools/buyer_eval/gate_regression.py --out-dir <dir> --set dev=<parity.csv>:<truth.csv> --set holdout=<parity.csv>:<truth.csv>

Population: rows the codebook judge (column cur_verdict of judge_parity.py output) passed as REAL_LEAD, with the reviewed truth.
The judge is frozen; only the gate prompt varies.  Metrics per set and gate variant:
  * cost    = share of TRUE leads wrongly flagged UNCERTAIN  (operators check them for nothing)
  * benefit = share of FALSE passes (judge said REAL_LEAD, truth MISTAKE) flagged UNCERTAIN (operators are warned)
plus a small hand-written target list for G6 (expected UNCERTAIN) and controls (expected CERTAIN).
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
os.chdir(REPO)
from dotenv import load_dotenv  # noqa: E402

load_dotenv(REPO / ".env")
csv.field_size_limit(10**9)

from glossary_builder import buyer_codebook as bc  # noqa: E402
from glossary_builder import single_classifier as sc  # noqa: E402
from glossary_builder.llm import make_anthropic_llm  # noqa: E402

# (text, expected certainty)  -- G6 targets (UNCERTAIN) and controls (CERTAIN); wording taken from the reviewed data
TARGETS = [
    ("Hello. Looking for India and Africa solutions. Write me in DM please", "UNCERTAIN"),
    ("Hi team !   We need upi India 🇮🇳  Without api   Dm me 💻", "UNCERTAIN"),
    ("Need a lot of wallet for BDT bKash/Nagad api, agent, shurjopay  DM", "UNCERTAIN"),
    ("Hello team 👋🏻  We are looking for solutions In :  Chile 🇨🇱  Brazil 🇧🇷 (boleto , pix )   Local accounts, high limits per transaction.  C2b   Dm me 💻", "UNCERTAIN"),
    ("Looking for reliable people/partners who can accept Forex funds for the Indian market and provide settlement in INR or USDT. Serious and trusted connections only.", "UNCERTAIN"),
    ("🔍 Looking for traders and DIRECT providers  🇹🇷 Turkey | 🇮🇳 India | 🇲🇾 Malaysia  Pay-in / Pay-out, direct connections only. DM me with methods and rates", "UNCERTAIN"),
    ("Всем привет. Оперативно ищем платёжное решение для нутра продукта. США, Европа.", "CERTAIN"),
    ("Looking for payment processing for USA for telehealth and RUO message me if you have it and we can plan a meeting", "CERTAIN"),
    ("Looking for a Payment Gateway / Processor We are looking for a reliable payment gateway for our software development & IT consulting business. Visa & Mastercard", "CERTAIN"),
    ("Добрый  Ищу прием по нспк или е ком по рублю, выход тезер. Оплаты от физиков за обучающие курсы. 50-100к рублей средний чек. Оборот 50-60к юсдт в месяц  Подробности в лс", "CERTAIN"),
    ("Кто может принимать за оплату обучающих курсов в РФ? Средний чек 50к рублей, оборот 50-60к$ в месяц. Клиенты понятные, подробней лс", "CERTAIN"),
]


def gate_prompts() -> dict[str, str]:
    full = list(bc.GATE_RULES)
    out = {"legacy": sc._GATE_V5_SYSTEM}
    bc.GATE_RULES = [r for r in full if r[0] != "G6"]
    out["cb5"] = bc.render_gate_system()
    bc.GATE_RULES = full
    out["cb6"] = bc.render_gate_system()
    assert out["cb5"] != out["cb6"]
    return out


def call(llm, system: str, text: str, username: str = "anon") -> tuple[str, str]:
    user = sc._GATE_V5_USER.format(username=username or "anon", text=text.replace("\n", " ").strip()[:500], verdict="REAL_LEAD")
    for _ in range(2):
        try:
            data, _ = llm.complete_json(system, user, max_tokens=60)
            c = str(data.get("certainty", "")).strip().upper()
            if c in ("CERTAIN", "UNCERTAIN"):
                return c, str(data.get("uncertainty_reason") or "")
        except Exception:  # noqa: BLE001
            pass
    return "ERROR", ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--set", action="append", required=True, help="name=parity.csv:truth.csv")
    ap.add_argument("--model", default=os.getenv("BUYER_GATE_MODEL", "claude-haiku-5-5"))
    a = ap.parse_args()
    out = Path(a.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    llm = make_anthropic_llm(a.model)
    prompts = gate_prompts()
    print("gate model:", a.model, "| prompt chars:", {k: len(v) for k, v in prompts.items()})

    def run_all(items: list[tuple[str, str]]) -> dict[str, list[tuple[str, str]]]:
        res = {}
        with ThreadPoolExecutor(max_workers=8) as ex:
            for name, system in prompts.items():
                res[name] = list(ex.map(lambda it: call(llm, system, it[0], it[1]), items))
        return res

    all_rows = []
    for spec in a.set:
        name, paths = spec.split("=", 1)
        # windows drive letters contain ':', so split on the last ':' that follows '.csv'
        idx = paths.index(".csv:") + 4
        par_p, truth_p = paths[:idx], paths[idx + 1:]
        truth = {r["message_id"]: r["truth"] for r in csv.DictReader(open(truth_p, encoding="utf-8-sig", newline=""))
                 if str(r.get("excluded", "0")) != "1"}
        rows = [r for r in csv.DictReader(open(par_p, encoding="utf-8-sig", newline=""))
                if r["cur_verdict"] == "REAL_LEAD" and r["message_id"] in truth]
        res = run_all([(r["text"], "anon") for r in rows])
        print(f"\n=== {name}: {len(rows)} rows passed by the judge ({sum(truth[r['message_id']] == 'REAL_LEAD' for r in rows)} true leads, "
              f"{sum(truth[r['message_id']] == 'MISTAKE' for r in rows)} false passes) ===")
        for v in prompts:
            unc = [res[v][i][0] == "UNCERTAIN" for i in range(len(rows))]
            tl = [i for i, r in enumerate(rows) if truth[r["message_id"]] == "REAL_LEAD"]
            fp = [i for i, r in enumerate(rows) if truth[r["message_id"]] == "MISTAKE"]
            err = sum(res[v][i][0] == "ERROR" for i in range(len(rows)))
            print(f"[{v:6}] true leads flagged UNCERTAIN (cost): {sum(unc[i] for i in tl)}/{len(tl)} | "
                  f"false passes flagged UNCERTAIN (benefit): {sum(unc[i] for i in fp)}/{len(fp)} | errors {err}")
        for i, r in enumerate(rows):
            all_rows.append({"set": name, "message_id": r["message_id"], "truth": truth[r["message_id"]],
                             **{f"{v}": res[v][i][0] for v in prompts}, **{f"{v}_reason": res[v][i][1] for v in prompts},
                             "text": r["text"][:300]})
        # rows where cb6 differs from legacy
        for i, r in enumerate(rows):
            if res["legacy"][i][0] != res["cb6"][i][0]:
                print(f"  legacy={res['legacy'][i][0]} cb5={res['cb5'][i][0]} cb6={res['cb6'][i][0]}({res['cb6'][i][1]}) truth={truth[r['message_id']]} | {r['text'][:110]}")

    res = run_all([(t, "anon") for t, _ in TARGETS])
    print("\n=== G6 targets / controls ===")
    for v in prompts:
        ok = sum(res[v][i][0] == e for i, (_, e) in enumerate(TARGETS))
        print(f"[{v:6}] matches expectation: {ok}/{len(TARGETS)} | " + " ".join(f"{res[v][i][0][0]}{'' if res[v][i][0] == e else '!'}" for i, (_, e) in enumerate(TARGETS)))
    for i, (t, e) in enumerate(TARGETS):
        all_rows.append({"set": "targets", "message_id": f"T{i + 1}", "truth": e, **{v: res[v][i][0] for v in prompts},
                         **{f"{v}_reason": res[v][i][1] for v in prompts}, "text": t[:300]})
    with open(out / "gate_regression.csv", "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(all_rows[0]), extrasaction="ignore")
        w.writeheader()
        w.writerows(all_rows)
    print("\nsaved:", out / "gate_regression.csv")


if __name__ == "__main__":
    main()
