# Wunderkind pagetype report → BigQuery

Daily load of Wunderkind's emailed **"pagetype report"** into `ga4-on3-media.wunderkind`, so finance can break
Wunderkind revenue out by team site at month end. Revenue is allocated so it ties exactly to booked
`daily_country_revenue.net_revenue`.

```
Wunderkind (no-reply@wunderkind.co) ─ email "pagetype report", ~09:35 CT daily
  to brandon@d17.com → brandon.oneal@on3.com Gmail
        │  attachment pagetype_report_YYYYMMDD.csv (rolling ~30 days, restated)
        ▼
Apps Script project (runs as brandon.oneal@on3.com, BigQuery advanced service)
  runScheduled()  triggers 10:30 and 14:00 America/Chicago
    1. newest matching email from the last 3 days → CSV attachment
    2. load job → wunderkind._stage_pagetype (WRITE_TRUNCATE, explicit schema)
    3. one multi-statement query: guards → BEGIN TRANSACTION; DELETE date range; INSERT; COMMIT
    4. any failure → email brandon.oneal@on3.com with error + stack
        ▼
wunderkind.daily_pagetype_revenue ──┐
wunderkind.pagetype_site_map ───────┼──▶ view wunderkind.v_daily_site_revenue  (finance uses this)
wunderkind.daily_country_revenue ───┘      (booked net_revenue, loaded by the existing Spiny pipeline; read-only here)
```

## ⚠️ Read before using the numbers

1. **Team-site detail only starts 2026-11-16.** Before that Wunderkind only reports `article / unknown / rankings /
   home / category`. For November 2026, $7,097 of $15,538 (46%) sits in **Unattributed**, almost all from Nov 1–15.
   December onward should have site detail for the whole month.
2. **Use `allocated_net_revenue`, not `approx_revenue`.** `approx_revenue` runs below booked revenue
   (November: −1.3% for the month, −0.3% to −2.8% by day). The view spreads each day's booked `net_revenue`
   across pagetypes by their share of that day's `approx_revenue`, so the site breakdown sums to booked revenue.
3. **Never append these files.** Each file restates the last ~30 days. The loader replaces the file's date range,
   which is why reloading is harmless and history older than 30 days is kept. (Appending is the bug we hit in the
   Wunderkind/Spiny country revenue pipeline.)
