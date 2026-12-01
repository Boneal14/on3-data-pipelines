# on3-data-pipelines

Data pipelines that load third-party sources into BigQuery (`ga4-on3-media`). One folder per pipeline.

| Pipeline | Source | Destination | Runs |
|---|---|---|---|
| [`bigpond/`](bigpond/README.md) | Big Pond Podcasts API | `ga4-on3-media.bigpond` | Daily 07:00 CT (+09:00 retry), weekly Sun 08:00 CT |
| [`wunderkind_pagetype/`](wunderkind_pagetype/README.md) | Wunderkind "pagetype report" email (CSV attachment) via Apps Script | `ga4-on3-media.wunderkind.daily_pagetype_revenue`, view `v_daily_site_revenue` | Daily ~10:30 and ~14:00 CT |
