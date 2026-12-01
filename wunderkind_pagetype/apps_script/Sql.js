/**
 * The one multi-statement BigQuery job that moves _stage_pagetype into daily_pagetype_revenue.
 * Query parameter: @source_file (STRING), the attachment name.
 *
 * Replace-by-date-range: each file is a rolling ~30 days with restated numbers, so we DELETE the file's
 * date range and INSERT the file. Never append (appending multiplies revenue).
 * Guards (RAISE, nothing changed): < MIN_DISTINCT_DATES dates, gaps in the date range,
 * NULL keys, or duplicate (date, pagetype) rows in the file.
 * The final SELECT is the job's result: one summary row of what is now in the table for the window.
 */
var MIN_DISTINCT_DATES = 20;

var LOAD_FROM_STAGE_SQL = [
  "DECLARE min_date DATE;",
  "DECLARE max_date DATE;",
  "DECLARE n_dates INT64;",
  "DECLARE n_rows INT64;",
  "DECLARE n_bad INT64;",
  "DECLARE n_dupes INT64;",
  "",
  "SET (min_date, max_date, n_dates, n_rows, n_bad) = (",
  "  SELECT AS STRUCT MIN(date), MAX(date), COUNT(DISTINCT date), COUNT(*),",
  "         COUNTIF(date IS NULL OR pagetype IS NULL OR TRIM(pagetype) = '')",
  "  FROM `ga4-on3-media.wunderkind._stage_pagetype`);",
  "",
  "SET n_dupes = (",
  "  SELECT COUNT(*) FROM (",
  "    SELECT date, LOWER(TRIM(pagetype)) FROM `ga4-on3-media.wunderkind._stage_pagetype`",
  "    GROUP BY 1, 2 HAVING COUNT(*) > 1));",
  "",
  "IF n_dates IS NULL OR n_dates < " + MIN_DISTINCT_DATES + " THEN",
  "  RAISE USING MESSAGE = FORMAT('Refusing to load %s: only %d distinct dates (%t to %t), need >= " + MIN_DISTINCT_DATES + ". Nothing changed.',",
  "    @source_file, IFNULL(n_dates, 0), min_date, max_date);",
  "END IF;",
  "IF DATE_DIFF(max_date, min_date, DAY) + 1 != n_dates THEN",
  "  RAISE USING MESSAGE = FORMAT('Refusing to load %s: %d distinct dates but range %t to %t has gaps. Nothing changed.',",
  "    @source_file, n_dates, min_date, max_date);",
  "END IF;",
  "IF n_bad > 0 THEN",
  "  RAISE USING MESSAGE = FORMAT('Refusing to load %s: %d rows with empty date or pagetype. Nothing changed.', @source_file, n_bad);",
  "END IF;",
  "IF n_dupes > 0 THEN",
  "  RAISE USING MESSAGE = FORMAT('Refusing to load %s: %d duplicate (date, pagetype) pairs after lowercasing. Nothing changed.', @source_file, n_dupes);",
  "END IF;",
  "",
  "BEGIN TRANSACTION;",
  "DELETE FROM `ga4-on3-media.wunderkind.daily_pagetype_revenue`",
  "WHERE date BETWEEN min_date AND max_date;",
  "INSERT INTO `ga4-on3-media.wunderkind.daily_pagetype_revenue`",
  "  (date, pagetype, impressions, approx_revenue, source_file, loaded_at)",
  "SELECT date, LOWER(TRIM(pagetype)), impressions, approx_revenue, @source_file, CURRENT_TIMESTAMP()",
  "FROM `ga4-on3-media.wunderkind._stage_pagetype`;",
  "COMMIT TRANSACTION;",
  "",
  "SELECT min_date, max_date, n_dates, n_rows AS staged_rows,",
  "  COUNT(*) AS loaded_rows, SUM(impressions) AS impressions, ROUND(SUM(approx_revenue), 2) AS approx_revenue",
  "FROM `ga4-on3-media.wunderkind.daily_pagetype_revenue`",
  "WHERE date BETWEEN min_date AND max_date;"
].join("\n");
