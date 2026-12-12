import gc
"""Recommendation view and fresh-scan observation contracts, without live sources."""
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
import tempfile
import threading
import time
import tkinter as tk
import unittest
from unittest.mock import Mock, patch

from hongguo_daily import DailyStore
from hongguo_daily_ui import (COLUMNS, DAY_DISPLAY, MODE_DAY, MODE_RANK, MODE_RECOMMENDATIONS, MODE_SEASONS, SOURCE_APP, SOURCE_HG,
                              HongguoDailyPanel, format_movie_age, format_measurement_time,
                              format_recommendation_number, format_score_delta, merge_metric_observations)

def wait_daily_view(root, panel, timeout=8):
    deadline = time.monotonic() + timeout
    while (panel._view_loading or panel._library_thread is not None) and time.monotonic() < deadline:
        root.update()
        time.sleep(.005)
    assert not panel._view_loading, "daily view did not finish"
    assert panel._library_thread is None, "library refresh did not finish"



SID = "7704892301352373310"
OTHER = "7705369438823926846"


def recommendation(sid=SID, order=1, label="Ưu tiên"):
    return {"series_id": sid, "title": "测试推荐" + sid[-2:], "content_type": "comic-drama", "tags": ["玄幻"],
            "episode_count": 120, "score": 8.5, "collects": 150, "plays": 900,
            "visible_at": "2026-11-10T01:00:00+00:00", "visible_local": datetime(2026, 11, 10, tzinfo=timezone.utc),
            "on_local": False, "update_kind": "", "seen": False, "cover_url": "", "intro": "剧情简介",
            "recommendation": label, "growth_text": "+70 / 30 phút", "recommendation_order": order,
            "growth_per_hour": 140 / order, "average_collects_per_hour": 140 / order,
            "average_collects_per_minute": 140 / (60 * order), "age_minutes": 150 / (140 / (60 * order)), "score_collects": 150,
            "score_rate": 140 / (60 * order), "score_metric": "average-collects-per-minute", "score_provisional": False,
            "recommendation_score": 140 / (60 * order), "score_baseline": None,
            "score_peer_count": 0, "score_reason": "Tổng lượt lưu chia tuổi phim tính bằng phút.", "score_approximate": False,
            "recommendation_reason": "Lượt lưu đang tăng", "recommendation_detail": "3 lần đo, trải qua 1 giờ.",
            "sample_count": 3, "latest_observed_at": "2026-11-13T03:00:00+00:00"}