4. **`pagetype_site_map` is a draft.** 56 pagetypes (≈$59, 0.4% of November) need a human decision and show as
   `UNMAPPED`. See [Site mapping](#site-mapping).

## Contents

| Path | What it is |
|---|---|
| `apps_script/Code.js` | Entry points, Gmail lookup, BigQuery load/query, alerts, triggers |
| `apps_script/Sql.js` | The multi-statement load SQL (guards + delete/insert transaction). Single source of truth |
| `apps_script/appsscript.json` | Manifest: time zone `America/Chicago`, V8, BigQuery advanced service v2 |
| `apps_script/.claspignore`, `.clasp.json.example` | For pushing with clasp |
| `sql/01_tables.sql` | DDL: staging, target, site map, view. Idempotent (`IF NOT EXISTS` / `CREATE OR REPLACE VIEW`) |
| `sql/02_seed_site_map.sql` | Adds draft map rows for new pagetypes. Never changes existing rows |
| `sql/month_end_by_site.sql` | Finance month-end query (site group × site) |
| `sql/checks/reconcile_daily.sql` | Per-day impressions and revenue vs `daily_country_revenue` |
| `sql/checks/unmapped_pagetypes.sql` | Pagetypes that still need a mapping decision, with revenue |

## BigQuery objects (`ga4-on3-media.wunderkind`, US)

| Object | Grain / notes |
|---|---|
| `_stage_pagetype` | The last CSV loaded. Overwritten every run. Not for reporting |
| `daily_pagetype_revenue` | `date, pagetype, impressions, approx_revenue, source_file, loaded_at`. One row per date × pagetype. Partitioned by `date`. `pagetype` is lowercased and trimmed |
| `pagetype_site_map` | `pagetype, site_name, site_group` + review columns `site_key` (db_main.Site.Key), `match_method`, `needs_review`, `review_note`, `updated_at` |
| `v_daily_site_revenue` | `date, pagetype, site_name, site_group, impressions, approx_revenue, allocated_net_revenue`. `site_name` falls back to the pagetype, `site_group` to `UNMAPPED`. `allocated_net_revenue` is NULL for a day with no booked revenue loaded yet |

`site_group` values: `Team Site`, `On3 National`, `Rivals`, `High School`, `Unattributed`.

This pipeline never writes to `daily_country_revenue`, `monthly_revenue`, `_gcs_daily_country_revenue` or `test_import`.

## Load logic and safety guards

Everything after staging happens in **one** BigQuery script job (`apps_script/Sql.js`). It refuses to load, and
changes nothing, if the staged file has:

- fewer than **20 distinct dates** (a partial or broken file can't wipe history),
- a **gap** in its date range (the DELETE covers min..max, so a gap would delete days it doesn't reload),
- an empty `date` or `pagetype`, or
- duplicate `(date, pagetype)` rows after lowercasing.

Then, in a transaction: `DELETE … WHERE date BETWEEN min AND max`, `INSERT` the staged rows with `source_file`
(the attachment name) and `loaded_at`. A failure inside the transaction rolls it back.

The script also checks before that job:

- the CSV header is exactly `date,pagetype,impressions,approx_revenue` (column changes fail loudly instead of
  loading shifted data), and the staged row count equals the file's data rows;
- the file is **not older** than the file that already loaded those dates (compares the YYYYMMDD in `source_file`).
  Loading an old file over newer restated numbers is refused unless you pass `force` (see Backfill).

A script lock stops two runs overlapping. On the 14:00 run, if today's email still hasn't arrived, the newest one is
reloaded (harmless) and a **[WARN]** email is sent.

## Setup (one time)

Do this signed in as **brandon.oneal@on3.com** (the account that owns the inbox and runs the GAM ingestion script).

1. **Create the BigQuery objects** (already done on 2026-12-01; re-running is safe):
   ```bash
   bq query --project_id=ga4-on3-media --use_legacy_sql=false < wunderkind_pagetype/sql/01_tables.sql
   bq query --project_id=ga4-on3-media --use_legacy_sql=false < wunderkind_pagetype/sql/02_seed_site_map.sql
   ```
2. **Create the Apps Script project.** Either:
   - **clasp** (recommended so the repo is the source):
     ```bash
     npm install -g @google/clasp
     ```
     ```bash
     clasp login
     ```
     Turn on the Apps Script API once at https://script.google.com/home/usersettings, then:
     ```bash
     cd wunderkind_pagetype && clasp create --type standalone --title "Wunderkind pagetype → BigQuery" --rootDir apps_script
     ```
     This writes `.clasp.json` (the script ID; fine to commit). If you created the project in the browser instead,
     copy `.clasp.json.example` to `.clasp.json` and paste its script ID (Project Settings → IDs).
     ```bash
     cd wunderkind_pagetype && clasp push
     ```
   - **or by hand:** new project at https://script.google.com, paste `Code.js` and `Sql.js` as two files, and replace
     the manifest with `appsscript.json` (Project Settings → "Show appsscript.json"). Set the GCP project if prompted.
3. In the editor, run **`checkLatest`** once. Approve the Gmail, BigQuery, Mail and trigger permissions. It logs the
   newest email and its row count and loads nothing.
4. Run **`runScheduled`** once by hand and check the log shows the expected summary row, then run
   `sql/checks/reconcile_daily.sql`.
5. Run **`installTriggers`**. It deletes any existing `runScheduled` triggers (so duplicates can't pile up) and
   creates two daily ones at ~10:30 and ~14:00 America/Chicago. Apps Script fires within about ±15 minutes of that.
   Check under Triggers (clock icon): exactly two.

The manifest sets the script time zone to `America/Chicago`; the triggers also pass it explicitly.

## Deploy a code change

```bash
cd wunderkind_pagetype && clasp push
```
Triggers keep pointing at `runScheduled`, so nothing else is needed. Change the load SQL in `apps_script/Sql.js`
(not in a copy). Re-run `installTriggers` only if you change trigger times in `CONFIG.triggerTimes`.

## Re-run and backfill

All of these are run from the Apps Script editor (select the function, Run). For functions with arguments, add a
temporary wrapper, e.g. `function tmp() { backfillDate('2026-11-20'); }`, run it, then delete it.

| Need | Run |
|---|---|
| Reload today's (newest) file now | `runScheduled()`; harmless to repeat |
| See what would be loaded, load nothing | `checkLatest()` |
| Load one specific email | `backfillMessage('<gmail message id>')`: the id is the hex string in the Gmail URL after `#inbox/` or "Show original" → Message ID |
| Load the file for a report date | `backfillDate('2026-11-20')` loads `pagetype_report_20261120.csv` |
| Rebuild history from a date | `backfillFrom('2026-10-15')` loads every file from that report date through the newest, **oldest first**, so the newest restatement ends up winning for every date |

**Loading an older file on its own** (`backfillMessage` / `backfillDate`) is refused if any of its dates were
already loaded from a newer file, because it would overwrite newer restated numbers with stale ones. Either use
`backfillFrom(...)` (which finishes with the newest file), or pass `true` as the second argument and then reload the
newest file with `runScheduled()`.

How far back you can go depends on what is still in Gmail. Each file covers ~30 days, so one file per month is
enough to fill history; `backfillFrom` loading every daily file is simply the safe default. Apps Script stops a run
at 6 minutes (~10–20 s per file); if it stops, run `backfillFrom` again from the last report date in the log.

## Daily checks

- **Failures** email brandon.oneal@on3.com with subject `[ALERT] Wunderkind pagetype load failed`, the error and the
  stack trace. Execution history: Apps Script → Executions.
- **Did it load?**
  ```sql
  SELECT source_file, MAX(loaded_at) AS loaded_at, MIN(date) AS min_date, MAX(date) AS max_date, COUNT(*) AS rows
  FROM `ga4-on3-media.wunderkind.daily_pagetype_revenue`
  WHERE date >= DATE_SUB(CURRENT_DATE('America/Chicago'), INTERVAL 35 DAY)
  GROUP BY source_file ORDER BY loaded_at DESC;
  ```
- **Does it tie?** `sql/checks/reconcile_daily.sql`: `imp_diff_pct` within about ±0.1%, `alloc_diff` = 0.

## Site mapping

`pagetype_site_map` was seeded on 2026-12-01 by `sql/02_seed_site_map.sql` from the 140 pagetypes in the first file:

| match_method | rows | How |
|---|---|---|
| `rule` | 13 | Generic page types → Unattributed; news, college_team_database, nascar, transferportal, nil, recruits, rankings → On3 National; rivals → Rivals; highschool → High School |
| `site_name_exact` | 71 | pagetype equals exactly one live `db_main.Site` (Type Team or HighSchool) by `Name` or URL path, ignoring case and punctuation (`inside_carolina` = "Inside Carolina", `goblackknightscom` = "GoBlackKnights.com"). 65 → Team Site, 6 → High School |
| `site_name_exact`, needs_review | 3 | Matched a Type=Team site with no school (Softball America, JCGridiron, Field of 68): name filled, group left for you |
| `ambiguous` | 1 | `ksr` matches both "KSR" (Key 24) and "KSR+" (Key 395) |
| `unmatched` | 52 | `5goats_pro` (probably 5GOATs, Key 397), `buffblitz`, `fourquarterfriday`, `thebigspur`, `message_boards_all_sites`, `gonzaga`, `canisius`, `deleware`, and 44 school names (`arizona`, `maryland`, `byu`, `utah`, …) |

`db_main.Site.Slug` is the school slug (`texas-longhorns`), not the brand, so matching uses `Name` / URL path.

**To review:** run `sql/checks/unmapped_pagetypes.sql`, then for each row decide and update, e.g.
```sql
UPDATE `ga4-on3-media.wunderkind.pagetype_site_map`
SET site_name = '5GOATs', site_group = 'On3 National', site_key = 397,
    match_method = 'manual', needs_review = FALSE, review_note = 'Confirmed by <name> <date>', updated_at = CURRENT_TIMESTAMP()
WHERE pagetype = '5goats_pro';
```
Changes show up in the view immediately and apply to all past dates. **New pagetypes** appear as `UNMAPPED`
(and in `unmapped_pagetypes.sql` with `in_map = FALSE`); run `02_seed_site_map.sql` to add draft rows for them.
Keep one row per pagetype.

## Month-end (finance)

`sql/month_end_by_site.sql`: set `month_start`, run. Returns `site_group, site_name, impressions, revenue,
pct_of_total` sorted by revenue. `revenue` is `allocated_net_revenue` and sums to booked Wunderkind revenue for the
month. For a group-level summary, group by `site_group` only.

Wait until the month's last day has loaded (the email on the 1st, ~09:35 CT, covers through the last day) and
`daily_country_revenue` has the same day. Days keep being restated for ~30 days, so numbers for the last days of a
month can still move slightly afterwards.

## Validation on first load (2026-12-01, `pagetype_report_20261130.csv`, 2026-11-01 → 2026-11-30)

The load SQL was run against BigQuery exactly as in `Sql.js`; the CSV was staged with the same schema and verified
row-for-row (1,305 rows, 2,653,593 impressions, $15,336.69 approx_revenue, matching the file).

- **Impressions vs `daily_country_revenue`:** 29 of 30 days within ±0.05%; worst day 2026-11-02 at −0.111%
  (76,400 vs 76,485). Month: 2,653,593 vs 2,654,122 (−0.02%).
- **Allocation:** `SUM(allocated_net_revenue)` equals `SUM(net_revenue)` on all 30 days (difference 0.000000).
  Month: $15,537.90 both.
- **approx vs booked:** −1.29% for the month (−0.32% to −2.79% by day).
- **Idempotency:** two consecutive loads of the same file gave identical results (1,305 rows, 2,653,593
  impressions, $15,336.69).
- **Guard:** a 5-day staged file was refused ("only 5 distinct dates … need >= 20. Nothing changed.") and the
  target was unchanged.

Not yet exercised end to end: the Apps Script itself (Gmail lookup, load job, triggers, alert email). Steps 3–5 of
Setup do that.
