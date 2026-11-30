#!/usr/bin/env python3
"""Step 2: smoke-test every Big Pond endpoint for one recent day.

Reads the API key from Secret Manager with your gcloud Application Default
Credentials. Prints row counts, one sample row per endpoint, and a few data
checks. Never prints the key.

Usage (from the repo root):
    python3 bigpond/scripts/test_endpoints.py [--day YYYY-MM-DD]
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bigpond_client import BigPondAPIError, BigPondClient, get_api_key  # noqa: E402

PROJECT = "ga4-on3-media"
SECRET = "bigpond-api-key"


def dumps(obj) -> str:
    return json.dumps(obj, indent=2, default=lambda o: str(o) if isinstance(o, Decimal) else repr(o))


def types_of(row: dict) -> dict:
    return {k: type(v).__name__ for k, v in row.items()}


def section(title: str) -> None:
    print(f"\n{'=' * 70}\n{title}\n{'=' * 70}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--day", help="Day to test (default: yesterday, America/Chicago)")
    args = ap.parse_args()

    today_ct = datetime.now(ZoneInfo("America/Chicago")).date()
    day = date.fromisoformat(args.day) if args.day else today_ct - timedelta(days=1)
    d = day.isoformat()
    print(f"Testing day {d} (today in Chicago is {today_ct})")

    try:
        key = get_api_key(PROJECT, SECRET)
    except Exception as exc:
        print(f"Could not read secret {SECRET} from Secret Manager: {type(exc).__name__}: {exc}")
        print("Run `gcloud auth application-default login` and make sure you have Secret Accessor on it.")
        return 2
    print(f"Read API key from Secret Manager (length {len(key)}; not printed)")
    client = BigPondClient(key)
    del key

    # ---------------------------------------------------------------- podcasts
    section("GET /public/podcasts")
    try:
        podcasts = client.podcasts()
    except BigPondAPIError as e:
        print(f"FAILED: {e}")
        return 1
    print(f"rows: {len(podcasts)}")
    if podcasts:
        print("sample:", dumps(podcasts[0]))
        print("types:", types_of(podcasts[0]))
        print("\nAll shows (for the Simplecast mapping question):")
        for p in sorted(podcasts, key=lambda p: p.get("title") or ""):
            print(f"  {p.get('podcast_id')}  {p.get('title')}")

    # ----------------------------------------------------------------- revenue
    section(f"GET /public/revenue/daily  start=end={d}")
    try:
        rev = client.revenue_daily(d, d)
    except BigPondAPIError as e:
        if e.status == 403:
            print(f"STOP: revenue returned 403 ({e.code}: {e.message}).")
            print("Revenue API access is not enabled on our Big Pond account. Nothing else to do until it is.")
            return 3
        print(f"FAILED: {e}")
        return 1
    print(f"rows: {len(rev)}")
    if not rev:
        print(f"No revenue rows for {d}. If this is yesterday, data may not have landed yet; "
              f"re-run with --day {(day - timedelta(days=1)).isoformat()}")
    else:
        print("sample:", dumps(rev[0]))
        print("types:", types_of(rev[0]))
        zones = sorted({p.get("zone") for r in rev for p in r.get("positions") or []}, key=str)
        print(f"distinct position zones: {zones}")
        dup_zone_rows = sum(1 for r in rev if len({p.get('zone') for p in r.get('positions') or []})
                            != len(r.get('positions') or []))
        print(f"rows with repeated zones in positions[]: {dup_zone_rows}")
        print("\nper show: gross / net / net÷gross / sum(positions.gross) / sum(positions.inventory) vs available / fill_rate vs sold÷available")
        for r in rev:
            pos = r.get("positions") or []
            pg = sum(Decimal(str(p.get("gross_revenue") or 0)) for p in pos)
            pinv = sum(int(p.get("inventory") or 0) for p in pos)
            g, n = Decimal(str(r.get("gross_revenue") or 0)), Decimal(str(r.get("net_revenue") or 0))
            ratio = f"{(n / g):.3f}" if g else "-"
            avail, sold = r.get("available_impressions") or 0, r.get("sold_impressions") or 0
            calc_fill = f"{100 * sold / avail:.2f}" if avail else "-"
            print(f"  {(r.get('title') or '')[:35]:35} gross={g} net={n} ratio={ratio} "
                  f"pos_gross={pg} inv={pinv}/{avail} fill={r.get('fill_rate')}/{calc_fill}")

    # --------------------------------------------------------------- downloads
    section(f"GET /public/podcasts/downloads  start=end={d}")
    try:
        dl = client.downloads_daily(d, d)
    except BigPondAPIError as e:
        print(f"FAILED: {e}")
        return 1
    print(f"rows: {len(dl)}")
    if dl:
        print("sample:", dumps(dl[0]))
        print("types:", types_of(dl[0]))
        pct_sum = sum(Decimal(str(r.get("downloads_percent") or 0)) for r in dl)
        print(f"sum of downloads_percent across shows for {d}: {pct_sum}  (≈100 means it's share-of-total)")
        rev_dl = {r["podcast_id"]: r.get("downloads") for r in rev}
        mism = [(r["podcast_id"], r.get("downloads_total"), rev_dl.get(r["podcast_id"]))
                for r in dl if r["podcast_id"] in rev_dl and r.get("downloads_total") != rev_dl[r["podcast_id"]]]
        print(f"shows where downloads.downloads_total != revenue.downloads: {len(mism)} of {len(dl)}")
        for m in mism[:5]:
            print(f"  {m[0]}: downloads_total={m[1]} revenue.downloads={m[2]}")
        keys = defaultdict(int)
        for r in dl:
            keys[(r.get("date"), r.get("podcast_id"))] += 1
        print(f"duplicate (date, podcast_id) keys: {sum(1 for v in keys.values() if v > 1)}")

    # ---------------------------------------------------------------- episodes
    week_start = (day - timedelta(days=6)).isoformat()
    section(f"GET /public/episodes  published {week_start}..{d}")
    try:
        eps = client.episodes(start=week_start, end=d)
    except BigPondAPIError as e:
        print(f"FAILED: {e}")
        return 1
    print(f"rows: {len(eps)}")
    if eps:
        print("sample:", dumps(eps[0]))
        print("types:", types_of(eps[0]))
        print(f"null episode_number: {sum(1 for e in eps if e.get('episode_number') is None)}")
        print(f"latest last_synced_at: {max((e.get('last_synced_at') or '') for e in eps)}")

    section("Summary")
    print(f"podcasts={len(podcasts)} revenue={len(rev)} downloads={len(dl)} episodes(published last 7d)={len(eps)}")
    print(f"API requests used: {client.request_count}")
    rl = {k: v for k, v in client.last_rate_limit.items()}
    print(f"last rate-limit headers: {rl or 'none returned'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
