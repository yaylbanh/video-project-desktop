from pathlib import Path
import os
import stat
import subprocess
import tempfile
import unittest

from folder_delete import delete_folders, validate_delete_targets


class FolderDeleteTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="folder-delete-test-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.root = self.base / "library"
        self.root.mkdir()

    def movie(self, name):
        folder = self.root / name
        folder.mkdir()
        (folder / "nested").mkdir()
        (folder / "nested" / "video.txt").write_text("fixture only", encoding="utf-8")
        return folder

    def junction(self, link, destination):
        if os.name != "nt":
            try:
                link.symlink_to(destination, target_is_directory=True)
            except OSError as exc:
                self.skipTest(str(exc))
            return
        result = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(destination)],
                                capture_output=True, creationflags=0x08000000)
        if result.returncode:
            self.skipTest("Junction creation unavailable")

    def test_deletes_multiple_unicode_trees_and_keeps_unselected_data(self):
        first = self.movie("1 全班修仙")
        second = self.movie("2 phim thứ hai")
        keep = self.movie("keep")
        outside = self.base / "outside.txt"
        outside.write_text("preserve")
        observed = []
        plan = validate_delete_targets(self.root, [first, second, first])
        self.assertEqual(list(plan), [first, second])
        result = delete_folders(self.root, plan, on_deleted=observed.append)
        self.assertEqual(result.deleted, [first, second])
        self.assertEqual(result.errors, [])
        self.assertEqual(observed, [first, second])
        self.assertFalse(first.exists())
        self.assertFalse(second.exists())
        self.assertTrue((keep / "nested" / "video.txt").is_file())
        self.assertEqual(outside.read_text(), "preserve")

    def test_invalid_target_aborts_whole_batch_before_any_deletion(self):
        movie = self.movie("selected")
        outside = self.base / "outside"
        outside.mkdir()
        for bad in [outside, self.root, movie / "nested", movie / "nested" / "video.txt", self.root / "missing"]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                delete_folders(self.root, [movie, bad])
            self.assertTrue((movie / "nested" / "video.txt").exists())
            self.assertTrue(outside.exists())

    def test_empty_batch_is_noop(self):
        keep = self.movie("keep")
        result = delete_folders(self.root, [])
        self.assertEqual(result.deleted, [])
        self.assertEqual(result.errors, [])
        self.assertTrue(keep.exists())

    def test_selected_junction_is_rejected_and_external_data_kept(self):
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "original.txt").write_text("keep")
        link = self.root / "linked"
        self.junction(link, outside)
        with self.assertRaises(ValueError):
            delete_folders(self.root, [link])
        self.assertEqual((outside / "original.txt").read_text(), "keep")
        self.assertTrue(link.exists())

    def test_nested_junction_is_removed_without_following_it(self):
        movie = self.movie("selected")
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "original.txt").write_text("keep")
        self.junction(movie / "linked", outside)
        result = delete_folders(self.root, [movie])
        self.assertEqual(result.deleted, [movie])
        self.assertEqual(result.errors, [])
        self.assertFalse(movie.exists())
        self.assertEqual((outside / "original.txt").read_text(), "keep")

    def test_replaced_target_during_confirmation_is_preserved(self):
        movie = self.movie("selected")
        plan = validate_delete_targets(self.root, [movie])
        original = self.root / "moved-original"
        movie.rename(original)
        movie.mkdir()
        (movie / "new-data.txt").write_text("new")
        with self.assertRaises(ValueError):
            delete_folders(self.root, plan)
        self.assertEqual((movie / "new-data.txt").read_text(), "new")
        self.assertTrue(original.exists())

    def test_replaced_root_during_confirmation_is_preserved(self):
        movie = self.movie("selected")
        plan = validate_delete_targets(self.root, [movie])
        saved_root = self.base / "saved-library"
        self.root.rename(saved_root)
        self.root.mkdir()
        movie.mkdir()
        (movie / "new-data.txt").write_text("new")
        with self.assertRaises(ValueError):
            delete_folders(self.root, plan)
        self.assertEqual((movie / "new-data.txt").read_text(), "new")
        self.assertTrue((saved_root / "selected" / "nested" / "video.txt").exists())

    def test_replaced_later_target_during_batch_is_reported_and_preserved(self):
        first = self.movie("first")
        second = self.movie("second")
        plan = validate_delete_targets(self.root, [first, second])
        def after_deleted(path):
            if path == first:
                second.rename(self.root / "saved-second")
                second.mkdir()
                (second / "new-data.txt").write_text("new")
        result = delete_folders(self.root, plan, on_deleted=after_deleted)
        self.assertEqual(result.deleted, [first])
        self.assertEqual(len(result.errors), 1)
        self.assertEqual(result.errors[0][0], second)
        self.assertEqual((second / "new-data.txt").read_text(), "new")

    def test_mutating_reviewed_selection_is_rejected(self):
        first = self.movie("first")
        second = self.movie("second")
        plan = validate_delete_targets(self.root, [first])
        plan.append(second)
        with self.assertRaises(ValueError):
            delete_folders(self.root, plan)
        self.assertTrue(first.exists())
        self.assertTrue(second.exists())

    @unittest.skipUnless(os.name == "nt", "DOS read-only behavior is Windows-specific")
    def test_readonly_regular_file_is_deleted(self):
        movie = self.movie("selected")
        file = movie / "nested" / "video.txt"
        file.chmod(stat.S_IREAD)
        result = delete_folders(self.root, [movie])
        self.assertEqual(result.deleted, [movie])
        self.assertEqual(result.errors, [])

    @unittest.skipUnless(os.name == "nt", "Windows sharing locks prevent deletion")
    def test_locked_file_reports_failure_and_continues_other_folder(self):
        locked = self.movie("locked")
        other = self.movie("other")
        with (locked / "nested" / "video.txt").open("rb"):
            result = delete_folders(self.root, [locked, other])
        self.assertEqual(result.deleted, [other])
        self.assertEqual(len(result.errors), 1)
        self.assertEqual(result.errors[0][0], locked)
        self.assertTrue((locked / "nested" / "video.txt").exists())

    @unittest.skipUnless(os.name == "nt", "DOS read-only attributes are shared between hard links")
    def test_readonly_hard_link_does_not_change_external_attributes(self):
        movie = self.movie("selected")
        outside = self.base / "external.txt"
        outside.write_text("keep")
        link = movie / "external-hard-link.txt"
        os.link(outside, link)
        outside.chmod(stat.S_IREAD)
        try:
            result = delete_folders(self.root, [movie])
            self.assertEqual(result.deleted, [])
            self.assertEqual(len(result.errors), 1)
            self.assertEqual(outside.read_text(), "keep")
            self.assertTrue(outside.stat().st_file_attributes & stat.FILE_ATTRIBUTE_READONLY)
        finally:
            outside.chmod(stat.S_IWRITE)


if __name__ == "__main__":
    unittest.main()
