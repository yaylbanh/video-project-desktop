"""Shared editable movie-channel picker; stores only on explicit Save."""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk
import re

import hongguo_download_library as library


class MovieChannelEditor(ttk.Frame):
    def __init__(self, parent, data_dir, *, series_id="", title="", folder="", on_saved=None):
        super().__init__(parent)
        self.data_dir, self.on_saved = data_dir, on_saved
        self.value = tk.StringVar(self)
        self.status = tk.StringVar(self)
        self._identity = None
        self._dirty = self._setting = False
        self._read_error = False
        ttk.Label(self, text="Kênh:").pack(side="left", padx=(0, 5))
        self.combo = ttk.Combobox(self, textvariable=self.value, width=18,
                                 values=("", *getattr(library, "CHANNEL_PRESETS", ("Truong", "Cáo", "Thùy", "Phúc"))))
        self.combo.pack(side="left")
        self.save_button = ttk.Button(self, text="Lưu", width=6, command=self.save)
        self.save_button.pack(side="left", padx=(5, 8))
        self.status_label = ttk.Label(self, textvariable=self.status, wraplength=420)
        self.status_label.pack(side="left", fill="x", expand=True)
        self.status_label.bind("<Configure>", lambda event:
                               self.status_label.configure(wraplength=max(80, event.width)))
        self.value.trace_add("write", self._edited)
        self.combo.bind("<Return>", lambda _event: self.save())
        self.set_movie(series_id=series_id, title=title, folder=folder)

    def _edited(self, *_args):
        if not self._setting:
            self._dirty = True
            self.status.set("Chưa lưu")

    def _set_value(self, value):
        self._setting = True
        try:
            self.value.set(value)
        finally:
            self._setting = False

    def set_movie(self, *, series_id="", title="", folder=""):
        identity = tuple(str(value or "") for value in (series_id, title, folder))
        if identity == self._identity:
            return
        previous = self._identity
        self._identity = identity
        # A download acquiring its destination is still the same edited movie.
        same_movie = bool(previous and identity[:2] == previous[:2] and any(identity[:2]))
        if not same_movie:
            self._dirty = False
            self._set_value("")
            self.status.set("")
        invalid_sid = bool(identity[0] and not re.fullmatch(r"\d{8,24}", identity[0]))
        enabled = any(identity) and not invalid_sid
        self.combo.configure(state="normal" if enabled else "disabled")
        self.save_button.configure(state="normal" if enabled else "disabled")
        if enabled:
            self.refresh()
        elif invalid_sid:
            self.status.set("Mã phim chưa hợp lệ để lưu kênh.")

    def refresh(self):
        if not self._identity or not any(self._identity):
            return
        if self._identity[0] and not re.fullmatch(r"\d{8,24}", self._identity[0]):
            return
        try:
            choices = library.channel_choices(self.data_dir)
            self.combo.configure(values=("", *choices))
            if not self._dirty:
                sid, title, folder = self._identity
                self._set_value(library.get_movie_channel(self.data_dir, series_id=sid, title=title, folder=folder))
                self.status.set("")
            self._read_error = False
            return True
        except Exception as exc:
            self._read_error = True
            self.status.set(f"Chưa đọc được kênh: {exc}")
            return False

    def save(self):
        if not self._identity or not any(self._identity):
            return
        if self._identity[0] and not re.fullmatch(r"\d{8,24}", self._identity[0]):
            return
        sid, title, folder = self._identity
        try:
            saved = library.set_movie_channel(self.data_dir, self.value.get(), series_id=sid,
                                             title=title, folder=folder)
        except Exception as exc:
            self.status.set(f"Chưa lưu được kênh: {exc}")
            return
        self._set_value(saved)
        self._dirty = False
        self.refresh()
        if self.on_saved:
            self.on_saved(saved)
        self.status.set("Đã lưu" if saved else "Đã bỏ kênh")


