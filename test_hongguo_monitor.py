"""Focused regression checks for catalogue completeness and notification state."""
import json
from pathlib import Path
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from hongguo_monitor import (MovieStore, MonitorError, CatalogueChanged, CatalogueSnapshot,
                             crawl_catalogue, parse_catalogue_page, parse_source_visible_at, parse_watched_movie, parse_agent_detail)


def movie(series_id, episodes=10, content_type="real-drama", title=None):
    return {"series_id": str(series_id), "title": title or f"Movie {series_id}", "cover_url": "https://example.com/cover.jpg",
            "intro": "A public synopsis", "tags": ["Drama"], "episode_count": episodes,
            "content_type": content_type,
            "url": f"https://hongguoduanju.com/detail?series_id={series_id}"}


class StoreTests(unittest.TestCase):
    def test_notification_history_can_be_read_without_scan_category_or_unread_filter(self):
        self.scan([movie(1)])
        self.store.save_settings({"content_types": ["comic-drama"]})
        self.scan([movie(2, content_type="comic-drama")])
        self.store.save_settings({"content_types": ["real-drama"]})
        payload = {**movie(2, content_type="comic-drama"), "kind": "new_season",
                   "source_season": 5, "local_season": 4}
        with self.store._connection() as db:
            db.execute("INSERT INTO watch_updates(event_key,kind,series_id,payload_json,created_at,is_new,notified_at) VALUES(?,?,?,?,?,?,?)",
                       ("season:甲:5", "new_season", "2", json.dumps(payload), "2026-10-27T21:19:18+07:00", 0, "2026-10-27T21:22:51+07:00"))
        self.assertEqual([record["series_id"] for record in self.store.list_movies()], ["1"])
        self.assertEqual({record["series_id"] for record in self.store.list_movies(include_all_types=True)}, {"1", "2"})
        self.assertEqual(self.store.list_updates(), [])
        self.assertEqual(self.store.list_updates(only_new=True, include_all_types=True), [])
        self.assertEqual(self.store.list_updates(include_all_types=True)[0]["event_key"], "season:甲:5")
        self.assertEqual(self.store.settings()["content_types"], ["real-drama"])
        with self.store._connection() as db:
            row = db.execute("SELECT is_new,notified_at FROM watch_updates WHERE event_key=?", ("season:甲:5",)).fetchone()
        self.assertEqual(tuple(row), (0, "2026-10-27T21:22:51+07:00"))

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = MovieStore(Path(self.temp.name))
        date_patcher = patch("hongguo_monitor.fetch_source_visible_at", return_value=None)
        self.date_lookup = date_patcher.start()
        self.addCleanup(date_patcher.stop)
        rank_patcher = patch("hongguo_rank.fetch_ranking", return_value={"items": [], "updated_text": ""})
        rank_patcher.start()
        self.addCleanup(rank_patcher.stop)
        release_patcher = patch("hongguo_rank.fetch_detail_stats", side_effect=AssertionError("no network in tests"))
        release_patcher.start()
        self.addCleanup(release_patcher.stop)
        discover_patcher = patch("hongguo_rank.discover_recent", return_value={"items": [], "failed_pages": 0})
        discover_patcher.start()
        self.addCleanup(discover_patcher.stop)
        size_patcher = patch("hongguo_rank.fetch_player_size", side_effect=AssertionError("no network in tests"))
        size_patcher.start()
        self.addCleanup(size_patcher.stop)

    def scan(self, movies):
        with patch("hongguo_monitor.crawl_catalogue", return_value=movies):
            return self.store.scan()

    def test_baseline_then_new_and_episode_changes(self):
        self.assertEqual(self.scan([movie(1), movie(2)])["status"], "baseline")
        self.assertFalse(self.store.pending_notifications())
        result = self.scan([movie(1, 20), movie(2), movie(3)])
        self.assertEqual(result["new_count"], 1)
        self.assertEqual([item["series_id"] for item in self.store.list_movies(only_new=True)], ["3"])
        self.assertEqual(len(self.store.pending_notifications()), 1)
        self.assertEqual(self.scan([movie(1, 30), movie(2), movie(3)])["new_count"], 0)
        self.assertEqual(len(self.store.pending_notifications()), 1)

    def test_outbox_survives_restart_and_notified_deduplicates(self):
        self.scan([movie(1)])
        self.scan([movie(1), movie(2)])
        store = MovieStore(Path(self.temp.name))
        self.assertEqual(store.pending_notifications()[0]["series_id"], "2")
        store.mark_notified(["2"])
        store.mark_all_seen()
        self.assertFalse(store.pending_notifications())
        self.assertFalse(store.list_movies(only_new=True))
        self.scan([movie(1)])
        self.assertEqual(self.scan([movie(1), movie(2)])["new_count"], 0)

    def test_failed_partial_scan_preserves_catalogue_and_last_success(self):
        self.scan([movie(1)])
        previous = self.store.metadata()["last_scan"]
        with patch("hongguo_monitor.crawl_catalogue", side_effect=MonitorError("page 2 failed")):
            with self.assertRaises(MonitorError):
                self.store.scan()
        self.assertEqual(self.store.metadata()["last_scan"], previous)
        self.assertEqual(self.store.metadata()["movie_count"], 1)
        self.assertIn("page 2", self.store.metadata()["last_error"])

    def test_failed_first_scan_does_not_establish_baseline(self):
        with patch("hongguo_monitor.crawl_catalogue", side_effect=MonitorError("offline")):
            with self.assertRaises(MonitorError):
                self.store.scan()
        self.assertFalse(self.store.metadata()["baseline_initialized"])
        self.assertEqual(self.scan([movie(1)])["status"], "baseline")

    def test_overlapping_scan_is_busy_and_lock_recovers(self):
        entered = threading.Event()
        release = threading.Event()
        def blocked(_progress):
            entered.set()
            release.wait(4)
            return [movie(1)]
        with patch("hongguo_monitor.crawl_catalogue", side_effect=blocked):
            thread = threading.Thread(target=self.store.scan)
            thread.start()
            self.assertTrue(entered.wait(2))
            try:
                second_store = MovieStore(Path(self.temp.name))
                self.assertEqual(second_store.scan()["status"], "busy")
            finally:
                release.set()
                thread.join(4)
        self.assertEqual(self.scan([movie(1)])["status"], "ok")

    def test_settings_validate_times_and_preserve_extra_values(self):
        self.assertEqual(self.store.settings(), {"enabled": False, "times": ["09:00", "21:00"], "content_types": ["real-drama"], "deep_search": False,
                                                "agent_enabled": False, "agent_batch_size": 12, "agent_min_remaining_percent": 20, "agent_cli_path": ""})
        self.store.save_settings({"enabled": True, "times": ["22:00", "08:30"], "wake": False})
        self.assertEqual(self.store.settings()["times"], ["08:30", "22:00"])
        self.store.save_settings({"enabled": False})
        self.assertFalse(self.store.settings()["enabled"])
        self.assertFalse(self.store.settings()["wake"])
        for invalid in (["9:00", "21:00"], ["09:00", "09:00"], ["24:00", "21:00"], []):
            with self.assertRaises(ValueError):
                self.store.save_settings({"times": invalid})

    def test_source_dates_enrich_new_ids_only_and_lookup_failure_keeps_discovery(self):
        self.scan([movie(1)])
        self.date_lookup.assert_not_called()
        self.date_lookup.return_value = "2026-10-20T12:00:00+00:00"
        result = self.scan([movie(1), movie(2)])
        self.date_lookup.assert_called_once_with("2")
        self.assertEqual(result["new_movies"][0]["source_visible_at"], "2026-10-20T12:00:00+00:00")
        self.assertEqual(self.store.pending_notifications()[0]["source_visible_at"], "2026-10-20T12:00:00+00:00")
        self.date_lookup.reset_mock()
        self.date_lookup.side_effect = OSError("detail request timed out")
        with self.assertLogs("hongguo_monitor", level="WARNING"):
            result = self.scan([movie(1), movie(2), movie(3)])
        self.date_lookup.assert_called_once_with("3")
        self.assertEqual(result["new_count"], 1)
        self.assertIsNone(result["new_movies"][0]["source_visible_at"])
        self.assertEqual(len(self.store.pending_notifications()), 2)
        self.assertIn("detail request timed out", self.store.metadata()["last_warning"])
        self.assertFalse(self.store.metadata()["last_error"])
        self.assertEqual(next(item for item in self.store.list_movies() if item["series_id"] == "2")["source_visible_at"],
                         "2026-10-20T12:00:00+00:00")

    def test_upstream_underfill_warning_keeps_actual_baseline_count(self):
        snapshot = CatalogueSnapshot([movie(1), movie(2)], ["Read all pages; one hidden slot"], 3)
        self.assertEqual(self.scan(snapshot)["status"], "baseline")
        self.assertEqual(self.store.metadata()["movie_count"], 2)
        self.assertEqual(self.store.metadata()["catalogue_count"], 2)
        self.assertIn("hidden slot", self.store.metadata()["last_warning"])
        self.assertFalse(self.store.pending_notifications())

    def test_transient_source_date_failure_recovers_after_backoff_without_duplicate(self):
        self.scan([movie(1)])
        self.date_lookup.side_effect = OSError("temporary detail outage")
        with self.assertLogs("hongguo_monitor", level="WARNING"):
            self.scan([movie(1), movie(2)])
        self.store.mark_notified(["2"])
        self.store.mark_all_seen()
        failed = next(item for item in self.store.list_movies() if item["series_id"] == "2")
        self.assertEqual(failed["source_date_attempts"], 1)
        self.date_lookup.reset_mock()
        self.date_lookup.side_effect = None
        self.date_lookup.return_value = "2026-10-20T12:00:00+00:00"
        self.assertEqual(self.scan([movie(1), movie(2)])["new_count"], 0)
        self.date_lookup.assert_not_called()
        self.assertEqual(self.store.metadata()["unresolved_source_dates"], 1)
        self.assertIn("sẽ tự thử lại", self.store.metadata()["last_warning"])
        with patch("hongguo_monitor.time.time", return_value=failed["source_date_last_attempt"] + 3601):
            result = self.scan([movie(1), movie(2)])
        self.date_lookup.assert_called_once_with("2")
        self.assertEqual(result["new_count"], 0)
        recovered = next(item for item in self.store.list_movies() if item["series_id"] == "2")
        self.assertEqual(recovered["source_visible_at"], "2026-10-20T12:00:00+00:00")
        self.assertEqual(recovered["source_date_attempts"], 2)
        self.assertFalse(self.store.pending_notifications())
        self.assertFalse(self.store.list_movies(only_new=True))
        self.assertEqual(self.store.metadata()["unresolved_source_dates"], 0)

    def test_date_recoveries_are_bounded_and_baseline_ids_never_eligible(self):
        baseline = [movie(value) for value in range(1, 21)]
        all_movies = baseline + [movie(value) for value in range(21, 36)]
        self.scan(baseline)
        self.scan(all_movies)
        self.assertEqual(self.date_lookup.call_count, 15)
        attempts = [item["source_date_last_attempt"] for item in self.store.list_movies() if item["series_id"] == "21"]
        self.date_lookup.reset_mock()
        self.date_lookup.return_value = "2026-10-20T12:00:00+00:00"
        with patch("hongguo_monitor.time.time", return_value=attempts[0] + 3601):
            result = self.scan(all_movies)
        self.assertEqual(result["new_count"], 0)
        self.assertEqual(self.date_lookup.call_count, 10)
        self.assertTrue(all(int(call.args[0]) >= 21 for call in self.date_lookup.call_args_list))
        self.assertEqual(self.store.metadata()["unresolved_source_dates"], 5)
        self.assertTrue(all(item["source_date_attempts"] == 0 for item in self.store.list_movies() if int(item["series_id"]) <= 20))

    def test_migration_recovers_only_post_baseline_outbox_ids(self):
        self.scan([movie(1)])
        self.scan([movie(1), movie(2)])
        self.store.mark_notified(["2"])
        with self.store._connection() as db:
            for column in ("source_date_eligible", "source_date_attempts", "source_date_last_attempt"):
                db.execute(f"ALTER TABLE movies DROP COLUMN {column}")
        self.store = MovieStore(Path(self.temp.name))
        self.date_lookup.reset_mock()
        self.date_lookup.return_value = "2026-10-20T12:00:00+00:00"
        self.assertTrue(self.store.metadata()["baseline_initialized"])
        self.assertEqual(self.store.metadata()["unresolved_source_dates"], 1)
        self.assertEqual(self.scan([movie(1), movie(2)])["new_count"], 0)
        self.date_lookup.assert_called_once_with("2")
        self.assertFalse(self.store.pending_notifications())

    def test_added_categories_have_silent_independent_title_baselines(self):
        self.scan([movie(1)])
        self.store.save_settings({"content_types": ["real-drama", "comic-drama"]})
        def crawl(_progress=None, content_type="real-drama"):
            return [movie(1), movie(2)] if content_type == "real-drama" else [movie(3, content_type="comic-drama")]
        with patch("hongguo_monitor.crawl_catalogue", side_effect=crawl) as crawl_mock:
            result = self.store.scan()
        self.assertEqual(result["new_count"], 1)
        self.assertEqual(result["new_movies"][0]["series_id"], "2")
        self.assertEqual(result["initialized_categories"], ["comic-drama"])
        self.assertEqual(self.store.metadata()["category_baselines"], {"real-drama": True, "comic-drama": True})
        self.assertEqual(crawl_mock.call_count, 2)
        self.assertNotIn("ai-drama", [call.args[-1] for call in crawl_mock.call_args_list])
        self.assertEqual([item["series_id"] for item in self.store.pending_notifications()], ["2"])
        self.assertEqual(next(item for item in self.store.list_movies() if item["series_id"] == "3")["content_type"], "comic-drama")

    def _watch(self, local_count=None, families=None, ambiguous=False):
        entries = [{"folder_path": str(Path(self.temp.name) / "Local show"), "folder_name": "Local show",
                    "title": "Local show", "base_title": "localshow", "season": 1,
                    "series_id": "1", "episode_count": local_count}]
        def match(local_entries, movies):
            return {"confirmed": [] if ambiguous else [{"folder_path": entries[0]["folder_path"],
                        "series_id": "1", "match_kind": "id", "local_title": "Local show",
                        "local_season": 1, "source_season": 1, "base_title": "localshow",
                        "local_episode_count": local_count}],
                    "families": families or [], "unmatched": entries if ambiguous else [],
                    "ambiguous": entries if ambiguous else []}
        snapshot_patcher = patch("hongguo_monitor.local_library_snapshot", return_value=entries)
        match_patcher = patch("hongguo_monitor.match_local_catalogue", side_effect=match)
        snapshot_patcher.start()
        match_patcher.start()
        self.addCleanup(snapshot_patcher.stop)
        self.addCleanup(match_patcher.stop)
        self.store.sync_local_library(Path(self.temp.name))
        return entries

    def test_episode_updates_use_source_baseline_and_dedupe_corrections(self):
        self._watch()
        self.assertEqual(self.scan([movie(1, 100)])["updates_count"], 0)
        self.assertEqual(self.scan([movie(1, 120)])["updates_count"], 1)
        self.assertEqual(self.scan([movie(1, 110)])["updates_count"], 0)
        self.assertEqual(self.scan([movie(1, 120)])["updates_count"], 0)
        self.assertEqual(self.scan([movie(1, 130)])["updates_count"], 1)
        updates = self.store.list_updates()
        self.assertEqual({item["to_episode_count"] for item in updates}, {120, 130})
        self.assertEqual({item["from_episode_count"] for item in updates}, {100, 120})
        self.assertTrue(all(item["kind"] == "episode_update" for item in updates))
        self.assertEqual(len(self.store.pending_notifications()), 2)
        self.assertEqual(self.store.notify_pending(lambda records: None), 2)
        self.assertFalse(self.store.pending_notifications())
        self.store.mark_all_updates_seen()
        self.assertFalse(self.store.list_updates(only_new=True))

    def test_trusted_local_episode_metadata_can_notify_on_initial_watch(self):
        self._watch(local_count=80)
        result = self.scan([movie(1, 100)])
        self.assertEqual(result["new_count"], 0)
        self.assertEqual(result["updates_count"], 1)
        self.assertEqual(result["updates"][0]["from_episode_count"], 80)
        self.assertEqual(result["updates"][0]["added_episode_count"], 20)
        self.assertEqual(self.scan([movie(1, 100)])["updates_count"], 0)

    def test_higher_explicit_season_notifies_on_first_watch_and_deduplicates(self):
        source = movie(3, title="Local show third season")
        family = {"base_title": "localshow", "local_titles": ["Local show second season"],
                  "local_folders": ["local-folder"], "local_max_season": 2, "local_series_ids": ["2"],
                  "source_movies": [{**source, "source_season": 3}], "matched": True}
        self._watch(families=[family], ambiguous=True)
        result = self.scan([source])
        self.assertEqual(result["updates_count"], 1)
        update = result["updates"][0]
        self.assertEqual(update["kind"], "new_season")
        self.assertEqual(update["source_season"], 3)
        self.assertTrue(all(key in update for key in ("title", "intro", "url", "series_id", "tags", "cover_url", "source_visible_at", "evidence")))
        self.assertEqual(self.scan([source])["updates_count"], 0)
        family["matched"] = False
        family["source_movies"] = [{**movie(4), "source_season": 4}]
        self.assertEqual(self.scan([movie(4)])["updates_count"], 0)

    def test_zero_episode_future_season_does_not_alert_until_playable(self):
        source = movie(3, 0, title="Local show third season")
        family = {"base_title": "localshow", "local_titles": ["Local show second season"],
                  "local_folders": ["local-folder"], "local_max_season": 2, "local_series_ids": ["2"],
                  "source_movies": [{**source, "source_season": 3}], "matched": True}
        self._watch(families=[family], ambiguous=True)
        self.assertEqual(self.scan([source])["updates_count"], 0)
        self.assertFalse(self.store.pending_notifications())
        source["episode_count"] = 20
        family["source_movies"][0]["episode_count"] = 20
        self.assertEqual(self.scan([source])["updates_count"], 1)

    def test_manual_links_override_and_clear_without_losing_metadata_id(self):
        self.scan([movie(1), movie(2)])
        entries = self._watch()
        folder = entries[0]["folder_path"]
        self.store.link_local(folder, "2")
        effective = self.store.watch_details()["entries"][0]
        self.assertEqual(effective["series_id"], "2")
        self.assertEqual(effective["metadata_series_id"], "1")
        self.store.sync_local_library(Path(self.temp.name))
        self.assertEqual(self.store.watch_details()["entries"][0]["series_id"], "2")
        self.store.link_local(folder, None)
        self.assertEqual(self.store.watch_details()["entries"][0]["series_id"], "1")
        with self.assertRaises(ValueError):
            self.store.link_local(folder, "999")

    def test_watched_id_leaving_catalogue_is_refreshed_without_false_zero(self):
        self._watch()
        self.scan([movie(1, 100), movie(2)])
        with patch("hongguo_monitor.fetch_watched_movie", return_value=movie(1, 120)) as fetch:
            result = self.scan([movie(2)])
        fetch.assert_called_once()
        self.assertEqual(fetch.call_args.args[0]["series_id"], "1")
        self.assertEqual(result["new_count"], 0)
        self.assertEqual(result["updates_count"], 1)
        self.assertEqual(result["updates"][0]["old_episode_count"], 100)
        with patch("hongguo_monitor.fetch_watched_movie", side_effect=OSError("detail temporarily offline")):
            with self.assertLogs("hongguo_monitor", level="WARNING"):
                result = self.scan([movie(2)])
        self.assertEqual(result["updates_count"], 0)
        self.assertIn("giữ mốc tập trước", self.store.metadata()["last_warning"])
        self.assertEqual(next(item for item in self.store.list_movies() if item["series_id"] == "1")["episode_count"], 120)
        with patch("hongguo_monitor.fetch_watched_movie", return_value=movie(1, 130)):
            result = self.scan([movie(2)])
        self.assertEqual(result["updates"][0]["old_episode_count"], 120)
        self.assertEqual(result["updates"][0]["new_episode_count"], 130)

    def test_disabled_categories_hidden_from_movies_and_notifications_but_retained(self):
        self.scan([movie(1)])
        self.scan([movie(1), movie(2)])
        self.assertEqual(len(self.store.pending_notifications()), 1)
        self.store.save_settings({"content_types": ["comic-drama", "ai-drama"]})
        self.assertFalse(self.store.list_movies())
        self.assertFalse(self.store.pending_notifications())
        self.assertEqual(self.store.metadata()["historical_movie_count"], 2)
        self.assertFalse(self.store.metadata()["baseline_initialized"])
        self.store.save_settings({"content_types": ["real-drama"]})
        self.assertEqual(len(self.store.list_movies()), 2)
        self.assertEqual(len(self.store.pending_notifications()), 1)

    def test_cross_category_same_id_requires_consistent_payload(self):
        self.store.save_settings({"content_types": ["real-drama", "comic-drama"]})
        def same(_progress=None, content_type="real-drama"):
            return [movie(1, content_type=content_type)]
        with patch("hongguo_monitor.crawl_catalogue", side_effect=same):
            self.assertEqual(self.store.scan()["total"], 1)
        def conflicting(_progress=None, content_type="real-drama"):
            return [movie(1, episodes=10 if content_type == "real-drama" else 11, content_type=content_type)]
        with patch("hongguo_monitor.crawl_catalogue", side_effect=conflicting):
            with self.assertRaisesRegex(MonitorError, "mâu thuẫn"):
                self.store.scan()
        self.assertEqual(self.store.list_movies()[0]["episode_count"], 10)

    def test_search_handles_nfkc_colon_and_punctuation(self):
        self.scan([movie(1, title="修仙归来：我是，最强者")])
        self.assertEqual(len(self.store.list_movies(query="修仙归来:我是，最强者")), 1)
        self.assertEqual(len(self.store.list_movies(query="修仙归来我是最强者")), 1)

    def test_real_matcher_contract_trusted_metadata_and_new_season(self):
        library = Path(self.temp.name) / "library"
        folder = library / "001.凌霄归来踏遍九天第一季"
        folder.mkdir(parents=True)
        (folder / "简介.txt").write_text("剧名：凌霄归来踏遍九天第一季\n总集数：10\n简介：\nTest", encoding="utf-8")
        self.store.sync_local_library(library)
        result = self.scan([movie(1, 20, title="凌霄归来踏遍九天第一季"),
                            movie(2, 30, title="凌霄归来踏遍九天第二季")])
        self.assertEqual({update["kind"] for update in result["updates"]}, {"episode_update", "new_season"})
        self.assertEqual(self.store.watch_summary()["matched_titles"], 1)
        self.assertEqual(len(self.store.watch_details()["confirmed"]), 1)
        self.assertEqual(len(self.store.pending_notifications()), 2)

    def test_duplicate_first_season_does_not_suppress_unique_seventh_season_episode_alert(self):
        base = "天赋万古无双，只手横推三千帝！"
        library = Path(self.temp.name) / "library"
        folder = library / ("417 " + base + "第七季")
        folder.mkdir(parents=True)
        (folder / "简介.txt").write_text(f"剧名：{base}第七季\n总集数：680\n简介：\nTest", encoding="utf-8")
        self.store.save_settings({"content_types": ["comic-drama"]})
        self.store.sync_local_library(library)
        sources = [movie(1, 69, "comic-drama", base), movie(2, 175, "comic-drama", base),
                   movie(7, 1000, "comic-drama", base + "第七季"),
                   movie(8, 80, "comic-drama", base + "第八季")]
        result = self.scan(sources)
        self.assertEqual(len(result["updates"]), 1)
        update = result["updates"][0]
        self.assertEqual((update["kind"], update["series_id"], update["old_episode_count"],
                          update["new_episode_count"], update["added_episode_count"]),
                         ("episode_update", "7", 680, 1000, 320))
        self.assertEqual(update["local_folders"], [str(folder.resolve())])
        self.assertEqual(self.scan(sources)["updates"], [])
        self.assertEqual(len(self.store.list_updates()), 1)
        self.assertEqual(self.store.pending_notifications()[0]["series_id"], "7")

    def _deep_library(self, names):
        library = Path(self.temp.name) / "deep-library"
        for index, title in enumerate(names):
            folder = library / f"{index + 1:03d}.{title}第一季"
            folder.mkdir(parents=True)
            (folder / "简介.txt").write_text(f"剧名：{title}第一季\n总集数：10\n简介：\nTest", encoding="utf-8")
        self.store.sync_local_library(library)
        self.store.save_settings({"deep_search": True})
        fetch_patcher = patch("hongguo_monitor.fetch_watched_movie", side_effect=lambda known: dict(known))
        fetch_patcher.start()
        self.addCleanup(fetch_patcher.stop)
        return library

    def _fake_browser(self, respond):
        calls = []
        class Browser:
            def __init__(self, app_dir):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def search(self, query, content_types, **kwargs):
                calls.append((query, content_types, kwargs))
                return respond(query, content_types)
        fake = SimpleNamespace(BrowserSearch=Browser, search_query=lambda entry: entry["title"])
        module_patcher = patch.dict("sys.modules", {"hongguo_search": fake})
        module_patcher.start()
        self.addCleanup(module_patcher.stop)
        return calls

    def test_deep_search_checkpoint_adds_watch_sources_without_new_movie_alerts(self):
        base = "凌霄归来踏遍九天"
        self._deep_library([base])
        sources = [{**movie(22, 20, title=base + "第一季"), "type_evidence": "真人剧"},
                   {**movie(23, 30, title=base + "第二季"), "type_evidence": "真人剧"}]
        calls = self._fake_browser(lambda query, types: {"movies": sources, "has_more": False, "warning": "", "query": query})
        result = self.scan([movie(1)])
        self.assertEqual(result["new_count"], 0)
        self.assertEqual({update["kind"] for update in result["updates"]}, {"episode_update", "new_season"})
        self.assertEqual(result["search_status"]["checked"], 1)
        self.assertEqual(result["search_status"]["remaining"], 0)
        self.assertEqual({record["kind"] for record in self.store.pending_notifications()}, {"episode_update", "new_season"})
        self.assertEqual({item["origin"] for item in self.store.list_movies() if item["series_id"] in {"22", "23"}}, {"watch_search"})
        self.assertEqual(len(calls), 1)
        self.store.mark_notified([item["notification_key"] for item in self.store.pending_notifications()])
        result = self.scan([movie(1)])
        self.assertEqual(len(calls), 1)
        self.assertEqual(result["search_status"]["cached"], 1)
        self.assertEqual(result["updates_count"], 0)
        self.assertFalse(self.store.pending_notifications())

    def test_deep_search_batch_resume_partial_coverage_and_cached_counts_not_rollback(self):
        bases = ["凌霄归来踏遍九天", "圣女归来守护苍穹"]
        self._deep_library(bases)
        def response(query, types):
            index = next(index for index, base in enumerate(bases) if base in query)
            return {"movies": [{**movie(20 + index, 20, title=bases[index] + "第一季"), "type_evidence": "真人剧"}],
                    "has_more": index == 1, "warning": "", "query": query}
        calls = self._fake_browser(response)
        with patch("hongguo_monitor.crawl_catalogue", return_value=[movie(1)]):
            first = self.store.scan(search_limit=1)
        self.assertEqual(first["search_status"]["checked"], 1)
        self.assertEqual(first["search_status"]["remaining"], 1)
        with patch("hongguo_monitor.crawl_catalogue", return_value=[movie(1)]):
            second = self.store.scan(search_limit=1)
        self.assertEqual(second["search_status"]["checked"], 2)
        self.assertEqual(second["search_status"]["remaining"], 0)
        self.assertEqual(second["search_status"]["partial"], 1)
        self.assertEqual(len(calls), 2)
        self.assertIn("Chưa thể kết luận", self.store.metadata()["last_warning"])
        with patch("hongguo_monitor.fetch_watched_movie", side_effect=lambda known: {**known, "episode_count": 25}):
            self.scan([movie(1)])
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(item["episode_count"] == 25 for item in self.store.list_movies() if item["series_id"] in {"20", "21"}))

    def test_deep_search_skips_unverified_formats_and_unrelated_families(self):
        base = "凌霄归来踏遍九天"
        self._deep_library([base])
        calls = self._fake_browser(lambda query, types: {"movies": [movie(20, 20, title=base + "第一季"),
            {**movie(21, 20, title="完全不同的其他故事第一季"), "type_evidence": "真人剧"}], "has_more": False, "warning": ""})
        result = self.scan([movie(1)])
        self.assertEqual(result["updates_count"], 0)
        self.assertEqual([item["series_id"] for item in self.store.list_movies()], ["1"])
        self.assertEqual(result["search_status"]["partial"], 1)
        self.assertEqual(len(calls), 1)

    def test_search_type_conflict_never_enters_accepted_results_or_cache_type_map(self):
        title = "凌霄归来踏遍九天第一季"
        self.store.save_settings({"content_types": ["comic-drama"]})
        self.scan([movie(20, 10, "comic-drama", title)])
        self.store.save_settings({"content_types": ["comic-drama", "ai-drama"]})
        entries = [{"folder_path": "E:\\Movies\\001 " + title, "title": title,
                    "base_title": "凌霄归来踏遍九天", "season": 1,
                    "series_id": "20", "episode_count": 10}]
        result = {"movies": [{**movie(20, 50, "ai-drama", title), "type_evidence": "AI剧"}]}
        for cached in (False, True):
            with self.store._connection() as db:
                accepted, updates, warnings = self.store._apply_search_result(
                    db, entries, result, ["comic-drama", "ai-drama"], "2026-10-27T21:00:00+07:00", cached=cached)
            self.assertEqual(accepted, [])
            self.assertEqual(updates, [])
            self.assertTrue(any("mâu thuẫn" in warning for warning in warnings))
            stored = next(item for item in self.store.list_movies() if item["series_id"] == "20")
            self.assertEqual((stored["content_type"], stored["episode_count"]), ("comic-drama", 10))

    def test_deep_search_stops_after_five_source_failures_and_backoff_defers_retry(self):
        bases = ["凌霄归来踏遍九天" + suffix for suffix in "甲乙丙丁戊己庚辛"]
        self._deep_library(bases)
        def unavailable(query, types):
            raise OSError("upstream browser search unavailable")
        calls = self._fake_browser(unavailable)
        with self.assertLogs("hongguo_monitor", level="WARNING"):
            first = self.scan([movie(1)])
        self.assertEqual(len(calls), 5)
        self.assertTrue(first["search_status"]["circuit_broken"])
        self.assertEqual(first["search_status"]["remaining"], 8)
        self.assertFalse(first["search_status"]["coverage_complete"])
        self.assertTrue(self.store.metadata()["baseline_initialized"])
        with self.assertLogs("hongguo_monitor", level="WARNING"):
            second = self.scan([movie(1)])
        self.assertEqual(len(calls), 8)
        self.assertEqual(second["search_status"]["deferred"], 5)
        third = self.scan([movie(1)])
        self.assertEqual(len(calls), 8)
        self.assertEqual(third["search_status"]["deferred"], 8)
        self.assertEqual(third["search_status"]["remaining"], 8)
        self.assertIn("Chưa thể kết luận", self.store.metadata()["last_warning"])

    def test_deep_search_cache_expires_before_twelve_hour_schedule_interval(self):
        base = "凌霄归来踏遍九天"
        self._deep_library([base])
        calls = self._fake_browser(lambda query, types: {"movies": [], "has_more": False, "warning": ""})
        self.scan([movie(1)])
        with self.store._connection() as db:
            checked_at = db.execute("SELECT checked_at FROM watch_search_cache").fetchone()[0]
        with patch("hongguo_monitor.time.time", return_value=checked_at + 10 * 3600):
            self.scan([movie(1)])
        self.assertEqual(len(calls), 1)
        with patch("hongguo_monitor.time.time", return_value=checked_at + 11 * 3600 + 1):
            self.scan([movie(1)])
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[-1][2]["known_type_map"], {"1": "real-drama"})

    def test_legacy_one_page_partial_cache_retries_once_with_new_pagination(self):
        base = "凌霄归来踏遍九天"
        self._deep_library([base])
        current = {"new": False}
        def response(query, types):
            result = {"movies": [], "has_more": True, "warning": "source has more pages",
                      "pages_checked": 1 if not current["new"] else 3}
            if current["new"]:
                result["coverage_reason"] = "Reached the bounded 3-page limit."
            return result
        calls = self._fake_browser(response)
        self.scan([movie(1)])
        self.assertEqual(len(calls), 1)
        current["new"] = True
        retried = self.scan([movie(1)])
        self.assertEqual(len(calls), 2)
        self.assertEqual((retried["search_status"]["queried"], retried["search_status"]["cached"]), (1, 0))
        reused = self.scan([movie(1)])
        self.assertEqual(len(calls), 2)
        self.assertEqual(reused["search_status"]["cached"], 1)
        with self.store._connection() as db:
            row = db.execute("SELECT cache_key,result_json FROM watch_search_cache").fetchone()
            complete_legacy = json.loads(row["result_json"])
            complete_legacy.update({"has_more": False, "pages_checked": 1, "warning": ""})
            complete_legacy.pop("coverage_reason", None)
            db.execute("UPDATE watch_search_cache SET result_json=? WHERE cache_key=?",
                       (json.dumps(complete_legacy), row["cache_key"]))
        complete = self.scan([movie(1)])
        self.assertEqual(len(calls), 2)
        self.assertEqual(complete["search_status"]["cached"], 1)

    def test_deep_search_later_page_failure_keeps_valid_first_page_and_retries(self):
        base = "凌霄归来踏遍九天"
        self._deep_library([base])
        calls = self._fake_browser(lambda query, types: {"movies": [
            {**movie(20, 20, title=base + "第一季"), "type_evidence": "真人剧"}],
            "has_more": True, "warning": "second page timed out", "source_error": True})
        result = self.scan([movie(1)])
        self.assertEqual(result["updates_count"], 1)
        self.assertEqual(result["search_status"]["partial"], 1)
        self.assertEqual(result["search_status"]["failed"], 1)
        self.assertTrue(any(item["series_id"] == "20" for item in self.store.list_movies()))
        self.assertEqual(len(self.store.pending_notifications()), 1)
        second = self.scan([movie(1)])
        self.assertEqual(second["search_status"]["deferred"], 1)
        self.assertEqual(len(calls), 1)

    def test_deep_search_startup_failure_persists_retry_status(self):
        self._deep_library(["凌霄归来踏遍九天"])
        class UnavailableBrowser:
            def __init__(self, app_dir):
                raise OSError("installed browser unavailable")
        fake = SimpleNamespace(BrowserSearch=UnavailableBrowser, search_query=lambda entry: entry["title"])
        with patch.dict("sys.modules", {"hongguo_search": fake}):
            with self.assertLogs("hongguo_monitor", level="WARNING"):
                result = self.scan([movie(1)])
        status = self.store.metadata()["search_status"]
        self.assertEqual(status["failed"], 1)
        self.assertEqual(status["total"], 1)
        self.assertEqual(status["remaining"], 1)
        self.assertFalse(status["coverage_complete"])
        self.assertTrue(self.store.metadata()["baseline_initialized"])
        self.assertEqual(result["search_status"]["failed"], 1)

    def test_deep_search_queue_prioritizes_trusted_recent_dates_then_project_order(self):
        bases = ["凌霄归来踏遍九天", "圣女归来守护苍穹", "剑仙归来横扫诸天", "天道归来纵横四海"]
        entries = []
        for index, base in enumerate(bases):
            entries.append({"folder_path": str(Path(self.temp.name) / base), "folder_name": f"{[499, 425, 300, 350][index]}.{base}",
                            "title": base + "第一季", "base_title": base, "season": 1, "series_id": None,
                            "source_visible_text": ["2024-01-01", "2026-10-20", "", "invalid-date"][index]})
        snapshot_patcher = patch("hongguo_monitor.local_library_snapshot", return_value=entries)
        snapshot_patcher.start()
        self.addCleanup(snapshot_patcher.stop)
        self.store.sync_local_library(Path(self.temp.name))
        self.store.save_settings({"deep_search": True})
        calls = self._fake_browser(lambda query, types: {"movies": [], "has_more": False, "warning": ""})
        self.scan([movie(1)])
        self.assertEqual([call[0] for call in calls], [bases[1] + "第一季", bases[0] + "第一季",
                                                      bases[3] + "第一季", bases[2] + "第一季"])

    def test_deep_search_resume_prioritizes_unattempted_after_failed_backoff_expires(self):
        bases = ["凌霄归来踏遍九天" + suffix for suffix in "甲乙丙丁戊己"]
        library = self._deep_library(bases)
        for folder in library.iterdir():
            if any(base in folder.name for base in bases[:-1]):
                metadata = folder / "简介.txt"
                metadata.write_text(metadata.read_text(encoding="utf-8").replace("简介：", "上线时间：2026-10-20\n简介："), encoding="utf-8")
        def response(query, types):
            if bases[-1] not in query:
                raise OSError("this old query consistently returns502")
            return {"movies": [], "has_more": False, "warning": ""}
        calls = self._fake_browser(response)
        with self.assertLogs("hongguo_monitor", level="WARNING"):
            first = self.scan([movie(1)])
        self.assertTrue(first["search_status"]["circuit_broken"])
        self.assertEqual(len(calls), 5)
        self.assertFalse(any(bases[-1] in call[0] for call in calls))
        with self.store._connection() as db:
            last_attempt = db.execute("SELECT MAX(last_attempt) FROM watch_search_cache").fetchone()[0]
        with patch("hongguo_monitor.time.time", return_value=last_attempt + 301):
            with self.assertLogs("hongguo_monitor", level="WARNING"):
                second = self.scan([movie(1)])
        self.assertIn(bases[-1], calls[5][0])
        self.assertEqual(second["search_status"]["checked"], 1)
        self.assertEqual(second["search_status"]["remaining"], 5)

    def _fake_agent(self, respond, *, remaining=55, available=True, logged_in=True, auth_mode="chatgpt", web_search=True):
        calls = []
        checks = []
        class Agent:
            def __init__(self, app_dir, cli_path=None):
                pass
            def check_connection(self):
                checks.append("connection")
                return {"logged_in": logged_in, "auth_mode": auth_mode, "cli_path": "C:\\test\\codex.exe", "version": "test"}
            def usage(self):
                checks.append("usage")
                return {"available": available, "auth_mode": auth_mode, "remaining_percent": remaining, "windows": []}
            def research(self, families, progress=None):
                calls.append(families)
                return {"families": respond(families), "web_search_used": web_search, "coverage_complete": True,
                        "backend": "codex-chatgpt", "usage": {"input_tokens": 10, "output_tokens": 10}}
        module_patcher = patch.dict("sys.modules", {"hongguo_agent": SimpleNamespace(AgentClient=Agent)})
        module_patcher.start()
        self.addCleanup(module_patcher.stop)
        return calls, checks

    def _agent_result(self, families, candidates=None, status="confirmed"):
        return [{"family_key": family["family_key"], "query": family["query"], "status": status,
                 "reason": "Official source found", "candidates": candidates or []} for family in families]

    def _agent_candidate(self, series_id, title, **overrides):
        return {"series_id": str(series_id), "title": title, "url": f"https://hongguoduanju.com/detail?series_id={series_id}",
                "episode_count": 999, "season": 1, "content_type": "real-drama", "relation": "same_series",
                "evidence": "Official detail source", "source_urls": [f"https://hongguoduanju.com/detail?series_id={series_id}"], **overrides}

    def test_agent_mode_replaces_browser_and_overrides_model_count_with_official_source(self):
        base = "凌霄归来踏遍九天"
        self._deep_library([base])
        self.store.save_settings({"agent_enabled": True})
        candidate = self._agent_candidate(22, base + "第一季")
        calls, _ = self._fake_agent(lambda families: self._agent_result(families, [candidate]))
        detail = {**movie(22, 20, title=base + "第一季"), "source_visible_at": None}
        with patch("hongguo_monitor.fetch_agent_detail", return_value=detail), patch.object(self.store, "_deep_search", side_effect=AssertionError("Chrome must not run")):
            result = self.scan([movie(1)])
        self.assertEqual(len(calls), 1)
        self.assertEqual(result["updates_count"], 1)
        self.assertEqual(result["updates"][0]["new_episode_count"], 20)
        self.assertEqual(result["new_count"], 0)
        self.assertEqual(result["agent_status"]["checked"], 1)
        self.assertEqual(next(item for item in self.store.list_movies() if item["series_id"] == "22")["origin"], "agent_search")
        self.assertEqual(self.store.pending_notifications()[0]["kind"], "episode_update")

    def test_agent_quota_guard_and_chatgpt_login_prevent_research_calls(self):
        self._deep_library(["凌霄归来踏遍九天"])
        self.store.save_settings({"agent_enabled": True})
        calls, _ = self._fake_agent(lambda families: self._agent_result(families), remaining=10)
        result = self.scan([movie(1)])
        self.assertFalse(calls)
        self.assertTrue(result["agent_status"]["quota_limited"])
        self.assertEqual(result["agent_status"]["remaining"], 1)
        self.assertTrue(self.store.metadata()["baseline_initialized"])
        with patch.dict("sys.modules", {}):
            calls2, _ = self._fake_agent(lambda families: self._agent_result(families), logged_in=True, auth_mode="api_key")
            result = self.scan([movie(1)])
        self.assertFalse(calls2)
        self.assertTrue(result["agent_status"]["login_required"])

    def test_agent_unknown_usage_allows_one_bounded_batch_and_rotates_families(self):
        self._deep_library(["凌霄归来踏遍九天", "圣女归来守护苍穹"])
        self.store.save_settings({"agent_enabled": True, "agent_batch_size": 1})
        calls, _ = self._fake_agent(lambda families: self._agent_result(families, status="not_found"), remaining=None, available=False)
        first = self.scan([movie(1)])
        second = self.scan([movie(1)])
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(calls[0]), 1)
        self.assertNotEqual(calls[0][0]["family_key"], calls[1][0]["family_key"])
        self.assertTrue(first["agent_status"]["usage_unknown"])
        self.assertEqual(first["agent_status"]["remaining"], 1)
        self.assertEqual(second["agent_status"]["remaining"], 0)
        self.scan([movie(1)])
        self.assertEqual(len(calls), 2)

    def test_agent_alias_review_requires_manual_approval_and_refetches_source(self):
        base = "凌霄归来踏遍九天"
        self._deep_library([base])
        self.store.save_settings({"agent_enabled": True})
        alias = "剑仙归来横扫太虚第一季"
        candidate = self._agent_candidate(22, alias)
        self._fake_agent(lambda families: self._agent_result(families, [candidate]))
        detail = {**movie(22, 20, title=alias), "source_visible_at": None}
        with patch("hongguo_monitor.fetch_agent_detail", return_value=detail) as fetch:
            result = self.scan([movie(1)])
            self.assertEqual(result["updates_count"], 0)
            review = self.store.list_agent_reviews()[0]
            self.assertIn("tên khác", review["reason"])
            approved = self.store.approve_agent_review(review["review_id"], "real-drama")
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(approved["linked_folders"], 1)
        self.assertEqual(approved["updates_count"], 1)
        self.assertFalse(self.store.list_agent_reviews())
        self.assertEqual(self.store.watch_details()["entries"][0]["series_id"], "22")
        self.assertEqual(self.store.pending_notifications()[0]["kind"], "episode_update")

    def test_agent_unknown_genre_and_wrong_titles_never_auto_alert(self):
        base = "凌霄归来踏遍九天"
        self._deep_library([base])
        self.store.save_settings({"agent_enabled": True})
        candidates = [self._agent_candidate(22, base + "第一季"), self._agent_candidate(23, "AI给出的错误名字第一季")]
        self._fake_agent(lambda families: self._agent_result(families, candidates))
        def detail(series_id):
            source = movie(series_id, 20, title=base + "第一季" if series_id == "22" else "真正的其他作品第一季")
            return {**source, "content_type": None if series_id == "22" else "real-drama", "source_visible_at": None}
        with patch("hongguo_monitor.fetch_agent_detail", side_effect=detail):
            result = self.scan([movie(1)])
        self.assertEqual(result["updates_count"], 0)
        self.assertEqual(len(self.store.list_agent_reviews()), 2)
        self.assertFalse(self.store.pending_notifications())
        self.assertTrue(any("Tên phim AI" in item["reason"] for item in self.store.list_agent_reviews()))
        self.assertTrue(any("bằng chứng" in item["reason"] for item in self.store.list_agent_reviews()))

    def test_agent_checkpoint_resumes_validation_without_second_inference(self):
        base = "凌霄归来踏遍九天"
        self._deep_library([base])
        self.store.save_settings({"agent_enabled": True})
        candidate = self._agent_candidate(22, base + "第一季")
        calls, _ = self._fake_agent(lambda families: self._agent_result(families, [candidate]))
        with patch.object(self.store, "_validate_agent_family", side_effect=KeyboardInterrupt("simulated app exit")):
            with self.assertRaises(KeyboardInterrupt):
                self.scan([movie(1)])
        self.assertEqual(len(calls), 1)
        detail = {**movie(22, 20, title=base + "第一季"), "source_visible_at": None}
        with patch("hongguo_monitor.fetch_agent_detail", return_value=detail):
            result = self.scan([movie(1)])
        self.assertEqual(len(calls), 1)
        self.assertEqual(result["updates_count"], 1)
        self.assertEqual(result["agent_status"]["checked"], 1)

    def test_agent_requires_observed_web_search_and_persists_uncertain_cache(self):
        base = "凌霄归来踏遍九天"
        self._deep_library([base])
        self.store.save_settings({"agent_enabled": True})
        candidate = self._agent_candidate(22, base + "第一季")
        calls, _ = self._fake_agent(lambda families: self._agent_result(families, [candidate]), web_search=False)
        detail = {**movie(22, 20, title=base + "第一季"), "source_visible_at": None}
        with patch("hongguo_monitor.fetch_agent_detail", return_value=detail):
            result = self.scan([movie(1)])
        self.assertEqual(result["updates_count"], 0)
        self.assertEqual(result["agent_status"]["partial"], 1)
        second = self.scan([movie(1)])
        self.assertEqual(len(calls), 1)
        self.assertEqual(second["agent_status"]["partial"], 1)
        self.assertFalse(second["agent_status"]["coverage_complete"])

    def test_imported_uncertain_agent_result_uses_official_facts_without_new_inference(self):
        base = "凌霄归来踏遍九天"
        self._deep_library([base])
        family = self.store._agent_families()[0]
        candidate = self._agent_candidate(22, base + "第一季")
        response = {"backend": "codex-chatgpt", "web_search_used": True, "coverage_complete": False,
                    "families": self._agent_result([family], [candidate], status="uncertain")}
        detail = {**movie(22, 20, title=base + "第一季"), "source_visible_at": None}
        with patch("hongguo_monitor.fetch_agent_detail", return_value=detail) as fetch:
            result = self.store.ingest_agent_result(response)
            repeated = self.store.ingest_agent_result(response)
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(result["inference_calls"], 0)
        self.assertEqual(result["updates_count"], 1)
        self.assertEqual(result["agent_status"]["verified_candidates"], 1)
        self.assertEqual(result["agent_status"]["uncertain_count"], 1)
        self.assertFalse(result["agent_status"]["coverage_complete"])
        self.assertEqual(repeated["updates_count"], 0)
        self.assertEqual(len(self.store.pending_notifications()), 1)

    def test_chat_schedule_ingest_validates_sources_without_agent_client(self):
        base = "凌霄归来踏遍九天"
        self._deep_library([base])
        family = self.store._agent_families()[0]
        candidate = self._agent_candidate(22, base + "第一季")
        response = {"backend": "chat-schedule", "web_search_used": True, "coverage_complete": False,
                    "families": self._agent_result([family], [candidate])}
        detail = {**movie(22, 20, title=base + "第一季"), "source_visible_at": None}
        with patch.dict("sys.modules", {"hongguo_agent": None}), patch("hongguo_monitor.fetch_agent_detail", return_value=detail) as fetch:
            result = self.store.ingest_agent_result(response)
            self.assertEqual(result["updates_count"], 1)
            self.assertEqual(result["inference_calls"], 0)
            self.assertEqual(result["agent_status"]["backend"], "chat-schedule")
            self.assertEqual(self.store.metadata()["agent_status"]["backend"], "chat-schedule")
            self.assertEqual(fetch.call_count, 1)
            with self.assertRaises(ValueError):
                self.store.ingest_agent_result({**response, "backend": "unsupported-provider"})
            self.assertEqual(fetch.call_count, 1)

    def test_agent_category_proof_is_fetched_instead_of_trusting_model_genre(self):
        base = "凌霄归来踏遍九天"
        self._deep_library([base])
        self.store.save_settings({"agent_enabled": True})
        candidate = self._agent_candidate(22, base + "第二季", relation="new_season", season=2,
                                          source_urls=["https://hongguoduanju.com/category/real-drama?page=1"])
        self._fake_agent(lambda families: self._agent_result(families, [candidate]))
        detail = {**movie(22, 20, title=base + "第二季"), "content_type": None, "source_visible_at": None}
        proof = {"movies": [movie(22, 20, title=base + "第二季")]}
        with patch("hongguo_monitor.fetch_agent_detail", return_value=detail), patch("hongguo_monitor.fetch_catalogue_page", return_value=proof) as fetch_proof:
            result = self.scan([movie(1)])
        fetch_proof.assert_called_once_with(1, "real-drama")
        self.assertEqual(result["updates_count"], 1)
        self.assertEqual(result["updates"][0]["kind"], "new_season")
        self.assertEqual(result["updates"][0]["source_season"], 2)
        self.assertFalse(self.store.list_agent_reviews())

    def test_manual_alias_new_season_approval_preserves_lower_season_folder_link(self):
        base = "凌霄归来踏遍九天"
        self._deep_library([base])
        self.store.save_settings({"agent_enabled": True})
        alias = "剑仙归来横扫太虚第二季"
        candidate = self._agent_candidate(22, alias, relation="new_season", season=2)
        self._fake_agent(lambda families: self._agent_result(families, [candidate]))
        detail = {**movie(22, 20, title=alias), "source_visible_at": None}
        with patch("hongguo_monitor.fetch_agent_detail", return_value=detail):
            self.scan([movie(1)])
            review = self.store.list_agent_reviews()[0]
            approved = self.store.approve_agent_review(review["review_id"], "real-drama")
        self.assertEqual(approved["updates_count"], 1)
        self.assertEqual(approved["updates"][0]["kind"], "new_season")
        self.assertEqual(approved["linked_folders"], 0)
        self.assertIsNone(self.store.watch_details()["entries"][0]["series_id"])
        self.assertEqual(self.store._agent_families()[0]["known_sources"][0]["series_id"], "22")

    def test_agent_runtime_quota_error_has_nonretry_quota_status(self):
        class AgentQuotaError(RuntimeError):
            pass
        self._deep_library(["凌霄归来踏遍九天"])
        self.store.save_settings({"agent_enabled": True})
        def exhausted(families):
            raise AgentQuotaError("subscription usage limit reached")
        calls, _ = self._fake_agent(exhausted)
        result = self.scan([movie(1)])
        self.assertEqual(len(calls), 1)
        self.assertTrue(result["agent_status"]["quota_limited"])
        self.assertFalse(result["agent_status"]["network_error"])
        self.assertEqual(result["updates_count"], 0)

    def test_notification_failure_keeps_outbox_for_retry(self):
        self.scan([movie(1)])
        self.scan([movie(1), movie(2)])
        attempts = []
        def failing_sender(movies):
            attempts.append([item["series_id"] for item in movies])
            raise OSError("Windows notification unavailable")
        with self.assertRaises(OSError):
            self.store.notify_pending(failing_sender)
        self.assertEqual([item["series_id"] for item in self.store.pending_notifications()], ["2"])
        self.assertEqual(self.store.notify_pending(lambda movies: attempts.append([item["series_id"] for item in movies])), 1)
        self.assertEqual(attempts, [["2"], ["2"]])
        self.assertFalse(self.store.pending_notifications())
        self.assertEqual(self.store.notify_pending(lambda movies: self.fail("Already acknowledged batch was sent again")), 0)

    def test_concurrent_notification_senders_send_only_once(self):
        self.scan([movie(1)])
        self.scan([movie(1), movie(2)])
        entered = threading.Event()
        release = threading.Event()
        sent = []
        results = []
        errors = []
        def slow_sender(movies):
            sent.append([item["series_id"] for item in movies])
            entered.set()
            release.wait(4)
        def send_first():
            try:
                results.append(self.store.notify_pending(slow_sender))
            except Exception as exc:
                errors.append(exc)
        thread = threading.Thread(target=send_first)
        thread.start()
        self.assertTrue(entered.wait(2))
        try:
            second_store = MovieStore(Path(self.temp.name))
            self.assertEqual(second_store.notify_pending(lambda movies: self.fail("Second sender entered locked batch")), 0)
        finally:
            release.set()
            thread.join(4)
        self.assertFalse(thread.is_alive())
        self.assertFalse(errors)
        self.assertEqual(sent, [["2"]])
        self.assertEqual(results, [1])
        self.assertFalse(self.store.pending_notifications())


