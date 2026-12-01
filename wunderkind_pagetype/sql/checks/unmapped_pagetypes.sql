-- Pagetypes that still need a human decision, with revenue for the month (allocated = ties to booked).
-- New pagetypes that are not in pagetype_site_map at all show as in_map = FALSE: run 02_seed_site_map.sql to
-- add draft rows for them, then review.
DECLARE month_start DATE DEFAULT DATE '2026-11-01';

SELECT
  v.pagetype,
  m.pagetype IS NOT NULL                    AS in_map,
  m.match_method,
  m.site_name                               AS suggested_site_name,
  SUM(v.impressions)                        AS impressions,
  ROUND(SUM(v.approx_revenue), 2)           AS approx_revenue,
  ROUND(SUM(v.allocated_net_revenue), 2)    AS allocated_net_revenue,
  m.review_note
FROM `ga4-on3-media.wunderkind.v_daily_site_revenue` v
LEFT JOIN `ga4-on3-media.wunderkind.pagetype_site_map` m USING (pagetype)
WHERE v.date BETWEEN month_start AND LAST_DAY(month_start)
  AND (m.pagetype IS NULL OR m.needs_review OR m.site_group IS NULL)
GROUP BY 1, 2, 3, 4, 8
ORDER BY allocated_net_revenue DESC;
