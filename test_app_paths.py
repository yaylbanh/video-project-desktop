from pathlib import Path
from tempfile import TemporaryDirectory
import os
import unittest
from unittest.mock import patch

from app_paths import resolve_app_dir


class AppPathsTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(prefix="app-paths-test-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.source = self.base / "source thư viện"
        self.source.mkdir()
        self.installed = self.source / "dist" / "VideoProjectManagerPortable"

    def install(self, *, executable=True, database=True):
        self.installed.mkdir(parents=True, exist_ok=True)
        if executable:
            (self.installed / "VideoProjectManagerPortable.exe").write_bytes(b"fixture")
        if database:
            data = self.installed / "data" / "hongguo"
            data.mkdir(parents=True, exist_ok=True)
            (data / "hongguo.sqlite3").write_bytes(b"fixture")

    def test_unbuilt_source_keeps_existing_source_data_without_creating_dist(self):
        self.assertEqual(resolve_app_dir(self.source), self.source)
        self.assertFalse((self.source / "dist").exists())

    def test_source_and_installed_launch_share_installed_data(self):
        self.install()
        self.assertEqual(resolve_app_dir(self.source), self.installed)
        self.assertEqual(resolve_app_dir(self.source, frozen=True,
                                        executable=self.installed / "VideoProjectManagerPortable.exe"), self.installed)

    def test_executable_without_database_does_not_redirect_source(self):
        self.install(database=False)
        self.assertEqual(resolve_app_dir(self.source), self.source)
        self.assertFalse((self.installed / "data").exists())

    def test_database_without_executable_does_not_redirect_source(self):
        self.install(executable=False)
        self.assertEqual(resolve_app_dir(self.source), self.source)

    def test_directory_with_expected_executable_name_is_not_an_install(self):
        self.install(executable=False)
        (self.installed / "VideoProjectManagerPortable.exe").mkdir()
        self.assertEqual(resolve_app_dir(self.source), self.source)

    def test_frozen_moved_copy_uses_own_directory_even_when_source_install_exists(self):
        self.install()
        moved = self.base / "other drive thư mục" / "VideoProjectManagerPortable.exe"
        self.assertEqual(resolve_app_dir(self.source, frozen=True, executable=moved), moved.parent)
        self.assertFalse(moved.parent.exists())

    def test_frozen_defaults_to_running_executable_location(self):
        executable = self.base / "portable" / "VideoProjectManagerPortable.exe"
        with patch("app_paths.sys.executable", str(executable)):
            self.assertEqual(resolve_app_dir(self.source, frozen=True), executable.parent)

    def test_source_resolution_does_not_follow_process_working_directory(self):
        self.install()
        elsewhere = self.base / "unrelated working directory"
        elsewhere.mkdir()
        old = Path.cwd()
        try:
            os.chdir(elsewhere)
            self.assertEqual(resolve_app_dir(self.source), self.installed)
            self.assertFalse((elsewhere / "data").exists())
        finally:
            os.chdir(old)


if __name__ == "__main__":
    unittest.main()