class ParserTests(unittest.TestCase):
    def test_agent_detail_does_not_invent_genre_and_requires_canonical_id(self):
        raw = {"series_id": "1234", "series_name": "Current official title", "episode_cnt": 20,
               "series_cover": "", "series_intro": "", "tags": ["玄幻"]}
        html = "_ROUTER_DATA=" + json.dumps({"loaderData": {"detail_page": {"isSuccess": True, "seriesDetail": raw}}})
        parsed = parse_agent_detail(html, "1234")
        self.assertIsNone(parsed["content_type"])
        self.assertEqual(parsed["episode_count"], 20)
        with self.assertRaises(MonitorError):
            parse_agent_detail(html, "4321")
    def test_watched_detail_requires_matching_id_type_and_positive_episode_count(self):
        known = movie(1, content_type="comic-drama")
        def detail(**overrides):
            raw = {"series_id": "1", "series_name": "Watched title", "episode_cnt": 20,
                   "series_cover": "https://example.com/a.jpg", "series_intro": "", "tags": []}
            raw.update(overrides)
            return "_ROUTER_DATA = " + json.dumps({"loaderData": {"detail_page": {"isSuccess": True, "seriesDetail": raw}}})
        parsed = parse_watched_movie(detail(), known)
        self.assertEqual(parsed["content_type"], "comic-drama")
        self.assertEqual(parsed["episode_count"], 20)
        for invalid in ({"series_id": "2"}, {"content_type": "real-drama"}, {"episode_cnt": 0}, {"episode_cnt": "20"}):
            with self.assertRaises(MonitorError):
                parse_watched_movie(detail(**invalid), known)

    def test_source_visible_date_validates_matching_id_and_numeric_string(self):
        def detail(value, series_id="1234"):
            return "_ROUTER_DATA = " + json.dumps({"loaderData": {"detail_page": {"seriesDetail": {
                "series_id": series_id, "first_visible_time": value}}}}) + "; otherJavascript();"
        self.assertEqual(parse_source_visible_at(detail("1792166640"), "1234"), "2026-10-16T16:04:00+00:00")
        self.assertIsNone(parse_source_visible_at(detail("0"), "1234"))
        for invalid in ("yesterday", "1", "99999999999", True):
            with self.assertRaises(MonitorError):
                parse_source_visible_at(detail(invalid), "1234")
        with self.assertRaises(MonitorError):
            parse_source_visible_at(detail("1792166640", "4321"), "1234")

    def html(self, **overrides):
        data = {"isSuccess": True, "categoryRoute": {"contentType": "real-drama"},
                "pagination": {"total": 1, "pageNum": 1, "pageSize": 24, "totalPages": 1},
                "recommendList": [{"series_id": "1234", "series_name": "Test", "tags": ["Drama"],
                                   "episode_cnt": 12, "series_cover": "https://example.com/a.jpg", "series_intro": "Intro"}]}
        data.update(overrides)
        return "<script>_ROUTER_DATA = " + json.dumps({"loaderData": {"category_$": data}}) + "; otherJavascript();</script>"

    def test_trailing_javascript_and_id_are_parsed(self):
        self.assertEqual(parse_catalogue_page(self.html(), 1)["movies"][0]["series_id"], "1234")

    def test_wrong_category_wrong_page_challenge_and_incomplete_rejected(self):
        with self.assertRaises(MonitorError):
            parse_catalogue_page(self.html(categoryRoute={"contentType": "ai-drama"}), 1)
        with self.assertRaises(MonitorError):
            parse_catalogue_page(self.html(), 2)
        with self.assertRaises(MonitorError):
            parse_catalogue_page("<html>Please verify</html>", 1)
        with self.assertRaises(CatalogueChanged):
            parse_catalogue_page(self.html(recommendList=[]), 1)

    def test_one_upstream_hidden_slot_is_allowed_but_multiple_missing_rejected(self):
        raw = {"series_id": "1234", "series_name": "Test", "tags": [], "episode_cnt": 12}
        parsed = parse_catalogue_page(self.html(
            pagination={"total": 2, "pageNum": 1, "pageSize": 24, "totalPages": 1}, recommendList=[raw]), 1)
        self.assertEqual(len(parsed["movies"]), 1)
        self.assertIn("1/2", parsed["warnings"][0])
        with self.assertRaisesRegex(CatalogueChanged, "dự kiến 3 phim, thực nhận 1"):
            parse_catalogue_page(self.html(
                pagination={"total": 3, "pageNum": 1, "pageSize": 24, "totalPages": 1}, recommendList=[raw]), 1)

    def test_selected_category_is_validated_and_recorded(self):
        html = self.html(categoryRoute={"contentType": "comic-drama"})
        self.assertEqual(parse_catalogue_page(html, 1, "comic-drama")["movies"][0]["content_type"], "comic-drama")
        with self.assertRaises(MonitorError):
            parse_catalogue_page(html, 1, "ai-drama")

    def test_crawl_reads_every_page_and_accepts_bounded_upstream_underfill(self):
        def page(number):
            return {"movies": [movie(1), movie(2)] if number == 1 else [movie(3)],
                    "pagination": {"total": 4, "pageNum": number, "pageSize": 2, "totalPages": 2},
                    "warnings": [] if number == 1 else ["Page 2 has a hidden slot"]}
        with patch("hongguo_monitor.fetch_catalogue_page", side_effect=page) as fetch:
            with self.assertLogs("hongguo_monitor", level="WARNING"):
                result = crawl_catalogue()
        self.assertEqual({call.args[0] for call in fetch.call_args_list}, {1, 2})
        self.assertEqual(len(result), 3)
        self.assertEqual(result.advertised_total, 4)
        self.assertIn("3 phim", result.warnings[0])

    def test_crawl_duplicate_ids_and_large_underfill_still_rejected(self):
        duplicate_page = {"movies": [movie(1)], "pagination": {
            "total": 2, "pageNum": 1, "pageSize": 1, "totalPages": 2}, "warnings": []}
        with patch("hongguo_monitor.fetch_catalogue_page", return_value=duplicate_page), patch("hongguo_monitor.time.sleep"):
            with self.assertRaisesRegex(CatalogueChanged, "lặp"):
                crawl_catalogue()
        missing_page = {"movies": [movie(1)], "pagination": {
            "total": 20, "pageNum": 1, "pageSize": 20, "totalPages": 1}, "warnings": []}
        with patch("hongguo_monitor.fetch_catalogue_page", return_value=missing_page), patch("hongguo_monitor.time.sleep"):
            with self.assertRaisesRegex(CatalogueChanged, "sai lệch"):
                crawl_catalogue()


if __name__ == "__main__":
    unittest.main()
