"""BigQuery side of the Big Pond pipeline.

Pattern for every load: write rows to a per-run staging table in the bigpond
dataset (expires after 1 day, dropped when the run ends), then MERGE into the
target on its unique key inside a transaction. Nothing is ever appended blindly.
"""

from __future__ import annotations

import logging
import time
from collections import OrderedDict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Iterable

log = logging.getLogger("bigpond.loader")

# --------------------------------------------------------------------------- #
# Transforms (pure functions, no GCP dependencies)
# --------------------------------------------------------------------------- #


def _dec(v: Any) -> str | None:
    """Decimal/number -> string for NUMERIC columns (no float rounding)."""
    if v is None:
        return None
    return str(v if isinstance(v, Decimal) else Decimal(str(v)))


def _float(v: Any) -> float | None:
    return None if v is None else float(v)


def _int(v: Any) -> int | None:
    return None if v is None else int(v)


def _ts(v: Any) -> str | None:
    """ISO-8601 (e.g. 2026-11-28T05:48:49.000Z) -> BigQuery-friendly UTC timestamp string."""
    if not v:
        return None
    dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f+00:00")


def _in_window(row_date: str, start: date, end: date) -> bool:
    return start <= date.fromisoformat(row_date) <= end


def podcasts_to_rows(api_rows: Iterable[dict]) -> list[dict]:
    return [{"podcast_id": r["podcast_id"], "title": r.get("title")} for r in api_rows if r.get("podcast_id")]


def revenue_to_rows(api_rows: Iterable[dict], start: date, end: date) -> tuple[list[dict], list[dict], int]:
    """Returns (daily_revenue rows, daily_revenue_positions rows, rows dropped as out-of-window).

    Positions are summed per (date, podcast_id, zone).
    """
    rev: list[dict] = []
    pos: "OrderedDict[tuple, dict]" = OrderedDict()
    dropped = 0
    for r in api_rows:
        if not r.get("date") or not r.get("podcast_id") or not _in_window(r["date"], start, end):
            dropped += 1
            continue
        rev.append({
            "date": r["date"],
            "podcast_id": r["podcast_id"],
            "title": r.get("title"),
            "downloads": _int(r.get("downloads")),
            "sold_impressions": _int(r.get("sold_impressions")),
            "available_impressions": _int(r.get("available_impressions")),
            "fill_rate": _float(r.get("fill_rate")),
            "gross_revenue": _dec(r.get("gross_revenue")),
            "net_revenue": _dec(r.get("net_revenue")),
        })
        for p in r.get("positions") or []:
            zone = p.get("zone") or "UNKNOWN"
            key = (r["date"], r["podcast_id"], zone)
            agg = pos.setdefault(key, {"date": r["date"], "podcast_id": r["podcast_id"], "zone": zone,
                                       "gross_revenue": Decimal(0), "impressions": 0, "inventory": 0})
            agg["gross_revenue"] += Decimal(str(p.get("gross_revenue") or 0))
            agg["impressions"] += int(p.get("impressions") or 0)
            agg["inventory"] += int(p.get("inventory") or 0)
    pos_rows = [{**v, "gross_revenue": str(v["gross_revenue"])} for v in pos.values()]
    return rev, pos_rows, dropped


def downloads_to_rows(api_rows: Iterable[dict], start: date, end: date) -> tuple[list[dict], int]:
    out, dropped = [], 0
    for r in api_rows:
        if not r.get("date") or not r.get("podcast_id") or not _in_window(r["date"], start, end):
            dropped += 1
            continue
        out.append({
            "date": r["date"],
            "podcast_id": r["podcast_id"],
            "downloads_total": _int(r.get("downloads_total")),
            "downloads_percent": _float(r.get("downloads_percent")),
        })
    return out, dropped


def episodes_to_rows(api_rows: Iterable[dict], snapshot_date: date) -> list[dict]:
    return [{
        "snapshot_date": snapshot_date.isoformat(),
        "episode_id": r["episode_id"],
        "podcast_id": r["podcast_id"],
        "title": r.get("title"),
        "published_at": _ts(r.get("published_at")),
        "duration": _int(r.get("duration")),
        "episode_number": _int(r.get("episode_number")),
        "downloads_total": _int(r.get("downloads_total")),
        "last_synced_at": _ts(r.get("last_synced_at")),
    } for r in api_rows if r.get("episode_id") and r.get("podcast_id")]


# --------------------------------------------------------------------------- #
# SQL (pure functions so they can be dry-run / reviewed independently)
# --------------------------------------------------------------------------- #

def _d(d: date) -> str:
    return f"DATE '{d.isoformat()}'"


