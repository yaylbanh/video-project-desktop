import gc
import threading
import time
import tkinter as tk
import unittest
from unittest.mock import Mock

from hongguo_source_update_ui import SourceUpdateBar


class SourceUpdateBarTests(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()
        self.state = {"version": "8.3", "auto_enabled": True, "previous_version": None}
        self.updater = Mock()
        self.updater.status.side_effect = lambda: dict(self.state)
        self.updater.check.return_value = {"available": False, "version": "8.3"}
        self.updater.due.return_value = True
        self.probe = Mock(return_value="7710253370904169534")
        self.bar = SourceUpdateBar(self.root, "unused-test-directory", self.probe, updater=self.updater)
        self.release = threading.Event()

    def tearDown(self):
        self.release.set()
        self.bar.close()
        self.root.destroy()
        gc.collect()

    def wait(self, condition):
        deadline = time.monotonic() + 3
        while not condition() and time.monotonic() < deadline:
            self.root.update()
            time.sleep(.01)
        self.assertTrue(condition())

    def test_manual_current_release_does_not_reinstall_or_claim_update(self):
        self.bar.update_now()
        self.wait(lambda: not self.bar.busy)
        self.updater.check.assert_called_once()
        self.assertTrue(self.updater.check.call_args.kwargs["force"])
        self.updater.prepare.assert_not_called()
        self.updater.activate.assert_not_called()
        self.assertIn("mới nhất", self.bar.status_var.get())

    def test_candidate_is_tested_before_activation_without_touching_queue(self):
        self.updater.check.return_value = {"available": True, "version": "8.4"}
        self.updater.prepare.return_value = {"version": "8.4", "tested": True}
        self.updater.activate.return_value = {"version": "8.4", "previous_version": "8.3"}
        self.bar.update_now()
        self.wait(lambda: not self.bar.busy)
        calls = [call[0] for call in self.updater.mock_calls]
        self.assertLess(calls.index("prepare"), calls.index("activate"))
        self.assertEqual(self.updater.prepare.call_args.kwargs["probe_vid"], self.probe.return_value)
        self.updater.activate.assert_called_once_with({"version": "8.4", "tested": True}, cancel=self.bar._cancel)
        self.assertIn("Đã cập nhật", self.bar.status_var.get())
        self.assertEqual(str(self.bar.rollback_button["state"]), "normal")

    def test_no_movie_only_checks_and_does_not_activate(self):
        self.probe.return_value = None
        self.updater.check.return_value = {"available": True}
        self.bar.update_now()
        self.wait(lambda: not self.bar.busy)
        self.updater.prepare.assert_not_called()
        self.updater.activate.assert_not_called()
        self.assertIn("Thêm phim", self.bar.status_var.get())

    def test_failed_candidate_keeps_old_source_and_sanitizes_exception(self):
        self.updater.check.return_value = {"available": True}
        self.updater.prepare.side_effect = RuntimeError("https://private.invalid/?secret=token")
        self.bar.update_now()
        self.wait(lambda: not self.bar.busy)
        self.updater.activate.assert_not_called()
        self.assertIn("giữ bản", self.bar.status_var.get())
        self.assertNotIn("secret", self.bar.status_var.get())

    def test_auto_disabled_or_no_film_does_not_make_network_check(self):
        self.bar.auto_var.set(False)
        self.bar._auto_tick()
        self.updater.check.assert_not_called()
        self.bar.auto_var.set(True)
        self.probe.return_value = None
        self.bar._auto_tick()
        self.updater.check.assert_not_called()

    def test_auto_check_respects_rollback_suppression(self):
        self.bar._auto_tick()
        self.wait(lambda: not self.bar.busy)
        self.assertFalse(self.updater.check.call_args.kwargs["force"])
        self.updater.due.assert_called_once_with(interval_hours=6)

    def test_close_cancels_pending_check_without_activating_or_touching_tk(self):
        started = threading.Event()
        done = threading.Event()
        owner = threading.get_ident()
        def check(**kwargs):
            self.assertNotEqual(threading.get_ident(), owner)
            started.set()
            self.release.wait(2)
            kwargs["progress"]("ignored-after-close")
            done.set()
            return {"available": True}
        self.updater.check.side_effect = check
        self.bar.update_now()
        self.assertTrue(started.wait(1))
        self.bar.close()
        self.release.set()
        self.assertTrue(done.wait(1))
        self.updater.prepare.assert_not_called()
        self.updater.activate.assert_not_called()
        self.assertTrue(self.bar._cancel.is_set())

    def test_rollback_shows_actual_previous_state(self):
        self.updater.rollback.return_value = {"version": "8.2", "auto_enabled": True}
        self.bar.rollback()
        self.wait(lambda: not self.bar.busy)
        self.updater.rollback.assert_called_once()
        self.updater.prepare.assert_not_called()
        self.assertIn("quay lại", self.bar.status_var.get())


if __name__ == "__main__":
    unittest.main()
