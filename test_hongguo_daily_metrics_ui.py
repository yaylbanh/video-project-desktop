"""Source metrics remain distinct from recommendation scores in the daily UI."""
import gc
from pathlib import Path
import tempfile
import tkinter as tk
import unittest
from unittest.mock import patch

from hongguo_daily_ui import (
    COLUMNS,
    MODE_DAY,
    MODE_RANK,
    MODE_RECOMMENDATIONS,
    HongguoDailyPanel,
)
from test_hongguo_recommendations_ui import recommendation, wait_daily_view


class DailyMetricsUITests(unittest.TestCase):
    def setUp(self):
        gc.collect()
        self.temp = tempfile.TemporaryDirectory()
        self.root = tk.Tk()
        self.root.withdraw()
        self.patches = [
            patch.object(HongguoDailyPanel, "_check_hg"),
            patch.object(HongguoDailyPanel, "_schedule_auto"),
            patch.object(HongguoDailyPanel, "_fetch_cover"),
            patch("hongguo_daily_ui.hg.find_hg_exe", return_value=None),
        ]
        for item in self.patches:
            item.start()
        self.panel = HongguoDailyPanel(self.root, Path(self.temp.name))
        self.panel.auto_var.set(False)
        wait_daily_view(self.root, self.panel)
        self.tree = self.panel.tree

    def tearDown(self):
        self.panel.close()
        for name in ("_view_thread", "_library_thread"):
            worker = getattr(self.panel, name)
            if worker:
                worker.join(3)
        self.panel.destroy()
        self.root.destroy()
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    @staticmethod
    def row(index=0, **metrics):
        return dict(recommendation(str(7700000000000000000 + index), index + 1), **metrics)

    def details(self, key):
        self.tree.selection_set(key)
        self.panel.show_selected()
        return self.panel.intro.get("1.0", "end")

    def test_likes_column_and_source_views_label_are_visible_in_all_three_modes(self):
        columns = tuple(column[0] for column in COLUMNS)
        self.assertEqual(columns[columns.index("collects") + 1], "likes")
        self.assertEqual(self.tree.heading("likes", "text"), "Thích")
        self.assertEqual(self.tree.heading("plays", "text"), "Xem (nguồn app)")
        row = self.row(likes=150, position=1)
        with patch.object(self.panel.store, "recommendation_rows", side_effect=lambda *a, **k: [dict(row)]), \
                patch.object(self.panel.store, "rank_rows", side_effect=lambda *a, **k: [dict(row)]), \
                patch.object(self.panel.store, "rank_time", return_value=None):
            for mode in (MODE_DAY, MODE_RANK, MODE_RECOMMENDATIONS):
                with self.subTest(mode=mode):
                    self.panel.mode_var.set(mode)
                    self.panel._mode_changed(save=False)
                    wait_daily_view(self.root, self.panel)
                    self.assertIn("likes", self.tree["displaycolumns"])
                    self.assertIn("plays", self.tree["displaycolumns"])
                    self.assertEqual(self.tree.set(row["series_id"], "likes"), "150")

    def test_likes_formatting_keeps_zero_distinct_from_missing(self):
        rows = [self.row(0, likes=150), self.row(1, likes=1200), self.row(2, likes=0),
                self.row(3, likes=None), self.row(4)]
        self.panel._sync_rows(rows)
        for row, expected in zip(rows, ("150", "1 N", "0", "—", "—")):
            with self.subTest(likes=row.get("likes"), key=row["series_id"]):
                self.assertEqual(self.tree.set(row["series_id"], "likes"), expected)
                self.assertIn("Lượt thích: " + expected, self.details(row["series_id"]))

    def test_sidebar_separates_hongguo_rating_from_saves_per_minute_and_explains_views(self):
        row = self.row(score=8.4, likes=150, plays=959, recommendation_score=10,
                       average_collects_per_minute=10, score_rate=10, score_collects=250,
                       collects=250, age_minutes=25)
        self.panel._sync_rows([row])
        text = self.details(row["series_id"])
        self.assertEqual(self.tree.set(row["series_id"], "score"), "8,4")
        self.assertEqual(self.tree.set(row["series_id"], "recommendation"), "10,00")
        self.assertIn("Điểm Hongguo: 8,4", text)
        self.assertIn("Điểm đề xuất: 10,00", text)
        self.assertIn("Lượt thích: 150", text)
        self.assertIn("Xem (nguồn app): 959", text)
        self.assertIn("nguồn app trả về", text)
        self.assertIn("chưa xác minh là tổng lượt xem", text)
        self.assertIn("đã lưu từ lần quét trước", text)

    def test_likes_sort_numerically_with_missing_last_and_selection_preserved(self):
        rows = [self.row(index, likes=value) for index, value in enumerate((9, 100, 80, 0, None))]
        rows.append(self.row(5))
        keys = [row["series_id"] for row in rows]
        self.panel._sync_rows(rows)
        self.tree.selection_set((keys[0], keys[2]))
        self.tree.focus(keys[2])

        self.root.tk.call(self.tree.heading("likes", "command"))
        self.assertEqual(self.tree.get_children(), tuple(keys[i] for i in (1, 2, 0, 3, 4, 5)))
        self.assertEqual(set(self.tree.selection()), {keys[0], keys[2]})
        self.assertEqual(self.tree.focus(), keys[2])

        self.root.tk.call(self.tree.heading("likes", "command"))
        self.assertEqual(self.tree.get_children(), tuple(keys[i] for i in (3, 0, 2, 1, 4, 5)))
        self.assertEqual(set(self.tree.selection()), {keys[0], keys[2]})
        self.assertEqual(self.tree.focus(), keys[2])

    def test_refresh_updates_existing_likes_and_selected_sidebar_without_replacing_row(self):
        row = self.row(likes=150)
        key = row["series_id"]
        with patch.object(self.panel.store, "recommendation_rows", return_value=[dict(row)]) as query:
            self.panel.refresh()
            wait_daily_view(self.root, self.panel)
            self.assertIn("Lượt thích: 150", self.details(key))
            self.tree.focus(key)
            query.return_value = [dict(row, likes=275)]
            with patch.object(self.tree, "insert", wraps=self.tree.insert) as insert, \
                    patch.object(self.tree, "delete", wraps=self.tree.delete) as delete:
                self.panel.refresh()
                wait_daily_view(self.root, self.panel)
            insert.assert_not_called()
            delete.assert_not_called()

        self.assertEqual(self.tree.set(key, "likes"), "275")
        self.assertEqual(self.tree.selection(), (key,))
        self.assertEqual(self.tree.focus(), key)
        text = self.panel.intro.get("1.0", "end")
        self.assertIn("Lượt thích: 275", text)
        self.assertNotIn("Lượt thích: 150", text)


if __name__ == "__main__":
    unittest.main()
