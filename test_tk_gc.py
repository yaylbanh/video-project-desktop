"""Regression for Tk finalizers running under a background library lock."""
import gc
from pathlib import Path
import subprocess
import sys
import textwrap
import unittest
from unittest.mock import Mock, patch

from tk_gc import TkGarbageCollector


class TkGarbageCollectorTests(unittest.TestCase):
    def test_generations_are_bounded_and_stop_does_not_enable_background_gc(self):
        was_enabled = gc.isenabled()
        self.addCleanup(gc.enable if was_enabled else gc.disable)
        root = Mock()
        collector = TkGarbageCollector(root)
        self.addCleanup(collector.stop)
        self.assertFalse(gc.isenabled())
        with patch("tk_gc.gc.collect") as collect:
            for _ in range(30):
                collector._collect()
            self.assertEqual([call.args[0] for call in collect.call_args_list],
                             [2 if tick % 30 == 0 else 1 if tick % 5 == 0 else 0
                              for tick in range(1, 31)])
            collector.stop()
            root.after_cancel.assert_called_once()
            count = root.after.call_count
            collector._collect()
            self.assertEqual(root.after.call_count, count)
            self.assertEqual(collect.call_count, 30)
        self.assertFalse(gc.isenabled())

    def test_real_tk_cycle_is_finalized_on_main_thread_after_worker_allocations(self):
        # Run outside the test runner: a regression would otherwise deadlock
        # the whole suite while Tk and the library lock wait for each other.
        script = textwrap.dedent("""
            import gc
            import threading
            import time
            import tkinter as tk
            import weakref
            from tk_gc import TkGarbageCollector

            root = tk.Tk()
            root.withdraw()
            collector = TkGarbageCollector(root, interval_ms=5)
            owner = threading.get_ident()
            finalized = []
            lock = threading.Lock()
            allocated = threading.Event()

            class ObservedVariable(tk.StringVar):
                def __del__(self):
                    finalized.append(threading.get_ident())
                    super().__del__()

            def abandon_variable():
                variable = ObservedVariable(master=root, value="deadlock regression")
                variable.cycle = [variable]
                return weakref.ref(variable)

            reference = abandon_variable()
            gc.set_threshold(5, 1, 1)

            def read_library():
                with lock:
                    # Allocating snapshot rows used to trigger the dead Tk
                    # variable's finalizer here, while this lock was held.
                    rows = [{"key": [index]} for index in range(20000)]
                    allocated.set()

            worker = threading.Thread(target=read_library, daemon=True)
            worker.start()
            assert allocated.wait(3), "worker blocked in automatic Tk finalization"
            worker.join(3)
            assert not worker.is_alive()
            assert finalized == [], finalized
            ticks = []

            def refresh_cards():
                with lock:
                    ticks.append(True)

            root.after(0, refresh_cards)
            deadline = time.monotonic() + 3
            while (reference() is not None or not ticks) and time.monotonic() < deadline:
                root.update()
                time.sleep(0.005)
            assert reference() is None, "scheduled collection did not reclaim the Tk cycle"
            assert finalized == [owner], finalized
            assert ticks, "GUI callback did not run"
            collector.stop()
            root.destroy()
            assert not gc.isenabled(), "shutdown re-enabled GC with possible live workers"
            print("Tk cycle finalized on GUI thread; worker and GUI both completed")
        """)
        result = subprocess.run([sys.executable, "-c", script],
                                cwd=Path(__file__).resolve().parent,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Tk cycle finalized on GUI thread", result.stdout)


if __name__ == "__main__":
    unittest.main()
