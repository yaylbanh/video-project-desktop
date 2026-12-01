"""Local cover previews in real Tk widgets, using only temporary fixtures."""
from pathlib import Path
from types import SimpleNamespace
import tempfile
import threading
import time
import tkinter as tk
from tkinter import ttk
import unittest
from unittest.mock import Mock, patch

from PIL import Image

import hongguo_watch_ui as watch_ui


class WatchCoverUITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="watch-cover-ui-")
        self.addCleanup(self.temp.cleanup)
        self.library_root = Path(self.temp.name).resolve()
        self.root = tk.Tk()
        # Keep the actual widgets mapped for viewport testing, off the screen.
        self.root.geometry("1300x820+30000+30000")
        ttk.Style(self.root).configure("Hongguo.Treeview", rowheight=40)

    def tearDown(self):
        for timer in self.root.tk.call("after", "info"):
            self.root.tk.call("after", "cancel", timer)
        self.root.destroy()

    def panel(self, *, events=None, entries=None):
        store = Mock()
        store.list_updates.return_value = events or []
        store.watch_details.return_value = {"entries": entries or [], "confirmed": [], "families": [], "ambiguous": []}
        store.list_movies.return_value = []
        store.watch_summary.return_value = {"root": str(self.library_root)}
        store.metadata.return_value = {}
        store.settings.return_value = {"deep_search": False, "content_types": ["comic-drama", "ai-drama"]}
        store.list_agent_reviews.return_value = []
        owner = SimpleNamespace(store=store, status_var=tk.StringVar(self.root, "Sẵn sàng"), busy=False, scan_now=lambda: None)
        panel = watch_ui.HongguoWatchPanel(self.root, owner)
        panel.pack(fill="both", expand=True)
        self.root.update()
        return panel

    def wait_for(self, predicate, timeout=3):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            self.root.update()
            if predicate():
                return
            time.sleep(0.01)
        self.fail("Timed out waiting for the fixture's asynchronous local cover")

    def pump(self, seconds=0.3):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.root.update()
            time.sleep(0.01)

    def test_update_uses_highest_local_season_cover_and_keeps_it_after_refresh(self):
        first = self.library_root / "171.1 清冷师尊的白月光第一季"
        fourth = self.library_root / "171.4 清冷师尊的白月光第四季"
        for folder, color in [(first, "red"), (fourth, "blue")]:
            folder.mkdir()
            Image.new("RGB", (128, 168), color).save(folder / "cover.png")
        event = {"event_key": "season:清冷师尊的白月光:5", "kind": "new_season",
                 "title": "清冷师尊的白月光第五季", "series_id": "7683155931336559678",
                 "local_folders": [str(fourth), str(first)], "local_season": 4, "source_season": 5,
                 "first_seen": "2026-10-27T21:19:18+07:00",
                 "cover_url": "https://example.invalid/source-cover-must-not-be-downloaded.jpg"}
        with patch("urllib.request.urlopen", side_effect=AssertionError("Local covers must not use HTTP")) as network:
            panel = self.panel(events=[event])
            panel.updates.selection_set(event["event_key"])
            panel.select_update()
            self.wait_for(lambda: panel.updates.item(event["event_key"], "image"))
            key = tuple(event["local_folders"])
            photo = panel._cover_cache[key][0]
            self.assertEqual((photo.width(), photo.height()), (64, 84))
            self.assertEqual(tuple(self.root.tk.call(str(photo), "get", 32, 42)), (0, 0, 255))
            self.assertTrue(panel.updates.set(event["event_key"], "local").startswith("171.4 "))
            self.assertEqual(panel.selected_folder, str(fourth))
            image_name = panel.updates.item(event["event_key"], "image")
            panel.refresh()
            self.root.update()
            self.assertEqual(panel.updates.selection(), (event["event_key"],))
            self.assertEqual(panel.updates.item(event["event_key"], "image"), image_name)
            self.assertIs(panel._cover_cache[key][0], photo)
            network.assert_not_called()

    def test_library_loads_only_visible_rows_and_defers_missing_folder_reads(self):
        entries = [{"folder_path": str(self.library_root / f"{i:03d} 未下载的电影"),
                    "folder_name": f"{i:03d} 未下载的电影", "title": "未下载的电影", "season": 1}
                   for i in range(180)]
        original_is_dir = Path.is_dir
        reads = []
        main_thread = threading.get_ident()

        def observed_is_dir(path):
            if path.parent == self.library_root:
                reads.append((str(path), threading.get_ident()))
            return original_is_dir(path)

        with patch.object(Path, "is_dir", observed_is_dir), patch("urllib.request.urlopen") as network:
            panel = self.panel(entries=entries)
            self.pump()
            self.assertEqual(reads, [], "Hidden library rows must not probe all180 missing folders")
            panel.tabs.select(1)
            self.wait_for(lambda: bool(reads))
            self.pump()
            first_reads = {path for path, _thread in reads}
            self.assertIn(entries[0]["folder_path"], first_reads)
            self.assertNotIn(entries[-1]["folder_path"], first_reads)
            self.assertLess(len(first_reads), 12)
            self.assertTrue(all(thread != main_thread for _path, thread in reads))
            panel.library.yview_moveto(1)
            self.wait_for(lambda: entries[-1]["folder_path"] in {path for path, _thread in reads})
            self.assertLess(len({path for path, _thread in reads}), 25)
            self.assertEqual(len(panel.library.get_children()), 180)
            network.assert_not_called()


if __name__ == "__main__":
    unittest.main()