def edit_movie_channel(parent, data_dir, *, series_id="", title="", folder="", on_saved=None):
    """Open an explicit-save dialog; on_saved receives the saved channel string."""
    window = tk.Toplevel(parent)
    window.title("Chọn kênh cho phim")
    window.transient(parent.winfo_toplevel())
    window.geometry("560x210")
    window.minsize(480, 190)
    body = ttk.Frame(window, padding=14)
    body.pack(fill="both", expand=True)
    ttk.Label(body, text=title or "Phim đã chọn", wraplength=510).pack(anchor="w", pady=(0, 10))

    def saved(value):
        window.destroy()
        if on_saved:
            on_saved(value)

    editor = MovieChannelEditor(body, data_dir, series_id=series_id, title=title, folder=folder, on_saved=saved)
    editor.pack(fill="x")
    ttk.Label(body, text="Có thể nhập kênh riêng. Để trống rồi Lưu để bỏ kênh.",
              wraplength=510).pack(anchor="w", pady=(10, 0))
    ttk.Button(body, text="Hủy", command=window.destroy).pack(anchor="e", pady=(10, 0))
    window.channel_editor = editor
    window.bind("<Escape>", lambda _event: window.destroy())
    window.grab_set()
    editor.combo.focus_set()
    return window


def choose_download_channel(parent, data_dir, *, series_id, title, initial_channel=None,
                            action="Tải phim", on_confirm, on_closed=None):
    """Read-only until explicit confirmation; the caller saves and enqueues.

    on_confirm(channel) must return normally on success or raise on failure.
    Cancel and window close never call it. No serial is reserved for preview.
    """
    window = tk.Toplevel(parent)
    window.title("Chọn kênh trước khi tải")
    window.transient(parent.winfo_toplevel())
    window.geometry("580x280")
    window.minsize(500, 260)
    body = ttk.Frame(window, padding=14)
    body.pack(fill="both", expand=True)
    ttk.Label(body, text=title, wraplength=540).pack(anchor="w", pady=(0, 12))
    value, status, preview = tk.StringVar(window), tk.StringVar(window), tk.StringVar(window)
    choices = list(getattr(library, "CHANNEL_PRESETS", ("Truong", "Cáo", "Thùy", "Phúc")))
    try:
        choices = library.channel_choices(data_dir)
        initial = (library.get_movie_channel(data_dir, series_id=series_id, title=title)
                   if initial_channel is None else initial_channel)
        value.set(initial)
    except Exception as exc:
        value.set(initial_channel or "")
        status.set(f"Chưa đọc được kênh đã lưu: {exc}")
    row = ttk.Frame(body)
    row.pack(fill="x")
    ttk.Label(row, text="Kênh:").pack(side="left", padx=(0, 8))
    combo = ttk.Combobox(row, textvariable=value, values=("", *choices), width=28)
    combo.pack(side="left", fill="x", expand=True)
    ttk.Label(body, text="Có thể nhập kênh riêng. Không chọn kênh: giữ tên thư mục bình thường.",
              wraplength=540).pack(anchor="w", pady=(8, 6))
    ttk.Label(body, textvariable=preview, wraplength=540).pack(anchor="w")
    ttk.Label(body, textvariable=status, wraplength=540).pack(anchor="w", pady=(6, 0))
    buttons = ttk.Frame(body)
    buttons.pack(side="bottom", fill="x", pady=(10, 0))
    state = {"submitting": False, "finished": False, "closed": False}

    def update_preview(*_args):
        channel = value.get().strip()
        try:
            formatter = getattr(library, "download_folder_name", None)
            name = ("[STT]" + formatter("1.1", title, channel)[len("1.1"):]
                    if formatter else "[STT] " + title + (" - " + channel if channel else ""))
            preview.set("Thư mục mới: " + name)
        except Exception:
            preview.set("Tên thư mục sẽ được kiểm tra khi xác nhận.")

    def confirm():
        if state["submitting"] or state["finished"] or state["closed"]:
            return
        state["submitting"] = True
        confirm_button.configure(state="disabled")
        try:
            on_confirm(value.get())
        except Exception as exc:
            status.set(f"Chưa thêm vào hàng đợi: {exc}")
            state["submitting"] = False
            confirm_button.configure(state="normal")
            return
        state["finished"] = True
        window.destroy()

    confirm_button = ttk.Button(buttons, text=action, style="Primary.TButton", command=confirm)
    confirm_button.pack(side="right")
    ttk.Button(buttons, text="Hủy", command=window.destroy).pack(side="right", padx=(0, 8))

    def closed(event):
        if event.widget is window and not state["closed"]:
            state["closed"] = True
            if on_closed:
                on_closed()

    value.trace_add("write", update_preview)
    update_preview()
    window.channel_value, window.channel_status = value, status
    window.channel_preview, window.confirm_button = preview, confirm_button
    window.channel_combo = combo
    window.bind("<Destroy>", closed, add=True)
    window.bind("<Escape>", lambda _event: window.destroy())
    combo.bind("<Return>", lambda _event: confirm())
    window.grab_set()
    combo.focus_set()
    return window
