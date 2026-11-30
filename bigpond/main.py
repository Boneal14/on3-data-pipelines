"""Big Pond Podcasts -> BigQuery Cloud Function (gen2, HTTP).

POST a JSON body with a `mode`:
  {"mode": "daily"}          podcasts + last 7 days (ending yesterday, America/Chicago) of revenue and downloads
  {"mode": "daily_retry"}    no-op if yesterday's revenue is already loaded; otherwise rerun daily and fail if still missing
  {"mode": "weekly"}         one episode snapshot dated today (America/Chicago)
  {"mode": "backfill", "start": "YYYY-MM-DD", "end": "YYYY-MM-DD"}
                             revenue + downloads in 30-day chunks; returns next_start if it stopped early
  {"mode": "find_earliest", "since": "YYYY-MM-DD"}
                             first date with revenue / downloads data (read-only)

Responses: 200 ok, 400 bad request, 500 failure. Failures are logged at
ERROR with component=bigpond, which the Cloud Monitoring alert matches.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
import traceback
import uuid
from calendar import monthrange
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import functions_framework

from bigpond_client import BigPondClient, get_api_key
import loader as L

PROJECT = os.environ.get("GCP_PROJECT", "ga4-on3-media")
DATASET = os.environ.get("BQ_DATASET", "bigpond")
SECRET_ID = os.environ.get("SECRET_ID", "bigpond-api-key")
TZ = ZoneInfo(os.environ.get("PIPELINE_TZ", "America/Chicago"))
DAILY_WINDOW_DAYS = int(os.environ.get("DAILY_WINDOW_DAYS", "7"))
BACKFILL_CHUNK_DAYS = 30
# Stop starting new chunks after this many seconds; leaves headroom under the
# 60-minute function timeout for one chunk plus a full rate-limit pause (15 min).
BACKFILL_BUDGET_SECONDS = int(os.environ.get("BACKFILL_BUDGET_SECONDS", "2400"))

# ------------------------------------------------------------------ logging
_CTX: dict = {}


class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        msg = record.getMessage()
        if record.exc_info:
            msg = f"{msg}\n{''.join(traceback.format_exception(*record.exc_info))}"
        entry = {"severity": record.levelname, "message": msg, "component": "bigpond", "logger": record.name, **_CTX}
        entry.update(getattr(record, "fields", {}) or {})
        return json.dumps(entry, default=str)


def _setup_logging() -> None:
    handler = logging.StreamHandler(sys.stdout)  # stdout + JSON => Cloud Logging parses severity
    handler.setFormatter(_JsonFormatter())
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(logging.INFO)


_setup_logging()
log = logging.getLogger("bigpond")


def _info(msg: str, **fields) -> None:
    log.info(msg, extra={"fields": fields})


def _warn(msg: str, **fields) -> None:
    log.warning(msg, extra={"fields": fields})


# ------------------------------------------------------------------ errors
class BadRequest(Exception):
    pass


class PipelineError(Exception):
    def __init__(self, message: str, result: dict | None = None):
        super().__init__(message)
        self.result = result or {}


# ------------------------------------------------------------------ context (swappable in tests)
class Context:
    def __init__(self, run_id: str):
        self.run_id = run_id
        self._api = None
        self._loader = None

    def api(self) -> BigPondClient:
        if self._api is None:
            # Read the secret on every invocation so a rotated key is picked up without a redeploy.
            self._api = BigPondClient(get_api_key(PROJECT, SECRET_ID))
        return self._api

    def loader(self) -> L.BigQueryLoader:
        if self._loader is None:
            self._loader = L.BigQueryLoader(PROJECT, DATASET, self.run_id)
        return self._loader


def today_ct() -> date:
    return datetime.now(TZ).date()


def _parse_date(body: dict, key: str, default: date | None = None) -> date:
    v = body.get(key)
    if v is None:
        if default is None:
            raise BadRequest(f"'{key}' is required (YYYY-MM-DD)")
        return default
    try:
        return date.fromisoformat(str(v))
    except ValueError:
        raise BadRequest(f"'{key}' must be YYYY-MM-DD, got {v!r}")


def _endpoint_rows(endpoint: str, n: int, **fields) -> None:
    _info(f"{endpoint} returned {n} rows", event="endpoint_rows", endpoint=endpoint, rows=n, **fields)


# ------------------------------------------------------------------ shared steps
def _refresh_podcasts(ctx: Context) -> int:
    rows = L.podcasts_to_rows(ctx.api().podcasts())
    _endpoint_rows("podcasts", len(rows))
    if rows:
        ctx.loader().replace_podcasts(rows)
    return len(rows)


def _load_window(ctx: Context, start: date, end: date) -> dict:
    api = ctx.api()
    rng = {"start": start.isoformat(), "end": end.isoformat()}
    rev_api = api.revenue_daily(start.isoformat(), end.isoformat())
    _endpoint_rows("revenue/daily", len(rev_api), **rng)
    dl_api = api.downloads_daily(start.isoformat(), end.isoformat())
    _endpoint_rows("podcasts/downloads", len(dl_api), **rng)

    rev, pos, rev_dropped = L.revenue_to_rows(rev_api, start, end)
    dl, dl_dropped = L.downloads_to_rows(dl_api, start, end)
    if rev_dropped or dl_dropped:
        _warn("Dropped rows outside the requested window or missing keys",
              revenue_dropped=rev_dropped, downloads_dropped=dl_dropped, **rng)
    if rev or dl:
        ctx.loader().merge_window(start, end, rev, pos, dl)
    return {**rng, "revenue_rows": len(rev), "position_rows": len(pos), "downloads_rows": len(dl),
            "revenue_dates": sorted({r["date"] for r in rev})}


# ------------------------------------------------------------------ modes
def run_daily(body: dict, ctx: Context, strict_yesterday: bool = False) -> dict:
    yesterday = today_ct() - timedelta(days=1)
    start = yesterday - timedelta(days=DAILY_WINDOW_DAYS - 1)

    problems = []
    n_podcasts = _refresh_podcasts(ctx)
    if n_podcasts == 0:
        problems.append("podcasts returned 0 rows (podcasts table left unchanged)")

    w = _load_window(ctx, start, yesterday)
    result = {"podcasts_rows": n_podcasts, **w, "yesterday": yesterday.isoformat()}
    if w["revenue_rows"] == 0:
        problems.append(f"revenue/daily returned 0 rows for {start}..{yesterday}")
    if w["downloads_rows"] == 0:
        problems.append(f"podcasts/downloads returned 0 rows for {start}..{yesterday}")

    has_yesterday = yesterday.isoformat() in w["revenue_dates"]
    result["yesterday_revenue_loaded"] = has_yesterday
    if not has_yesterday:
        if strict_yesterday:
            problems.append(f"revenue for {yesterday} still missing at the retry run")
        else:
            _warn(f"Revenue for {yesterday} not available yet; bigpond-daily-retry will check again at 9:00 CT",
                  event="yesterday_revenue_missing", day=yesterday.isoformat())

    if problems:
        raise PipelineError("ZERO_ROWS / MISSING DATA: " + "; ".join(problems), result)
    return result


def run_daily_retry(body: dict, ctx: Context) -> dict:
    yesterday = today_ct() - timedelta(days=1)
    n = ctx.loader().revenue_rows_for(yesterday)
    if n > 0:
        _info(f"Revenue for {yesterday} already loaded ({n} rows); retry not needed",
              event="retry_skipped", day=yesterday.isoformat(), rows=n)
        return {"skipped": True, "yesterday": yesterday.isoformat(), "existing_rows": n}
    _warn(f"Revenue for {yesterday} missing; rerunning daily load", event="retry_running", day=yesterday.isoformat())
    return {"skipped": False, **run_daily(body, ctx, strict_yesterday=True)}


def run_weekly(body: dict, ctx: Context) -> dict:
    snapshot = today_ct()
    eps = ctx.api().episodes()
    _endpoint_rows("episodes", len(eps), snapshot_date=snapshot.isoformat())
    if not eps:
        raise PipelineError("ZERO_ROWS: episodes returned 0 rows; no snapshot written")
    rows = L.episodes_to_rows(eps, snapshot)
    inserted = ctx.loader().insert_snapshot(snapshot, rows)
    _info(f"Snapshot {snapshot}: {inserted} rows inserted of {len(rows)} fetched",
          event="snapshot_inserted", snapshot_date=snapshot.isoformat(), inserted=inserted, fetched=len(rows))
    return {"snapshot_date": snapshot.isoformat(), "episodes_fetched": len(rows), "inserted": inserted}


def run_backfill(body: dict, ctx: Context, started: float | None = None) -> dict:
    started = started if started is not None else time.monotonic()
    yesterday = today_ct() - timedelta(days=1)
    start = _parse_date(body, "start")
    end = min(_parse_date(body, "end", yesterday), yesterday)
    chunk_days = int(body.get("chunk_days", BACKFILL_CHUNK_DAYS))
    if not 1 <= chunk_days <= 30:
        raise BadRequest("chunk_days must be between 1 and 30")
    if start > end:
        raise BadRequest(f"start {start} is after end {end} (end is capped at yesterday)")

    podcasts = _refresh_podcasts(ctx)
    chunks, cur = [], start
    while cur <= end:
        if time.monotonic() - started > BACKFILL_BUDGET_SECONDS:
            _info(f"Backfill time budget reached; stopping before {cur}", event="backfill_paused",
                  next_start=cur.isoformat())
            break
        cend = min(cur + timedelta(days=chunk_days - 1), end)
        w = _load_window(ctx, cur, cend)
        w.pop("revenue_dates", None)
        chunks.append(w)
        _info(f"Backfill chunk {cur}..{cend} loaded", event="backfill_chunk", **w)
        cur = cend + timedelta(days=1)

    done = cur > end
    return {
        "done": done,
        "next_start": None if done else cur.isoformat(),
        "end": end.isoformat(),
        "podcasts_rows": podcasts,
        "chunks": chunks,
        "revenue_rows": sum(c["revenue_rows"] for c in chunks),
        "downloads_rows": sum(c["downloads_rows"] for c in chunks),
        "api_requests": ctx.api().request_count,
    }


def run_find_earliest(body: dict, ctx: Context) -> dict:
    api = ctx.api()
    yesterday = today_ct() - timedelta(days=1)
    since = _parse_date(body, "since", date(2020, 1, 1))
    out = {}
    for name, path, fetch in (("revenue", "/public/revenue/daily", api.revenue_daily),
                              ("downloads", "/public/podcasts/downloads", api.downloads_daily)):
        earliest = None
        m = since.replace(day=1)
        while m <= yesterday:
            lo = max(m, since)
            hi = min(m.replace(day=monthrange(m.year, m.month)[1]), yesterday)
            if api.count(path, lo.isoformat(), hi.isoformat()) > 0:
                rows = fetch(lo.isoformat(), hi.isoformat())
                earliest = min(r["date"] for r in rows) if rows else lo.isoformat()
                break
            m = (m.replace(day=28) + timedelta(days=4)).replace(day=1)
        out[f"{name}_earliest"] = earliest
        _info(f"Earliest {name} date: {earliest}", event="find_earliest", endpoint=name, earliest=earliest)
    found = [v for v in out.values() if v]
    out["suggested_backfill_start"] = min(found) if found else None
    out["since"] = since.isoformat()
    out["api_requests"] = api.request_count
    return out


MODES = {
    "daily": run_daily,
    "daily_retry": run_daily_retry,
    "weekly": run_weekly,
    "backfill": run_backfill,
    "find_earliest": run_find_earliest,
}


def _response(status: int, payload: dict):
    return json.dumps(payload, default=str), status, {"Content-Type": "application/json"}


def handle(body: dict, ctx: Context | None = None):
    started = time.monotonic()
    mode = body.get("mode")
    run_id = f"{datetime.now(TZ):%Y%m%d%H%M%S}_{uuid.uuid4().hex[:6]}"
    _CTX.clear()
    _CTX.update({"mode": mode, "run_id": run_id})
    ctx = ctx or Context(run_id)
    try:
        if mode not in MODES:
            raise BadRequest(f"mode must be one of {sorted(MODES)}, got {mode!r}")
        _info(f"bigpond {mode} run started", event="run_started", body=body)
        fn = MODES[mode]
        result = fn(body, ctx, started) if mode == "backfill" else fn(body, ctx)
        result = {"ok": True, "mode": mode, "run_id": run_id,
                  "seconds": round(time.monotonic() - started, 1), **result}
        _info(f"bigpond {mode} run succeeded", event="run_succeeded", result=result)
        return _response(200, result)
    except BadRequest as exc:
        _warn(f"Bad request: {exc}", event="bad_request")
        return _response(400, {"ok": False, "mode": mode, "error": str(exc)})
    except PipelineError as exc:
        log.error(f"bigpond {mode} run FAILED: {exc}", extra={"fields": {"event": "run_failed", "result": exc.result}})
        return _response(500, {"ok": False, "mode": mode, "run_id": run_id, "error": str(exc), **exc.result})
    except Exception as exc:
        log.error(f"bigpond {mode} run FAILED: {type(exc).__name__}: {exc}", exc_info=True,
                  extra={"fields": {"event": "run_failed"}})
        return _response(500, {"ok": False, "mode": mode, "run_id": run_id, "error": f"{type(exc).__name__}: {exc}"})
    finally:
        _CTX.clear()


@functions_framework.http
def run(request):
    return handle(request.get_json(silent=True) or {})
