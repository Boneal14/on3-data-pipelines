-- Month-end Wunderkind revenue by site group and site (for finance).
-- revenue = allocated_net_revenue: each day's booked net_revenue (daily_country_revenue) split by the pagetype's
-- share of Wunderkind approx_revenue, so the total ties to booked revenue.
-- NOTE: the team-site breakdown only starts 2026-11-16. Before that, revenue sits in Unattributed
-- (article / unknown / home / category) and On3 National (rankings). For November 2026 that means ~half the month
-- has no site detail.
DECLARE month_start DATE DEFAULT DATE '2026-11-01';

SELECT
  site_group,
  site_name,
  SUM(impressions)                       AS impressions,
  ROUND(SUM(allocated_net_revenue), 2)   AS revenue,
  ROUND(100 * SUM(allocated_net_revenue) / SUM(SUM(allocated_net_revenue)) OVER (), 2) AS pct_of_total
FROM `ga4-on3-media.wunderkind.v_daily_site_revenue`
WHERE date BETWEEN month_start AND LAST_DAY(month_start)
GROUP BY site_group, site_name
ORDER BY revenue DESC;
