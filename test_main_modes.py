"""Edition boundaries, isolated settings and Sell download policy routing."""
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
import builtins
import json
import runpy
import sys
import tempfile
import tkinter as tk
from tkinter import ttk
import unittest
from unittest.mock import Mock, call, patch

import main
from hongguo_daily_ui import HongguoDailyPanel, MODE_DAY, MODE_RANK
from test_hongguo_daily_ui import wait_daily_view


class EditionUITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="sell-edition-test-")
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name).resolve()
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(main, "APP_DIR", self.path))
        self.stack.enter_context(patch.object(main, "SETTINGS_PATH", self.path / "data/settings.json"))
        self.stack.enter_context(patch.object(main, "DEFAULT_ROOT", self.path / "missing-old-drive"))
        self.stack.enter_context(patch.object(main.ProjectManagerApp, "_thumbnail_worker"))
        self.stack.enter_context(patch.object(HongguoDailyPanel, "_check_hg"))
        self.stack.enter_context(patch.object(HongguoDailyPanel, "_schedule_auto"))
        self.root = tk.Tk()
        self.root.withdraw()
        self.app = None

    def tearDown(self):
        if self.app and self.app.hongguo_download_panel:
            close = getattr(self.app.hongguo_download_panel, "close", None)
            if close:
                close()
        if self.app and self.app.hongguo_daily_panel:
            panel = self.app.hongguo_daily_panel
            panel.close()
            if panel._view_thread is not None:
                panel._view_thread.join(timeout=8)
        for callback in self.root.tk.call("after", "info"):
            self.root.after_cancel(callback)
        self.root.destroy()

    def test_disabled_downloader_has_no_tab_controls_or_callbacks(self):
        imported = []
        original = builtins.__import__
        def guarded(name, *args, **kwargs):
            imported.append(name)
            if name in {"hongguo_download_ui", "hongguo_download_queue", "hongguo_download_media"}:
                raise AssertionError("Disabled downloads must not import the downloader")
            return original(name, *args, **kwargs)
        with patch("builtins.__import__", side_effect=guarded):
            self.app = main.ProjectManagerApp(self.root, downloads_enabled=False)
        app = self.app
        self.assertEqual(self.root.title(), "Video Project Manager")
        self.assertEqual(len(app.notebook.tabs()), 2)
        self.assertIsNone(app.hongguo_download_panel)
        self.assertNotIn("hongguo_download_ui", imported)
        panel = app.hongguo_daily_panel
        self.assertIsNotNone(panel)
        self.assertIsNone(panel.on_download)
        self.assertIsNone(panel.download_button)
        self.assertIsNone(panel.missing_button)
        def buttons(widget):
            for child in widget.winfo_children():
                if isinstance(child, ttk.Button):
                    yield str(child["text"])
                yield from buttons(child)
        labels = list(buttons(panel))
        self.assertNotIn("Tìm phim để tải", labels)
        self.assertIn("Chọn kênh…", labels)
        self.assertTrue(any("bảng xếp hạng" in label for label in labels))
        callback = Mock()
        panel.on_download = callback  # Direct handler calls remain disabled too.
        panel.download_selected_movie()
        panel.download_missing_movies()
        panel.find_movie_to_download()
        callback.assert_not_called()
        app.open_hongguo_download({"url": "https://example.invalid/movie"})

    def test_disabled_downloader_keeps_daily_rank_channel_views_and_uses_neutral_default(self):
        from hongguo_download_library import set_movie_channel
        self.app = main.ProjectManagerApp(self.root, downloads_enabled=False)
        self.assertEqual(self.app.download_root, self.path / "Movies")
        self.assertTrue(self.app.download_root.is_dir())
        panel = self.app.hongguo_daily_panel
        row = {"series_id": "7999999999999999901", "title": "云端仙途", "content_type": "comic-drama",
               "tags": [], "episode_count": 20, "score": None, "collects": None, "visible_local": None}
        set_movie_channel(panel.store.data_dir, "Cáo", series_id=row["series_id"], title=row["title"])
        panel.store.list_titles = Mock(return_value=[row])
        panel.store.recommendation_rows = Mock(return_value=[row])
        panel.store.rank_rows = Mock(return_value=[row])
        for mode in (MODE_DAY, MODE_RANK):
            panel.mode_var.set(mode)
            panel.refresh()
            wait_daily_view(self.root, panel)
            self.assertEqual(panel.tree.set(row["series_id"], "channel"), "Cáo")
        self.assertIn("channel", self.app.main_tree["columns"])

    def test_default_full_edition_still_builds_download_tab_and_callback(self):
        def panel(parent, *_args, **_kwargs):
            return ttk.Frame(parent)
        with patch("hongguo_download_ui.HongguoDownloadPanel", side_effect=panel) as factory:
            self.app = main.ProjectManagerApp(self.root)
        self.assertTrue(self.app.downloads_enabled)
        self.assertEqual(self.root.title(), "Video Project Manager")
        self.assertEqual(len(self.app.notebook.tabs()), 3)
        factory.assert_called_once()
        self.assertIsNone(factory.call_args.kwargs["max_episode_number"])
        self.assertEqual(self.app.hongguo_daily_panel.on_download, self.app.open_hongguo_download)
        self.assertIsNotNone(self.app.hongguo_daily_panel.download_button)

    def test_sell_exposes_real_download_tab_with_fixed_queue_policy_and_own_folder(self):
        from test_hongguo_download_ui import FakeQueue
        queue = self.stack.enter_context(patch("hongguo_download_ui.DownloadQueue", return_value=FakeQueue()))
        self.stack.enter_context(patch("hongguo_download_ui.close_playback_client"))
        main.DEFAULT_ROOT.mkdir()
        self.app = main.ProjectManagerApp(self.root, sell_mode=True)
        app = self.app
        self.assertTrue(app.downloads_enabled)
        self.assertEqual(len(app.notebook.tabs()), 3)
        self.assertEqual(self.root.title(), "Video Project Manager")
        self.assertEqual(app.download_root, self.path / "Movies")
        self.assertEqual(Path(app.hongguo_download_panel.folder_var.get()), self.path / "Movies")
        queue.assert_called_once_with(self.path / "data/hongguo", max_workers=10, max_episode_number=3)
        self.assertEqual(app.hongguo_daily_panel.on_download, app.open_hongguo_download)
        self.assertIsNotNone(app.hongguo_daily_panel.download_button)
        self.assertIsNotNone(app.hongguo_daily_panel.missing_button)
        self.assertEqual(app.hongguo_daily_panel.hongguo_search_button["text"], "Quét trên Hongguo")

    def test_sell_preserves_valid_selected_root_but_rejects_missing_saved_root(self):
        chosen = self.path / "my-library"
        chosen.mkdir()
        main.SETTINGS_PATH.parent.mkdir(parents=True)
        main.SETTINGS_PATH.write_text(json.dumps({"download_root": str(chosen)}), encoding="utf-8")
        app = main.ProjectManagerApp.__new__(main.ProjectManagerApp)
        app.downloads_enabled = True
        app.sell_mode = True
        self.assertEqual(app._load_download_root(), chosen)
        main.SETTINGS_PATH.write_text(json.dumps({"download_root": str(self.path / "absent")}), encoding="utf-8")
        self.assertEqual(app._load_download_root(), self.path / "Movies")


