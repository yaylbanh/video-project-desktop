import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from hongguo_monitor import MovieStore, _search_cache_key
from hongguo_watch import match_catalogue, parse_title


TITLE = "全班修仙归来，你们元婴我大乘"
STAMP = "2026-10-27T21:00:00+07:00"


class WatchCleanupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="watch-cleanup-test-")
        self.addCleanup(self.temp.cleanup)
        self.store = MovieStore(Path(self.temp.name) / "data")
        self.store.save_settings({"content_types": ["comic-drama"]})
        self.family = parse_title(TITLE)["base_title"]
        self.a = rf"E:\Library\441.1 {TITLE}第一季"
        self.b = rf"E:\Library\441.2 {TITLE}第二季"
        with self.store._connection() as db:
            db.execute("INSERT INTO movies(series_id,title,cover_url,intro,tags_json,episode_count,first_seen,last_seen,content_type) VALUES(?,?,?,?,?,?,?,?,?)",
                       ("1", TITLE + "第三季", "", "", "[]", 100, STAMP, STAMP, "comic-drama"))
            db.execute("INSERT INTO notification_outbox VALUES(?,?,?)", ("1", STAMP, STAMP))
            db.execute("INSERT INTO watch_episode_state VALUES(?,?,?,?,?)", ("1", 10, 100, 100, STAMP))

    def entry(self, path, season=1, title=None):
        title = title or TITLE + f"第{season}季"
        return {**parse_title(title), "folder_path": str(path), "folder_name": Path(path).name,
                "series_id": None, "episode_count": 10}

    def metadata(self, entries, *, root=r"E:\Library", links=None):
        with self.store._connection() as db:
            self.store._set_meta(db, "watch_root", str(root))
            self.store._set_meta(db, "watch_entries", entries)
            self.store._set_meta(db, "watch_links", links or {})

    def update(self, folders, *, key="event", family=None, titles=None):
        payload = {"title": TITLE + "第三季", "content_type": "comic-drama",
                   "base_title": family or self.family, "local_folders": folders,
                   "local_titles": titles or [f"title{i}" for i in range(len(folders))],
                   "source_season": 3, "local_season": 2}
        with self.store._connection() as db:
            db.execute("INSERT INTO watch_updates VALUES(?,?,?,?,?,?,?)",
                       (key, "new_season", "1", json.dumps(payload, ensure_ascii=False), STAMP, 0, STAMP))

    def reviews_and_caches(self):
        with self.store._connection() as db:
            db.execute("INSERT INTO watch_search_cache(cache_key,query) VALUES(?,?)", (_search_cache_key(self.family, ["comic-drama"]), TITLE))
            db.execute("INSERT INTO watch_agent_cache(cache_key,family_key,query) VALUES(?,?,?)", ("agent", self.family, TITLE))
            for key, family, folders in [("gone", self.family, [self.a]), ("foreign", self.family, [r"D:\Other\old"]),
                                         ("unrelated", "otherfamily", [])]:
                db.execute("INSERT INTO watch_agent_reviews VALUES(?,?,?,?,?,?,?,?)",
                           (key, family, TITLE, json.dumps({"local_folders": folders}), "review", "needs_review", STAMP, STAMP))

    def test_deleted_family_removed_before_resync_without_touching_catalogue_or_dedupe(self):
        self.metadata([self.entry(self.a)], links={self.a: "1"})
        self.update([self.a])
        self.reviews_and_caches()
        # Metadata cleanup must not attempt to inspect or delete local files.
        with patch("pathlib.Path.stat", side_effect=AssertionError("No filesystem access")):
            counts = self.store.remove_deleted_local_folders([self.a])
        self.assertEqual(counts["removed_entries"], 1)
        self.assertEqual(counts["removed_links"], 1)
        self.assertEqual(counts["removed_updates"], 1)
        self.assertEqual(counts["removed_search_cache"], 1)
        self.assertEqual(counts["removed_agent_cache"], 1)
        self.assertEqual(counts["removed_reviews"], 1)
        with self.store._connection() as db:
            meta = self.store._read_meta(db)
            self.assertEqual(meta["watch_entries"], [])
            self.assertEqual(meta["watch_links"], {})
            self.assertEqual(meta["watch_matches"]["matched_families"], 0)
            for table in ["movies", "notification_outbox", "watch_episode_state"]:
                self.assertEqual(db.execute("SELECT count(*) FROM " + table).fetchone()[0], 1)
            self.assertEqual({row[0] for row in db.execute("SELECT review_id FROM watch_agent_reviews")}, {"foreign", "unrelated"})

    def test_partial_delete_filters_paths_titles_and_retains_notification_state(self):
        self.metadata([self.entry(self.a), self.entry(self.b, 2)])
        self.update([self.a, self.b])
        counts = self.store.remove_deleted_local_folders([self.a])
        self.assertEqual(counts["removed_updates"], 0)
        self.assertEqual(counts["updated_updates"], 1)
        with self.store._connection() as db:
            row = db.execute("SELECT * FROM watch_updates").fetchone()
            payload = json.loads(row["payload_json"])
            self.assertEqual(payload["local_folders"], [self.b])
            self.assertEqual(payload["local_titles"], [self.entry(self.b, 2)["title"]])
            self.assertEqual((row["is_new"], row["notified_at"]), (0, STAMP))

    def test_surviving_new_folder_not_in_old_alert_payload_keeps_family_update(self):
        self.metadata([self.entry(self.a), self.entry(self.b, 2)])
        self.update([self.a])
        self.store.remove_deleted_local_folders([self.a])
        self.assertEqual(self.store.list_updates()[0]["local_folders"], [self.b])

    def test_uninitialized_or_other_root_paths_are_not_assumed_deleted(self):
        foreign = r"D:\Other\441.2 family"
        self.update([self.a, foreign])
        self.store.remove_deleted_local_folders([self.a])
        self.assertEqual(self.store.list_updates()[0]["local_folders"], [foreign])
        with self.store._connection() as db:
            self.assertNotIn("watch_entries", self.store._read_meta(db))

    def test_already_gone_recorded_sibling_drops_update_after_current_root_sync(self):
        self.metadata([])
        self.update([self.a, self.b])
        self.assertEqual(self.store.remove_deleted_local_folders([self.a])["removed_updates"], 1)

    def test_unrelated_updates_and_family_caches_survive_partial_cleanup(self):
        self.metadata([self.entry(self.a), self.entry(self.b, 2)])
        self.update([self.a, self.b])
        self.update([r"D:\Unrelated\other"], key="other", family="otherfamily")
        self.reviews_and_caches()
        result = self.store.remove_deleted_local_folders([self.a])
        self.assertEqual(result["removed_search_cache"], 0)
        self.assertEqual(result["removed_agent_cache"], 0)
        self.assertEqual({row["event_key"] for row in self.store.list_updates()}, {"event", "other"})

    def test_windows_separator_and_case_normalization(self):
        self.metadata([self.entry(self.a)], links={self.a: "1"})
        self.update([self.a.replace("\\", "\\\\")])
        result = self.store.remove_deleted_local_folders([self.a.lower().replace("\\", "/")])
        self.assertEqual((result["removed_entries"], result["removed_links"], result["removed_updates"]), (1, 1, 1))

    def test_stale_scan_cannot_reinsert_deleted_family_and_recreated_folder_can_be_watched(self):
        root = (Path(self.temp.name) / "library").resolve()
        root.mkdir()
        folder = root / ("441.1 " + TITLE + "第一季")
        folder.mkdir()
        self.store.sync_local_library(root)
        entries = self.store.watch_details()["entries"]
        movies = self.store.list_movies()
        stale = match_catalogue(entries, movies)
        folder.rmdir()
        self.store.remove_deleted_local_folders([folder])
        with self.store._connection() as db:
            self.assertEqual(self.store._record_watch(db, stale, movies, STAMP), [])
        self.assertEqual(self.store.list_updates(), [])
        folder.mkdir()
        self.store.sync_local_library(root)
        with self.store._connection() as db:
            self.assertEqual(self.store._read_meta(db)["watch_deleted_paths"], [])
            self.assertEqual(len(self.store._record_watch(db, stale, movies, STAMP)), 1)
        self.assertEqual(len(self.store.list_updates()), 1)


if __name__ == "__main__":
    unittest.main()
