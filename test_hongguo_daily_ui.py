import gc
"""Daily tab source routing, local-update wording and cancellation; no live sources."""
from pathlib import Path
from datetime import date, datetime, timedelta, timezone
import tempfile
import threading
import time
import tkinter as tk
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace
from PIL import Image

from hongguo_daily_ui import (HongguoDailyPanel, LEGACY_MODE_SEASONS, LEGACY_LOCAL_MODE_SEASONS, MODE_SEASONS, MODE_RANK,
                              MODE_DAY, SOURCE_APP, SOURCE_HG, SCAN_SCOPE, local_note)
from hongguo_labels import genre_labels
from hongguo_download_library import DownloadLibrary
from hongguo_daily import DailyStore
import hongguo_download_library as download_library

def wait_daily_view(root, panel, timeout=8):
    deadline = time.monotonic() + timeout
    while (panel._view_loading or panel._library_thread is not None) and time.monotonic() < deadline:
        root.update()
        time.sleep(.005)
    assert not panel._view_loading, "daily view did not finish"
    assert panel._library_thread is None, "library refresh did not finish"



RESULT = {"items": [], "ranks": {}, "pages": 2, "updates": [],
          "errors": ["Một bảng chưa đọc đủ; giữ bảng cũ."]}


class DailySourceUITests(unittest.TestCase):
    def setUp(self):
        gc.collect()  # Dispose prior Tk test cycles on the owning thread.
        self.temp = tempfile.TemporaryDirectory()
        self.root = tk.Tk()
        self.root.withdraw()
        self.patches = [patch.object(HongguoDailyPanel, "_check_hg"),
                        patch.object(HongguoDailyPanel, "_schedule_auto"),
                        patch("hongguo_daily_ui.hongguo_windows.show_notification"),
                        patch("hongguo_daily_ui.hg.find_hg_exe", return_value=None)]
        for patcher in self.patches:
            patcher.start()
        self.panel = HongguoDailyPanel(self.root, Path(self.temp.name) / "data",
                                       library_root=lambda: Path(self.temp.name) / "movies")
        store = self.panel.store
        wait_daily_view(self.root, self.panel)
        store.known_ids = Mock(return_value={"known"})
        store.local_refresh_ids = Mock(return_value=["local-id"])
        store.stats_refresh_ids = Mock(return_value=["7704892301352373310"])
        store.scan_filter_cache = Mock(return_value={"7704892301352373310": {"title": "Cached", "tags": ["爱情"]}})
        store.filter_facts = Mock(return_value={"7705369438823926846": {"title": "Hidden", "tags": ["爱情"]}})
        store.tracking_refresh_ids = Mock(return_value=["7704892301352373310"])
        store.confirmed_premiere_dates = Mock(return_value={"11": "2026-10-01T00:00:00+00:00"})
        store.cache_premiere_dates = Mock()
        store.cache_filter_facts = Mock()
        store.ranks_due = Mock(return_value=False)
        store.save_app = Mock(return_value=2)
        store.save_app_updates = Mock(return_value=1)
        store.save_hg = Mock(return_value=3)
        store.save_ranks = Mock()
        store.new_seasons = Mock(return_value=[])
        store.notify_season_updates = Mock(return_value=0)

    def tearDown(self):
        self.panel.close()
        if self.panel._scan_thread:
            self.panel._scan_thread.join(timeout=2)
        if self.panel._view_thread:
            self.panel._view_thread.join(timeout=3)
        if self.panel._library_thread:
            self.panel._library_thread.join(timeout=3)
        self.panel.destroy()
        self.root.destroy()
        for patcher in reversed(self.patches):
            patcher.stop()
        self.temp.cleanup()

    def wait_idle(self):
        deadline = time.monotonic() + 3
        while self.panel.busy and time.monotonic() < deadline:
            self.root.update()
            time.sleep(.01)
        self.assertFalse(self.panel.busy)
        wait_daily_view(self.root, self.panel)

    def assert_today_request(self, reader, *, rank_stats=False):
        values = reader.call_args.kwargs
        self.assertEqual((values["day_from"], values["day_to"]), (date.today(), date.today()))
        self.assertNotIn("visible_after", values)
        self.assertNotIn("visible_before", values)
        self.assertIsNone(values["timeout"])
        if rank_stats:
            self.assertNotIn("max_feed_pages", values)
            self.assertEqual(values["refresh_ids"], [])
            self.assertEqual(values["cached_items"], {})
            self.assertEqual(values["cached_filter_facts"], {})
            self.panel.store.stats_refresh_ids.assert_not_called()
            self.panel.store.scan_filter_cache.assert_not_called()
            self.panel.store.filter_facts.assert_not_called()
        else:
            self.assertIsNone(values["max_feed_pages"])
            self.assertEqual(values["refresh_ids"], self.panel.store.stats_refresh_ids.return_value)
            self.panel.store.stats_refresh_ids.assert_called_once_with(
                date.today(), date.today(), content_types=tuple(self.panel._types()), **self.selected_scan_filters())
            self.assertEqual(values["cached_items"], self.panel.store.scan_filter_cache.return_value)
            self.assertEqual(values["cached_filter_facts"], self.panel.store.filter_facts.return_value)
            self.panel.store.filter_facts.assert_called_once_with()
            self.panel.store.scan_filter_cache.assert_called_once_with(
                date.today(), date.today(), content_types=tuple(self.panel._types()))
        self.assertEqual(values["include_feeds"], not rank_stats)
        self.panel.store.tracking_refresh_ids.assert_not_called()
        self.assertEqual(values["refresh_rank_stats"], rank_stats)
        self.assertEqual(values["content_types"], tuple(self.panel._types()))
        for key, value in self.selected_scan_filters().items():
            self.assertEqual(values[key], value)

    def selected_scan_filters(self):
        return {"query": self.panel.query_var.get().strip(),
                "genre": self.panel._saved_genre or self.panel._genre_key(),
                "excluded_genres": tuple(self.panel.excluded_genres),
                "over_80_episodes": self.panel.over_80_episodes_var.get(),
                "over_100_collects": self.panel.over_100_collects_var.get()}

    @patch("hongguo_daily_ui.hg.connected", return_value=False)
    @patch("hongguo_daily_ui.app_source.read_app", return_value=RESULT)
    def test_direct_button_works_without_hg_and_updates_same_store(self, reader, connected):
        self.assertEqual(self.panel.scan_source, SOURCE_APP)
        self.panel.scan_from_app()
        self.wait_idle()
        connected.assert_not_called()
        self.assertEqual(reader.call_args.args[0], {"known"})
        self.assert_today_request(reader)
        self.panel.store.local_refresh_ids.assert_not_called()
        self.assertEqual(reader.call_args.kwargs["cached_dates"], self.panel.store.confirmed_premiere_dates.return_value)
        self.assertEqual(reader.call_args.kwargs["rank_limit"], 50)
        self.assertEqual(reader.call_args.kwargs["today"], date.today())
        self.assertEqual(reader.call_args.kwargs["ranks"], [])
        # Ordinary scans re-read the selected boards only when they are due.
        self.panel.store.ranks_due.assert_called_once_with(self.panel.boards)
        self.panel.store.save_app.assert_called_once_with([])
        self.panel.store.save_app_updates.assert_called_once_with([])
        self.panel.store.cache_filter_facts.assert_called_once_with({})
        self.panel.store.save_hg.assert_not_called()
        self.panel.store.save_ranks.assert_called_once_with({})
        self.assertEqual(self.panel.store.get_meta("ui")["scan_source"], SOURCE_APP)
        self.assertIn("giữ bảng cũ", self.panel.progress_var.get())
        self.assertIn("2 phim mới", self.panel.progress_var.get())
        self.assertNotIn("phim ngang mới", self.panel.progress_var.get())
        self.assertIn(SCAN_SCOPE, self.panel.progress_var.get())
        self.assertIn(SCAN_SCOPE, self.panel.scan_source_var.get())
        self.assertEqual(str(self.panel.app_scan_button["state"]), "normal")

    @patch("hongguo_daily_ui.hg.connected", return_value=True)
    @patch("hongguo_daily_ui.hg.read_hg", return_value=RESULT)
    @patch("hongguo_daily_ui.app_source.read_app")
    def test_original_hg_button_remains_available(self, app_reader, hg_reader, connected):
        self.panel.scan_now(source=SOURCE_HG)
        self.wait_idle()
        hg_reader.assert_called_once()
        app_reader.assert_not_called()
        self.panel.store.save_hg.assert_called_once_with([])
        self.panel.store.save_app.assert_not_called()
        self.assertIn("ứng dụng Hongguo", self.panel.scan_source_var.get())

    @patch("hongguo_daily_ui.hg.connected", return_value=False)
    @patch("hongguo_daily_ui.hg.read_hg")
    @patch("hongguo_daily_ui.app_source.read_app", return_value=RESULT)
    def test_auto_uses_direct_today_scan_without_unrequested_rankings(self, reader, hg_reader, connected):
        self.panel.scan_source = SOURCE_HG
        self.panel.connected = False
        self.panel.auto_var.set(True)
        self.panel.day_var.set("01/10/2026")
        self.panel.range_var.set("7 ngày")
        self.panel._auto_tick()
        self.wait_idle()
        reader.assert_called_once()
        self.assert_today_request(reader)
        self.assertEqual(self.panel.day_var.get(), "01/10/2026")
        self.assertEqual(self.panel.range_var.get(), "7 ngày")
        self.panel.store.local_refresh_ids.assert_not_called()
        self.assertEqual(reader.call_args.kwargs["rank_limit"], 50)
        self.assertEqual(reader.call_args.kwargs["ranks"], [])
        self.panel.store.save_app.assert_called_once()
        self.panel.store.save_app_updates.assert_called_once()
        self.panel.store.save_ranks.assert_called_once()
        hg_reader.assert_not_called()
        connected.assert_not_called()

    @patch("hongguo_daily_ui.app_source.read_app", return_value=RESULT)
    def test_manual_and_automatic_scans_honor_animation_only_selection(self, reader):
        self.panel.type_vars["comic-drama"].set(True)
        self.panel.type_vars["ai-drama"].set(False)
        for automatic in (False, True):
            with self.subTest(automatic=automatic):
                self.panel.scan_from_app(automatic=automatic)
                self.wait_idle()
                self.assertEqual(reader.call_args.kwargs["content_types"], ("comic-drama",))
                self.assertIsNone(reader.call_args.kwargs["timeout"])
                self.assertIsNone(reader.call_args.kwargs["max_feed_pages"])
                self.assertEqual(self.panel.store.stats_refresh_ids.call_args.kwargs["content_types"], ("comic-drama",))
                self.assertEqual((reader.call_args.kwargs["day_from"], reader.call_args.kwargs["day_to"]),
                                 (date.today(), date.today()))

    @patch("hongguo_daily_ui.app_source.read_app")
    def test_no_type_selected_does_not_start_a_broader_scan(self, reader):
        for variable in self.panel.type_vars.values():
            variable.set(False)
        self.panel.scan_from_app()
        reader.assert_not_called()
        self.panel.store.stats_refresh_ids.assert_not_called()
        self.panel.store.scan_filter_cache.assert_not_called()
        self.assertFalse(self.panel.busy)
        self.assertIn("Chọn Hoạt hình hoặc Phim AI", self.panel.progress_var.get())

    def test_auto_captures_all_filters_before_worker_and_ignores_old_displayed_date(self):
        self.panel.day_var.set("02/10/2026")
        self.panel.range_var.set("7 ngày")
        self.panel.type_vars["ai-drama"].set(False)
        self.panel.query_var.set("  tiên hiệp  ")
        self.panel._saved_genre = "玄幻"
        self.panel.excluded_genres = ("爱情",)
        self.panel.over_80_episodes_var.set(True)
        self.panel.over_100_collects_var.set(True)
        entered, release = threading.Event(), threading.Event()
        def read(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(3))
            return RESULT
        with patch("hongguo_daily_ui.app_source.read_app", side_effect=read) as reader:
            try:
                self.panel.scan_from_app(automatic=True)
                self.assertTrue(entered.wait(2))
                self.panel.query_var.set("changed while running")
                self.panel.excluded_genres = ()
                self.panel.over_80_episodes_var.set(False)
                self.panel.over_100_collects_var.set(False)
            finally:
                release.set()
            self.wait_idle()
        expected = {"query": "tiên hiệp", "genre": "玄幻", "excluded_genres": ("爱情",),
                    "over_80_episodes": True, "over_100_collects": True}
        for key, value in expected.items():
            self.assertEqual(reader.call_args.kwargs[key], value)
        self.assertEqual(reader.call_args.kwargs["ranks"], [])
        self.assertEqual(reader.call_args.kwargs["content_types"], ("comic-drama",))
        self.panel.store.stats_refresh_ids.assert_called_once_with(
            date.today(), date.today(), content_types=("comic-drama",), **expected)
        self.assertEqual(self.panel.day_var.get(), "02/10/2026")

    @patch("hongguo_daily_ui.app_source.read_app")
    def test_manual_scan_uses_selected_historical_range_and_caches_premiere_dates(self, reader):
        premiere_dates = {"123": "2026-10-03T10:00:00+07:00"}
        coverage_note = "Phim trong ngày lấy từ các trang mới nhất đã đọc; chưa kiểm tra các trang cũ hơn."
        reader.return_value = dict(RESULT, premiere_dates=premiere_dates,
                                   rank_scope={self.panel.boards[0]: 50}, coverage_note=coverage_note)
        self.panel.day_var.set("01/10/2026")
        self.panel.range_var.set("7 ngày")
        self.panel.scan_from_app()
        self.wait_idle()
        self.assertEqual(reader.call_args.kwargs["today"], date.today())
        self.assertEqual(reader.call_args.kwargs["day_from"], date(2026, 9, 25))
        self.assertEqual(reader.call_args.kwargs["day_to"], date(2026, 10, 1))
        self.panel.store.stats_refresh_ids.assert_called_once_with(
            date(2026, 9, 25), date(2026, 10, 1), content_types=tuple(self.panel._types()),
            **self.selected_scan_filters())
        self.panel.store.scan_filter_cache.assert_called_once_with(
            date(2026, 9, 25), date(2026, 10, 1), content_types=tuple(self.panel._types()))
        self.assertEqual(reader.call_args.kwargs["cached_items"], self.panel.store.scan_filter_cache.return_value)
        self.assertTrue(reader.call_args.kwargs["include_feeds"])
        self.assertIsNone(reader.call_args.kwargs["timeout"])
        self.assertIsNone(reader.call_args.kwargs["max_feed_pages"])
        self.assertFalse(reader.call_args.kwargs["refresh_rank_stats"])
        self.assertNotIn("visible_after", reader.call_args.kwargs)
        self.assertEqual(self.panel.day_var.get(), "01/10/2026")
        self.assertEqual(self.panel.range_var.get(), "7 ngày")
        self.panel.store.cache_premiere_dates.assert_called_once_with(premiere_dates)
        status = self.panel.store.get_meta("app_status")
        self.assertEqual(status["release_day"], "2026-10-01")
        self.assertEqual(status["release_day_from"], "2026-09-25")
        self.assertEqual(status["release_day_to"], "2026-10-01")
        self.assertEqual(status["rank_scope"], {self.panel.boards[0]: 50})
        self.assertEqual(status["coverage_note"], coverage_note)
        self.assertIn(coverage_note, self.panel.progress_var.get())
        self.assertIn(coverage_note, self.panel.status_var.get())

    @patch("hongguo_daily_ui.app_source.read_app")
    def test_manual_single_day_refresh_uses_all_selected_filters_and_reports_stats(self, reader):
        update = {"series_id": "7704892301352373310", "collects": 150}
        reader.return_value = dict(RESULT, updates=[update], stats_refreshed=1, stats_failed=0)
        self.panel.day_var.set("02/10/2026")
        self.panel.range_var.set("1 ngày")
        self.panel.over_100_collects_var.set(True)
        self.panel.over_80_episodes_var.set(True)
        self.panel.query_var.set("  search limits stats  ")
        self.panel.excluded_genres = ("都市",)
        self.panel._saved_genre = "玄幻"
        self.panel.scan_from_app()
        self.wait_idle()
        self.panel.store.stats_refresh_ids.assert_called_once_with(
            date(2026, 10, 2), date(2026, 10, 2), content_types=tuple(self.panel._types()),
            query="search limits stats", genre="玄幻", excluded_genres=("都市",),
            over_80_episodes=True, over_100_collects=True)
        self.assertFalse(reader.call_args.kwargs["refresh_rank_stats"])
        self.assertEqual(reader.call_args.kwargs["refresh_ids"], self.panel.store.stats_refresh_ids.return_value)
        for key, value in {"query": "search limits stats", "genre": "玄幻", "excluded_genres": ("都市",),
                           "over_80_episodes": True, "over_100_collects": True}.items():
            self.assertEqual(reader.call_args.kwargs[key], value)
        self.assertEqual(reader.call_args.kwargs["ranks"], [])
        self.panel.store.save_app_updates.assert_called_once_with([update])
        self.assertIn("Đã làm mới chỉ số 1 phim", self.panel.progress_var.get())
        self.assertEqual(self.panel.store.get_meta("app_status")["stats_refreshed"], 1)

    @patch("hongguo_daily_ui.app_source.read_app", return_value=RESULT)
    def test_manual_ranking_scan_does_not_use_hidden_old_date_controls(self, reader):
        self.panel.mode_var.set(MODE_RANK)
        self.panel.day_var.set("02/10/2026")
        self.panel.range_var.set("14 ngày")
        self.panel.scan_from_app()
        self.wait_idle()
        self.assert_today_request(reader, rank_stats=True)
        self.assertEqual(reader.call_args.kwargs["ranks"], [self.panel._rank_key()])

    @patch("hongguo_daily_ui.app_source.read_app", return_value=RESULT)
    def test_explicit_ranking_button_enables_rank_statistics(self, reader):
        self.panel.rank_button.invoke()
        self.wait_idle()
        self.assert_today_request(reader, rank_stats=True)
        self.assertEqual(reader.call_args.kwargs["ranks"], self.panel.boards)

    @patch("hongguo_daily_ui.hg.connected", return_value=False)
    @patch("hongguo_daily_ui.hg.read_hg")
    @patch("hongguo_daily_ui.app_source.read_app", return_value=RESULT)
    def test_old_hg_button_honors_selected_history_using_date_aware_source(self, reader, hg_reader, connected):
        self.panel.day_var.set("02/10/2026")
        self.panel.range_var.set("3 ngày")
        self.panel.scan_now(source=SOURCE_HG)
        self.wait_idle()
        self.assertEqual(reader.call_args.kwargs["day_from"], date(2026, 9, 30))
        self.assertEqual(reader.call_args.kwargs["day_to"], date(2026, 10, 2))
        self.assertEqual(self.panel.scan_source, SOURCE_APP)
        self.assertIn("30/09/2026", self.panel.progress_var.get())
        self.assertIn("02/10/2026", self.panel.progress_var.get())
        hg_reader.assert_not_called()
        connected.assert_not_called()

    def test_unsupported_board_still_explains_cached_top50_view(self):
        self.panel.mode_var.set(MODE_RANK)
        self.panel.scan_source = SOURCE_APP
        self.panel.store.rank_rows = Mock(return_value=[])
        self.panel.store.rank_time = Mock(return_value=None)
        with patch.object(self.panel, "_rank_key", return_value="ranklist_hot_play_sc"):
            self.panel.refresh()
            wait_daily_view(self.root, self.panel)
        self.assertIn("Top 50", self.panel.status_var.get())
        self.assertIn("chưa hỗ trợ bảng này", self.panel.status_var.get())
        self.assertIn("dữ liệu đã lưu", self.panel.status_var.get())

    @patch("hongguo_daily_ui.app_source.read_app")
    def test_partial_feed_and_unknown_date_warning_survives_restart(self, reader):
        errors = ["Đã đọc giới hạn trang; chưa đọc hết phim trong ngày.",
                  "Chưa xác nhận được ngày lên của 3 phim; không tính là phim hôm nay."]
        facts = {"7705369438823926846": {"title": "Filtered source title", "tags": ["爱情"]}}
        reader.return_value = dict(RESULT, partial=True, errors=errors, coverage_note="",
                                  stats_deferred=41, catalog_requests=7, detail_requests=12,
                                  deadline_exceeded=True, provider_stop_reason="",
                                  filter_facts=facts,
                                  feed_scope={"comic-drama": {"stop": "partial", "history_complete": False}})
        self.panel.scan_from_app()
        self.wait_idle()
        saved = self.panel.store.get_meta("app_status")
        self.panel.store.cache_filter_facts.assert_called_once_with(facts)
        self.assertTrue(saved["partial"])
        self.assertEqual(saved["errors"], errors)
        self.assertEqual((saved["stats_deferred"], saved["catalog_requests"], saved["detail_requests"]), (41, 7, 12))
        self.assertTrue(saved["deadline_exceeded"])
        self.assertEqual(saved["provider_stop_reason"], "")
        self.assertEqual(saved["feed_scope"], reader.return_value["feed_scope"])
        self.assertIn("Lượt quét chưa đầy đủ", self.panel.progress_var.get())
        self.assertNotIn("✅", self.panel.progress_var.get())
        self.assertIn("Lượt quét chưa đầy đủ", self.panel.status_var.get())
        other = HongguoDailyPanel(self.root, self.panel.store.data_dir)
        wait_daily_view(self.root, other)
        try:
            self.assertIn("Lượt quét chưa đầy đủ", other.status_var.get())
            self.assertIn(errors[0], other.status_var.get())
            self.assertIn("+1 thông báo", other.status_var.get())
            self.assertEqual(other.store.get_meta("app_status"), saved)
        finally:
            other.close()
            other.destroy()

    def test_hg_reconnect_never_triggers_an_automatic_hg_scan(self):
        self.panel.scan_source = SOURCE_HG
        self.panel.auto_var.set(True)
        with patch.object(self.panel, "scan_now") as scan:
            self.panel._show_hg(True)
            self.panel._show_hg(False)
            self.panel._show_hg(True)
            scan.assert_not_called()

    def test_disabled_auto_does_not_scan(self):
        self.panel.auto_var.set(False)
        wait_daily_view(self.root, self.panel)
        with patch.object(self.panel, "scan_now") as scan:
            self.panel._auto_tick()
            scan.assert_not_called()

    @patch("hongguo_daily_ui.hg.read_hg")
    @patch("hongguo_daily_ui.app_source.read_app")
    def test_auto_does_not_overlap_an_active_scan(self, reader, hg_reader):
        self.panel.auto_var.set(True)
        self.panel.busy = True
        self.panel._auto_tick()
        reader.assert_not_called()
        hg_reader.assert_not_called()
        self.panel.busy = False

    @patch("hongguo_daily_ui.app_source.read_app", return_value=RESULT)
    def test_update_notice_counts_more_episodes_separately_from_new_seasons(self, reader):
        self.panel.store.new_seasons.return_value = [{"title": "同季", "update_kind": "more_episodes",
                                                       "tracking_channels": ["Thùy"]}]
        self.panel.scan_from_app()
        self.wait_idle()
        self.assertIn("0 mùa mới, 1 bộ thêm tập", self.panel.progress_var.get())
        self.assertIn("Phim theo dõi", self.panel.progress_var.get())
        self.assertIn("Kênh: Thùy", self.panel.progress_var.get())
        self.assertEqual(self.panel.store.new_seasons.call_args.kwargs["content_types"], tuple(self.panel._types()))

    def test_partial_scan_notifies_saved_season_off_tk_with_same_filters_and_batch_throttle(self):
        self.real_app_saves()
        row = self.discovered_row()
        event = {"kind": "new_season", "series_id": row["series_id"], "title": row["title"]}
        self.panel.query_var.set("Phim mới")
        self.panel.type_vars["ai-drama"].set(False)
        self.panel.excluded_genres = ("仙侠",)
        self.panel.over_80_episodes_var.set(True)
        self.panel.over_100_collects_var.set(True)
        main_thread = threading.get_ident()
        entered, release = threading.Event(), threading.Event()
        notified = []
        def notify(notifier, **scope):
            self.assertNotEqual(threading.get_ident(), main_thread)
            if not notified:
                notifier([event])
                notified.append(event)
            return 1
        self.panel.store.notify_season_updates.side_effect = notify
        def reader(*args, **kwargs):
            kwargs["on_items"]([row])
            kwargs["on_items"]([row])
            entered.set()
            self.assertTrue(release.wait(3))
            raise OSError("fixture source stopped after saving")
        with patch("hongguo_daily_ui.app_source.read_app", side_effect=reader), \
                patch("hongguo_daily_ui.hongguo_windows.show_notification") as toast, \
                patch.object(self.panel, "_fetch_cover"), self.assertLogs(level="WARNING"):
            try:
                self.panel.scan_from_app()
                self.assertTrue(entered.wait(2))
                self.assertEqual(self.panel.store.notify_season_updates.call_count, 1)
                self.assertTrue(self.panel.busy)
                toast.assert_called_once_with(self.panel.store.data_dir.parent.parent, [event])
            finally:
                release.set()
            self.wait_idle()
        self.assertEqual(self.panel.store.notify_season_updates.call_count, 2)
        scope = self.panel.store.notify_season_updates.call_args.kwargs
        self.assertEqual(scope["content_types"], ("comic-drama",))
        self.assertEqual((scope["day_from"], scope["day_to"]), (date.today(), date.today()))
        self.assertEqual({key: scope[key] for key in self.selected_scan_filters()}, self.selected_scan_filters())
        self.assertIsInstance(scope["since"], datetime)
        self.assertIn(row["series_id"], self.panel.records)
        self.assertTrue(self.panel.store.get_meta("app_status")["partial"])

    @patch("hongguo_daily_ui.app_source.read_app", return_value=dict(RESULT, errors=[]))
    def test_notification_failure_warns_without_failing_saved_scan(self, reader):
        self.panel.store.notify_season_updates.side_effect = OSError("toast disabled")
        with self.assertLogs(level="ERROR"):
            self.panel.scan_from_app()
            self.wait_idle()
        self.assertIn("✅ Quét xong", self.panel.progress_var.get())
        self.assertIn("Chưa gửi được thông báo Windows", self.panel.progress_var.get())
        self.assertFalse(self.panel.store.get_meta("app_status")["partial"])

    def discovered_row(self):
        return {"series_id": "7704892301352373310", "title": "Phim mới vừa tìm thấy",
                "content_type": "comic-drama", "episode_count": 120, "tags": [],
                "visible_at": datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0).isoformat(),
                "width": 16, "height": 9, "collects": 150}

    def real_app_saves(self):
        store = self.panel.store
        store.save_app = Mock(wraps=lambda items: DailyStore.save_app(store, items))
        store.record_metric_observations = Mock(return_value=0)

    def test_new_rows_appear_while_statistics_are_blocked_and_count_only_once(self):
        self.real_app_saves()
        row = self.discovered_row()
        row["metric_observed_at"] = (datetime.now(timezone.utc)-timedelta(minutes=30)).isoformat()
        entered, release = threading.Event(), threading.Event()
        main_thread = threading.get_ident()
        original_refresh = self.panel.refresh
        def refresh():
            self.assertEqual(threading.get_ident(), main_thread)
            return original_refresh()
        def reader(*args, **kwargs):
            self.assertNotEqual(threading.get_ident(), main_thread)
            kwargs["on_items"]([row])
            kwargs["on_items"]([row])  # A ranking can repeat a feed title.
            entered.set()
            self.assertTrue(release.wait(5))
            return dict(RESULT, items=[row], updates=[row], errors=[])
        with patch("hongguo_daily_ui.app_source.read_app", side_effect=reader), \
                patch.object(self.panel, "refresh", side_effect=refresh), \
                patch.object(self.panel, "_fetch_cover"):
            try:
                self.panel.scan_from_app()
                self.assertTrue(entered.wait(2))
                deadline = time.monotonic() + 3
                while row["series_id"] not in self.panel.records and time.monotonic() < deadline:
                    self.root.update()
                    time.sleep(.01)
                self.assertTrue(self.panel.busy)
                self.assertTrue(self.panel._scan_thread.is_alive())
                self.assertIn(row["series_id"], self.panel.tree.get_children())
                self.panel.store.record_metric_observations.assert_not_called()
            finally:
                release.set()
            self.wait_idle()
        self.assertEqual(self.panel.store.get_meta("app_status")["added"], 1)
        self.assertEqual(self.panel.store.save_app.call_count, 3)
        self.panel.store.record_metric_observations.assert_called_once()
        call = self.panel.store.record_metric_observations.call_args
        self.assertEqual(len(call.args[0]), 1)
        self.assertEqual(call.kwargs["observation_times"], {row["series_id"]: row["metric_observed_at"]})
        self.assertGreater(call.kwargs["observed_at"], datetime.fromisoformat(row["metric_observed_at"]))
        self.assertIn("1 phim mới", self.panel.progress_var.get())
        self.assertIn("✅ Quét xong", self.panel.progress_var.get())

    def test_cancel_after_discovery_keeps_saved_rows_and_reports_partial(self):
        self.real_app_saves()
        row, entered = self.discovered_row(), threading.Event()
        def reader(*args, **kwargs):
            kwargs["on_items"]([row])
            entered.set()
            kwargs["cancel"].wait(3)
            return dict(RESULT, items=[row])
        with patch("hongguo_daily_ui.app_source.read_app", side_effect=reader), \
                patch.object(self.panel, "_fetch_cover"):
            self.panel.scan_from_app()
            self.assertTrue(entered.wait(2))
            self.panel.cancel_scan()
            self.wait_idle()
        self.assertIn(row["series_id"], self.panel.records)
        self.panel.store.save_app.assert_called_once_with([row])
        self.panel.store.record_metric_observations.assert_not_called()
        self.assertIn("Đã giữ 1 phim mới", self.panel.progress_var.get())
        self.assertTrue(self.panel.store.get_meta("app_status")["partial"])

    def test_error_after_discovery_keeps_saved_rows_and_reports_partial(self):
        self.real_app_saves()
        row = self.discovered_row()
        def reader(*args, **kwargs):
            kwargs["on_items"]([row])
            raise OSError("Nguồn tạm thời không phản hồi")
        with patch("hongguo_daily_ui.app_source.read_app", side_effect=reader), \
                patch.object(self.panel, "_fetch_cover"), self.assertLogs(level="WARNING"):
            self.panel.scan_from_app()
            self.wait_idle()
        self.assertIn(row["series_id"], self.panel.records)
        self.panel.store.record_metric_observations.assert_not_called()
        self.assertIn("Đã giữ 1 phim mới", self.panel.progress_var.get())
        self.assertTrue(self.panel.store.get_meta("app_status")["partial"])

    @patch("hongguo_daily_ui.app_source.read_app")
    def test_cancelled_scan_does_not_save_late_results(self, reader):
        started = threading.Event()
        def read(*args, **kwargs):
            started.set()
            kwargs["cancel"].wait(2)
            return RESULT
        reader.side_effect = read
        self.panel.scan_from_app()
        self.assertTrue(started.wait(1))
        self.panel.cancel_scan()
        self.wait_idle()
        self.panel.store.save_app.assert_not_called()
        self.panel.store.cache_filter_facts.assert_not_called()
        self.panel.store.save_ranks.assert_not_called()
        self.assertEqual(self.panel.progress_var.get(), "Đã dừng quét.")

    @patch("hongguo_daily_ui.app_source.read_app")
    def test_close_cancels_after_jobs_and_provider_without_touching_dead_tk(self, reader):
        def read(*args, **kwargs):
            kwargs["cancel"].wait(2)
            return RESULT
        reader.side_effect = read
        self.root.report_callback_exception = Mock()
        self.panel.scan_from_app()
        self.panel.close()
        self.panel._scan_thread.join(timeout=2)
        self.assertFalse(self.panel._scan_thread.is_alive())
        self.assertTrue(self.panel._scan_cancel.is_set())
        self.assertIsNone(self.panel._poll_job)
        self.assertIsNone(self.panel._hg_job)
        self.root.update()
        self.root.report_callback_exception.assert_not_called()
        self.panel.store.save_app.assert_not_called()

    def test_legacy_updates_mode_is_migrated_and_source_choice_restored(self):
        for old_mode in (LEGACY_MODE_SEASONS, LEGACY_LOCAL_MODE_SEASONS):
            with self.subTest(mode=old_mode):
                self.panel.store.set_meta("ui", {"mode": old_mode, "scan_source": SOURCE_APP, "auto": False})
                other = HongguoDailyPanel(self.root, self.panel.store.data_dir)
                wait_daily_view(self.root, other)
                try:
                    self.assertEqual(other.mode_var.get(), MODE_SEASONS)
                    self.assertEqual(other.scan_source, SOURCE_APP)
                finally:
                    other.close()
                    other.destroy()

    def test_restored_legacy_hg_preference_cannot_change_auto_source(self):
        self.panel.store.set_meta("ui", {"scan_source": SOURCE_HG, "auto": True})
        other = HongguoDailyPanel(self.root, self.panel.store.data_dir)
        wait_daily_view(self.root, other)
        try:
            self.assertTrue(other.auto_var.get())
            with patch.object(other, "scan_now") as scan:
                other._auto_tick()
                scan.assert_called_once_with(force_ranks=True, source=SOURCE_APP, automatic=True)
            self.assertIn("ứng dụng Hongguo", other.scan_source_var.get())
        finally:
            other.close()
            other.destroy()

    def test_same_selected_row_refreshes_added_episode_detail_after_scan(self):
        row = {"series_id": "test-id", "title": "测试", "episode_count": 695, "visible_local": None,
               "plays": 0, "local_folder": "D:/Download/测试", "new_season": False, "on_local": True,
               "update_kind": "more_episodes", "local_episode_count": 680, "local_count_origin": "files",
               "additional_episodes": 15, "cover_url": "", "intro": ""}
        self.panel.records["test-id"] = row
        self.panel.tree.insert("", "end", iid="test-id")
        self.panel.tree.selection_set("test-id")
        self.panel._cover_cache[""] = None
        self.panel.show_selected()
        self.assertIn("Thêm tập: máy có 680 / nguồn có 695", self.panel.intro.get("1.0", "end"))
        row.update(episode_count=700, additional_episodes=20)
        self.panel.show_selected()
        self.assertIn("nguồn có 700", self.panel.intro.get("1.0", "end"))
        self.assertNotIn("Mùa mới", self.panel.intro.get("1.0", "end"))

    def test_update_actions_and_cover_details_fit_1280_by_800(self):
        self.root.geometry("1280x800+10000+10000")
        self.panel.pack(fill="both", expand=True)
        self.panel.mode_var.set(MODE_SEASONS)
        self.panel._mode_changed(save=False)
        wait_daily_view(self.root, self.panel)
        self.root.deiconify()
        self.root.update()
        self.panel._cover_id = "geometry"
        self.panel._apply_cover("geometry", Image.new("RGB", (217, 310)))
        self.root.update()
        for widget in self.panel.seen_box.winfo_children():
            self.assertTrue(widget.winfo_ismapped())
            self.assertGreaterEqual(widget.winfo_width(), widget.winfo_reqwidth())
            self.assertLessEqual(widget.winfo_x() + widget.winfo_width(), self.panel.seen_box.winfo_width())
        self.assertGreaterEqual(self.panel.intro.winfo_height(), 100)

    def test_following_controls_remain_visible_below_table_in_short_window(self):
        # The main window header leaves less height than a standalone panel.
        self.root.geometry("1280x650+10000+10000")
        self.panel.pack(fill="both", expand=True)
        self.panel.mode_var.set(MODE_SEASONS)
        self.panel._mode_changed(save=False)
        wait_daily_view(self.root, self.panel)
        self.root.deiconify()
        self.root.update()
        for widget in (self.panel.following_button, self.panel.watch_serial_button,
                       self.panel.exclude_button, *self.panel.seen_box.winfo_children()):
            self.assertTrue(widget.winfo_ismapped())
            self.assertGreaterEqual(widget.winfo_width(), widget.winfo_reqwidth())
            self.assertLessEqual(widget.winfo_rooty() + widget.winfo_height(), self.root.winfo_rooty() + 650)

    def test_bulk_download_passes_every_selected_movie_without_mutating_rows(self):
        rows = [{"series_id": "one", "title": "第一部"}, {"series_id": "two", "title": "第二部"}]
        self.panel.on_download = Mock()
        with patch.object(self.panel, "_selected", return_value=rows):
            self.panel.download_selected_movie()
        self.assertEqual([call.args[0]["series_id"] for call in self.panel.on_download.call_args_list], ["one", "two"])
        self.assertIsNot(self.panel.on_download.call_args_list[0].args[0], rows[0])

    def test_missing_action_passes_exact_same_season_path_and_no_guessed_range(self):
        row = {"series_id": "one", "on_local": True, "local_folder_path": str(Path(self.temp.name) / "movie"),
               "episode_count": 20, "local_episode_count": 18}
        self.panel.on_download = Mock()
        with patch.object(self.panel, "_selected", return_value=[row]):
            self.panel.download_missing_movies()
        sent = self.panel.on_download.call_args.args[0]
        self.assertTrue(sent["download_missing"])
        self.assertEqual(sent["local_folder_path"], row["local_folder_path"])
        self.assertNotIn("numbers", sent)
        self.assertNotIn("download_missing", row)
        self.panel.on_download.reset_mock()
        with patch.object(self.panel, "_selected", return_value=[dict(row, on_local=False)]):
            self.panel.download_missing_movies()
        self.panel.on_download.assert_not_called()

    def test_genre_choice_stores_raw_key_and_reaches_daily_and_rank_queries(self):
        self.panel.store.genre_options = Mock(return_value=["仙侠", "都市"])
        self.panel._refresh_genres()
        self.panel.genre_var.set("仙侠 (Tiên hiệp)")
        self.panel.store.list_titles = Mock(return_value=[])
        self.panel.store.recommendation_rows = Mock(return_value=[])
        self.panel.store.rank_rows = Mock(return_value=[])
        self.panel._save_and_refresh()
        self.assertEqual(self.panel.store.get_meta("ui")["genre"], "仙侠")
        self.assertEqual(self.panel.store.recommendation_rows.call_args.kwargs["genre"], "仙侠")
        self.panel.mode_var.set(MODE_RANK)
        self.panel._mode_changed(save=False)
        wait_daily_view(self.root, self.panel)
        self.assertEqual(self.panel.store.rank_rows.call_args.kwargs["genre"], "仙侠")

    def open_genre_exclusions(self):
        self.root.geometry("1280x800+10000+10000")
        self.root.deiconify()
        self.panel.choose_excluded_genres()
        dialog = self.panel._genre_dialog
        dialog.geometry("640x540+10000+10000")
        self.root.update()
        return dialog

    def toggle_genre(self, dialog, key):
        label = genre_labels([key])
        next(button for _item, button, _variable in dialog._rows if str(button["text"]) == label).invoke()

    def test_multiple_genre_checkboxes_apply_raw_keys_and_survive_restart(self):
        self.panel.store.genre_options = Mock(return_value=["仙侠", "都市", "玄幻"])
        self.panel._refresh_genres()
        self.panel.genre_var.set(genre_labels(["玄幻"]))
        self.panel.range_var.set("7 ngày")
        self.panel._save_ui()
        original = self.panel.store.get_meta("ui")
        dialog = self.open_genre_exclusions()
        self.toggle_genre(dialog, "仙侠")
        self.toggle_genre(dialog, "都市")
        self.assertEqual(self.panel.excluded_genres, ())  # Nothing hides until Apply.
        dialog.apply_button.invoke()
        self.assertEqual(set(self.panel.excluded_genres), {"仙侠", "都市"})
        saved = self.panel.store.get_meta("ui")
        self.assertEqual(set(saved["excluded_genres"]), {"仙侠", "都市"})
        self.assertEqual({key: value for key, value in saved.items() if key != "excluded_genres"},
                         {key: value for key, value in original.items() if key != "excluded_genres"})
        other = HongguoDailyPanel(self.root, self.panel.store.data_dir)
        wait_daily_view(self.root, other)
        try:
            self.assertEqual(set(other.excluded_genres), {"仙侠", "都市"})
            self.assertEqual(other._genre_key(), "玄幻")  # Inclusion was not converted to exclusion.
            self.assertIn("(2)", other.excluded_genres_var.get())
            other.store.genre_options = Mock(return_value=["新增分类"])
            other.choose_excluded_genres()
            self.assertTrue({"仙侠", "都市"}.issubset(other._genre_dialog.keys))  # Missing current options remain selected.
            self.assertIn("新增分类", other._genre_dialog.keys)
        finally:
            other.close()
            other.destroy()

    def test_search_retains_hidden_checked_genres_cancel_and_clear_apply_are_explicit(self):
        self.panel.store.genre_options = Mock(return_value=["仙侠", "都市", "玄幻"])
        self.panel._apply_excluded_genres(["都市", "旧分类"])
        before = self.panel.store.get_meta("ui")
        dialog = self.open_genre_exclusions()
        dialog.query_var.set("tien hiep")
        self.assertEqual(dialog.visible_keys, ("仙侠",))
        self.toggle_genre(dialog, "仙侠")
        self.assertEqual(dialog.draft, {"都市", "旧分类", "仙侠"})
        dialog.query_var.set("玄幻")
        self.toggle_genre(dialog, "玄幻")
        self.assertEqual(len(dialog.draft), 4)
        dialog.cancel_button.invoke()
        self.assertEqual(set(self.panel.excluded_genres), {"都市", "旧分类"})
        self.assertEqual(self.panel.store.get_meta("ui"), before)
        dialog = self.open_genre_exclusions()
        dialog.query_var.set("仙侠")
        dialog.clear_button.invoke()
        self.assertEqual(dialog.draft, set())  # Clears hidden checked rows too.
        self.assertEqual(set(self.panel.excluded_genres), {"都市", "旧分类"})
        dialog.apply_button.invoke()
        self.assertEqual(self.panel.excluded_genres, ())
        self.assertEqual(self.panel.store.get_meta("ui")["excluded_genres"], [])

    def test_genre_exclusions_reach_every_view_day_counts_and_scan_notes(self):
        self.panel.store.genre_options = Mock(return_value=["仙侠", "都市", "玄幻"])
        self.panel.store.list_titles = Mock(return_value=[])
        self.panel.store.recommendation_rows = Mock(return_value=[])
        self.panel.store.rank_rows = Mock(return_value=[])
        self.panel.store.local_series = Mock(return_value={})
        self.panel.store.day_counts = Mock(return_value=[])
        self.panel._refresh_genres()
        self.panel.genre_var.set(genre_labels(["玄幻"]))
        self.panel.query_var.set("movie")
        self.panel.excluded_genres = ("仙侠", "都市")
        for mode, excluded in ((MODE_DAY, False), (MODE_SEASONS, False), (MODE_RANK, False), (MODE_DAY, True)):
            with self.subTest(mode=mode, excluded=excluded):
                self.panel.mode_var.set(mode)
                self.panel.excluded_var.set(excluded)
                self.panel.refresh()
                wait_daily_view(self.root, self.panel)
                method = (self.panel.store.rank_rows if mode == MODE_RANK else
                          self.panel.store.recommendation_rows if mode == MODE_DAY and not excluded else
                          self.panel.store.list_titles)
                call = method.call_args
                self.assertEqual(call.kwargs["excluded_genres"], ("仙侠", "都市"))
                self.assertEqual(call.kwargs["genre"], "玄幻")
        self.assertEqual(self.panel.store.day_counts.call_args.kwargs["excluded_genres"], ("仙侠", "都市"))
        with patch("hongguo_daily_ui.app_source.read_app", return_value=RESULT) as reader:
            self.panel.scan_from_app()
            self.wait_idle()
            self.assertEqual(self.panel.store.new_seasons.call_args.kwargs["excluded_genres"], ("仙侠", "都市"))
            self.assertEqual(reader.call_args.kwargs["excluded_genres"], ("仙侠", "都市"))

    def test_many_genres_mount_bounded_checkboxes_and_close_discards_draft(self):
        self.panel.store.genre_options = Mock(return_value=[f"分类{i:04d}" for i in range(2000)])
        dialog = self.open_genre_exclusions()
        self.assertEqual(len(dialog.keys), 2000)
        self.assertLess(len(dialog._rows), 25)
        dialog._scroll("moveto", 1)
        self.root.update()
        self.toggle_genre(dialog, "分类1999")
        self.assertIn("分类1999", dialog.draft)
        dialog.query_var.set("分类0001")
        self.toggle_genre(dialog, "分类0001")
        self.assertEqual(dialog.draft, {"分类1999", "分类0001"})
        self.assertLess(len(dialog._rows), 25)
        self.panel.close()
        self.assertFalse(dialog.winfo_exists())
        self.assertEqual(self.panel.excluded_genres, ())

    def test_genre_and_bulk_controls_fit_rank_view_1280_by_800(self):
        self.root.geometry("1280x800+10000+10000")
        self.panel.pack(fill="both", expand=True)
        self.panel.mode_var.set(MODE_RANK)
        self.panel._mode_changed(save=False)
        wait_daily_view(self.root, self.panel)
        self.root.deiconify()
        self.root.update()
        for box in (self.panel.filter_bar, self.panel.rank_box):
            for widget in box.winfo_children():
                self.assertGreaterEqual(widget.winfo_width(), widget.winfo_reqwidth())
                self.assertLessEqual(widget.winfo_rootx() + widget.winfo_width(), self.root.winfo_rootx() + 1280)
        self.assertTrue(self.panel.missing_button.winfo_ismapped())
        self.assertTrue(self.panel.following_button.winfo_ismapped())
        self.assertLessEqual(self.panel.following_button.winfo_rooty() + self.panel.following_button.winfo_height(),
                             self.root.winfo_rooty() + 800)

    @patch("hongguo_daily_ui.download_library.get_movie_channels", side_effect=lambda data, rows: {str(r["series_id"]): "" for r in rows})
    @patch("hongguo_daily_ui.download_library.get_download_marks")
    @patch("hongguo_daily_ui.download_library.library_revision", return_value=(1,))
    def test_remark_uses_one_snapshot_and_updates_in_place_without_inventing_local_completion(self, revision, marks, channels):
        full = {"serial": "800.1", "state": "complete", "completed_count": 5, "total_count": 5, "run_count": 1}
        partial = {"serial": "800.2", "state": "partial", "completed_count": 2, "total_count": 5, "run_count": 1}
        marks.return_value = {"1": full, "2": partial, "4": dict(full, serial="801.1"),
                              "5": dict(full, serial="447.7", state="local")}
        rows = [{"series_id": str(i), "title": f"测试{i}", "content_type": "comic-drama", "tags": [],
                 "episode_count": 7 if i == 4 else 5, "score": None, "collects": None,
                 "visible_local": None, "on_local": i == 3, "local_episode_count": 5,
                 "local_count_origin": "metadata"} for i in range(1, 61)]
        self.panel.store.recommendation_rows = Mock(return_value=rows)
        self.root.geometry("1280x800+10000+10000")
        self.panel.pack(fill="both", expand=True)
        self.root.deiconify()
        self.panel.refresh()
        wait_daily_view(self.root, self.panel)
        self.root.update()
        tree = self.panel.tree
        self.assertEqual(tree.heading("remark", "text"), "Remark")
        self.assertEqual(tree["columns"][2], "serial")
        self.assertEqual(tree["columns"][4], "remark")
        self.assertEqual(tree.set("1", "serial"), "800.1")
        self.assertEqual(tree.set("2", "serial"), "800.2")
        self.assertEqual(tree.set("3", "serial"), "—")
        self.assertIn("Đã tải · STT 800.1", tree.set("1", "remark"))
        self.assertIn("2/5", tree.set("2", "remark"))
        self.assertNotIn("Đã tải ·", tree.set("2", "remark"))
        self.assertEqual(tree.set("3", "remark"), "")
        self.assertIn("5/7", tree.set("4", "remark"))
        self.assertIn("Có trên máy · STT 447.7", tree.set("5", "remark"))
        self.assertNotIn("Đã tải", tree.set("5", "remark"))
        marks.assert_called_once()
        tree.selection_set("2", "20")
        tree.focus("20")
        tree.yview_moveto(.5)
        before = tree.yview()
        marks.return_value = {**marks.return_value, "2": dict(full, serial="800.2")}
        revision.return_value = (2,)
        with patch.object(tree, "delete", wraps=tree.delete) as delete:
            self.panel._refresh_download_remarks()
            wait_daily_view(self.root, self.panel)
            delete.assert_not_called()
        self.assertIn("Đã tải · STT 800.2", tree.set("2", "remark"))
        self.assertEqual(tree.selection(), ("2", "20"))
        self.assertEqual(tree.focus(), "20")
        self.assertEqual(tree.yview(), before)
        self.panel._refresh_download_remarks()
        wait_daily_view(self.root, self.panel)
        self.assertEqual(marks.call_count, 2)
        marks.side_effect = OSError("history unavailable")
        revision.return_value = (3,)
        with patch("hongguo_daily_ui.logging.exception"):
            self.panel._refresh_download_remarks()
            wait_daily_view(self.root, self.panel)
        self.assertIn("Đã tải · STT 800.2", tree.set("2", "remark"))
        self.assertIn("Chưa đọc được lịch sử tải", self.panel.status_var.get())
        marks.side_effect = None
        self.panel._refresh_download_remarks()
        wait_daily_view(self.root, self.panel)
        self.assertNotIn("Chưa đọc được lịch sử tải", self.panel.status_var.get())

    def test_newly_seen_catalogue_id_gets_local_remark_from_unique_imported_title(self):
        library = DownloadLibrary(self.panel.store.data_dir)
        library.import_legacy([{"folder": str(Path(self.temp.name) / "447.1 未来仙途第一季"),
                                "title": "未来仙途第一季", "number": 447, "season": 1,
                                "serial": "447.1", "episode_count": 100}])
        row = {"series_id": "7999999999999999999", "title": "未来仙途第一季", "content_type": "comic-drama",
               "tags": [], "episode_count": 120, "score": None, "collects": None, "visible_local": None}
        self.panel.store.recommendation_rows = Mock(return_value=[row])
        self.panel.store.rank_rows = Mock(return_value=[row])
        for mode in (MODE_DAY, MODE_RANK):
            self.panel.mode_var.set(mode)
            self.panel.refresh()
            wait_daily_view(self.root, self.panel)
            self.assertEqual(self.panel.tree.set(row["series_id"], "remark"), "Có trên máy · STT 447.1")
            self.assertEqual(self.panel.tree.set(row["series_id"], "serial"), "447.1")
        with patch("hongguo_daily_ui.download_library.get_download_marks", side_effect=OSError("unavailable")):
            self.panel.refresh()
            wait_daily_view(self.root, self.panel)
        self.assertEqual(self.panel.tree.set(row["series_id"], "serial"), "447.1")
        self.assertEqual(self.panel.tree.set(row["series_id"], "remark"), "Có trên máy · STT 447.1")

    @staticmethod
    def channel_row(sid="7999999999999999901", title="云端仙途第一季"):
        return {"series_id": sid, "title": title, "content_type": "comic-drama", "tags": [],
                "episode_count": 20, "score": None, "collects": None, "visible_local": None,
                "seen": False}

    def test_tracking_only_new_season_shows_channel_without_claiming_local_files(self):
        row = dict(self.channel_row(title="云端仙途第二季"), tracked_season=1,
                   tracking_channels=["Thùy", "Cáo"], tracking_new_season=True,
                   on_local=False, local_season=None, local_folder=None, local_folder_path=None)
        self.panel.store.list_titles = Mock(return_value=[row])
        self.panel.store.local_series = Mock(side_effect=AssertionError("No extra folder scan for header"))
        self.panel.mode_var.set(MODE_SEASONS)
        self.panel.refresh()
        wait_daily_view(self.root, self.panel)
        self.panel.tree.selection_set(row["series_id"])
        with patch.object(self.panel, "_fetch_cover"):
            self.panel.show_selected()
        self.assertIn("new_season", self.panel.tree.item(row["series_id"], "tags"))
        self.assertIn("Mùa mới · đã theo dõi đến mùa 1 · Kênh: Thùy, Cáo",
                      self.panel.tree.set(row["series_id"], "note"))
        details = self.panel.intro.get("1.0", "end")
        self.assertIn("đã theo dõi đến mùa 1", details)
        self.assertIn("Kênh: Thùy, Cáo", details)
        self.assertNotIn("Trên máy:", details)
        self.assertNotIn("Folder:", details)
        self.assertEqual(str(self.panel.missing_button["state"]), "disabled")
        self.assertIn("phim theo dõi", self.panel.status_var.get())

    def test_family_following_toggle_persists_without_files_and_keeps_channel(self):
        row = self.channel_row(title="云端仙途第二季")
        download_library.set_movie_channel(self.panel.store.data_dir, "Phúc",
            series_id="7999999999999999900", title="云端仙途第一季")

        def catalogue(*_args, **_kwargs):
            current = dict(row, additional_episodes=0, on_local=False, local_season=None)
            self.panel.store._mark_tracking(current, self.panel.store.season_tracking())
            return [current]

        self.panel.store.recommendation_rows = Mock(side_effect=catalogue)
        self.panel.refresh()
        wait_daily_view(self.root, self.panel)
        self.panel.tree.selection_set(row["series_id"])
        self.panel.show_selected()
        self.assertEqual(str(self.panel.following_button["state"]), "normal")
        self.assertEqual(self.panel.following_button["text"], "Bỏ theo dõi bộ này")
        self.panel.following_button.invoke()
        wait_daily_view(self.root, self.panel)
        self.assertFalse(self.panel.records[row["series_id"]]["season_following"])
        self.assertEqual(self.panel.following_button["text"], "Theo dõi lại bộ này")
        self.assertIn("Đã bỏ theo dõi bộ", self.panel.tree.set(row["series_id"], "note"))
        self.assertIn("đã tắt cho cả bộ", self.panel.intro.get("1.0", "end"))
        self.assertEqual(self.panel.tree.set(row["series_id"], "channel"), "Phúc")
        self.assertFalse((Path(self.temp.name) / "movies").exists())
        tracking = download_library.get_season_tracking(self.panel.store.data_dir)
        self.assertFalse(download_library.season_following_for_movie(
            tracking, "7999999999999999902", "云端仙途第三季"))
        with patch("hongguo_daily_ui.simpledialog.askstring", return_value=""):
            self.panel.following_button.invoke()
        wait_daily_view(self.root, self.panel)
        self.assertTrue(self.panel.records[row["series_id"]]["season_following"])
        self.assertEqual(self.panel.following_button["text"], "Bỏ theo dõi bộ này")
        self.assertEqual(self.panel.tree.set(row["series_id"], "channel"), "Phúc")

    def test_following_write_failure_and_multiselection_do_not_change_state(self):
        row = dict(self.channel_row(), tracked_family="云端仙途", season_following=True)
        self.panel.store.recommendation_rows = Mock(return_value=[row])
        self.panel.refresh()
        wait_daily_view(self.root, self.panel)
        self.panel.tree.selection_set(row["series_id"])
        self.panel.show_selected()
        with patch.object(download_library, "set_movie_season_following", side_effect=OSError("DB busy")) as save:
            self.panel.following_button.invoke()
            self.assertIn("Chưa đổi được theo dõi", self.panel.progress_var.get())
            self.assertTrue(self.panel.records[row["series_id"]]["season_following"])
            self.assertEqual(self.panel.following_button["text"], "Bỏ theo dõi bộ này")
            save.reset_mock()
            with patch.object(self.panel, "_selected", return_value=[row, dict(row)]):
                self.panel.show_selected()
                self.assertEqual(str(self.panel.following_button["state"]), "disabled")
                self.panel.toggle_season_following()
            save.assert_not_called()

    def test_manual_follow_without_download_controls_supports_stt_edit_cancel_and_future_season(self):
        data = Path(self.temp.name) / "clean-sell"
        panel = HongguoDailyPanel(self.root, data, downloads_enabled=False)
        wait_daily_view(self.root, panel)
        row = dict(self.channel_row(title="独立追剧第二季"), season=2)

        def catalogue(*_args, **_kwargs):
            current = dict(row, additional_episodes=0, on_local=False, local_season=None)
            panel.store._mark_tracking(current, panel.store.season_tracking())
            return [current]

        def click_with_serial(button, serial):
            with patch("hongguo_daily_ui.simpledialog.askstring", return_value=serial) as dialog:
                button.invoke()
            wait_daily_view(self.root, panel)
            return dialog

        try:
            panel.store.recommendation_rows = Mock(side_effect=catalogue)
            panel.refresh()
            wait_daily_view(self.root, panel)
            panel.tree.selection_set(row["series_id"])
            panel.show_selected()
            self.assertIsNone(panel.download_button)
            self.assertEqual(panel.following_button["text"], "Theo dõi bộ này")
            self.assertEqual(str(panel.following_button["state"]), "normal")
            click_with_serial(panel.following_button, None)
            self.assertEqual(panel.following_button["text"], "Theo dõi bộ này")
            click_with_serial(panel.following_button, "908.2")
            self.assertEqual(panel.tree.set(row["series_id"], "serial"), "908.2")
            self.assertEqual(panel.following_button["text"], "Bỏ theo dõi bộ này")
            self.assertEqual(str(panel.watch_serial_button["state"]), "normal")
            dialog = click_with_serial(panel.watch_serial_button, "909.2-2")
            self.assertEqual(dialog.call_args.kwargs["initialvalue"], "908.2")
            self.assertEqual(panel.tree.set(row["series_id"], "serial"), "909.2-2")
            panel.following_button.invoke()
            wait_daily_view(self.root, panel)
            click_with_serial(panel.watch_serial_button, "910.2")
            self.assertFalse(panel.records[row["series_id"]]["season_following"])
            self.assertEqual(panel.following_button["text"], "Theo dõi lại bộ này")
            click_with_serial(panel.following_button, None)
            self.assertFalse(panel.records[row["series_id"]]["season_following"])
            click_with_serial(panel.following_button, "bad-number")
            self.assertIn("Chưa đổi được theo dõi", panel.progress_var.get())
            self.assertFalse(panel.records[row["series_id"]]["season_following"])
            click_with_serial(panel.following_button, "910.2")
            self.assertTrue(panel.records[row["series_id"]]["season_following"])
            row.update(series_id="7999999999999999902", title="独立追剧第三季", season=3)
            panel.refresh()
            wait_daily_view(self.root, panel)
            self.assertEqual(panel.tree.set(row["series_id"], "serial"), "Bộ 910")
            self.assertEqual(panel.tree.set(row["series_id"], "remark"), "")
            from contextlib import closing
            import sqlite3
            with closing(sqlite3.connect(data / "download-library.sqlite3")) as db:
                for table in ("families", "series", "runs", "verified_episodes"):
                    self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0, table)
            self.assertFalse((data / "download-queue.json").exists())
        finally:
            panel.close()
            panel.destroy()

    def test_channel_save_and_library_revision_recompute_tracking_view_membership(self):
        row = dict(self.channel_row(title="云端仙途第二季"), tracked_season=1,
                   tracking_channels=["Cáo"], tracking_new_season=True, on_local=False)
        self.panel.mode_var.set(MODE_SEASONS)
        self.panel.store.list_titles = Mock(return_value=[])
        with patch("hongguo_daily_ui.download_library.library_revision", return_value=(1,)) as revision:
            self.panel.refresh()
            wait_daily_view(self.root, self.panel)
            self.assertEqual(self.panel.tree.get_children(), ())
            self.panel.store.list_titles.return_value = [row]
            self.panel._channel_saved()
            wait_daily_view(self.root, self.panel)
            self.assertIn(row["series_id"], self.panel.tree.get_children())
            self.panel.store.list_titles.return_value = []
            revision.return_value = (2,)
            self.panel._refresh_download_remarks()
            wait_daily_view(self.root, self.panel)
            self.assertEqual(self.panel.tree.get_children(), ())

    def test_channel_column_covers_all_views_and_edit_before_download(self):
        row = self.channel_row()
        self.panel.store.list_titles = Mock(return_value=[row])
        self.panel.store.recommendation_rows = Mock(return_value=[row])
        self.panel.store.rank_rows = Mock(return_value=[row])
        with patch("hongguo_daily_ui.download_library.get_movie_channels", return_value={row["series_id"]: "Cáo"}) as read:
            for mode, excluded in ((MODE_DAY, False), (MODE_RANK, False), (MODE_SEASONS, False), (MODE_DAY, True)):
                self.panel.mode_var.set(mode)
                self.panel.excluded_var.set(excluded)
                self.panel.refresh()
                wait_daily_view(self.root, self.panel)
                self.assertEqual(self.panel.tree.set(row["series_id"], "channel"), "Cáo")
            self.assertEqual(read.call_args.args[1][0]["series_id"], row["series_id"])
        self.assertEqual(self.panel.tree.heading("channel", "text"), "Kênh")
        self.panel.tree.selection_set(row["series_id"])
        self.panel._cover_cache[""] = None
        self.panel.show_selected()
        self.assertEqual(str(self.panel.channel_button["state"]), "normal")
        with patch("hongguo_daily_ui.edit_movie_channel") as modal:
            self.panel.choose_movie_channel()
            self.assertEqual(modal.call_args.kwargs["series_id"], row["series_id"])
            self.assertNotIn("folder", modal.call_args.kwargs)
            self.assertEqual(modal.call_args.args[1], self.panel.store.data_dir)
            with patch.object(self.panel, "refresh") as update:
                modal.call_args.kwargs["on_saved"]("Phúc")
                update.assert_called_once()

    def test_channel_double_click_edits_clicked_row_without_opening_movie(self):
        row = self.channel_row()
        self.panel.records[row["series_id"]] = row
        self.panel.tree.insert("", "end", iid=row["series_id"], values=self.panel._values(row))
        tree = self.panel.tree
        channel_column = "#" + str(list(tree["displaycolumns"]).index("channel") + 1)
        with patch.object(tree, "identify_row", return_value=row["series_id"]), \
                patch.object(tree, "identify_column", return_value=channel_column) as column, \
                patch.object(tree, "identify_region", return_value="cell"), \
                patch.object(self.panel, "choose_movie_channel") as choose, \
                patch.object(self.panel, "open_movie") as open_movie:
            self.assertEqual(self.panel._double_click_movie(SimpleNamespace(x=10, y=10)), "break")
            choose.assert_called_once()
            open_movie.assert_not_called()
            self.assertEqual(tree.selection(), (row["series_id"],))
            column.return_value = "#3"
            self.panel._double_click_movie(SimpleNamespace(x=10, y=10))
            open_movie.assert_called_once()
        with patch.object(self.panel, "_selected", return_value=[row, dict(row)]), \
                patch("hongguo_daily_ui.edit_movie_channel") as modal:
            self.panel.choose_movie_channel()
            modal.assert_not_called()
            self.assertIn("Chọn một phim", self.panel.progress_var.get())
        with patch.object(self.panel, "_selected", return_value=[dict(row, series_id="bad-id")]), \
                patch("hongguo_daily_ui.edit_movie_channel") as modal:
            self.panel.choose_movie_channel()
            modal.assert_not_called()
            self.assertIn("mã hợp lệ", self.panel.progress_var.get())

    def test_channel_revision_updates_cells_keeps_selection_and_recovers_read_error(self):
        rows = [self.channel_row(str(7999999999999999000 + i), f"云端仙途{i}") for i in range(60)]
        self.panel.store.recommendation_rows = Mock(return_value=rows)
        self.root.geometry("1280x800+10000+10000")
        self.panel.pack(fill="both", expand=True)
        self.root.deiconify()
        with patch("hongguo_daily_ui.download_library.library_revision", return_value=(1,)) as revision, \
                patch("hongguo_daily_ui.download_library.get_movie_channels", return_value={r["series_id"]: "Truong" for r in rows}) as channel:
            self.panel.refresh()
            wait_daily_view(self.root, self.panel)
            self.root.update()
            tree = self.panel.tree
            sid = rows[20]["series_id"]
            tree.selection_set(sid)
            tree.focus(sid)
            tree.yview_moveto(.5)
            before = tree.yview()
            revision.return_value = (2,)
            channel.return_value = {r["series_id"]: "Kênh riêng" for r in rows}
            with patch.object(tree, "delete", wraps=tree.delete) as delete:
                self.panel._refresh_download_remarks()
                wait_daily_view(self.root, self.panel)
                delete.assert_not_called()
            self.assertEqual(tree.set(sid, "channel"), "Kênh riêng")
            self.assertEqual(tree.selection(), (sid,))
            self.assertEqual(tree.focus(), sid)
            self.assertEqual(tree.yview(), before)
            count = channel.call_count
            self.panel._refresh_download_remarks()
            wait_daily_view(self.root, self.panel)
            self.assertEqual(channel.call_count, count)
            revision.return_value = (3,)
            channel.side_effect = OSError("channel unavailable")
            with patch("hongguo_daily_ui.logging.exception"):
                self.panel._refresh_download_remarks()
                wait_daily_view(self.root, self.panel)
            self.assertEqual(tree.set(sid, "channel"), "Kênh riêng")
            self.assertIn("Chưa đọc được kênh", self.panel.progress_var.get())
            channel.side_effect = None
            channel.return_value = {r["series_id"]: "" for r in rows}
            self.panel._refresh_download_remarks()
            wait_daily_view(self.root, self.panel)
            self.assertEqual(tree.set(sid, "channel"), "")
            self.assertNotIn("Chưa đọc được kênh", self.panel.progress_var.get())
            self.assertGreaterEqual(tree.column("title", "width"), 180)
            self.assertTrue(self.panel.horizontal_scroll.winfo_ismapped())

    def test_channel_persists_before_first_download_and_panel_restart(self):
        row = self.channel_row()
        download_library.set_movie_channel(self.panel.store.data_dir, "Thùy", series_id=row["series_id"], title=row["title"])
        other = HongguoDailyPanel(self.root, self.panel.store.data_dir)
        wait_daily_view(self.root, other)
        try:
            other.store.recommendation_rows = Mock(return_value=[row])
            other.refresh()
            wait_daily_view(self.root, other)
            self.assertEqual(other.tree.set(row["series_id"], "channel"), "Thùy")
            self.assertEqual(other.tree.set(row["series_id"], "remark"), "")
            self.assertFalse((Path(self.temp.name) / "movies").exists())
        finally:
            other.close()
            other.destroy()

    def test_new_season_channel_uses_source_identity_not_older_local_folder(self):
        older = self.channel_row()
        folder = str(Path(self.temp.name) / "447.1 云端仙途第一季")
        library = DownloadLibrary(self.panel.store.data_dir)
        library.import_legacy([{"folder": folder, "title": older["title"], "number": 447,
                                "season": 1, "serial": "447.1", "series_id": older["series_id"]}])
        download_library.set_movie_channel(self.panel.store.data_dir, "Thùy", series_id=older["series_id"],
                                           title=older["title"], folder=folder)
        newer = self.channel_row("7999999999999999902", "云端仙途第二季")
        newer["local_folder_path"] = folder
        self.panel.store.recommendation_rows = Mock(return_value=[newer])
        self.panel.refresh()
        wait_daily_view(self.root, self.panel)
        self.assertEqual(self.panel.tree.set(newer["series_id"], "channel"), "Thùy")
        self.assertEqual(self.panel.tree.set(newer["series_id"], "serial"), "Bộ 447")
        self.assertNotIn("447.2", self.panel.tree.set(newer["series_id"], "serial"))
        self.panel.tree.selection_set(newer["series_id"])
        def save_from_modal(_parent, data_dir, **identity):
            callback = identity.pop("on_saved")
            self.assertNotIn("folder", identity)
            saved = download_library.set_movie_channel(data_dir, "Cáo", **identity)
            callback(saved)
        with patch("hongguo_daily_ui.edit_movie_channel", side_effect=save_from_modal):
            self.panel.choose_movie_channel()
            wait_daily_view(self.root, self.panel)
        self.assertEqual(self.panel.tree.set(newer["series_id"], "channel"), "Cáo")
        self.assertEqual(download_library.get_movie_channel(self.panel.store.data_dir, folder=folder), "Cáo")

    def test_serial_sort_uses_numeric_parts_and_keeps_missing_last(self):
        rows = [dict(self.channel_row("7999999999999999901"), movie_serial="100.1"),
                dict(self.channel_row("7999999999999999902"), movie_serial="20.10"),
                dict(self.channel_row("7999999999999999903"), movie_serial="20.2-2"),
                dict(self.channel_row("7999999999999999904"), movie_serial="Bộ 20"),
                dict(self.channel_row("7999999999999999905"), movie_serial="")]
        self.panel._sync_rows(rows)
        self.panel.sort_by("serial")
        displayed = lambda: [self.panel.tree.set(key, "serial") for key in self.panel.tree.get_children()]
        self.assertEqual(displayed(), ["Bộ 20", "20.2-2", "20.10", "100.1", "—"])
        self.panel.sort_by("serial")
        self.assertEqual(displayed(), ["100.1", "20.10", "20.2-2", "Bộ 20", "—"])


