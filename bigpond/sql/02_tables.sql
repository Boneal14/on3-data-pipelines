-- Big Pond Podcasts tables. Safe to re-run (IF NOT EXISTS); never drops data.
-- Uniqueness of the primary keys is guaranteed by the loader's MERGE statements
-- (BigQuery does not enforce them).

CREATE TABLE IF NOT EXISTS `ga4-on3-media.bigpond.podcasts` (
  podcast_id STRING NOT NULL OPTIONS (description = 'Big Pond podcast id (UUID). Not a Simplecast id.'),
  title      STRING,
  loaded_at  TIMESTAMP NOT NULL,
  PRIMARY KEY (podcast_id) NOT ENFORCED
)
CLUSTER BY podcast_id
OPTIONS (description = 'Shows visible to our Big Pond API key. Fully replaced on every daily run.');

CREATE TABLE IF NOT EXISTS `ga4-on3-media.bigpond.daily_revenue` (
  date                  DATE NOT NULL,
  podcast_id            STRING NOT NULL,
  title                 STRING,
  downloads             INT64,
  sold_impressions      INT64,
  available_impressions INT64,
  fill_rate             FLOAT64 OPTIONS (description = 'Percent (sold / available * 100), as returned by Big Pond. Can exceed 100; 0 when there is no inventory.'),
  gross_revenue         NUMERIC OPTIONS (description = 'USD, rev-share splits already applied by Big Pond. net_revenue is ~80% of this in observed data.'),
  net_revenue           NUMERIC OPTIONS (description = 'USD, rev-share splits already applied by Big Pond.'),
  loaded_at             TIMESTAMP NOT NULL,
  PRIMARY KEY (date, podcast_id) NOT ENFORCED
)
PARTITION BY date
CLUSTER BY podcast_id
OPTIONS (description = 'GET /public/revenue/daily, one row per show per day. Last 7 days re-merged daily.');

CREATE TABLE IF NOT EXISTS `ga4-on3-media.bigpond.daily_revenue_positions` (
  date          DATE NOT NULL,
  podcast_id    STRING NOT NULL,
  zone          STRING NOT NULL OPTIONS (description = 'As returned by Big Pond: PRE_ROLL / MID_ROLL / POST_ROLL'),
  gross_revenue NUMERIC OPTIONS (description = 'Gross revenue for the zone. Sum across zones matches daily_revenue.gross_revenue to within a cent of rounding.'),
  impressions   INT64,
  inventory     INT64,
  loaded_at     TIMESTAMP NOT NULL,
  PRIMARY KEY (date, podcast_id, zone) NOT ENFORCED
)
PARTITION BY date
CLUSTER BY podcast_id
OPTIONS (description = 'revenue/daily positions[], summed per zone. Replaced per (date, podcast_id) on each load.');

CREATE TABLE IF NOT EXISTS `ga4-on3-media.bigpond.daily_downloads` (
  date              DATE NOT NULL,
  podcast_id        STRING NOT NULL,
  downloads_total   INT64,
  downloads_percent FLOAT64 OPTIONS (description = 'As returned by Big Pond, meaning not documented. Not a share of our shows\' total (sums to ~0.09 across our shows per day).'),
  loaded_at         TIMESTAMP NOT NULL,
  PRIMARY KEY (date, podcast_id) NOT ENFORCED
)
PARTITION BY date
CLUSTER BY podcast_id
OPTIONS (description = 'GET /public/podcasts/downloads, one row per show per day. Last 7 days re-merged daily.');

CREATE TABLE IF NOT EXISTS `ga4-on3-media.bigpond.episode_snapshots` (
  snapshot_date   DATE NOT NULL OPTIONS (description = 'Date the weekly job ran (America/Chicago).'),
  episode_id      STRING NOT NULL,
  podcast_id      STRING NOT NULL,
  title           STRING,
  published_at    TIMESTAMP,
  duration        INT64 OPTIONS (description = 'Seconds.'),
  episode_number  INT64,
  downloads_total INT64 OPTIONS (description = 'Cumulative downloads to date as of last_synced_at.'),
  last_synced_at  TIMESTAMP OPTIONS (description = 'When Big Pond last refreshed this episode (weekly, Saturdays).'),
  loaded_at       TIMESTAMP NOT NULL,
  PRIMARY KEY (snapshot_date, episode_id) NOT ENFORCED
)
PARTITION BY snapshot_date
CLUSTER BY podcast_id
OPTIONS (description = 'Weekly snapshot of GET /public/episodes. Insert-only; past snapshots are never modified.');
