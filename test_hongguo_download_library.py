"""Durable numbering/history tests; every DB and folder lives in a temporary directory."""
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from contextlib import closing
import multiprocessing
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import hongguo_download_library as library_module

from hongguo_download_library import (DATABASE, MARKER, DownloadLibrary, LibraryError,
                                      CHANNEL_PRESETS, channel_choices, get_movie_channel, set_movie_channel,
                                      download_folder_name, folder_serial, format_remark, get_download_marks, library_revision, mark_for_movie)


SID = "7704985117638265918"


def series(sid=SID, title="天道长生第一季", count=5, *, id_offset=0):
    return SimpleNamespace(series_id=str(sid), title=title, episode_count=count,
                           episodes=[SimpleNamespace(number=n, video_id=str(int(sid) + id_offset + n))
                                     for n in range(1, count + 1)])


def allocate_in_process(data_dir, base, index):
    library = DownloadLibrary(Path(data_dir))
    movie = series(str(7000000000000000000 + index), f"独立家族{index}第一季")
    return library.reserve(movie, Path(base), request_id=f"process-{index:08d}")


class DownloadLibraryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.data = self.root / "data"
        self.base = self.root / "movies"
        self.base.mkdir()
        self.library = DownloadLibrary(self.data)

    def tearDown(self):
        self.temp.cleanup()

    def reserve(self, movie=None, request="request-0001"):
        return self.library.reserve(movie or series(), self.base, request_id=request)

    def rows(self, sql, params=()):
        with closing(sqlite3.connect(self.data / DATABASE)) as db:
            return db.execute(sql, params).fetchall()

    def test_starts800_families_seasons_and_repeat_runs_have_distinct_stable_numbers(self):
        first = self.reserve()
        repeat = self.reserve(request="request-0002")
        other = self.reserve(series("7704985117638266018", "星河仙路第一季"), "request-0003")
        season2 = self.reserve(series("7704985117638267018", "天道长生第二季"), "request-0004")
        self.assertEqual([r["serial"] for r in (first, repeat, other, season2)],
                         ["800.1", "800.1-2", "801.1", "800.2"])
        self.assertEqual(Path(first["folder"]).name, "800.1 天道长生第一季")
        self.assertEqual(Path(repeat["folder"]).parent, self.base.resolve())
        self.assertFalse(Path(first["folder"]).exists())  # Reservation does not create/adopt media.

    def test_same_task_survives_title_change_restart_and_canonical_path(self):
        original = self.reserve()
        changed = series(title="更名后的电影第九季")
        reopened = DownloadLibrary(self.data)
        resumed = reopened.reserve(changed, self.base / ".", request_id="request-0001")
        self.assertEqual(resumed["serial"], original["serial"])
        self.assertEqual(resumed["folder"], original["folder"])
        repeat = reopened.reserve(changed, self.base, request_id="request-0002")
        self.assertEqual(repeat["serial"], "800.1-2")  # Changed title cannot change assigned family/season.
        with self.assertRaises(LibraryError):
            reopened.reserve(changed, self.root / "different-base", request_id="request-0001")
        with self.assertRaises(LibraryError):
            reopened.reserve(series("7704985117638266018"), self.base, request_id="request-0001")
        self.assertEqual(len(self.rows("SELECT run_id FROM runs")), 2)

    def test_interior_season_arc_joins_only_an_independently_known_exact_family(self):
        first = self.reserve()
        arc2 = self.reserve(series("7704985117638267018", "天道长生第二季·北域篇"), "known-arc-0002")
        arc3 = self.reserve(series("7704985117638268018", "天道长生第三季·升仙篇"), "known-arc-0003")
        self.assertEqual([item["serial"] for item in (first, arc2, arc3)], ["800.1", "800.2", "800.3"])
        unknown2 = self.reserve(series("7704985117638269018", "陌生传奇第二季·北域篇"), "unknown-arc-02")
        unknown3 = self.reserve(series("7704985117638270018", "陌生传奇第三季·升仙篇"), "unknown-arc-03")
        self.assertEqual([unknown2["serial"], unknown3["serial"]], ["801.1", "802.1"])

    def test_terminal_numeric_season_requires_an_independently_known_substantial_base(self):
        base_title = "天道余途苍途问道"
        self.library.import_legacy([
            {"folder": str(self.base / "544.1 天道余途苍途问道"), "title": base_title,
             "family_key": base_title, "number": 544, "season": 1, "serial": "544.1"},
            {"folder": str(self.base / "544.2 天道余途苍途问道2"), "title": base_title + "2",
             "family_key": base_title, "number": 544, "season": 2, "serial": "544.2"},
            {"folder": str(self.base / "12.1 短名"), "title": "短名", "number": 12, "season": 1, "serial": "12.1"},
        ])
        known = self.reserve(series(title=base_title + "5"), "known-numeric-05")
        unknown = self.reserve(series("7704985117638266918", "陌生山海传奇5"), "unknown-number-5")
        short = self.reserve(series("7704985117638267918", "短名5"), "short-number-005")
        self.assertEqual(known["serial"], "544.5")
        self.assertEqual(unknown["serial"], "800.1")
        self.assertEqual(short["serial"], "801.1")

    def seed_audited_alias(self):
        canonical = "技能一块钱升一级，请叫我SSS级法神"
        alias = "技能一块钱升一级，请叫我SSS法神"
        canonical_key = library_module.parse_title(canonical)["base_title"]
        alias_key = library_module.parse_title(alias)["base_title"]
        self.library.import_legacy([{
            "folder": str(self.base / ("356.1 " + canonical)), "title": canonical,
            "family_key": canonical_key, "number": 356, "season": 1,
            "serial": "356.1", "series_id": SID,
        }])
        with self.library._write() as db:
            db.execute("INSERT INTO family_aliases VALUES (?,?)", (alias_key, canonical_key))
        return canonical, alias, canonical_key, alias_key

    def test_audited_alias_joins_future_seasons_and_preserves_remake_isolation(self):
        canonical, alias, _, _ = self.seed_audited_alias()
        set_movie_channel(self.data, "Cáo", series_id=SID, title=canonical)
        sequel = series("7704985117638267018", alias + "2")
        third = series("7704985117638268018", alias + "3")
        self.assertEqual(get_movie_channel(self.data, third.series_id, third.title), "Cáo")
        second_run = self.reserve(sequel, "alias-season-0002")
        third_run = self.reserve(third, "alias-season-0003")
        self.assertEqual((second_run["serial"], third_run["serial"]), ("356.2", "356.3"))
        self.assertTrue(Path(third_run["folder"]).name.endswith(alias + "3 - Cáo"))
        self.library.record_verified(sequel, second_run["folder"], [1])
        remake = series("7704985117638269018", alias + "2")
        self.assertEqual(get_movie_channel(self.data, remake.series_id, remake.title), "")
        remake_run = self.reserve(remake, "alias-remake-0002")
        self.assertEqual(remake_run["serial"], "800.2")
        self.assertEqual(get_download_marks(self.data)[remake.series_id]["completed_count"], 0)
        self.assertEqual(get_movie_channel(self.data, remake.series_id), "")

    def test_audited_alias_applies_to_local_marks_without_inventing_verified_history(self):
        canonical, alias, key, _ = self.seed_audited_alias()
        self.library.import_legacy([{
            "folder": str(self.base / ("356.3 " + canonical + "第三季")),
            "title": canonical + "第三季", "family_key": key, "number": 356,
            "season": 3, "serial": "356.3", "episode_count": 100,
        }])
        marks = get_download_marks(self.data)
        mark = mark_for_movie(marks, "7704985117638268018", alias + "３")
        self.assertEqual((mark["serial"], mark["state"], mark["completed_count"]), ("356.3", "local", 0))
        marks.family_aliases.clear()
        cached = get_download_marks(self.data)
        self.assertIsNotNone(mark_for_movie(cached, "7704985117638268018", alias + "第三季"))

    def test_ambiguous_or_shadowing_alias_does_not_choose_a_family_number(self):
        canonical, alias, key, alias_key = self.seed_audited_alias()
        with self.library._write() as db:
            db.execute("INSERT INTO families VALUES (?,?,?)", ("ambiguous-family", 999, key))
        movie = series("7704985117638268018", alias + "3")
        self.assertEqual(get_movie_channel(self.data, movie.series_id, movie.title), "")
        self.assertEqual(self.reserve(movie, "ambiguous-alias-03")["serial"], "800.1")
        with self.library._write() as db:
            db.execute("DELETE FROM families WHERE number=999")
        self.library.import_legacy([{
            "folder": str(self.base / ("998.1 " + alias)), "title": alias,
            "family_key": alias_key, "number": 998, "season": 1, "serial": "998.1",
        }])
        separate = series("7704985117638269018", alias + "4")
        self.assertEqual(self.reserve(separate, "shadowed-alias-04")["serial"], "998.4")

    def test_new_alias_never_rebinds_an_existing_sid_or_task(self):
        alias = "技能一块钱升一级，请叫我SSS法神"
        movie = series("7704985117638267018", alias + "2")
        original = self.reserve(movie, "before-alias-task")
        self.seed_audited_alias()
        resumed = self.reserve(movie, "before-alias-task")
        self.assertEqual({key: resumed[key] for key in original}, original)
        repeat = self.reserve(movie, "after-alias-task2")
        self.assertEqual((original["serial"], repeat["serial"]), ("800.1", "800.1-2"))
        self.assertEqual(self.rows("SELECT season FROM series WHERE series_id=?", (movie.series_id,)), [(1,)])

    def test_numeric_season_normalizes_width_but_never_splits_digit_sequences(self):
        canonical, alias, _, _ = self.seed_audited_alias()
        second = self.reserve(series("7704985117638267018", alias + "２"), "fullwidth-season2")
        third = self.reserve(series("7704985117638268018", canonical + "3！"), "punctuated-season3")
        self.assertEqual((second["serial"], third["serial"]), ("356.2", "356.3"))
        for index, title in enumerate(("我的长生战斗传奇1", "我的长生战斗传奇202")):
            self.library.import_legacy([{
                "folder": str(self.base / (str(500 + index) + ".1 " + title)),
                "title": title, "number": 500 + index, "season": 1,
            }])
        for index, title in enumerate(("我的长生战斗传奇12", "我的长生战斗传奇2024", "从未见过这个电影5", "短名2")):
            movie = series(str(7704985117638270018 + index), title)
            self.assertEqual(self.reserve(movie, f"numeric-literal-{index:02d}")["serial"], f"{800 + index}.1")

    def test_alias_is_exact_not_global_title_word_removal_and_old_db_reads_work(self):
        _canonical, _alias, _, _ = self.seed_audited_alias()
        unrelated = series("7704985117638269018", "技能一块钱升一，请叫我SSS法神2")
        self.assertEqual(self.reserve(unrelated, "unrelated-grade-2")["serial"], "800.1")
        with self.library._write() as db:
            db.execute("DROP TABLE family_aliases")
        self.assertEqual(get_movie_channel(self.data, SID), "")
        self.assertIn(SID, get_download_marks(self.data))
        reopened = DownloadLibrary(self.data)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM family_aliases"), [(0,)])
        self.assertEqual(reopened.reserve(unrelated, self.base, request_id="unrelated-grade-2")["serial"], "800.1")

    def test_parallel_threads_allocate_unique_attempts_and_same_task_is_idempotent(self):
        movie = series()
        with ThreadPoolExecutor(max_workers=6) as pool:
            same = list(pool.map(lambda _: self.library.reserve(movie, self.base, request_id="same-task-0001"), range(12)))
        self.assertEqual({run["serial"] for run in same}, {"800.1"})
        with ThreadPoolExecutor(max_workers=6) as pool:
            distinct = list(pool.map(lambda i: self.library.reserve(movie, self.base, request_id=f"thread-{i:08d}"), range(10)))
        self.assertEqual({run["serial"] for run in distinct}, {f"800.1-{n}" for n in range(2, 12)})
        self.assertEqual(len({run["folder"] for run in distinct}), 10)
        self.assertEqual(len(self.rows("SELECT run_id FROM runs")), 11)

    def test_parallel_processes_allocate_unique_main_numbers_and_restart_continues(self):
        with ProcessPoolExecutor(max_workers=3, mp_context=multiprocessing.get_context("spawn")) as pool:
            futures = [pool.submit(allocate_in_process, str(self.data), str(self.base), i) for i in range(6)]
            runs = [future.result(timeout=30) for future in futures]
        self.assertEqual({run["serial"] for run in runs}, {f"{n}.1" for n in range(800, 806)})
        self.assertEqual(len({run["folder"] for run in runs}), 6)
        next_run = DownloadLibrary(self.data).reserve(series(), self.base, request_id="after-processes")
        self.assertEqual(next_run["serial"], "806.1")

    def test_foreign_main_folder_reserves_number_and_repeat_collision_never_overwrites(self):
        foreign = self.base / "800.1 别人的电影第一季"
        foreign.mkdir()
        kept = foreign / "keep.txt"
        kept.write_bytes(b"foreign data")
        first = self.reserve()
        self.assertEqual(first["serial"], "801.1")
        blocked_repeat = self.base / "801.1-2 天道长生第一季"
        blocked_repeat.mkdir()
        (blocked_repeat / "01.mp4").write_bytes(b"never replace this file")
        second = self.reserve(request="request-0002")
        self.assertEqual(second["serial"], "801.1-3")
        self.assertEqual(kept.read_bytes(), b"foreign data")
        self.assertEqual((blocked_repeat / "01.mp4").read_bytes(), b"never replace this file")
        self.assertFalse(Path(second["folder"]).exists())

    def test_foreign_file_at_planned_folder_name_is_not_replaced(self):
        foreign = self.base / "800.1 天道长生第一季"
        foreign.write_bytes(b"foreign regular file")
        run = self.reserve()
        self.assertEqual(run["serial"], "800.1-2")
        self.assertEqual(foreign.read_bytes(), b"foreign regular file")

    def test_missing_database_with_marker_fails_closed_without_restarting800(self):
        self.reserve()
        marker = (self.data / MARKER).read_bytes()
        (self.data / DATABASE).unlink()
        with self.assertRaises(LibraryError):
            DownloadLibrary(self.data)
        with self.assertRaises(LibraryError):
            self.reserve(request="request-0002")
        with self.assertRaises(LibraryError):
            get_download_marks(self.data)
        self.assertFalse((self.data / DATABASE).exists())
        self.assertEqual((self.data / MARKER).read_bytes(), marker)

    def test_corrupt_database_is_preserved_and_never_reset(self):
        self.reserve()
        corrupt = b"deliberately corrupt registry fixture"
        (self.data / DATABASE).write_bytes(corrupt)
        marker = (self.data / MARKER).read_bytes()
        with self.assertRaises(LibraryError):
            DownloadLibrary(self.data)
        with self.assertRaises(LibraryError):
            get_download_marks(self.data)
        self.assertEqual((self.data / DATABASE).read_bytes(), corrupt)
        self.assertEqual((self.data / MARKER).read_bytes(), marker)

    def test_empty_replacement_database_with_old_marker_is_not_accepted(self):
        self.reserve()
        (self.data / DATABASE).unlink()
        with closing(sqlite3.connect(self.data / DATABASE)):
            pass
        with self.assertRaises(LibraryError):
            DownloadLibrary(self.data)
        with self.assertRaises(LibraryError):
            self.reserve(request="request-0002")

    def test_marker_identity_mismatch_rejects_allocations_and_history_reads(self):
        self.reserve()
        get_download_marks(self.data)  # Warm the read cache before changing the identity.
        (self.data / MARKER).write_text("wrong-registry-identity", encoding="ascii")
        with self.assertRaises(LibraryError):
            DownloadLibrary(self.data)
        with self.assertRaises(LibraryError):
            self.reserve(request="request-0002")
        with self.assertRaises(LibraryError):
            get_download_marks(self.data)

    def test_verified_ranges_union_across_runs_without_counting_duplicates(self):
        movie = series()
        first = self.reserve(movie)
        self.library.record_verified(movie, first["folder"], [1, 3, 3])
        self.assertEqual(get_download_marks(self.data)[SID]["completed_count"], 2)
        self.assertEqual(get_download_marks(self.data)[SID]["state"], "partial")
        second = self.reserve(movie, "request-0002")
        self.library.record_verified(movie, second["folder"], [2, 3])
        mark = get_download_marks(self.data)[SID]
        self.assertEqual((mark["completed_count"], mark["total_count"], mark["state"]), (3, 5, "partial"))
        self.assertEqual(mark["serial"], "800.1-2")
        self.library.record_verified(movie, second["folder"], [4, 5])
        self.assertEqual(get_download_marks(self.data)[SID]["state"], "complete")

    def test_old100_task_finishing_after_new110_catalogue_cannot_claim_complete(self):
        old, new = series(count=100), series(count=110)
        first = self.reserve(old)
        self.library.record_verified(old, first["folder"], range(1, 101))
        latest = self.reserve(new, "request-0002")
        self.library.record_verified(old, first["folder"], [100])
        self.reserve(old, "request-0003")  # An old retry must not shrink the catalogue either.
        mark = get_download_marks(self.data)[SID]
        self.assertEqual((mark["completed_count"], mark["total_count"], mark["state"]), (100, 110, "partial"))
        self.library.record_verified(new, latest["folder"], range(101, 111))
        self.assertEqual(get_download_marks(self.data)[SID]["state"], "complete")

    def test_replaced_catalogue_ids_do_not_inherit_old_episode_numbers(self):
        old, replacement = series(), series(id_offset=1000)
        first = self.reserve(old)
        self.library.record_verified(old, first["folder"], range(1, 6))
        latest = self.reserve(replacement, "request-0002")
        self.assertEqual(get_download_marks(self.data)[SID]["completed_count"], 0)
        self.library.record_verified(old, first["folder"], range(1, 6))
        self.assertEqual(get_download_marks(self.data)[SID]["completed_count"], 0)
        self.library.record_verified(replacement, latest["folder"], [1, 2])
        self.assertEqual(get_download_marks(self.data)[SID]["completed_count"], 2)

    def test_another_series_id_never_inherits_verified_episodes_or_occupied_season(self):
        first_movie = series()
        first = self.reserve(first_movie)
        self.library.record_verified(first_movie, first["folder"], range(1, 6))
        different = series("7704985117638265919")
        different.episodes = first_movie.episodes  # Even identical video IDs must stay scoped by series.
        second = self.reserve(different, "request-0002")
        self.assertEqual(second["serial"], "801.1")
        mark = get_download_marks(self.data)[different.series_id]
        self.assertEqual((mark["completed_count"], mark["state"]), (0, "reserved"))

    def test_history_survives_removed_queue_cards_and_moved_movie_folder(self):
        movie = series()
        run = self.reserve(movie)
        self.library.record_verified(movie, run["folder"], range(1, 6))
        queue_file = self.data / "download-queue.json"
        queue_file.write_text('{"tasks":[]}', encoding="utf-8")
        queue_file.unlink()
        self.assertFalse(Path(run["folder"]).exists())  # Historical verification, not current presence.
        reopened = DownloadLibrary(self.data)
        with patch.object(Path, "iterdir", side_effect=AssertionError("history reads must not scan movie folders")):
            mark = get_download_marks(self.data)[SID]
        self.assertEqual((mark["state"], mark["completed_count"]), ("complete", 5))
        repeat = reopened.reserve(movie, self.base, request_id="new-card-0001")
        self.assertEqual(repeat["serial"], "800.1-2")

    def test_imported_family_keeps_number_next_season_and_existing_repeat_attempt(self):
        old1 = self.base / "447.1 天道长生第一季"
        old2 = self.base / "447.2-2 天道长生第二季"
        old1.mkdir()
        old2.mkdir()
        (old1 / "keep.txt").write_bytes(b"legacy untouched")
        records = [
            {"folder": str(old1), "title": "天道长生第一季", "number": 447, "season": 1,
             "attempt": 1, "serial": "447.1", "series_id": SID, "episode_count": 100},
            {"folder": str(old2), "title": "天道长生第二季", "number": 447, "season": 2,
             "attempt": 2, "serial": "447.2-2", "series_id": "7704985117638267018", "episode_count": 200},
        ]
        self.library.import_legacy(records)
        self.library.import_legacy(records)
        self.assertEqual(len(self.rows("SELECT folder_key FROM legacy_folders")), 2)
        local = get_download_marks(self.data)[SID]
        self.assertEqual((local["state"], local["completed_count"]), ("local", 0))
        self.assertEqual(format_remark(local), "Có trên máy · STT 447.1")
        future = self.reserve(series("7704985117638268018", "天道长生第三季"), "future-season-3")
        repeated = self.reserve(series("7704985117638267018", "天道长生第二季"), "repeat-season-2")
        self.assertEqual(future["serial"], "447.3")
        self.assertEqual(repeated["serial"], "447.2-3")
        self.assertEqual((old1 / "keep.txt").read_bytes(), b"legacy untouched")
        self.assertTrue(old2.is_dir())

    def test_import_without_confirmed_series_id_does_not_create_a_download_mark(self):
        self.library.import_legacy([{"folder": str(self.base / "25 未识别电影"), "title": "未识别电影",
                                     "number": 25, "season": 1, "serial": "25", "episode_count": 100}])
        self.assertEqual(get_download_marks(self.data), {})
        self.assertEqual(self.rows("SELECT count(*) FROM verified_episodes")[0][0], 0)

    def test_imported_same_series_mark_uses_latest_copy_without_claiming_verified_download(self):
        records = [{"folder": str(self.base / (serial + " 天道长生第一季")), "title": "天道长生第一季",
                    "number": 447, "season": 1, "attempt": attempt, "serial": serial,
                    "series_id": SID, "episode_count": 100}
                   for attempt, serial in ((2, "447.1-2"), (1, "447.1"))]
        self.library.import_legacy(records)
        mark = get_download_marks(self.data)[SID]
        self.assertEqual(mark["serial"], "447.1-2")
        self.assertEqual(mark["run_count"], 2)
        self.assertEqual(mark["state"], "local")
        self.assertEqual(format_remark(mark), "Có trên máy · STT 447.1-2")

    def test_known_legacy_series_keeps_its_number_and_same_title_remake_gets_new_number(self):
        for first_is_remake in (False, True):
            with self.subTest(first_is_remake=first_is_remake):
                root = self.root / ("remake-first" if first_is_remake else "original-first")
                base = root / "movies"
                base.mkdir(parents=True)
                library = DownloadLibrary(root / "data")
                original = series()
                remake = series("7704985117638266918")
                library.import_legacy([{"folder": str(base / "447.1 天道长生第一季"),
                                        "title": original.title, "number": 447, "season": 1,
                                        "attempt": 1, "serial": "447.1", "series_id": SID, "episode_count": 100}])
                order = (remake, original) if first_is_remake else (original, remake)
                runs = {movie.series_id: library.reserve(movie, base, request_id=f"task-{movie.series_id}")
                        for movie in order}
                self.assertEqual(runs[SID]["serial"], "447.1-2")
                self.assertEqual(runs[remake.series_id]["serial"], "800.1")

    def test_cache_snapshot_is_detached_and_invalidates_after_verified_history_changes(self):
        movie = series()
        run = self.reserve(movie)
        before = library_revision(self.data)
        marks = get_download_marks(self.data)
        marks[SID]["serial"] = "changed-by-caller"
        self.assertEqual(get_download_marks(self.data)[SID]["serial"], "800.1")
        self.library.record_verified(movie, run["folder"], [1])
        self.assertNotEqual(library_revision(self.data), before)
        self.assertEqual(get_download_marks(self.data)[SID]["completed_count"], 1)

    def test_verification_cannot_be_assigned_to_a_folder_owned_by_another_series(self):
        first = self.reserve()
        other = series("7704985117638266018", "星河仙路第一季")
        with self.assertRaises(LibraryError):
            self.library.record_verified(other, first["folder"], [1])
        self.assertNotIn(other.series_id, get_download_marks(self.data))
        self.assertEqual(get_download_marks(self.data)[SID]["completed_count"], 0)

    def test_unidentified_legacy_title_is_recognized_later_without_creating_sid_history(self):
        self.library.import_legacy([{"folder": str(self.base / "447.1 天道长生第一季"),
                                     "title": "天道长生第一季", "number": 447, "season": 1,
                                     "serial": "447.1", "episode_count": 100}])
        marks = get_download_marks(self.data)
        self.assertEqual(len(marks), 0)
        mark = mark_for_movie(marks, SID, "天道长生第一季")
        self.assertEqual(format_remark(mark, 120), "Có trên máy · STT 447.1")
        self.assertEqual(mark["completed_count"], 0)
        self.assertIsNone(mark_for_movie(marks, SID, "天道长生第二季"))
        self.assertIsNone(mark_for_movie(marks, SID, "天道长生外传第一季"))
        self.assertEqual(self.rows("SELECT count(*) FROM series")[0][0], 0)
        self.assertEqual(self.rows("SELECT count(*) FROM verified_episodes")[0][0], 0)
        mark["serial"] = "caller-mutated"
        marks.local_index[("天道长生", 1)]["serial"] = "also-mutated"
        self.assertEqual(mark_for_movie(get_download_marks(self.data), SID, "天道长生第一季")["serial"], "447.1")

    def test_legacy_title_fallback_rejects_known_other_sid_and_ambiguous_family_numbers(self):
        self.library.import_legacy([{"folder": str(self.base / "447.1 天道长生第一季"),
                                     "title": "天道长生第一季", "number": 447, "season": 1,
                                     "serial": "447.1", "series_id": SID}])
        marks = get_download_marks(self.data)
        self.assertIsNone(mark_for_movie(marks, "7704985117638266918", "天道长生第一季"))
        self.assertEqual(mark_for_movie(marks, SID, "后来改名")["serial"], "447.1")
        self.library.import_legacy([{"folder": str(self.base / "500.1 天道长生第一季"),
                                     "title": "天道长生第一季", "number": 500, "season": 1, "serial": "500.1"}])
        self.assertIsNone(mark_for_movie(get_download_marks(self.data), "7704985117638267918", "天道长生第一季"))

    def test_exact_verified_sid_wins_over_an_ambiguous_local_title(self):
        movie = series()
        run = self.reserve(movie)
        self.library.record_verified(movie, run["folder"], range(1, 6))
        self.library.import_legacy([{"folder": str(self.base / f"{n}.1 天道长生第一季"),
                                     "title": movie.title, "number": n, "season": 1, "serial": f"{n}.1"}
                                    for n in (447, 500)])
        mark = mark_for_movie(get_download_marks(self.data), SID, "完全改名的作品")
        self.assertEqual(format_remark(mark), "Đã tải · STT 800.1")
        self.assertIsNone(mark_for_movie(get_download_marks(self.data), "7704985117638266918", movie.title))

    def test_local_fallback_handles_known_arc_and_numeric_seasons_but_not_unresolved_inventory(self):
        base_title = "天道余途苍途问道"
        self.library.import_legacy([
            {"folder": str(self.base / f"544.{n} {base_title}"), "title": base_title,
             "family_key": base_title, "number": 544, "season": n, "serial": f"544.{n}"}
            for n in (1, 2, 5)])
        self.library.import_legacy([{"folder": str(self.base / "待确认作品"), "title": "待确认作品",
                                     "number": None, "season": 1}])
        marks = get_download_marks(self.data)
        self.assertEqual(mark_for_movie(marks, SID, base_title + "第二季北域篇")["serial"], "544.2")
        self.assertEqual(mark_for_movie(marks, SID, base_title + "5")["serial"], "544.5")
        self.assertIsNone(mark_for_movie(marks, SID, base_title + "第三季"))
        self.assertIsNone(mark_for_movie(marks, SID, "待确认作品"))

    def test_channel_before_download_persists_without_consuming_a_number_or_creating_history(self):
        movie = series()
        self.assertEqual(channel_choices(self.data), list(CHANNEL_PRESETS))
        self.assertEqual(set_movie_channel(self.data, "  Cáo  ", series_id=SID, title=movie.title), "Cáo")
        self.assertEqual(self.rows("SELECT value FROM library_meta WHERE key='next_number'"), [('800',)])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM families"), [(0,)])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM runs"), [(0,)])
        self.assertEqual(get_download_marks(self.data), {})
        DownloadLibrary(self.data)
        self.assertEqual(get_movie_channel(self.data, SID, movie.title), "Cáo")
        future = series("7704985117638267018", "天道长生第二季")
        self.assertEqual(get_movie_channel(self.data, future.series_id, future.title), "Cáo")
        second = self.reserve(future, "season-two-first")
        first = self.reserve(movie, "season-one-later")
        self.assertEqual((second['serial'], first['serial']), ('800.2', '800.1'))
        self.assertEqual(get_movie_channel(self.data, future.series_id), "Cáo")
        self.assertEqual(get_movie_channel(self.data, SID), "Cáo")

    def test_bulk_channels_match_individual_lookup_and_read_one_snapshot(self):
        import hongguo_download_library as module
        from unittest.mock import patch
        movie = series()
        reserved = self.reserve(movie)
        set_movie_channel(self.data, 'Cáo', series_id=SID, title=movie.title)
        rows = [{'series_id': SID, 'title': movie.title},
                {'key': 'folder', 'title': movie.title, 'folder': reserved['folder']},
                {'series_id': '7704985117638999999', 'title': '独立陌生故事第一季'}]
        expected = {str(row.get('key') or row['series_id']): get_movie_channel(self.data,
                    row.get('series_id', ''), row.get('title', ''), row.get('folder', '')) for row in rows}
        with patch.object(module, '_read_channels', wraps=module._read_channels) as reader:
            self.assertEqual(module.get_movie_channels(self.data, iter(rows)), expected)
            self.assertEqual(reader.call_count, 1)
        with patch.object(module, '_read_channels', side_effect=AssertionError('empty batch')):
            self.assertEqual(module.get_movie_channels(self.data, []), {})

    def test_pending_seasons_share_latest_label_and_clear_before_any_reservation(self):
        future = series("7704985117638267018", "天道长生第二季")
        set_movie_channel(self.data, 'Cáo', series_id=SID, title=series().title)
        set_movie_channel(self.data, 'Truong', series_id=future.series_id, title=future.title)
        self.assertEqual(get_movie_channel(self.data, SID, series().title), 'Truong')
        self.assertEqual(get_movie_channel(self.data, future.series_id, future.title), 'Truong')
        set_movie_channel(self.data, '', series_id=future.series_id, title=future.title)
        self.assertEqual(get_movie_channel(self.data, SID, series().title), '')
        self.reserve()
        self.assertEqual(get_movie_channel(self.data, SID), '')
        self.assertEqual(self.rows("SELECT value FROM library_meta WHERE key='next_number'"), [('801',)])

    def test_family_channel_applies_to_repeat_and_future_season_and_clear_does_not_resurrect(self):
        set_movie_channel(self.data, 'Cáo', series_id=SID, title=series().title)
        first = self.reserve()
        set_movie_channel(self.data, 'Thùy', series_id=SID)
        repeat = self.reserve(request='repeat-channel-02')
        future = series("7704985117638267018", "天道长生第二季")
        next_season = self.reserve(future, 'future-channel-02')
        for folder in (first['folder'], repeat['folder'], next_season['folder']):
            self.assertEqual(get_movie_channel(self.data, folder=folder), 'Thùy')
            self.assertFalse(Path(folder).exists())
        before = self.rows("SELECT value FROM library_meta WHERE key='next_number'")
        set_movie_channel(self.data, '', folder=next_season['folder'])
        self.assertEqual(get_movie_channel(self.data, SID), '')
        self.reserve(request='repeat-after-clear')
        self.assertEqual(get_movie_channel(self.data, SID), '')
        self.assertEqual(self.rows("SELECT value FROM library_meta WHERE key='next_number'"), before)

    def test_legacy_folder_exact_identity_and_unknown_numbered_folder_prefix(self):
        old = self.base/'447.1 天道长生第一季'
        old.mkdir()
        kept = old/'keep.txt'
        kept.write_bytes(b'unchanged')
        self.library.import_legacy([{'folder':str(old),'title':series().title,'family_key':'天道长生',
                                    'number':447,'season':1,'series_id':SID}])
        set_movie_channel(self.data, 'Phúc', title=old.name, folder=str(old))
        self.assertEqual(get_movie_channel(self.data, SID), 'Phúc')
        future = series('7704985117638267018', '天道长生第二季')
        self.assertEqual(get_movie_channel(self.data, future.series_id, future.title), 'Phúc')
        reserved = self.reserve(future, 'legacy-channel-next')
        self.assertEqual(reserved['serial'], '447.2')
        self.assertEqual(kept.read_bytes(), b'unchanged')
        unknown = self.base/'901.2-2 云端仙途第二季'
        unknown.mkdir()
        set_movie_channel(self.data, 'Cáo', title=unknown.name, folder=str(unknown))
        self.assertEqual(get_movie_channel(self.data, title='云端仙途第二季'), 'Cáo')
        self.assertEqual(get_movie_channel(self.data, title='云端仙途第三季'), 'Cáo')
        self.assertEqual(self.rows("SELECT value FROM library_meta WHERE key='next_number'"), [('800',)])
        self.assertTrue(unknown.is_dir())

    def test_same_title_different_sids_stay_separate_before_and_after_reservation(self):
        remake = series('7704985117638266918')
        set_movie_channel(self.data, 'Cáo', series_id=SID, title=series().title)
        self.assertEqual(get_movie_channel(self.data, remake.series_id, remake.title), '')
        set_movie_channel(self.data, 'Thùy', series_id=remake.series_id, title=remake.title)
        self.assertEqual(get_movie_channel(self.data, SID, series().title), 'Cáo')
        self.assertEqual(get_movie_channel(self.data, remake.series_id, remake.title), 'Thùy')
        self.assertEqual(get_movie_channel(self.data, title=series().title), '')
        with self.assertRaises(LibraryError):
            set_movie_channel(self.data, 'Phúc', title=series().title)
        original = self.reserve()
        other = self.reserve(remake, 'remake-channel-02')
        self.assertEqual((original['serial'], other['serial']), ('800.1', '801.1'))
        self.assertEqual(get_movie_channel(self.data, SID), 'Cáo')
        self.assertEqual(get_movie_channel(self.data, remake.series_id), 'Thùy')
        self.assertEqual(get_movie_channel(self.data, '7704985117638267918', '天道长生第二季'), '')
        set_movie_channel(self.data, 'Phúc', folder=original['folder'])
        self.assertEqual(get_movie_channel(self.data, remake.series_id), 'Thùy')

    def test_title_only_intent_binds_first_family_but_does_not_spread_to_remake(self):
        set_movie_channel(self.data, 'Truong', title=series().title)
        self.reserve()
        remake = series('7704985117638266918')
        self.assertEqual(get_movie_channel(self.data, remake.series_id, remake.title), '')
        self.reserve(remake, 'unlabeled-remake')
        self.assertEqual(get_movie_channel(self.data, SID), 'Truong')
        self.assertEqual(get_movie_channel(self.data, remake.series_id), '')

    def test_custom_unicode_choices_cache_and_read_only_missing_database(self):
        fresh = self.root/'does-not-exist'
        self.assertEqual(get_movie_channel(fresh, title='未来新作'), '')
        self.assertEqual(channel_choices(fresh), list(CHANNEL_PRESETS))
        self.assertFalse(fresh.exists())
        self.assertEqual(set_movie_channel(self.data, '  Kênh Đêm 🌙  ', series_id=SID, title=series().title), 'Kênh Đêm 🌙')
        choices = channel_choices(self.data)
        self.assertEqual(choices, [*CHANNEL_PRESETS, 'Kênh Đêm 🌙'])
        choices.append('caller mutation')
        with patch.object(library_module.sqlite3, 'connect', side_effect=AssertionError('cached row lookup must not query SQLite')):
            for _ in range(100):
                self.assertEqual(get_movie_channel(self.data, SID, series().title), 'Kênh Đêm 🌙')
                self.assertNotIn('caller mutation', channel_choices(self.data))
        set_movie_channel(self.data, 'phúc', series_id=SID, title=series().title)
        self.assertEqual(get_movie_channel(self.data, SID, series().title), 'Phúc')
        self.assertIn('Kênh Đêm 🌙', channel_choices(self.data))

    def test_family_numbers_show_existing_number_for_future_season_without_reserving(self):
        self.reserve()
        before = (self.rows('SELECT * FROM families'), self.rows('SELECT * FROM runs'),
                  self.rows("SELECT value FROM library_meta WHERE key='next_number'"))
        rows = [{'series_id': SID, 'title': series().title},
                {'series_id': '7704985117638267018', 'title': '天道长生第二季'},
                {'key': 'fixture', 'series_id': '1', 'title': series().title}]
        self.assertEqual(library_module.get_movie_family_numbers(self.data, rows),
                         {SID: 800, '7704985117638267018': 800, 'fixture': None})
        self.assertEqual((self.rows('SELECT * FROM families'), self.rows('SELECT * FROM runs'),
                          self.rows("SELECT value FROM library_meta WHERE key='next_number'")), before)
        self.assertEqual(list(self.base.iterdir()), [])

    def test_family_numbers_keep_exact_remake_identity_and_reject_ambiguous_inheritance(self):
        self.reserve()
        other = '7704985117638266918'
        self.assertEqual(library_module.get_movie_family_numbers(self.data,
            [{'series_id': other, 'title': series().title}]), {other: None})
        self.reserve(series(other), 'number-remake-0002')
        rows = [{'series_id': SID, 'title': 'renamed title'}, {'series_id': other, 'title': series().title},
                {'series_id': '7704985117638267018', 'title': '天道长生第二季'}]
        self.assertEqual(library_module.get_movie_family_numbers(self.data, rows),
                         {SID: 800, other: 801, '7704985117638267018': None})

    def test_family_numbers_use_only_audited_aliases_and_do_not_visit_folders(self):
        canonical, alias, _, _ = self.seed_audited_alias()
        rows = [{'key': 'alias', 'series_id': '7704985117638267018', 'title': alias + '2'},
                {'key': 'unknown-folder', 'folder': str(self.base/'does-not-exist'), 'title': '不相关电影'}]
        with patch.object(library_module, '_canonical', side_effect=AssertionError('lookup resolved movie folder')):
            self.assertEqual(library_module.get_movie_family_numbers(self.data, rows),
                             {'alias': 356, 'unknown-folder': None})

    def test_family_numbers_are_cached_read_only_and_channel_only_has_no_number(self):
        fresh = self.root/'not-created'
        self.assertEqual(library_module.get_movie_family_numbers(fresh,
            [{'series_id': SID, 'title': series().title}]), {SID: None})
        self.assertFalse(fresh.exists())
        set_movie_channel(self.data, 'Phúc', series_id=SID, title=series().title)
        rows = [{'series_id': SID, 'title': series().title}]
        self.assertEqual(library_module.get_movie_family_numbers(self.data, rows), {SID: None})
        self.reserve()
        self.assertEqual(library_module.get_movie_family_numbers(self.data, rows), {SID: 800})
        with patch.object(library_module.sqlite3, 'connect', side_effect=AssertionError('cached lookup queried SQLite')):
            self.assertEqual(library_module.get_movie_family_numbers(self.data, rows), {SID: 800})

    def test_unfollow_family_is_reversible_without_changing_history_number_or_channel(self):
        run = self.reserve()
        set_movie_channel(self.data, 'Phúc', series_id=SID, title=series().title)
        self.library.record_verified(series(), Path(run['folder']), [1])
        tables = ('families', 'series', 'runs', 'verified_episodes', 'movie_channels', 'library_meta')
        before = {table: self.rows('SELECT * FROM ' + table) for table in tables}
        library_module.set_movie_season_following(self.data, series_id=SID, title=series().title, following=False)
        tracked = library_module.get_season_tracking(self.data)
        self.assertFalse(library_module.season_following_for_movie(tracked, SID, series().title))
        self.assertFalse(library_module.season_following_for_movie(tracked, '7704985117638267018', '天道长生第二季'))
        self.assertEqual(tracked['天道长生']['channels'], ['Phúc'])
        self.assertEqual({table: self.rows('SELECT * FROM ' + table) for table in tables}, before)
        reopened = library_module.get_season_tracking(self.data)
        library_module.set_movie_season_following(self.data, series_id='7704985117638267018',
                                                  title='天道长生第二季', following=True)
        self.assertFalse(library_module.season_following_for_movie(reopened, SID, series().title))
        enabled = library_module.get_season_tracking(self.data)
        self.assertTrue(library_module.season_following_for_movie(enabled, SID, series().title))
        self.assertTrue(library_module.season_following_for_movie(enabled, '7704985117638268018', '天道长生第三季'))
        self.assertEqual({table: self.rows('SELECT * FROM ' + table) for table in tables}, before)

    def test_download_reservation_and_channel_changes_never_reenable_unfollowed_family(self):
        self.reserve()
        library_module.set_movie_season_following(self.data, series_id=SID, title=series().title, following=False)
        second = series('7704985117638267018', '天道长生第二季')
        run = self.reserve(second, 'unfollow-future-01')
        self.library.record_verified(second, Path(run['folder']), [1])
        set_movie_channel(self.data, 'Cáo', series_id=second.series_id, title=second.title)
        self.reserve(second, 'unfollow-repeat-01')
        tracked = library_module.get_season_tracking(self.data)
        self.assertFalse(library_module.season_following_for_movie(tracked, second.series_id, second.title))
        self.assertFalse(library_module.season_following_for_movie(tracked, '7704985117638268018', '天道长生第三季'))
        self.assertEqual(get_movie_channel(self.data, second.series_id), 'Cáo')

    def test_provisional_unfollow_binds_to_own_family_and_never_spreads_to_remake(self):
        set_movie_channel(self.data, 'Phúc', series_id=SID, title=series().title)
        library_module.set_movie_season_following(self.data, series_id=SID, title=series().title, following=False)
        self.reserve()
        remake = series('7704985117638266918')
        self.reserve(remake, 'unfollow-remake-01')
        tracked = library_module.get_season_tracking(self.data)
        self.assertFalse(library_module.season_following_for_movie(tracked, SID, series().title))
        self.assertTrue(library_module.season_following_for_movie(tracked, remake.series_id, remake.title))
        with self.assertRaises(ValueError):
            library_module.set_movie_season_following(self.data, series_id='7704985117638267018',
                                                       title='天道长生第二季', following=False)
        library_module.set_movie_season_following(self.data, series_id=SID, title=series().title, following=True)
        tracked = library_module.get_season_tracking(self.data)
        self.assertTrue(library_module.season_following_for_movie(tracked, SID, series().title))
        self.assertTrue(library_module.season_following_for_movie(tracked, remake.series_id, remake.title))

    def test_unallocated_second_season_mute_carries_to_third_but_not_new_second_season_sid(self):
        second = series('7704985117638267018', '天道长生第二季')
        third = series('7704985117638268018', '天道长生第三季')
        library_module.set_movie_season_following(self.data, series_id=second.series_id, title=second.title, following=False)
        third_run = self.reserve(third, 'pending-follow-third')
        self.assertEqual(third_run['serial'], '800.3')
        self.assertFalse(library_module.season_following_for_movie(library_module.get_season_tracking(self.data), third.series_id, third.title))
        remake = series('7704985117638269018', second.title)
        remake_run = self.reserve(remake, 'pending-follow-remake')
        self.assertNotEqual(remake_run['serial'].split('.')[0], third_run['serial'].split('.')[0])
        tracked = library_module.get_season_tracking(self.data)
        self.assertFalse(library_module.season_following_for_movie(tracked, third.series_id, third.title))
        self.assertTrue(library_module.season_following_for_movie(tracked, remake.series_id, remake.title))
        library_module.set_movie_season_following(self.data, series_id=second.series_id, title=second.title, following=True)
        self.assertTrue(library_module.season_following_for_movie(library_module.get_season_tracking(self.data), second.series_id, second.title))

    def test_local_only_unfollow_survives_without_download_or_channel_target(self):
        library_module.set_movie_season_following(self.data, series_id=SID, title=series().title, following=False)
        tracked = library_module.get_season_tracking(self.data)
        self.assertEqual(tracked, {})
        self.assertFalse(library_module.season_following_for_movie(tracked, SID, series().title))
        self.assertFalse(library_module.season_following_for_movie(tracked, '7704985117638267018', '天道长生第二季'))
        self.assertTrue(library_module.season_following_for_movie(tracked, '7704985117638266918', series().title))
        self.assertEqual(self.rows('SELECT * FROM families'), [])
        self.assertEqual(self.rows('SELECT * FROM runs'), [])
        library_module.set_movie_season_following(self.data, series_id=SID, title=series().title, following=True)
        self.assertTrue(library_module.season_following_for_movie(library_module.get_season_tracking(self.data),
                                                                '7704985117638267018', '天道长生第二季'))

    def test_legacy_import_binds_suppression_and_audited_aliases_inherit_it(self):
        canonical, alias, key, _ = self.seed_audited_alias()
        library_module.set_movie_season_following(self.data, series_id='7704985117638267018',
                                                   title=alias + '2', following=False)
        tracked = library_module.get_season_tracking(self.data)
        self.assertFalse(library_module.season_following_for_movie(tracked, '7704985117638268018', alias + '3'))
        self.assertFalse(library_module.season_following_for_movie(tracked, '7704985117638268018', canonical + '第三季'))
        library_module.set_movie_season_following(self.data, series_id='7704985117638268018',
                                                   title=canonical + '第三季', following=True)
        self.assertTrue(library_module.season_following_for_movie(library_module.get_season_tracking(self.data),
                                                                '7704985117638269018', alias + '4'))
        other = series('7704985117638270018', '完全独立电影第一季')
        library_module.set_movie_season_following(self.data, series_id=other.series_id, title=other.title, following=False)
        self.library.import_legacy([{'folder': str(self.base/'999 old'), 'title': other.title,
            'family_key': '完全独立电影', 'number': 999, 'season': 1, 'series_id': other.series_id}])
        self.reserve(series('7704985117638271018', other.title), 'legacy-follow-remake')
        tracked = library_module.get_season_tracking(self.data)
        self.assertFalse(library_module.season_following_for_movie(tracked, other.series_id, other.title))
        self.assertTrue(library_module.season_following_for_movie(tracked, '7704985117638271018', other.title))

    def test_following_rejects_unknown_same_season_identity_and_invalid_state(self):
        self.reserve()
        with self.assertRaises(ValueError):
            library_module.set_movie_season_following(self.data, series_id='7704985117638266918',
                                                       title=series().title, following=False)
        for enabled in (0, 1, 'False', None):
            with self.subTest(enabled=enabled), self.assertRaises(ValueError):
                library_module.set_movie_season_following(self.data, series_id=SID, title=series().title, following=enabled)
        self.assertEqual(self.rows('SELECT * FROM season_following'), [])

    def test_following_read_old_schema_missing_db_and_cached_copies_without_writes(self):
        fresh = self.root/'does-not-exist'
        self.assertTrue(library_module.season_following_for_movie(library_module.get_season_tracking(fresh), SID, series().title))
        self.assertFalse(fresh.exists())
        with closing(sqlite3.connect(self.data/DATABASE)) as db, db:
            db.execute('DROP TABLE season_following')
        tracked = library_module.get_season_tracking(self.data)
        self.assertTrue(library_module.season_following_for_movie(tracked, SID, series().title))
        self.assertEqual(self.rows("SELECT name FROM sqlite_master WHERE name='season_following'"), [])
        library_module.set_movie_season_following(self.data, series_id=SID, title=series().title, following=False)
        tracked = library_module.get_season_tracking(self.data)
        tracked._following['assignments'].clear()
        with patch.object(library_module.sqlite3, 'connect', side_effect=AssertionError('cached lookup queried SQLite')):
            self.assertFalse(library_module.season_following_for_movie(library_module.get_season_tracking(self.data), SID, series().title))

    def test_manual_follow_registers_second_season_without_download_channel_or_number_allocation(self):
        title = '天道长生第二季'
        before = self.rows("SELECT value FROM library_meta WHERE key='next_number'")
        saved = library_module.follow_movie(self.data, series_id=SID, title=title, serial='908.1-2')
        self.assertEqual(saved['season'], 2)  # User STT suffix never defines the season.
        for table in ('families', 'series', 'runs', 'verified_episodes', 'movie_channels'):
            self.assertEqual(self.rows('SELECT * FROM ' + table), [])
        self.assertEqual(self.rows("SELECT value FROM library_meta WHERE key='next_number'"), before)
        self.assertEqual(list(self.base.iterdir()), [])
        tracked = library_module.get_season_tracking(self.data)
        anchor = library_module.tracking_for_movie(tracked, SID, title)
        self.assertEqual((anchor['season'], anchor['candidate_season']), (2, 2))
        self.assertEqual((anchor['manual_serial'], anchor['manual_serial_season'], anchor['manual_family_number']),
                         ('908.1-2', 2, 908))
        self.assertEqual(anchor['origins'], ['manual'])
        future = library_module.tracking_for_movie(tracked, '7704985117638267018', '天道长生第三季')
        self.assertEqual((future['season'], future['candidate_season']), (2, 3))
        self.assertEqual(library_module.get_movie_family_numbers(self.data, [{'series_id': SID, 'title': title}]), {SID: None})

    def test_edit_manual_serial_preserves_anchor_and_optout_then_future_refollow_restores_same_anchor(self):
        title = '天道长生第二季'
        future_sid, future_title = '7704985117638267018', '天道长生第三季'
        library_module.follow_movie(self.data, series_id=SID, title=title, serial='908.2')
        library_module.set_movie_season_following(self.data, series_id=SID, title=title, following=False)
        library_module.set_movie_watch_serial(self.data, series_id=future_sid, title=future_title, serial='1200.9-2')
        tracked = library_module.get_season_tracking(self.data)
        row = library_module.tracking_for_movie(tracked, future_sid, future_title)
        self.assertEqual((row['season'], row['manual_serial_season'], row['manual_serial']), (2, 2, '1200.9-2'))
        self.assertFalse(library_module.season_following_for_movie(tracked, future_sid, future_title))
        result = library_module.follow_movie(self.data, series_id=future_sid, title=future_title, serial='1200.9-2')
        self.assertEqual((result['series_id'], result['season']), (SID, 2))
        tracked = library_module.get_season_tracking(self.data)
        future = library_module.tracking_for_movie(tracked, future_sid, future_title)
        self.assertEqual((future['manual_serial'], future['manual_serial_season'], future['candidate_season']),
                         ('1200.9-2', 2, 3))
        self.assertTrue(library_module.season_following_for_movie(tracked, future_sid, future_title))
        self.assertEqual(self.rows('SELECT series_id,season FROM manual_season_watches'), [(SID, 2)])

    def test_manual_watches_with_same_season_different_ids_never_share_serials_or_guess_future_family(self):
        other = '7704985117638266918'
        title = '天道长生第二季'
        library_module.follow_movie(self.data, series_id=SID, title=title, serial='908.2')
        with self.assertRaises(ValueError):
            library_module.set_movie_watch_serial(self.data, series_id=other, title=title, serial='999.2')
        library_module.follow_movie(self.data, series_id=other, title=title, serial='999.2')
        tracked = library_module.get_season_tracking(self.data)
        self.assertNotIn('天道长生', tracked)
        self.assertEqual(library_module.tracking_for_movie(tracked, SID, title)['manual_serial'], '908.2')
        self.assertEqual(library_module.tracking_for_movie(tracked, other, title)['manual_serial'], '999.2')
        self.assertIsNone(library_module.tracking_for_movie(tracked, '7704985117638267018', '天道长生第三季'))
        library_module.set_movie_season_following(self.data, series_id=other, title=title, following=False)
        library_module.follow_movie(self.data, series_id=SID, title=title, serial='908')
        tracked = library_module.get_season_tracking(self.data)
        self.assertFalse(library_module.season_following_for_movie(tracked, other, title))

    def test_manual_follow_inherits_only_audited_alias_and_does_not_change_existing_library(self):
        canonical, alias, key, _ = self.seed_audited_alias()
        before = self.rows('SELECT * FROM families'), self.rows('SELECT * FROM legacy_folders')
        library_module.follow_movie(self.data, series_id='7704985117638267018', title=alias+'2', serial='356.2')
        tracked = library_module.get_season_tracking(self.data)
        future = library_module.tracking_for_movie(tracked, '7704985117638268018', alias+'3')
        self.assertEqual((future['family_key'], future['manual_serial_season'], future['season']), (key, 2, 2))
        self.assertEqual((self.rows('SELECT * FROM families'), self.rows('SELECT * FROM legacy_folders')), before)
        self.assertEqual(self.rows('SELECT * FROM runs'), [])

    def test_manual_serial_validation_rejects_invalid_numbers_before_any_registration(self):
        for value in ('0', '908.0', '908.1-0', '908-2', '00908', '908/2', '-908', '908.2x', 908):
            with self.subTest(value=value), self.assertRaises(ValueError):
                library_module.follow_movie(self.data, series_id=SID, title=series().title, serial=value)
        self.assertEqual(self.rows('SELECT * FROM manual_season_watches'), [])
        self.assertEqual(self.rows('SELECT * FROM season_following'), [])
        for value in ('908', '908.1', '908.1-2', ''):
            library_module.follow_movie(self.data, series_id=SID, title=series().title, serial=value)
            self.assertEqual(library_module.tracking_for_movie(library_module.get_season_tracking(self.data), SID, series().title)['manual_serial'], value)

    def test_manual_watch_cache_clear_serial_and_old_schema_read_only(self):
        with closing(sqlite3.connect(self.data/DATABASE)) as db, db:
            db.execute('DROP TABLE manual_season_watches')
        self.assertEqual(library_module.get_season_tracking(self.data), {})
        self.assertEqual(self.rows("SELECT name FROM sqlite_master WHERE name='manual_season_watches'"), [])
        library_module.follow_movie(self.data, series_id=SID, title=series().title, serial='908')
        watched = library_module.get_season_tracking(self.data)
        watched['天道长生']['manual_serial'] = 'caller modification'
        with patch.object(library_module.sqlite3, 'connect', side_effect=AssertionError('cached manual lookup queried SQLite')):
            self.assertEqual(library_module.get_season_tracking(self.data)['天道长生']['manual_serial'], '908')
        library_module.set_movie_watch_serial(self.data, series_id=SID, title=series().title, serial='')
        watched = library_module.get_season_tracking(self.data)
        self.assertEqual(watched['天道长生']['manual_serial'], '')
        self.assertIsNone(watched['天道长生']['manual_family_number'])
        self.assertIsNotNone(library_module.tracking_for_movie(watched, '7704985117638267018', '天道长生第二季'))

    def test_manual_explicit_season_cannot_contradict_the_selected_title(self):
        with self.assertRaises(ValueError):
            library_module.follow_movie(self.data, series_id=SID, title='天道长生第二季', serial='908.2', season=1)
        self.assertEqual(self.rows('SELECT * FROM manual_season_watches'), [])

    def test_old_schema_migrates_atomically_and_mismatched_folder_sid_fails_closed(self):
        run = self.reserve()
        before = self.rows('SELECT * FROM families'), self.rows('SELECT * FROM runs')
        marker = (self.data/MARKER).read_bytes()
        with closing(sqlite3.connect(self.data/DATABASE)) as db, db:
            db.execute('DROP TABLE movie_channels')
            db.execute('DROP TABLE channel_names')
        self.assertEqual(get_movie_channel(self.data, SID), '')
        set_movie_channel(self.data, 'Thùy', series_id=SID)
        self.assertEqual(get_movie_channel(self.data, SID), 'Thùy')
        self.assertEqual((self.rows('SELECT * FROM families'), self.rows('SELECT * FROM runs')), before)
        self.assertEqual((self.data/MARKER).read_bytes(), marker)
        with self.assertRaises(LibraryError):
            set_movie_channel(self.data, 'Cáo', series_id='7704985117638266918', folder=run['folder'])
        self.assertEqual(get_movie_channel(self.data, SID), 'Thùy')

    def test_new_run_folder_channel_inherits_but_existing_request_keeps_its_original_path(self):
        movie = series()
        set_movie_channel(self.data, 'Cáo', series_id=SID, title=movie.title)
        first = self.reserve()
        self.assertEqual(Path(first['folder']).name, '800.1 天道长生第一季 - Cáo')
        Path(first['folder']).mkdir()
        kept = Path(first['folder'])/'keep.txt'
        kept.write_bytes(b'original folder unchanged')
        set_movie_channel(self.data, 'Phúc', series_id=SID)
        resumed = self.reserve()
        self.assertEqual(resumed['folder'], first['folder'])
        second = self.reserve(request='copy-new-channel')
        future = self.reserve(series('7704985117638267018','天道长生第二季'), 'season-new-channel')
        self.assertEqual(Path(second['folder']).name, '800.1-2 天道长生第一季 - Phúc')
        self.assertEqual(Path(future['folder']).name, '800.2 天道长生第二季 - Phúc')
        set_movie_channel(self.data, '', series_id=SID)
        third = self.reserve(request='copy-no-channel')
        self.assertEqual(Path(third['folder']).name, '800.1-3 天道长生第一季')
        self.assertEqual(kept.read_bytes(), b'original folder unchanged')
        self.assertEqual(folder_serial(Path(first['folder']).name), '800.1')

    def test_reserved_folder_sanitizes_custom_channel_but_preserves_db_label(self):
        label = 'Cáo / Phúc: "đặc biệt"?'
        set_movie_channel(self.data, label, series_id=SID, title=series().title)
        reserved = self.reserve()
        name = Path(reserved['folder']).name
        self.assertEqual(name, download_folder_name('800.1',series().title,label))
        self.assertFalse(any(char in name for char in '<>:"/\\|?*'))
        self.assertEqual(get_movie_channel(self.data, SID), label)
        self.assertEqual(Path(reserved['folder']).parent, self.base.resolve())


