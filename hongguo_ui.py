from __future__ import annotations

import io
import logging
import queue
import threading
import urllib.request
import webbrowser
from datetime import datetime
from pathlib import Path

import tkinter as tk
from tkinter import messagebox, ttk

from PIL import Image, ImageOps, ImageTk

from hongguo_monitor import MovieStore
from hongguo_windows import configure_schedule, show_notification

# The one full scan: catalogue, episodes/seasons, hot list and new releases.
SCAN_ALL_TEXT = "🔄 Quét tất cả"


def display_time(value: str | None) -> str:
    if not value:
        return "Chưa dò"
    try:
        return datetime.fromisoformat(value).astimezone().strftime("%d/%m/%Y %H:%M")
    except ValueError:
        return value


def format_agent_usage(usage: dict) -> str:
    if not isinstance(usage, dict) or not usage.get("available"):
        return "Chưa đọc được hạn mức gói ChatGPT; bấm Kiểm tra ChatGPT để cập nhật."
    descriptions = []
    for window in usage.get("windows", []):
        minutes = window.get("window_minutes")
        remaining = window.get("remaining_percent")
        if remaining is None or not minutes:
            continue
        period = f"{minutes // 1440} ngày" if minutes % 1440 == 0 else f"{minutes / 60:g} giờ"
        text = f"Còn {remaining:g}% / {period}"
        if window.get("resets_at"):
            reset = datetime.fromtimestamp(window["resets_at"]).astimezone().strftime("%d/%m %H:%M")
            text += f" · đặt lại {reset}"
        descriptions.append(text)
    return "Hạn mức gói ChatGPT: " + "; ".join(descriptions) if descriptions else "Đã đăng nhập ChatGPT; tài khoản chưa trả về hạn mức cụ thể."


