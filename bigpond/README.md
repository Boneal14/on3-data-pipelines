# Big Pond Podcasts → BigQuery

Daily load of Big Pond Podcasts revenue and downloads, plus weekly episode
snapshots, into `ga4-on3-media.bigpond`.

```
Cloud Scheduler (America/Chicago)            Cloud Function gen2 `bigpond-loader` (us-central1, python312)
  bigpond-daily        07:00 daily  ─┐         - reads API key from Secret Manager on every run
  bigpond-daily-retry  09:00 daily  ─┼─ OIDC ─▶ - calls api.bigpondpodcasts.com/api/v1
  bigpond-weekly       08:00 Sunday ─┘         - loads a per-run staging table, MERGEs into targets
                                                       │
                                                       ▼
                                   BigQuery ga4-on3-media.bigpond (US)
                                                       │
                       Cloud Logging ─▶ log-based alert ─▶ email (function error / zero rows / scheduler failure)
```

## ⚠️ Two caveats before you use the data

1. **Zone-level revenue (`daily_revenue_positions`) only starts on 2025-01-06.** Big Pond returns no `positions[]`
   before that date. Revenue from 2024-09-04 to 2025-01-05 (~$173K gross) exists only at the show-day level in
   `daily_revenue`, so zone breakdowns and "sum of zones = total" checks only work from 2025-01-06 on.
2. **Big Pond refreshes only about a third of episodes each Saturday.** On 2026-11-28 only ~34% of episodes got a new
   `last_synced_at`; older and low-activity episodes are refreshed every 1–5 weeks. In `v_episode_weekly_downloads`
   an episode that was not refreshed shows `weekly_downloads = 0` with `was_refreshed = FALSE` (that 0 means
   "not refreshed", not "no downloads"), and the next refresh carries all the downloads since. Totals over time are
   correct; per-week numbers for older episodes are lumpy. Filter on `was_refreshed` when that matters.

## Contents

| Path | What it is |
|---|---|
| `main.py` | Function entry point (`run`), one HTTP function with a `mode` parameter |
| `loader.py` | Transforms and BigQuery staging + MERGE logic |
| `bigpond_client.py` | API client: Secret Manager key, paging, rate limiting, 429/5xx retries |
| `sql/` | DDL for the dataset, tables and view. Idempotent; never drops data |
| `sql/checks/daily_run_check.sql` | One-row health check: did this morning's runs load yesterday? |
| `deploy.sh` | Creates service accounts and IAM, deploys the function, Scheduler jobs, alerting. Safe to re-run |
| `scripts/invoke.sh` | Call the function once with your own gcloud identity |
| `scripts/backfill.sh` | Find the earliest data / run a backfill to completion |
| `scripts/validate.py` | Compare BigQuery with the API for a week, per show and in total |
| `scripts/test_endpoints.py` | Smoke-test every API endpoint for one day |
| `tests/` | Offline unit tests (`python -m unittest discover -s tests` from `bigpond/`) |

## Function modes

POST a JSON body to the function. Responses: 200 ok, 400 bad request, 500 failure.

| Body | What it does |
|---|---|
| `{"mode":"daily"}` | Replace `podcasts`; pull `revenue/daily` and `podcasts/downloads` for the 7 days ending yesterday (Chicago) and MERGE. Fails (500) if any endpoint returns 0 rows. If only *yesterday's* revenue is missing, logs a WARNING and succeeds; the 9:00 retry handles it. |
| `{"mode":"daily_retry"}` | If `daily_revenue` already has rows for yesterday, does nothing (no API calls). Otherwise reruns `daily` and fails if yesterday is still missing. |
| `{"mode":"weekly"}` | Page through all of `/public/episodes` and insert one snapshot with `snapshot_date` = today (Chicago). Insert-only: re-running the same day adds nothing, past snapshots are never touched. Fails if 0 episodes. |
| `{"mode":"backfill","start":"YYYY-MM-DD","end":"YYYY-MM-DD"}` | Revenue + downloads in 30-day chunks (`end` defaults to and is capped at yesterday). Stops starting new chunks after 40 minutes and returns `next_start`. |
| `{"mode":"find_earliest","since":"YYYY-MM-DD"}` | Read-only. First date with revenue / downloads data, scanning month by month from `since` (default 2020-01-01). |

Every run logs one `endpoint_rows` line per endpoint with its row count.

## Schedules

| Job | Cron (America/Chicago) | Body |
|---|---|---|
| `bigpond-daily` | `0 7 * * *` | `{"mode":"daily"}` |
| `bigpond-daily-retry` | `0 9 * * *` | `{"mode":"daily_retry"}` |
| `bigpond-weekly` | `0 8 * * 0` | `{"mode":"weekly"}` |

Big Pond's revenue for a day lands the next day. Episodes are refreshed by Big Pond on Saturdays.

