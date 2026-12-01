"""Watch-list Delete delegates explicit local paths; never removes real data."""
from pathlib import Path
from types import SimpleNamespace
import tempfile
import tkinter as tk
from tkinter import ttk
import unittest
from unittest.mock import Mock, patch

from hongguo_watch_ui import HongguoWatchPanel


class WatchDeleteUITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="watch-delete-ui-")
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name).resolve()
        self.root = tk.Tk()
        self.root.geometry("1300x820+30000+30000")
        ttk.Style(self.root).configure("Hongguo.Treeview", rowheight=40)

    def tearDown(self):
        for timer in self.root.tk.call("after", "info"):
            self.root.tk.call("after", "cancel", timer)
        self.root.destroy()

    def event(self, key, folders):
        return {"event_key": key, "kind": "new_season", "series_id": "7683155931336559678",
                "title": key, "local_folders": folders, "local_season": 4, "source_season": 5}

    def entry(self, name, base="same-family"):
        return {"folder_path": str(self.folder / name), "folder_name": name, "title": name,
                "base_title": base, "season": 1}

    def panel(self, *, events=None, entries=None, families=None):
        store = Mock()
        store.list_updates.return_value = events or []
        store.watch_details.return_value = {"entries": entries or [], "families": families or [], "confirmed": [], "ambiguous": []}
        store.list_movies.return_value = []
        store.watch_summary.return_value = {"root": str(self.folder)}
        store.metadata.return_value = {}
        store.settings.return_value = {"content_types": ["comic-drama"], "deep_search": False}
        store.list_agent_reviews.return_value = []
        owner = SimpleNamespace(store=store, status_var=tk.StringVar(self.root, "Sẵn sàng"), busy=False,
                                local_delete_busy=False, delete_local_folders=Mock(), scan_now=lambda: None)
        panel = HongguoWatchPanel(self.root, owner)
        panel.pack(fill="both", expand=True)
        self.root.update()
        return panel

    def test_multi_update_selection_delegates_all_known_local_seasons_once(self):
        paths = [str(self.folder / f"171.{season} 清冷师尊第{season}季") for season in (1, 2, 3)]
        events = [self.event("season:one:5", paths[:2]), self.event("episodes:one:60", paths[1:]),
                  self.event("source-only", [])]
        panel = self.panel(events=events)
        panel.updates.selection_set([event["event_key"] for event in events])
        panel.delete_local_button.invoke()
        panel.owner.delete_local_folders.assert_called_once_with(paths)
        self.assertEqual(str(panel.updates["selectmode"]), "extended")
        self.assertEqual(str(panel.library["selectmode"]), "extended")

    def test_library_selected_season_expands_only_exact_known_family(self):
        entries = [self.entry("171.1 第一季"), self.entry("171.2 第二季"), self.entry("171.3 第三季"),
                   self.entry("172.1 名字相似但另一部", base="different-family")]
        family = {"base_title": "same-family", "matched": True,
                  "local_folders": [entry["folder_path"] for entry in entries[:2]], "source_movies": []}
        panel = self.panel(entries=entries, families=[family])
        panel.tabs.select(1)
        panel.library.selection_set(entries[1]["folder_path"])
        panel.delete_selected_local_movies()
        panel.owner.delete_local_folders.assert_called_once_with(
            [entries[1]["folder_path"], entries[0]["folder_path"], entries[2]["folder_path"]])
        self.assertNotIn(entries[3]["folder_path"], panel.owner.delete_local_folders.call_args.args[0])

    def test_library_without_family_metadata_can_use_explicit_update_family_paths(self):
        entry = self.entry("171.1 第一季", base=None)
        other = str(self.folder / "171.2 第二季")
        event = self.event("season:one:3", [entry["folder_path"], other])
        panel = self.panel(entries=[entry], events=[event])
        panel.tabs.select(1)
        panel.library.selection_set(entry["folder_path"])
        panel.delete_selected_local_movies()
        panel.owner.delete_local_folders.assert_called_once_with([entry["folder_path"], other])

    def test_keyboard_delete_requires_focused_visible_local_table(self):
        path = str(self.folder / "171.1 第一季")
        event = self.event("season:one:3", [path])
        panel = self.panel(events=[event])
        panel.updates.selection_set(event["event_key"])
        key_event = SimpleNamespace(widget=panel.updates)
        with patch.object(panel, "focus_get", return_value=panel.library):
            panel.delete_selected_local_movies(key_event)
        panel.owner.delete_local_folders.assert_not_called()
        panel.tabs.select(1)
        self.root.update()
        with patch.object(panel, "focus_get", return_value=panel.updates):
            panel.delete_selected_local_movies(key_event)
        panel.owner.delete_local_folders.assert_not_called()
        panel.tabs.select(0)
        self.root.update()
        with patch.object(panel, "focus_get", return_value=panel.updates):
            panel.delete_selected_local_movies(key_event)
        panel.owner.delete_local_folders.assert_called_once_with([path])

    def test_busy_empty_and_web_only_rows_do_not_delegate_deletion(self):
        event = self.event("season:web-only:5", [])
        panel = self.panel(events=[event])
        with patch("hongguo_watch_ui.messagebox.showinfo") as info:
            panel.delete_selected_local_movies()
            panel.updates.selection_set(event["event_key"])
            panel.delete_selected_local_movies()
        self.assertEqual(info.call_count, 2)
        panel.owner.delete_local_folders.assert_not_called()
        panel.update_records[event["event_key"]]["local_folders"] = [str(self.folder / "local")]
        panel.owner.local_delete_busy = True
        panel.delete_selected_local_movies()
        panel.owner.delete_local_folders.assert_not_called()
        panel.owner.local_delete_busy = False
        panel.tabs.select(2)
        with patch("hongguo_watch_ui.messagebox.showinfo") as info:
            panel.delete_selected_local_movies()
        info.assert_called_once()
        panel.owner.delete_local_folders.assert_not_called()

    def test_refresh_preserves_multi_selection_focus_and_cover_does_not_mix_folders(self):
        first = self.event("season:first:5", [str(self.folder / "first")])
        second = self.event("season:second:5", [str(self.folder / "second")])
        entries = [self.entry("171.1 第一季"), self.entry("171.2 第二季")]
        panel = self.panel(events=[first, second], entries=entries)
        panel.updates.selection_set([first["event_key"], second["event_key"]])
        panel.updates.focus(second["event_key"])
        panel.select_update()
        self.assertEqual(panel.selected_movie["event_key"], second["event_key"])
        selected_folder = panel.selected_folder
        key = tuple(first["local_folders"])
        panel._cover_cache[key] = (None, "first", first["local_folders"][0], 0)
        panel._apply_cover(panel.updates, first["event_key"], key)
        self.assertEqual(panel.selected_folder, selected_folder)
        panel.library.selection_set([entry["folder_path"] for entry in entries])
        panel.library.focus(entries[1]["folder_path"])
        panel.refresh()
        self.assertEqual(panel.updates.selection(), (first["event_key"], second["event_key"]))
        self.assertEqual(panel.updates.focus(), second["event_key"])
        self.assertEqual(panel.library.selection(), tuple(entry["folder_path"] for entry in entries))
        self.assertEqual(panel.library.focus(), entries[1]["folder_path"])
        panel.select_local()
        self.assertEqual(panel.selected_folder, entries[1]["folder_path"])


if __name__ == "__main__":
    unittest.main()
