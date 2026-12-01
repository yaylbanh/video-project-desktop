"""Source interaction counts survive daily-store saves without altering scores."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest

from hongguo_daily import DailyStore


SID = "7704892301352373310"
OTHER = "7705369438823926846"
METRICS = ("score", "collects", "plays", "likes", "heat", "rating_count")


class DailyMetricsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.data = Path(self.temp.name)
        self.store = DailyStore(self.data)
        self.now = datetime.now(timezone.utc).replace(microsecond=0)
        self.premiere = self.now - timedelta(minutes=25)

    def tearDown(self):
        self.temp.cleanup()

    def movie(self, sid=SID, **values):
        return {"series_id": sid, "title": "故事第一季", "content_type": "comic-drama",
                "visible_at": self.premiere.isoformat(), "episode_count": 100,
                "tags": ["玄幻"], "width": 16, "height": 9, **values}

    def rows(self, store=None):
        return {row["series_id"]: row for row in (store or self.store).list_titles()}

    def assert_metrics(self, row, values):
        self.assertEqual({name: row[name] for name in METRICS}, values)

    def test_initial_source_save_and_reopen_keep_each_metric_separate(self):
        expected = dict(score=8.8, collects=250, plays=1001, likes=22, heat=3456, rating_count=7)
        self.store.save_app([self.movie(**expected)])
        self.assert_metrics(self.rows()[SID], expected)
        reopened = DailyStore(self.data)
        self.assert_metrics(self.rows(reopened)[SID], expected)

    def test_full_source_refresh_updates_metrics_and_absence_preserves_them(self):
        before = dict(score=8.8, collects=250, plays=1001, likes=22, heat=3456, rating_count=7)
        after = dict(score=9.1, collects=300, plays=1101, likes=32, heat=4567, rating_count=9)
        self.store.save_app([self.movie(**before)])
        self.store.save_app([self.movie(**after)])
        self.assert_metrics(self.rows()[SID], after)
        self.store.save_app([self.movie(likes=None, heat=None, rating_count=None, score=None)])
        self.assert_metrics(self.rows()[SID], after)
        self.store.save_source([self.movie()], source="hg")
        self.assert_metrics(self.rows()[SID], after)

    def test_source_save_preserves_zero_and_missing_is_not_zero(self):
        initial = dict.fromkeys(METRICS, 12)
        initial["score"] = 8.8
        self.store.save_app([self.movie(**initial), self.movie(OTHER)])
        self.store.save_app([self.movie(**dict.fromkeys(METRICS, 0))])
        self.assert_metrics(self.rows()[SID], dict.fromkeys(METRICS, 0))
        self.assert_metrics(self.rows()[OTHER], dict.fromkeys(METRICS, None))

    def test_partial_updates_keep_existing_metrics_and_apply_explicit_zero(self):
        expected = dict(score=8.8, collects=250, plays=1001, likes=22, heat=3456, rating_count=7)
        self.store.save_app([self.movie(**expected)])
        self.assertEqual(self.store.save_app_updates([{"series_id": SID, "likes": 40,
                                                     "heat": None, "rating_count": 8}]), 1)
        expected.update(likes=40, rating_count=8)
        self.assert_metrics(self.rows()[SID], expected)
        self.store.save_app_updates([{"series_id": SID, "likes": 0, "heat": 0, "rating_count": 0}])
        expected.update(likes=0, heat=0, rating_count=0)
        self.assert_metrics(self.rows()[SID], expected)
        self.store.save_app_updates([{"series_id": SID, "likes": None, "score": 9.2}])
        expected.update(score=9.2)
        self.assert_metrics(self.rows()[SID], expected)

    def test_partial_update_is_scoped_to_known_id(self):
        self.store.save_app([self.movie(likes=4), self.movie(OTHER, likes=7)])
        count = self.store.save_app_updates([{"series_id": "9999999999999999999", "likes": 99},
                                            {"series_id": SID, "likes": 8},
                                            {"series_id": None, "likes": 500}])
        self.assertEqual(count, 1)
        rows = self.rows()
        self.assertEqual(set(rows), {SID, OTHER})
        self.assertEqual((rows[SID]["likes"], rows[OTHER]["likes"]), (8, 7))

    def test_all_daily_views_keep_social_metrics_without_changing_minute_score(self):
        expected = dict(score=8.8, collects=250, plays=1001, likes=22, heat=3456, rating_count=7)
        self.store.save_app([self.movie(**expected)])
        self.store.record_metric_observations([{"series_id": SID, "collects": 250}], observed_at=self.now)
        board = "comic_series_new_rank"
        self.store.save_ranks({board: [{"series_id": SID}]})
        day = self.premiere.astimezone().date()
        scored = self.store.recommendation_rows(day, day, limit=None)
        self.assertEqual(len(scored), 1)
        self.assert_metrics(scored[0], expected)
        self.assertEqual(scored[0]["recommendation_score"], 10)
        self.assert_metrics(self.store.rank_rows(board)[0], expected)
        self.store.save_app_updates([{"series_id": SID, "likes": 9000, "heat": 9000000,
                                      "rating_count": 300, "score": 9.9}])
        expected.update(likes=9000, heat=9000000, rating_count=300, score=9.9)
        self.assert_metrics(self.rows()[SID], expected)
        self.assert_metrics(self.store.rank_rows(board)[0], expected)
        refreshed = self.store.recommendation_rows(day, day, limit=None)[0]
        self.assert_metrics(refreshed, expected)
        self.assertEqual(refreshed["recommendation_score"], 10)


if __name__ == "__main__":
    unittest.main()