class RecommendationUITests(unittest.TestCase):
    def setUp(self):
        gc.collect()  # Dispose prior Tk test cycles on the owning thread.
        self.temp = tempfile.TemporaryDirectory()
        self.data = Path(self.temp.name) / "data"
        self.root = tk.Tk()
        self.root.withdraw()
        self.patches = [
            patch.object(HongguoDailyPanel, "_check_hg"),
            patch.object(HongguoDailyPanel, "_schedule_auto"),
            patch.object(HongguoDailyPanel, "_fetch_cover"),
            patch("hongguo_daily_ui.hg.find_hg_exe", return_value=None),
            patch("hongguo_daily_ui.hg.connected", return_value=True),
            patch.object(DailyStore, "tracking_refresh_ids", return_value=[], create=True),
            patch.object(DailyStore, "recommendation_rows", return_value=[], create=True),
            patch.object(DailyStore, "record_metric_observations", return_value=0, create=True),
        ]
        started = [item.start() for item in self.patches]
        self.recommendations, self.observations = started[-2:]
        self.download = Mock()
        self.panel = HongguoDailyPanel(self.root, self.data, library_root=lambda: Path(self.temp.name) / "movies",
                                       on_download=self.download)
        self.panel.auto_var.set(False)
        wait_daily_view(self.root, self.panel)

    def tearDown(self):
        self.panel.close()
        if self.panel._scan_thread:
            self.panel._scan_thread.join(timeout=3)
        if self.panel._view_thread:
            self.panel._view_thread.join(timeout=3)
        if self.panel._library_thread:
            self.panel._library_thread.join(timeout=3)
        self.panel.destroy()
        self.root.destroy()
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def wait_scan(self):
        deadline = time.monotonic() + 3
        while self.panel.busy and time.monotonic() < deadline:
            self.root.update()
            time.sleep(.01)
        self.assertFalse(self.panel.busy)
        wait_daily_view(self.root, self.panel)
        if self.panel._scan_thread:
            self.panel._scan_thread.join(timeout=1)

    def show_recommendations(self):
        self.panel.mode_var.set(MODE_RECOMMENDATIONS)
        self.panel._mode_changed()
        wait_daily_view(self.root, self.panel)

    def test_all_scores_use_all_filters_and_retain_selection_and_detail(self):
        self.recommendations.return_value = [recommendation(OTHER, 2, "Chờ thêm mẫu"), recommendation()]
        self.panel.day_var.set("10/11/2026")
        self.panel.range_var.set("3 ngày")
        self.panel.query_var.set("测试")
        self.panel.excluded_genres = ("爱情",)
        self.panel.over_80_episodes_var.set(True)
        self.panel.over_100_collects_var.set(True)
        self.show_recommendations()
        call = self.recommendations.call_args
        self.assertEqual(call.args[:2], (date(2026, 11, 8), date(2026, 11, 10)))
        self.assertEqual(call.args[3], "测试")
        self.assertEqual(call.kwargs["list_keys"], self.panel.boards)
        self.assertIsNone(call.kwargs["limit"])
        self.assertEqual(call.kwargs["excluded_genres"], ("爱情",))
        self.assertTrue(call.kwargs["over_80_episodes"] and call.kwargs["over_100_collects"])
        self.assertEqual(self.panel.tree.get_children(), (SID, OTHER))
        self.assertEqual(self.panel.tree.set(SID, "recommendation"), "2,33")
        self.assertEqual(self.panel.tree.set(SID, "growth"), "2,33")
        self.assertIn("không bảo đảm lượt xem", self.panel.status_var.get())
        self.assertIn("tham chiếu Top 50", self.panel.status_var.get())
        self.assertIn("điểm từ lần đo đầu", self.panel.status_var.get())
        self.assertNotIn("4 phim cùng nhóm", self.panel.status_var.get())
        self.assertIn("tổng lượt lưu / tuổi phim tính bằng phút", self.panel.status_var.get())
        self.panel.tree.selection_set(SID)
        self.panel.refresh()
        wait_daily_view(self.root, self.panel)
        self.assertEqual(self.panel.tree.selection(), (SID,))
        self.assertIn("3 lần đo", self.panel.intro.get("1.0", "end"))
        self.panel.sort_by("growth")
        wait_daily_view(self.root, self.panel)
        self.assertEqual(self.panel.tree.get_children(), (SID, OTHER))

    def test_recommendation_columns_are_mode_only_and_channel_click_respects_display_order(self):
        self.recommendations.return_value = [recommendation()]
        self.show_recommendations()
        tree = self.panel.tree
        self.assertIn("recommendation", tree["displaycolumns"])
        column = "#" + str(list(tree["displaycolumns"]).index("channel") + 1)
        with patch.object(tree, "identify_row", return_value=SID), \
                patch.object(tree, "identify_column", return_value=column), \
                patch.object(tree, "identify_region", return_value="cell"), \
                patch.object(self.panel, "choose_movie_channel") as channel, patch.object(self.panel, "open_movie") as opened:
            self.panel._double_click_movie(SimpleNamespace(x=1, y=1))
        channel.assert_called_once()
        opened.assert_not_called()
        for mode in (MODE_DAY, MODE_RANK, MODE_SEASONS):
            self.panel.mode_var.set(mode)
            self.panel._mode_changed()
            wait_daily_view(self.root, self.panel)
            expected = DAY_DISPLAY if mode == MODE_DAY else tuple(c[0] for c in COLUMNS)
            self.assertEqual(tuple(tree["displaycolumns"]), expected)
        self.show_recommendations()
        self.panel.excluded_var.set(True)
        self.panel.refresh()
        wait_daily_view(self.root, self.panel)
        self.assertEqual(tuple(tree["displaycolumns"]), tuple(c[0] for c in COLUMNS))

    def test_daily_score_query_and_numeric_sort_include_zero_negative_and_missing(self):
        scores = (9, 80, 100, 0, -10, None, float("nan"), float("inf"))
        rows = [dict(recommendation(str(7700000000000000000 + i), i + 1), recommendation_score=score)
                for i, score in enumerate(scores)]
        rows[0]["visible_at"] = "2026-11-10T04:00:00+00:00"
        self.recommendations.return_value = rows
        self.recommendations.reset_mock()
        self.panel.store.list_titles = Mock(side_effect=AssertionError("Daily must use one score query"))
        self.panel.store.genre_options = Mock(return_value=["玄幻"])
        self.panel._refresh_genres()
        self.panel.genre_var.set(next(label for label, raw in self.panel._genre_choices.items() if raw == "玄幻"))
        self.panel.day_var.set("10/11/2026")
        self.panel.range_var.set("3 ngày")
        self.panel.query_var.set("测试")
        self.panel.type_vars["ai-drama"].set(False)
        self.panel.excluded_genres = ("爱情",)
        self.panel.over_80_episodes_var.set(True)
        self.panel.over_100_collects_var.set(True)
        self.panel._mode_changed()
        wait_daily_view(self.root, self.panel)
        self.recommendations.assert_called_once()
        call = self.recommendations.call_args
        self.assertEqual(call.args, (date(2026, 11, 8), date(2026, 11, 10), ["comic-drama"], "测试"))
        self.assertEqual(call.kwargs, {"genre": "玄幻", "excluded_genres": ("爱情",),
            "over_80_episodes": True, "over_100_collects": True,
            "list_keys": self.panel.boards, "limit": None})
        tree = self.panel.tree
        ids = lambda indices: tuple(str(7700000000000000000 + i) for i in indices)
        self.assertEqual(tree.get_children(), ids((2, 1, 0, 3, 4, 5, 6, 7)))
        self.assertEqual((self.panel.sort_key, self.panel.sort_reverse), ("recommendation", True))
        self.assertEqual(tree.heading("recommendation", "text"), "Điểm đề xuất")
        self.assertEqual(tree.heading("growth", "text"), "Lưu/phút")
        self.assertEqual(tree.heading("score", "text"), "Điểm Hongguo")
        self.assertEqual(tuple(tree["displaycolumns"]), DAY_DISPLAY)
        self.assertEqual(len(tree["displaycolumns"]), len(COLUMNS) + 3)
        self.assertEqual(tuple(tree["displaycolumns"])[4:7], ("recommendation", "delta", "growth"))
        for i, text in ((0, "9,00"), (2, "100,00"), (3, "0,00"), (4, "-10,00"), (5, "—"), (6, "—"), (7, "—")):
            self.assertEqual(tree.set(str(7700000000000000000 + i), "recommendation"), text)
        tree.selection_set(*ids((0, 2)))
        self.root.tk.call(tree.heading("recommendation", "command"))
        self.assertEqual(tree.get_children(), ids((4, 3, 0, 1, 2, 5, 6, 7)))
        self.assertEqual(set(tree.selection()), set(ids((0, 2))))
        self.root.tk.call(tree.heading("time", "command"))
        self.assertEqual(tree.get_children()[0], str(7700000000000000000))
        self.assertEqual((self.panel.sort_key, self.panel.sort_reverse), ("time", True))
        self.panel.refresh()
        wait_daily_view(self.root, self.panel)
        self.assertEqual((self.panel.sort_key, self.panel.sort_reverse), ("time", True))

    def test_both_views_retain_all1005_rows_without_top3_or_top20_cap(self):
        rows = [recommendation(str(7700000000000000000 + order), order) for order in range(1, 1006)]
        def query(*_args, limit=20, **_kwargs):
            return list(reversed(rows if limit is None else rows[:limit]))
        self.recommendations.side_effect = query
        with patch("hongguo_daily_ui.download_library.get_movie_channel", return_value=""):
            self.panel.refresh()
            wait_daily_view(self.root, self.panel)
            all_ids = self.panel.tree.get_children()
            self.assertEqual(len(all_ids), 1005)
            self.assertEqual(all_ids[-1], rows[-1]["series_id"])
            self.show_recommendations()
            self.assertEqual(self.panel.tree.get_children(), all_ids)
            self.assertIsNone(self.recommendations.call_args.kwargs["limit"])
            self.assertNotIn("Top 20", self.panel.status_var.get())
            self.assertFalse(hasattr(self.panel, "shortlist_buttons"))
            self.panel.mode_var.set(MODE_DAY)
            self.panel._mode_changed()
            wait_daily_view(self.root, self.panel)
            self.assertEqual(self.panel.tree.get_children(), all_ids)

    def test_daily_inserted_column_keeps_channel_click_download_and_layout(self):
        self.recommendations.return_value = [recommendation()]
        self.panel.refresh()
        wait_daily_view(self.root, self.panel)
        self.panel.pack(fill="both", expand=True)
        self.root.geometry("1280x800+10000+10000")
        self.root.deiconify()
        self.root.update()
        tree = self.panel.tree
        self.assertTrue(self.panel.horizontal_scroll.winfo_ismapped())
        self.assertLessEqual(tree.winfo_x() + tree.winfo_width(), tree.master.winfo_width())
        self.assertGreaterEqual(tree.column("title", "width"), 180)
        column = "#" + str(list(tree["displaycolumns"]).index("channel") + 1)
        with patch.object(tree, "identify_row", return_value=SID), \
                patch.object(tree, "identify_column", return_value=column), \
                patch.object(tree, "identify_region", return_value="cell"), \
                patch.object(self.panel, "choose_movie_channel") as channel, patch.object(self.panel, "open_movie") as opened:
            self.panel._double_click_movie(SimpleNamespace(x=1, y=1))
        channel.assert_called_once()
        opened.assert_not_called()
        self.panel.show_selected()
        self.assertIn("3 lần đo", self.panel.intro.get("1.0", "end"))
        self.panel.download_button.invoke()
        self.assertEqual(self.download.call_args.args[0]["series_id"], SID)
        other = HongguoDailyPanel(self.root, self.data, downloads_enabled=False, on_download=self.download)
        wait_daily_view(self.root, other)
        try:
            self.download.reset_mock()
            other.tree.selection_set(SID)
            other.download_selected_movie()
            self.download.assert_not_called()
            self.assertIsNone(other.download_button)
            self.assertEqual(other.tree.heading("recommendation", "text"), "Điểm đề xuất")
        finally:
            other.close()
            other.destroy()

    def test_first_measurement_shows_average_score_without_claiming_measured_growth(self):
        row = dict(recommendation(), average_collects_per_hour=96, average_collects_per_minute=1.6, score_rate=1.6,
                   recommendation_score=1.6, score_baseline=None, score_provisional=True,
                   sample_count=1, growth_per_hour=None, growth_text="—", score_delta=None,
                   confidence_label="Chưa đủ dữ liệu", recommendation="Chưa đủ dữ liệu")
        other = dict(recommendation(OTHER), average_collects_per_hour=60, average_collects_per_minute=1,
                     growth_per_hour=400, recommendation_score=1)
        missing_id = str(int(OTHER) + 1)
        missing = dict(recommendation(missing_id), average_collects_per_hour=None, average_collects_per_minute=None,
                       growth_per_hour=900, recommendation_score=None)
        self.recommendations.return_value = [other, missing, row]
        self.panel.refresh()
        wait_daily_view(self.root, self.panel)
        self.assertEqual(self.panel.tree.set(SID, "recommendation"), "1,60")
        self.assertEqual(self.panel.tree.set(SID, "growth"), "1,60")
        self.assertEqual(self.panel.tree.set(SID, "delta"), "—")
        self.assertEqual(self.panel.tree.set(missing_id, "growth"), "—")
        self.panel.sort_by("growth")
        wait_daily_view(self.root, self.panel)
        self.assertEqual(self.panel.tree.get_children(), (SID, OTHER, missing_id))
        self.panel.tree.selection_set(SID)
        self.panel.show_selected()
        text = self.panel.intro.get("1.0", "end")
        for expected in ("Lưu/phút trung bình: 1,60", "Điểm sơ bộ:",
                         "chưa đủ lịch sử để xác nhận xu hướng tăng",
                         "Tăng lưu/giờ giữa các lần đo: —", "Δ Điểm: —"):
            self.assertIn(expected, text)
        # A film with one valid observation keeps its score without any peers.
        self.recommendations.return_value = [row]
        row.update(score_peer_count=0)
        self.panel.refresh()
        wait_daily_view(self.root, self.panel)
        self.assertEqual(self.panel.tree.set(SID, "recommendation"), "1,60")
        self.assertEqual(self.panel.tree.set(SID, "growth"), "1,60")

    def test_score_formula_evidence_and_approximation_never_display_production_verdict(self):
        row = dict(recommendation(), recommendation_score=87.4, average_collects_per_minute=87.4, score_approximate=True,
                   score_baseline=None, score_peer_count=0, score_reason="Tổng lượt lưu chia tuổi phim tính bằng phút.",
                   production_action="Ưu tiên làm", production_reason="Có thể thử", confidence_label="Ưu tiên xem")
        missing = recommendation(OTHER, 2)
        del missing["recommendation_score"]
        self.recommendations.return_value = [row, missing]
        for mode in (MODE_DAY, MODE_RECOMMENDATIONS):
            self.panel.mode_var.set(mode)
            self.panel._mode_changed()
            wait_daily_view(self.root, self.panel)
            self.assertEqual(self.panel.tree.set(SID, "recommendation"), "≈87,40")
            self.assertEqual(self.panel.tree.set(OTHER, "recommendation"), "—")
            self.assertEqual(self.panel.tree.set(SID, "reason"), row["score_reason"])
            self.panel.tree.selection_set(SID)
            self.panel.show_selected()
            text = self.panel.intro.get("1.0", "end")
            for expected in ("Điểm đề xuất: ≈87,40", "Công thức: tổng lượt lưu ÷ tuổi phim tính bằng phút", "Lưu/phút trung bình: 87,40",
                             "Độ tin cậy xu hướng: Ưu tiên xem", "Số lần đo đủ khoảng cách: 3",
                             row["score_reason"], row["growth_text"], row["recommendation_detail"]):
                self.assertIn(expected, text)
            self.assertNotIn("Ưu tiên làm", text)
            self.assertNotIn("Có thể thử", text)
            self.assertNotIn("Mức giữa nhóm", text)
            self.assertNotIn("phim đủ dữ liệu", text)
            self.panel.sort_by("reason")
            wait_daily_view(self.root, self.panel)
            self.assertEqual(self.panel._sort_value(row)[1], row["score_reason"])
        for invalid in (None, True, float("nan"), float("inf"), "100"):
            self.assertEqual(format_recommendation_number(invalid), "—")
        self.assertEqual(format_recommendation_number(-12.34), "-12,34")
        self.assertEqual(format_recommendation_number(0), "0,00")
        self.assertEqual(format_recommendation_number(1 / 2880), "0,0003")

    def test_score_legend_replaces_shortlist_and_hides_from_other_views(self):
        self.recommendations.return_value = [recommendation()]
        for mode in (MODE_DAY, MODE_RECOMMENDATIONS):
            self.panel.mode_var.set(mode)
            self.panel._mode_changed()
            wait_daily_view(self.root, self.panel)
            self.assertEqual(self.panel.score_legend.winfo_manager(), "pack")
            self.assertIn("Điểm = tổng lượt lưu ÷ tuổi phim tính bằng phút", self.panel.score_legend["text"])
            self.assertIn("250 lưu / 25 phút = 10 điểm", self.panel.score_legend["text"])
            self.assertNotIn("mức giữa nhóm", self.panel.score_legend["text"])
            self.assertFalse(hasattr(self.panel, "shortlist_buttons"))
            self.assertIsNone(self.recommendations.call_args.kwargs["limit"])
        for mode, excluded in ((MODE_RANK, False), (MODE_SEASONS, False), (MODE_DAY, True)):
            self.panel.mode_var.set(mode)
            self.panel.excluded_var.set(excluded)
            self.panel._mode_changed()
            wait_daily_view(self.root, self.panel)
            self.assertEqual(self.panel.score_legend.winfo_manager(), "")
            self.assertNotIn("recommendation", self.panel.tree["displaycolumns"])
        self.panel.excluded_var.set(False)
        self.panel._mode_changed()
        wait_daily_view(self.root, self.panel)
        self.assertEqual(self.panel.score_legend.winfo_manager(), "pack")

    def test_delta_format_and_numeric_sort_keep_first_missing_and_zero_distinct(self):
        for value, expected in ((9, "+9,00"), (-10, "−10,00"), (0, "0,00"), (None, "—"),
                                (float("nan"), "—"), (float("inf"), "—"), (True, "—")):
            self.assertEqual(format_score_delta(value), expected)
        self.assertEqual(format_score_delta(25.4, approximate=True), "≈+25,40")
        self.assertEqual(format_score_delta(-9.2, approximate=True), "≈−9,20")
        self.assertEqual(format_score_delta(None, approximate=True), "—")
        rows = [dict(recommendation(str(7700000000000000000 + i), i + 1), score_delta=delta)
                for i, delta in enumerate((9, 80, 100, 0, -10, None, float("nan")))]
        self.recommendations.return_value = rows
        self.panel.refresh()
        wait_daily_view(self.root, self.panel)
        tree = self.panel.tree
        ids = lambda indexes: tuple(str(7700000000000000000 + i) for i in indexes)
        self.assertEqual(tree.get_children(), ids(range(7)))  # Current score remains the default.
        self.assertEqual(tree.heading("delta", "text"), "Δ Điểm")
        self.assertEqual(tree.heading("age", "text"), "Tuổi lúc đo")
        tree.selection_set(*ids((0, 5)))
        self.root.tk.call(tree.heading("delta", "command"))
        self.assertEqual((self.panel.sort_key, self.panel.sort_reverse), ("delta", True))
        self.assertEqual(tree.get_children(), ids((2, 1, 0, 3, 4, 5, 6)))
        self.assertEqual(set(tree.selection()), set(ids((0, 5))))
        self.root.tk.call(tree.heading("delta", "command"))
        self.assertEqual(tree.get_children(), ids((4, 3, 0, 1, 2, 5, 6)))
        self.assertEqual(tree.set(ids((3,))[0], "delta"), "0,00")
        self.assertEqual(tree.set(ids((5,))[0], "delta"), "—")

    def test_delta_sidebar_uses_both_saved_times_and_per_minute_rate(self):
        row = dict(recommendation(), recommendation_score=110, score_previous=100, score_delta=10,
                   score_previous_at="2026-11-13T02:00:00+00:00", score_current_at="2026-11-13T02:30:00+00:00",
                   score_delta_rate=10, score_delta_baseline=None, score_delta_approximate=True,
                   score_delta_reason="Hai mốc được tính lại với cùng thông tin phim đang lưu.")
        self.recommendations.return_value = [row]
        self.panel.refresh()
        wait_daily_view(self.root, self.panel)
        self.panel.tree.selection_set(SID)
        self.panel.show_selected()
        text = self.panel.intro.get("1.0", "end")
        for expected in ("Δ Điểm: ≈+10,00", "Lần trước: 100,00", "Lần này: 110,00",
                         format_measurement_time(row["score_previous_at"]), format_measurement_time(row["score_current_at"]),
                         "Δ Lưu/phút trung bình: +10,00", row["score_delta_reason"], "Tuổi lúc đo:"):
            self.assertIn(expected, text)
        row.update(score_delta=None, score_delta_rate=None, score_delta_baseline=None,
                   score_delta_reason="Nguồn đo thay đổi; chưa so sánh được hai lần này.")
        self.panel.refresh()
        wait_daily_view(self.root, self.panel)
        text = self.panel.intro.get("1.0", "end")
        self.assertEqual(self.panel.tree.set(SID, "delta"), "—")
        self.assertIn("Δ Điểm: —", text)
        self.assertIn("Nguồn đo thay đổi", text)
        self.assertNotIn("Δ mức giữa nhóm", text)
        for missing in (None, "bad", "2026-11-13T02:30:00"):
            self.assertEqual(format_measurement_time(missing), "—")

    def test_retained_numeric_markers_preserve_zero_missing_and_numeric_sort(self):
        for value, expected in ((100, "100,00*"), (0, "0,00*"), (-10, "-10,00*"),
                                (None, "—"), (float("nan"), "—"), (True, "—")):
            self.assertEqual(format_recommendation_number(value, retained=True), expected)
        for value, expected in ((10, "+10,00*"), (0, "0,00*"), (-10, "−10,00*"), (None, "—")):
            self.assertEqual(format_score_delta(value, retained=True), expected)
        self.assertEqual(format_recommendation_number(12.3, retained=True, approximate=True), "≈12,30*")
        self.assertEqual(format_score_delta(-12.3, retained=True, approximate=True), "≈−12,30*")

        missing_id = str(int(OTHER) + 1)
        retained = dict(recommendation(), recommendation_score=100, score_delta=10, score_retained=True, delta_retained=True)
        fresh = dict(recommendation(OTHER), recommendation_score=80, score_delta=20)
        missing = dict(recommendation(missing_id), recommendation_score=None, score_delta=None,
                       score_retained=True, delta_retained=True)
        self.recommendations.return_value = [missing, fresh, retained]
        for mode in (MODE_DAY, MODE_RECOMMENDATIONS):
            self.panel.mode_var.set(mode)
            self.panel._mode_changed()
            wait_daily_view(self.root, self.panel)
            tree = self.panel.tree
            self.assertEqual(tree.get_children(), (SID, OTHER, missing_id))
            self.assertEqual(tree.set(SID, "recommendation"), "100,00*")
            self.assertEqual(tree.set(SID, "delta"), "+10,00*")
            self.assertEqual(tree.set(OTHER, "recommendation"), "80,00")
            self.assertEqual(tree.set(missing_id, "recommendation"), "—")
            self.assertEqual(tree.set(missing_id, "delta"), "—")
            self.assertIn("1 phim dùng điểm đã lưu (*)", self.panel.status_var.get())
            self.assertIn("*: điểm đã lưu; chọn phim xem giờ đo", self.panel.score_legend["text"])
            tree.selection_set(SID)
            self.panel.sort_by("recommendation")
            wait_daily_view(self.root, self.panel)
            self.assertEqual(tree.get_children(), (OTHER, SID, missing_id))
            self.assertEqual(tree.selection(), (SID,))
            self.panel.sort_by("delta")
            wait_daily_view(self.root, self.panel)
            self.assertEqual(tree.get_children(), (OTHER, SID, missing_id))
            self.panel.sort_by("delta")
            wait_daily_view(self.root, self.panel)
            self.assertEqual(tree.get_children(), (SID, OTHER, missing_id))
        self.observations.assert_not_called()

    def test_retained_sidebar_explains_asof_newer_incomplete_attempt_and_historical_gap(self):
        row = dict(recommendation(), recommendation_score=100, score_retained=True, score_stale=True, delta_retained=True,
                   score_delta=0, score_previous=100, score_current_at="2026-11-13T02:30:00+00:00",
                   score_as_of="2026-11-13T02:30:00+00:00", score_previous_at="2026-11-13T02:00:00+00:00",
                   score_latest_attempt_at="2026-11-13T04:30:00+00:00",
                   score_retention_reason="Lượt quét mới thiếu số lượt lưu; giữ điểm đã lưu.",
                   tracking_finished=True, tracking_complete=False, age_hours=27)
        self.recommendations.return_value = [row]
        self.panel.refresh()
        wait_daily_view(self.root, self.panel)
        self.panel.tree.selection_set(SID)
        self.panel.show_selected()
        text = self.panel.intro.get("1.0", "end")
        for expected in ("Điểm đề xuất: 100,00*", "Điểm lưu lúc: " + format_measurement_time(row["score_as_of"]),
                         row["score_retention_reason"], "Lượt lấy số đo gần nhất: " + format_measurement_time(row["score_latest_attempt_at"]),
                         "(chưa thay điểm đã lưu)", "chưa có đủ số đo đến cuối mốc 48 giờ",
                         "Tuổi phim ở lần đo đã lưu: 27,00 giờ", "Δ Điểm: 0,00*", "Lần này: 100,00*"):
            self.assertIn(expected, text)
        self.assertEqual(self.panel.tree.set(SID, "growth"), "2,33")
        self.assertNotIn("Điểm lưu lúc: " + format_measurement_time(row["score_latest_attempt_at"]), text)

        row.update(score_as_of=None, score_retention_reason="", score_latest_attempt_at=None,
                   tracking_finished=False)
        self.panel.refresh()
        wait_daily_view(self.root, self.panel)
        text = self.panel.intro.get("1.0", "end")
        self.assertIn("Điểm lưu lúc: " + format_measurement_time(row["score_current_at"]), text)
        self.assertIn("Điểm đã quá 90 phút; cần quét lại", text)
        self.assertNotIn("Lượt lấy số đo gần nhất", text)

        row.update(score_retained=False, score_stale=False, delta_retained=False,
                   recommendation_score=120, score_delta=20)
        self.panel.refresh()
        wait_daily_view(self.root, self.panel)
        self.assertEqual(self.panel.tree.selection(), (SID,))
        self.assertEqual(self.panel.tree.set(SID, "recommendation"), "120,00")
        self.assertEqual(self.panel.tree.set(SID, "delta"), "+20,00")
        self.assertNotIn("dùng điểm đã lưu", self.panel.status_var.get())
        self.assertNotIn("Điểm lưu lúc", self.panel.intro.get("1.0", "end"))

    def test_retained_status_does_not_leak_into_other_modes(self):
        row = dict(recommendation(), score_retained=True)
        self.recommendations.return_value = [row]
        self.panel.refresh()
        wait_daily_view(self.root, self.panel)
        self.assertIn("1 phim dùng điểm đã lưu", self.panel.status_var.get())
        with patch.object(self.panel.store, "list_titles", return_value=[row]), \
             patch.object(self.panel.store, "rank_rows", return_value=[row]):
            for mode, excluded in ((MODE_RANK, False), (MODE_SEASONS, False), (MODE_DAY, True)):
                self.panel.mode_var.set(mode)
                self.panel.excluded_var.set(excluded)
                self.panel._mode_changed()
                wait_daily_view(self.root, self.panel)
                self.assertEqual(self.panel.score_legend.winfo_manager(), "")
                self.assertNotIn("dùng điểm đã lưu", self.panel.status_var.get())
                self.assertNotIn("recommendation", self.panel.tree["displaycolumns"])

    def test_delta_marker_pool_tracks_viewport_click_scroll_and_disposal(self):
        rows = [dict(recommendation(str(7700000000000000000 + i), i + 1), score_delta=5 if i % 2 == 0 else -3)
                for i in range(1005)]
        rows[0].update(update_kind="more_episodes", local_episode_count=100, local_folder="测试")
        self.recommendations.return_value = rows
        self.root.geometry("1280x800+10000+10000")
        self.panel.pack(fill="both", expand=True)
        self.root.deiconify()
        self.panel.refresh()
        wait_daily_view(self.root, self.panel)
        self.root.update()
        tree = self.panel.tree
        markers = self.panel._delta_marker_rows
        self.assertGreater(len(markers), 2)
        self.assertLess(len(self.panel._delta_markers), 40)
        self.assertEqual(len(tree.get_children()), 1005)
        first = next(marker for marker, sid in markers.items() if sid == rows[0]["series_id"])
        second = next(marker for marker, sid in markers.items() if sid == rows[1]["series_id"])
        self.assertEqual(first["foreground"], "#16803c")
        self.assertEqual(second["foreground"], "#c42b28")
        self.assertEqual(first["background"], "#fff1b8")
        self.assertIn("new_season", tree.item(rows[0]["series_id"], "tags"))
        with patch.object(self.panel, "open_movie") as opened:
            first.event_generate("<ButtonPress-1>", x=3, y=3, time=1000)
            first.event_generate("<ButtonRelease-1>", x=3, y=3, time=1010)
            self.root.update()
            self.assertEqual(tree.selection(), (rows[0]["series_id"],))
            self.assertIn(rows[0]["title"], self.panel.cover_title.get("1.0", "end"))
            opened.assert_not_called()
        with patch.object(tree, "event_generate") as forwarded:
            self.panel._forward_delta_pointer(SimpleNamespace(widget=first, x=2, y=3, state=4, time=2000),
                                               "<ButtonPress-1>")
            self.assertEqual(forwarded.call_args.kwargs["state"], 4)
        prior_view = tree.yview()
        first.event_generate("<MouseWheel>", delta=-120, x=3, y=3)
        self.root.update()
        self.assertGreater(tree.yview()[0], prior_view[0])
        allocated = tuple(self.panel._delta_markers)
        for fraction in (1, .25, .75, 0):
            tree.yview_moveto(fraction)
            self.root.update()
            self.assertLess(len(self.panel._delta_markers), 40)
            self.assertTrue(set(allocated).issubset(self.panel._delta_markers))
            for marker, sid in self.panel._delta_marker_rows.items():
                x, y, width, height = tree.bbox(sid, "delta")
                self.assertGreaterEqual(marker.winfo_x(), x)
                self.assertLessEqual(marker.winfo_x() + marker.winfo_width(), x + width)
                self.assertEqual(marker.winfo_y(), y + 1)
        tree.xview_moveto(1)
        self.root.update()
        self.assertEqual(self.panel._delta_marker_rows, {})
        tree.xview_moveto(0)
        self.root.update()
        self.assertTrue(self.panel._delta_marker_rows)
        # Keep the delta column visible after adding the 100px library STT column.
        for geometry in ("1200x700+10000+10000", "1280x800+10000+10000"):
            self.root.geometry(geometry)
            self.root.update()
            self.assertTrue(self.panel._delta_marker_rows)
            self.assertLess(len(self.panel._delta_markers), 40)
            for marker in self.panel._delta_marker_rows:
                self.assertLessEqual(marker.winfo_x() + marker.winfo_width(), tree.winfo_width())
        self.root.withdraw()
        self.panel.refresh()
        wait_daily_view(self.root, self.panel)
        self.root.update()
        self.assertEqual(self.panel._delta_marker_rows, {})
        self.root.deiconify()
        self.root.update()
        self.assertTrue(self.panel._delta_marker_rows)
        self.panel.mode_var.set(MODE_RANK)
        self.panel._mode_changed()
        wait_daily_view(self.root, self.panel)
        self.root.update()
        self.assertEqual(self.panel._delta_marker_rows, {})
        self.assertFalse(any(marker.winfo_ismapped() for marker in self.panel._delta_markers))
        self.panel.mode_var.set(MODE_DAY)
        self.panel._mode_changed()
        wait_daily_view(self.root, self.panel)
        self.root.update()
        allocated = tuple(self.panel._delta_markers)
        self.panel._schedule_delta_indicators()
        self.panel.close()
        self.root.update()
        self.assertIsNone(self.panel._delta_job)
        self.assertFalse(self.panel._delta_markers)
        self.assertTrue(all(not marker.winfo_exists() for marker in allocated))

    def test_existing_download_action_and_sell_guard_survive_recommendation_mode(self):
        self.recommendations.return_value = [recommendation()]
        self.show_recommendations()
        self.panel.tree.selection_set(SID)
        self.panel.show_selected()
        self.panel.download_button.invoke()
        self.assertEqual(self.download.call_args.args[0]["series_id"], SID)
        self.assertEqual(self.download.call_args.args[0]["recommendation"], "Ưu tiên")
        sell_download = Mock()
        other = HongguoDailyPanel(self.root, self.data, downloads_enabled=False, on_download=sell_download)
        wait_daily_view(self.root, other)
        try:
            self.assertEqual(other.mode_var.get(), MODE_RECOMMENDATIONS)
            other.tree.selection_set(SID)
            other.download_selected_movie()
            self.assertIsNone(other.download_button)
            self.assertIsNone(other.missing_button)
            sell_download.assert_not_called()
            self.assertEqual(other.tree.set(SID, "recommendation"), "2,33")
        finally:
            other.close()
            other.destroy()

    def test_recommendation_manual_range_and_automatic_today_are_distinct(self):
        self.show_recommendations()
        self.panel.day_var.set("10/11/2026")
        self.panel.range_var.set("3 ngày")
        empty = {"items": [], "updates": [], "ranks": {}, "pages": 0, "errors": []}
        with patch("hongguo_daily_ui.app_source.read_app", return_value=empty) as reader:
            self.panel.scan_from_app()
            self.wait_scan()
            self.assertEqual((reader.call_args.kwargs["day_from"], reader.call_args.kwargs["day_to"]),
                             (date(2026, 11, 8), date(2026, 11, 10)))
            self.assertNotIn("visible_after", reader.call_args.kwargs)
            self.assertFalse(reader.call_args.kwargs["refresh_rank_stats"])
            # No board has been read yet, so ordinary scans include them for BXH flags.
            self.assertEqual(reader.call_args.kwargs["ranks"], self.panel.boards)
            self.assertTrue(reader.call_args.kwargs["include_feeds"])
            self.assertIsNone(reader.call_args.kwargs["timeout"])
            self.assertIsNone(reader.call_args.kwargs["max_feed_pages"])
            self.panel.type_vars["ai-drama"].set(False)
            self.panel.excluded_genres = ("爱情",)
            self.panel.over_80_episodes_var.set(True)
            self.panel.over_100_collects_var.set(True)
            self.panel.scan_from_app(automatic=True)
            self.wait_scan()
            self.assertNotIn("visible_after", reader.call_args.kwargs)
            self.assertNotIn("visible_before", reader.call_args.kwargs)
            self.assertEqual((reader.call_args.kwargs["day_from"], reader.call_args.kwargs["day_to"]),
                             (date.today(), date.today()))
            self.panel.store.tracking_refresh_ids.assert_not_called()
            self.assertFalse(reader.call_args.kwargs["refresh_rank_stats"])
            # No board has been read yet, so ordinary scans include them for BXH flags.
            self.assertEqual(reader.call_args.kwargs["ranks"], self.panel.boards)
            self.assertTrue(reader.call_args.kwargs["include_feeds"])
            self.assertIsNone(reader.call_args.kwargs["timeout"])
            self.assertIsNone(reader.call_args.kwargs["max_feed_pages"])
            self.assertEqual(reader.call_args.kwargs["excluded_genres"], ("爱情",))
            self.assertTrue(reader.call_args.kwargs["over_80_episodes"])
            self.assertTrue(reader.call_args.kwargs["over_100_collects"])
        self.assertEqual(self.panel.day_var.get(), "10/11/2026")

    def test_age_cell_distinguishes_current_age_and_closed_window_without_claiming_coverage(self):
        self.assertEqual(format_movie_age({"age_hours": 4.5, "age_group": "0–6 giờ"}), "4,5 giờ · 0–6 giờ")
        self.assertEqual(format_movie_age({"age_hours": 48, "tracking_finished": True,
                                          "tracking_complete": False}), "Đã qua 48 giờ")
        for invalid in (None, True, float("nan"), float("inf"), -1, "12"):
            self.assertEqual(format_movie_age({"age_hours": invalid}), "—")
        row = recommendation()
        row.update(age_hours=4.5, age_group="0–6 giờ", cohort_label="Hoạt hình · phần tiếp theo · 0–6 giờ")
        self.recommendations.return_value = [row]
        self.show_recommendations()
        self.panel.tree.selection_set(SID)
        self.panel.show_selected()
        self.assertEqual(self.panel.tree.set(SID, "age"), "4,5 giờ · 0–6 giờ")
        self.assertIn(row["cohort_label"], self.panel.intro.get("1.0", "end"))

    def test_each_fresh_source_records_once_after_save_with_shared_utc_time_and_no_cached_merge(self):
        items = [{"series_id": SID, "collects": 80, "episode_count": 120},
                 {"series_id": SID, "collects": None, "plays": 900},
                 {"series_id": OTHER, "collects": None}, {"series_id": "bad", "collects": 999}]
        updates = [{"series_id": SID, "collects": 150, "episode_count": None}]
        original_items = [dict(item) for item in items]
        self.panel.store.save_app = Mock(return_value=0)
        self.panel.store.save_hg = Mock(return_value=0)
        self.panel.store.save_app_updates = Mock(return_value=0)
        self.panel.store.cache_premiere_dates = Mock()
        self.panel.store.save_ranks = Mock()
        self.panel.store.new_seasons = Mock(return_value=[])
        main_thread = threading.get_ident()
        for source in (SOURCE_APP, SOURCE_HG):
            self.observations.reset_mock()
            order = []
            self.panel.store.save_ranks.side_effect = lambda _rows: order.append("saved")
            def record(*args, **kwargs):
                self.assertNotEqual(threading.get_ident(), main_thread)
                self.assertEqual(order, ["saved"])
                order.append("observed")
            self.observations.side_effect = record
            result = {"items": items, "updates": updates, "ranks": {}, "pages": 0, "errors": []}
            with patch("hongguo_daily_ui.app_source.read_app", return_value=result), \
                    patch("hongguo_daily_ui.hg.read_hg", return_value=result):
                self.panel.scan_now(source=source)
                self.wait_scan()
            self.observations.assert_called_once()
            values = {row["series_id"]: row for row in self.observations.call_args.args[0]}
            self.assertEqual(values[SID], {"series_id": SID, "collects": 150, "episode_count": 120, "plays": 900})
            self.assertEqual(values[OTHER], {"series_id": OTHER})
            self.assertEqual(self.observations.call_args.kwargs["source"], source)
            stamp = self.observations.call_args.kwargs["observed_at"]
            self.assertIsInstance(stamp, datetime)
            self.assertEqual(stamp.utcoffset(), timedelta(0))
        self.assertEqual(items, original_items)

    def test_failed_cancelled_or_unpersisted_scan_does_not_record_observation(self):
        empty = {"items": [], "updates": [], "ranks": {}, "pages": 0, "errors": []}
        for failure in ("provider", "cancel", "save"):
            with self.subTest(failure=failure):
                self.observations.reset_mock()
                def reader(*_args, **_kwargs):
                    if failure == "provider":
                        raise OSError("unavailable")
                    if failure == "cancel":
                        self.panel._scan_cancel.set()
                    return empty
                with patch("hongguo_daily_ui.app_source.read_app", side_effect=reader), \
                        patch.object(self.panel.store, "save_app", side_effect=OSError("cannot save") if failure == "save" else None,
                                     return_value=0):
                    self.panel.scan_from_app()
                    self.wait_scan()
                self.observations.assert_not_called()

    def test_observation_failure_is_visible_without_hiding_saved_scan(self):
        self.observations.side_effect = OSError("history database busy")
        with patch("hongguo_daily_ui.app_source.read_app", return_value={"items": [], "ranks": {}, "pages": 0, "errors": []}), \
                self.assertLogs(level="ERROR"):
            self.panel.scan_from_app()
            self.wait_scan()
        self.assertIn("Chưa lưu được lần đo", self.panel.progress_var.get())
        self.assertIn("Lượt quét chưa đầy đủ", self.panel.progress_var.get())
        self.assertNotIn("✅", self.panel.progress_var.get())

    def test_recommendation_controls_fit_1280_and_hidden_columns_remain_accessible(self):
        self.recommendations.return_value = [recommendation()]
        self.root.geometry("1280x800+10000+10000")
        self.panel.pack(fill="both", expand=True)
        self.show_recommendations()
        self.root.deiconify()
        self.root.update()
        for frame in (self.panel.day_box, self.panel.recommendation_box, self.panel.filter_bar, self.panel.filter_options):
            self.assertTrue(frame.winfo_ismapped())
            for widget in frame.winfo_children():
                self.assertGreaterEqual(widget.winfo_width(), widget.winfo_reqwidth())
                self.assertLessEqual(widget.winfo_rootx() + widget.winfo_width(), self.root.winfo_rootx() + 1280)
        self.assertTrue(self.panel.horizontal_scroll.winfo_ismapped())
        self.assertGreater(self.panel.tree.winfo_height(), 100)
        self.panel.tree.xview_moveto(1)
        self.root.update()
        x, _y, width, _height = self.panel.tree.bbox(SID, "note")
        self.assertLessEqual(x + width, self.panel.tree.winfo_width())


