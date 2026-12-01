import json
from contextlib import nullcontext
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from hongguo_download_transfer import DownloadError
from hongguo_missing import plan_missing_episodes
from hongguo_download_assets import prepare_series_folder
from hongguo_download_state import cleanup_completed, series_manifest_path


class MissingEpisodePlanTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.series = SimpleNamespace(title="大道为巅，万鬼听令！", series_id="7704985117638265918", episode_count=6)
        self.folder = self.root / ("001 " + self.series.title)
        self.folder.mkdir()

    def intro(self, count, folder=None, title=None):
        (folder or self.folder).joinpath("简介.txt").write_text(
            f"剧名：{title or self.series.title}\n总集数：{count}\n简介：故事", encoding="utf-8")

    def plan(self):
        return plan_missing_episodes(self.series, self.folder, library_root=self.root)

    def test_holes_and_alternate_names_are_not_assumed_contiguous(self):
        self.intro(6)
        for name in ("01.mp4", "第3集.mkv", "Tap-005-1080p.mp4", "5.mp4", "6.mp4.part"):
            (self.folder / name).write_bytes(b"existing")
        before = {p.name: p.read_bytes() for p in self.folder.iterdir()}
        plan = self.plan()
        self.assertEqual(plan["numbers"], [2, 4, 6])
        self.assertEqual(plan["present_count"], 3)
        self.assertEqual(plan["target_folder"], str(self.folder))
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.folder.iterdir()})
        self.assertIn("chưa kiểm tra lại nội dung video", plan["note"])

    def test_twenty_thousand_entries_use_one_listing_and_cached_entry_sizes(self):
        self.series.episode_count = 20004
        self.intro(20004)

        class Entry:
            def __init__(self, name, *, size=8, mode=stat.S_IFREG, symlink=False, reparse=False):
                self.name, self.size, self.mode = name, size, mode
                self.symlink, self.reparse, self.stat_calls = symlink, reparse, 0
            def is_dir(self, *, follow_symlinks=True):
                return stat.S_ISDIR(self.mode)
            def is_symlink(self):
                return self.symlink
            def stat(self, *, follow_symlinks=True):
                self.stat_calls += 1
                if follow_symlinks:
                    raise AssertionError("Do not follow movie links")
                return SimpleNamespace(st_mode=self.mode, st_size=self.size,
                    st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT if self.reparse else 0)

        entries = [Entry(f"{n:05d}.mp4") for n in range(1, 20001)]
        entries += [Entry("20001.mp4", size=0), Entry("20002.mp4", mode=stat.S_IFDIR),
                    Entry("20003.mp4", symlink=True), Entry("20004.mp4", reparse=True),
                    Entry("20005.mp4"), Entry("merged.mp4"), Entry("unfinished.mp4.part")]
        original_stat = Path.stat
        def no_episode_path_stat(path, *args, **kwargs):
            if path.suffix.lower() == ".mp4":
                raise AssertionError("Per-video Path.stat would repeat SMB metadata calls")
            return original_stat(path, *args, **kwargs)

        start = time.perf_counter()
        with patch("hongguo_missing.os.scandir", return_value=nullcontext(iter(entries))) as scan, \
             patch.object(Path, "stat", no_episode_path_stat), \
             patch.object(Path, "is_junction", return_value=False):
            result = self.plan()
        scan.assert_called_once_with(self.folder)
        self.assertEqual(result["present_count"], 20000)
        self.assertEqual(result["numbers"], [20001, 20002, 20003, 20004])
        self.assertEqual([entry.stat_calls for entry in entries[:20000]], [1] * 20000)
        self.assertEqual([entry.stat_calls for entry in entries[20000:]], [1, 1, 0, 1, 0, 0, 0])
        print(f"\n20,000-episode directory fixture: {time.perf_counter() - start:.3f}s, one listing, no per-video Path.stat")

    def test_listing_failure_never_returns_a_partial_missing_plan(self):
        self.intro(6)
        def broken_entries():
            yield SimpleNamespace(name="01.mp4")
            raise OSError("network listing interrupted")
        with patch("hongguo_missing.os.scandir", return_value=nullcontext(broken_entries())):
            with self.assertRaisesRegex(DownloadError, "Chưa đọc đủ danh sách"):
                self.plan()

    def test_legacy_merged_folder_selects_new_tail_and_remembers_existing_tail(self):
        self.intro(3)
        (self.folder / "1-3-merged.mp4").write_bytes(b"merged")
        self.assertEqual(self.plan()["numbers"], [4, 5, 6])
        (self.folder / ".hongguo-series.json").write_text(json.dumps({"version": 1,
            "series_id": self.series.series_id, "preserved_assets": ["简介.txt"]}), encoding="utf-8")
        (self.folder / "05.mp4").write_bytes(b"new")
        plan = self.plan()
        self.assertEqual(plan["numbers"], [4, 6])
        self.assertEqual(plan["strategy"], "new_after_metadata")
        self.assertIn("Chưa kiểm tra", plan["note"])

    def test_own_catalogue_total_never_means_downloaded(self):
        self.intro(6)
        (self.folder / ".hongguo-series.json").write_text(json.dumps({"version": 1,
            "series_id": self.series.series_id, "preserved_assets": []}), encoding="utf-8")
        self.assertEqual(self.plan()["numbers"], list(range(1, 7)))

    def test_nested_matching_episode_directory_is_included_without_moving_it(self):
        nested = self.folder / "su-original"
        nested.mkdir()
        self.intro(6, nested)
        (nested / "02.mp4").write_bytes(b"existing")
        (self.folder / "04.mp4").write_bytes(b"existing")
        plan = self.plan()
        self.assertEqual(plan["numbers"], [1, 3, 5, 6])
        self.assertEqual(plan["target_folder"], str(nested))

    def test_wrong_id_season_and_ambiguous_nested_copies_fail_without_writes(self):
        self.intro(3, title=self.series.title + "第二季")
        with self.assertRaises(DownloadError):
            self.plan()
        self.intro(3)
        (self.folder / ".hongguo-series.json").write_text(json.dumps({"version": 1, "series_id": "7704985117638265919"}))
        with self.assertRaises(DownloadError):
            self.plan()
        (self.folder / ".hongguo-series.json").unlink()
        for name in ("su-one", "su-two"):
            nested = self.folder / name
            nested.mkdir()
            self.intro(3, nested)
        with self.assertRaises(DownloadError):
            self.plan()

    def test_relocated_folder_does_not_use_stale_library_path(self):
        with self.assertRaises(DownloadError):
            plan_missing_episodes(self.series, self.folder, library_root=self.root / "other")

    def test_nested_legacy_baseline_survives_first_download(self):
        nested = self.folder / "su-original"
        nested.mkdir()
        self.intro(3, nested)
        (nested / "1-3-merged.mp4").write_bytes(b"merged")
        (nested / "cover.jpg").write_bytes(b"cover")
        plan = self.plan()
        self.assertEqual(plan["numbers"], [4, 5, 6])
        with patch("hongguo_download_assets.fetch_cover_jpeg") as fetch:
            prepare_series_folder(self.series, nested.parent, target_folder=nested)
        fetch.assert_not_called()
        (nested / "04.mp4").write_bytes(b"new")
        self.assertFalse((self.folder / "简介.txt").exists())
        self.assertEqual(self.plan()["numbers"], [5, 6])

    def test_nested_different_id_cannot_hide_missing_episode_even_with_root_intro(self):
        self.intro(6)
        nested = self.folder / "su-original"
        nested.mkdir()
        self.intro(6, nested)
        (nested / "简介.txt").write_text(f"剧名：{self.series.title}\n剧集ID：7704985117638265919\n简介：故事", encoding="utf-8")
        (nested / "02.mp4").write_bytes(b"wrong-film")
        with self.assertRaises(DownloadError):
            self.plan()

    def test_central_identity_after_cleanup_keeps_generated_catalogue_untrusted_as_count(self):
        self.intro(6)
        (self.folder / ".hongguo-series.json").write_text(json.dumps({"version": 1,
            "series_id": self.series.series_id, "preserved_assets": []}), encoding="utf-8")
        with patch("hongguo_download_state.state_storage_root", return_value=self.root / "app-state"):
            report = cleanup_completed(self.folder, [])
            self.assertFalse(report["errors"])
            self.assertFalse((self.folder / ".hongguo-series.json").exists())
            self.assertTrue(series_manifest_path(self.folder).is_file())
            self.assertEqual(self.plan()["numbers"], list(range(1, 7)))


if __name__ == "__main__":
    unittest.main()