def window_statements(t: dict[str, str], s: dict[str, str], start: date, end: date, ts: str = "_run_ts") -> list[str]:
    """MERGE statements for one date window. t = target table ids, s = staging table ids."""
    w = f"BETWEEN {_d(start)} AND {_d(end)}"
    return [
        f"""MERGE `{t['revenue']}` T
USING (SELECT * FROM `{s['revenue']}` WHERE TRUE
       QUALIFY ROW_NUMBER() OVER (PARTITION BY date, podcast_id) = 1) S
ON T.date = S.date AND T.podcast_id = S.podcast_id AND T.date {w}
WHEN MATCHED THEN UPDATE SET
  title = S.title, downloads = S.downloads, sold_impressions = S.sold_impressions,
  available_impressions = S.available_impressions, fill_rate = S.fill_rate,
  gross_revenue = S.gross_revenue, net_revenue = S.net_revenue, loaded_at = {ts}
WHEN NOT MATCHED THEN INSERT
  (date, podcast_id, title, downloads, sold_impressions, available_impressions, fill_rate, gross_revenue, net_revenue, loaded_at)
  VALUES (S.date, S.podcast_id, S.title, S.downloads, S.sold_impressions, S.available_impressions, S.fill_rate,
          S.gross_revenue, S.net_revenue, {ts})""",
        f"""MERGE `{t['positions']}` T
USING (SELECT * FROM `{s['positions']}` WHERE TRUE
       QUALIFY ROW_NUMBER() OVER (PARTITION BY date, podcast_id, zone) = 1) S
ON T.date = S.date AND T.podcast_id = S.podcast_id AND T.zone = S.zone AND T.date {w}
WHEN MATCHED THEN UPDATE SET
  gross_revenue = S.gross_revenue, impressions = S.impressions, inventory = S.inventory, loaded_at = {ts}
WHEN NOT MATCHED THEN INSERT (date, podcast_id, zone, gross_revenue, impressions, inventory, loaded_at)
  VALUES (S.date, S.podcast_id, S.zone, S.gross_revenue, S.impressions, S.inventory, {ts})""",
        # A show-day that came back from the API is authoritative for its zones:
        # drop zones Big Pond no longer reports for that show-day.
        f"""DELETE FROM `{t['positions']}` T
WHERE T.date {w}
  AND EXISTS (SELECT 1 FROM `{s['revenue']}` r WHERE r.date = T.date AND r.podcast_id = T.podcast_id)
  AND NOT EXISTS (SELECT 1 FROM `{s['positions']}` p
                  WHERE p.date = T.date AND p.podcast_id = T.podcast_id AND p.zone = T.zone)""",
        f"""MERGE `{t['downloads']}` T
USING (SELECT * FROM `{s['downloads']}` WHERE TRUE
       QUALIFY ROW_NUMBER() OVER (PARTITION BY date, podcast_id) = 1) S
ON T.date = S.date AND T.podcast_id = S.podcast_id AND T.date {w}
WHEN MATCHED THEN UPDATE SET
  downloads_total = S.downloads_total, downloads_percent = S.downloads_percent, loaded_at = {ts}
WHEN NOT MATCHED THEN INSERT (date, podcast_id, downloads_total, downloads_percent, loaded_at)
  VALUES (S.date, S.podcast_id, S.downloads_total, S.downloads_percent, {ts})""",
    ]


def podcasts_statements(target: str, staging: str, ts: str = "_run_ts") -> list[str]:
    return [
        f"DELETE FROM `{target}` WHERE TRUE",
        f"""INSERT INTO `{target}` (podcast_id, title, loaded_at)
SELECT podcast_id, ANY_VALUE(title), {ts} FROM `{staging}` GROUP BY podcast_id""",
    ]


def snapshot_statement(target: str, staging: str, snapshot_date: date) -> str:
    return f"""MERGE `{target}` T
USING (SELECT * FROM `{staging}` WHERE TRUE
       QUALIFY ROW_NUMBER() OVER (PARTITION BY snapshot_date, episode_id) = 1) S
ON T.snapshot_date = S.snapshot_date AND T.episode_id = S.episode_id AND T.snapshot_date = {_d(snapshot_date)}
WHEN NOT MATCHED THEN INSERT
  (snapshot_date, episode_id, podcast_id, title, published_at, duration, episode_number, downloads_total, last_synced_at, loaded_at)
  VALUES (S.snapshot_date, S.episode_id, S.podcast_id, S.title, S.published_at, S.duration, S.episode_number,
          S.downloads_total, S.last_synced_at, CURRENT_TIMESTAMP())"""


def as_transaction(statements: list[str]) -> str:
    body = ";\n\n".join(statements)
    return f"DECLARE _run_ts TIMESTAMP DEFAULT CURRENT_TIMESTAMP();\nBEGIN TRANSACTION;\n\n{body};\n\nCOMMIT TRANSACTION;"


# --------------------------------------------------------------------------- #
# BigQuery loader
# --------------------------------------------------------------------------- #

