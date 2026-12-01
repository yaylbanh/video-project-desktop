"""Exact 48-hour discovery boundaries, with existing ranking/date semantics."""
from datetime import datetime, timedelta, timezone
import unittest

from test_hongguo_app_discovery import SID, SID2, SID3, RANK, page, row
import test_hongguo_app_discovery as fixtures
import hongguo_app_discovery as app


class TrackingScopeTests(unittest.TestCase):
    scan = fixtures.DiscoveryTests.scan

    def test_48_hours_crosses_midnight_without_refetching_older_known_titles(self):
        end = datetime(2026, 11, 13, 1, 0, tzinfo=timezone(timedelta(hours=7)))
        start = end - timedelta(hours=48)
        dates = {SID: start.isoformat(), SID2: (start-timedelta(seconds=1)).isoformat(),
                 SID3: (end-timedelta(hours=2)).isoformat()}
        calls = []
        def detail(sid, *_):
            calls.append(sid)
            return {"series_id": sid, "visible_at": dates[sid], "collects": 200}
        result, _ = self.scan({("feed", "comic-drama", 1): page([row(SID3), row(SID), row(SID2)])},
            details=detail, known_ids=set(dates), cached_dates=dates, refresh_ids=list(dates),
            today=end.astimezone().date(), day_from=start.astimezone().date(), day_to=end.astimezone().date(),
            visible_after=start, visible_before=end)
        self.assertEqual(set(calls), {SID, SID3})
        self.assertEqual({item["series_id"] for item in result["items"]}, {SID, SID3})
        self.assertEqual({item["series_id"] for item in result["updates"]}, {SID, SID3})

    def test_rank_scope_remains_independent_of_launch_tracking_window(self):
        end = datetime(2026, 11, 13, 1, 0, tzinfo=timezone.utc)
        start = end-timedelta(hours=48)
        result, _ = self.scan({("rank", RANK, 1): page([row(SID)], rank=True)},
            ranks=[RANK], cached_dates={SID: (start-timedelta(days=1)).isoformat()},
            today=end.astimezone().date(), day_from=start.astimezone().date(), day_to=end.astimezone().date(),
            visible_after=start, visible_before=end)
        self.assertEqual(result["ranks"][RANK], [{"series_id": SID}])
        self.assertIn(SID, {item["series_id"] for item in result["items"]})

    def test_aware_exact_bounds_reject_naive_or_reversed_intervals(self):
        end = datetime(2026, 11, 13, 1, 0, tzinfo=timezone.utc)
        for options in ({"visible_after": end.replace(tzinfo=None)},
                        {"visible_before": "2026-11-13"},
                        {"visible_after": end, "visible_before": end-timedelta(seconds=1)}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                app.read_app(set(), **options)


if __name__ == "__main__":
    unittest.main()
