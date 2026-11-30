#!/usr/bin/env python3
"""Step 7 / ongoing check: compare BigQuery against the Big Pond API for a week.

For each show and in total: gross_revenue, net_revenue, downloads (from
revenue/daily) and downloads_total (from podcasts/downloads), API vs BigQuery.
Default week: the most recent full Monday-Sunday before today (America/Chicago).
Read-only on both sides. Never prints the API key.

    pip install requests google-cloud-secret-manager google-cloud-bigquery
    python3 bigpond/scripts/validate.py [--start YYYY-MM-DD --end YYYY-MM-DD]
Exit code 0 if everything matches, 1 if any difference.
"""

from __future__ import annotations

import argparse
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bigpond_client import BigPondClient, get_api_key  # noqa: E402

PROJECT, DATASET, SECRET = "ga4-on3-media", "bigpond", "bigpond-api-key"
METRICS = ("gross", "net", "rev_downloads", "dl_downloads")


def last_full_week(today: date) -> tuple[date, date]:
    this_monday = today - timedelta(days=today.weekday())
    return this_monday - timedelta(days=7), this_monday - timedelta(days=1)


def blank():
    return {"gross": Decimal(0), "net": Decimal(0), "rev_downloads": 0, "dl_downloads": 0}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start")
    ap.add_argument("--end")
    a = ap.parse_args()
    start, end = last_full_week(datetime.now(ZoneInfo("America/Chicago")).date())
    if a.start:
        start = date.fromisoformat(a.start)
    if a.end:
        end = date.fromisoformat(a.end)
    s, e = start.isoformat(), end.isoformat()
    print(f"Validating {s} .. {e} ({start:%a} to {end:%a})")

    # ---- API
    client = BigPondClient(get_api_key(PROJECT, SECRET))
    api, titles = defaultdict(blank), {}
    for r in client.revenue_daily(s, e):
        x = api[r["podcast_id"]]
        x["gross"] += Decimal(str(r.get("gross_revenue") or 0))
        x["net"] += Decimal(str(r.get("net_revenue") or 0))
        x["rev_downloads"] += int(r.get("downloads") or 0)
        titles[r["podcast_id"]] = r.get("title")
    for r in client.downloads_daily(s, e):
        api[r["podcast_id"]]["dl_downloads"] += int(r.get("downloads_total") or 0)

    # ---- BigQuery
    from google.cloud import bigquery
    bq = bigquery.Client(project=PROJECT)
    sql = f"""
    WITH rv AS (
      SELECT podcast_id, ANY_VALUE(title) title, SUM(gross_revenue) gross, SUM(net_revenue) net, SUM(downloads) rev_downloads
      FROM `{PROJECT}.{DATASET}.daily_revenue` WHERE date BETWEEN @s AND @e GROUP BY 1),
    dl AS (
      SELECT podcast_id, SUM(downloads_total) dl_downloads
      FROM `{PROJECT}.{DATASET}.daily_downloads` WHERE date BETWEEN @s AND @e GROUP BY 1)
    SELECT podcast_id, rv.title, rv.gross, rv.net, rv.rev_downloads, dl.dl_downloads
    FROM rv FULL JOIN dl USING (podcast_id)"""
    cfg = bigquery.QueryJobConfig(query_parameters=[bigquery.ScalarQueryParameter("s", "DATE", s),
                                                    bigquery.ScalarQueryParameter("e", "DATE", e)])
    bqd = defaultdict(blank)
    for row in bq.query(sql, job_config=cfg).result():
        bqd[row.podcast_id] = {"gross": row.gross or Decimal(0), "net": row.net or Decimal(0),
                               "rev_downloads": row.rev_downloads or 0, "dl_downloads": row.dl_downloads or 0}
        titles.setdefault(row.podcast_id, row.title)

    # ---- compare
    ids = sorted(set(api) | set(bqd), key=lambda p: -api[p]["gross"])
    hdr = f"{'show':40} {'API gross':>11} {'BQ gross':>11} {'API net':>11} {'BQ net':>11} {'API dl':>9} {'BQ dl':>9} {'dl endpoint API/BQ':>19}  status"
    print("\n" + hdr + "\n" + "-" * len(hdr))
    tot_a, tot_b, bad = blank(), blank(), 0
    for p in ids:
        x, y = api[p], bqd[p]
        ok = all(x[m] == y[m] for m in METRICS)
        bad += not ok
        for m in METRICS:
            tot_a[m] += x[m]
            tot_b[m] += y[m]
        print(f"{(titles.get(p) or p)[:40]:40} {x['gross']:>11,.2f} {y['gross']:>11,.2f} {x['net']:>11,.2f} {y['net']:>11,.2f} "
              f"{x['rev_downloads']:>9,} {y['rev_downloads']:>9,} {x['dl_downloads']:>9,}/{y['dl_downloads']:<9,}  {'OK' if ok else 'DIFF'}")
    print("-" * len(hdr))
    ok = all(tot_a[m] == tot_b[m] for m in METRICS)
    print(f"{'TOTAL (' + str(len(ids)) + ' shows)':40} {tot_a['gross']:>11,.2f} {tot_b['gross']:>11,.2f} {tot_a['net']:>11,.2f} "
          f"{tot_b['net']:>11,.2f} {tot_a['rev_downloads']:>9,} {tot_b['rev_downloads']:>9,} "
          f"{tot_a['dl_downloads']:>9,}/{tot_b['dl_downloads']:<9,}  {'OK' if ok else 'DIFF'}")
    print(f"\n{bad} show(s) differ. API requests used: {client.request_count}")
    return 0 if bad == 0 and ok else 1


if __name__ == "__main__":
    sys.exit(main())