def _schemas():
    from google.cloud.bigquery import SchemaField as F
    return {
        "podcasts": [F("podcast_id", "STRING"), F("title", "STRING")],
        "revenue": [F("date", "DATE"), F("podcast_id", "STRING"), F("title", "STRING"), F("downloads", "INT64"),
                    F("sold_impressions", "INT64"), F("available_impressions", "INT64"), F("fill_rate", "FLOAT64"),
                    F("gross_revenue", "NUMERIC"), F("net_revenue", "NUMERIC")],
        "positions": [F("date", "DATE"), F("podcast_id", "STRING"), F("zone", "STRING"),
                      F("gross_revenue", "NUMERIC"), F("impressions", "INT64"), F("inventory", "INT64")],
        "downloads": [F("date", "DATE"), F("podcast_id", "STRING"), F("downloads_total", "INT64"),
                      F("downloads_percent", "FLOAT64")],
        "episodes": [F("snapshot_date", "DATE"), F("episode_id", "STRING"), F("podcast_id", "STRING"),
                     F("title", "STRING"), F("published_at", "TIMESTAMP"), F("duration", "INT64"),
                     F("episode_number", "INT64"), F("downloads_total", "INT64"), F("last_synced_at", "TIMESTAMP")],
    }


class BigQueryLoader:
    TARGETS = {
        "podcasts": "podcasts",
        "revenue": "daily_revenue",
        "positions": "daily_revenue_positions",
        "downloads": "daily_downloads",
        "episodes": "episode_snapshots",
    }

    def __init__(self, project: str, dataset: str, run_id: str, location: str = "US"):
        from google.cloud import bigquery
        self.bq = bigquery
        self.client = bigquery.Client(project=project, location=location)
        self.project, self.dataset, self.run_id = project, dataset, run_id
        self.schemas = _schemas()
        self._seq = 0

    def target(self, kind: str) -> str:
        return f"{self.project}.{self.dataset}.{self.TARGETS[kind]}"

    # ----------------------------------------------------------- staging
    def _stage(self, kind: str, rows: list[dict]) -> str:
        self._seq += 1
        table_id = f"{self.project}.{self.dataset}._stg_{kind}_{self.run_id}_{self._seq}"
        table = self.bq.Table(table_id, schema=self.schemas[kind])
        table.expires = datetime.now(timezone.utc) + timedelta(days=1)
        self.client.create_table(table)
        if rows:
            cfg = self.bq.LoadJobConfig(schema=self.schemas[kind],
                                        write_disposition=self.bq.WriteDisposition.WRITE_APPEND)
            self.client.load_table_from_json(rows, table_id, job_config=cfg).result()
        return table_id

    def _drop(self, table_ids: Iterable[str]) -> None:
        for t in table_ids:
            try:
                self.client.delete_table(t, not_found_ok=True)
            except Exception as exc:  # expiry will clean it up anyway
                log.warning("Could not drop staging table %s: %s", t, exc)

    def _query(self, sql: str, attempts: int = 4):
        for attempt in range(1, attempts + 1):
            try:
                job = self.client.query(sql)
                job.result()
                return job
            except Exception as exc:
                msg = str(exc).lower()
                concurrent = "concurrent update" in msg or "transaction is aborted" in msg or "could not serialize" in msg
                if not concurrent or attempt == attempts:
                    raise
                wait = 15 * attempt
                log.warning("BigQuery concurrent-update conflict; retry %d in %ss", attempt, wait)
                time.sleep(wait)

    # ----------------------------------------------------------- loads
    def replace_podcasts(self, rows: list[dict]) -> None:
        if not rows:
            raise ValueError("refusing to replace podcasts with zero rows")
        stg = self._stage("podcasts", rows)
        try:
            self._query(as_transaction(podcasts_statements(self.target("podcasts"), stg)))
        finally:
            self._drop([stg])

    def merge_window(self, start: date, end: date, revenue: list[dict], positions: list[dict],
                     downloads: list[dict]) -> None:
        staged: dict[str, str] = {}
        try:
            staged["revenue"] = self._stage("revenue", revenue)
            staged["positions"] = self._stage("positions", positions)
            staged["downloads"] = self._stage("downloads", downloads)
            targets = {k: self.target(k) for k in ("revenue", "positions", "downloads")}
            self._query(as_transaction(window_statements(targets, staged, start, end)))
        finally:
            self._drop(staged.values())

    def insert_snapshot(self, snapshot_date: date, rows: list[dict]) -> int:
        stg = self._stage("episodes", rows)
        try:
            job = self._query(snapshot_statement(self.target("episodes"), stg, snapshot_date))
            return int(job.num_dml_affected_rows or 0)
        finally:
            self._drop([stg])

    def revenue_rows_for(self, day: date) -> int:
        sql = f"SELECT COUNT(*) AS n FROM `{self.target('revenue')}` WHERE date = {_d(day)}"
        return int(next(iter(self.client.query(sql).result())).n)
