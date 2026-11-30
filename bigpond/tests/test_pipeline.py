"""Offline tests: fake Big Pond API + fake BigQuery loader. No network, no GCP.

Run from bigpond/:  python -m unittest discover -s tests -v
"""

import json
import sys
import unittest
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import loader as L  # noqa: E402
import main  # noqa: E402

TODAY = date(2026, 11, 30)
YESTERDAY = TODAY - timedelta(days=1)


def rev_row(d, pid="p1", gross="10.00", positions=None):
    return {"date": d, "podcast_id": pid, "title": "Show", "downloads": 5, "sold_impressions": 80,
            "available_impressions": 100, "fill_rate": Decimal("80.0"), "gross_revenue": Decimal(gross),
            "net_revenue": Decimal("8.00"),
            "positions": positions if positions is not None else [
                {"zone": "PRE_ROLL", "gross_revenue": Decimal("4.00"), "impressions": 30, "inventory": 40},
                {"zone": "MID_ROLL", "gross_revenue": Decimal("6.00"), "impressions": 50, "inventory": 60}]}


class FakeAPI:
    def __init__(self, podcasts=1, revenue_days=None, downloads_days=None, episodes=2, data_from=None):
        self.request_count = 0
        self._podcasts = [{"podcast_id": f"p{i}", "title": f"Show {i}"} for i in range(1, podcasts + 1)]
        self.revenue_days = revenue_days  # None = every requested day
        self.downloads_days = downloads_days
        self._episodes = episodes
        self.data_from = data_from
        self.calls = []

    def _days(self, start, end, allowed):
        d, out = date.fromisoformat(start), []
        while d <= date.fromisoformat(end):
            if (allowed is None or d.isoformat() in allowed) and (self.data_from is None or d >= self.data_from):
                out.append(d.isoformat())
            d += timedelta(days=1)
        return out

    def podcasts(self):
        self.request_count += 1
        return self._podcasts

    def revenue_daily(self, start, end):
        self.request_count += 1
        self.calls.append(("revenue", start, end))
        return [rev_row(d) for d in self._days(start, end, self.revenue_days)]

    def downloads_daily(self, start, end):
        self.request_count += 1
        self.calls.append(("downloads", start, end))
        return [{"date": d, "podcast_id": "p1", "downloads_total": 5, "downloads_percent": Decimal("0.0008")}
                for d in self._days(start, end, self.downloads_days)]

    def episodes(self):
        self.request_count += 1
        return [{"episode_id": f"e{i}", "podcast_id": "p1", "title": "Ep", "published_at": "2026-11-28T05:48:49.000Z",
                 "duration": 100, "episode_number": i, "downloads_total": 10 * i,
                 "last_synced_at": "2026-11-28T10:57:07.437Z"} for i in range(self._episodes)]

    def count(self, path, start, end):
        self.request_count += 1
        fetch = self.revenue_daily if "revenue" in path else self.downloads_daily
        self.request_count -= 1
        return len(fetch(start, end))


class FakeLoader:
    def __init__(self, existing_yesterday=0):
        self.calls = []
        self.existing_yesterday = existing_yesterday

    def replace_podcasts(self, rows):
        self.calls.append(("podcasts", len(rows)))

    def merge_window(self, start, end, rev, pos, dl):
        self.calls.append(("window", start, end, len(rev), len(pos), len(dl)))

    def insert_snapshot(self, snap, rows):
        self.calls.append(("snapshot", snap, len(rows)))
        return len(rows)

    def revenue_rows_for(self, day):
        self.calls.append(("check", day))
        return self.existing_yesterday


class Ctx:
    def __init__(self, api, ldr):
        self._api, self._ldr = api, ldr

    def api(self):
        return self._api

    def loader(self):
        return self._ldr


def call(body, api, ldr):
    with mock.patch.object(main, "today_ct", return_value=TODAY):
        payload, status, _ = main.handle(body, Ctx(api, ldr))
    return status, json.loads(payload)


class TransformTests(unittest.TestCase):
    def test_positions_summed_per_zone_and_decimal_preserved(self):
        r = rev_row("2026-11-29", positions=[
            {"zone": "MID_ROLL", "gross_revenue": Decimal("1.10"), "impressions": 1, "inventory": 2},
            {"zone": "MID_ROLL", "gross_revenue": Decimal("2.20"), "impressions": 3, "inventory": 4}])
        rev, pos, dropped = L.revenue_to_rows([r], date(2026, 11, 23), date(2026, 11, 29))
        self.assertEqual(dropped, 0)
        self.assertEqual(rev[0]["gross_revenue"], "10.00")
        self.assertEqual(len(pos), 1)
        self.assertEqual(pos[0]["gross_revenue"], "3.30")
        self.assertEqual((pos[0]["impressions"], pos[0]["inventory"]), (4, 6))

    def test_out_of_window_rows_dropped(self):
        rows = [rev_row("2026-11-22"), rev_row("2026-11-23")]
        rev, pos, dropped = L.revenue_to_rows(rows, date(2026, 11, 23), date(2026, 11, 29))
        self.assertEqual((len(rev), dropped), (1, 1))

    def test_episode_timestamps(self):
        rows = L.episodes_to_rows(FakeAPI().episodes(), TODAY)
        self.assertEqual(rows[0]["published_at"], "2026-11-28 05:48:49.000000+00:00")
        self.assertEqual(rows[0]["snapshot_date"], "2026-11-30")

    def test_sql_window_filters_and_transaction(self):
        t = {k: f"p.d.{k}" for k in ("revenue", "positions", "downloads")}
        s = {k: f"p.d.stg_{k}" for k in ("revenue", "positions", "downloads")}
        sql = L.as_transaction(L.window_statements(t, s, date(2026, 11, 23), date(2026, 11, 29)))
        self.assertIn("BEGIN TRANSACTION", sql)
        self.assertEqual(sql.count("BETWEEN DATE '2026-11-23' AND DATE '2026-11-29'"), 4)
        self.assertNotIn("loaded_at = loaded_at", sql)


