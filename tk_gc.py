"""Collect Tk object cycles on the GUI thread, never inside a worker lock."""
from __future__ import annotations

import gc
import threading
import tkinter as tk


class TkGarbageCollector:
    """Own cyclic GC for the lifetime of this GUI process.

    Tk variables/images can survive in unreachable callback cycles. Automatic
    GC may finalize them in a worker that happens to allocate, and their Tk
    finalizers then wait for the GUI thread. If that thread needs the worker's
    lock, both threads deadlock. Reference counting remains enabled; only cycle
    collection is moved to regular, lock-free GUI event callbacks.
    """

    def __init__(self, root, *, interval_ms=1000):
        if threading.current_thread() is not threading.main_thread():
            raise RuntimeError("Tk garbage collection must start on the GUI main thread.")
        if type(interval_ms) is not int or interval_ms <= 0:
            raise ValueError("The collection interval must be a positive integer.")
        self._root = root
        self._interval_ms = interval_ms
        self._ticks = 0
        self._job = None
        self._stopped = False
        # Install before constructing panels or starting any of their workers.
        gc.disable()
        self._job = root.after(interval_ms, self._collect)

    def _collect(self):
        self._job = None
        if self._stopped:
            return
        self._ticks += 1
        # Young cycles are cheap to collect frequently. Periodically include
        # older generations so long-lived dialogs do not accumulate forever.
        generation = 2 if self._ticks % 30 == 0 else 1 if self._ticks % 5 == 0 else 0
        try:
            gc.collect(generation)
        finally:
            if not self._stopped:
                self._job = self._root.after(self._interval_ms, self._collect)

    def stop(self):
        """Stop scheduling without re-enabling unsafe GC during worker teardown."""
        self._stopped = True
        if self._job is not None:
            try:
                self._root.after_cancel(self._job)
            except tk.TclError:
                pass  # The root may already have been destroyed.
            self._job = None
        # Workers can outlive root.destroy(). Leave automatic GC disabled for
        # this process; interpreter shutdown performs the final collection.