class UpdateLabelTests(unittest.TestCase):
    def test_direct_source_unknown_orientation_is_not_claimed_as_landscape(self):
        self.assertIn("Chưa rõ khung hình", local_note({"source": SOURCE_APP, "width": None, "height": None}))
        self.assertNotIn("Chưa rõ khung hình", local_note({"source": SOURCE_APP, "width": 1920, "height": 1080}))

    def test_more_episodes_wording_distinguishes_files_and_legacy_metadata(self):
        row = {"update_kind": "more_episodes", "local_episode_count": 100, "episode_count": 120,
               "additional_episodes": 20, "local_count_origin": "files"}
        self.assertIn("Thêm tập: máy có 100 / nguồn có 120", local_note(row))
        self.assertNotIn("Mùa mới", local_note(row))
        row["local_count_origin"] = "metadata"
        self.assertIn("máy ghi nhận 100", local_note(row))

    def test_new_season_keeps_explicit_season_label(self):
        self.assertIn("Mùa mới · máy đang có mùa 3", local_note({"update_kind": "new_season", "local_season": 3}))

    def test_tracking_only_season_label_has_no_fake_local_folder_or_season(self):
        text = local_note({"tracking_new_season": True, "tracked_season": 2,
                           "tracking_channels": ["Cáo", "Cáo", "Thùy"], "on_local": False})
        self.assertIn("Mùa mới · đã theo dõi đến mùa 2 · Kênh: Cáo, Thùy", text)
        self.assertNotIn("máy", text)


if __name__ == "__main__":
    unittest.main()
