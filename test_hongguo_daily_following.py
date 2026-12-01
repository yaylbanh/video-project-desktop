"""Explicit family unfollow suppresses alerts, never inventory or daily rows."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from hongguo_daily import DailyStore
from hongguo_download_library import (DownloadLibrary, get_movie_channel, get_season_tracking,
                                      set_movie_channel, set_movie_season_following, follow_movie,
                                      set_movie_watch_serial)


class DailyFollowingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.data = self.root / "data"
        self.films = self.root / "films"
        self.films.mkdir()
        self.store = DailyStore(self.data, lambda: self.films)
        self.now = datetime.now(timezone.utc) - timedelta(minutes=5)
        self.title = "云端仙途"
        self.anchor = "123456780101"
        self.sequel = "123456780102"

    def save(self, sid=None, season=2, **extra):
        value = {"series_id": sid or self.sequel, "title": f"{self.title}第{season}季",
                 "content_type": "comic-drama", "type_sure": True, "episode_count": 5,
                 "visible_at": self.now.isoformat(), "tags": ["玄幻"], "width": 16, "height": 9,
                 "collects": 300, **extra}
        self.store.save_app([value])
        return value

    def channel(self, name="Thùy"):
        set_movie_channel(self.data, name, series_id=self.anchor, title=self.title + "第1季")

    def following(self, value, *, sid=None, season=1):
        return set_movie_season_following(self.data, series_id=sid or self.anchor,
                                         title=f"{self.title}第{season}季", following=value)

    def folder(self):
        folder = self.films / (self.title + "第1季")
        folder.mkdir()
        for number in (1, 2):
            (folder / f"{number:02d}.mp4").write_bytes(b"existing-video-fixture")
        return folder

    def rows(self, store=None):
        return {row["series_id"]: row for row in (store or self.store).list_titles(include_unknown=True)}

    def test_unfollow_overrides_local_episodes_and_season_without_touching_files_history_or_channel(self):
        folder = self.folder()
        library = DownloadLibrary(self.data)
        library.import_legacy([{"folder": str(folder), "title": self.title + "第1季", "number": 742,
                                "season": 1, "serial": "742.1", "series_id": self.anchor}])
        self.channel()
        self.save(self.anchor, season=1)
        self.save()
        before_rows = self.rows()
        self.assertEqual(before_rows[self.anchor]["update_kind"], "more_episodes")
        self.assertEqual(before_rows[self.sequel]["update_kind"], "new_season")
        self.assertTrue(all(row["season_following"] for row in before_rows.values()))
        tables = ("families", "series", "runs", "verified_episodes", "legacy_folders", "movie_channels", "library_meta")
        with closing(sqlite3.connect(library.path)) as db:
            before = {name: db.execute(f"SELECT * FROM {name} ORDER BY 1").fetchall() for name in tables}
        self.following(False, sid=self.sequel, season=2)
        rows = self.rows()
        for sid, row in rows.items():
            self.assertFalse(row["season_following"])
            self.assertFalse(row["new_season"])
            self.assertFalse(row["tracking_new_season"])
            self.assertEqual(row["update_kind"], "")
            for key in ("on_local", "local_folder", "local_folder_path", "local_season",
                        "local_episode_count", "additional_episodes", "tracked_season", "tracking_channels"):
                self.assertEqual(row[key], before_rows[sid][key], key)
        self.assertEqual(rows[self.anchor]["local_episode_count"], 2)
        self.assertEqual(rows[self.anchor]["additional_episodes"], 3)
        self.assertEqual(self.store.new_seasons(), [])
        self.assertEqual(self.store.list_titles(only_new_seasons=True, include_unknown=True), [])
        sender = Mock()
        self.assertEqual(self.store.notify_season_updates(sender), 0)
        sender.assert_not_called()
        self.assertEqual(get_movie_channel(self.data, series_id=self.anchor, title=self.title + "第1季"), "Thùy")
        self.assertEqual(sorted(path.name for path in folder.iterdir()), ["01.mp4", "02.mp4"])
        with closing(sqlite3.connect(library.path)) as db:
            self.assertEqual({name: db.execute(f"SELECT * FROM {name} ORDER BY 1").fetchall() for name in tables}, before)

    def test_local_only_unfollow_prevents_future_seasons_even_without_channel_or_download_history(self):
        self.folder()
        self.save()
        self.assertEqual(self.rows()[self.sequel]["update_kind"], "new_season")
        self.following(False, sid=self.sequel, season=2)
        self.save("123456780103", season=3)
        self.save(self.anchor, season=1)
        restarted = DailyStore(self.data, lambda: self.films)
        self.assertEqual(restarted.new_seasons(), [])
        rows = self.rows(restarted)
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(row["season_following"] is False for row in rows.values()))
        self.assertTrue(rows[self.anchor]["on_local"])
        self.assertEqual(rows[self.anchor]["additional_episodes"], 3)

    def test_new_channel_assignment_does_not_reenable_and_unrelated_family_stays_followed(self):
        self.channel()
        self.save()
        self.following(False)
        self.channel("Cáo")
        self.save("123456780103", season=3)
        other = "123456780202"
        set_movie_channel(self.data, "Phúc", series_id="123456780201", title="别的仙途第1季")
        self.save(other, title="别的仙途第2季")
        restarted = DailyStore(self.data, lambda: self.films)
        self.assertEqual([row["series_id"] for row in restarted.new_seasons()], [other])
        rows = self.rows(restarted)
        self.assertFalse(rows[self.sequel]["season_following"])
        self.assertEqual(rows[self.sequel]["tracking_channels"], ["Cáo"])
        self.assertTrue(rows[other]["season_following"])
        sender = Mock()
        self.assertEqual(restarted.notify_season_updates(sender), 1)
        self.assertEqual([row["series_id"] for row in sender.call_args.args[0]], [other])

    def test_reenable_restores_alerts_without_repeating_an_already_delivered_season(self):
        self.channel()
        self.save()
        sender = Mock()
        self.assertEqual(self.store.notify_season_updates(sender), 1)
        self.following(False)
        third = "123456780103"
        self.save(third, season=3)
        self.assertEqual(self.store.notify_season_updates(sender), 0)
        self.following(True, sid=self.sequel, season=2)
        restarted = DailyStore(self.data, lambda: self.films)
        self.assertEqual({row["series_id"] for row in restarted.new_seasons()}, {self.sequel, third})
        self.assertTrue(all(row["season_following"] for row in self.rows(restarted).values()))
        self.assertEqual(restarted.notify_season_updates(sender), 1)
        self.assertEqual([row["series_id"] for row in sender.call_args.args[0]], [third])
        self.assertEqual(restarted.notify_season_updates(sender), 0)

    def test_daily_recommendations_and_rank_keep_unfollowed_row_and_recompute_marker(self):
        self.channel()
        value = self.save()
        board = "comic_series_hot_play"
        self.store.save_ranks({board: [value]})
        today = self.now.astimezone().date()
        self.assertTrue(self.store.recommendation_rows(today, today)[0]["new_season"])
        self.following(False)
        for row in (self.store.recommendation_rows(today, today)[0], self.store.rank_rows(board)[0]):
            self.assertEqual(row["series_id"], self.sequel)
            self.assertFalse(row["season_following"])
            self.assertFalse(row["new_season"])
            self.assertEqual(row["update_kind"], "")
            self.assertEqual(row["tracking_channels"], ["Thùy"])

    def test_library_read_failure_keeps_last_valid_unfollow_state(self):
        self.channel()
        self.save()
        self.following(False)
        self.assertFalse(self.rows()[self.sequel]["season_following"])
        with patch("hongguo_download_library.get_season_tracking", side_effect=RuntimeError("fixture busy")), \
                self.assertLogs("hongguo_daily", level="WARNING"):
            sender = Mock()
            self.assertEqual(self.store.new_seasons(), [])
            self.assertEqual(self.store.notify_season_updates(sender), 0)
            sender.assert_not_called()

    def test_restart_defers_toasts_until_follow_preferences_are_read_successfully(self):
        self.folder()
        self.save()
        self.following(False, sid=self.sequel, season=2)
        other = "123456780202"
        (self.films / "别的仙途第1季").mkdir()
        self.save(other, title="别的仙途第2季")
        restarted = DailyStore(self.data, lambda: self.films)
        sender = Mock()
        with patch("hongguo_download_library.get_season_tracking", side_effect=RuntimeError("fixture busy")), \
                self.assertLogs("hongguo_daily", level="WARNING"):
            # Physical inventory can still render during a cold read failure;
            # neither it nor an empty preference cache grants notification.
            self.assertEqual(restarted.notify_season_updates(sender), 0)
            self.assertTrue(restarted.tracking_warning)
            with restarted._connection() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM season_notifications").fetchone()[0], 0)
            sender.assert_not_called()
        self.assertEqual(restarted.notify_season_updates(sender), 1)
        self.assertEqual(restarted.tracking_warning, "")
        self.assertEqual([row["series_id"] for row in sender.call_args.args[0]], [other])
        self.assertFalse(self.rows(restarted)[self.sequel]["season_following"])
        self.assertEqual(restarted.notify_season_updates(sender), 0)

    def test_cached_following_cannot_send_toast_while_fresh_preferences_are_unreadable(self):
        self.channel()
        self.save()
        self.assertTrue(self.rows()[self.sequel]["season_following"])
        self.following(False)
        sender = Mock()
        with patch("hongguo_download_library.get_season_tracking", side_effect=RuntimeError("fixture busy")), \
                self.assertLogs("hongguo_daily", level="WARNING"):
            self.assertEqual(self.store.notify_season_updates(sender), 0)
            sender.assert_not_called()
            with self.store._connection() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM season_notifications").fetchone()[0], 0)
        self.assertEqual(self.store.notify_season_updates(sender), 0)
        self.assertFalse(self.rows()[self.sequel]["season_following"])

    def test_another_threads_success_cannot_authorize_rows_built_after_failed_read(self):
        self.folder()
        self.save()
        self.following(False, sid=self.sequel, season=2)
        verified_tracking = get_season_tracking(self.data)
        restarted = DailyStore(self.data, lambda: self.films)
        new_seasons = restarted.new_seasons
        def interrupted_read(**scope):
            stale = new_seasons(**scope)
            self.assertTrue(stale[0]["new_season"])
            view = threading.Thread(target=restarted.season_tracking)
            view.start()
            view.join(2)
            self.assertFalse(view.is_alive())
            self.assertEqual(restarted.tracking_warning, "")
            return stale
        with patch("hongguo_download_library.get_season_tracking",
                   side_effect=[RuntimeError("fixture busy"), verified_tracking]), \
                patch.object(restarted, "new_seasons", side_effect=interrupted_read), \
                self.assertLogs("hongguo_daily", level="WARNING"):
            sender = Mock()
            self.assertEqual(restarted.notify_season_updates(sender), 0)
            sender.assert_not_called()
            with restarted._connection() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM season_notifications").fetchone()[0], 0)

    def test_manual_follow_without_download_or_channel_uses_selected_season_and_exact_serial(self):
        self.save(self.anchor, season=1)
        self.save()
        third = "123456780103"
        self.save(third, season=3)
        follow_movie(self.data, series_id=self.sequel, title=self.title + "第2季",
                     serial="908.2-3", season=2)
        rows = self.rows()
        self.assertEqual(rows[self.sequel]["tracking_serial"], "908.2-3")
        self.assertEqual(rows[third]["tracking_serial"], "Bộ 908")
        for row in rows.values():
            self.assertTrue(row["tracking_manual"])
            self.assertIn("manual", row["tracking_origins"])
            self.assertEqual(row["tracked_season"], 2)
            self.assertEqual(row["tracking_serial_input"], "908.2-3")
            self.assertEqual(row["tracking_serial_season"], 2)
            self.assertEqual(row["tracking_family_number"], 908)
            self.assertEqual(row["tracking_channels"], [])
            self.assertFalse(row["on_local"])
            self.assertIsNone(row["local_folder_path"])
            self.assertIsNone(row["local_episode_count"])
        self.assertEqual([row["series_id"] for row in self.store.new_seasons()], [third])
        sender = Mock()
        self.assertEqual(self.store.notify_season_updates(sender), 1)
        self.assertEqual([row["series_id"] for row in sender.call_args.args[0]], [third])
        restarted = DailyStore(self.data, lambda: self.films)
        self.assertEqual(self.rows(restarted)[self.sequel]["tracking_serial"], "908.2-3")
        self.assertEqual([row["series_id"] for row in restarted.new_seasons()], [third])
        self.assertEqual(restarted.notify_season_updates(sender), 0)
        self.assertEqual(list(self.films.iterdir()), [])
        self.assertFalse((self.data / "download-queue.json").exists())
        library = DownloadLibrary(self.data)
        with closing(sqlite3.connect(library.path)) as db:
            for table in ("families", "series", "runs", "legacy_folders", "verified_episodes", "movie_channels"):
                self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0, table)

    def test_manual_serial_edit_does_not_change_season_or_reenable_an_unfollowed_family(self):
        library = DownloadLibrary(self.data)
        with closing(sqlite3.connect(library.path)) as db:
            before_counter = db.execute("SELECT value FROM library_meta WHERE key='next_number'").fetchone()[0]
        self.save()
        third = "123456780103"
        self.save(third, season=3)
        follow_movie(self.data, series_id=self.sequel, title=self.title + "第2季", serial="908.2", season=2)
        self.following(False, sid=self.sequel, season=2)
        set_movie_watch_serial(self.data, series_id=self.sequel, title=self.title + "第2季", serial="1200.9-2")
        restarted = DailyStore(self.data, lambda: self.films)
        rows = self.rows(restarted)
        self.assertEqual(rows[self.sequel]["tracking_serial"], "1200.9-2")
        self.assertEqual(rows[third]["tracking_serial"], "Bộ 1200")
        self.assertTrue(all(row["tracked_season"] == 2 for row in rows.values()))
        self.assertTrue(all(row["season_following"] is False for row in rows.values()))
        self.assertEqual(restarted.new_seasons(), [])
        sender = Mock()
        self.assertEqual(restarted.notify_season_updates(sender), 0)
        sender.assert_not_called()
        self.following(True, sid=third, season=3)
        self.assertEqual([row["series_id"] for row in restarted.new_seasons()], [third])
        self.assertEqual(restarted.notify_season_updates(sender), 1)
        self.assertEqual(self.rows(restarted)[self.sequel]["tracking_serial"], "1200.9-2")
        with closing(sqlite3.connect(library.path)) as db:
            self.assertEqual(db.execute("SELECT value FROM library_meta WHERE key='next_number'").fetchone()[0], before_counter)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM families").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM runs").fetchone()[0], 0)

    def test_manual_follow_without_serial_still_tracks_future_season_without_inventing_number(self):
        self.save()
        third = "123456780103"
        self.save(third, season=3)
        follow_movie(self.data, series_id=self.sequel, title=self.title + "第2季", season=2)
        rows = self.rows()
        self.assertEqual([row["series_id"] for row in self.store.new_seasons()], [third])
        self.assertTrue(all(row["tracking_manual"] for row in rows.values()))
        self.assertTrue(all(row["tracking_serial"] == "" for row in rows.values()))
        self.assertTrue(all(row["tracking_serial_input"] == "" for row in rows.values()))


if __name__ == "__main__":
    unittest.main()
