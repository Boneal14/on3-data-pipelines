-- Wunderkind pagetype report: tables and view. Safe to re-run.
-- CREATE TABLE IF NOT EXISTS never drops or changes an existing table; the view is CREATE OR REPLACE.
-- Run in the BigQuery console or:
--   bq query --project_id=ga4-on3-media --use_legacy_sql=false < wunderkind_pagetype/sql/01_tables.sql
-- Dataset ga4-on3-media.wunderkind (US) already exists.

-- 1. Staging: replaced (WRITE_TRUNCATE) by every load job from the Apps Script. Never query it for reporting.
CREATE TABLE IF NOT EXISTS `ga4-on3-media.wunderkind._stage_pagetype` (
  date           DATE,
  pagetype       STRING,
  impressions    INT64,
  approx_revenue FLOAT64
)
OPTIONS (description = 'Staging for the Wunderkind pagetype report CSV. Overwritten on every load by the wunderkind_pagetype Apps Script. Not for reporting.');

-- 2. Target: one row per date x pagetype.
CREATE TABLE IF NOT EXISTS `ga4-on3-media.wunderkind.daily_pagetype_revenue` (
  date           DATE   NOT NULL,
  pagetype       STRING NOT NULL OPTIONS (description = 'Lowercased and trimmed. Team-site slugs only exist from 2026-11-16; before that only article / unknown / rankings / home / category.'),
  impressions    INT64,
  approx_revenue FLOAT64 OPTIONS (description = 'Wunderkind approximate revenue (USD). Runs ~1.5-3% below booked net_revenue; use v_daily_site_revenue.allocated_net_revenue for finance.'),
  source_file    STRING OPTIONS (description = 'Attachment filename the row came from, e.g. pagetype_report_20261130.csv'),
  loaded_at      TIMESTAMP,
  PRIMARY KEY (date, pagetype) NOT ENFORCED
)
PARTITION BY date
OPTIONS (description = 'Wunderkind daily "pagetype report" email (rolling ~30 days, restated). Each load DELETEs the file\'s date range and re-INSERTs it, so rows are never duplicated and history older than the window is kept. Loader: wunderkind_pagetype/ in on3-data-pipelines.');

-- 3. Pagetype -> site mapping. Maintained by hand; seeded once by 02_seed_site_map.sql.
CREATE TABLE IF NOT EXISTS `ga4-on3-media.wunderkind.pagetype_site_map` (
  pagetype     STRING NOT NULL OPTIONS (description = 'Lowercase pagetype exactly as in daily_pagetype_revenue. One row per pagetype.'),
  site_name    STRING OPTIONS (description = 'Display name, usually db_main.Site.Name. NULL = not decided yet (view falls back to pagetype).'),
  site_group   STRING OPTIONS (description = 'Team Site / On3 National / Rivals / High School / Unattributed. NULL = not decided yet (view shows UNMAPPED).'),
  site_key     INT64  OPTIONS (description = 'db_main.Site.Key when matched to a site'),
  match_method STRING OPTIONS (description = 'How the row was set: site_name_exact, rule, manual, unmatched, ambiguous'),
  needs_review BOOL   OPTIONS (description = 'TRUE = a human should confirm or fill in site_name / site_group'),
  review_note  STRING,
  updated_at   TIMESTAMP,
  PRIMARY KEY (pagetype) NOT ENFORCED
)
OPTIONS (description = 'Maps Wunderkind pagetype values to On3 sites and finance site groups. Draft seeded from db_main.Site; rows with needs_review = TRUE need a human decision.');

-- 4. Finance view: each day's booked net_revenue (daily_country_revenue) allocated to pagetypes by approx_revenue share.
CREATE OR REPLACE VIEW `ga4-on3-media.wunderkind.v_daily_site_revenue`
OPTIONS (description = 'Wunderkind revenue by pagetype/site per day. allocated_net_revenue = day SUM(daily_country_revenue.net_revenue) x pagetype share of that day\'s approx_revenue, so it ties to booked revenue. NULL allocated_net_revenue = no booked revenue loaded for that day yet. Site breakdown only exists from 2026-11-16.')
AS
WITH pt AS (
  SELECT date, pagetype, SUM(impressions) AS impressions, SUM(approx_revenue) AS approx_revenue
  FROM `ga4-on3-media.wunderkind.daily_pagetype_revenue`
  GROUP BY date, pagetype
),
pt_day AS (
  SELECT date, SUM(approx_revenue) AS day_approx_revenue, SUM(impressions) AS day_impressions
  FROM pt
  GROUP BY date
),
booked AS (
  SELECT date, SUM(net_revenue) AS day_net_revenue
  FROM `ga4-on3-media.wunderkind.daily_country_revenue`
  GROUP BY date
),
site_map AS (  -- guard against an accidental duplicate pagetype row double-counting revenue
  SELECT LOWER(TRIM(pagetype)) AS pagetype, ANY_VALUE(site_name) AS site_name, ANY_VALUE(site_group) AS site_group
  FROM `ga4-on3-media.wunderkind.pagetype_site_map`
  GROUP BY 1
)
SELECT
  pt.date,
  pt.pagetype,
  COALESCE(m.site_name, pt.pagetype)   AS site_name,
  COALESCE(m.site_group, 'UNMAPPED')    AS site_group,
  pt.impressions,
  pt.approx_revenue,
  b.day_net_revenue * COALESCE(
    SAFE_DIVIDE(pt.approx_revenue, NULLIF(d.day_approx_revenue, 0)),
    SAFE_DIVIDE(pt.impressions, d.day_impressions)          -- only if a whole day has 0 approx_revenue
  ) AS allocated_net_revenue
FROM pt
JOIN pt_day d USING (date)
LEFT JOIN booked b USING (date)
LEFT JOIN site_map m ON m.pagetype = pt.pagetype;