## Tables

All in `ga4-on3-media.bigpond`. Dated tables are partitioned by day and clustered by `podcast_id`.
Revenue is `NUMERIC` (USD), parsed from the API as exact decimals.
Keys are declared as `PRIMARY KEY ... NOT ENFORCED` and kept unique by the loader's MERGE statements.

| Table | Key | Loaded how |
|---|---|---|
| `podcasts` | `podcast_id` | Fully replaced each daily run (in a transaction; never replaced with an empty list) |
| `daily_revenue` | `date, podcast_id` | Last 7 days re-MERGEd daily, so Big Pond corrections overwrite old values |
| `daily_revenue_positions` | `date, podcast_id, zone` | `positions[]` summed per zone, MERGEd; a zone Big Pond stops reporting for a show-day is deleted |
| `daily_downloads` | `date, podcast_id` | Last 7 days re-MERGEd daily |
| `episode_snapshots` | `snapshot_date, episode_id` | Insert-only weekly snapshot |
| `v_episode_weekly_downloads` (view) | | `downloads_total` minus the previous snapshot's (LAG over `snapshot_date` per `episode_id`) |

`v_episode_weekly_downloads` columns beyond the snapshot fields:

| Column | Meaning |
|---|---|
| `weekly_downloads` | `downloads_total - prev_downloads_total`. For an episode first seen in this snapshot and published after the previous weekly run: its whole `downloads_total`. Otherwise NULL on an episode's first snapshot. Negative values are kept. |
| `prev_snapshot_date`, `days_since_prev_snapshot`, `prev_downloads_total` | From the episode's previous snapshot |
| `is_first_snapshot` | No earlier snapshot for this episode |
| `is_negative` | Big Pond revised the cumulative total down |
| `last_synced_at`, `prev_last_synced_at` | When Big Pond last refreshed the episode, now and as of the previous snapshot |
| `was_refreshed` | TRUE if Big Pond refreshed the episode since our previous snapshot; FALSE means `weekly_downloads` is 0 only because it wasn't refreshed; NULL on the first snapshot |

Load pattern: rows → `_stg_<kind>_<run_id>` staging table (expires after 1 day, dropped at end of run)
→ MERGE inside a multi-statement transaction, filtered to the requested date window.

### Data notes

- **`podcast_id` is Big Pond's own UUID**, not a Simplecast id. 41 of 42 revenue-earning shows have an exact title match
  in `simplecast.podcasts` (exception: Big Pond "Auburn Live Show" vs Simplecast "Auburn Sports Podcast Network").
  No mapping is built yet.
- **Revenue** already has each show's rev-share split applied (matches the dashboard). `net_revenue` ≈ 80% of `gross_revenue`.
- **Zones** come back as `PRE_ROLL`, `MID_ROLL`, `POST_ROLL`. Per show-day, zone `gross_revenue` sums to the row's
  `gross_revenue` within ±$0.01 (rounding).
- **Positions only exist from 2025-01-06** (see caveats at the top).
- **History starts 2024-08-12** (downloads); first non-zero revenue is 2024-09-04.
- **`fill_rate`** is a percentage (`sold / available × 100`), can exceed 100, and is 0 when there is no inventory.
- **`downloads_percent`** meaning is undocumented; it is *not* each show's share of our total (sums to ~0.09/day). Stored as-is.
- **Episode refresh is partial** (see caveats at the top). Negative weeks (Big Pond revising a total down) are left
  visible (`is_negative`).

## Access and security

| Identity | Roles |
|---|---|
| `bigpond-loader@ga4-on3-media.iam.gserviceaccount.com` (function runtime) | Secret Manager Secret Accessor on secret `bigpond-api-key` only; BigQuery Data Editor on dataset `bigpond` only; BigQuery Job User on the project |
| `bigpond-scheduler@ga4-on3-media.iam.gserviceaccount.com` (Scheduler OIDC) | `roles/run.invoker` on `bigpond-loader` only |

The function is not publicly invokable. The API key is never in code, env vars, or logs.

**Temporary:** `user:brandon.oneal@on3.com` also has `roles/run.invoker` on the function, kept while the first week of
scheduled runs is checked. `scripts/invoke.sh` and `scripts/backfill.sh` work without it for project Owners. To return
to Scheduler-only invocation:
```bash
gcloud functions remove-invoker-policy-binding bigpond-loader --region us-central1 --project ga4-on3-media --member user:brandon.oneal@on3.com
```

## Operations

### Deploy or redeploy
```bash
gcloud auth login
bash bigpond/deploy.sh
```
Idempotent. Does not create tables: run the `sql/` files in order (BigQuery console or `bq query --use_legacy_sql=false < file`).

