"""Folder selection/deletion UI regressions using only an isolated temp library."""
from pathlib import Path
import gc
from types import SimpleNamespace
import queue
import tempfile
import time
import tkinter as tk
from tkinter import ttk
import unittest
from unittest.mock import Mock, patch

import main


class MainFolderUITests(unittest.TestCase):
    def setUp(self):
        # Dispose previous Tk interpreters on the main thread before this
        # test starts filesystem worker threads (Windows Tcl requirement).
        gc.collect()
        self.temporary = tempfile.TemporaryDirectory(prefix="video-folder-ui-")
        self.library = (Path(self.temporary.name) / "library").resolve()
        self.library.mkdir()
        self.folders = [self.library / name for name in ("01 保留一", "02 删除二", "03 保留三", "04 删除四")]
        for folder in self.folders:
            (folder / "nested").mkdir(parents=True)
            (folder / "nested" / "video.mp4").write_bytes(b"test video fixture")
            (folder / "subtitle.srt").write_text("fixture", encoding="utf-8")
        self.root = tk.Tk()
        # Map the test UI outside every normal desktop; no real mouse/keyboard
        # injection, production settings, network, or application startup.
        self.root.overrideredirect(True)
        self.root.geometry("1000x640+30000+30000")
        self.app = main.ProjectManagerApp.__new__(main.ProjectManagerApp)
        app = self.app
        app.root = self.root
        app.channel_data_dir = Path(self.temporary.name) / "channel-data"
        app.download_root = self.library
        app.scanner = main.Scanner(self.library)
        app.thumbs = main.ThumbnailCache()
        app.search_var = tk.StringVar(self.root, "")
        app.root_path_var = tk.StringVar(self.root, str(self.library))
        app.status_var = tk.StringVar(self.root, "")
        app.selected_folder_path = None
        app.gallery_popup = None
        app.gallery_popup_image = None
        app.gallery_photos = []
        app._thumb_jobs = queue.Queue()
        app._thumb_results = queue.Queue()
        app._thumb_generation = 0
        app._folder_photos = {}
        app._deleting_folders = False
        app._confirming_folder_delete = False
        app._folder_delete_results = queue.Queue()
        app.hongguo_daily_panel = SimpleNamespace(store=SimpleNamespace(forget_local=Mock()), refresh=Mock())
        app.style = ttk.Style(self.root)
        app.style.theme_use("clam")
        app._configure_styles()
        toolbar = ttk.Frame(self.root)
        toolbar.pack(fill="x")
        app.search_entry = ttk.Entry(toolbar, textvariable=app.search_var)
        app.search_entry.pack(side="left")
        app.clear_search_button = ttk.Button(toolbar, text="clear")
        app.choose_root_button = ttk.Button(toolbar, text="root")
        app.rescan_button = ttk.Button(toolbar, text="rescan")
        for button in (app.clear_search_button, app.choose_root_button, app.rescan_button):
            button.pack(side="left")
        frame = ttk.Frame(self.root)
        frame.pack(fill="both", expand=True)
        app._build_main_view(frame)
        app._apply_tree_tags()
        app._copy_to_clipboard = Mock()
        app.refresh_main_view()
        self.root.update()

    def tearDown(self):
        if self.app._deleting_folders:
            self.wait_for_deletion()
        for timer in self.root.tk.call("after", "info"):
            self.root.tk.call("after", "cancel", timer)
        self.root.destroy()
        self.temporary.cleanup()

    def click(self, folder, *, state=0, column="folder"):
        row = str(folder)
        self.app.main_tree.see(row)
        self.root.update()
        x, y, width, height = self.app.main_tree.bbox(row, column)
        self.app.main_tree.event_generate("<ButtonPress-1>", x=x + min(8, width // 2), y=y + height // 2, state=state)
        self.app.main_tree.event_generate("<ButtonRelease-1>", x=x + min(8, width // 2), y=y + height // 2, state=state)
        self.root.update()

    def select(self, *folders):
        self.app.main_tree.selection_set([str(folder) for folder in folders])
        self.app.main_tree.focus(str(folders[-1]))
        self.root.update()

    def wait_for_deletion(self):
        deadline = time.monotonic() + 5
        while self.app._deleting_folders and time.monotonic() < deadline:
            self.root.update()
            time.sleep(0.01)
        self.assertFalse(self.app._deleting_folders, "temporary-folder deletion worker did not finish")
        self.root.update()

    def test_native_ctrl_click_adds_and_removes_rows_without_autocopy(self):
        first, _, third, _ = self.folders
        self.click(first)
        self.app._copy_to_clipboard.assert_called_once_with(first.name, f"Đã copy: {first.name}")
        self.click(third, state=0x0004)
        self.assertEqual(set(self.app.main_tree.selection()), {str(first), str(third)})
        self.assertEqual(self.app._copy_to_clipboard.call_count, 1)
        self.click(first, state=0x0004)
        self.assertEqual(self.app.main_tree.selection(), (str(third),))
        self.assertEqual(self.app._copy_to_clipboard.call_count, 1)

    def test_refresh_queues_cover_scan_without_reading_folder_contents_on_ui(self):
        with patch.object(self.app.scanner, "list_images", side_effect=AssertionError("filesystem scan on UI")):
            self.app.refresh_main_view()
        self.assertEqual(len(self.app.main_tree.get_children()), 4)
        jobs = [self.app._thumb_jobs.get_nowait() for _ in range(4)]
        self.assertTrue(all(generation == self.app._thumb_generation and paths is None
                            for generation, _folder, paths in jobs))

    def test_superseded_cover_jobs_and_search_timers_are_coalesced(self):
        self.app._schedule_main_search()
        first = self.app._main_search_job
        self.app._schedule_main_search()
        second = self.app._main_search_job
        self.assertNotEqual(first, second)
        self.assertNotIn(first, self.root.tk.call("after", "info"))
        self.app.search_var.set("保留")
        self.app.refresh_main_view()
        self.assertIsNone(self.app._main_search_job)
        self.assertEqual(len(self.app.main_tree.get_children()), 2)
        self.assertEqual(self.app._thumb_jobs.qsize(), 2)

    def test_stale_thumbnail_job_does_not_scan_and_results_carry_image_paths(self):
        class Finished(Exception):
            pass
        folder = str(self.folders[0])
        image = self.folders[0] / "cover.png"
        main.Image.new("RGB", (20, 20)).save(image)
        generation = self.app._thumb_generation
        jobs = Mock()
        jobs.get.side_effect = [(generation - 1, folder, None), (generation, folder, None), Finished()]
        self.app._thumb_jobs = jobs
        with patch.object(self.app.scanner, "list_images", wraps=self.app.scanner.list_images) as scan:
            with self.assertRaises(Finished):
                self.app._thumbnail_worker()
        scan.assert_called_once_with(Path(folder))
        actual_generation, actual_folder, canvas, paths = self.app._thumb_results.get_nowait()
        self.assertEqual((actual_generation, actual_folder, paths), (generation, folder, [image]))
        self.assertIsNotNone(canvas)

    def test_scanner_filters_video_names_before_file_metadata_checks(self):
        video = SimpleNamespace(name="01.mp4", path="01.mp4", is_file=Mock(side_effect=AssertionError("video stat")))
        cover = SimpleNamespace(name="cover.jpg", path="cover.jpg", is_file=Mock(return_value=True))
        context = Mock()
        context.__enter__ = Mock(return_value=iter([video, cover]))
        context.__exit__ = Mock(return_value=False)
        with patch("main.os.scandir", return_value=context):
            self.assertEqual(self.app.scanner.list_images(self.folders[0]), [Path("cover.jpg")])
        video.is_file.assert_not_called()
        cover.is_file.assert_called_once_with()

    def test_channel_edit_uses_exact_folder_and_keeps_selection(self):
        from hongguo_download_library import get_movie_channel, set_movie_channel
        folder = self.folders[0]
        self.select(folder)
        def choose(_parent, data_dir, **kwargs):
            self.assertEqual(kwargs['folder'], str(folder))
            channel = set_movie_channel(data_dir, 'Cáo', title=kwargs['title'], folder=kwargs['folder'])
            kwargs['on_saved'](channel)
        with patch('hongguo_channel_ui.edit_movie_channel', side_effect=choose):
            self.app.edit_selected_channel()
        self.assertEqual(self.app.main_tree.selection(), (str(folder),))
        self.assertEqual(self.app.main_tree.set(str(folder), 'channel'), 'Cáo')
        self.assertEqual(get_movie_channel(self.app.channel_data_dir, folder=str(folder), title=folder.name), 'Cáo')
        self.assertEqual((folder / 'nested/video.mp4').read_bytes(), b'test video fixture')

    def test_channel_refresh_updates_cells_without_rebuilding_folder_rows(self):
        from hongguo_download_library import set_movie_channel
        folder = self.folders[1]
        self.select(folder)
        generation = self.app._thumb_generation
        set_movie_channel(self.app.channel_data_dir, 'Phúc', folder=str(folder), title=folder.name)
        self.app._refresh_main_channels()
        self.assertEqual(self.app.main_tree.set(str(folder), 'channel'), 'Phúc')
        self.assertEqual(self.app.main_tree.selection(), (str(folder),))
        self.assertEqual(self.app._thumb_generation, generation)

    def test_native_shift_click_selects_a_contiguous_range(self):
        self.click(self.folders[0])
        self.click(self.folders[2], state=0x0001)
        self.assertEqual(self.app.main_tree.selection(), tuple(str(folder) for folder in self.folders[:3]))
        self.assertIn("3 folder", self.app.folder_selection_var.get())
        # Native Tk retains the anchor focus for a Shift range; the preview
        # must still refer to one of the currently selected folders.
        self.assertIn(self.app.selected_folder_path, self.app.main_tree.selection())

    def test_modified_open_icon_click_selects_without_launching_explorer(self):
        self.click(self.folders[0])
        with patch.object(self.app, "open_folder_in_explorer") as opened:
            self.click(self.folders[2], state=0x0004, column="open")
        opened.assert_not_called()
        self.assertEqual(set(self.app.main_tree.selection()), {str(self.folders[0]), str(self.folders[2])})

    def test_ctrl_a_selects_only_folders_visible_after_filtering(self):
        self.app.search_var.set("保留")
        self.app.refresh_main_view()
        self.root.update()
        self.app.select_all_folders()
        self.root.update()
        self.assertEqual(self.app.main_tree.selection(), (str(self.folders[0]), str(self.folders[2])))
        self.assertNotIn(str(self.folders[1]), self.app.main_tree.get_children())

    def test_delete_from_search_focus_or_hidden_table_does_nothing(self):
        self.select(self.folders[0], self.folders[1])
        event = SimpleNamespace(widget=self.app.main_tree)
        with patch.object(self.app, "_confirm_folder_delete") as confirm, patch("main.delete_folders") as delete:
            with patch.object(self.root, "focus_get", return_value=self.app.search_entry):
                self.app.delete_selected_folders(event)
            self.root.withdraw()
            self.root.update()
            with patch.object(self.root, "focus_get", return_value=self.app.main_tree):
                self.app.delete_selected_folders(event)
        confirm.assert_not_called()
        delete.assert_not_called()
        self.assertTrue(all(folder.exists() for folder in self.folders))

    def test_cancelling_confirmation_keeps_nested_original_data(self):
        selected = self.folders[:2]
        self.select(*selected)
        with patch.object(self.app, "_confirm_folder_delete", return_value=False) as confirm, patch("main.delete_folders") as delete:
            self.app.delete_selected_folders()
        self.assertEqual(list(confirm.call_args.args[0]), selected)
        delete.assert_not_called()
        self.assertFalse(self.app._deleting_folders)
        for folder in selected:
            self.assertEqual((folder / "nested" / "video.mp4").read_bytes(), b"test video fixture")
            self.assertEqual((folder / "subtitle.srt").read_text(encoding="utf-8"), "fixture")

    def test_confirmed_async_delete_removes_only_selected_temp_folders_and_refreshes(self):
        selected = (self.folders[0], self.folders[2])
        self.select(*selected)
        with patch.object(self.app, "_confirm_folder_delete", return_value=True) as confirm, patch("main.messagebox.showerror") as error:
            self.app.delete_selected_folders()
            self.assertTrue(self.app._deleting_folders)
            self.assertTrue(self.app.search_entry.instate(["disabled"]))
            self.app.delete_selected_folders()  # Ignore a repeated Delete while busy.
            self.wait_for_deletion()
        confirm.assert_called_once()
        error.assert_not_called()
        self.assertFalse(any(folder.exists() for folder in selected))
        self.assertEqual(self.app.main_tree.get_children(), (str(self.folders[1]), str(self.folders[3])))
        self.assertEqual((self.folders[1] / "nested" / "video.mp4").read_bytes(), b"test video fixture")
        self.assertIn("2/2 folder", self.app.status_var.get())
        self.assertFalse(self.app.search_entry.instate(["disabled"]))
        self.assertTrue(self.app.delete_folders_button.instate(["disabled"]))
        # The HG tab re-reads the film folder so deleted seasons count as missing again.
        self.app.hongguo_daily_panel.store.forget_local.assert_called_once()
        self.app.hongguo_daily_panel.refresh.assert_called_once()

    def test_partial_failure_keeps_failed_folder_visible_and_reports_its_path(self):
        import folder_delete
        selected = self.folders[:2]
        failed = selected[1]
        self.select(*selected)
        real_rmtree = folder_delete.shutil.rmtree

        def remove(path, *args, **kwargs):
            if Path(path) == failed:
                raise PermissionError("fixture file is in use")
            return real_rmtree(path, *args, **kwargs)

        with patch.object(self.app, "_confirm_folder_delete", return_value=True), patch("folder_delete.shutil.rmtree", side_effect=remove), patch("main.messagebox.showerror") as error:
            self.app.delete_selected_folders()
            self.wait_for_deletion()
        self.assertFalse(selected[0].exists())
        self.assertEqual((failed / "nested" / "video.mp4").read_bytes(), b"test video fixture")
        self.assertIn(str(failed), self.app.main_tree.get_children())
        self.assertIn("1/2 folder", self.app.status_var.get())
        error.assert_called_once()
        self.assertIn(str(failed), error.call_args.args[1])
        self.assertIn("fixture file is in use", error.call_args.args[1])

    def test_confirmation_lists_exact_paths_and_cancel_does_not_accept(self):
        reviewed = []

        def inspect_and_cancel():
            dialog = next(child for child in self.root.winfo_children() if isinstance(child, tk.Toplevel))
            widgets = []

            def walk(widget):
                widgets.append(widget)
                for child in widget.winfo_children():
                    walk(child)
            walk(dialog)
            paths = next(widget for widget in widgets if isinstance(widget, tk.Listbox))
            reviewed.extend(paths.get(0, "end"))
            cancel = next(widget for widget in widgets if isinstance(widget, ttk.Button) and widget.cget("text") == "Hủy")
            cancel.invoke()

        self.root.after(30, inspect_and_cancel)
        self.assertFalse(self.app._confirm_folder_delete(self.folders[:2]))
        self.assertEqual(reviewed, [str(folder) for folder in self.folders[:2]])
        self.assertTrue(all(folder.exists() for folder in self.folders))


if __name__ == "__main__":
    unittest.main()