class RemarkAndPrefixTests(unittest.TestCase):
    def test_folder_name_preserves_prefix_and_channel_with_bounded_utf16(self):
        self.assertEqual(download_folder_name('803.1','Tên phim','Cáo'), '803.1 Tên phim - Cáo')
        self.assertEqual(download_folder_name('803.1','Tên phim',''), '803.1 Tên phim')
        self.assertEqual(download_folder_name('803.1','Tên phim','   '), '803.1 Tên phim')
        self.assertEqual(download_folder_name('803.1','Tên phim','CON'), '803.1 Tên phim - _CON')
        serial = '999999999.999999999-999999999'
        channel = '🌙' * 100
        name = download_folder_name(serial, '🌟' * 200, channel)
        self.assertTrue(name.startswith(serial+' '))
        self.assertIn(' - ',name)
        self.assertTrue(name.endswith('🌙'))
        self.assertGreater(len(name.split(' - ')[1]),20)
        self.assertLessEqual(len(name.encode('utf-16-le'))//2,180)
        self.assertGreater(len(name.split(' - ')[0]),len(serial)+1)
        plain = download_folder_name(serial,'🌟' * 200)
        self.assertTrue(plain.startswith(serial+' '))
        self.assertLessEqual(len(plain.encode('utf-16-le'))//2,255)
        self.assertEqual(download_folder_name('800.1','🌟'*120), '800.1 '+'🌟'*120)
        safe = download_folder_name('800.1','../坏片名\\CON. ','../../Cáo:Phúc?*')
        self.assertFalse(any(char in safe for char in '<>:"/\\|?*'))
        self.assertFalse(safe.endswith((' ','.')))
        download_folder_name('800.1','bad\ud800title','bad\udfffchannel').encode('utf-16-le')
        with self.assertRaises(LibraryError):
            download_folder_name('../800.1','title','Cáo')

    def test_remark_distinguishes_verified_full_partial_reserved_local_and_source_growth(self):
        full = {"serial": "800.1", "state": "complete", "completed_count": 5, "total_count": 5}
        self.assertEqual(format_remark(None), "")
        self.assertEqual(format_remark({}), "")
        self.assertEqual(format_remark(full), "Đã tải · STT 800.1")
        self.assertIn("5/7", format_remark(full, total_count=7))
        self.assertNotEqual(format_remark(full, total_count=7), "Đã tải · STT 800.1")
        partial = dict(full, state="partial", completed_count=2)
        self.assertIn("2/5", format_remark(partial))
        self.assertEqual(format_remark(dict(full, state="reserved", completed_count=0)), "Chưa tải · STT 800.1")
        self.assertEqual(format_remark(dict(full, state="local")), "Có trên máy · STT 800.1")

    def test_prefix_is_at_folder_start_and_keeps_season_and_repeat(self):
        for name, expected in (("800.1 长生", "800.1"), ("800.1-2 长生", "800.1-2"),
                               ("447长生", "447"), ("3D动画", ""), ("长生100年", ""),
                               ("000 天道", "")):
            with self.subTest(name=name):
                self.assertEqual(folder_serial(name), expected)


if __name__ == "__main__":
    unittest.main()
