-- Big Pond Podcasts dataset. Safe to re-run.
CREATE SCHEMA IF NOT EXISTS `ga4-on3-media.bigpond`
OPTIONS (
  location = 'US',
  description = 'Big Pond Podcasts revenue, downloads and episode snapshots. Loaded by the bigpond Cloud Function (see bigpond/README.md in the data-pipelines repo).'
);
