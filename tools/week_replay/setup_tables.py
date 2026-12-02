"""Create (or drop) a private set of result tables for one replay run, so a week can be replayed without touching the main tables.

    python -X utf8 tools/week_replay/setup_tables.py --prefix wkl_            # create wkl_classified_messages_dirty, wkl_client_ready_leads, wkl_dedup_log
    python -X utf8 tools/week_replay/setup_tables.py --prefix wkl_ --drop     # remove them again

The webhook and its classifiers read TABLE_PREFIX from the environment (webhook.py, Deduper, casino / crypto-buyer classifiers),
so a server started with TABLE_PREFIX=wkl_ writes only into these tables.  Schema, defaults and the constraints the code relies on
(uq_group_message_leadtype, source_lead_id unique) are copied from the main tables.  Only prefixes starting with "wk" are accepted,
so this script can never create or drop the main or the test_ tables.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
from dotenv import load_dotenv  # noqa: E402

load_dotenv(REPO / ".env")

import asyncpg  # noqa: E402


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--prefix", required=True, help='table prefix, must match ^wk[a-z0-9_]*_$ (e.g. "wkl_", "wkc_")')
    ap.add_argument("--drop", action="store_true")
    a = ap.parse_args()
    if not re.fullmatch(r"wk[a-z0-9_]*_", a.prefix):
        sys.exit(f"refusing prefix {a.prefix!r}: it must look like wk<name>_ so main/test_ tables are never touched")
    p = a.prefix
    conn = await asyncpg.connect(os.environ["POSTGRES_DSN"])
    try:
        if a.drop:
            for t in ("classified_messages_dirty", "client_ready_leads", "dedup_log"):
                await conn.execute(f"DROP TABLE IF EXISTS {p}{t}")
            print("dropped", [p + t for t in ("classified_messages_dirty", "client_ready_leads", "dedup_log")])
            return
        for t in ("classified_messages_dirty", "client_ready_leads", "dedup_log"):
            exists = await conn.fetchval("select to_regclass($1)", f"public.{p}{t}")
            if exists:
                sys.exit(f"{p}{t} already exists: use --drop first or pick another prefix")
        async with conn.transaction():
            await conn.execute(f"CREATE TABLE {p}classified_messages_dirty (LIKE classified_messages_dirty INCLUDING DEFAULTS INCLUDING IDENTITY)")
            await conn.execute(f"ALTER TABLE {p}classified_messages_dirty ADD CONSTRAINT {p}classified_messages_dirty_pkey PRIMARY KEY (id)")
            await conn.execute(f"ALTER TABLE {p}classified_messages_dirty ADD CONSTRAINT {p}uq_group_message_leadtype UNIQUE (group_id, message_id, lead_type)")
            await conn.execute(f"CREATE TABLE {p}client_ready_leads (LIKE client_ready_leads INCLUDING DEFAULTS INCLUDING IDENTITY)")
            await conn.execute(f"ALTER TABLE {p}client_ready_leads ADD CONSTRAINT {p}client_ready_leads_pkey PRIMARY KEY (id)")
            await conn.execute(f"ALTER TABLE {p}client_ready_leads ADD CONSTRAINT {p}client_ready_leads_source_lead_id_key UNIQUE (source_lead_id)")
            await conn.execute(f"CREATE TABLE {p}dedup_log (LIKE dedup_log INCLUDING DEFAULTS INCLUDING IDENTITY)")
            await conn.execute(f"ALTER TABLE {p}dedup_log ADD CONSTRAINT {p}dedup_log_pkey PRIMARY KEY (username)")
        print("created", [p + t for t in ("classified_messages_dirty", "client_ready_leads", "dedup_log")])
        print(f'start the server with  TABLE_PREFIX={p}')
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(main())
