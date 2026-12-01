"""Persistent season alerts must not invent a local media inventory."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from hongguo_daily import DailyStore
from hongguo_download_library import set_movie_channel
from hongguo_windows import _toast_preview


class DailyTrackingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name) / "data"
        self.films = Path(self.temp.name) / "films"
        self.films.mkdir()
        self.store = DailyStore(self.data, lambda: self.films)
        self.now = datetime.now(timezone.utc)
        self.title = "飞升之后的仙人生活"
        self.anchor = "123456780001"
        self.new = "123456780002"

    def watch(self, season=1, channel="Kênh khác"):
        set_movie_channel(self.data, channel, series_id=self.anchor,
                          title=self.title + f"第{season}季")

    def save(self, sid=None, season=2, **extra):
        self.store.save_app([{"series_id": sid or self.new, "title": self.title + f"第{season}季",
            "content_type": "comic-drama", "type_sure": True, "episode_count": 120,
            "visible_at": self.now.isoformat(), "tags": ["玄幻"], "width": 16, "height": 9,
            "collects": 300, **extra}])

    def test_assigned_channel_tracks_next_season_without_creating_local_inventory(self):
        self.watch()
        self.save()
        row = self.store.new_seasons()[0]
        self.assertTrue(row["new_season"])
        self.assertEqual(row["tracked_season"], 1)
        self.assertEqual(row["tracking_channels"], ["Kênh khác"])
        self.assertFalse(row["on_local"])
        self.assertIsNone(row["local_folder_path"])
        self.assertIsNone(row["local_episode_count"])
        self.assertEqual(row["additional_episodes"], 0)
        self.assertEqual(self.store.local_series(), {})
        self.assertEqual(list(self.films.iterdir()), [])
        restarted = DailyStore(self.data, lambda: self.films)
        self.assertEqual(len(restarted.new_seasons()), 1)

    def test_highest_saved_or_local_season_is_used_both_directions(self):
        for local, tracked in ((1, 3), (3, 1)):
            with self.subTest(local=local, tracked=tracked):
                with patch.object(self.store, "local_series", return_value={
                        self.title: {"season": local, "folder": "fixture", "seasons": {}}}):
                    self.watch(tracked)
                    self.save(season=2)
                    self.save("123456780004", season=4)
                    self.assertEqual([r["season"] for r in self.store.new_seasons()], [4])

    def test_clear_channel_removes_channel_only_tracking_and_seen_persists(self):
        self.watch()
        self.save()
        self.store.mark_seen([self.new])
        self.assertEqual(self.store.new_seasons(), [])
        self.store.unmark_seen([self.new])
        self.assertEqual(len(self.store.new_seasons()), 1)
        self.watch(channel="")
        self.assertEqual(self.store.new_seasons(), [])

    def test_unknown_same_season_collision_stays_ambiguous_even_when_filtered(self):
        self.watch()
        self.save()
        self.save("123456780003", tags=["爱情"])
        self.assertEqual(self.store.new_seasons(genre="玄幻"), [])

    def test_local_only_collision_never_becomes_an_arbitrary_toast(self):
        (self.films / (self.title + "第1季")).mkdir()
        self.save()
        self.save("123456780003", tags=["爱情"])
        self.assertEqual(self.store.new_seasons(genre="玄幻"), [])
        sender = Mock()
        self.assertEqual(self.store.notify_season_updates(sender, genre="玄幻"), 0)
        sender.assert_not_called()

    def test_ambiguous_saved_identities_do_not_fall_back_to_local_title(self):
        (self.films / (self.title + "第1季")).mkdir()
        self.watch()
        set_movie_channel(self.data, "Kênh hai", series_id="123456780009", title=self.title + "第1季")
        self.save()
        self.assertEqual(self.store.new_seasons(), [])

    def test_conflicting_sid_at_known_season_does_not_use_older_local_baseline(self):
        (self.films / (self.title + "第1季")).mkdir()
        self.watch(2)
        self.save()
        self.assertEqual(self.store.new_seasons(), [])

    def test_notifier_is_persistent_deduplicated_and_does_not_mark_seen(self):
        self.watch()
        self.save()
        sender = Mock()
        self.assertEqual(self.store.notify_season_updates(sender), 1)
        self.assertEqual(self.store.notify_season_updates(sender), 0)
        self.assertEqual(DailyStore(self.data).notify_season_updates(sender), 0)
        sender.assert_called_once()
        self.assertFalse(self.store.new_seasons()[0]["seen"])
        event = sender.call_args.args[0][0]
        self.assertIn("Kênh khác", _toast_preview(event))
        self.assertEqual(event["kind"], "new_season")

    def test_failed_notification_is_retryable_on_a_later_scan(self):
        self.watch()
        self.save()
        with self.assertRaises(RuntimeError):
            self.store.notify_season_updates(Mock(side_effect=RuntimeError("unavailable")))
        self.assertEqual(self.store.notify_season_updates(Mock(return_value=False)), 0)
        self.assertEqual(self.store.notify_season_updates(Mock(), since=self.now + timedelta(days=1)), 1)

    def test_notifications_obey_date_type_query_genre_and_numeric_filters(self):
        self.watch()
        self.save()
        sender = Mock()
        today = self.now.astimezone().date()
        for scope in ({"day_from": today + timedelta(days=1)}, {"day_to": today - timedelta(days=1)},
                      {"content_types": ["ai-drama"]}, {"query": "nonmatching"}, {"genre": "爱情"},
                      {"excluded_genres": ["玄幻"]}):
            self.assertEqual(self.store.notify_season_updates(sender, **scope), 0)
        sender.assert_not_called()
        self.save(episode_count=80, collects=100)
        self.assertEqual(self.store.notify_season_updates(sender, over_80_episodes=True), 0)
        self.assertEqual(self.store.notify_season_updates(sender, over_100_collects=True), 0)
        self.store.exclude([self.new])
        self.assertEqual(self.store.notify_season_updates(sender), 0)

    def test_library_read_failure_keeps_last_valid_tracking(self):
        self.watch()
        self.save()
        self.assertEqual(len(self.store.new_seasons()), 1)
        with patch("hongguo_download_library.get_season_tracking", side_effect=RuntimeError("locked")):
            self.assertEqual(len(self.store.new_seasons()), 1)
        self.assertTrue(self.store.tracking_warning)


if __name__ == "__main__":
    unittest.main()
