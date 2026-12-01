-- One row per day for a date range: does daily_pagetype_revenue tie to daily_country_revenue?
--   imp_diff_pct      pagetype impressions vs country impressions. Expect within about +/-0.1%.
--   alloc_diff        SUM(v_daily_site_revenue.allocated_net_revenue) - SUM(net_revenue). Expect 0 (floating point).
--   approx_vs_booked  approx_revenue vs booked net_revenue. Expect about -1.5% to -3%.
-- Change the dates below as needed.
DECLARE start_date DATE DEFAULT DATE '2026-11-01';
DECLARE end_date   DATE DEFAULT DATE '2026-11-30';

WITH pt AS (
  SELECT date, SUM(impressions) AS pt_impressions, SUM(approx_revenue) AS approx_revenue, ANY_VALUE(source_file) AS source_file
  FROM `ga4-on3-media.wunderkind.daily_pagetype_revenue`
  WHERE date BETWEEN start_date AND end_date
  GROUP BY date
),
cr AS (
  SELECT date, SUM(impressions) AS country_impressions, SUM(net_revenue) AS net_revenue
  FROM `ga4-on3-media.wunderkind.daily_country_revenue`
  WHERE date BETWEEN start_date AND end_date
  GROUP BY date
),
v AS (
  SELECT date, SUM(allocated_net_revenue) AS allocated_net_revenue
  FROM `ga4-on3-media.wunderkind.v_daily_site_revenue`
  WHERE date BETWEEN start_date AND end_date
  GROUP BY date
)
SELECT
  date,
  pt.pt_impressions,
  cr.country_impressions,
  ROUND(100 * SAFE_DIVIDE(pt.pt_impressions - cr.country_impressions, cr.country_impressions), 3) AS imp_diff_pct,
  ROUND(cr.net_revenue, 2)                                        AS booked_net_revenue,
  ROUND(v.allocated_net_revenue, 2)                               AS allocated_net_revenue,
  ROUND(v.allocated_net_revenue - cr.net_revenue, 6)              AS alloc_diff,
  ROUND(pt.approx_revenue, 2)                                     AS approx_revenue,
  ROUND(100 * SAFE_DIVIDE(pt.approx_revenue - cr.net_revenue, cr.net_revenue), 2) AS approx_vs_booked_pct,
  pt.source_file
FROM pt
FULL JOIN cr USING (date)
LEFT JOIN v USING (date)
ORDER BY date;
