"""Small asynchronous source updater bar; all Tk work stays on its owner thread."""
from __future__ import annotations

import queue
import threading
import tkinter as tk
from tkinter import ttk

from hongguo_download_source import PlaybackClient


class SourceUpdateBar(ttk.Frame):
    def __init__(self, parent, data_dir, probe_episode, *, updater=None):
        super().__init__(parent, style="Panel.TFrame")
        if updater is None:
            from hongguo_source_update import SourceUpdater
            updater = SourceUpdater(data_dir=data_dir, base_runtime=PlaybackClient.runtime_dir())
        self.updater = updater
        self.probe_episode = probe_episode
        self._closed = self._busy = False
        self._cancel = threading.Event()
        self._events = queue.Queue()
        self._poll_job = self._auto_job = None
        self.status_var = tk.StringVar(value="")
        self.auto_var = tk.BooleanVar(value=True)
        self.update_button = ttk.Button(self, text="Cập nhật nguồn", command=self.update_now)
        self.update_button.pack(side="left")
        self.rollback_button = ttk.Button(self, text="Quay lại nguồn trước", command=self.rollback)
        self.rollback_button.pack(side="left", padx=(6, 0))
        self.auto_check = ttk.Checkbutton(self, text="Tự cập nhật mỗi 6 giờ", variable=self.auto_var,
                                          command=self._set_auto)
        self.auto_check.pack(side="left", padx=8)
        ttk.Label(self, textvariable=self.status_var, style="Sub.TLabel", wraplength=650).pack(side="left", fill="x", expand=True)
        self._show_state(self.updater.status())
        self._poll_job = self.after(150, self._poll)
        self._auto_job = self.after(30000, self._auto_tick)
        self.bind("<Destroy>", self._destroyed, add=True)

    @property
    def busy(self):
        return self._busy

    def _show_state(self, state, message=None):
        self.auto_var.set(state.get("auto_enabled", True))
        version = state.get("version") or state.get("tag") or "đi kèm ứng dụng"
        detail = message or state.get("message")
        self.status_var.set(f"Nguồn {version}" + (f" · {detail}" if detail else ""))
        self.update_button.configure(state="disabled" if self._busy else "normal")
        self.rollback_button.configure(state="normal" if not self._busy and state.get("previous_version") else "disabled")
        self.auto_check.configure(state="disabled" if self._busy else "normal")

    def _set_auto(self):
        if self._closed or self._busy:
            return
        try:
            self.updater.set_auto_enabled(bool(self.auto_var.get()))
        except Exception:
            self.status_var.set("Chưa lưu được lựa chọn tự cập nhật nguồn.")
            self.auto_var.set(self.updater.status().get("auto_enabled", True))

    def _auto_tick(self):
        self._auto_job = None
        if self._closed:
            return
        # A film from the user's queue supplies the health check. Do not request
        # an unrelated film or activate an untested candidate in an empty queue.
        try:
            if not self._busy and self.auto_var.get() and self.probe_episode() and self.updater.due(interval_hours=6):
                self.update_now(automatic=True)
        except Exception:
            self.status_var.set("Chưa kiểm tra được cập nhật nguồn; vẫn giữ bản đang dùng.")
        self._auto_job = self.after(60000, self._auto_tick)

    def update_now(self, *, automatic=False):
        if self._closed or self._busy:
            return
        probe = self.probe_episode()
        self._launch("update", probe, automatic)

    def rollback(self):
        if self._closed or self._busy:
            return
        self._launch("rollback", None, False)

    def _launch(self, action, probe, automatic):
        self._busy = True
        self.update_button.configure(state="disabled")
        self.rollback_button.configure(state="disabled")
        self.auto_check.configure(state="disabled")
        self.status_var.set("Đang kiểm tra bản nguồn mới…" if action == "update" else "Đang quay lại nguồn trước…")
        updater, events, cancel = self.updater, self._events, self._cancel
        eligible_probe = self.probe_episode  # Queue callback only; never a Tk call.

        def work():
            def progress(message):
                if not cancel.is_set():
                    events.put(("progress", str(message)[:400]))
            try:
                if action == "rollback":
                    state = updater.rollback()
                    message = "Đã quay lại nguồn trước; áp dụng từ lượt lấy nguồn tiếp theo."
                else:
                    release = updater.check(force=not automatic, cancel=cancel, progress=progress)
                    if cancel.is_set():
                        return
                    if not release.get("available"):
                        state = updater.status()
                        message = release.get("message") or "Đang dùng bản nguồn tương thích mới nhất."
                    elif not (probe := eligible_probe()):
                        state = updater.status()
                        message = "Có bản nguồn mới. Thêm phim hoặc chờ nguồn sẵn sàng để thử trước khi áp dụng."
                    else:
                        candidate = updater.prepare(release, probe_vid=probe, cancel=cancel, progress=progress,
                                                    can_probe=lambda: bool(eligible_probe()))
                        if cancel.is_set():
                            return
                        state = updater.activate(candidate, cancel=cancel)
                        message = "Đã cập nhật nguồn và thử thành công; áp dụng từ lượt lấy nguồn tiếp theo."
                if not cancel.is_set():
                    events.put(("done", (state, message)))
            except Exception as error:
                if not cancel.is_set():
                    # Backend public messages are deliberately sanitized. Never
                    # display exception URLs, traceback details or SDK material.
                    message = getattr(error, "public_message", None)
                    events.put(("error", message or "Chưa cập nhật được nguồn; vẫn giữ bản đang dùng. Thử lại sau."))

        threading.Thread(target=work, daemon=True, name="HongguoSourceUpdate").start()

    def _poll(self):
        self._poll_job = None
        if self._closed:
            return
        try:
            for _ in range(40):
                kind, payload = self._events.get_nowait()
                if kind == "progress":
                    self.status_var.set(payload)
                elif kind == "done":
                    self._busy = False
                    self._show_state(*payload)
                elif kind == "error":
                    self._busy = False
                    self._show_state(self.updater.status(), str(payload)[:400])
        except queue.Empty:
            pass
        self._poll_job = self.after(150 if self._busy else 1000, self._poll)

    def close(self):
        if self._closed:
            return
        self._closed = True
        self._cancel.set()
        for name in ("_poll_job", "_auto_job"):
            job = getattr(self, name)
            if job is not None:
                try:
                    self.after_cancel(job)
                except tk.TclError:
                    pass
                setattr(self, name, None)

    def _destroyed(self, event):
        if event.widget is self:
            self.close()
