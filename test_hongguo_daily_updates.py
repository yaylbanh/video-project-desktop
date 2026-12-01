"""Direct source refreshes and actual local episode comparison (offline fixtures)."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock

import hongguo_daily
from hongguo_download_state import cleanup_completed
from hongguo_daily import DailyStore
from hongguo_watch import parse_title


NOW = datetime.now(timezone.utc).replace(microsecond=0)
TITLE = "天赋万古无双，只手横推三千帝！"


def movie(sid="1234567890123", title=TITLE, count=5, **extra):
    return {"series_id": sid, "title": title, "content_type": "comic-drama", "type_sure": True,
            "episode_count": count, "visible_at": NOW.isoformat(), "tags": ["玄幻"],
            "intro": "简介", "cover_url": "", "width": 16, "height": 9, **extra}


class DailyUpdatesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.library = self.root / "library"
        self.library.mkdir()
        self.store = DailyStore(self.root / "data", library_root=lambda: self.library)

    def tearDown(self):
        self.temp.cleanup()

    def folder(self, title=TITLE, metadata_count=None):
        folder = self.library / title
        folder.mkdir()
        if metadata_count is not None:
            metadata_title = parse_title(title, folder=True)["title"]
            (folder / "简介.txt").write_text(f"剧名：{metadata_title}\n总集数：{metadata_count}\n简介：剧情", encoding="utf-8")
        return folder

    @staticmethod
    def videos(folder, *names):
        for name in names:
            (folder / name).write_bytes(b"completed-fixture")

    def row(self):
        return self.store.list_titles(include_unknown=True)[0]

    def test_stats_refresh_scope_uses_local_release_boundaries_before_all_view_filters(self):
        local_zone = timezone(timedelta(hours=7))
        first_day = (NOW - timedelta(days=7)).date()
        last_day = first_day + timedelta(days=1)
        start = datetime.combine(first_day, datetime.min.time(), tzinfo=local_zone)
        end = datetime.combine(last_day + timedelta(days=1), datetime.min.time(), tzinfo=local_zone)
        fixtures = [
            movie("11", visible_at=(start - timedelta(seconds=1)).isoformat()),
            movie("12", count=20, collects=80, visible_at=start.isoformat()),
            movie("13", content_type="ai-drama", visible_at=(end - timedelta(seconds=1)).isoformat()),
            movie("14", visible_at=end.isoformat()),
            movie("15", visible_at=None),
            movie("16", visible_at=(start + timedelta(hours=1)).isoformat()),
            movie("17", count=5, collects=None, tags=["爱情"], visible_at=(start + timedelta(hours=2)).isoformat()),
        ]
        self.store.save_app(fixtures)
        self.store.exclude(["17"])
        self.store.set_meta("ui", {"over_80_episodes": True, "over_100_collects": True,
                                   "excluded_genres": ["爱情"], "genre": "仙侠"})
        with self.store._connection() as db:
            db.execute("UPDATE series SET content_type='real-drama' WHERE series_id='16'")
            before = {table: [tuple(row) for row in db.execute(f"SELECT * FROM {table} ORDER BY 1")]
                      for table in ("series", "excluded", "meta")}

        class LocalDatetime(datetime):
            @classmethod
            def combine(cls, day, value, *args, **kwargs):
                return super().combine(day, value, tzinfo=local_zone)

        connect = sqlite3.connect
        with mock.patch.object(hongguo_daily, "datetime", LocalDatetime), \
                mock.patch.object(self.store, "local_series", side_effect=AssertionError("must not walk folders")), \
                mock.patch.object(self.store, "_connection", side_effect=AssertionError("read-only connection required")), \
                mock.patch.object(hongguo_daily.sqlite3, "connect", wraps=connect) as opened:
            self.assertEqual(self.store.stats_refresh_ids(first_day, last_day), ["12", "17", "13"])
            self.assertEqual(self.store.stats_refresh_ids(first_day, first_day), ["12", "17"])
            self.assertEqual(self.store.stats_refresh_ids(last_day, first_day), [])
            self.assertEqual(opened.call_count, 2)
            self.assertTrue(all(call.args[0].endswith("?mode=ro") and call.kwargs["uri"]
                                for call in opened.call_args_list))
        with self.store._connection() as db:
            after = {table: [tuple(row) for row in db.execute(f"SELECT * FROM {table} ORDER BY 1")]
                     for table in before}
        self.assertEqual(after, before)

    def test_partial_stats_refresh_reveals_newly_eligible_films_without_erasing_known_data(self):
        self.store.save_app([movie("21", count=81, collects=80, score=8.5, plays=900),
                             movie("22", count=81, collects=80, score=8.5, plays=900)])
        self.store.mark_seen(["21", "22"])
        self.store.exclude(["21"])
        with self.store._connection() as db:
            before = {row["series_id"]: dict(row) for row in db.execute("SELECT * FROM series")}
            decisions = {table: [tuple(row) for row in db.execute(f"SELECT * FROM {table} ORDER BY 1")]
                         for table in ("seen", "excluded")}
        with mock.patch.object(self.store, "local_series", return_value={}):
            self.assertEqual(self.store.list_titles(over_100_collects=True), [])
            updates = [{"series_id": sid, "collects": 150, "score": None, "plays": None,
                        "episode_count": None, "visible_at": None, "first_visible_time": None,
                        "title": None, "tags": None} for sid in ("21", "22")]
            self.assertEqual(self.store.save_app_updates(updates), 2)
            visible = self.store.list_titles(over_80_episodes=True, over_100_collects=True)
            self.assertEqual([row["series_id"] for row in visible], ["22"])
            self.assertEqual([row["series_id"] for row in self.store.list_titles(
                only_excluded=True, over_100_collects=True)], ["21"])
            self.assertEqual(self.store.save_app_updates([{"series_id": "22", "collects": None},
                                                         {"series_id": "unknown", "collects": 999}]), 1)
        with self.store._connection() as db:
            after = {row["series_id"]: dict(row) for row in db.execute("SELECT * FROM series")}
            for sid in before:
                self.assertEqual(after[sid]["collects"], 150)
                for key in ("visible_at", "first_found", "episode_updated_at", "episode_count", "score", "plays",
                            "content_type", "title", "tags_json", "cover_url", "intro"):
                    self.assertEqual(after[sid][key], before[sid][key], (sid, key))
            self.assertEqual(set(after), set(before))
            for table, expected in decisions.items():
                self.assertEqual([tuple(row) for row in db.execute(f"SELECT * FROM {table} ORDER BY 1")], expected)

    def test_count_unique_finished_numbers_not_max_or_subtitle_count(self):
        folder = self.folder(metadata_count=1000)
        self.videos(folder, "01.mp4", "03.MKV", "3.mp4", "Tap-0012-1080p.mp4", "第15集.mp4",
                    "016.srt", "17.mp4.part", "trailer.mp4")
        (folder / "20.mp4").touch()
        self.store.save_app([movie(count=20)])
        row = self.row()
        self.assertEqual((row["local_episode_count"], row["additional_episodes"], row["local_count_origin"]), (4, 16, "files"))
        self.assertEqual(row["update_kind"], "more_episodes")
        self.assertFalse(row["new_season"])

    def test_same_season_only_and_separate_highest_season(self):
        one = self.folder(TITLE + "第一季")
        third = self.folder(TITLE + "第三季")
        self.videos(one, "01.mp4", "02.mp4")
        self.videos(third, "01.mp4")
        self.store.save_app([movie("11", TITLE + "第一季", 3), movie("12", TITLE + "第二季", 5),
                             movie("13", TITLE + "第三季", 2), movie("14", TITLE + "第四季", 2)])
        rows = {row["series_id"]: row for row in self.store.list_titles()}
        self.assertEqual(rows["11"]["additional_episodes"], 1)
        self.assertEqual(rows["11"]["local_folder_path"], str(one.resolve()))
        self.assertFalse(rows["12"]["on_local"])
        self.assertEqual(rows["12"]["update_kind"], "")
        self.assertEqual(rows["13"]["local_episode_count"], 1)
        self.assertEqual(rows["13"]["local_folder_path"], str(third.resolve()))
        self.assertEqual(rows["14"]["update_kind"], "new_season")
        self.assertIsNone(rows["14"]["local_folder_path"])
        self.assertEqual(set(self.store.local_refresh_ids()), {"11", "13"})

    def test_no_identifiable_files_uses_recorded_metadata_and_labels_it(self):
        folder = self.folder(metadata_count=880)
        self.videos(folder, "1-880-merged.mp4", "001.srt")
        self.store.save_app([movie(count=1000)])
        row = self.row()
        self.assertEqual((row["local_episode_count"], row["additional_episodes"], row["local_count_origin"]), (880, 120, "metadata"))

    def test_processed_legacy_metadata_keeps_baseline_when_new_tail_files_arrive(self):
        folder = self.folder(metadata_count=880)
        self.videos(folder, "1-880-merged.mp4", "881.mp4", "883.mp4", "883.mkv")
        self.store.save_app([movie(count=900)])
        row = self.row()
        self.assertEqual((row["local_episode_count"], row["additional_episodes"], row["local_count_origin"]),
                         (882, 18, "metadata"))
        self.assertEqual(row["update_kind"], "more_episodes")
        # Adding the app's manifest must retain an explicitly preserved legacy intro.
        (folder / ".hongguo-series.json").write_text(json.dumps(
            {"version": 1, "series_id": "1234567890123", "preserved_assets": ["简介.txt"]}), encoding="utf-8")
        self.store.forget_local()
        self.assertEqual((self.row()["local_episode_count"], self.row()["local_count_origin"]), (882, "metadata"))

    def test_any_number_inside_legacy_baseline_uses_actual_files_only(self):
        folder = self.folder(metadata_count=1000)
        self.videos(folder, "01.mp4", "03.mp4", "1001.mp4")
        self.store.save_app([movie(count=1002)])
        self.assertEqual((self.row()["local_episode_count"], self.row()["local_count_origin"]), (3, "files"))
        (folder / "1001.mp4").unlink()
        self.store.forget_local()
        self.assertEqual((self.row()["local_episode_count"], self.row()["local_count_origin"]), (2, "files"))

    def test_managed_source_catalogue_is_never_a_legacy_baseline(self):
        folder = self.folder(metadata_count=900)
        manifest_path = folder / ".hongguo-series.json"
        manifest_path.write_text(json.dumps({"version": 1, "series_id": "1234567890123",
                                             "managed_assets": {"简介.txt": "managed"},
                                             "preserved_assets": []}), encoding="utf-8")
        self.store.save_app([movie(count=902)])
        for number in (881, 901):
            self.videos(folder, f"{number}.mp4")
            self.store.forget_local()
            row = self.row()
            self.assertEqual((row["local_episode_count"], row["local_count_origin"]), (1, "files"))
            (folder / f"{number}.mp4").unlink()
        # A malformed or untrusted manifest cannot enable metadata adoption.
        manifest_path.write_text('{"preserved_assets": ["简介.txt"]}', encoding="utf-8")
        self.videos(folder, "901.mp4")
        self.store.forget_local()
        self.assertEqual((self.row()["local_episode_count"], self.row()["local_count_origin"]), (1, "files"))

    def test_empty_and_downloader_catalogue_metadata_are_unknown_not_zero(self):
        folder = self.folder(metadata_count=695)
        (folder / ".hongguo-series.json").write_text(json.dumps({"version": 1, "series_id": "1234567890123"}))
        self.store.save_app([movie(count=695)])
        row = self.row()
        self.assertIsNone(row["local_episode_count"])
        self.assertEqual((row["additional_episodes"], row["local_count_origin"], row["update_kind"]), (0, "unknown", ""))
        (folder / "简介.txt").unlink()
        (folder / ".hongguo-series.json").unlink()
        self.store.forget_local()
        self.assertIsNone(self.row()["local_episode_count"])

    def test_archived_identity_retains_legacy_baseline_and_does_not_adopt_generated_total(self):
        folder = self.folder(metadata_count=3)
        manifest = folder / ".hongguo-series.json"
        manifest.write_text(json.dumps({"version": 1, "series_id": "1234567890123", "preserved_assets": ["简介.txt"]}))
        self.videos(folder, "04.mp4")
        self.store.save_app([movie(count=6)])
        with mock.patch("hongguo_download_state.state_storage_root", return_value=self.root / "app-state"):
            self.assertFalse(cleanup_completed(folder, [])["errors"])
            self.assertFalse(manifest.exists())
            self.store.forget_local()
            row = self.row()
            self.assertEqual((row["local_episode_count"], row["local_count_origin"]), (4, "metadata"))

    def test_multiple_same_season_copies_deduplicate_episode_numbers(self):
        first = self.folder("1 " + TITLE)
        second = self.folder("2 " + TITLE)
        self.videos(first, "01.mp4", "03.mp4")
        self.videos(second, "01.mkv", "02.mp4")
        self.store.save_app([movie(count=4)])
        self.assertEqual(self.row()["local_episode_count"], 3)

    def test_multiple_processed_folders_use_max_recorded_total_not_sum(self):
        self.folder("432 " + TITLE + "第七季", metadata_count=880)
        best = self.folder("447 " + TITLE + "第七季", metadata_count=1000)
        self.store.save_app([movie(title=TITLE + "第七季", count=1020)])
        row = self.row()
        self.assertEqual((row["local_episode_count"], row["additional_episodes"]), (1000, 20))
        self.assertEqual(row["local_folder_path"], str(best.resolve()))

    def test_old_snapshot_without_absolute_path_does_not_invent_a_download_folder(self):
        for supplied in (None, TITLE):
            grouped = DailyStore._group_local([{"base_title": parse_title(TITLE)["base_title"], "season": 1,
                                               "folder_name": TITLE, "folder_path": supplied}])
            row = movie()
            DailyStore._mark_local(row, grouped)
            self.assertTrue(row["on_local"])
            self.assertIsNone(row["local_folder_path"])

    def test_processed_copy_is_not_erased_by_another_partial_download_copy(self):
        self.folder("432 " + TITLE, metadata_count=880)
        partial = self.folder("447 " + TITLE, metadata_count=1000)
        self.videos(partial, "01.mp4", "03.mp4")
        self.store.save_app([movie(count=1000)])
        row = self.row()
        self.assertEqual((row["local_episode_count"], row["additional_episodes"], row["local_count_origin"]), (880, 120, "metadata"))

    def test_episode_arrival_invalidates_folder_inventory_without_root_change(self):
        folder = self.folder()
        self.videos(folder, "01.mp4")
        self.store.save_app([movie(count=3)])
        self.assertEqual(self.row()["local_episode_count"], 1)
        self.videos(folder, "03.mp4")
        self.assertEqual(self.row()["local_episode_count"], 2)

    def test_metadata_selected_immediate_subfolder_counts_finished_episodes(self):
        folder = self.folder()
        nested = folder / "su-original"
        nested.mkdir()
        (nested / "简介.txt").write_text(f"剧名：{TITLE}\n总集数：100", encoding="utf-8")
        self.videos(nested, "01.mp4", "04.mp4")
        self.store.save_app([movie(count=5)])
        self.assertEqual((self.row()["local_episode_count"], self.row()["additional_episodes"]), (2, 3))

    def test_managed_nested_source_catalogue_is_not_a_downloaded_count(self):
        folder = self.folder()
        nested = folder / "su-original"
        nested.mkdir()
        (nested / "简介.txt").write_text(f"剧名：{TITLE}\n总集数：6", encoding="utf-8")
        (nested / ".hongguo-series.json").write_text(json.dumps(
            {"version": 1, "series_id": "1234567890123", "preserved_assets": []}), encoding="utf-8")
        self.store.save_app([movie(count=6)])
        self.assertIsNone(self.row()["local_episode_count"])
        self.assertEqual(self.row()["local_count_origin"], "unknown")

    def test_preserved_nested_legacy_intro_adds_tail_files_from_both_levels(self):
        folder = self.folder()
        nested = folder / "su-original"
        nested.mkdir()
        (nested / "简介.txt").write_text(f"剧名：{TITLE}\n总集数：3", encoding="utf-8")
        (nested / ".hongguo-series.json").write_text(json.dumps(
            {"version": 1, "series_id": "1234567890123", "preserved_assets": ["简介.txt"]}), encoding="utf-8")
        self.videos(nested, "1-3-merged.mp4", "04.mp4")
        self.store.save_app([movie(count=6)])
        self.assertEqual((self.row()["local_episode_count"], self.row()["local_count_origin"]), (4, "metadata"))
        self.videos(folder, "05.mp4")
        self.store.forget_local()
        self.assertEqual((self.row()["local_episode_count"], self.row()["local_count_origin"]), (5, "metadata"))

    def test_authoritative_date_refresh_preserves_manual_exclusion_seen_and_first_found(self):
        old = NOW - timedelta(days=3)
        new = NOW - timedelta(days=1)
        self.store.save_hg([movie(visible_at=old.isoformat())])
        original = self.row()["first_found"]
        self.store.mark_seen(["1234567890123"])
        self.store.exclude(["1234567890123"])
        self.assertEqual(self.store.save_app([movie(first_visible_time=int(new.timestamp()), count=8)]), 0)
        row = self.store.list_titles(only_excluded=True)[0]
        self.assertEqual(row["visible_at"], new.isoformat())
        self.assertEqual((row["source"], row["first_found"], row["excluded_reason"], row["episode_count"]),
                         ("official-app", original, "manual", 8))
        self.assertFalse(row["seen"])
        self.assertEqual(self.store.excluded_counts(), {"manual": 1})

    def test_invalid_premiere_or_unknown_update_cannot_replace_known_date(self):
        self.store.save_hg([movie()])
        for invalid in [0, -1, True, "oops", int((NOW + timedelta(days=30)).timestamp())]:
            self.assertEqual(self.store.save_app_updates([{"series_id": "1234567890123", "first_visible_time": invalid,
                                                         "episode_count": 6}]), 1)
            self.assertEqual(self.row()["visible_at"], NOW.isoformat())
        self.assertEqual(self.store.save_app_updates([{"series_id": "unknown", "episode_count": 90}]), 0)
        self.assertEqual(len(self.store.list_titles()), 1)

    def test_seen_same_season_update_resurfaces_only_when_remote_count_increases(self):
        folder = self.folder()
        self.videos(folder, "01.mp4")
        yesterday = (NOW - timedelta(days=1)).isoformat()
        with mock.patch.object(hongguo_daily, "_now", return_value=yesterday):
            self.store.save_app([movie(count=5)])
        self.store.mark_seen(["1234567890123"])
        self.assertEqual(self.store.new_seasons(), [])
        self.store.save_app_updates([{"series_id": "1234567890123", "episode_count": 5}])
        self.assertEqual(self.store.new_seasons(since=NOW), [])
        with mock.patch.object(hongguo_daily, "_now", return_value=NOW.isoformat()):
            self.store.save_app_updates([{"series_id": "1234567890123", "episode_count": 6}])
        rows = self.store.new_seasons(since=NOW)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["update_kind"], rows[0]["additional_episodes"]), ("more_episodes", 5))
        self.store.mark_seen(["1234567890123"])
        self.assertEqual(self.store.new_seasons(), [])

    def test_old_seen_schema_migrates_to_current_count_without_losing_decision(self):
        self.store.save_hg([movie(count=5)])
        with sqlite3.connect(self.store.db_path) as db:
            db.execute("DROP TABLE seen")
            db.execute("CREATE TABLE seen(series_id TEXT PRIMARY KEY,seen_at TEXT NOT NULL)")
            db.execute("INSERT INTO seen VALUES (?,?)", ("1234567890123", NOW.isoformat()))
        db.close()
        migrated = DailyStore(self.store.data_dir)
        self.assertTrue(migrated.list_titles()[0]["seen"])
        migrated.save_app_updates([{"series_id": "1234567890123", "episode_count": 6}])
        self.assertFalse(migrated.list_titles()[0]["seen"])


if __name__ == "__main__":
    unittest.main()
