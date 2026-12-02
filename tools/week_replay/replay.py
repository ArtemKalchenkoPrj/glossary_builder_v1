"""Replay a week of Telegram messages from a CSV file into a running webhook (POST /classify).

    python -X utf8 tools/week_replay/replay.py --input week.csv --url http://localhost:8000 --rps 2 [--limit N] [--state run1.state] [--wait-prefix wkl_]

Input CSV columns (same export as data/input/raw_messages_week.csv): message_id, text, group_id, username, timestamp  (bio is ignored).
  * rows are sent in timestamp order, like production;
  * /classify answers {"status": "accepted"} at once and does the work in a background task, so the HTTP response cannot be used for
    flow control: the script sends at a fixed rate (--rps) and, with --wait-prefix, afterwards waits until the result table stops growing;
  * --state keeps the ids already sent, so an interrupted run can be resumed with the same command;
  * --dry-run only parses the file and prints the first payloads (no network).
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

csv.field_size_limit(10**9)


def load_rows(path: str, limit: int = 0) -> list[dict]:
    rows = []
    with open(path, encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            text = (r.get("text") or "").strip()
            if not text or not (r.get("message_id") or "").strip():
                continue
            rows.append(r)
    rows.sort(key=lambda r: (r.get("timestamp") or "", int(r["message_id"])))
    return rows[:limit] if limit else rows


def payload(r: dict) -> dict:
    ts = (r.get("timestamp") or "").strip()
    try:
        ts_iso = datetime.fromisoformat(ts.replace("Z", "+00:00")).isoformat() if ts else None
    except ValueError:
        ts_iso = None
    gid = (r.get("group_id") or "").strip()
    return {
        "text": r["text"],
        "message_id": int(r["message_id"]),
        "group_id": int(gid) if gid.lstrip("-").isdigit() else None,
        "username": (r.get("username") or "").strip() or None,
        "timestamp": ts_iso,
    }


async def wait_for_db(prefix: str, quiet_s: int = 90, max_s: int = 3600):
    import asyncpg
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    conn = await asyncpg.connect(os.environ["POSTGRES_DSN"])
    try:
        last, last_change, t0 = -1, time.time(), time.time()
        while time.time() - t0 < max_s:
            n = await conn.fetchval(f"select count(*) from {prefix}classified_messages_dirty")
            if n != last:
                last, last_change = n, time.time()
                print(f"  rows in {prefix}classified_messages_dirty: {n}")
            elif time.time() - last_change > quiet_s:
                print(f"  no new rows for {quiet_s}s: assuming the server is done ({n} rows)")
                return
            await asyncio.sleep(10)
        print("  wait limit reached")
    finally:
        await conn.close()


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", required=True)
    ap.add_argument("--url", default="http://localhost:8000")
    ap.add_argument("--rps", type=float, default=2.0, help="messages per second (the webhook works in the background: do not set this above what the LLM rate limits allow)")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--state", default="", help="file with already sent message ids (resume)")
    ap.add_argument("--wait-prefix", default="", help="TABLE_PREFIX of the server: after sending, wait until <prefix>classified_messages_dirty stops growing")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    rows = load_rows(a.input, a.limit)
    done: set[str] = set()
    if a.state and os.path.exists(a.state):
        done = {line.strip() for line in open(a.state, encoding="utf-8") if line.strip()}
    todo = [r for r in rows if r["message_id"] not in done]
    print(f"rows in file: {len(rows)} | already sent: {len(rows) - len(todo)} | to send: {len(todo)} | rate: {a.rps}/s "
          f"| ETA ~ {len(todo) / a.rps / 60:.0f} min")
    if a.dry_run:
        for r in todo[:3]:
            print(json.dumps(payload(r), ensure_ascii=False)[:300])
        return

    import httpx

    async with httpx.AsyncClient(base_url=a.url.rstrip("/"), timeout=30) as client:
        h = (await client.get("/health")).json()
        print("health:", h)
        sent = failed = 0
        t0 = time.time()
        state_f = open(a.state, "a", encoding="utf-8") if a.state else None
        for i, r in enumerate(todo, 1):
            target = t0 + (i - 1) / a.rps
            if (d := target - time.time()) > 0:
                await asyncio.sleep(d)
            for attempt in range(3):
                try:
                    resp = await client.post("/classify", json=payload(r))
                    if resp.status_code == 200:
                        sent += 1
                        if state_f:
                            state_f.write(r["message_id"] + "\n")
                            state_f.flush()
                        break
                    err = f"HTTP {resp.status_code} {resp.text[:120]}"
                except Exception as e:  # noqa: BLE001
                    err = repr(e)[:120]
                await asyncio.sleep(2 * (attempt + 1))
            else:
                failed += 1
                print(f"  FAILED message_id={r['message_id']}: {err}")
            if i % 200 == 0:
                print(f"  sent {sent}/{len(todo)} failed {failed} | {time.time() - t0:.0f}s")
        print(f"sent {sent}, failed {failed} in {time.time() - t0:.0f}s")
    if a.wait_prefix:
        await wait_for_db(a.wait_prefix)


if __name__ == "__main__":
    asyncio.run(main())
