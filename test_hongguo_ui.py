"""UI regressions for source/local matching; no network or Windows changes."""
from pathlib import Path
from types import SimpleNamespace
import tempfile
import tkinter as tk
from tkinter import ttk
import unittest
from unittest.mock import Mock, patch

from hongguo_monitor import MovieStore
from hongguo_ui import HongguoPanel, format_agent_usage
from hongguo_watch_ui import HongguoWatchPanel


def movie(title="基因猎食者：觉醒第五季", series_id="1234567890123456789"):
    return {"series_id": series_id, "title": title, "episode_count": 200,
            "url": "https://hongguoduanju.com/detail?series_id=" + series_id,
            "content_type": "comic-drama"}


def local_entry(folder="E:\\Movies\\123.4 基因猎食者：觉醒第四季"):
    return {"folder_path": folder, "folder_name": "123.4 基因猎食者：觉醒第四季",
            "title": "基因猎食者:觉醒第四季", "season": 4, "episode_count": 149}


class HongguoUIRegressionTests(unittest.TestCase):
    def test_notification_reveals_seen_update_clears_search_and_selects_saved_identity(self):
        event = {**movie(), "event_key": "season:基因猎食者觉醒:5", "kind": "new_season",
                 "local_season": 4, "source_season": 5, "is_new": False,
                 "first_seen": "2026-10-27T21:19:18+07:00", "evidence": "Đúng phần 5."}
        panel = self.watch_panel(events=[event])
        panel.query_var.set("unrelated search")
        panel.unread_var.set(True)
        panel.tabs.select(1)
        self.assertTrue(panel.show_notification(event_keys=[event["event_key"]]))
        self.assertEqual(panel.query_var.get(), "")
        self.assertFalse(panel.unread_var.get())
        self.assertEqual(panel.tabs.index(panel.tabs.select()), 0)
        self.assertEqual(panel.updates.selection(), (event["event_key"],))
        self.assertEqual(panel.selected_movie["series_id"], event["series_id"])
        panel.store.list_updates.assert_called_with(only_new=False, query="", include_all_types=True)
        panel.store.mark_all_updates_seen.assert_not_called()
        panel.store.mark_notified.assert_not_called()
        panel.store.save_settings.assert_not_called()
        panel.refresh()
        self.assertEqual(panel.updates.selection(), (event["event_key"],))

    def test_notification_missing_identity_does_not_select_an_unrelated_update(self):
        event = {**movie(), "event_key": "season:基因猎食者觉醒:5", "kind": "new_season",
                 "local_season": 4, "source_season": 5}
        panel = self.watch_panel(events=[event])
        self.assertFalse(panel.show_notification(event_keys=["season:another:2"]))
        self.assertIsNone(panel.selected_movie)
        self.assertIn("Không tìm thấy", panel.detail_var.get())

    def test_open_actions_follow_active_view_and_do_not_reuse_filtered_update(self):
        entry = local_entry()
        event = {**movie(), "event_key": "season:one:5", "kind": "new_season",
                 "local_folders": [entry["folder_path"]], "local_season": 4, "source_season": 5}
        panel = self.watch_panel(events=[event], details={"entries": [entry]})
        panel.updates.selection_set(event["event_key"])
        panel.select_update()
        self.assertIsNotNone(panel.selected_movie)
        panel.tabs.select(1)
        panel.library.selection_set(entry["folder_path"])
        with patch("hongguo_watch_ui.webbrowser.open") as browser:
            panel.open_movie()
            browser.assert_not_called()
        with patch("hongguo_watch_ui.subprocess.Popen") as explorer:
            panel.open_folder()
            explorer.assert_called_once_with(["explorer", entry["folder_path"]])
        panel.tabs.select(0)
        panel.store.list_updates.return_value = []
        panel.refresh()
        with patch("hongguo_watch_ui.webbrowser.open") as browser, patch("hongguo_watch_ui.subprocess.Popen") as explorer:
            panel.open_movie()
            panel.open_folder()
            browser.assert_not_called()
            explorer.assert_not_called()
        self.assertIsNone(panel.selected_movie)
        self.assertIsNone(panel.selected_folder)

    def test_committed_watch_results_appear_while_long_scan_is_still_running(self):
        panel = self.watch_panel()
        panel.owner.busy = True
        event = {**movie(), "event_key": "episodes:one:200", "kind": "episode_update",
                 "old_episode_count": 149, "new_episode_count": 200}
        panel.store.list_updates.return_value = [event]
        panel._periodic()
        self.assertEqual(panel.updates.get_children(), (event["event_key"],))

    def test_selected_source_details_refresh_episode_count_without_refetching_same_cover(self):
        record = {**movie(), "cover_url": "https://example.invalid/cover.jpg", "intro": "Mô tả",
                  "tags": [], "is_new": False, "first_seen": "2026-10-27T21:00:00+07:00"}
        store = Mock()
        store.list_movies.return_value = [record]
        store.settings.return_value = {"enabled": False, "times": ["09:00", "21:00"],
                                       "content_types": ["comic-drama"]}
        store.metadata.return_value = {"movie_count": 1}
        with patch("hongguo_ui.MovieStore", return_value=store), patch("hongguo_ui.threading.Thread") as worker:
            panel = HongguoPanel(self.root, Path("E:/Example"))
            panel.tree.selection_set(record["series_id"])
            panel.select_movie()
            self.assertIn("200 tập", panel.info_var.get())
            worker.assert_called_once()
            store.list_movies.return_value = [{**record, "episode_count": 220}]
            panel.refresh()
            self.assertIn("220 tập", panel.info_var.get())
            worker.assert_called_once()

    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()
        self.root.geometry("1300x820")
        ttk.Style(self.root).configure("Hongguo.Treeview", rowheight=40)

    def tearDown(self):
        # Panels own periodic timers. Cancel them before destroying the hidden
        # interpreter so later tests never inherit a stale Tk callback.
        for timer in self.root.tk.call("after", "info"):
            # Let the owning widget remove its Python callback on destroy.
            self.root.tk.call("after", "cancel", timer)
        self.root.destroy()

    def watch_panel(self, *, events=None, details=None, movies=None, metadata=None, settings=None, reviews=None):
        store = Mock()
        store.list_updates.return_value = events or []
        store.watch_details.return_value = details or {"entries": [], "confirmed": [], "families": [], "ambiguous": []}
        store.list_movies.return_value = movies or []
        store.watch_summary.return_value = {"root": "E:\\Movies"}
        store.metadata.return_value = metadata or {}
        store.settings.return_value = settings or {"deep_search": False}
        store.list_agent_reviews.return_value = reviews or []
        owner = SimpleNamespace(store=store, status_var=tk.StringVar(self.root, "Sẵn sàng"), busy=False, scan_now=lambda: None)
        panel = HongguoWatchPanel(self.root, owner)
        panel.pack(fill="both", expand=True)
        self.root.update_idletasks()
        return panel

    def test_update_displays_singular_local_title_and_selection_evidence(self):
        entry = local_entry()
        event = {**movie(), "event_key": "episodes:123:200", "kind": "episode_update",
                 "local_title": entry["title"], "local_folders": [entry["folder_path"]],
                 "old_episode_count": 149, "new_episode_count": 200,
                 "evidence": "Nguồn có 200 tập, vượt mốc 149 tập.",
                 "first_seen": "2026-10-27T02:00:00+00:00"}
        panel = self.watch_panel(events=[event])
        values = panel.updates.item(event["event_key"], "values")
        self.assertEqual(values[1], Path(entry["folder_path"]).name)
        self.assertEqual(values[3], "149 → 200 tập")
        panel.updates.selection_set(event["event_key"])
        panel.select_update()
        self.assertEqual(panel.selected_folder, entry["folder_path"])
        self.assertEqual(panel.selected_movie["series_id"], event["series_id"])
        self.assertIn(event["evidence"], panel.detail_var.get())

    def test_ambiguous_family_paths_are_marked_for_manual_matching(self):
        entry = local_entry()
        details = {"entries": [entry], "confirmed": [], "families": [],
                   "ambiguous": [{"base_title": "基因猎食者觉醒", "local_folders": [entry["folder_path"]],
                                  "reason": "Nhiều mã phim cùng tên và cùng mùa"}]}
        panel = self.watch_panel(details=details)
        values = panel.library.item(entry["folder_path"], "values")
        self.assertEqual(values[3], "Nhiều kết quả · cần ghép")
        self.assertNotEqual(values[3], "Chưa thấy trong phạm vi dò")
        self.assertFalse(panel.library_records[entry["folder_path"]]["sources"])

    def test_family_only_match_keeps_new_season_source_and_counts_as_matched(self):
        entry = local_entry()
        source = movie()
        details = {"entries": [entry], "confirmed": [], "ambiguous": [], "unmatched": [],
                   "families": [{"base_title": "基因猎食者觉醒", "matched": True,
                                 "local_folders": [entry["folder_path"]], "local_max_season": 4,
                                 "source_movies": [source]}]}
        panel = self.watch_panel(details=details, movies=[source])
        values = panel.library.item(entry["folder_path"], "values")
        self.assertEqual(values[3], "Cùng bộ · có mùa khác")
        self.assertEqual(values[4], source["title"])
        self.assertIn("ghép rõ 1; còn 0 chưa ghép", panel.summary_var.get())
        panel.library.selection_set(entry["folder_path"])
        panel.select_local()
        self.assertEqual(panel.selected_movie["url"], source["url"])

    def test_partial_deep_search_shows_checked_total_remaining_and_limitation(self):
        panel = self.watch_panel(
            settings={"deep_search": True},
            metadata={"search_checked": 65, "search_total": 220, "search_remaining": 155, "search_partial": True},
        )
        self.assertIn("Tra tên: 65/220; còn 155 · kết quả có giới hạn", panel.summary_var.get())
        self.assertNotIn("hoàn tất", panel.summary_var.get().casefold())

    def test_uncertain_agent_review_is_separate_and_preserves_selection_evidence(self):
        entry = local_entry()
        review = {**movie(), "review_id": "uncertain-family-123", "status": "needs_review",
                  "query": entry["title"], "family_key": "基因猎食者觉醒", "local_folders": [entry["folder_path"]],
                  "reason": "Tên gần giống; chưa xác định đúng bản phim.",
                  "evidence": "Nguồn công khai chưa đủ bằng chứng về mùa của bản này."}
        panel = self.watch_panel(
            reviews=[review], settings={"agent_enabled": True, "content_types": ["comic-drama"]},
            metadata={"agent_status": {"checked": 3, "total": 12, "remaining": 9}},
        )
        self.assertFalse(panel.updates.get_children())
        self.assertEqual(panel.reviews.get_children(), (review["review_id"],))
        self.assertEqual(tuple(panel.review_type_box["values"]), ("Hoạt hình",))
        self.assertEqual(panel.reviews.item(review["review_id"], "values")[2], review["reason"])
        self.assertIn("Agent đã xử lý 3/12; còn 9 nhóm", panel.summary_var.get())
        panel.reviews.selection_set(review["review_id"])
        panel.select_review()
        self.assertEqual(panel.selected_folder, entry["folder_path"])
        self.assertEqual(panel.selected_movie["url"], review["url"])
        self.assertIn(review["reason"], panel.detail_var.get())
        self.assertIn(review["evidence"], panel.detail_var.get())
        panel.refresh()
        self.assertEqual(panel.reviews.selection(), (review["review_id"],))
        self.assertFalse(panel.updates.get_children())
        panel.store.approve_agent_review.assert_not_called()

    def test_agent_settings_disable_chrome_and_persist_batch_and_quota_reserve(self):
        with tempfile.TemporaryDirectory(prefix="hongguo-agent-ui-") as directory:
            app_dir = Path(directory)
            store = MovieStore(app_dir / "data" / "hongguo")
            store.save_settings({"agent_enabled": True, "deep_search": True,
                                 "agent_batch_size": 9, "agent_min_remaining_percent": 25})
            with patch("hongguo_ui.MovieStore", return_value=store):
                panel = HongguoPanel(self.root, app_dir)
            self.assertTrue(panel.agent_enabled_var.get())
            self.assertTrue(panel.deep_search_check.instate(["disabled"]))
            self.assertFalse(panel.deep_search_var.get())
            self.assertEqual(panel.agent_batch_var.get(), "9")
            self.assertEqual(panel.agent_min_remaining_var.get(), "25")
            panel.agent_batch_var.set("7")
            panel.agent_min_remaining_var.set("30")
            with patch("hongguo_ui.configure_schedule") as configure, patch.object(panel, "_start_job", side_effect=lambda work: work()):
                panel.save_schedule()
            configure.assert_called_once_with(app_dir, False, ["09:00", "21:00"])
            saved = store.settings()
            self.assertTrue(saved["agent_enabled"])
            self.assertFalse(saved["deep_search"])
            self.assertEqual(saved["agent_batch_size"], 7)
            self.assertEqual(saved["agent_min_remaining_percent"], 30)

    def test_saved_source_types_initialize_controls_and_persist_changes(self):
        with tempfile.TemporaryDirectory(prefix="hongguo-ui-") as directory:
            app_dir = Path(directory)
            store = MovieStore(app_dir / "data" / "hongguo")
            store.save_settings({"content_types": ["comic-drama", "ai-drama"], "times": ["09:00", "21:00"]})
            with patch("hongguo_ui.MovieStore", return_value=store):
                panel = HongguoPanel(self.root, app_dir)
            self.assertEqual({kind for kind, value in panel.category_vars.items() if value.get()}, {"comic-drama", "ai-drama"})
            panel.category_vars["real-drama"].set(True)
            panel.category_vars["comic-drama"].set(False)
            panel.enabled_var.set(True)
            panel.deep_search_var.set(True)
            panel.time_one.set("08:30")
            panel.time_two.set("20:30")
            with patch("hongguo_ui.configure_schedule") as configure, patch.object(panel, "_start_job", side_effect=lambda work: work()):
                panel.save_schedule()
            configure.assert_called_once_with(app_dir, True, ["08:30", "20:30"])
            self.assertEqual(set(store.settings()["content_types"]), {"real-drama", "ai-drama"})
            self.assertTrue(store.settings()["enabled"])
            self.assertTrue(store.settings()["deep_search"])
            with patch("hongguo_ui.MovieStore", return_value=store):
                reopened = HongguoPanel(self.root, app_dir)
            self.assertEqual({kind for kind, value in reopened.category_vars.items() if value.get()}, {"real-drama", "ai-drama"})
            self.assertEqual([reopened.time_one.get(), reopened.time_two.get()], ["08:30", "20:30"])
            self.assertTrue(reopened.deep_search_var.get())


class AgentUsageFormattingTests(unittest.TestCase):
    def test_usage_preserves_real_five_hour_and_weekly_windows(self):
        text = format_agent_usage({"available": True, "windows": [
            {"window_minutes": 300, "remaining_percent": 82, "resets_at": None},
            {"window_minutes": 10080, "remaining_percent": 37, "resets_at": None},
        ]})
        self.assertIn("82% / 5 giờ", text)
        self.assertIn("37% / 7 ngày", text)
        self.assertNotIn("/ 1 ngày", text)

    def test_unavailable_usage_never_claims_zero_remaining(self):
        for usage in ({"available": False, "windows": []}, None, {"available": True, "windows": [
            {"window_minutes": 10080, "remaining_percent": None},
        ]}):
            with self.subTest(usage=usage):
                text = format_agent_usage(usage)
                self.assertNotIn("0%", text)
                self.assertTrue("Chưa đọc được" in text or "chưa trả về hạn mức" in text)


if __name__ == "__main__":
    unittest.main()
