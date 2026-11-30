# on3-data-pipelines

Data pipelines that load third-party sources into BigQuery (`ga4-on3-media`). One folder per pipeline.

| Pipeline | Source | Destination | Runs |
|---|---|---|---|
| [`bigpond/`](bigpond/README.md) | Big Pond Podcasts API | `ga4-on3-media.bigpond` | Daily 07:00 CT (+09:00 retry), weekly Sun 08:00 CT |
