-- Weekly downloads per episode = this snapshot's cumulative total minus the
-- previous snapshot's total for the same episode. Negative values (Big Pond
-- revising a total downward) are intentionally left visible; see is_negative.
CREATE OR REPLACE VIEW `ga4-on3-media.bigpond.v_episode_weekly_downloads`
OPTIONS (description = 'Week-over-week downloads per episode from episode_snapshots. Negative weeks are real revisions, not hidden.')
AS
WITH snapshot_runs AS (
  -- Every date the weekly job produced a snapshot, with the run before it.
  SELECT
    snapshot_date,
    LAG(snapshot_date) OVER (ORDER BY snapshot_date) AS prev_run_date
  FROM (SELECT DISTINCT snapshot_date FROM `ga4-on3-media.bigpond.episode_snapshots`)
),
s AS (
  SELECT
    e.*,
    LAG(e.snapshot_date)   OVER w AS prev_snapshot_date,
    LAG(e.downloads_total) OVER w AS prev_downloads_total,
    LAG(e.last_synced_at)  OVER w AS prev_last_synced_at,
    r.prev_run_date
  FROM `ga4-on3-media.bigpond.episode_snapshots` AS e
  JOIN snapshot_runs AS r USING (snapshot_date)
  WINDOW w AS (PARTITION BY e.episode_id ORDER BY e.snapshot_date)
)
SELECT
  snapshot_date,
  prev_snapshot_date,
  DATE_DIFF(snapshot_date, prev_snapshot_date, DAY) AS days_since_prev_snapshot,
  episode_id,
  podcast_id,
  title,
  published_at,
  episode_number,
  duration,
  downloads_total,
  prev_downloads_total,
  CASE
    WHEN prev_downloads_total IS NOT NULL
      THEN downloads_total - prev_downloads_total
    -- First time we see the episode, and it was published after the previous
    -- weekly run: everything it has so far was earned this week.
    WHEN prev_run_date IS NOT NULL
         AND published_at >= TIMESTAMP(prev_run_date, 'America/Chicago')
      THEN downloads_total
    -- Very first snapshot ever, or an older episode we had never seen: unknown.
    ELSE NULL
  END AS weekly_downloads,
  prev_downloads_total IS NULL AS is_first_snapshot,
  COALESCE(downloads_total < prev_downloads_total, FALSE) AS is_negative,
  last_synced_at,
  prev_last_synced_at,
  -- Big Pond refreshes only part of its episodes each Saturday (~1/3 on 2026-11-28).
  -- FALSE = not refreshed since our previous snapshot, so weekly_downloads is 0 by
  -- construction (not "no downloads"); the next refresh carries the accumulated count.
  -- NULL on an episode's first snapshot.
  CASE WHEN prev_snapshot_date IS NULL THEN NULL
       ELSE COALESCE(last_synced_at > prev_last_synced_at, FALSE) END AS was_refreshed
FROM s;