### Rotate the API key (no redeploy)
The function reads `versions/latest` of the secret on every run.
```bash
# 1. add the new key as a new version (typed at a hidden prompt, not in shell history)
read -rs BIGPOND_KEY && printf '%s' "$BIGPOND_KEY" | gcloud secrets versions add bigpond-api-key --project ga4-on3-media --data-file=- && unset BIGPOND_KEY
# 2. confirm the new key works
bash bigpond/scripts/invoke.sh '{"mode":"daily"}'
# 3. find and disable the old version
gcloud secrets versions list bigpond-api-key --project ga4-on3-media
gcloud secrets versions disable <OLD_VERSION_NUMBER> --secret bigpond-api-key --project ga4-on3-media
```
Then revoke the old key in Big Pond. If the new key turns out to be bad, `gcloud secrets versions enable <OLD>`
and `disable` the new one.

### Rerun a backfill
Loads are MERGEs, so any range can be re-run safely.
```bash
bash bigpond/scripts/backfill.sh find                      # earliest date with data (read-only)
bash bigpond/scripts/backfill.sh 2024-08-12                # start .. yesterday
bash bigpond/scripts/backfill.sh 2026-03-01 2026-03-31     # a specific range
```
The script calls the function repeatedly (each call ≤ ~40 min of chunks) until `done`. If interrupted, rerun with the
last printed `next_start`. Avoid 07:00 and 09:00 CT. A full backfill (2024-08-12 → 2026-11-29) took ~12 minutes and
113 API requests.

### Check this morning's runs
After 09:15 CT, run `sql/checks/daily_run_check.sql` in the BigQuery console (or
`bq query --project_id=ga4-on3-media --use_legacy_sql=false < bigpond/sql/checks/daily_run_check.sql`).
It returns one row for yesterday: `status` (`OK` / `MISSING` / `STALE`), row counts, revenue and downloads totals,
when it was loaded and by which run (`loaded_by`), and whether the 7-day window was reloaded today.
When the 07:00 run already loaded yesterday, the 09:00 retry writes nothing; confirm it ran (and skipped) with:
```bash
gcloud scheduler jobs describe bigpond-daily-retry --location us-central1 --project ga4-on3-media --format='value(lastAttemptTime,status)'
gcloud logging read 'resource.labels.service_name="bigpond-loader" AND jsonPayload.event=("retry_skipped" OR "retry_running" OR "run_failed")' \
  --project ga4-on3-media --freshness 1d --format 'value(timestamp,jsonPayload.message)'
```

### Run a job now / reload one day
```bash
gcloud scheduler jobs run bigpond-daily --location us-central1 --project ga4-on3-media
bash bigpond/scripts/invoke.sh '{"mode":"backfill","start":"2026-11-20","end":"2026-11-20"}'
```

### Validate against the API
```bash
python3 bigpond/scripts/validate.py                         # last full Mon–Sun
python3 bigpond/scripts/validate.py --start 2026-11-01 --end 2026-11-30
```

### Logs
```bash
gcloud logging read 'resource.type="cloud_run_revision" AND resource.labels.service_name="bigpond-loader" AND jsonPayload.component="bigpond"' \
  --project ga4-on3-media --freshness 2d --limit 50 --format 'value(timestamp,severity,jsonPayload.mode,jsonPayload.message)'
```

### Alerts
Alert policy "Big Pond pipeline failure (bigpond-loader)" emails brandon.oneal@on3.com (at most once per 5 min) when:
- the function logs ERROR (any failure, an endpoint returning 0 rows, yesterday's revenue still missing at 09:00),
- the function returns 5xx (crash, timeout), or
- a `bigpond-*` Scheduler job fails to call the function.

### Recreate the tables
```bash
for f in bigpond/sql/0*.sql; do bq query --project_id=ga4-on3-media --use_legacy_sql=false < "$f"; done
```
`CREATE ... IF NOT EXISTS` / `CREATE OR REPLACE VIEW`: existing data is kept. To rebuild from scratch, drop the tables
first, recreate, then rerun the backfill (episode snapshots cannot be rebuilt: there is no history in the API).

## API reference

- Base URL `https://api.bigpondpodcasts.com/api/v1`, header `x-api-key`. Read-only; only our shows.
- Rate limit 300 requests / 15 min per key (`RateLimit-*` headers; `RateLimit-Reset` is seconds). The client pauses
  when 10 or fewer requests remain and retries 429/5xx with backoff.
- Endpoints: `/public/podcasts`, `/public/revenue/daily`, `/public/podcasts/downloads` (page-numbered, `limit` ≤ 1000),
  `/public/episodes` (cursor, `limit` ≤ 200; `start`/`end` filter on publish date).
- OpenAPI docs: https://api.bigpondpodcasts.com/api-docs/e0a7e5c3-36ae-4fef-a38b-cf2644c01854/
