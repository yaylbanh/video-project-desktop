"""Daily Hongguo hot rankings filtered to the genres the user usually makes."""
from __future__ import annotations

from datetime import date, datetime, timedelta
import io
import logging
import queue
import threading
import tkinter as tk
from tkinter import messagebox, simpledialog, ttk
import urllib.request
import webbrowser

from PIL import Image, ImageOps, ImageTk

from hongguo_monitor import CONTENT_TYPES
from hongguo_ui import SCAN_ALL_TEXT
from hongguo_labels import genre_labels


KIND_FILTERS = {"Tất cả": None, "Hoạt hình": "comic-drama", "Phim AI": "ai-drama"}
KIND_LABELS = {value: label for label, value in KIND_FILTERS.items() if value}
# Preset -> number of past days included besides today; None = no bound.
DATE_PRESETS = {"Mọi ngày": None, "Hôm nay": 0, "Hôm qua đến nay": 1, "3 ngày gần đây": 2,
                "7 ngày gần đây": 6, "14 ngày gần đây": 13, "30 ngày gần đây": 29}
CUSTOM_DATES = "Tự chọn ngày"
SCREEN_LABELS = {"landscape": "Ngang", "portrait": "Dọc", None: "Chưa rõ"}
COVER_SIZE = (230, 310)


def parse_day(text: str, today: date | None = None) -> date | None:
    """Read d/m or d/m/yyyy; empty means no bound. Raises ValueError otherwise."""
    text = text.strip()
    if not text:
        return None
    today = today or date.today()
    parts = text.replace("-", "/").replace(".", "/").split("/")
    if len(parts) not in (2, 3) or not all(part.strip().isdigit() for part in parts):
        raise ValueError(f"Ngày '{text}' không hợp lệ; nhập dạng ngày/tháng hoặc ngày/tháng/năm.")
    day, month = int(parts[0]), int(parts[1])
    year = int(parts[2]) if len(parts) == 3 else today.year
    if year < 100:
        year += 2000
    return date(year, month, day)
COLUMNS = (
    ("position", "Hạng", 55), ("title", "Tên phim", 300), ("kind", "Loại", 90), ("screen", "Màn", 65),
    ("tags", "Thể loại", 170),
    ("heat", "Độ hot", 85), ("change", "So hôm trước", 120), ("score", "Điểm", 55), ("collects", "Lưu", 75),
    ("likes", "Thích", 75), ("visible", "Lên nguồn", 90), ("note", "Ghi chú", 170),
)


def format_count(value: int | None) -> str:
    """Compact Vietnamese count: 'tr' = triệu (million), 'N' = nghìn (thousand)."""
    if value is None:
        return "—"
    if abs(value) >= 1_000_000:
        return f"{value / 1_000_000:.1f} tr".replace(".", ",")
    if abs(value) >= 1_000:
        return f"{value / 1_000:.0f} N"
    return str(value)


def format_change(row: dict) -> str:
    if row.get("new_in_rank"):
        return "Mới vào bảng"
    change = row.get("heat_change")
    if change is None:
        return "—"
    text = ("+" if change > 0 else "") + format_count(change)
    moved = row.get("position_change") or 0
    return text + (f" · ▲{moved}" if moved > 0 else f" · ▼{-moved}" if moved < 0 else "")


def format_date(value: str | None) -> str:
    if not value:
        return "Chưa rõ"
    try:
        return datetime.fromisoformat(value).astimezone().strftime("%d/%m/%Y")
    except ValueError:
        return value


def row_note(row: dict) -> str:
    notes = []
    if row.get("is_recent"):
        notes.append("Phim mới")
    if row.get("matches_genres"):
        notes.append("Đúng thể loại")
    if row.get("on_local"):
        notes.append("Đã có trên máy")
    return " · ".join(notes)