class ModeTests(unittest.TestCase):
    def test_daily_happy_path(self):
        api, ldr = FakeAPI(), FakeLoader()
        status, body = call({"mode": "daily"}, api, ldr)
        self.assertEqual(status, 200, body)
        self.assertEqual(api.calls[0], ("revenue", "2026-11-23", "2026-11-29"))
        self.assertIn(("window", date(2026, 11, 23), YESTERDAY, 7, 14, 7), ldr.calls)
        self.assertTrue(body["yesterday_revenue_loaded"])

    def test_daily_yesterday_missing_is_warning_not_failure(self):
        days = {(YESTERDAY - timedelta(days=i)).isoformat() for i in range(1, 7)}
        status, body = call({"mode": "daily"}, FakeAPI(revenue_days=days), FakeLoader())
        self.assertEqual(status, 200, body)
        self.assertFalse(body["yesterday_revenue_loaded"])

    def test_daily_zero_downloads_fails_after_loading_rest(self):
        ldr = FakeLoader()
        status, body = call({"mode": "daily"}, FakeAPI(downloads_days=set()), ldr)
        self.assertEqual(status, 500)
        self.assertIn("podcasts/downloads returned 0 rows", body["error"])
        self.assertTrue(any(c[0] == "window" and c[3] == 7 for c in ldr.calls))

    def test_daily_zero_podcasts_does_not_replace_table(self):
        ldr = FakeLoader()
        status, body = call({"mode": "daily"}, FakeAPI(podcasts=0), ldr)
        self.assertEqual(status, 500)
        self.assertFalse(any(c[0] == "podcasts" for c in ldr.calls))

    def test_retry_skips_when_already_loaded(self):
        api, ldr = FakeAPI(), FakeLoader(existing_yesterday=42)
        status, body = call({"mode": "daily_retry"}, api, ldr)
        self.assertEqual(status, 200)
        self.assertTrue(body["skipped"])
        self.assertEqual(api.request_count, 0)
        self.assertEqual(ldr.calls, [("check", YESTERDAY)])

    def test_retry_fails_when_still_missing(self):
        days = {(YESTERDAY - timedelta(days=i)).isoformat() for i in range(1, 7)}
        status, body = call({"mode": "daily_retry"}, FakeAPI(revenue_days=days), FakeLoader())
        self.assertEqual(status, 500)
        self.assertIn("still missing", body["error"])

    def test_retry_succeeds_when_data_arrives(self):
        status, body = call({"mode": "daily_retry"}, FakeAPI(), FakeLoader())
        self.assertEqual(status, 200)
        self.assertFalse(body["skipped"])

    def test_weekly(self):
        ldr = FakeLoader()
        status, body = call({"mode": "weekly"}, FakeAPI(episodes=3), ldr)
        self.assertEqual(status, 200)
        self.assertIn(("snapshot", TODAY, 3), ldr.calls)

    def test_weekly_zero_episodes_fails(self):
        status, _ = call({"mode": "weekly"}, FakeAPI(episodes=0), FakeLoader())
        self.assertEqual(status, 500)

    def test_backfill_chunks_30_days(self):
        api, ldr = FakeAPI(), FakeLoader()
        status, body = call({"mode": "backfill", "start": "2026-09-01", "end": "2026-11-15"}, api, ldr)
        self.assertEqual(status, 200, body)
        self.assertTrue(body["done"])
        windows = [(c[1], c[2]) for c in ldr.calls if c[0] == "window"]
        self.assertEqual(windows, [(date(2026, 9, 1), date(2026, 9, 30)), (date(2026, 10, 1), date(2026, 10, 30)),
                                   (date(2026, 10, 31), date(2026, 11, 15))])

    def test_backfill_end_capped_at_yesterday(self):
        status, body = call({"mode": "backfill", "start": "2026-11-20", "end": "2026-12-31"}, FakeAPI(), FakeLoader())
        self.assertEqual(body["end"], YESTERDAY.isoformat())

    def test_backfill_stops_at_time_budget(self):
        api, ldr = FakeAPI(), FakeLoader()
        # monotonic() calls: run start=0, before chunk 1=0, before chunk 2=100, before chunk 3=3000 (> budget)
        clock = iter([0, 0, 100, 3000, 3000, 3000])
        with mock.patch.object(main.time, "monotonic", side_effect=lambda: next(clock)):
            status, body = call({"mode": "backfill", "start": "2026-01-01", "end": "2026-11-15"}, api, ldr)
        self.assertEqual(status, 200, body)
        self.assertFalse(body["done"])
        self.assertEqual(len(body["chunks"]), 2)
        self.assertEqual(body["next_start"], "2026-03-02")

    def test_backfill_requires_start(self):
        status, _ = call({"mode": "backfill"}, FakeAPI(), FakeLoader())
        self.assertEqual(status, 400)

    def test_find_earliest(self):
        api = FakeAPI(data_from=date(2025, 3, 14))
        status, body = call({"mode": "find_earliest", "since": "2025-01-01"}, api, FakeLoader())
        self.assertEqual(status, 200, body)
        self.assertEqual(body["revenue_earliest"], "2025-03-14")
        self.assertEqual(body["suggested_backfill_start"], "2025-03-14")

    def test_bad_mode(self):
        status, _ = call({"mode": "nope"}, FakeAPI(), FakeLoader())
        self.assertEqual(status, 400)


if __name__ == "__main__":
    unittest.main()