class HongguoPanel(ttk.Frame):
    """A Tk panel; all network and Windows operations run outside the UI thread."""

    def __init__(self, parent: tk.Widget, app_dir: Path, library_root=None) -> None:
        super().__init__(parent, style="Panel.TFrame", padding=12)
        self.app_dir = app_dir
        self.library_root = library_root
        self.store = MovieStore(app_dir / "data" / "hongguo")
        self.events: queue.Queue = queue.Queue()
        self.busy = False
        self.movies: dict[str, dict] = {}
        self.cover_photo: ImageTk.PhotoImage | None = None
        self.selected_id: str | None = None
        self._selected_record: dict | None = None
        self.notification_view = False
        self.last_scan_text = ""
        settings = self.store.settings()
        self.enabled_var = tk.BooleanVar(value=settings["enabled"])
        self.category_vars = {kind: tk.BooleanVar(value=kind in settings.get("content_types", ["real-drama"]))
                              for kind in ("real-drama", "comic-drama", "ai-drama")}
        self.deep_search_var = tk.BooleanVar(value=settings.get("deep_search", False))
        self.agent_enabled_var = tk.BooleanVar(value=settings.get("agent_enabled", False))
        self.agent_batch_var = tk.StringVar(value=str(settings.get("agent_batch_size", 12)))
        self.agent_min_remaining_var = tk.StringVar(value=str(settings.get("agent_min_remaining_percent", 20)))
        self.agent_usage_var = tk.StringVar(value="Dùng gói ChatGPT đang đăng nhập. Bấm Kiểm tra ChatGPT để xem hạn mức.")
        self.time_one = tk.StringVar(value=settings["times"][0])
        self.time_two = tk.StringVar(value=settings["times"][1])
        self.query_var = tk.StringVar()
        self.only_new_var = tk.BooleanVar(value=True)
        self.summary_var = tk.StringVar()
        self.status_var = tk.StringVar(value="Sẵn sàng.")
        self.title_var = tk.StringVar(value="Chọn một bộ phim để xem chi tiết.")
        self.info_var = tk.StringVar()
        self._build()
        self.refresh()
        self.after(150, self._poll)
        self.after(10000, self._refresh_periodically)

    def _build(self) -> None:
        ttk.Label(self, text="Phim mới trên nguồn · Hongguo", style="Section.TLabel").pack(anchor="w")
        ttk.Label(
            self, text="Báo bộ mới xuất hiện trong danh mục theo dõi. Lần dò đầu lưu danh sách ban đầu.",
            style="Sub.TLabel", wraplength=1100,
        ).pack(anchor="w", pady=(4, 10))

        categories = ttk.Frame(self, style="Panel.TFrame")
        categories.pack(fill="x", pady=(0, 8))
        ttk.Label(categories, text="Phạm vi dò:", style="Sub.TLabel").pack(side="left", padx=(0, 10))
        for kind, label in (("real-drama", "Người đóng"), ("comic-drama", "Hoạt hình"), ("ai-drama", "Phim AI")):
            ttk.Checkbutton(categories, text=label, variable=self.category_vars[kind]).pack(side="left", padx=(0, 14))
        self.deep_search_check = ttk.Checkbutton(categories, text="Tra theo tên bằng Chrome", variable=self.deep_search_var)
        self.deep_search_check.pack(side="left", padx=(12, 0))

        agent_row = ttk.Frame(self, style="Panel.TFrame")
        agent_row.pack(fill="x", pady=(0, 6))
        ttk.Checkbutton(agent_row, text="Dùng ChatGPT agent", variable=self.agent_enabled_var,
                        command=self._agent_toggle).pack(side="left", padx=(0, 12))
        ttk.Label(agent_row, text="Nhóm / lượt:", style="Sub.TLabel").pack(side="left")
        ttk.Spinbox(agent_row, from_=1, to=30, textvariable=self.agent_batch_var, width=4).pack(side="left", padx=(5, 12))
        ttk.Label(agent_row, text="Giữ ít nhất:", style="Sub.TLabel").pack(side="left")
        ttk.Spinbox(agent_row, from_=5, to=90, textvariable=self.agent_min_remaining_var, width=4).pack(side="left", padx=(5, 3))
        ttk.Label(agent_row, text="% hạn mức", style="Sub.TLabel").pack(side="left")
        self.agent_check_button = ttk.Button(agent_row, text="Kiểm tra ChatGPT", command=self.check_agent)
        self.agent_check_button.pack(side="left", padx=(14, 0))
        ttk.Label(self, textvariable=self.agent_usage_var, style="Sub.TLabel", wraplength=1100).pack(anchor="w", pady=(0, 8))
        self._agent_toggle()

        settings_row = ttk.Frame(self, style="Panel.TFrame")
        settings_row.pack(fill="x")
        ttk.Checkbutton(settings_row, text="Tự dò mỗi ngày", variable=self.enabled_var).pack(side="left", padx=(0, 12))
        ttk.Label(settings_row, text="Lần 1:", style="Sub.TLabel").pack(side="left")
        ttk.Entry(settings_row, textvariable=self.time_one, width=7).pack(side="left", padx=(5, 12))
        ttk.Label(settings_row, text="Lần 2:", style="Sub.TLabel").pack(side="left")
        ttk.Entry(settings_row, textvariable=self.time_two, width=7).pack(side="left", padx=(5, 12))
        ttk.Label(settings_row, text="HH:MM · giờ trên máy", style="Sub.TLabel").pack(side="left")
        self.save_button = ttk.Button(settings_row, text="Lưu cài đặt", command=self.save_schedule)
        self.save_button.pack(side="left", padx=(12, 8))
        self.scan_button = ttk.Button(settings_row, text=SCAN_ALL_TEXT, command=self.scan_now)
        self.scan_button.pack(side="left", padx=(0, 8))
        self.test_button = ttk.Button(settings_row, text="Thử thông báo", command=self.test_notification)
        self.test_button.pack(side="left")

        ttk.Label(self, textvariable=self.summary_var, style="Sub.TLabel", wraplength=1100).pack(anchor="w", pady=(10, 2))
        ttk.Label(self, textvariable=self.status_var, style="Sub.TLabel", wraplength=1100).pack(anchor="w", pady=(0, 10))

        filters = ttk.Frame(self, style="Panel.TFrame")
        filters.pack(fill="x", pady=(0, 8))
        ttk.Checkbutton(filters, text="Chỉ bộ mới chưa xem", variable=self.only_new_var, command=self.refresh).pack(side="left")
        ttk.Label(filters, text="Tìm tên / thể loại:", style="Sub.TLabel").pack(side="left", padx=(16, 6))
        search = ttk.Entry(filters, textvariable=self.query_var, width=30)
        search.pack(side="left")
        search.bind("<KeyRelease>", lambda _e: self.refresh())
        ttk.Button(filters, text="Đánh dấu tất cả đã xem", command=self.mark_seen).pack(side="right")

        split = ttk.Panedwindow(self, orient="horizontal")
        split.pack(fill="both", expand=True)
        left = ttk.Frame(split, style="Panel.TFrame")
        right = ttk.Frame(split, style="Panel.TFrame", padding=(14, 0, 0, 0))
        split.add(left, weight=3)
        split.add(right, weight=2)
        self.tree = ttk.Treeview(
            left, columns=("title", "copy", "episodes", "tags", "seen"), show="headings", selectmode="browse",
            style="Hongguo.Treeview",
        )
        self.tree.heading("title", text="Tên phim")
        self.tree.heading("copy", text="Copy")
        self.tree.heading("episodes", text="Số tập")
        self.tree.heading("tags", text="Thể loại")
        self.tree.heading("seen", text="Phát hiện lúc")
        self.tree.column("title", width=270, minwidth=170)
        self.tree.column("copy", width=42, minwidth=42, stretch=False, anchor="center")
        self.tree.column("episodes", width=60, stretch=False, anchor="center")
        self.tree.column("tags", width=150, minwidth=80)
        self.tree.column("seen", width=135, stretch=False)
        bar = ttk.Scrollbar(left, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        self.tree.pack(fill="both", expand=True)
        self.tree.tag_configure("new", foreground="#be123c")
        self.tree.bind("<<TreeviewSelect>>", self.select_movie)
        self.tree.bind("<Button-1>", self._click_copy_icon)
        self.tree.bind("<Double-1>", self._double_click_movie)

        ttk.Label(right, textvariable=self.title_var, style="Section.TLabel", wraplength=350).pack(anchor="w")
        ttk.Label(right, textvariable=self.info_var, style="Sub.TLabel", wraplength=350).pack(anchor="w", pady=(6, 8))
        self.cover_label = ttk.Label(right, style="Sub.TLabel")
        self.cover_label.pack(anchor="w", pady=(0, 8))
        self.intro = tk.Text(right, height=9, wrap="word", font=("Segoe UI", 10),
                             background="#fffdf8", foreground="#3f3f46", relief="flat", state="disabled")
        self.intro.pack(fill="both", expand=True)
        actions = ttk.Frame(right, style="Panel.TFrame")
        actions.pack(fill="x", pady=(8, 0))
        ttk.Button(actions, text="Mở phim trên Hongguo", command=self.open_movie).pack(side="left")
        ttk.Button(actions, text="Copy tên", command=self.copy_title).pack(side="left", padx=(8, 0))

    def refresh(self) -> None:
        selected = self.selected_id
        records = self.store.list_movies(only_new=self.only_new_var.get(), query=self.query_var.get().strip(),
                                         include_all_types=self.notification_view)
        self.movies = {record["series_id"]: record for record in records}
        self.tree.delete(*self.tree.get_children())
        for record in records:
            self.tree.insert("", "end", iid=record["series_id"], values=(
                ("● " if record["is_new"] else "") + record["title"], "📋", record["episode_count"],
                " · ".join(record["tags"]), display_time(record["first_seen"]),
            ), tags=("new",) if record["is_new"] else ())
        if selected in self.movies:
            self.tree.selection_set(selected)
            self.select_movie()
        else:
            self.selected_id = None
            self._selected_record = None
            self.title_var.set("Chọn một bộ phim để xem chi tiết.")
            self.info_var.set("" if records else "Chưa có bộ mới. Bỏ chọn bộ lọc để xem danh sách đã lưu.")
            self.cover_label.configure(image="", text="")
            self.cover_photo = None
            self._set_intro("")
        meta = self.store.metadata()
        if isinstance(meta.get("agent_usage"), dict):
            self.agent_usage_var.set(format_agent_usage(meta["agent_usage"]))
        config = self.store.settings()
        schedule = "Tự dò: " + ", ".join(config["times"]) if config["enabled"] else "Tự dò đang tắt"
        self.summary_var.set(f"{schedule}  |  Danh mục vừa dò: {meta.get('catalogue_count', meta['movie_count'])} bộ  |  Lần dò thành công: {display_time(meta.get('last_scan'))}")
        if not self.busy:
            agent = meta.get("agent_status", {})
            if isinstance(agent, dict) and agent.get("running"):
                self.status_var.set(f"ChatGPT agent đang tra cứu; đã xử lý {agent.get('checked', 0)}/{agent.get('total', 0)} nhóm phim.")
            elif not config.get("agent_enabled") and config.get("deep_search") and meta.get("search_status", {}).get("running"):
                self.status_var.set(f"Đang tra theo tên: {meta.get('search_checked', 0)}/{meta.get('search_total', 0)} nhóm phim.")
            elif meta.get("last_error"):
                self.status_var.set(f"Lần dò gần nhất gặp lỗi: {meta['last_error']}")
            elif meta.get("last_warning"):
                self.status_var.set(f"Lưu ý từ nguồn: {meta['last_warning']}")
            elif not meta.get("baseline_initialized"):
                self.status_var.set("Bấm Quét tất cả để lưu danh sách ban đầu. Sẽ bắt đầu báo bộ mới từ lần dò tiếp theo.")

    def _set_intro(self, text: str) -> None:
        self.intro.configure(state="normal")
        self.intro.delete("1.0", "end")
        self.intro.insert("1.0", text)
        self.intro.configure(state="disabled")

    def select_movie(self, _event=None) -> None:
        selection = self.tree.selection()
        if not selection:
            return
        record = self.movies.get(selection[0])
        if not record:
            return
        previous = self._selected_record
        if self.selected_id == record["series_id"] and previous == record:
            return
        self.selected_id = record["series_id"]
        self._selected_record = dict(record)
        self.title_var.set(record["title"])
        source_date = display_time(record.get("source_visible_at")) if record.get("source_visible_at") else "Chưa xác định"
        self.info_var.set(f"{record['episode_count']} tập · {' · '.join(record['tags'])}\nMã phim: {record['series_id']}\nHiển thị lần đầu trên nguồn: {source_date}")
        self._set_intro(record["intro"] or "Nguồn chưa có mô tả.")
        if (previous and previous.get("series_id") == record["series_id"]
                and previous.get("cover_url") == record.get("cover_url")):
            return
        self.cover_label.configure(image="", text="Đang tải ảnh…")
        self.cover_photo = None
        threading.Thread(target=self._fetch_cover, args=(record,), daemon=True).start()

    def show_notification(self, series_ids: list[str] | None = None) -> bool:
        self.notification_view = True
        self.only_new_var.set(False)
        self.query_var.set("")
        self.selected_id = None
        self.tree.selection_remove(self.tree.selection())
        self.refresh()
        ids = series_ids or []
        wanted = next((series_id for series_id in ids if series_id in self.movies), None)
        if wanted is None and not ids and self.movies:
            wanted = next(iter(self.movies))
        if wanted is not None:
            self.tree.selection_set(wanted)
            self.tree.focus(wanted)
            self.tree.see(wanted)
            self.select_movie()
            return True
        self.info_var.set("Không tìm thấy kết quả của thông báo này. Danh sách hiện hiển thị mọi bộ đã lưu.")
        return False

    def _fetch_cover(self, record: dict) -> None:
        try:
            url = record.get("cover_url", "")
            if not url.startswith("https://"):
                raise ValueError("Không có ảnh")
            request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(request, timeout=12) as response:
                raw = response.read(4 * 1024 * 1024 + 1)
            if len(raw) > 4 * 1024 * 1024:
                raise ValueError("Ảnh quá lớn")
            with Image.open(io.BytesIO(raw)) as source:
                image = ImageOps.exif_transpose(source).convert("RGB")
                image.thumbnail((155, 190))
            self.events.put(("cover", (record["series_id"], image)))
        except Exception:
            self.events.put(("cover", (record["series_id"], None)))

    def open_movie(self) -> None:
        selection = self.tree.selection()
        if selection and selection[0] in self.movies:
            webbrowser.open(self.movies[selection[0]]["url"])

    def copy_title(self) -> None:
        selection = self.tree.selection()
        if selection:
            self._copy_movie_title(selection[0])

    def _copy_movie_title(self, series_id) -> None:
        title = self.movies.get(series_id, {}).get("title")
        if not isinstance(title, str) or not title.strip():
            return
        try:
            self.clipboard_clear()
            self.clipboard_append(title.strip())
        except tk.TclError:
            self.status_var.set("Chưa copy được tên phim; thử lại.")
            return
        self.status_var.set("Đã copy tên phim: " + title.strip())

    def _copy_icon_row(self, event):
        if self.tree.identify_region(event.x, event.y) != "cell":
            return None
        column = self.tree.identify_column(event.x)
        if self.tree.column(column, "id") != "copy":
            return None
        row = self.tree.identify_row(event.y)
        return row if row in self.movies else None

    def _click_copy_icon(self, event):
        row = self._copy_icon_row(event)
        if row is not None:
            self._copy_movie_title(row)
            return "break"
        return None

    def _double_click_movie(self, event):
        if self._copy_icon_row(event) is not None:
            return "break"
        self.open_movie()

    def mark_seen(self) -> None:
        self.store.mark_all_seen()
        self.refresh()
        self.status_var.set("Đã đánh dấu các bộ mới là đã xem.")

    def _start_job(self, work) -> None:
        if self.busy:
            return
        self.busy = True
        for button in (self.scan_button, self.save_button, self.test_button, self.agent_check_button):
            button.configure(state="disabled")
        def runner():
            try:
                self.events.put(("done", work()))
            except Exception as exc:
                logging.exception("Hongguo operation failed")
                self.events.put(("error", str(exc)))
        threading.Thread(target=runner, daemon=True).start()

    def _agent_toggle(self) -> None:
        if self.agent_enabled_var.get():
            self.deep_search_var.set(False)
            self.deep_search_check.configure(state="disabled")
        else:
            self.deep_search_check.configure(state="normal")

    def _agent_settings(self) -> dict:
        try:
            batch = int(self.agent_batch_var.get())
            reserve = int(self.agent_min_remaining_var.get())
        except ValueError as exc:
            raise ValueError("Số nhóm/lượt và mức hạn mức cần giữ phải là số nguyên.") from exc
        if not 1 <= batch <= 30 or not 5 <= reserve <= 90:
            raise ValueError("Chọn 1–30 nhóm/lượt và giữ lại 5–90% hạn mức.")
        return {"agent_enabled": self.agent_enabled_var.get(), "agent_batch_size": batch,
                "agent_min_remaining_percent": reserve}

    def check_agent(self) -> None:
        self.status_var.set("Đang kiểm tra đăng nhập và hạn mức ChatGPT…")
        def work():
            from hongguo_agent import AgentClient
            client = AgentClient(self.app_dir, cli_path=self.store.settings().get("agent_cli_path"))
            connection = client.check_connection()
            if not connection.get("logged_in") or connection.get("auth_mode") not in {"chatgpt", "chatgptAuthTokens"}:
                raise RuntimeError("Codex chưa đăng nhập bằng ChatGPT. Đăng nhập tài khoản trong Codex trước khi dùng agent.")
            self.store.save_settings({"agent_cli_path": connection["cli_path"]})
            usage = client.usage()
            self.events.put(("agent_usage", usage))
            return "Đã kết nối agent bằng tài khoản ChatGPT. " + format_agent_usage(usage)
        self._start_job(work)

    def scan_now(self, force_search: bool = False) -> None:
        if getattr(self, "local_delete_busy", False):
            self.status_var.set("Đang xóa folder phim; vui lòng chờ hoàn tất trước khi dò lại.")
            return
        self.notification_view = False
        try:
            agent_settings = self._agent_settings()
        except ValueError as exc:
            messagebox.showerror("ChatGPT agent", str(exc), parent=self.winfo_toplevel())
            return
        types = [kind for kind, variable in self.category_vars.items() if variable.get()]
        deep_search = self.deep_search_var.get()
        if not types:
            messagebox.showerror("Hongguo", "Chọn ít nhất một loại phim để dò.", parent=self.winfo_toplevel())
            return
        self.status_var.set("Đang kết nối Hongguo…")
        self.last_scan_text = ""
        def work():
            self.store.save_settings({"content_types": types, "deep_search": deep_search, **agent_settings})
            if self.library_root is not None:
                self.events.put(("progress", "Đang đọc tên và thông tin các bộ trên máy…"))
                self.store.sync_local_library(self.library_root())
            result = self.store.scan(progress=lambda text: self.events.put(("progress", text)), force_search=force_search)
            if result["status"] == "busy":
                return "Một lần dò khác đang chạy. Danh sách sẽ tự cập nhật khi hoàn tất."
            if result.get("updates_count", 0):
                self.events.put(("watch_ready", result["updates_count"]))
            notification_error = ""
            sent = 0
            try:
                sent = self.store.notify_pending(lambda movies: show_notification(self.app_dir, movies))
            except Exception as exc:
                logging.exception("Hongguo toast failed")
                notification_error = f" Chưa gửi được thông báo Windows: {exc}. Danh sách đã lưu để thử lại."
            if result["status"] == "baseline":
                message = f"Đã lưu {result['total']} bộ làm danh sách nguồn ban đầu; có {result.get('updates_count', 0)} cập nhật các bộ đang làm."
            else:
                message = f"Dò xong {result['total']} bộ; thêm {result['new_count']} bộ trên nguồn, {result.get('updates_count', 0)} cập nhật bộ đang làm."
            warning = self.store.metadata().get("last_warning")
            if not sent and not notification_error:
                # A manual scan can take long; say it ended even when nothing is new.
                try:
                    show_notification(self.app_dir, [], summary=message)
                except Exception:
                    logging.exception("Hongguo scan-finished toast failed")
            self.last_scan_text = f"✅ Quét xong lúc {datetime.now():%H:%M}. {message}"
            return self.last_scan_text + notification_error + (f" Lưu ý: {warning}" if warning else "")
        self._start_job(work)

    def save_schedule(self) -> None:
        try:
            agent_settings = self._agent_settings()
        except ValueError as exc:
            messagebox.showerror("ChatGPT agent", str(exc), parent=self.winfo_toplevel())
            return
        enabled = self.enabled_var.get()
        times = [self.time_one.get().strip(), self.time_two.get().strip()]
        types = [kind for kind, variable in self.category_vars.items() if variable.get()]
        deep_search = self.deep_search_var.get()
        if not types:
            messagebox.showerror("Hongguo", "Chọn ít nhất một loại phim để dò.", parent=self.winfo_toplevel())
            return
        self.status_var.set("Đang cập nhật lịch Windows…")
        def work():
            configure_schedule(self.app_dir, enabled, times)
            self.store.save_settings({"enabled": enabled, "times": times, "content_types": types,
                                      "deep_search": deep_search, **agent_settings})
            if enabled:
                return f"Đã bật lịch {', '.join(times)} mỗi ngày theo giờ máy. Có thể đóng app sau khi lưu lịch."
            return "Đã tắt tự dò. Ông vẫn có thể bấm Quét tất cả."
        self._start_job(work)

    def test_notification(self) -> None:
        self.status_var.set("Đang gửi thông báo thử…")
        def work():
            show_notification(self.app_dir, [], test=True)
            return "Windows đã nhận thông báo thử. Nếu không thấy banner, kiểm tra mục Thông báo / Không làm phiền của Windows."
        self._start_job(work)

    def _poll(self) -> None:
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "progress":
                    self.status_var.set(payload)
                elif kind == "cover":
                    series_id, image = payload
                    if series_id == self.selected_id:
                        self.cover_photo = ImageTk.PhotoImage(image) if image is not None else None
                        self.cover_label.configure(image=self.cover_photo or "", text="" if image is not None else "Chưa tải được ảnh.")
                elif kind == "watch_ready":
                    callback = getattr(self, "on_watch_updates", None)
                    if callback:
                        callback()
                elif kind == "agent_usage":
                    self.agent_usage_var.set(format_agent_usage(payload))
                elif kind in {"done", "error"}:
                    self.busy = False
                    for button in (self.scan_button, self.save_button, self.test_button, self.agent_check_button):
                        button.configure(state="normal")
                    self.refresh()
                    self.status_var.set(payload if kind == "done" else f"Chưa hoàn tất: {payload}")
                    if kind == "error":
                        messagebox.showerror("Hongguo", payload, parent=self.winfo_toplevel())
        except queue.Empty:
            pass
        self.after(150, self._poll)

    def _refresh_periodically(self) -> None:
        if not self.busy:
            self.refresh()
        self.after(10000, self._refresh_periodically)
