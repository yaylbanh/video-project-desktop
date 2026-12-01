"""Durable season watches never require a current movie folder or a network call."""
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import hongguo_download_library as library
from test_hongguo_download_library import series, SID


class SeasonTrackingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.data = self.root / "data"
        self.base = self.root / "no-movie-folders"
        self.db = library.DownloadLibrary(self.data)

    def tracking(self):
        return library.get_season_tracking(self.data)

    def assign(self, channel="Cáo", sid=SID, title="天道长生第一季"):
        library.set_movie_channel(self.data, channel, series_id=sid, title=title)

    def reserve(self, sid=SID, title="天道长生第一季", request="season-watch-0001"):
        return self.db.reserve(series(sid, title), self.base, request_id=request)

    def test_channel_without_folder_tracks_new_season_with_no_local_inventory(self):
        self.assign()
        watched = self.tracking()
        self.assertEqual(watched["天道长生"], {"season": 1, "channels": ["Cáo"], "series_ids": [SID],
                                             "title": "天道长生", "origins": ["channel"]})
        next_season = library.tracking_for_movie(watched, "7704985117638267018", "天道长生第二季")
        self.assertEqual((next_season["season"], next_season["candidate_season"]), (1, 2))
        self.assertFalse(self.base.exists())
        self.assertFalse(any(key in next_season for key in ("on_local", "folder", "count", "local_episode_count")))

    def test_allocated_history_survives_missing_folder_and_empty_channel(self):
        reserved = self.reserve()
        self.assign()
        self.assign("")
        self.assertFalse(Path(reserved["folder"]).exists())
        watched = self.tracking()["天道长生"]
        self.assertEqual((watched["season"], watched["channels"], watched["origins"]), (1, [], ["download"]))
        self.assertEqual(watched["title"], "天道长生第一季")

    def test_clearing_latest_pending_channel_removes_channel_only_family(self):
        self.assign()
        self.assign("Thùy", "7704985117638267018", "天道长生第二季")
        self.assertEqual(self.tracking()["天道长生"]["season"], 2)
        self.assign("", "7704985117638267018", "天道长生第二季")
        self.assertEqual(self.tracking(), {})

    def test_family_clear_does_not_resurrect_older_provisional_label(self):
        self.assign()
        self.reserve()
        self.assign("")
        target = self.tracking()["天道长生"]
        self.assertEqual(target["channels"], [])
        self.assertEqual(target["origins"], ["download"])

    def test_current_explicit_channel_is_baseline_for_future_season(self):
        self.reserve()
        self.assign("Bản quyền", "7704985117638269018", "天道长生第四季")
        watched = self.tracking()
        self.assertEqual(watched["天道长生"]["season"], 4)
        self.assertEqual(watched["天道长生"]["channels"], ["Bản quyền"])
        self.assertEqual(watched["天道长生"]["origins"], ["channel", "download"])
        self.assertEqual(library.tracking_for_movie(watched, "7704985117638270018", "天道长生第五季")["candidate_season"], 5)

    def test_two_same_season_sids_never_merge_or_inherit_to_unknown_sequel(self):
        remake = "7704985117638266918"
        self.assign()
        self.assign("Thùy", remake)
        watched = self.tracking()
        self.assertNotIn("天道长生", watched)
        self.assertEqual(library.tracking_for_movie(watched, SID, "天道长生第一季")["channels"], ["Cáo"])
        self.assertEqual(library.tracking_for_movie(watched, remake, "天道长生第一季")["channels"], ["Thùy"])
        self.assertIsNone(library.tracking_for_movie(watched, "7704985117638267018", "天道长生第二季"))
        self.reserve()
        self.reserve(remake, request="remake-watch-0002")
        watched = self.tracking()
        self.assertNotIn("天道长生", watched)
        self.assertEqual(library.tracking_for_movie(watched, SID, "title changed")["series_ids"], [SID])

    def test_unknown_same_season_id_and_catalogue_collision_do_not_match(self):
        self.assign()
        watched = self.tracking()
        self.assertIsNone(library.tracking_for_movie(watched, "7704985117638266918", "天道长生第一季"))
        newer = "7704985117638267018"
        self.assertIsNone(library.tracking_for_movie(watched, newer, "天道长生第二季",
                                                   candidate_ids=[newer, "7704985117638268018"]))
        self.assertIsNotNone(library.tracking_for_movie(watched, newer, "天道长生第二季", candidate_ids=[newer, newer]))
        self.assertIsNotNone(library.tracking_for_movie(watched, SID, "天道长生第一季", candidate_ids=[SID, newer]))

    def test_identity_conflicts_explicitly_block_local_only_fallback(self):
        self.assign()
        self.assign("Thùy", "7704985117638266918")
        watched = self.tracking()
        self.assertIsNone(library.tracking_for_movie(watched, "7704985117638267018", "天道长生第二季"))
        self.assertTrue(library.tracking_blocks_movie(watched, "7704985117638267018", "天道长生第二季"))
        self.assertFalse(library.tracking_blocks_movie(watched, SID, "天道长生第一季"))
        self.assertFalse(library.tracking_blocks_movie(watched, "7704985117638268018", "完全独立电影第二季"))

    def test_known_second_season_other_id_blocks_local_first_season_fallback(self):
        self.assign("Cáo", SID, "天道长生第二季")
        watched = self.tracking()
        other = "7704985117638267018"
        self.assertIsNone(library.tracking_for_movie(watched, other, "天道长生第二季"))
        self.assertTrue(library.tracking_blocks_movie(watched, other, "天道长生第二季"))
        self.assertFalse(library.tracking_blocks_movie(watched, other, "天道长生第三季"))

    def test_audited_alias_and_semantic_suffix_resolve_without_global_word_removal(self):
        canonical = "技能一块钱一级，请叫我SSS法神"
        alias = "技能一块钱升一级，请叫我SSS法神"
        key, alias_key = (library.parse_title(value)["base_title"] for value in (canonical, alias))
        self.db.import_legacy([{"folder": str(self.base / "356 first"), "title": canonical,
                               "family_key": key, "number": 356, "season": 1, "series_id": SID}])
        with closing(sqlite3.connect(self.data / library.DATABASE)) as connection, connection:
            connection.execute("INSERT INTO family_aliases VALUES (?,?)", (alias_key, key))
        watched = self.tracking()
        target = library.tracking_for_movie(watched, "7704985117638267018", alias + "３")
        self.assertEqual((target["family_key"], target["candidate_season"]), (key, 3))
        target = library.tracking_for_movie(watched, "7704985117638267018", canonical + "第二季：星空大战篇")
        self.assertEqual(target["candidate_season"], 2)
        self.assertIsNone(library.tracking_for_movie(watched, "7704985117638267018", "技能一元钱一级，请叫我SSS法神第二季"))

    def test_shadowing_alias_does_not_merge_independent_allocated_family(self):
        self.reserve(title="天道长生第一季")
        self.reserve("7704985117638267018", "天道长生传第一季", "alias-shadow-0001")
        with closing(sqlite3.connect(self.data / library.DATABASE)) as connection, connection:
            connection.execute("INSERT INTO family_aliases VALUES ('天道长生传','天道长生')")
        watched = self.tracking()
        target = library.tracking_for_movie(watched, "7704985117638268018", "天道长生传第二季")
        self.assertEqual(target["family_key"], "天道长生传")
        self.assertEqual(target["series_ids"], ["7704985117638267018"])

    def test_legacy_folder_never_needs_to_exist_or_be_scanned(self):
        folder = self.base / "500 missing movie"
        self.db.import_legacy([{"folder": str(folder), "title": "星河仙路第三季",
                               "number": 500, "season": 3, "series_id": SID}])
        original_exists, original_is_dir = Path.exists, Path.is_dir
        def checked_exists(path):
            if path == folder or path == self.base:
                raise AssertionError("watch lookup touched movie folder")
            return original_exists(path)
        def checked_is_dir(path):
            if path == folder or path == self.base:
                raise AssertionError("watch lookup inspected movie folder")
            return original_is_dir(path)
        with patch.object(Path, "exists", checked_exists), patch.object(Path, "is_dir", checked_is_dir):
            watched = self.tracking()
        self.assertEqual(watched["星河仙路"]["season"], 3)
        self.assertEqual(watched["星河仙路"]["origins"], ["download"])

    def test_read_only_missing_database_cache_copy_and_invalidation(self):
        missing = self.root / "does-not-exist"
        self.assertEqual(library.get_season_tracking(missing), {})
        self.assertFalse(missing.exists())
        self.assign()
        watched = self.tracking()
        watched["天道长生"]["channels"].append("caller mutation")
        watched._known.clear()
        with patch.object(library.sqlite3, "connect", side_effect=AssertionError("cached read queried SQLite")):
            cached = self.tracking()
            self.assertEqual(cached["天道长生"]["channels"], ["Cáo"])
            self.assertIsNone(library.tracking_for_movie(cached, "7704985117638266918", "天道长生第一季"))
        self.assign("Phúc")
        self.assertEqual(self.tracking()["天道长生"]["channels"], ["Phúc"])

    def test_plain_catalogue_and_channel_name_choices_are_not_watched(self):
        with closing(sqlite3.connect(self.data / library.DATABASE)) as connection, connection:
            connection.execute("INSERT INTO channel_names VALUES ('Cáo')")
        self.assertEqual(self.tracking(), {})
        self.assertIsNone(library.tracking_for_movie(self.tracking(), SID, "天道长生第一季"))

    def test_marker_mismatch_surfaces_error_without_repairing_database(self):
        self.assign()
        self.tracking()
        marker = self.data / library.MARKER
        marker.write_text("different-library", encoding="ascii")
        before = (self.data / library.DATABASE).read_bytes()
        with self.assertRaises(library.LibraryError):
            self.tracking()
        self.assertEqual((self.data / library.DATABASE).read_bytes(), before)
        self.assertEqual(marker.read_text(), "different-library")


if __name__ == "__main__":
    unittest.main()
