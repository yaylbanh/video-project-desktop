"""Incremental daily-table rendering keeps row state without rebuilding the grid."""
import gc
from pathlib import Path
import tempfile
import tkinter as tk
import unittest
from unittest.mock import patch

from PIL import Image

from hongguo_daily_ui import HongguoDailyPanel, MODE_DAY, attach_rank_badges
from test_hongguo_recommendations_ui import recommendation, wait_daily_view


class DailyRenderTests(unittest.TestCase):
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
    def rows(count=4):
        return [recommendation(str(7700000000000000000 + index), index + 1)
                for index in range(count)]

    def test_identical_rows_do_not_mutate_grid_or_emit_selection_events(self):
        rows = self.rows()
        self.panel._sync_rows(rows)
        keys = tuple(row["series_id"] for row in rows)
        self.tree.selection_set(keys[1:3])
        self.tree.focus(keys[2])
        self.root.update()
        selected_events = []
        self.tree.bind("<<TreeviewSelect>>", lambda event: selected_events.append(True), add=True)

        with patch.object(self.tree, "insert", wraps=self.tree.insert) as insert, \
                patch.object(self.tree, "delete", wraps=self.tree.delete) as delete, \
                patch.object(self.tree, "item", wraps=self.tree.item) as item, \
                patch.object(self.tree, "set_children", wraps=self.tree.set_children) as reorder, \
                patch.object(self.tree, "move", wraps=self.tree.move) as move:
            self.panel._sync_rows([dict(row) for row in rows])
            self.root.update()

        insert.assert_not_called()
        delete.assert_not_called()
        reorder.assert_not_called()
        move.assert_not_called()
        self.assertFalse([call for call in item.call_args_list if call.kwargs])
        self.assertEqual(self.tree.get_children(), keys)
        self.assertEqual(self.tree.selection(), keys[1:3])
        self.assertEqual(self.tree.focus(), keys[2])
        self.assertEqual(selected_events, [])

    def test_ranked_films_show_board_position_note_and_highlight(self):
        rows = self.rows(2)
        hot, plain = (row["series_id"] for row in rows)
        attach_rank_badges(rows, {hot: [
            {"list_key": "comic_series_hot_play", "label": "Hoạt hình · 热播榜", "board": "热播榜",
             "position": 3, "change": 2},
            {"list_key": "comic_series_new_rank", "label": "Hoạt hình · 新剧榜", "board": "新剧榜",
             "position": 12, "change": "new"}]})
        self.panel._sync_rows(rows)
        self.assertEqual(self.tree.set(hot, "rank"), "🔥3 热播 ▲2 +1")
        self.assertIn("🔥 BXH: Top 3 Hoạt hình · 热播榜 (Thịnh hành) ▲2 · Top 12 Hoạt hình · 新剧榜 (Phim mới) ✦",
                      self.tree.set(hot, "note"))
        self.assertEqual(self.tree.item(hot, "tags"), ("ranked",))
        self.assertEqual(self.tree.set(plain, "rank"), "")
        self.assertEqual(tuple(self.tree.item(plain, "tags")), ())
        self.assertEqual(rows[0]["position"], 3)
        self.assertEqual(rows[1]["rank_badges"], [])

    def test_only_ranked_filter_keeps_films_on_a_board(self):
        rows = self.rows(3)
        hot = rows[1]["series_id"]
        badge = {"list_key": "ai_playlet_hot_play", "label": "Phim AI · 热播榜", "board": "热播榜",
                 "position": 7, "change": None}
        captured = []
        self.panel.mode_var.set(MODE_DAY)
        with patch.object(self.panel, "_queue_view", side_effect=lambda _seq, request: captured.append(request)):
            self.panel.only_ranked_var.set(True)
            self.panel.refresh()
        request = captured[-1]
        self.assertTrue(request["only_ranked"])
        with patch.object(self.panel.store, "recommendation_rows", return_value=[dict(row) for row in rows]), \
                patch.object(self.panel.store, "rank_badges", return_value={hot: [badge]}) as badges:
            result = HongguoDailyPanel._load_view(self.panel.store, request)
        self.assertEqual(sorted(badges.call_args.args[0]), sorted(row["series_id"] for row in rows))
        self.assertEqual([row["series_id"] for row in result["rows"]], [hot])
        self.assertIn("Đang lọc phim nằm BXH", result["head"])
        request = dict(request, only_ranked=False)
        with patch.object(self.panel.store, "recommendation_rows", return_value=[dict(row) for row in rows]), \
                patch.object(self.panel.store, "rank_badges", return_value={hot: [badge]}):
            result = HongguoDailyPanel._load_view(self.panel.store, request)
        self.assertEqual(len(result["rows"]), 3)
        self.assertIn("1 phim đang nằm BXH", result["head"])

    def test_changed_metrics_and_update_tags_do_not_replace_existing_rows(self):
        rows = self.rows()
        self.panel._sync_rows(rows)
        key = rows[1]["series_id"]
        self.tree.selection_set(key)
        self.tree.focus(key)
        changed = [dict(row) for row in rows]
        changed[1].update(episode_count=130, recommendation_score=56.25,
                          update_kind="more_episodes", local_episode_count=120)

        with patch.object(self.tree, "insert", wraps=self.tree.insert) as insert, \
                patch.object(self.tree, "delete", wraps=self.tree.delete) as delete:
            self.panel._sync_rows(changed)

        insert.assert_not_called()
        delete.assert_not_called()
        self.assertEqual(self.tree.set(key, "episodes"), "130")
        self.assertEqual(self.tree.set(key, "recommendation"), "56,25")
        self.assertEqual(self.tree.item(key, "tags"), ("new_season",))
        self.assertEqual(self.tree.selection(), (key,))
        self.assertEqual(self.tree.focus(), key)
        changed[1] = dict(changed[1], seen=True)
        self.panel._sync_rows(changed)
        self.assertEqual(tuple(self.tree.item(key, "tags")), ())
        self.assertIn("Đã xem", self.tree.set(key, "note"))

    def test_filter_keeps_surviving_selection_focus_and_removes_missing_rows(self):
        rows = self.rows(6)
        self.panel._sync_rows(rows)
        keys = tuple(row["series_id"] for row in rows)
        self.tree.selection_set((keys[1], keys[3], keys[5]))
        self.tree.focus(keys[3])

        with patch.object(self.tree, "insert", wraps=self.tree.insert) as insert:
            self.panel._sync_rows(rows[2:5])

        insert.assert_not_called()
        self.assertEqual(self.tree.get_children(), keys[2:5])
        self.assertEqual(set(self.panel.records), set(keys[2:5]))
        self.assertEqual(self.tree.selection(), (keys[3],))
        self.assertEqual(self.tree.focus(), keys[3])
        self.assertFalse(self.tree.exists(keys[1]))

    def test_reordering_and_new_results_preserve_retained_rows(self):
        rows = self.rows(5)
        self.panel._sync_rows(rows[:4])
        keys = tuple(row["series_id"] for row in rows)
        self.tree.selection_set((keys[1], keys[3]))
        self.tree.focus(keys[3])
        reordered = [rows[index] for index in (3, 4, 1, 0, 2)]

        with patch.object(self.tree, "delete", wraps=self.tree.delete) as delete, \
                patch.object(self.tree, "insert", wraps=self.tree.insert) as insert, \
                patch.object(self.tree, "move", wraps=self.tree.move) as move:
            self.panel._sync_rows(reordered)

        delete.assert_not_called()
        self.assertEqual(insert.call_count, 1)
        move.assert_not_called()
        self.assertEqual(self.tree.get_children(), tuple(row["series_id"] for row in reordered))
        self.assertEqual(set(self.tree.selection()), {keys[1], keys[3]})
        self.assertEqual(self.tree.focus(), keys[3])

    def test_viewport_keeps_top_movie_when_rows_above_are_filtered(self):
        rows = self.rows(200)
        self.panel._sync_rows(rows)
        # Native scrolling requires a mapped widget; keep this test window
        # transparent and undecorated so it never obscures the user's app.
        self.root.overrideredirect(True)
        self.root.attributes("-alpha", 0.0)
        self.root.geometry("1100x850+0+0")
        self.panel.pack(fill="both", expand=True)
        self.root.deiconify()
        self.root.update()
        self.tree.yview_moveto(.5)
        before_index = round(self.tree.yview()[0] * len(rows))
        self.assertGreater(before_index, 25)
        top_key = self.tree.get_children()[before_index]

        self.panel._sync_rows(rows[25:])

        visible = self.tree.get_children()
        after_index = round(self.tree.yview()[0] * len(visible))
        self.assertEqual(visible[after_index], top_key)

    def test_non_table_metadata_is_refreshed_without_grid_mutation(self):
        rows = self.rows(1)
        self.panel._sync_rows(rows)
        changed = [dict(rows[0], intro="Updated synopsis from latest scan")]
        with patch.object(self.tree, "item", wraps=self.tree.item) as item:
            self.panel._sync_rows(changed)
        self.assertFalse([call for call in item.call_args_list if call.kwargs])
        self.assertEqual(self.panel.records[rows[0]["series_id"]]["intro"], changed[0]["intro"])

    def test_library_cell_updates_are_not_lost_by_later_view_reconciliation(self):
        row = dict(self.rows(1)[0], download_remark="Previous remark", movie_channel="Previous channel")
        key = row["series_id"]
        self.panel._sync_rows([dict(row)])
        library_result = dict(marks={}, channels={key: "Updated channel"}, revision="revision-2",
                              warning="", channel_warning="")
        with patch.object(self.panel, "_download_remark", return_value="Updated remark"):
            self.panel._apply_library_refresh(self.panel._view_request, library_result)
        self.assertEqual(self.tree.set(key, "remark"), "Updated remark")
        self.assertEqual(self.tree.set(key, "channel"), "Updated channel")

        self.panel._sync_rows([dict(row)])

        self.assertEqual(self.tree.set(key, "remark"), "Previous remark")
        self.assertEqual(self.tree.set(key, "channel"), "Previous channel")

    def test_unchanged_selected_movie_does_not_redraw_details_but_new_intro_does(self):
        row = self.rows(1)[0]
        self.panel._cover_cache[row["cover_url"]] = Image.new("RGB", (120, 160), "red")
        self.panel._sync_rows([row])
        self.tree.selection_set(row["series_id"])
        self.root.update()
        self.panel.show_selected()
        before_photo = self.panel.cover_photo

        with patch.object(self.panel.intro, "delete", wraps=self.panel.intro.delete) as clear_intro, \
                patch.object(self.panel, "_apply_cover", wraps=self.panel._apply_cover) as apply_cover:
            self.panel._sync_rows([dict(row)])
            self.panel.show_selected()
            self.tree.event_generate("<<TreeviewSelect>>")
            self.root.update()
            clear_intro.assert_not_called()
            apply_cover.assert_not_called()
            self.assertIs(self.panel.cover_photo, before_photo)

            changed = dict(row, intro="A new synopsis is now available")
            self.panel._sync_rows([changed])
            self.panel.show_selected()

        self.assertIn(changed["intro"], self.panel.intro.get("1.0", "end"))
        self.assertEqual(clear_intro.call_count, 1)

    def test_empty_results_clear_selection_and_can_be_refilled(self):
        rows = self.rows()
        self.panel._sync_rows(rows)
        self.tree.selection_set(rows[0]["series_id"])
        self.tree.focus(rows[0]["series_id"])
        self.panel._sync_rows([])
        self.assertEqual(self.tree.get_children(), ())
        self.assertEqual(self.panel.records, {})
        self.assertEqual(self.tree.selection(), ())
        self.assertEqual(self.tree.focus(), "")
        self.panel._sync_rows(rows)
        self.assertEqual(self.tree.get_children(), tuple(row["series_id"] for row in rows))
        self.assertEqual(self.tree.selection(), ())


if __name__ == "__main__":
    unittest.main()
