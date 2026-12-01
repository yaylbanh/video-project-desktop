"""Card UI contracts with a fake queue: no network, downloads, or production settings."""
from copy import deepcopy
from contextlib import ExitStack
from datetime import datetime
import io
from pathlib import Path
from types import SimpleNamespace
import tempfile
import threading
import time
import tkinter as tk
import unittest
from unittest.mock import Mock, patch

from PIL import Image, ImageTk

from hongguo_download_source import Episode, Series
from hongguo_download_ui import HongguoDownloadPanel, chosen_numbers, format_release_date, format_total_duration, normalize_parallel, telemetry_text
from hongguo_download_library import DownloadLibrary
import hongguo_download_library as download_library
from hongguo_channel_ui import edit_movie_channel
from hongguo_download_queue import DownloadQueue


def source(sid="7704985117638265918", title="测试片", total=695):
    return Series(sid, title, total,
                  [Episode(i, str(int(sid) + 1000 + i), f"第{i}集") for i in range(1, total + 1)],
                  "https://hongguoduanju.com/player/" + sid)


class FakeQueue:
    def __init__(self):
        self.rows = []
        self.added, self.retried, self.removed, self.cleanup_requests = [], [], [], []
        self.start_calls = self.close_calls = 0
        self.paused = True
        self.workers = 10
        self.paused_tasks, self.resumed_tasks, self.prioritized_tasks, self.target_folders = [], [], [], []

    @property
    def busy(self):
        return any(row["state"] == "running" for row in self.rows)

    def add(self, series, base, numbers, *, target_folder=None):
        destination = str(target_folder or base / series.title)
        for row in self.rows:
            if row["series_id"] == series.series_id and row["numbers"] == numbers and row["destination"] == destination:
                return row["id"]
        key = str(len(self.rows) + 1)
        self.added.append((series, base, list(numbers)))
        self.target_folders.append(target_folder)
        self.rows.append({"id": key, "title": series.title, "series_id": series.series_id,
                          "episode_count": series.episode_count, "selected_count": len(numbers),
                          "completed": 0, "failed": 0, "state": "paused" if self.paused else "waiting",
                          "progress": 0, "destination": destination, "cover_url": "",
                          "error": "", "status_text": "Đang chờ", "downloaded_bytes": 0,
                          "total_bytes": 0, "numbers": list(numbers)})
        return key

    def snapshots(self):
        return deepcopy(self.rows)

    def details(self, key):
        row = next(row for row in self.rows if row["id"] == key)
        return dict(row, episodes=[{"number": number, "state": "waiting", "error": "", "path": "", "quality": ""}
                                   for number in row["numbers"]])

    def start(self):
        self.start_calls += 1
        self.paused = False
        for row in self.rows:
            if row["state"] == "paused" and not row.get("individually_paused"):
                row["state"] = "waiting"

    def pause(self):
        self.paused = True

    def pause_task(self, key):
        self.paused_tasks.append(key)
        next(row for row in self.rows if row["id"] == key).update(individually_paused=True, state="paused")

    def resume_task(self, key):
        self.resumed_tasks.append(key)
        next(row for row in self.rows if row["id"] == key).update(individually_paused=False, state="paused" if self.paused else "waiting")

    def prioritize_task(self, key):
        self.prioritized_tasks.append(key)
        for row in self.rows:
            row["priority"] = row["id"] == key

    def set_workers(self, count):
        self.workers = count

    def retry_missing(self, key):
        self.retried.append(key)

    def retry_cleanup(self, key):
        row = next(row for row in self.rows if row["id"] == key)
        if row["state"] != "completed" or row.get("cleanup_running"):
            raise ValueError("Chưa thể dọn phim này")
        self.cleanup_requests.append(key)
        row.update(cleanup_pending=True, cleanup_running=True, cleanup_error="")

    def remove(self, key):
        row = next(row for row in self.rows if row["id"] == key)
        if row["state"] == "running":
            raise ValueError("Phim đang tải")
        self.removed.append(key)
        self.rows.remove(row)

    def close(self):
        self.close_calls += 1


class DownloadCardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = tk.Tk()
        self.root.withdraw()
        self.queue = FakeQueue()
        self.queue_patch = patch("hongguo_download_ui.DownloadQueue", return_value=self.queue)
        self.queue_patch.start()
        self.provider_patch = patch("hongguo_download_ui.close_playback_client")
        self.provider = self.provider_patch.start()
        self.date_fetch_patch = patch("hongguo_download_ui.fetch_search_release_date", return_value=None)
        self.date_fetch = self.date_fetch_patch.start()
        self.date_cache_patch = patch("hongguo_download_ui.cache_search_release_dates", return_value=0)
        self.date_cache = self.date_cache_patch.start()
        self.completed = Mock()
        self.panel = HongguoDownloadPanel(self.root, Path(self.temp.name) / "data", on_complete=self.completed)
        self.panel.folder_var.set(str(Path(self.temp.name) / "movies"))

    def tearDown(self):
        self.panel.close()
        self.panel._search_date_pool.shutdown(wait=True, cancel_futures=True)
        self.panel.destroy()
        self.root.destroy()
        self.queue_patch.stop()
        self.provider_patch.stop()
        self.date_fetch_patch.stop()
        self.date_cache_patch.stop()
        self.temp.cleanup()

    def wait_inputs(self):
        deadline = time.monotonic() + 3
        while (self.panel._analysis_inputs or self.panel._search_busy) and time.monotonic() < deadline:
            self.root.update()
            time.sleep(.01)
        self.root.update()
        self.assertFalse(self.panel._analysis_inputs)
        self.assertFalse(self.panel._search_busy)

    def wait_for(self, predicate):
        deadline = time.monotonic() + 3
        while not predicate() and time.monotonic() < deadline:
            self.root.update()
            time.sleep(.01)
        self.assertTrue(predicate())

    def confirm_download(self, key, channel=""):
        dialog = self.panel._download_dialogs[key]
        dialog.withdraw()
        dialog.channel_value.set(channel)
        dialog.confirm_button.invoke()

    @patch("hongguo_download_ui.resolve_series", return_value=source())
    def test_analyze_creates_counted_draft_without_starting_download(self, resolver):
        self.panel.load_movie({"series_id": "7704985117638265918", "episode_count": 690})
        self.wait_inputs()
        key = "draft:7704985117638265918"
        self.assertIn(key, self.panel._cards)
        self.assertIn("695", self.panel._cards[key]["meta"]["text"])
        self.assertIn("Lần quét trước: 690", self.panel._cards[key]["meta"]["text"])
        self.assertEqual(self.queue.added, [])
        self.assertEqual(self.queue.start_calls, 0)

    def test_all_and_range_cards_enqueue_independently_with_exact_folder(self):
        first = source(total=5)
        second = source("7704985117638265919", "第二部", 10)
        self.panel._add_draft(first)
        self.panel._add_draft(second)
        first_key = "draft:" + first.series_id
        second_key = "draft:" + second.series_id
        self.panel.enqueue_draft(first_key)
        self.confirm_download(first_key)
        card = self.panel._cards[second_key]
        card["mode"].set("range")
        card["first"].set("3")
        card["last"].set("7")
        self.panel.enqueue_draft(second_key, start=False)
        self.confirm_download(second_key)
        self.assertEqual(self.queue.added[0][2], [1, 2, 3, 4, 5])
        self.assertEqual(self.queue.added[1][2], [3, 4, 5, 6, 7])
        self.assertEqual(self.queue.added[1][1], Path(self.temp.name) / "movies")
        self.assertEqual(self.queue.start_calls, 1)
        self.assertFalse(self.panel._drafts)
        self.assertEqual(len(self.panel._cards), 2)

    @patch("hongguo_download_ui.resolve_series", return_value=source("7704985117638265919", "新片", 8))
    def test_add_another_movie_while_existing_movie_is_running(self, resolver):
        self.queue.add(source(), Path(self.temp.name), [1, 2])
        self.queue.rows[0]["state"] = "running"
        self.panel._refresh_cards()
        self.assertTrue(self.panel.busy)
        self.assertTrue(self.panel.load_movie({"series_id": "7704985117638265919"}))
        self.wait_inputs()
        self.assertIn("draft:7704985117638265919", self.panel._cards)
        self.assertEqual(str(self.panel.analyze_button["state"]), "normal")
        self.assertEqual(str(self.panel.search_button["state"]), "normal")
        self.panel.enqueue_draft("draft:7704985117638265919")
        self.confirm_download("draft:7704985117638265919")
        self.assertEqual(len(self.queue.rows), 2)

    def test_invalid_range_does_not_enqueue(self):
        value = source(total=5)
        self.panel._add_draft(value)
        key = "draft:" + value.series_id
        card = self.panel._cards[key]
        card["mode"].set("range")
        card["first"].set("4")
        card["last"].set("9")
        self.panel.enqueue_draft(key)
        self.assertFalse(self.queue.added)
        self.assertFalse(self.panel._download_dialogs)
        self.assertIn("1–5", self.panel.status_var.get())

    def test_download_chooser_cancel_and_double_click_do_not_save_or_allocate(self):
        movie = source(total=3)
        self.panel._add_draft(movie)
        key = "draft:" + movie.series_id
        self.panel._cards[key]["channel"].value.set("Cáo")
        self.panel.enqueue_draft(key)
        dialog = self.panel._download_dialogs[key]
        dialog.withdraw()
        self.assertEqual(dialog.channel_value.get(), "Cáo")
        self.assertIn(" - Cáo", dialog.channel_preview.get())
        self.panel.enqueue_draft(key)
        self.assertIs(self.panel._download_dialogs[key], dialog)
        self.assertEqual(len(self.panel._download_dialogs), 1)
        self.assertFalse((self.panel.data_dir / download_library.DATABASE).exists())
        self.assertEqual(self.queue.added, [])
        dialog.destroy()
        self.assertIn(key, self.panel._drafts)
        self.assertFalse(self.panel._download_dialogs)
        self.assertFalse((self.panel.data_dir / download_library.DATABASE).exists())

    def test_download_confirmation_saves_dirty_inline_channel_before_enqueue(self):
        movie = source(total=3)
        self.panel._add_draft(movie)
        key = "draft:" + movie.series_id
        self.panel._cards[key]["channel"].value.set("Kênh riêng")
        original = self.queue.add
        def add(*args, **kwargs):
            self.assertEqual(download_library.get_movie_channel(self.panel.data_dir,
                series_id=movie.series_id, title=movie.title), "Kênh riêng")
            return original(*args, **kwargs)
        self.panel.enqueue_draft(key)
        dialog = self.panel._download_dialogs[key]
        dialog.withdraw()
        self.assertEqual(dialog.channel_value.get(), "Kênh riêng")
        with patch.object(self.queue, "add", side_effect=add):
            dialog.confirm_button.invoke()
        self.panel.enqueue_draft(key)  # An already confirmed card cannot enqueue again.
        self.assertEqual(len(self.queue.added), 1)
        self.assertEqual(self.queue.start_calls, 1)
        self.assertFalse(self.panel._download_dialogs)

    def test_download_chooser_inherits_channel_but_blank_confirmation_clears_it(self):
        first = source(title="天道余途苍途问道第一季", total=3)
        later = source("7704985117638265919", "天道余途苍途问道第二季", 3)
        download_library.set_movie_channel(self.panel.data_dir, "Thùy", series_id=first.series_id, title=first.title)
        self.panel._add_draft(later)
        key = "draft:" + later.series_id
        self.panel.enqueue_draft(key, start=False)
        dialog = self.panel._download_dialogs[key]
        dialog.withdraw()
        self.assertEqual(dialog.channel_value.get(), "Thùy")
        self.assertEqual(dialog.confirm_button["text"], "Thêm hàng đợi")
        self.confirm_download(key, "")
        self.assertEqual(download_library.get_movie_channel(self.panel.data_dir,
            series_id=later.series_id, title=later.title), "")
        self.assertEqual(self.queue.start_calls, 0)
        self.assertEqual(len(self.queue.added), 1)

    def test_download_chooser_save_and_queue_errors_preserve_dialog_and_draft(self):
        movie = source(total=3)
        self.panel._add_draft(movie)
        key = "draft:" + movie.series_id
        self.panel.enqueue_draft(key, start=False)
        dialog = self.panel._download_dialogs[key]
        dialog.withdraw()
        dialog.channel_value.set("Phúc")
        with patch("hongguo_download_ui.download_library.set_movie_channel", side_effect=OSError("DB đang bận")):
            dialog.confirm_button.invoke()
        self.assertIn("DB đang bận", dialog.channel_status.get())
        self.assertEqual(self.queue.added, [])
        self.assertIn(key, self.panel._drafts)
        with patch.object(self.queue, "add", side_effect=ValueError("Không cấp được thư mục")):
            dialog.confirm_button.invoke()
        self.assertIn("Không cấp được thư mục", dialog.channel_status.get())
        self.assertTrue(dialog.winfo_exists())
        self.assertIn(key, self.panel._drafts)
        self.assertEqual(dialog.channel_value.get(), "Phúc")
        dialog.confirm_button.invoke()
        self.assertEqual(len(self.queue.added), 1)
        self.assertFalse(dialog.winfo_exists())

    def test_download_invalid_base_is_rejected_before_chooser(self):
        movie = source(total=3)
        self.panel._add_draft(movie)
        target = Path(self.temp.name) / "file.mp4"
        target.write_bytes(b"test fixture")
        self.panel.folder_var.set(str(target))
        self.panel.enqueue_draft("draft:" + movie.series_id)
        self.assertFalse(self.panel._download_dialogs)
        self.assertEqual(self.queue.added, [])
        self.assertIn("đang là một file", self.panel.status_var.get())

    @patch("hongguo_download_queue.prepare_series_folder", side_effect=AssertionError("No transfer in this test"))
    @patch("hongguo_download_queue.resolve_episode", side_effect=AssertionError("No network in this test"))
    def test_real_paused_queue_allocates_channel_suffix_for_first_and_new_copy_without_renaming_old(self, resolve, prepare):
        movie = source(title="天道余途苍途问道第一季", total=3)
        fake = self.panel._queue
        with patch("hongguo_download_state._configured_root", None):
            real = DownloadQueue(self.panel.data_dir)
            real.pause()
            self.panel._queue = real
            try:
                paths = []
                for channel in ("Cáo", "Phúc", ""):
                    self.panel._add_draft(movie)
                    key = "draft:" + movie.series_id
                    self.panel.enqueue_draft(key, start=False)
                    self.confirm_download(key, channel)
                    row = real.snapshots()[0]
                    paths.append(row["destination"])
                    self.assertEqual(row["state"], "paused")
                    real.remove(row["id"])
                    self.panel._refresh_cards()
                self.assertEqual(Path(paths[0]).name, "800.1 " + movie.title + " - Cáo")
                self.assertEqual(Path(paths[1]).name, "800.1-2 " + movie.title + " - Phúc")
                self.assertEqual(Path(paths[2]).name, "800.1-3 " + movie.title)
                with download_library.closing(download_library.sqlite3.connect(real._library.path)) as db:
                    saved = [row[0] for row in db.execute("SELECT folder FROM runs ORDER BY attempt")]
                self.assertEqual(saved, paths)
                # Queued/removed incomplete jobs reserve their folders with a
                # cleanup barrier, but must not start media or asset work.
                for path in paths:
                    self.assertEqual({entry.name for entry in Path(path).iterdir()},
                                     {".hongguo-download.pending"})
                resolve.assert_not_called()
                prepare.assert_not_called()
            finally:
                real.close()
                self.panel._queue = fake

    def test_existing_three_episode_task_can_add_full_series_without_losing_history(self):
        movie = source()
        first_id = self.queue.add(movie, Path(self.temp.name) / "movies", [1, 2, 3])
        self.queue.rows[0].update(state="completed", completed=3, progress=100)
        self.panel._refresh_cards()
        self.panel._add_draft(movie)
        key = "draft:" + movie.series_id
        self.assertIn("Đã có lượt tải", self.panel._cards[key]["status"]["text"])
        self.panel.enqueue_draft(key, start=False)
        self.confirm_download(key)
        self.assertEqual(len(self.queue.rows), 2)
        self.assertEqual(self.queue.rows[0]["numbers"], [1, 2, 3])
        self.assertEqual(self.queue.rows[0]["completed"], 3)
        self.assertEqual(len(self.queue.rows[1]["numbers"]), 695)
        self.assertIn("Phạm vi 1–3", self.panel._cards[first_id]["meta"]["text"])
        self.assertIn("Toàn bộ 1–695", self.panel._cards[self.queue.rows[1]["id"]]["meta"]["text"])

    def test_unreadable_saved_queue_is_reported_on_startup(self):
        self.queue.load_error = "Không đọc được hàng đợi đã lưu; file gốc được giữ lại."
        other = HongguoDownloadPanel(self.root, Path(self.temp.name) / "bad-data")
        try:
            self.assertEqual(other.recovery_var.get(), self.queue.load_error)
            self.assertEqual(other.status_var.get(), self.queue.load_error)
            self.assertEqual(self.queue.start_calls, 0)
        finally:
            other.close()
            other.destroy()

    def test_pause_resume_and_retry_missing_call_queue_without_resolving_source(self):
        key = self.queue.add(source(), Path(self.temp.name), [1, 2, 3])
        self.panel._refresh_cards()
        self.panel.pause_queue()
        self.assertTrue(self.queue.paused)
        self.panel.start_queue()
        self.assertFalse(self.queue.paused)
        self.panel.retry_missing(key)
        self.assertEqual(self.queue.retried, [key])
        self.assertEqual(self.queue.start_calls, 2)

    def test_missing_retry_keeps_twenty_thousand_episode_progress_without_detail_copies(self):
        key = self.queue.add(source(total=20000), Path(self.temp.name), list(range(1, 20001)))
        row = self.queue.rows[0]
        row.update(state="failed", completed=19999, failed=1, progress=99.995,
                   selection_text="Toàn bộ 1–20000")
        with patch.object(self.queue, "details", wraps=self.queue.details) as details, \
             patch("hongguo_download_ui.resolve_series") as source_lookup:
            self.panel._refresh_cards()
            self.panel.retry_missing(key)
            self.assertEqual(row["completed"], 19999)
            self.assertIn("Đã lưu 19999/20000", self.panel._cards[key]["meta"]["text"])
            self.assertGreater(float(self.panel._cards[key]["progress"]["value"]), 99)
            self.assertIn("Đối chiếu nhanh", self.panel.status_var.get())
            self.assertIn("File thay đổi hoặc chưa xác nhận", self.panel.status_var.get())
            row.update(state="running", reused_completed=19999,
                       status_text="Giữ 19999 tập đã hoàn tất; chỉ tải tập thiếu.")
            self.panel._refresh_cards()
            self.assertIn("Giữ 19999", self.panel._cards[key]["status"]["text"])
            for _ in range(5):
                self.panel._refresh_cards()
            details.assert_not_called()
            source_lookup.assert_not_called()
        self.assertNotIn(key, self.panel._details)

    def test_retry_all_failed_describes_missing_only_and_leaves_other_movies_alone(self):
        for number, state in enumerate(("failed", "completed", "paused")):
            self.queue.add(source(str(7704985117638265918 + number), total=3), Path(self.temp.name), [1, 2, 3])
            self.queue.rows[-1].update(state=state, completed=2 if state == "failed" else 3)
        self.panel.retry_all_failed()
        self.assertEqual(self.queue.retried, ["1"])
        self.assertEqual(self.queue.resumed_tasks, ["1"])
        self.assertEqual(self.queue.rows[0]["completed"], 2)
        self.assertIn("tải bù 1 phim lỗi", self.panel.status_var.get())
        self.assertIn("giữ các tập đã hoàn tất còn khớp", self.panel.status_var.get())

    def test_cleanup_only_keeps_pending_card_visible_and_preserves_details_and_dirty_channel(self):
        key = self.queue.add(source(total=30), Path(self.temp.name), list(range(1, 31)))
        row = self.queue.rows[0]
        row.update(state="completed", completed=30, progress=100, cleanup_pending=True,
                   cleanup_running=False, cleanup_error="Dấu chờ còn tác vụ cũ chưa được đối chiếu.")
        other = self.queue.add(source("7704985117638265919", "第二部", 3), Path(self.temp.name), [1, 2, 3])
        self.queue.rows[1].update(state="completed", completed=3, progress=100)
        self.panel.hide_completed_var.set(True)
        self.panel._refresh_cards()
        self.assertEqual(self.panel._visible_keys, (key,))
        self.assertNotIn(other, self.panel._cards)
        card = self.panel._cards[key]
        self.assertEqual(card["cleanup"].winfo_manager(), "pack")
        self.assertEqual(str(card["cleanup"]["state"]), "normal")
        self.assertIn(row["cleanup_error"], card["status"]["text"])
        self.assertIn("Chờ dọn file phụ", card["meta"]["text"])
        self.assertIn("Xong 1", self.panel.count_var.get())
        self.assertIn("Chờ dọn 1", self.panel.count_var.get())
        card["channel"].value.set("Kênh đang nhập")
        card["channel"]._dirty = True
        self.panel.show_details(key)
        view = self.panel._details[key]
        view["window"].withdraw()
        view["tree"].selection_set("20")
        self.assertIn(row["cleanup_error"], view["cleanup_label"]["text"])
        self.assertEqual(view["cleanup_label"].winfo_manager(), "pack")

        card["cleanup"].invoke()
        self.assertEqual(self.queue.cleanup_requests, [key])
        self.assertFalse(self.queue.retried)
        self.assertFalse(self.queue.resumed_tasks)
        self.assertEqual(self.queue.start_calls, 0)
        self.assertTrue(self.queue.paused)
        self.assertEqual(str(card["cleanup"]["state"]), "disabled")
        self.assertEqual(str(card["retry"]["state"]), "disabled")
        self.assertEqual(str(card["remove"]["state"]), "disabled")
        self.assertEqual(float(card["progress"]["value"]), 100)
        self.assertEqual(card["channel"].value.get(), "Kênh đang nhập")

        self.panel._refresh_details(force=True)
        self.assertEqual(view["tree"].selection(), ("20",))
        self.assertIn("Đang dọn file phụ", view["cleanup_label"]["text"])

        row.update(cleanup_pending=False, cleanup_running=False, cleanup_error="", status_text="Đã dọn file phụ.")
        self.panel._refresh_cards()
        self.panel._refresh_details(force=True)
        self.assertEqual(self.panel._visible_keys, ())
        self.assertEqual(view["cleanup_label"].winfo_manager(), "")
        self.assertEqual(view["tree"].selection(), ("20",))
        self.assertIn("Xong 2", self.panel.count_var.get())
        self.assertNotIn("Chờ dọn", self.panel.count_var.get())
        self.panel.hide_completed_var.set(False)
        self.panel._refresh_cards()
        self.assertEqual(card["cleanup"].winfo_manager(), "")
        self.assertEqual(card["channel"].value.get(), "Kênh đang nhập")

    def test_fully_downloaded_running_card_displays_cleanup_progress(self):
        key = self.queue.add(source(total=143), Path(self.temp.name), list(range(1, 144)))
        row = self.queue.rows[0]
        row.update(state="running", stage="cleanup", completed=143, progress=100,
                   cleanup_pending=True, cleanup_running=True, cleanup_done=31, cleanup_total=143,
                   status_text="Đã tải đủ; đang dọn file phụ và lưu thông tin tải tiếp…")
        self.panel._refresh_cards()
        card = self.panel._cards[key]
        self.assertIn("Đã tải đủ · Đang dọn file phụ", card["meta"]["text"])
        self.assertEqual(card["telemetry"]["text"], "Đang dọn file phụ")
        self.assertIn("31/143 tập", card["status"]["text"])
        self.assertNotIn("kiểm tra video", card["telemetry"]["text"])
        self.assertEqual(float(card["progress"]["value"]), 100)
        row.update(cleanup_done=100)
        self.panel._refresh_cards()
        self.assertIn("100/143 tập", card["status"]["text"])

    def test_cleanup_request_failure_is_visible_without_retrying_or_mutating_video_progress(self):
        key = self.queue.add(source(total=3), Path(self.temp.name), [1, 2, 3])
        self.queue.rows[0].update(state="completed", completed=3, progress=100, cleanup_pending=True,
                                  cleanup_error="Không tìm thấy thư mục phim; chưa ghép phim.")
        self.panel._refresh_cards()
        card = self.panel._cards[key]
        with patch.object(self.queue, "retry_cleanup", side_effect=ValueError("Thư mục phim đã di chuyển")):
            card["cleanup"].invoke()
        self.assertIn("Thư mục phim đã di chuyển", self.panel.status_var.get())
        self.assertIn("Không tìm thấy thư mục phim", card["status"]["text"])
        self.assertIn("chưa ghép phim", card["status"]["text"])
        self.assertEqual(float(card["progress"]["value"]), 100)
        self.assertEqual(self.queue.start_calls, 0)
        self.assertFalse(self.queue.retried)

    def test_cleanup_controls_fit_1280_and_unchanged_poll_does_not_reconfigure_them(self):
        self.root.geometry("1280x800+10000+10000")
        self.panel.pack(fill="both", expand=True)
        self.root.deiconify()
        key = self.queue.add(source(total=3), Path(self.temp.name), [1, 2, 3])
        self.queue.rows[0].update(state="completed", completed=3, progress=100, cleanup_pending=True,
                                  cleanup_error="File đang bận: .hongguo-series.lock")
        self.panel._refresh_cards()
        self.root.update()
        card = self.panel._cards[key]
        right = card["frame"].winfo_rootx() + card["frame"].winfo_width()
        for widget in card["buttons"].winfo_children():
            if widget.winfo_manager():
                self.assertGreater(widget.winfo_width(), 15)
                self.assertLessEqual(widget.winfo_rootx() + widget.winfo_width(), right)
        with patch.object(card["cleanup"], "configure", wraps=card["cleanup"].configure) as configure:
            for _ in range(5):
                self.panel._refresh_cards()
            configure.assert_not_called()

    def test_remove_card_does_not_delete_existing_files(self):
        folder = Path(self.temp.name) / "existing"
        folder.mkdir()
        movie = folder / "01.mp4"
        movie.write_bytes(b"existing")
        key = self.queue.add(source(), folder, [1])
        self.panel._refresh_cards()
        self.panel.remove_card(key)
        self.assertEqual(movie.read_bytes(), b"existing")
        self.assertEqual(self.queue.removed, [key])
        self.assertNotIn(key, self.panel._cards)

    def test_completed_movie_refreshes_library_once(self):
        self.queue.add(source(), Path(self.temp.name), [1, 2])
        self.queue.rows[0]["state"] = "running"
        self.panel._refresh_cards()
        self.queue.rows[0].update(state="completed", completed=2, progress=100)
        self.panel._refresh_cards()
        self.panel._refresh_cards()
        self.completed.assert_called_once()
        self.assertIn("Xong 1", self.panel.count_var.get())

    def test_running_source_retry_status_stays_visible_alongside_error(self):
        key = self.queue.add(source(), Path(self.temp.name), [1, 2])
        waiting = "Nguồn đang chờ hồi phục; tự thử lại tập 2 sau 60 giây. Các video đang tải vẫn tiếp tục."
        error = "DEVICE_REGISTRATION_FAILED: nguồn chưa cấp thiết bị."
        self.queue.rows[0].update(state="running", status_text=waiting, error=error)
        self.panel._refresh_cards()
        text = self.panel._cards[key]["status"]["text"]
        self.assertIn(waiting, text)
        self.assertIn(error, text)
        self.assertTrue(text.startswith(waiting))

    def test_details_only_show_selected_episode_numbers(self):
        key = self.queue.add(source(), Path(self.temp.name), [3, 4, 5])
        self.panel._refresh_cards()
        self.panel.show_details(key)
        self.panel._details[key]["window"].withdraw()
        self.assertEqual(self.panel._details[key]["tree"].get_children(), ("3", "4", "5"))

    def test_default_folder_and_normalized_worker_setting(self):
        self.assertEqual(self.panel._default_root(), Path(r"D:\Download"))
        self.assertEqual(self.panel.parallel_var.get(), "10")
        self.panel.parallel_var.set("99")
        self.panel.apply_parallel()
        self.assertEqual(self.queue.workers, 10)
        self.assertEqual(self.panel.parallel_var.get(), "10")

    def test_download_policy_cannot_be_overridden_by_saved_settings(self):
        data_dir = Path(self.temp.name) / "limited/data/hongguo"
        data_dir.mkdir(parents=True)
        (data_dir / "download-settings.json").write_text(
            '{"max_episode_number": 999, "parallel_downloads": 10}', encoding="utf-8")
        library_root = Path(self.temp.name) / "limited/Movies"
        with patch("hongguo_download_ui.DownloadQueue", return_value=FakeQueue()) as factory:
            panel = HongguoDownloadPanel(self.root, data_dir, library_root=lambda: library_root,
                                         max_episode_number=3)
            try:
                factory.assert_called_once_with(data_dir, max_workers=10, max_episode_number=3)
                self.assertEqual(Path(panel.folder_var.get()), library_root)
                panel._save_settings()
                self.assertNotIn("max_episode_number", panel._read_settings())
            finally:
                panel.close()
                panel.destroy()

    def test_per_movie_controls_keep_global_pause_and_other_movies_independent(self):
        first = self.queue.add(source(total=3), Path(self.temp.name), [1, 2, 3])
        second = self.queue.add(source("7704985117638265919", "第二部", 3), Path(self.temp.name), [1, 2, 3])
        self.queue.rows[0]["state"] = "running"
        self.queue.rows[1]["state"] = "running"
        self.panel._refresh_cards()
        self.panel._cards[first]["pause"].invoke()
        self.assertEqual(self.queue.paused_tasks, [first])
        self.assertEqual(self.queue.rows[1]["state"], "running")
        self.assertEqual(self.panel._cards[first]["pause"]["text"], "Tiếp tục phim")
        self.panel.start_queue()
        self.assertTrue(self.queue.rows[0]["individually_paused"])
        self.panel.pause_queue()
        calls = self.queue.start_calls
        self.panel._cards[first]["pause"].invoke()
        self.assertEqual(self.queue.resumed_tasks, [first])
        self.assertTrue(self.queue.paused)
        self.assertEqual(self.queue.start_calls, calls)
        self.assertIn("Bấm Tiếp tục tải", self.panel.status_var.get())
        self.panel._cards[second]["priority"].invoke()
        self.assertEqual(self.queue.prioritized_tasks, [second])
        self.assertIn("Ưu tiên", self.panel._cards[second]["meta"]["text"])

    def test_telemetry_uses_network_metrics_and_keeps_recovery_error_visible(self):
        key = self.queue.add(source(total=3), Path(self.temp.name), [1, 2, 3])
        # Waiting for the shared source reader is not itself a provider outage.
        self.queue.rows[0].update(state="running", stage="source_wait", source_wait=True,
                                  status_text="Đang chờ lượt lấy nguồn.", error="")
        self.panel._refresh_cards()
        waiting_text = self.panel._cards[key]["telemetry"]["text"] + self.panel._cards[key]["status"]["text"]
        self.assertIn("Chờ lấy nguồn", waiting_text)
        self.assertNotIn("hồi phục", waiting_text)
        self.assertNotIn("Lỗi gần nhất", waiting_text)
        self.queue.rows[0].update(state="running", stage="source_wait", source_wait=True,
                                  active_downloads=2, active_validations=1, active_source_requests=1,
                                  speed_bps=2.5 * 1024 ** 2, eta_seconds=125,
                                  status_text="Tự thử lại sau 60 giây", error="EMPTY_RESPONSE")
        self.panel._refresh_cards()
        text = self.panel._cards[key]["telemetry"]["text"]
        for value in ("Chờ lấy nguồn", "2 luồng tải", "1 tập đang kiểm tra", "2.5 MB/s", "2 phút 5 giây"):
            self.assertIn(value, text)
        self.assertIn("Tự thử lại", self.panel._cards[key]["status"]["text"])
        self.assertIn("EMPTY_RESPONSE", self.panel._cards[key]["status"]["text"])
        self.queue.rows[0].update(active_downloads=0, active_validations=3, stage="validation", speed_bps=0, eta_seconds=None)
        self.panel._refresh_cards()
        text = self.panel._cards[key]["telemetry"]["text"]
        self.assertIn("kiểm tra", text)
        self.assertNotIn("MB/s", text)
        self.assertNotIn("Còn khoảng", text)
        self.queue.rows[0].update(stage="conversion", active_validations=0,
                                  active_conversions=2, waiting_conversions=8)
        self.panel._refresh_cards()
        text = self.panel._cards[key]["telemetry"]["text"]
        self.assertIn("2 tập đang chuyển định dạng", text)
        self.assertIn("8 tập chờ chuyển", text)
        self.assertNotIn("MB/s", text)
        self.assertNotIn("Còn khoảng", text)

    def test_queue_filters_hide_without_removing_history_or_details(self):
        keys = {}
        for index, state in enumerate(("running", "waiting", "paused", "failed", "completed")):
            key = self.queue.add(source(str(7704985117638265918 + index), "电影" + str(index), 2), Path(self.temp.name), [1, 2])
            self.queue.rows[-1]["state"] = state
            keys[state] = key
        self.panel._refresh_cards()
        for label, state in (("Đang tải", "running"), ("Đang chờ", "waiting"), ("Tạm dừng", "paused"),
                             ("Có lỗi", "failed"), ("Hoàn tất", "completed")):
            self.panel.queue_filter_var.set(label)
            self.assertEqual(self.panel._visible_keys, (keys[state],))
        self.panel.queue_filter_var.set("Tất cả")
        self.panel.queue_query_var.set("电影2")
        self.wait_for(lambda: self.panel._visible_keys == (keys["paused"],))
        self.assertEqual(self.panel._visible_keys, (keys["paused"],))
        self.panel.queue_query_var.set(self.queue.rows[0]["series_id"])
        self.wait_for(lambda: self.panel._visible_keys == (keys["running"],))
        self.assertEqual(self.panel._visible_keys, (keys["running"],))
        self.panel.queue_query_var.set("")
        self.panel.hide_completed_var.set(True)
        self.panel._filter_preferences_changed()
        self.assertNotIn(keys["completed"], self.panel._visible_keys)
        self.assertEqual(self.panel._cards[keys["completed"]]["frame"].winfo_manager(), "")
        self.assertEqual(len(self.queue.rows), 5)
        self.assertEqual(len(self.panel._cards), 5)
        self.assertIn("Xong 1", self.panel.count_var.get())
        self.assertFalse(self.queue.removed)
        self.panel.show_details(keys["completed"])
        self.panel._details[keys["completed"]]["window"].withdraw()
        self.assertEqual(len(self.panel._details[keys["completed"]]["tree"].get_children()), 2)

    def test_completed_card_collapses_but_preserves_cover_title_and_count(self):
        key = self.queue.add(source(total=3), Path(self.temp.name), [1, 2, 3])
        self.queue.rows[0].update(state="completed", completed=3)
        self.panel._refresh_cards()
        card = self.panel._cards[key]
        self.assertEqual(card["activity"].winfo_manager(), "")
        self.assertEqual(card["task_controls"].winfo_manager(), "")
        for name in ("cover", "title", "meta", "buttons", "expand", "status"):
            self.assertEqual(card[name].winfo_manager(), "pack")
        self.assertIn("Đã lưu 3/3", card["meta"]["text"])
        card["expand"].invoke()
        self.assertEqual(card["activity"].winfo_manager(), "pack")
        self.assertEqual(card["expand"]["text"], "Thu gọn")
        card["expand"].invoke()
        self.assertEqual(card["activity"].winfo_manager(), "")
        self.queue.rows[0]["error"] = "Không lưu được lịch sử vào ổ đĩa"
        self.panel._refresh_cards()
        self.assertIn("Không lưu", card["status"]["text"])
        self.assertEqual(card["status"].winfo_manager(), "pack")

    def test_unchanged_cards_do_not_reconfigure_and_progress_only_updates_changed_fields(self):
        for index in range(30):
            self.queue.add(source(str(7704985117638265918 + index), f"fixture{index}", 1000),
                           Path(self.temp.name), list(range(1, 1001)))
            self.queue.rows[-1].update(state="completed" if index < 24 else "running",
                completed=1000 if index < 24 else 100, progress=100 if index < 24 else 10)
        self.panel._refresh_cards()
        with ExitStack() as stack:
            calls = []
            for card in self.panel._cards.values():
                for name in ("title", "meta", "progress", "status", "telemetry", "destination", "remove", "retry",
                             "pause", "priority", "cover", "expand"):
                    if card.get(name) is not None:
                        calls.append(stack.enter_context(patch.object(card[name], "configure", wraps=card[name].configure)))
            start = time.perf_counter()
            for _ in range(20):
                self.panel._refresh_cards()
            elapsed = time.perf_counter() - start
            self.assertEqual(sum(call.call_count for call in calls), 0)
            self.queue.rows[-1]["progress"] = 11
            self.panel._refresh_cards()
            self.assertEqual(sum(call.call_count for call in calls), 1)
            self.assertEqual(float(self.panel._cards["30"]["progress"]["value"]), 11)
            print(f"\n30-card fixture:20 unchanged refreshes {elapsed:.4f}s;0 widget configures")

    def test_hidden_poll_does_not_touch_widgets_and_still_notifies_completion_once(self):
        key = self.queue.add(source(total=2), Path(self.temp.name), [1, 2])
        self.queue.rows[0]["state"] = "running"
        self.panel._refresh_cards()
        card = self.panel._cards[key]
        with patch.object(self.panel, "_is_visible", return_value=False), \
             patch.object(self.panel, "_schedule_poll") as schedule, \
             patch.object(card["status"], "configure", wraps=card["status"].configure) as status, \
             patch.object(card["channel"], "refresh") as channel, \
             patch.object(self.panel, "_refresh_details") as details, \
             patch.object(self.panel, "_refresh_search_remarks") as search:
            self.panel._last_snapshot_at = 0
            self.panel._poll()
            self.assertEqual(schedule.call_args.args, (2000,))
            self.queue.rows[0].update(state="completed", completed=2, progress=100,
                                      status_text="Đã tải đủ; đang chờ dọn file phụ.")
            self.panel._last_snapshot_at = 0
            self.panel._poll()
            self.panel._last_snapshot_at = 0
            self.panel._poll()
            self.completed.assert_called_once()
            status.assert_not_called()
            channel.assert_not_called()
            details.assert_not_called()
            search.assert_not_called()
        self.panel._refresh_cards()
        self.assertIn("chờ dọn file phụ", card["status"]["text"])
        self.assertIn("Đã lưu 2/2", card["meta"]["text"])
        self.completed.assert_called_once()

    def test_visible_active_poll_is_responsive_idle_slows_and_map_catches_up(self):
        key = self.queue.add(source(total=2), Path(self.temp.name), [1, 2])
        self.queue.rows[0].update(state="running", progress=10)
        self.panel._refresh_cards()
        with patch.object(self.panel, "_is_visible", side_effect=lambda widget: widget is self.panel), \
             patch.object(self.panel, "_schedule_poll") as schedule:
            self.queue.rows[0]["progress"] = 25
            self.panel._last_snapshot_at = time.monotonic() - .5
            self.panel._poll()
            self.assertEqual(float(self.panel._cards[key]["progress"]["value"]), 25)
            self.assertLessEqual(schedule.call_args.args[0], 250)
            self.queue.rows[0].update(state="completed", completed=2, progress=100)
            self.panel._refresh_on_map()
            self.assertEqual(float(self.panel._cards[key]["progress"]["value"]), 100)
            self.panel._poll()
            self.assertEqual(schedule.call_args.args, (1000,))

    def test_filter_typing_debounces_and_hidden_history_cards_are_created_lazily(self):
        for index in range(20):
            self.queue.add(source(str(7704985117638265918 + index), f"movie{index}", 2), Path(self.temp.name), [1, 2])
            self.queue.rows[-1].update(state="completed" if index < 19 else "running")
        self.panel.hide_completed_var.set(True)
        with patch.object(self.panel, "_make_card", wraps=self.panel._make_card) as make:
            self.panel._refresh_cards()
            self.assertEqual(make.call_count, 1)
        self.assertEqual(self.panel._visible_keys, ("20",))
        with patch.object(self.panel, "_refresh_cards", wraps=self.panel._refresh_cards) as refresh:
            for text in ("m", "mo", "mov", "movie19"):
                self.panel.queue_query_var.set(text)
            refresh.assert_not_called()
            self.wait_for(lambda: self.panel._filter_job is None)
            refresh.assert_called_once()
        self.panel.hide_completed_var.set(False)
        self.panel.queue_query_var.set("")
        self.panel._filter_preferences_changed()
        self.assertEqual(len(self.panel._cards), 20)
        self.assertEqual(len(self.queue.rows), 20)
        self.panel.close()
        self.assertIsNone(self.panel._filter_job)

    def test_closed_or_unchanged_terminal_details_do_not_copy_episode_lists(self):
        key = self.queue.add(source(total=1000), Path(self.temp.name), list(range(1, 1001)))
        self.queue.rows[0].update(state="completed", completed=1000)
        self.panel._refresh_cards()
        self.panel.show_details(key)
        view = self.panel._details[key]
        view["window"].withdraw()
        view["tree"].selection_set("500")
        with patch.object(self.queue, "details", wraps=self.queue.details) as details:
            for _ in range(10):
                self.panel._refresh_details()
            details.assert_not_called()
            with patch.object(self.panel, "_is_visible", return_value=True):
                self.panel._refresh_details()
                details.assert_not_called()
                self.panel._summaries[key]["error"] = "Chưa dọn được file phụ"
                self.panel._refresh_details()
                self.assertEqual(details.call_count, 1)
        self.assertEqual(view["tree"].selection(), ("500",))
        self.assertEqual(len(view["tree"].get_children()), 1000)

    def test_explicit_retry_resumes_requested_movie_without_unpausing_others(self):
        first = self.queue.add(source(total=3), Path(self.temp.name), [1, 2, 3])
        second = self.queue.add(source("7704985117638265919", "第二部", 3), Path(self.temp.name), [1, 2, 3])
        self.queue.pause_task(first)
        self.queue.pause_task(second)
        self.panel.retry_missing(first)
        self.assertEqual(self.queue.retried, [first])
        self.assertEqual(self.queue.resumed_tasks, [first])
        self.assertFalse(self.queue.rows[0]["individually_paused"])
        self.assertTrue(self.queue.rows[1]["individually_paused"])

    @patch("hongguo_download_ui.plan_missing_episodes")
    @patch("hongguo_download_ui.resolve_series", return_value=source(total=5))
    def test_missing_action_plans_off_ui_thread_and_downloads_only_exact_plan(self, resolver, planner):
        folder = Path(self.temp.name) / "已存在的名字"
        folder.mkdir()
        original = folder / "01.mp4"
        original.write_bytes(b"untracked original")
        thread_ids = []
        def plan(series, path, *, library_root=None):
            thread_ids.append(threading.get_ident())
            self.assertEqual(path, folder)
            self.assertEqual(library_root, Path(self.temp.name))
            return {"numbers": [2, 4], "target_folder": str(folder), "present_count": 3,
                    "note": "Chỉ đối chiếu tên tập; chưa xác minh video cũ."}
        planner.side_effect = plan
        self.panel.load_movie({"series_id": source().series_id, "download_missing": True,
                               "local_folder_path": str(folder), "library_root": self.temp.name,
                               "local_episode_count": 999})
        self.wait_inputs()
        self.assertEqual(self.queue.added[0][2], [2, 4])
        self.assertEqual(self.queue.target_folders, [folder])
        self.assertEqual(self.queue.rows[0]["destination"], str(folder))
        self.assertEqual(self.queue.start_calls, 1)
        self.assertFalse(self.panel._drafts)
        self.assertNotEqual(thread_ids, [threading.get_ident()])
        self.assertIn("chưa xác minh", self.panel.status_var.get())
        self.assertEqual(original.read_bytes(), b"untracked original")

    @patch("hongguo_download_ui.plan_missing_episodes")
    @patch("hongguo_download_ui.resolve_series", return_value=source(total=5))
    def test_missing_action_empty_or_ambiguous_plan_never_starts_download(self, resolver, planner):
        row = {"series_id": source().series_id, "download_missing": True, "local_folder_path": self.temp.name}
        planner.return_value = {"numbers": [], "target_folder": self.temp.name, "note": "Không có tập mới."}
        self.panel.load_movie(row)
        self.wait_inputs()
        self.assertEqual(self.panel.status_var.get(), "Không có tập mới.")
        planner.side_effect = ValueError("Có nhiều thư mục trùng tên")
        self.panel.load_movie(row)
        self.wait_inputs()
        self.assertIn("nhiều thư mục", self.panel.status_var.get())
        self.assertFalse(self.queue.added)
        self.assertEqual(self.queue.start_calls, 0)
        self.assertFalse(self.panel._drafts)

    @patch("hongguo_download_ui.resolve_series")
    def test_missing_action_rejects_basename_without_using_default_destination(self, resolver):
        self.panel.load_movie({"series_id": source().series_id, "download_missing": True, "local_folder": "测试片"})
        resolver.assert_not_called()
        self.assertFalse(self.queue.added)
        self.assertIn("đường dẫn đầy đủ", self.panel.status_var.get())

    def test_queue_toolbar_and_card_controls_fit_1280_by_800(self):
        self.root.geometry("1280x800+10000+10000")
        self.panel.pack(fill="both", expand=True)
        self.root.deiconify()
        keys = []
        for index, state in enumerate(("running", "completed", "paused")):
            key = self.queue.add(source(str(7704985117638265918 + index), "全家穿越，我靠爹娘带飞测试电影", 695), Path(self.temp.name), [1, 2, 3])
            self.queue.rows[-1].update(state=state, stage="download", speed_bps=1024 ** 2, active_downloads=3)
            keys.append(key)
        self.panel._refresh_cards()
        self.root.update()
        self.assertGreater(self.panel.canvas.winfo_height(), 350)
        for widget in (self.panel.queue_query_entry, self.panel.queue_filter_combo, self.panel.hide_completed_check,
                       self.panel.start_button, self.panel.pause_button, self.panel.parallel_spin):
            self.assertLessEqual(widget.winfo_rootx() + widget.winfo_width(), self.panel.winfo_rootx() + self.panel.winfo_width())
        for key in keys:
            card = self.panel._cards[key]
            right = card["frame"].winfo_rootx() + card["frame"].winfo_width()
            for container in (card["buttons"], card["task_controls"], card["channel"]):
                if container.winfo_manager():
                    for widget in container.winfo_children():
                        if widget.winfo_manager():
                            self.assertGreater(widget.winfo_width(), 15)
                            self.assertLessEqual(widget.winfo_rootx() + widget.winfo_width(), right)
        self.assertLess(self.panel._cards[keys[1]]["frame"].winfo_height(), self.panel._cards[keys[0]]["frame"].winfo_height())

    @patch("hongguo_download_ui.resolve_series")
    def test_analysis_pool_limits_parallel_reads_and_close_cancels_pending(self, resolver):
        entered, release = threading.Event(), threading.Event()
        lock = threading.Lock()
        called = []
        def resolve(value):
            with lock:
                called.append(value)
                if len(called) == 2:
                    entered.set()
            release.wait(3)
            return source(value, total=2)
        resolver.side_effect = resolve
        try:
            for index in range(6):
                self.panel.load_movie({"series_id": str(7704985117638265918 + index)})
            self.assertTrue(entered.wait(2))
            self.assertEqual(len(called), 2)
            self.panel.close()
            release.set()
            self.panel._analysis_pool.shutdown(wait=True, cancel_futures=True)
            self.assertEqual(len(called), 2)
            self.assertFalse(self.panel._analysis_inputs)
            self.assertFalse(self.queue.added)
        finally:
            release.set()

    @patch("hongguo_download_ui.search_movies")
    @patch("hongguo_download_ui.resolve_series")
    def test_multi_select_search_adds_separate_drafts_without_transfer(self, resolver, search):
        rows = [source("7704985117638265918", "第一部", 5), source("7704985117638265919", "第二部", 8)]
        resolver.side_effect = lambda value: next(row for row in rows if row.series_id == value)
        search.return_value = [{"series_id": row.series_id, "title": row.title, "episode_count": row.episode_count}
                               for row in rows]
        self.panel.load_movie({"search_query": "新片"})
        self.wait_inputs()
        self.panel._search_window.withdraw()
        self.panel._search_select_all_button.invoke()
        self.panel._search_choose_button.invoke()
        self.wait_inputs()
        self.assertEqual(len(self.panel._drafts), 2)
        self.assertFalse(self.queue.added)

    @patch("hongguo_download_ui.HongguoDownloadPanel._request_cover")
    def test_search_checkbox_clicks_keep_other_choices_and_native_ctrl_shift(self, cover):
        self.root.geometry("1280x800+10000+10000")
        self.root.deiconify()
        rows = [{"series_id": str(i), "title": f"Phim {i}", "episode_count": 5}
                for i in range(1, 4)]
        self.panel._show_search_results("test", rows)
        self.panel._search_window.geometry("1140x540+10000+10000")
        self.root.update()
        tree = self.panel._search_tree
        tick_time = 1000

        def click(key, column="selected", state=0):
            nonlocal tick_time
            x, y, width, height = tree.bbox(key, column)
            tick_time += 1000
            tree.event_generate("<ButtonPress-1>", x=x + width // 2, y=y + height // 2,
                                state=state, time=tick_time)
            tree.event_generate("<ButtonRelease-1>", x=x + width // 2, y=y + height // 2,
                                state=state, time=tick_time + 50)
            self.root.update()

        click("2")
        click("3")
        self.assertEqual(set(tree.selection()), {"1", "2", "3"})
        click("1")
        self.assertEqual(set(tree.selection()), {"2", "3"})
        self.assertEqual(tree.set("1", "selected"), "☐")
        self.assertEqual(tree.set("2", "selected"), "☑")
        self.assertIn("2", self.panel._search_selected_count_var.get())
        click("1", "title")
        click("3", "title", state=0x0004)  # Ctrl still adds a distant row.
        self.assertEqual(set(tree.selection()), {"1", "3"})
        click("1", "title")
        click("3", "title", state=0x0001)  # Shift still selects a range.
        self.assertEqual(set(tree.selection()), {"1", "2", "3"})
        self.assertTrue(all(tree.set(key, "selected") == "☑" for key in tree.selection()))

    @patch("hongguo_download_ui.HongguoDownloadPanel._request_cover")
    def test_search_clear_keeps_popup_open_and_double_click_tick_never_submits(self, cover):
        self.root.geometry("1280x800+10000+10000")
        self.root.deiconify()
        self.panel._show_search_results("test", [
            {"series_id": "1", "title": "Phim 1", "episode_count": 5},
            {"series_id": "2", "title": "Phim 2", "episode_count": 8}])
        window = self.panel._search_window
        window.geometry("1140x540+10000+10000")
        self.root.update()
        tree = self.panel._search_tree
        self.panel._search_select_all_button.invoke()
        self.root.update()
        x, y, width, height = tree.bbox("2", "selected")
        with patch.object(self.panel, "choose_search_result") as submit:
            self.panel._on_search_double_click(SimpleNamespace(x=x + width // 2, y=y + height // 2))
            self.panel._on_search_double_click(SimpleNamespace(x=x + width // 2, y=2))
            self.panel._on_search_double_click(SimpleNamespace(x=x + width // 2, y=tree.winfo_height() - 3))
            submit.assert_not_called()
        self.assertEqual(set(tree.selection()), {"1", "2"})
        self.panel._search_clear_button.invoke()
        self.root.update()
        self.assertEqual(tree.selection(), ())
        self.assertIn("0", self.panel._search_selected_count_var.get())
        self.assertEqual(str(self.panel._search_choose_button["state"]), "disabled")
        with patch.object(self.panel, "load_movie") as load:
            self.panel.choose_search_result()
            load.assert_not_called()
        self.assertIs(self.panel._search_window, window)
        self.assertTrue(window.winfo_exists())
        self.panel._search_select_all_button.invoke()
        self.root.update()
        self.assertEqual(set(tree.selection()), {"1", "2"})
        self.assertEqual(str(self.panel._search_choose_button["state"]), "normal")
        tree.focus("1")
        self.panel._on_search_space(SimpleNamespace())
        self.root.update()
        self.assertEqual(tree.selection(), ("2",))

    def test_search_thumbnail_reuses_card_cache_and_keeps_multi_selection(self):
        url = "https://p3-novel.byteimg.com/cover.jpg"
        card_photo = ImageTk.PhotoImage(Image.new("RGB", (105, 140), "red"))
        self.panel._cover_cache[url] = card_photo
        task_id = self.queue.add(source(), Path(self.temp.name), [1])
        self.queue.rows[0]["cover_url"] = url
        self.panel._refresh_cards()
        rows = [{"series_id": "1", "title": "第一部", "episode_count": 695, "cover_url": url},
                {"series_id": "2", "title": "第二部", "episode_count": 100, "cover_url": url}]
        with patch.object(self.panel._cover_pool, "submit") as fetch:
            self.panel._show_search_results("测试", rows)
            self.panel._search_window.withdraw()
            fetch.assert_not_called()
        tree = self.panel._search_tree
        tree.selection_set("1", "2")
        self.panel._apply_search_covers()
        self.assertEqual(tree.selection(), ("1", "2"))
        self.assertEqual(str(tree["selectmode"]), "extended")
        self.assertTrue(tree.item("1", "image"))
        thumbnail = self.panel._search_photos["1"]
        self.assertLessEqual(thumbnail.width(), 54)
        self.assertLessEqual(thumbnail.height(), 72)
        self.assertIs(self.panel._search_photos["1"], self.panel._search_photos["2"])
        self.assertIs(self.panel._cards[task_id]["photo"], card_photo)
        self.assertEqual((card_photo.width(), card_photo.height()), (105, 140))

    @patch("hongguo_download_ui.HongguoDownloadPanel._request_cover")
    def test_search_duration_uses_only_confirmed_total_and_columns_fit(self, cover):
        published = "2026-11-11T08:25:00+00:00"
        rows = [
            {"series_id": "1", "title": "有总时长", "episode_count": 695, "total_duration_seconds": 11520,
             "source_visible_at": published},
            {"series_id": "2", "title": "未知总时长", "episode_count": 695, "duration": 60, "video_duration": 60,
             "first_seen": published, "created_at": published},
            {"series_id": "3", "title": "短片", "episode_count": 3, "total_duration_seconds": 310},
            {"series_id": "4", "title": "错误总时长", "episode_count": 5, "total_duration_seconds": float("nan"),
             "source_visible_at": "not-a-date"},
        ]
        self.root.geometry("1280x800+10000+10000")
        self.root.deiconify()
        self.panel._show_search_results("test", rows)
        self.root.update()
        tree = self.panel._search_tree
        self.assertEqual(tree.set("1", "duration"), "3 giờ 12 phút")
        self.assertEqual(tree.set("2", "duration"), "—")
        self.assertEqual(tree.set("3", "duration"), "5 phút 10 giây")
        self.assertEqual(tree.set("4", "duration"), "—")
        self.assertEqual(tree.set("1", "released"), datetime.fromisoformat(published).astimezone().strftime("%d/%m/%Y %H:%M"))
        self.assertEqual(tree.set("2", "released"), "—")
        self.assertEqual(tree.set("3", "released"), "—")
        self.assertEqual(tree.set("4", "released"), "—")
        self.assertEqual(tree.set("1", "count"), "695")
        tree.selection_set("1", "2")
        self.assertEqual(tree.selection(), ("1", "2"))
        self.assertLessEqual(self.panel._search_window.winfo_width(), 1280)
        columns = ("#0", "selected", "title", "season", "remark", "channel", "count", "released", "duration", "kind")
        self.assertLessEqual(sum(int(tree.column(column, "width")) for column in columns), tree.winfo_width())

    @patch("hongguo_download_ui.HongguoDownloadPanel._request_cover")
    def test_search_season_column_distinguishes_parts_without_guessing_from_count_or_serial(self, cover):
        family = "满门炮灰，唯有小师弟是个祸害"
        rows = [
            {"series_id": "7704256748630068249", "title": family + "第二季", "episode_count": 200},
            {"series_id": "7706858130390387736", "title": family + "第三季", "episode_count": 248},
            {"series_id": "7706858130390387737", "title": family, "episode_count": 200, "serial": "840.2"},
        ]
        self.panel._show_search_results(family, rows)
        tree = self.panel._search_tree
        self.assertEqual(tree.heading("season", "text"), "Phần")
        self.assertFalse(tree.column("season", "stretch"))
        self.assertEqual([tree.set(row["series_id"], "season") for row in rows],
                         ["Phần 2", "Phần 3", "Chưa rõ"])
        self.assertEqual([tree.set(row["series_id"], "count") for row in rows], ["200", "248", "200"])
        self.assertEqual([tree.set(row["series_id"], "title") for row in rows], [row["title"] for row in rows])
        selected = (rows[0]["series_id"], rows[1]["series_id"])
        tree.selection_set(*selected)
        self.panel._search_selection_changed()
        self.assertEqual(tree.selection(), selected)
        self.assertEqual([self.panel._search_records[sid]["title"] for sid in selected],
                         [rows[0]["title"], rows[1]["title"]])

    def test_release_date_does_not_infer_missing_or_ambiguous_timezone(self):
        for value in (None, "", "bad", True, 1762849500, [], {}, "2026-11-11", "2026-11-11T08:25:00"):
            with self.subTest(value=value):
                self.assertEqual(format_release_date(value), "—")
        self.assertEqual(format_release_date("2026-11-11T08:25:00+08:00"),
                         datetime.fromisoformat("2026-11-11T08:25:00+08:00").astimezone().strftime("%d/%m/%Y %H:%M"))

    @patch("hongguo_download_ui.HongguoDownloadPanel._request_cover")
    def test_missing_search_date_fills_after_popup_without_replacing_other_cells_or_selection(self, cover):
        sid, other = "7704985117638265918", "7704985117638265919"
        stamp, known = "2026-10-01T03:00:00+00:00", "2026-11-01T03:00:00+00:00"
        entered, release = threading.Event(), threading.Event()
        main_thread = threading.get_ident()
        def fetch(identifier):
            self.assertNotEqual(threading.get_ident(), main_thread)
            self.assertEqual(identifier, sid)
            entered.set()
            release.wait(3)
            return stamp
        self.date_fetch.side_effect = fetch
        try:
            self.panel._show_search_results("same family", [
                {"series_id": sid, "title": "第一季"},
                {"series_id": other, "title": "第二季", "source_visible_at": known},
                {"series_id": "invalid", "title": "未知"}])
            self.panel._search_window.withdraw()
            self.assertTrue(entered.wait(1))
            tree = self.panel._search_tree
            self.assertEqual(tree.set(sid, "released"), "—")
            self.assertEqual(tree.set(other, "released"), format_release_date(known))
            self.assertIn("Đang lấy ngày", self.panel._search_date_status_var.get())
            self.panel.select_all_search_results()
            before = {key: tree.item(key, "values") for key in tree.get_children()}
            selected = tree.selection()
            release.set()
            self.wait_for(lambda: tree.set(sid, "released") == format_release_date(stamp))
            self.assertEqual(tree.selection(), selected)
            released_index = tuple(tree["columns"]).index("released")
            for key, values in before.items():
                after = tree.item(key, "values")
                self.assertEqual(after[:released_index] + after[released_index + 1:],
                                 values[:released_index] + values[released_index + 1:])
            self.assertEqual(tree.set(other, "released"), format_release_date(known))
            self.assertEqual(tree.set("invalid", "released"), "—")
            self.date_fetch.assert_called_once_with(sid)
            self.date_cache.assert_called_once_with(self.panel.data_dir, {sid: stamp})
        finally:
            release.set()

    @patch("hongguo_download_ui.HongguoDownloadPanel._request_cover")
    def test_missing_date_retry_only_retries_unknown_rows_and_success_cache_survives_popup(self, cover):
        first, second = "7704985117638265918", "7704985117638265919"
        stamp = "2026-10-01T03:00:00+00:00"
        calls = {first: 0, second: 0}
        def fetch(sid):
            calls[sid] += 1
            return stamp if sid == first or calls[sid] > 1 else None
        self.date_fetch.side_effect = fetch
        rows = [{"series_id": first, "title": "第一部"}, {"series_id": second, "title": "第二部"}]
        self.panel._show_search_results("test", rows)
        self.panel._search_window.withdraw()
        self.wait_for(lambda: not self.panel._search_date_pending)
        self.assertEqual(calls, {first: 1, second: 1})
        self.assertIn("1 phim chưa có ngày", self.panel._search_date_status_var.get())
        self.assertEqual(str(self.panel._search_date_retry_button["state"]), "normal")
        self.panel._search_date_retry_button.invoke()
        self.panel._search_date_retry_button.invoke()  # In-flight retries cannot duplicate requests.
        self.wait_for(lambda: not self.panel._search_date_pending)
        self.assertEqual(calls, {first: 1, second: 2})
        self.assertEqual(str(self.panel._search_date_retry_button["state"]), "disabled")
        self.panel._show_search_results("again", rows)
        self.assertEqual(calls, {first: 1, second: 2})
        self.assertTrue(all(self.panel._search_tree.set(sid, "released") == format_release_date(stamp)
                            for sid in (first, second)))

    @patch("hongguo_download_ui.HongguoDownloadPanel._request_cover")
    def test_date_workers_are_bounded_and_close_cancels_unscheduled_rows(self, cover):
        lock, entered, release = threading.Lock(), threading.Event(), threading.Event()
        calls, active, maximum = [], [0], [0]
        def fetch(sid):
            with lock:
                calls.append(sid)
                active[0] += 1
                maximum[0] = max(maximum[0], active[0])
                if active[0] == 3:
                    entered.set()
            release.wait(3)
            with lock:
                active[0] -= 1
            return "2026-10-01T03:00:00+00:00"
        self.date_fetch.side_effect = fetch
        try:
            self.panel._show_search_results("many", [
                {"series_id": str(7704985117638265918 + n), "title": str(n)} for n in range(8)])
            self.assertTrue(entered.wait(1))
            self.assertEqual(len(self.panel._search_date_pending), 3)
            self.assertEqual(len(self.panel._search_date_waiting), 5)
            self.panel.close()
            release.set()
            self.panel._search_date_pool.shutdown(wait=True, cancel_futures=True)
            self.assertEqual((len(calls), maximum[0]), (3, 3))
            self.date_cache.assert_not_called()
            self.assertEqual(self.panel._search_date_pending, {})
            self.assertEqual(self.panel._search_date_waiting, [])
        finally:
            release.set()

    @patch("hongguo_download_ui.HongguoDownloadPanel._request_cover")
    def test_late_date_from_old_popup_never_changes_new_movie_or_dead_window(self, cover):
        sid = "7704985117638265918"
        old, current = "2026-10-01T03:00:00+00:00", "2026-11-01T03:00:00+00:00"
        entered, release = threading.Event(), threading.Event()
        def fetch(_sid):
            entered.set()
            release.wait(3)
            return old
        self.date_fetch.side_effect = fetch
        try:
            self.panel._show_search_results("old", [{"series_id": sid, "title": "旧片"}])
            generation = self.panel._search_date_generation
            self.assertTrue(entered.wait(1))
            self.panel._show_search_results("new", [{"series_id": sid, "title": "新片", "source_visible_at": current}])
            tree = self.panel._search_tree
            release.set()
            self.panel._events.put(("search_date", (generation, sid, old)))
            self.root.update()
            self.panel._apply_search_date(generation, sid, old)
            self.assertEqual((tree.set(sid, "title"), tree.set(sid, "released")), ("新片", format_release_date(current)))
            self.assertEqual(tree.selection(), (sid,))
            self.panel._search_window.destroy()
            self.assertIsNone(self.panel._search_tree)
            self.panel._apply_search_date(generation, sid, old)
            self.date_cache.assert_not_called()
        finally:
            release.set()

    @patch("hongguo_download_ui.HongguoDownloadPanel._request_cover")
    def test_optional_date_fetch_and_cache_failures_keep_rows_usable(self, cover):
        sid = "7704985117638265918"
        self.date_fetch.side_effect = RuntimeError("private URL must not be exposed")
        with self.assertLogs(level="WARNING") as logs:
            self.panel._show_search_results("test", [{"series_id": sid, "title": "片"}])
            self.wait_for(lambda: not self.panel._search_date_pending)
        self.assertNotIn("private URL", " ".join(logs.output))
        self.assertEqual(self.panel._search_tree.set(sid, "released"), "—")
        self.assertEqual(str(self.panel._search_choose_button["state"]), "normal")
        self.date_fetch.side_effect = None
        self.date_fetch.return_value = "2026-10-01T03:00:00+00:00"
        self.date_cache.side_effect = OSError("cache unavailable")
        with self.assertLogs(level="WARNING"):
            self.panel.retry_search_dates()
            self.wait_for(lambda: not self.panel._search_date_pending)
        self.assertEqual(self.panel._search_tree.set(sid, "released"), format_release_date(self.date_fetch.return_value))

    @patch("hongguo_download_ui.HongguoDownloadPanel._request_cover")
    @patch("hongguo_download_ui.download_library.get_download_marks")
    @patch("hongguo_download_ui.download_library.library_revision", return_value=(1,))
    def test_search_remark_refreshes_only_on_revision_and_preserves_selection_and_scroll(self, revision, marks, cover):
        full = {"serial": "800.1", "state": "complete", "completed_count": 5, "total_count": 5, "run_count": 1}
        marks.return_value = {"1": full, "2": dict(full, serial="800.2", state="partial", completed_count=2),
                              "3": dict(full, serial="801.1"), "5": dict(full, serial="447.7", state="local")}
        rows = [{"series_id": str(i), "title": f"电影{i}", "episode_count": 7 if i == 3 else 5}
                for i in range(1, 31)]
        self.root.geometry("1280x800+10000+10000")
        self.root.deiconify()
        self.panel._show_search_results("test", rows)
        self.root.update()
        tree = self.panel._search_tree
        self.assertEqual(tree.heading("remark", "text"), "Remark")
        self.assertIn("Đã tải · STT 800.1", tree.set("1", "remark"))
        self.assertIn("2/5", tree.set("2", "remark"))
        self.assertIn("5/7", tree.set("3", "remark"))
        self.assertEqual(tree.set("4", "remark"), "")
        self.assertIn("Có trên máy · STT 447.7", tree.set("5", "remark"))
        self.assertNotIn("Đã tải", tree.set("5", "remark"))
        marks.assert_called_once()
        tree.selection_set("2", "20")
        tree.focus("20")
        tree.yview_moveto(.5)
        before = tree.yview()
        self.panel._last_search_library_check = 0
        self.panel._refresh_search_remarks()
        self.assertEqual(marks.call_count, 1)
        marks.return_value = {**marks.return_value, "2": dict(full, serial="800.2")}
        revision.return_value = (2,)
        self.panel._last_search_library_check = 0
        with patch.object(tree, "delete", wraps=tree.delete) as delete:
            self.panel._refresh_search_remarks()
            delete.assert_not_called()
        self.assertIn("Đã tải · STT 800.2", tree.set("2", "remark"))
        self.assertEqual(tree.selection(), ("2", "20"))
        self.assertEqual(tree.focus(), "20")
        self.assertEqual(tree.yview(), before)
        self.assertEqual(marks.call_count, 2)
        count = revision.call_count
        self.panel._refresh_search_remarks()
        self.assertEqual(revision.call_count, count)  # Polling is throttled, even if unchanged.
        marks.side_effect = OSError("history unavailable")
        revision.return_value = (3,)
        self.panel._last_search_library_check = 0
        with patch("hongguo_download_ui.logging.exception"):
            self.panel._refresh_search_remarks()
        self.assertIn("Đã tải · STT 800.2", tree.set("2", "remark"))
        self.assertIn("Chưa đọc được lịch sử tải", self.panel._search_summary_var.get())
        marks.side_effect = None
        self.panel._last_search_library_check = 0
        self.panel._refresh_search_remarks()
        self.assertNotIn("Chưa đọc được lịch sử tải", self.panel._search_summary_var.get())
        count = marks.call_count
        self.panel._close_search_results()
        self.panel._refresh_search_remarks(force=True)
        self.assertEqual(marks.call_count, count)

    def test_download_card_shows_registry_serial_without_changing_progress(self):
        key = self.queue.add(source(), Path(self.temp.name), [1, 2, 3])
        self.queue.rows[0]["serial"] = "800.1-2"
        self.panel._refresh_cards()
        self.assertIn("STT 800.1-2", self.panel._cards[key]["meta"]["text"])
        self.assertIn("Đã lưu 0/3", self.panel._cards[key]["meta"]["text"])

    def test_card_channel_explicit_save_custom_clear_and_poll_preserves_input(self):
        movie = source(title="天道余途苍途问道第一季", total=3)
        download_library.set_movie_channel(self.panel.data_dir, "Truong", series_id=movie.series_id, title=movie.title)
        key = self.queue.add(movie, Path(self.temp.name), [1, 2, 3])
        self.panel._refresh_cards()
        editor = self.panel._cards[key]["channel"]
        self.assertEqual(editor.value.get(), "Truong")
        self.assertTrue(set(download_library.CHANNEL_PRESETS).issubset(set(editor.combo["values"])))
        self.panel._refresh_card_channels(force=True)
        with patch("hongguo_channel_ui.library.get_movie_channel", wraps=download_library.get_movie_channel) as read_channel:
            self.panel._last_channel_check = 0
            for _ in range(4):
                self.panel._refresh_cards()
            read_channel.assert_not_called()  # Stable progress polls use the revision cache.
        editor.value.set("Kênh riêng thử nghiệm")
        self.queue.rows[0]["destination"] = str(Path(self.temp.name) / "800.1 new folder")
        download_library.set_movie_channel(self.panel.data_dir, "Phúc", series_id=movie.series_id, title=movie.title)
        self.panel._refresh_cards()
        self.panel._refresh_card_channels(force=True)
        self.assertEqual(editor.value.get(), "Kênh riêng thử nghiệm")
        self.assertEqual(download_library.get_movie_channel(self.panel.data_dir, series_id=movie.series_id, title=movie.title), "Phúc")
        editor.save_button.invoke()
        self.assertEqual(download_library.get_movie_channel(self.panel.data_dir, series_id=movie.series_id, title=movie.title), "Kênh riêng thử nghiệm")
        self.assertIn("Kênh riêng thử nghiệm", download_library.channel_choices(self.panel.data_dir))
        editor.value.set("")
        editor.save_button.invoke()
        self.assertEqual(download_library.get_movie_channel(self.panel.data_dir, series_id=movie.series_id, title=movie.title), "")
        self.assertEqual(len(self.queue.added), 1)  # Channel edits never enqueue a movie.

    @patch("hongguo_download_ui.HongguoDownloadPanel._request_cover")
    def test_search_channel_save_inherits_future_season_and_multi_selection_is_not_bulk_edit(self, cover):
        rows = [{"series_id": "7704985117638265918", "title": "天道余途苍途问道第一季", "episode_count": 3},
                {"series_id": "7704985117638265919", "title": "天道余途苍途问道第二季", "episode_count": 4}]
        self.panel._show_search_results("天道", rows)
        self.panel._search_window.withdraw()
        tree, editor = self.panel._search_tree, self.panel._search_channel_editor
        self.assertEqual(tree.heading("channel", "text"), "Kênh")
        editor.value.set("Cáo")
        editor.save_button.invoke()
        self.assertEqual(tree.set(rows[0]["series_id"], "channel"), "Cáo")
        self.assertEqual(tree.set(rows[1]["series_id"], "channel"), "Cáo")
        editor.value.set("Đang nhập")
        self.panel._refresh_search_remarks(force=True)
        self.assertEqual(editor.value.get(), "Đang nhập")
        tree.selection_set(*(row["series_id"] for row in rows))
        self.panel._select_search_channel()
        self.assertEqual(str(editor.save_button["state"]), "disabled")
        self.assertEqual(tree.selection(), tuple(row["series_id"] for row in rows))
        self.assertEqual(self.queue.added, [])

    def test_card_channel_save_error_keeps_unsaved_text_and_explains_failure(self):
        movie = source(total=3)
        key = self.queue.add(movie, Path(self.temp.name), [1])
        self.panel._refresh_cards()
        editor = self.panel._cards[key]["channel"]
        editor.value.set("Thùy")
        with patch("hongguo_channel_ui.library.set_movie_channel", side_effect=OSError("DB đang bận")):
            editor.save_button.invoke()
        self.panel._refresh_card_channels(force=True)
        self.assertEqual(editor.value.get(), "Thùy")
        self.assertIn("Chưa lưu được kênh", editor.status.get())
        self.assertIn("DB đang bận", editor.status.get())
        self.assertEqual(download_library.get_movie_channel(self.panel.data_dir, series_id=movie.series_id, title=movie.title), "")

    def test_shared_channel_dialog_cancel_and_success_callback(self):
        movie = source(title="天道余途苍途问道第一季", total=3)
        callback = Mock()
        window = edit_movie_channel(self.panel, self.panel.data_dir, series_id=movie.series_id,
                                    title=movie.title, on_saved=callback)
        window.withdraw()
        window.channel_editor.value.set("Cáo")
        window.destroy()
        callback.assert_not_called()
        self.assertEqual(download_library.get_movie_channel(self.panel.data_dir, series_id=movie.series_id, title=movie.title), "")
        window = edit_movie_channel(self.panel, self.panel.data_dir, series_id=movie.series_id,
                                    title=movie.title, on_saved=callback)
        window.withdraw()
        window.channel_editor.value.set("Thùy")
        window.channel_editor.save_button.invoke()
        callback.assert_called_once_with("Thùy")
        self.assertFalse(window.winfo_exists())
        self.assertEqual(download_library.get_movie_channel(self.panel.data_dir, series_id=movie.series_id, title=movie.title), "Thùy")

    @patch("hongguo_download_ui.HongguoDownloadPanel._request_cover")
    def test_search_recognizes_unidentified_imported_movie_without_claiming_verified_download(self, cover):
        library = DownloadLibrary(self.panel.data_dir)
        library.import_legacy([{"folder": str(Path(self.temp.name) / "447.1 未来仙途第一季"),
                                "title": "未来仙途第一季", "number": 447, "season": 1, "serial": "447.1"}])
        self.panel._show_search_results("未来", [{"series_id": "7999999999999999999", "title": "未来仙途第一季", "episode_count": 100},
                                                   {"series_id": "7999999999999999998", "title": "未来仙途第二季", "episode_count": 100}])
        self.panel._search_window.withdraw()
        self.assertEqual(self.panel._search_tree.set("7999999999999999999", "remark"), "Có trên máy · STT 447.1")
        self.assertEqual(self.panel._search_tree.set("7999999999999999998", "remark"), "")

    @patch("hongguo_download_ui.HongguoDownloadPanel._request_cover")
    def test_late_thumbnail_from_previous_search_does_not_replace_current_result(self, request):
        old_url = "https://p3-novel.byteimg.com/old.jpg"
        new_url = "https://p3-novel.byteimg.com/new.jpg"
        old = [{"series_id": "1", "title": "旧片", "episode_count": 5, "cover_url": old_url}]
        new = [{"series_id": "1", "title": "新片", "episode_count": 8, "cover_url": new_url}]
        self.panel._show_search_results("old", old)
        self.panel._show_search_results("new", new)
        self.panel._search_window.withdraw()
        self.panel._events.put(("cover", (old_url, Image.new("RGB", (105, 140), "red"))))
        self.wait_for(lambda: old_url in self.panel._cover_cache)
        self.assertFalse(self.panel._search_tree.item("1", "image"))
        self.assertEqual(self.panel._search_tree.item("1", "text"), "Đang tải")
        self.panel._events.put(("cover", (new_url, Image.new("RGB", (105, 140), "blue"))))
        self.wait_for(lambda: "1" in self.panel._search_photos)
        self.assertEqual(self.panel._search_tree.set("1", "title"), "新片")
        self.assertEqual(ImageTk.getimage(self.panel._search_photos["1"]).getpixel((0, 0))[:3], (0, 0, 255))
        self.assertEqual(self.panel._search_tree.selection(), ("1",))

    @patch("hongguo_download_ui.HongguoDownloadPanel._request_cover")
    def test_thumbnail_after_result_window_destroy_is_safe(self, request):
        url = "https://p3-novel.byteimg.com/late.jpg"
        self.root.report_callback_exception = Mock()
        self.panel._show_search_results("test", [{"series_id": "1", "title": "片", "cover_url": url}])
        self.panel._search_window.destroy()
        self.panel._events.put(("cover", (url, Image.new("RGB", (105, 140), "red"))))
        self.wait_for(lambda: url in self.panel._cover_cache)
        self.panel._apply_search_covers()
        self.root.report_callback_exception.assert_not_called()

    @patch("hongguo_download_ui.HongguoDownloadPanel._request_cover")
    def test_missing_or_failed_thumbnail_preserves_search_rows(self, request):
        url = "https://p3-novel.byteimg.com/unavailable.jpg"
        self.panel._show_search_results("test", [
            {"series_id": "1", "title": "无图", "episode_count": 5, "cover_url": ""},
            {"series_id": "2", "title": "失败", "episode_count": 8, "cover_url": url}])
        self.panel._search_window.withdraw()
        self.panel._events.put(("cover", (url, None)))
        self.wait_for(lambda: url in self.panel._cover_cache)
        self.assertEqual(self.panel._search_tree.get_children(), ("1", "2"))
        self.assertEqual(self.panel._search_tree.item("1", "text"), "Chưa có")
        self.assertEqual(self.panel._search_tree.item("2", "text"), "Lỗi ảnh")
        self.panel._search_tree.selection_set("1", "2")
        self.assertEqual(self.panel._search_tree.selection(), ("1", "2"))

    @patch("hongguo_download_ui.urlopen", side_effect=OSError("temporary cover failure"))
    def test_cover_failure_has_cooldown_and_only_one_automatic_retry(self, request):
        url = "https://p3-novel.byteimg.com/temporary.jpg"
        self.assertTrue(self.panel._request_cover(url))
        self.wait_for(lambda: url in self.panel._cover_cache and url not in self.panel._cover_pending)
        self.assertIsNone(self.panel._cover_cache[url])
        for _ in range(10):
            self.assertFalse(self.panel._request_cover(url))
        self.assertEqual(request.call_count, 1)
        with patch("hongguo_download_ui.time.monotonic", return_value=self.panel._cover_retry_at[url] + 1):
            self.assertTrue(self.panel._request_cover(url))
        self.wait_for(lambda: url in self.panel._cover_cache and url not in self.panel._cover_pending)
        with patch("hongguo_download_ui.time.monotonic", return_value=self.panel._cover_retry_at[url] + 3600):
            for _ in range(10):
                self.assertFalse(self.panel._request_cover(url))
        self.assertEqual(request.call_count, 2)
        self.assertTrue(self.panel._request_cover(url, force=True))
        self.wait_for(lambda: url in self.panel._cover_cache and url not in self.panel._cover_pending)
        self.assertEqual(request.call_count, 3)  # Explicit retry is still available.

    def test_old_heic_cover_key_fetches_compatible_jpeg_and_decodes_in_worker(self):
        original = "https://p6-novel.fqnovelpic.com/novel-pic/cover-id~tplv-noop.heic?token=not-forwarded"
        raw = io.BytesIO()
        Image.new("RGB", (400, 600), "green").save(raw, format="JPEG")
        with patch("hongguo_download_ui.urlopen", return_value=io.BytesIO(raw.getvalue())) as request:
            self.assertTrue(self.panel._request_cover(original))
            self.wait_for(lambda: original in self.panel._cover_cache)
            self.assertEqual(request.call_args.args[0].full_url,
                             "https://p3-novel.byteimg.com/novel-pic/cover-id~tplv-shrink:640:0.image")
        photo = self.panel._cover_cache[original]
        self.assertIsNotNone(photo)
        self.assertLessEqual(photo.width(), 105)
        self.assertLessEqual(photo.height(), 140)
        self.assertFalse(self.panel._cover_pending)

    def test_manual_cover_retry_touches_only_current_failures_preserves_success_and_selection(self):
        good = "https://p3-novel.byteimg.com/good.jpg"
        failed = "https://p3-novel.byteimg.com/current-failed.jpg"
        old = "https://p3-novel.byteimg.com/old-result.jpg"
        photo = ImageTk.PhotoImage(Image.new("RGB", (105, 140), "red"))
        self.panel._cover_cache.update({good: photo, failed: None, old: None})
        self.panel._cover_auto_retries.update({failed: 1, old: 1})
        self.panel._show_search_results("test", [
            {"series_id": "1", "title": "正常", "cover_url": good},
            {"series_id": "2", "title": "失败", "cover_url": failed},
            {"series_id": "3", "title": "共用图片", "cover_url": failed}])
        self.panel._search_window.withdraw()
        tree = self.panel._search_tree
        tree.selection_set("1", "2")
        success_photo = self.panel._search_photos["1"]
        with patch.object(self.panel._cover_pool, "submit") as submitted:
            self.panel._search_retry_button.invoke()
            self.panel._search_retry_button.invoke()
            self.assertEqual(submitted.call_count, 1)  # Duplicate URL/pending clicks share one request.
        self.assertEqual(tree.selection(), ("1", "2"))
        self.assertEqual(tree.item("2", "text"), "Đang tải")
        self.assertIs(self.panel._cover_cache[good], photo)
        self.assertIs(self.panel._search_photos["1"], success_photo)
        self.assertIsNone(self.panel._cover_cache[old])
        self.assertNotIn(old, self.panel._cover_pending)
        self.panel._events.put(("cover", (failed, Image.new("RGB", (105, 140), "blue"))))
        self.wait_for(lambda: "2" in self.panel._search_photos)
        self.assertIs(self.panel._search_photos["2"], self.panel._search_photos["3"])
        self.assertEqual(tree.selection(), ("1", "2"))

    @patch("hongguo_download_ui.HongguoDownloadPanel._request_cover")
    def test_search_footer_stays_visible_below_25_thumbnail_rows(self, request):
        self.root.geometry("1280x800+10000+10000")
        self.root.deiconify()
        rows = [{"series_id": str(7700000000000000000 + number),
                 "title": "破碗问道第二季", "episode_count": 100} for number in range(25)]
        self.panel._show_search_results("破碗问道第二季", rows)
        window = self.panel._search_window
        for geometry in ("1140x540+10000+10000", "980x420+10000+10000"):
            window.geometry(geometry)
            self.root.update()
            for widget in (self.panel._search_choose_button, self.panel._search_retry_button,
                           self.panel._search_date_retry_button,
                           self.panel._search_select_all_button, self.panel._search_clear_button,
                           self.panel._search_horizontal_scrollbar,
                           self.panel._search_channel_editor.combo, self.panel._search_channel_editor.save_button):
                self.assertTrue(widget.winfo_ismapped())
                self.assertGreater(widget.winfo_height(), 10)
                self.assertLessEqual(widget.winfo_rooty() + widget.winfo_height(), window.winfo_rooty() + window.winfo_height())
                self.assertLessEqual(widget.winfo_rootx() + widget.winfo_width(), window.winfo_rootx() + window.winfo_width())
            self.assertGreater(self.panel._search_tree.winfo_height(), 80)
            tree = self.panel._search_tree
            tree.xview_moveto(1)
            self.root.update()
            x, _y, width, _height = tree.bbox(tree.get_children()[0], "kind")
            self.assertLessEqual(x + width, tree.winfo_width())

    @patch("hongguo_download_ui.search_movies", side_effect=RuntimeError("Kiểm tra mạng"))
    def test_search_error_keeps_active_cards_and_restores_search_control(self, search):
        self.queue.add(source(), Path(self.temp.name), [1])
        self.panel._refresh_cards()
        self.panel.search_var.set("Tên")
        self.panel.search_by_name()
        self.wait_inputs()
        self.assertEqual(len(self.panel._cards), 1)
        self.assertIn("Kiểm tra mạng", self.panel.status_var.get())
        self.assertEqual(str(self.panel.search_button["state"]), "normal")

    @patch("hongguo_download_ui.HongguoDownloadPanel._request_cover")
    @patch("hongguo_download_ui.enrich_search_release_dates")
    @patch("hongguo_download_ui.enrich_search_seasons")
    @patch("hongguo_download_ui.search_movies")
    def test_search_enriches_exact_query_seasons_before_dates_and_discloses_catalogue_rows(self, search, seasons, dates, cover):
        family = "满门炮灰，唯有小师弟是个祸害"
        found = [{"series_id": "7704256748630068249", "title": family, "episode_count": 200}]
        enriched = [dict(found[0], title=family + "第二季"),
                    {"series_id": "7700946373402692633", "title": family + "第一季", "episode_count": 275,
                     "discovery_source": "local-catalogue-season"}]
        search.return_value = found
        order = []
        def enrich_seasons(rows, query, data_dir):
            order.append("seasons")
            self.assertEqual(rows, found)
            self.assertEqual(query, family)
            self.assertEqual(data_dir, self.panel.data_dir)
            return enriched
        def enrich_dates(rows, data_dir):
            order.append("dates")
            self.assertEqual(rows, enriched)
            self.assertEqual(data_dir, self.panel.data_dir)
            return rows
        seasons.side_effect, dates.side_effect = enrich_seasons, enrich_dates
        self.panel.search_var.set(" " + family + " ")
        self.panel.search_by_name()
        self.wait_inputs()
        self.assertEqual(order, ["seasons", "dates"])
        seasons.assert_called_once_with(found, family, self.panel.data_dir)
        dates.assert_called_once_with(enriched, self.panel.data_dir)
        tree = self.panel._search_tree
        self.assertEqual(tree.get_children(), tuple(row["series_id"] for row in enriched))
        self.assertEqual(tree.set(enriched[0]["series_id"], "season"), "Phần 2")
        self.assertEqual(tree.set(enriched[1]["series_id"], "season"), "Phần 1")
        self.assertIn("1 phần từ danh mục đã lưu", self.panel._search_summary_var.get())

    @patch("hongguo_download_ui.HongguoDownloadPanel._request_cover")
    @patch("hongguo_download_ui.enrich_search_release_dates", side_effect=lambda rows, data_dir: rows)
    @patch("hongguo_download_ui.enrich_search_seasons", side_effect=RuntimeError("cache unavailable"))
    @patch("hongguo_download_ui.search_movies", return_value=[
        {"series_id": "7704985117638265918", "title": "第一季", "episode_count": 8}])
    def test_optional_season_cache_failure_preserves_search_and_date_enrichment(self, search, seasons, dates, cover):
        self.panel.search_var.set("第一季")
        with self.assertLogs(level="WARNING"):
            self.panel.search_by_name()
            self.wait_inputs()
        dates.assert_called_once_with(search.return_value, self.panel.data_dir)
        self.assertEqual(self.panel._search_tree.get_children(), ("7704985117638265918",))
        self.assertEqual(self.panel._search_tree.set("7704985117638265918", "season"), "Phần 1")
        self.assertNotIn("phần từ danh mục đã lưu", self.panel._search_summary_var.get())

    @patch("hongguo_download_ui.HongguoDownloadPanel._request_cover")
    @patch("hongguo_download_ui.enrich_search_release_dates", side_effect=RuntimeError("cache unavailable"))
    @patch("hongguo_download_ui.search_movies", return_value=[
        {"series_id": "7704985117638265918", "title": "第一部", "episode_count": 8}])
    def test_optional_release_cache_failure_keeps_usable_search_results(self, search, enrich, cover):
        self.panel.search_var.set("第一部")
        with self.assertLogs(level="WARNING"):
            self.panel.search_by_name()
            self.wait_inputs()
        tree = self.panel._search_tree
        self.assertIsNotNone(tree)
        self.assertEqual(tree.get_children(), ("7704985117638265918",))
        self.assertEqual(tree.set("7704985117638265918", "released"), "—")
        self.assertEqual(str(self.panel._search_choose_button["state"]), "normal")
        self.assertEqual(str(self.panel.search_button["state"]), "normal")

    def test_close_is_idempotent_and_closes_persistent_queue(self):
        self.panel.close()
        self.panel.close()
        self.assertEqual(self.queue.close_calls, 1)
        self.provider.assert_called_once()


class InputTests(unittest.TestCase):
    def test_telemetry_does_not_invent_rate_from_existing_file_size(self):
        for row in ({"state": "running", "downloaded_bytes": 100_000_000, "total_bytes": 200_000_000},
                    {"state": "running", "speed_bps": float("nan"), "active_downloads": 2, "eta_seconds": float("inf")},
                    {"state": "paused", "speed_bps": 1_000_000, "active_downloads": 1, "eta_seconds": 100}):
            value = telemetry_text(row)
            self.assertNotIn("B/s", value)
            self.assertNotIn("Còn khoảng", value)

    def test_ranges_and_limit_normalization(self):
        self.assertEqual(chosen_numbers("all", "", "", 3), [1, 2, 3])
        self.assertEqual(chosen_numbers("range", "2", "4", 5), [2, 3, 4])
        for first, last in (("0", "2"), ("3", "2"), ("1", "6"), ("x", "3")):
            with self.subTest(first=first, last=last), self.assertRaises(ValueError):
                chosen_numbers("range", first, last, 5)
        for value, expected in ((None, 10), ("", 10), ("bad", 10), (0, 1), (-5, 1), ("2", 2), (99, 10), (True, 10)):
            self.assertEqual(normalize_parallel(value), expected)


class RetryTelemetryTests(unittest.TestCase):
    def test_pending_source_retries_remain_visible_beside_live_download_metrics(self):
        text = telemetry_text({"state": "running", "stage": "download", "active_downloads": 2,
                               "pending_source_retries": 3, "source_wait": False,
                               "speed_bps": 2.5 * 1024 ** 2})
        for expected in ("Đang tải dữ liệu", "2 luồng tải", "3 tập chờ thử lại", "2.5 MB/s"):
            self.assertIn(expected, text)
        self.assertNotIn("Chờ lấy nguồn", text)
        self.assertNotIn("hồi phục", text)

    def test_pending_source_retries_do_not_hide_real_wait_and_zero_adds_no_label(self):
        text = telemetry_text({"state": "running", "stage": "source_wait", "pending_source_retries": 1})
        self.assertIn("Chờ lấy nguồn", text)
        self.assertIn("1 tập chờ thử lại", text)
        for count in (None, 0, -1, True, "3", float("nan")):
            with self.subTest(count=count):
                text = telemetry_text({"state": "running", "stage": "waiting", "pending_source_retries": count})
                self.assertNotIn("tập chờ thử lại", text)


class TotalDurationTests(unittest.TestCase):
    def test_duration_formats_hours_minutes_and_seconds(self):
        for value, expected in ((11520, "3 giờ 12 phút"), (3600, "1 giờ"),
                                (310, "5 phút 10 giây"), (300, "5 phút"),
                                (59, "59 giây"), (1.9, "1 giây"), (.5, "Dưới 1 giây")):
            with self.subTest(value=value):
                self.assertEqual(format_total_duration(value), expected)

    def test_missing_invalid_and_ambiguous_values_have_no_estimate(self):
        for value in (None, "3600", "", 0, -1, True, False, [], {}, float("nan"), float("inf"), 10 ** 400):
            with self.subTest(value=repr(value)):
                self.assertEqual(format_total_duration(value), "—")


if __name__ == "__main__":
    unittest.main()

