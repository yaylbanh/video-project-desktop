"""Bounded background views: real Tk responsiveness, coalescing and shutdown."""
import gc
from pathlib import Path
import tempfile
import threading
import time
import tkinter as tk
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from hongguo_daily_ui import HongguoDailyPanel, MODE_DAY
from test_hongguo_recommendations_ui import recommendation, wait_daily_view


class AsyncDailyTests(unittest.TestCase):
    def setUp(self):
        gc.collect()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = tk.Tk()
        self.root.withdraw()
        self.patches = [patch.object(HongguoDailyPanel, "_check_hg"),
                        patch.object(HongguoDailyPanel, "_schedule_auto"),
                        patch.object(HongguoDailyPanel, "_fetch_cover"),
                        patch("hongguo_daily_ui.hg.find_hg_exe", return_value=None)]
        for item in self.patches:
            item.start()
        self.panel = HongguoDailyPanel(self.root, Path(self.tmp.name))
        wait_daily_view(self.root, self.panel)

    def tearDown(self):
        self.panel.close()
        if self.panel._view_thread:
            self.panel._view_thread.join(3)
        if self.panel._library_thread:
            self.panel._library_thread.join(3)
        self.panel.destroy()
        self.root.destroy()
        for item in reversed(self.patches):
            item.stop()
        self.tmp.cleanup()

    @staticmethod
    def result(request):
        row = dict(recommendation(), title=request["query"])
        return dict(request=request, rows=[row], head=request["query"], genres=[], counts={},
                    scan={}, days=None, marks={}, channels={row["series_id"]: ""},
                    revision=None, warning="", channel_warning="")

    def test_blocked_load_does_not_block_tk_and_only_latest_pending_filter_runs(self):
        entered, release = threading.Event(), threading.Event()
        calls, painted = [], []
        main_thread = threading.get_ident()
        original_apply = self.panel._apply_view
        def load(store, request):
            self.assertNotEqual(threading.get_ident(), main_thread)
            calls.append(request["query"])
            if request["query"] == "old":
                entered.set()
                self.assertTrue(release.wait(3))
            return dict(self.result(request), backfill_pending=request["query"] == "old")
        def apply(sequence, result, error=None):
            self.assertEqual(threading.get_ident(), main_thread)
            if sequence == self.panel._view_request and result:
                painted.append(result["request"]["query"])
            return original_apply(sequence, result, error)
        with patch.object(HongguoDailyPanel, "_load_view", side_effect=load), \
                patch.object(self.panel, "_apply_view", side_effect=apply):
            try:
                self.panel.query_var.set("old")
                start = time.perf_counter()
                self.panel.refresh()
                self.assertLess(time.perf_counter()-start, .15)
                self.assertTrue(entered.wait(1))
                tick = []
                self.root.after(1, lambda: tick.append(True))
                self.panel.query_var.set("discard")
                self.panel.refresh()
                self.panel.query_var.set("latest")
                self.panel.refresh()
                self.root.update()
                time.sleep(.01)
                self.root.update()
                self.assertTrue(tick)
            finally:
                release.set()
            wait_daily_view(self.root, self.panel)
        self.assertEqual(calls, ["old", "latest"])
        self.assertEqual(painted, ["latest"])
        self.assertEqual(next(iter(self.panel.records.values()))["title"], "latest")

    def test_close_discards_pending_work_and_never_applies_late_result(self):
        entered, release = threading.Event(), threading.Event()
        calls = []
        def load(store, request):
            calls.append(request["query"])
            entered.set()
            release.wait(3)
            return dict(self.result(request), backfill_pending=True)
        with patch.object(HongguoDailyPanel, "_load_view", side_effect=load):
            self.panel.query_var.set("active")
            self.panel.refresh()
            self.assertTrue(entered.wait(1))
            self.panel.query_var.set("pending")
            self.panel.refresh()
            self.panel.close()
            release.set()
            self.panel._view_thread.join(2)
        self.assertEqual(calls, ["active"])
        self.assertFalse(self.panel._view_state["running"])
        with patch.object(self.panel.tree, "insert") as insert:
            self.panel._apply_view(self.panel._view_request, self.result({"query": "late"}))
        insert.assert_not_called()

    def test_distinct_measurement_times_continue_automatically_while_tk_stays_responsive(self):
        now = datetime.now(timezone.utc).replace(microsecond=0)
        premiere = now-timedelta(hours=3)
        ids = [str(7700000000000000000+n) for n in range(1, 29)]
        self.panel.store.save_app([{"series_id": sid, "title": f"Phim {n} mùa đầu",
            "content_type": "comic-drama", "visible_at": premiere.isoformat(), "episode_count": 100,
            "width": 1920, "height": 1080, "tags": []} for n, sid in enumerate(ids)])
        self.panel.store.record_metric_observations([{"series_id": sid, "collects": 600} for sid in ids],
            observed_at=now, observation_times={sid: now-timedelta(seconds=n) for n, sid in enumerate(ids, 1)})
        self.panel.mode_var.set(MODE_DAY)
        self.panel.day_var.set(premiere.astimezone().strftime("%d/%m/%Y"))
        entered, release = threading.Event(), threading.Event()
        load = HongguoDailyPanel._load_view
        calls = []
        main_thread = threading.get_ident()
        def bounded_load(store, request):
            self.assertNotEqual(threading.get_ident(), main_thread)
            calls.append(request)
            if len(calls) == 2:
                entered.set()
                self.assertTrue(release.wait(4))
            return load(store, request)
        with patch.object(HongguoDailyPanel, "_load_view", side_effect=bounded_load):
            try:
                self.panel.refresh()
                self.assertTrue(entered.wait(2))
                tick = []
                self.root.after(1, lambda: tick.append(True))
                deadline = time.monotonic()+2
                while len(self.panel.records) != len(ids) and time.monotonic() < deadline:
                    self.root.update()
                    time.sleep(.01)
                self.assertTrue(tick)
                self.assertEqual(set(self.panel.records), set(ids))
                self.assertTrue(self.panel._view_loading)
                self.assertEqual(sum(row["recommendation_score"] is not None for row in self.panel.records.values()), 12)
            finally:
                release.set()
            wait_daily_view(self.root, self.panel)
        self.assertEqual(len(calls), 3)
        self.assertEqual(set(self.panel.records), set(ids))
        self.assertTrue(all(row["recommendation_score"] is not None for row in self.panel.records.values()))

    def test_failed_view_keeps_previous_rows_and_sorting_does_not_requery(self):
        with patch.object(HongguoDailyPanel, "_load_view", side_effect=lambda store, request: self.result(request)):
            self.panel.query_var.set("saved rows")
            self.panel.refresh()
            wait_daily_view(self.root, self.panel)
        keys = self.panel.tree.get_children()
        with patch.object(HongguoDailyPanel, "_load_view", side_effect=OSError("fixture busy")), \
                patch("hongguo_daily_ui.logging.exception"):
            self.panel.refresh()
            wait_daily_view(self.root, self.panel)
        self.assertEqual(self.panel.tree.get_children(), keys)
        self.assertIn("giữ bảng lần trước", self.panel.status_var.get())
        with patch.object(self.panel, "_queue_view") as queue_view:
            self.panel.sort_by("title")
        queue_view.assert_not_called()


if __name__ == "__main__":
    unittest.main()
