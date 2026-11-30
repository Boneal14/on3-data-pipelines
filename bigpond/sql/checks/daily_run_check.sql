-- Did this morning's runs load yesterday? Run any time after 09:15 CT.
-- check_date defaults to yesterday (America/Chicago). To check a specific day, replace
-- the expression in `p` with e.g. DATE '2026-11-30'.
--
-- How to read it:
--   status = OK      -> yesterday's revenue and downloads are in, and the 7-day window was reloaded today
--   loaded_by        -> which run last wrote yesterday's revenue, from loaded_at (CT):
--                       before 09:00 = bigpond-daily; 09:00-09:59 = bigpond-daily-retry; later = manual run
--   window_*         -> the daily run re-MERGEs the last 7 days; window_reloaded_today = TRUE means it ran today
WITH p AS (
  SELECT DATE_SUB(CURRENT_DATE('America/Chicago'), INTERVAL 1 DAY) AS d
),
rev AS (
  SELECT COUNT(*) AS n, SUM(gross_revenue) AS gross, SUM(net_revenue) AS net, MAX(loaded_at) AS loaded
  FROM `ga4-on3-media.bigpond.daily_revenue`, p WHERE date = p.d
),
pos AS (
  SELECT COUNT(*) AS n FROM `ga4-on3-media.bigpond.daily_revenue_positions`, p WHERE date = p.d
),
dl AS (
  SELECT COUNT(*) AS n, SUM(downloads_total) AS downloads, MAX(loaded_at) AS loaded
  FROM `ga4-on3-media.bigpond.daily_downloads`, p WHERE date = p.d
),
win AS (
  SELECT COUNT(*) AS n, MIN(loaded_at) AS min_loaded
  FROM `ga4-on3-media.bigpond.daily_revenue`, p WHERE date BETWEEN DATE_SUB(p.d, INTERVAL 6 DAY) AND p.d
),
pod AS (
  SELECT COUNT(*) AS n, MAX(loaded_at) AS loaded FROM `ga4-on3-media.bigpond.podcasts`
)
SELECT
  p.d AS check_date,
  CASE
    WHEN rev.n > 0 AND dl.n > 0
         AND DATE(win.min_loaded, 'America/Chicago') = CURRENT_DATE('America/Chicago') THEN 'OK'
    WHEN rev.n = 0 THEN 'MISSING: no revenue rows for check_date'
    WHEN dl.n = 0 THEN 'MISSING: no downloads rows for check_date'
    ELSE 'STALE: 7-day window not reloaded today'
  END AS status,
  rev.n AS revenue_rows,
  rev.gross AS gross_revenue,
  rev.net AS net_revenue,
  pos.n AS position_rows,
  dl.n AS downloads_rows,
  dl.downloads AS downloads,
  FORMAT_TIMESTAMP('%Y-%m-%d %H:%M', rev.loaded, 'America/Chicago') AS revenue_loaded_at_ct,
  CASE
    WHEN rev.loaded IS NULL THEN 'not loaded'
    WHEN DATE(rev.loaded, 'America/Chicago') < CURRENT_DATE('America/Chicago') THEN 'an earlier day'
    WHEN EXTRACT(HOUR FROM DATETIME(rev.loaded, 'America/Chicago')) < 9 THEN 'bigpond-daily (07:00)'
    WHEN EXTRACT(HOUR FROM DATETIME(rev.loaded, 'America/Chicago')) = 9 THEN 'bigpond-daily-retry (09:00)'
    ELSE 'manual run'
  END AS loaded_by,
  win.n AS window_revenue_rows,
  FORMAT_TIMESTAMP('%Y-%m-%d %H:%M', win.min_loaded, 'America/Chicago') AS window_oldest_load_ct,
  DATE(win.min_loaded, 'America/Chicago') = CURRENT_DATE('America/Chicago') AS window_reloaded_today,
  pod.n AS podcasts_rows,
  FORMAT_TIMESTAMP('%Y-%m-%d %H:%M', pod.loaded, 'America/Chicago') AS podcasts_loaded_at_ct
FROM p, rev, pos, dl, win, pod;