class HongguoHotPanel(ttk.Frame):
    TITLE = "Phim hot theo thể loại"
    DESCRIPTION = ("Đọc bảng xếp hạng Hoạt hình và Phim AI của Hongguo mỗi lượt dò (nguồn cập nhật mỗi ngày). "
                   "Độ hot là điểm tổng hợp lượt xem và tương tác do Hongguo tính, không phải số lượt xem.")
    REFRESH_TEXT = "Chỉ cập nhật bảng hot"
    BUSY_TEXT = "Đang đọc bảng xếp hạng Hongguo…"
    ERROR_TITLE = "Bảng hot Hongguo"
    COLUMNS = COLUMNS
    DEFAULT_SORT = ("position", False)
    DEFAULT_PRESET = "Mọi ngày"
    NEW_FILTER = True

    def __init__(self, parent, owner) -> None:
        super().__init__(parent, style="Panel.TFrame", padding=12)
        self.owner = owner
        self.store = owner.store
        self.kind_var = tk.StringVar(value="Tất cả")
        self.mine_var = tk.BooleanVar(value=True)
        self.landscape_var = tk.BooleanVar(value=True)
        self.cover_photo: ImageTk.PhotoImage | None = None
        self._cover_cache: dict[str, Image.Image | None] = {}
        self._cover_id: str | None = None
        self.new_var = tk.BooleanVar(value=False)
        self.query_var = tk.StringVar()
        self.status_var = tk.StringVar()
        self.genres_var = tk.StringVar()
        self.date_preset_var = tk.StringVar(value=self.DEFAULT_PRESET)
        self.date_from_var = tk.StringVar()
        self.date_to_var = tk.StringVar()
        self.records: dict[str, dict] = {}
        self.sort_key, self.sort_reverse = self.DEFAULT_SORT
        self.busy = False
        self._shared_scan = False
        self._events: queue.Queue = queue.Queue()
        self._shown_status = None
        self._build()
        if self.DEFAULT_PRESET != "Mọi ngày":
            self.apply_date_preset()
        else:
            self.refresh()
        self.after(150, self._poll)
        self.after(10000, self._periodic)

    def _build(self) -> None:
        ttk.Label(self, text=self.TITLE, style="Section.TLabel").pack(anchor="w")
        ttk.Label(self, text=self.DESCRIPTION, style="Sub.TLabel", wraplength=1150).pack(anchor="w", pady=(4, 8))
        toolbar = ttk.Frame(self, style="Panel.TFrame")
        toolbar.pack(fill="x", pady=(0, 6))
        # One scan fills every Hongguo tab; the per-tab update stays as a quicker option.
        self.scan_all_button = ttk.Button(toolbar, text=SCAN_ALL_TEXT, command=self.scan_all)
        if callable(getattr(self.owner, "scan_now", None)):
            self.scan_all_button.pack(side="left", padx=(0, 8))
        self.refresh_button = ttk.Button(toolbar, text=self.REFRESH_TEXT, command=self.update_now)
        self.refresh_button.pack(side="left")
        ttk.Button(toolbar, text="Thể loại của tôi…", command=self.edit_genres).pack(side="left", padx=(8, 0))
        ttk.Label(toolbar, textvariable=self.genres_var, style="Sub.TLabel", wraplength=800).pack(side="left", padx=(12, 0))
        ttk.Label(self, textvariable=self.status_var, style="Sub.TLabel", wraplength=1150).pack(anchor="w", pady=(2, 6))

        filters = ttk.Frame(self, style="Panel.TFrame")
        filters.pack(fill="x", pady=(0, 8))
        ttk.Label(filters, text="Loại:", style="Sub.TLabel").pack(side="left")
        kind = ttk.Combobox(filters, values=tuple(KIND_FILTERS), textvariable=self.kind_var, state="readonly", width=12)
        kind.pack(side="left", padx=(6, 12))
        kind.bind("<<ComboboxSelected>>", lambda _e: self.refresh())
        ttk.Checkbutton(filters, text="Chỉ thể loại của tôi", variable=self.mine_var, command=self.refresh).pack(side="left")
        ttk.Checkbutton(filters, text="Chỉ màn ngang", variable=self.landscape_var,
                        command=self.refresh).pack(side="left", padx=(12, 0))
        if self.NEW_FILTER:
            ttk.Checkbutton(filters, text="Chỉ phim mới (≤ 30 ngày)", variable=self.new_var,
                            command=self.refresh).pack(side="left", padx=(12, 0))
        ttk.Label(filters, text="Tìm:", style="Sub.TLabel").pack(side="left", padx=(16, 6))
        search = ttk.Entry(filters, textvariable=self.query_var, width=30)
        search.pack(side="left")
        search.bind("<KeyRelease>", lambda _e: self.refresh())

        dates = ttk.Frame(self, style="Panel.TFrame")
        dates.pack(fill="x", pady=(0, 8))
        ttk.Label(dates, text="Ngày lên nguồn:", style="Sub.TLabel").pack(side="left")
        preset = ttk.Combobox(dates, values=(*DATE_PRESETS, CUSTOM_DATES), textvariable=self.date_preset_var,
                              state="readonly", width=16)
        preset.pack(side="left", padx=(6, 12))
        preset.bind("<<ComboboxSelected>>", lambda _e: self.apply_date_preset())
        ttk.Label(dates, text="Từ", style="Sub.TLabel").pack(side="left")
        for variable in (self.date_from_var, self.date_to_var):
            entry = ttk.Entry(dates, textvariable=variable, width=12)
            entry.pack(side="left", padx=(6, 6))
            entry.bind("<KeyRelease>", lambda _e: self._custom_dates())
            if variable is self.date_from_var:
                ttk.Label(dates, text="đến", style="Sub.TLabel").pack(side="left")
        ttk.Label(dates, text="(ngày/tháng hoặc ngày/tháng/năm; để trống = không giới hạn)",
                  style="Sub.TLabel").pack(side="left", padx=(6, 0))

        frame = ttk.Frame(self, style="Panel.TFrame")
        frame.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(frame, columns=[column[0] for column in self.COLUMNS], show="headings",
                                 selectmode="extended", style="Hongguo.Treeview")
        for key, title, width in self.COLUMNS:
            self.tree.heading(key, text=title, command=lambda key=key: self.sort_by(key))
            self.tree.column(key, width=width, minwidth=min(50, width), stretch=key in {"title", "tags", "note"},
                             anchor="w" if key in {"title", "tags", "note", "kind"} else "center")
        scroll = ttk.Scrollbar(frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        preview = ttk.Frame(frame, style="Panel.TFrame", padding=(10, 0, 0, 0), width=COVER_SIZE[0] + 10)
        preview.pack(side="right", fill="y")
        preview.pack_propagate(False)
        self.cover_label = ttk.Label(preview, text="Chọn một phim để xem ảnh bìa.", style="Sub.TLabel",
                                     wraplength=COVER_SIZE[0], anchor="center", compound="top")
        self.cover_label.pack(anchor="n", fill="x")
        # Selectable title (drag to pick part of it) plus a one-click copy of the whole name.
        self.cover_title = tk.Text(preview, height=3, wrap="char", relief="flat", borderwidth=0,
                                   font=("Microsoft YaHei UI", 11), cursor="xterm")
        self.cover_title.pack(anchor="n", fill="x", pady=(8, 4))
        # Read-only: only Ctrl+C gets through.
        self.cover_title.bind("<Key>", lambda event: None if event.state & 0x4 and event.keysym.lower() == "c" else "break")
        self.cover_copy = ttk.Button(preview, text="📋 Copy tên phim", command=self.copy_cover_title, state="disabled")
        self.cover_copy.pack(anchor="n", fill="x")
        self.tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        self.tree.bind("<<TreeviewSelect>>", lambda _e: self.show_cover())
        self.tree.bind("<Double-1>", lambda _e: self.open_movie())
        self.tree.bind("<Control-c>", self.copy_titles)
        self.tree.bind("<Control-C>", self.copy_titles)

        buttons = ttk.Frame(self, style="Panel.TFrame", padding=(0, 8, 0, 0))
        buttons.pack(fill="x")
        ttk.Button(buttons, text="Mở phim trên Hongguo", command=self.open_movie).pack(side="left")
        ttk.Button(buttons, text="Copy tên phim (Ctrl+C)", command=self.copy_titles).pack(side="left", padx=(8, 0))

    def apply_date_preset(self) -> None:
        days = DATE_PRESETS.get(self.date_preset_var.get())
        if self.date_preset_var.get() == CUSTOM_DATES:
            return
        today = date.today()
        self.date_from_var.set("" if days is None else f"{today - timedelta(days=days):%d/%m/%Y}")
        self.date_to_var.set("" if days is None else f"{today:%d/%m/%Y}")
        self.refresh()

    def _custom_dates(self) -> None:
        self.date_preset_var.set(CUSTOM_DATES)
        self.refresh()

    def _date_bounds(self) -> tuple[date | None, date | None, str]:
        try:
            start, end = parse_day(self.date_from_var.get()), parse_day(self.date_to_var.get())
        except ValueError as exc:
            return None, None, str(exc)
        if start and end and start > end:
            return None, None, "Ngày bắt đầu đang sau ngày kết thúc."
        return start, end, ""

    def refresh(self) -> None:
        genres = self.store.rank_genres()
        wanted = [genre for genre in genres if not genre.startswith("-")]
        excluded = [genre[1:] for genre in genres if genre.startswith("-")]
        self.genres_var.set("Thể loại của tôi: " + (", ".join(wanted) if wanted else "chưa chọn")
                            + (" · Bỏ: " + ", ".join(excluded) if excluded else ""))
        start, end, date_error = self._date_bounds()
        filters = dict(content_type=KIND_FILTERS.get(self.kind_var.get()), only_mine=self.mine_var.get(),
                       query=self.query_var.get(), only_landscape=self.landscape_var.get())
        rows = self._load(filters, start, end)
        undated = (sum(1 for row in self._load(filters, None, None) if row["visible_day"] is None)
                   if start or end else 0)
        status = self._status()
        self._shown_status = status.get("fetched_at"), status.get("last_attempt")
        selected = {self.records[key]["series_id"] for key in self.tree.selection() if key in self.records}
        rows.sort(key=self._sort_value, reverse=self.sort_reverse)
        self.tree.delete(*self.tree.get_children())
        self.records = {}
        for row in rows:
            key = f"{row['content_type']}:{row['series_id']}"
            self.records[key] = row
            self.tree.insert("", "end", iid=key, values=self._values(row))
            if row["series_id"] in selected:
                self.tree.selection_add(key)
        text = self._status_text(status, len(rows))
        if date_error:
            text = f"Bộ lọc ngày chưa dùng được: {date_error} " + text
        elif undated:
            text += f" Đang ẩn {undated} phim chưa rõ ngày lên nguồn."
        self.status_var.set(text)

    def _load(self, filters: dict, start: date | None, end: date | None) -> list[dict]:
        return self.store.list_rankings(**filters, only_new=self.new_var.get(), visible_from=start, visible_to=end)

    def _status(self) -> dict:
        return self.store.rank_status()

    def _job(self, progress) -> dict:
        return self.store.refresh_rankings(progress=progress)

    @staticmethod
    def _values(row: dict) -> tuple:
        return (row["position"], row["title"], KIND_LABELS.get(row["content_type"], row["content_type"]),
                SCREEN_LABELS.get(row.get("orientation"), "Chưa rõ"), genre_labels(row["tags"]), format_count(row["heat"]), format_change(row),
                "—" if row["score"] is None else f"{row['score']:.1f}".replace(".", ","),
                format_count(row["collects"]), format_count(row["likes"]), format_date(row["source_visible_at"]),
                row_note(row))

    @staticmethod
    def _status_text(status: dict, shown: int) -> str:
        if not status.get("fetched_at"):
            return f"Chưa có số liệu. Bấm {SCAN_ALL_TEXT}, hoặc chờ lượt dò tự động tiếp theo."
        parts = [f"Đang hiện {shown} phim. Đọc lần cuối {format_date(status['fetched_at'])} "
                 f"{datetime.fromisoformat(status['fetched_at']).astimezone():%H:%M}."]
        for content_type, text in status.get("updated_text", {}).items():
            if text:
                parts.append(f"{CONTENT_TYPES.get(content_type, content_type)}: {text.split('·')[0].strip()}.")
        parts.extend(status.get("warnings", []))
        return " ".join(parts)

    def _sort_value(self, row: dict):
        value = row.get({"change": "heat_change", "visible": "source_visible_at", "kind": "content_type",
                         "tags": "tags", "note": "is_recent", "rank": "rank_position", "episodes": "episode_count",
                         "raters": "rating_count", "screen": "orientation"}.get(self.sort_key, self.sort_key))
        if isinstance(value, list):
            value = ", ".join(value)
        # Missing values always sort last regardless of direction.
        missing = value is None
        return (missing != self.sort_reverse, value if not missing else 0)

    def sort_by(self, key: str) -> None:
        if self.sort_key == key:
            self.sort_reverse = not self.sort_reverse
        else:
            self.sort_key = key
            self.sort_reverse = key not in {"position", "title", "kind", "tags", "rank"}
        self.refresh()

    def update_now(self) -> None:
        if self.busy or self._shared_scan:
            return
        self.busy = True
        self.refresh_button.configure(state="disabled")
        self.status_var.set(self.BUSY_TEXT)

        def work():
            try:
                status = self._job(lambda text: self._events.put(("progress", text)))
                self._events.put(("done", status))
            except Exception as exc:
                logging.exception("Hongguo ranking refresh failed")
                self._events.put(("error", str(exc)))
        threading.Thread(target=work, daemon=True).start()

    def scan_all(self) -> None:
        if self.busy or getattr(self.owner, "busy", False):
            return
        self.owner.scan_now()

    def _follow_shared_scan(self) -> None:
        """Mirror the shared scan's progress here and reload once it ends."""
        running = bool(getattr(self.owner, "busy", False))
        if running:
            self.status_var.set("Đang quét tất cả: " + self.owner.status_var.get())
        if running != self._shared_scan:
            self._shared_scan = running
            state = "disabled" if running else "normal"
            self.scan_all_button.configure(state=state)
            if not self.busy:
                self.refresh_button.configure(state=state)
            if not running:
                self.refresh()
                done = getattr(self.owner, "last_scan_text", "")
                if done:
                    self.status_var.set(done.split(";")[0] + ". " + self.status_var.get())

    def _poll(self) -> None:
        self._follow_shared_scan()
        try:
            while True:
                kind, payload = self._events.get_nowait()
                if kind == "progress":
                    self.status_var.set(payload)
                    continue
                if kind == "cover":
                    self._apply_cover(*payload)
                    continue
                self.busy = False
                self.refresh_button.configure(state="normal")
                self.refresh()
                if kind == "error":
                    messagebox.showerror(self.ERROR_TITLE, payload, parent=self.winfo_toplevel())
        except queue.Empty:
            pass
        self.after(150, self._poll)

    def _periodic(self) -> None:
        # Scheduled and manual scans save rankings from other threads/processes.
        if not self.busy:
            status = self._status()
            if (status.get("fetched_at"), status.get("last_attempt")) != self._shown_status:
                self.refresh()
        self.after(10000, self._periodic)

    def edit_genres(self) -> None:
        suggested = self.store.suggested_rank_genres()
        value = simpledialog.askstring(
            "Thể loại của tôi",
            "Nhập các thể loại muốn theo dõi, cách nhau bằng dấu phẩy.\n"
            "Thêm dấu - trước thể loại muốn loại bỏ, ví dụ -古代 để ẩn phim cổ trang.\n"
            "Để trống rồi bấm OK để dùng gợi ý từ phim trên máy:\n" + ("，".join(suggested) or "chưa có gợi ý"),
            initialvalue=", ".join(self.store.rank_genres()), parent=self.winfo_toplevel())
        if value is None:
            return
        genres = [part for part in value.replace("，", ",").replace("、", ",").split(",") if part.strip()] or suggested
        try:
            self.store.save_rank_genres(genres)
        except ValueError as exc:
            messagebox.showerror("Thể loại của tôi", str(exc), parent=self.winfo_toplevel())
            return
        self.refresh()

    def show_cover(self) -> None:
        rows = self._selected()
        if not rows:
            return
        row = rows[0]
        if row["series_id"] == self._cover_id:
            return
        self._cover_id = row["series_id"]
        self.cover_title.delete("1.0", "end")
        self.cover_title.insert("1.0", row["title"])
        self.cover_copy.configure(state="normal")
        url = row.get("cover_url") or ""
        if url in self._cover_cache:
            self._apply_cover(row["series_id"], self._cover_cache[url])
            return
        self.cover_photo = None
        self.cover_label.configure(image="", text="Đang tải ảnh…")
        threading.Thread(target=self._fetch_cover, args=(row["series_id"], url), daemon=True).start()

    def _fetch_cover(self, series_id: str, url: str) -> None:
        image = None
        try:
            if url.startswith("https://"):
                request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(request, timeout=12) as response:
                    raw = response.read(4 * 1024 * 1024 + 1)
                if len(raw) <= 4 * 1024 * 1024:
                    with Image.open(io.BytesIO(raw)) as source:
                        image = ImageOps.exif_transpose(source).convert("RGB")
                        image.thumbnail(COVER_SIZE)
        except Exception:
            logging.warning("Hongguo cover download failed: %s", url)
        self._cover_cache[url] = image
        self._events.put(("cover", (series_id, image)))

    def _apply_cover(self, series_id: str, image) -> None:
        if series_id != self._cover_id:
            return
        self.cover_photo = ImageTk.PhotoImage(image) if image is not None else None
        self.cover_label.configure(image=self.cover_photo or "", text="" if image is not None else "Chưa tải được ảnh.")

    def copy_cover_title(self) -> None:
        title = self.cover_title.get("1.0", "end").strip()
        if title:
            self.clipboard_clear()
            self.clipboard_append(title)
            self.status_var.set(f"Đã copy tên phim: {title}")

    def _selected(self) -> list[dict]:
        return [self.records[key] for key in self.tree.selection() if key in self.records]

    def open_movie(self) -> None:
        rows = self._selected()
        if rows:
            webbrowser.open(rows[0]["url"])

    def copy_titles(self, _event=None) -> str:
        titles = [row["title"] for row in self._selected()]
        if titles:
            self.clipboard_clear()
            self.clipboard_append("\n".join(titles))
            self.status_var.set(f"Đã copy {len(titles)} tên phim.")
        return "break"

    def show_notification(self, series_ids: list[str] | None = None) -> bool:
        """Show the alerted titles even if the current filters would hide them."""
        self.kind_var.set("Tất cả")
        self.mine_var.set(False)
        self.landscape_var.set(False)
        self.new_var.set(False)
        self.query_var.set("")
        self.date_preset_var.set("Mọi ngày")
        self.date_from_var.set("")
        self.date_to_var.set("")
        self.refresh()
        wanted = set(series_ids or [])
        keys = [key for key, row in self.records.items() if row["series_id"] in wanted]
        if keys:
            self.tree.selection_set(keys)
            self.tree.see(keys[0])
        return bool(keys)


NEW_COLUMNS = (
    ("visible", "Lên nguồn", 90), ("title", "Tên phim", 300), ("kind", "Loại", 90), ("screen", "Màn", 65),
    ("tags", "Thể loại", 170),
    ("episodes", "Tập", 50), ("heat", "Độ hot", 85), ("change", "Tăng hot", 95), ("score", "Điểm", 55),
    ("raters", "Người chấm", 85), ("collects", "Lưu", 75), ("likes", "Thích", 75), ("rank", "Top 100", 65),
    ("note", "Ghi chú", 150),
)


def release_note(row: dict) -> str:
    notes = []
    if row.get("matches_genres"):
        notes.append("Đúng thể loại")
    if row.get("on_local"):
        notes.append("Đã có trên máy")
    return " · ".join(notes)


class HongguoNewPanel(HongguoHotPanel):
    """Titles that just appeared on Hongguo, before most of them reach the Top 100."""

    TITLE = "Phim mới trong ngày"
    DESCRIPTION = ("Phim Hoạt hình và Phim AI lên Hongguo trong 7 ngày gần đây, tìm trong danh mục chung và từng danh mục "
                   "thể loại mỗi lượt dò, kèm độ hot, điểm, lượt lưu và lượt thích hiện tại trên trang phim. Phim mới thường "
                   "chưa đủ hot để vào Top 100. Mỗi danh mục Hongguo chỉ hiện tối đa 800 phim nên vẫn có thể sót vài bộ. "
                   "Một lượt cập nhật mất vài phút.")
    REFRESH_TEXT = "Chỉ cập nhật phim mới"
    BUSY_TEXT = "Đang đọc danh mục và số liệu phim mới…"
    ERROR_TITLE = "Phim mới Hongguo"
    COLUMNS = NEW_COLUMNS
    DEFAULT_SORT = ("heat", True)
    DEFAULT_PRESET = "Hôm qua đến nay"
    NEW_FILTER = False

    def _load(self, filters: dict, start: date | None, end: date | None) -> list[dict]:
        return self.store.list_new_releases(**filters, visible_from=start, visible_to=end)

    def _status(self) -> dict:
        return self.store.release_status()

    def _job(self, progress) -> dict:
        return self.store.refresh_new_releases(progress=progress)

    @staticmethod
    def _values(row: dict) -> tuple:
        change = row.get("heat_change")
        return (format_date(row["source_visible_at"]), row["title"], KIND_LABELS.get(row["content_type"], row["content_type"]),
                SCREEN_LABELS.get(row.get("orientation"), "Chưa rõ"), genre_labels(row["tags"]), row["episode_count"] or "—", format_count(row["heat"]),
                "—" if change is None else ("+" if change > 0 else "") + format_count(change),
                "—" if row["score"] is None else f"{row['score']:.1f}".replace(".", ","),
                format_count(row["rating_count"]), format_count(row["collects"]), format_count(row["likes"]),
                row["rank_position"] or "—", release_note(row))

    def _status_text(self, status: dict, shown: int) -> str:
        if not status.get("fetched_at"):
            return f"Chưa có số liệu. Bấm {SCAN_ALL_TEXT}, hoặc chờ lượt dò tự động tiếp theo."
        fetched = datetime.fromisoformat(status["fetched_at"]).astimezone()
        # "checked" also counts older IDs read only to learn their first-visible day.
        total = len(self.store.list_new_releases())
        return " ".join([f"Đang hiện {shown}/{total} phim lên nguồn trong 7 ngày (bỏ bộ lọc để xem hết). "
                         f"Đọc lần cuối {fetched:%d/%m/%Y %H:%M}.", *status.get("warnings", [])])