class RecommendationStoreIntegrationTests(unittest.TestCase):
    def test_real_store_render_compares_average_and_retains_historical_launch_assessment(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = tk.Tk()
            root.withdraw()
            panel = None
            patches = [patch.object(HongguoDailyPanel, "_check_hg"),
                       patch.object(HongguoDailyPanel, "_schedule_auto"),
                       patch.object(HongguoDailyPanel, "_fetch_cover"),
                       patch("hongguo_daily_ui.hg.find_hg_exe", return_value=None)]
            for item in patches:
                item.start()
            try:
                panel = HongguoDailyPanel(root, Path(temporary) / "data")
                wait_daily_view(root, panel)
                now = datetime.now(timezone.utc).replace(microsecond=0)
                premiere = now - timedelta(hours=3)
                ids = [str(int(SID) + n) for n in range(4)]
                for number, (sid, baseline, rise) in enumerate(zip(ids, (10, 100, 10000, 50000), (70, 30, 10, 5))):
                    panel.store.save_app([{"series_id": sid, "title": f"独立故事{number}第一季", "content_type": "comic-drama",
                        "visible_at": premiere.isoformat(), "episode_count": 100, "collects": baseline + rise * 3,
                        "tags": ["玄幻"], "width": 16, "height": 9}])
                    for index, minutes in enumerate((91, 61, 31, 1)):
                        panel.store.record_metric_observations([{"series_id": sid, "collects": baseline + rise * index}],
                            observed_at=now - timedelta(minutes=minutes))
                panel.day_var.set(premiere.astimezone().strftime("%d/%m/%Y"))
                panel.mode_var.set(MODE_RECOMMENDATIONS)
                panel._mode_changed(save=False)
                wait_daily_view(root, panel)
                self.assertEqual(panel.tree.get_children()[0], ids[-1])
                self.assertIn("3 giờ", panel.tree.set(ids[0], "age"))
                self.assertEqual(panel.records[ids[0]]["cohort_count"], 4)
                self.assertEqual(panel.records[ids[0]]["trend_label"], "Tăng mạnh")
                self.assertLess(panel.records[ids[0]]["collects"], panel.records[ids[-1]]["collects"])
                # Every score uses total saves / measured age, independently of
                # recent growth: the fourth film leads, while the first still
                # has the strongest measured growth label above.
                current_average = 220 / (179 / 60)
                current_score = 220 / 179
                previous_score = 150 / 149
                delta_score = current_score - previous_score
                self.assertAlmostEqual(panel.records[ids[0]]["average_collects_per_hour"], current_average)
                self.assertAlmostEqual(panel.records[ids[0]]["recommendation_score"], current_score)
                self.assertEqual(panel.tree.set(ids[0], "recommendation"), format_recommendation_number(
                    current_score, approximate=panel.records[ids[0]]["score_approximate"]))
                self.assertAlmostEqual(panel.records[ids[0]]["score_previous"], previous_score)
                self.assertAlmostEqual(panel.records[ids[0]]["score_delta"], delta_score)
                self.assertEqual(panel.tree.set(ids[0], "delta"), format_score_delta(
                    delta_score, approximate=panel.records[ids[0]]["score_delta_approximate"]))
                self.assertEqual(datetime.fromisoformat(panel.records[ids[0]]["score_current_at"]),
                                 now - timedelta(minutes=1))
                self.assertEqual(datetime.fromisoformat(panel.records[ids[0]]["score_previous_at"]),
                                 now - timedelta(minutes=31))
                panel.mode_var.set(MODE_DAY)
                panel._mode_changed(save=False)
                wait_daily_view(root, panel)
                self.assertEqual(panel.tree.get_children()[0], ids[-1])
                self.assertFalse(hasattr(panel, "shortlist_buttons"))

                # A fresh store instance reads the durable point after a long
                # gap and an incomplete batch; opening the UI must not erase it
                # or present the later attempt as the point's measurement time.
                later = now + timedelta(hours=2)
                with patch("hongguo_daily.datetime", wraps=datetime) as clock:
                    clock.now.return_value = later
                    panel.store.record_metric_observations([{"series_id": ids[0], "plays": 400}], observed_at=later)
                    panel.store = DailyStore(Path(temporary) / "data")
                    panel.refresh()
                    wait_daily_view(root, panel)
                retained = panel.records[ids[0]]
                self.assertTrue(retained["score_retained"])
                self.assertTrue(retained["delta_retained"])
                self.assertAlmostEqual(retained["recommendation_score"], current_score)
                self.assertAlmostEqual(retained["score_delta"], delta_score)
                self.assertEqual(retained["growth_per_hour"], 140)
                self.assertAlmostEqual(retained["average_collects_per_hour"], current_average)
                self.assertIsNone(retained["score_baseline"])
                self.assertAlmostEqual(retained["average_collects_per_minute"], current_score)
                self.assertEqual(datetime.fromisoformat(retained["score_as_of"]), now - timedelta(minutes=1))
                self.assertEqual(panel.tree.set(ids[0], "recommendation"), format_recommendation_number(
                    current_score, approximate=retained["score_approximate"], retained=True))
                self.assertEqual(panel.tree.set(ids[0], "delta"), format_score_delta(
                    delta_score, approximate=retained["score_delta_approximate"], retained=True))
                panel.tree.selection_set(ids[0])
                panel.show_selected()
                sidebar = panel.intro.get("1.0", "end")
                self.assertIn("Điểm lưu lúc: " + format_measurement_time(retained["score_as_of"]), sidebar)
                self.assertIn("Lượt lấy số đo gần nhất: " + format_measurement_time(later.isoformat()), sidebar)

                old, unmeasured = str(int(SID) + 10), str(int(SID) + 11)
                old_premiere = now - timedelta(days=40)
                end = old_premiere + timedelta(hours=48)
                for sid in (old, unmeasured):
                    panel.store.save_app([{"series_id": sid, "title": "历史故事第一季", "content_type": "comic-drama",
                        "visible_at": old_premiere.isoformat(), "episode_count": 100, "collects": 999999,
                        "tags": ["玄幻"], "width": 16, "height": 9}])
                for minutes, count in ((60, 100), (30, 150), (0, 200)):
                    panel.store.record_metric_observations([{"series_id": old, "collects": count}],
                        observed_at=end - timedelta(minutes=minutes))
                panel.store.record_metric_observations([{"series_id": old, "collects": 999999}], observed_at=now)
                panel.day_var.set(old_premiere.astimezone().strftime("%d/%m/%Y"))
                panel.refresh()
                wait_daily_view(root, panel)
                self.assertEqual(set(panel.tree.get_children()), {old, unmeasured})
                self.assertEqual(panel.tree.set(old, "age"), "Đã qua 48 giờ")
                self.assertEqual(panel.records[old]["growth_per_hour"], 100)
                self.assertEqual(panel.records[old]["sample_count"], 3)
                self.assertEqual(panel.tree.set(unmeasured, "recommendation"), "—")
                self.assertEqual(panel.records[unmeasured]["confidence_label"], "Chưa đủ dữ liệu")
            finally:
                if panel is not None:
                    panel.close()
                    panel.destroy()
                root.destroy()
                for item in reversed(patches):
                    item.stop()


if __name__ == "__main__":
    unittest.main()