class EditionLaunchTests(unittest.TestCase):
    def test_download_search_cli_opens_name_search_without_resuming_queue(self):
        app = SimpleNamespace(downloads_enabled=True, open_hongguo_download=Mock(),
                              hongguo_download_panel=Mock(), status_var=Mock())
        query = "满门炮灰，唯有小师弟是个祸害"
        self.assertTrue(main.open_download_request(app, ["--download-search", " " + query + " "]))
        app.open_hongguo_download.assert_called_once_with({"search_query": query})
        app.hongguo_download_panel.start_queue.assert_not_called()

    def test_download_search_cli_requires_query_and_preserves_url_precedence(self):
        app = SimpleNamespace(downloads_enabled=True, open_hongguo_download=Mock(), status_var=Mock())
        for arguments in (["--download-search"], ["--download-search", "--resume-downloads"],
                          ["--download-search", ""], ["--download-search", "   "]):
            with self.subTest(arguments=arguments):
                self.assertFalse(main.open_download_request(app, arguments))
        app.open_hongguo_download.assert_not_called()
        app.status_var.set.assert_called_with("Thiếu tên phim sau --download-search.")
        self.assertTrue(main.open_download_request(app, ["--download-search", "电影", "--download-url", "https://example.invalid/movie"]))
        app.open_hongguo_download.assert_called_once_with({"url": "https://example.invalid/movie"})

    def test_full_main_schedules_download_search_after_app_initialization(self):
        with tempfile.TemporaryDirectory() as directory:
            root, app = Mock(), Mock()
            query = "满门炮灰，唯有小师弟是个祸害"
            with patch.object(main, "APP_DIR", Path(directory)), \
                    patch.object(main, "RotatingFileHandler", return_value=Mock()), \
                    patch.object(main.logging, "basicConfig"), \
                    patch.object(main.tk, "Tk", return_value=root), \
                    patch.object(main, "TkGarbageCollector"), \
                    patch.object(main, "ProjectManagerApp", return_value=app), \
                    patch("hongguo_windows.parse_notification_request", return_value=None), \
                    patch.object(sys, "argv", ["app.exe", "--download-search", query]):
                main.main()
                root.after.assert_called_once()
                self.assertEqual(root.after.call_args.args[0], 0)
                app.open_hongguo_download.assert_not_called()
                root.after.call_args.args[1]()
                app.open_hongguo_download.assert_called_once_with({"search_query": query})
                app.hongguo_download_panel.start_queue.assert_not_called()
                root.mainloop.assert_called_once()

    def test_disabled_downloader_rejects_download_cli_dispatch(self):
        app = SimpleNamespace(downloads_enabled=False, open_hongguo_download=Mock(),
                              hongguo_download_panel=Mock(), notebook=Mock(), status_var=Mock())
        self.assertFalse(main.open_download_request(app, ["--download-url", "https://example.invalid/movie"]))
        self.assertFalse(main.open_download_request(app, ["--download-search", "电影"]))
        self.assertFalse(main.resume_download_request(app, ["--resume-downloads"]))
        app.open_hongguo_download.assert_not_called()
        app.hongguo_download_panel.start_queue.assert_not_called()
        app.notebook.select.assert_not_called()

    def test_sell_launcher_selects_sell_policy(self):
        with patch("main.main") as launch:
            runpy.run_path(str(Path(main.__file__).with_name("main_sell.py")), run_name="__main__")
        launch.assert_called_once_with(sell_mode=True)

    def test_disabled_downloader_main_uses_own_data_and_never_schedules_cli_downloads(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "sell"
            root = Mock()
            with patch.object(main, "APP_DIR", Path(directory) / "full"), \
                    patch.object(main, "SETTINGS_PATH", Path(directory) / "full/data/settings.json"), \
                    patch.object(main, "sell_app_dir", return_value=target), \
                    patch.object(main, "RotatingFileHandler", return_value=Mock()), \
                    patch.object(main.logging, "basicConfig"), \
                    patch.object(main.tk, "Tk", return_value=root), \
                    patch.object(main, "TkGarbageCollector") as collector, \
                    patch.object(main, "ProjectManagerApp") as app, \
                    patch("hongguo_windows.parse_notification_request", return_value=None), \
                    patch.object(sys, "argv", ["sell.exe", "--download-url", "https://example.invalid/movie",
                                               "--download-search", "电影", "--resume-downloads"]):
                startup = Mock()
                startup.attach_mock(collector, "collector")
                startup.attach_mock(app, "app")
                main.main(downloads_enabled=False)
                self.assertEqual(main.APP_DIR, target)
                self.assertEqual(main.SETTINGS_PATH, target / "data/settings.json")
                self.assertTrue((target / "data/hongguo").is_dir())
            app.assert_called_once_with(root, downloads_enabled=False, sell_mode=False)
            collector.assert_called_once_with(root)
            collector.return_value.stop.assert_called_once()
            self.assertEqual(startup.mock_calls, [call.collector(root),
                             call.app(root, downloads_enabled=False, sell_mode=False), call.collector().stop()])
            root.after.assert_not_called()
            root.mainloop.assert_called_once()

    def test_sell_main_isolates_data_and_keeps_policy_when_cli_resumes_downloads(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "sell"
            root = Mock()
            app = SimpleNamespace(downloads_enabled=True, sell_mode=True, open_hongguo_download=Mock(),
                                  hongguo_download_panel=Mock(), notebook=Mock(), status_var=Mock())
            with patch.object(main, "APP_DIR", Path(directory) / "full"), \
                    patch.object(main, "SETTINGS_PATH", Path(directory) / "full/data/settings.json"), \
                    patch.object(main, "sell_app_dir", return_value=target), \
                    patch.object(main, "RotatingFileHandler", return_value=Mock()), \
                    patch.object(main.logging, "basicConfig"), \
                    patch.object(main.tk, "Tk", return_value=root), \
                    patch.object(main, "TkGarbageCollector"), \
                    patch.object(main, "ProjectManagerApp", return_value=app) as factory, \
                    patch("hongguo_windows.parse_notification_request", return_value=None), \
                    patch.object(sys, "argv", ["sell.exe", "--download-search", "电影", "--resume-downloads"]):
                main.main(sell_mode=True)
                self.assertEqual(main.APP_DIR, target)
                self.assertEqual(main.SETTINGS_PATH, target / "data/settings.json")
                self.assertTrue((target / "data/hongguo").is_dir())
                factory.assert_called_once_with(root, downloads_enabled=True, sell_mode=True)
                self.assertEqual(root.after.call_count, 2)
                for callback in root.after.call_args_list:
                    callback.args[1]()
                app.open_hongguo_download.assert_called_once_with({"search_query": "电影"})
                app.hongguo_download_panel.start_queue.assert_called_once_with()
                self.assertFalse((Path(directory) / "full/data").exists())

    def test_headless_scan_does_not_install_gui_collection(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(main, "APP_DIR", Path(directory)), \
                    patch.object(main, "RotatingFileHandler", return_value=Mock()), \
                    patch.object(main.logging, "basicConfig"), \
                    patch.object(main, "run_hongguo_scan", return_value=0) as scan, \
                    patch.object(main, "TkGarbageCollector") as collector, \
                    patch.object(main.tk, "Tk") as root, \
                    patch.object(sys, "argv", ["app.exe", "--hongguo-scan"]):
                with self.assertRaises(SystemExit) as exit_result:
                    main.main()
                self.assertEqual(exit_result.exception.code, 0)
                scan.assert_called_once_with(downloads_enabled=True, sell_mode=False)
                collector.assert_not_called()
                root.assert_not_called()


if __name__ == "__main__":
    unittest.main()
