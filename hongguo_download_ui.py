"""Movie cards and a persistent multi-movie download queue."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import io
import json
import logging
import math
import os
from pathlib import Path
import queue
import re
import threading
import time
import tkinter as tk
from tkinter import filedialog, ttk
from urllib.request import Request, urlopen

from PIL import Image, ImageOps, ImageTk

from hongguo_download_queue import DownloadQueue
from hongguo_download_search import (search_movies, enrich_search_seasons, enrich_search_release_dates, _cover_url,
                                     fetch_search_release_date, cache_search_release_dates)
from hongguo_download_source import ID_PATTERN, close_playback_client, resolve_series
from hongguo_missing import plan_missing_episodes
from hongguo_source_update_ui import SourceUpdateBar
from hongguo_watch import parse_title
from hongguo_channel_ui import MovieChannelEditor, choose_download_channel
import hongguo_download_library as download_library


def normalize_parallel(value) -> int:
    if isinstance(value, bool) or not re.fullmatch(r"[+-]?\d+", str(value).strip()):
        return 10
    try:
        return max(1, min(10, int(value)))
    except (TypeError, ValueError, OverflowError):
        return 10


def format_total_duration(value) -> str:
    """Format a confirmed series total in seconds; never infer from episode count."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "—"
    try:
        if not math.isfinite(value) or value <= 0:
            return "—"
        seconds = int(value)
    except (ValueError, OverflowError):
        return "—"
    if not seconds:
        return "Dưới 1 giây"
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours} giờ" + (f" {minutes} phút" if minutes else "")
    if minutes:
        return f"{minutes} phút" + (f" {seconds} giây" if seconds else "")
    return f"{seconds} giây"


def format_release_date(value) -> str:
    """Display a confirmed source timestamp locally; never infer missing dates."""
    if not isinstance(value, str) or not value.strip():
        return "—"
    try:
        when = datetime.fromisoformat(value.strip())
        if when.tzinfo is None or when.utcoffset() is None:
            return "—"
        return when.astimezone().strftime("%d/%m/%Y %H:%M")
    except (ValueError, TypeError, OverflowError, OSError):
        return "—"


def episode_range(text: str, maximum: int) -> set[int]:
    result = set()
    if not text.strip():
        raise ValueError("Nhập số tập, ví dụ 1-10.")
    for part in text.replace("，", ",").split(","):
        match = re.fullmatch(r"\s*(\d+)(?:\s*-\s*(\d+))?\s*", part)
        if not match:
            raise ValueError("Khoảng tập chưa đúng. Ví dụ: 1-10.")
        first, last = int(match[1]), int(match[2] or match[1])
        if not 1 <= first <= last <= maximum:
            raise ValueError(f"Số tập phải nằm trong 1–{maximum}; đầu khoảng không lớn hơn cuối khoảng.")
        result.update(range(first, last + 1))
    return result


def chosen_numbers(mode: str, first: str, last: str, maximum: int) -> list[int]:
    if mode == "all":
        return list(range(1, maximum + 1))
    return sorted(episode_range(f"{first}-{last}", maximum))


def range_text(numbers: list[int], total: int) -> str:
    numbers = sorted(set(numbers))
    if numbers == list(range(1, total + 1)):
        return f"Toàn bộ 1–{total}"
    groups = []
    for number in numbers:
        if groups and number == groups[-1][1] + 1:
            groups[-1][1] = number
        else:
            groups.append([number, number])
    labels = [str(first) if first == last else f"{first}–{last}" for first, last in groups]
    return "Phạm vi " + (", ".join(labels[:6]) + (", …" if len(labels) > 6 else "")) if labels else ""


STATE_LABELS = {"draft": "Sẵn sàng", "waiting": "Đang chờ", "running": "Đang tải",
                "paused": "Tạm dừng", "completed": "Hoàn tất", "failed": "Có tập lỗi"}
TYPE_LABELS = {"comic-drama": "Hoạt hình", "ai-drama": "Phim AI", "real-drama": "Phim người đóng"}
QUEUE_FILTERS = {"Tất cả": None, "Đang tải": "running", "Đang chờ": "waiting", "Tạm dừng": "paused",
                 "Có lỗi": "failed", "Hoàn tất": "completed"}
STAGE_LABELS = {"preparing": "Chuẩn bị thư mục", "source": "Đang lấy nguồn", "source_wait": "Chờ lấy nguồn",
                "download": "Đang tải dữ liệu", "validation": "Đang kiểm tra video", "paused": "Tạm dừng",
                "conversion": "Đang chuyển định dạng video", "conversion_wait": "Chờ chuyển định dạng video",
                "cleanup": "Đang dọn file phụ",
                "waiting": "Chờ lượt", "completed": "Hoàn tất", "failed": "Có tập lỗi"}
COVER_RETRY_SECONDS = 3.0


def _positive_number(value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    try:
        return float(value) if math.isfinite(value) and value > 0 else 0.0
    except (ValueError, OverflowError):
        return 0.0


def telemetry_text(row: dict) -> str:
    """Use queue network telemetry only, never derive speed from existing files."""
    parts = []
    stage = STAGE_LABELS.get(row.get("stage"))
    if stage:
        parts.append(stage)
    downloads = int(_positive_number(row.get("active_downloads")))
    validations = int(_positive_number(row.get("active_validations")))
    conversions = int(_positive_number(row.get("active_conversions")))
    conversion_waits = int(_positive_number(row.get("waiting_conversions")))
    source_requests = int(_positive_number(row.get("active_source_requests")))
    source_retries = int(_positive_number(row.get("pending_source_retries")))
    if downloads:
        parts.append(f"{downloads} luồng tải")
    if validations:
        parts.append(f"{validations} tập đang kiểm tra")
    if conversions:
        parts.append(f"{conversions} tập đang chuyển định dạng")
    if conversion_waits:
        parts.append(f"{conversion_waits} tập chờ chuyển")
    if source_requests:
        parts.append(f"{source_requests} tập đang lấy nguồn")
    if source_retries:
        parts.append(f"{source_retries} tập chờ thử lại")
    speed = _positive_number(row.get("speed_bps"))
    if row.get("state") == "running" and downloads and speed:
        parts.append(f"{speed / 1024 ** 2:.1f} MB/s" if speed >= 1024 ** 2 else f"{speed / 1024:.0f} KB/s")
    eta = _positive_number(row.get("eta_seconds"))
    if row.get("state") == "running" and eta:
        parts.append("Còn khoảng " + format_total_duration(eta))
    return " · ".join(parts)


def cleanup_status(row: dict) -> str:
    """Keep download completion distinct from the folder's merge barrier."""
    done = int(_positive_number(row.get("cleanup_done")))
    total = int(_positive_number(row.get("cleanup_total")))
    progress = f" ({min(done, total)}/{total} tập)" if total else ""
    text = (f"Đang dọn file phụ{progress}; chưa ghép phim." if row.get("cleanup_running") else
            "Chờ dọn file phụ; chưa ghép phim." if row.get("cleanup_pending") else "")
    error = str(row.get("cleanup_error") or "").strip()
    if error:
        text = (text + "\n" if text else "") + "Lỗi dọn: " + error
    return text


class HongguoDownloadPanel(ttk.Frame):
    def __init__(self, parent, data_dir, library_root=None, on_complete=None, *, max_episode_number=None) -> None:
        super().__init__(parent, style="Panel.TFrame", padding=12)
        self.data_dir = Path(data_dir)
        self.library_root, self.on_complete = library_root, on_complete
        self.max_episode_number = max_episode_number
        self.settings_path = self.data_dir / "download-settings.json"
        saved = self._read_settings()
        self.link_var = tk.StringVar(value=str(saved.get("input", "")))
        self.search_var = tk.StringVar(value=str(saved.get("search", "")))
        self.folder_var = tk.StringVar(value=str(saved.get("folder") or self._default_root()))
        self.parallel_var = tk.StringVar(value=str(normalize_parallel(saved.get("parallel_downloads", 10))))
        self.status_var = tk.StringVar(value="Dán link hoặc tìm tên phim để thêm thẻ. Có thể thêm phim trong khi đang tải.")
        self.count_var = tk.StringVar()
        self.queue_query_var = tk.StringVar()
        self.queue_filter_var = tk.StringVar(value="Tất cả")
        self.hide_completed_var = tk.BooleanVar(value=bool(saved.get("hide_completed", False)))
        self._queue = DownloadQueue(self.data_dir, max_workers=normalize_parallel(self.parallel_var.get()),
                                    max_episode_number=max_episode_number)
        self.recovery_var = tk.StringVar(value=getattr(self._queue, "load_error", ""))
        self._events = queue.Queue()
        self._closed = False
        self._analysis_inputs: set[str] = set()
        self._search_busy = False
        self._drafts: dict[str, dict] = {}
        self._download_dialogs: dict[str, tk.Toplevel] = {}
        self._cards: dict[str, dict] = {}
        self._summaries: dict[str, dict] = {}
        self._last_states: dict[str, str] = {}
        self._visible_keys = ()
        self._first_snapshot = True
        self._search_window = None
        self._search_tree = None
        self._search_records = {}
        self._search_cover_states = {}
        self._search_photos = {}
        self._search_cover_cache = {}
        self._search_library_revision = None
        self._last_search_library_check = 0.0
        self._search_summary_var = tk.StringVar()
        self._search_summary_text = ""
        self._search_history_warning = False
        self._search_channel_editor = None
        self._search_channel_label = None
        self._search_choose_button = None
        self._search_retry_button = None
        self._search_date_retry_button = None
        self._search_select_all_button = None
        self._search_clear_button = None
        self._search_horizontal_scrollbar = None
        self._search_selected_count_var = tk.StringVar(value="Đã chọn 0 phim")
        self._search_date_status_var = tk.StringVar()
        self._search_release_cache = {}
        self._search_date_generation = 0
        self._search_date_cancel = threading.Event()
        self._search_date_waiting = []
        self._search_date_pending = {}
        self._search_date_attempted = set()
        self._channel_revision = None
        self._last_channel_check = 0.0
        self._details = {}
        self._cover_cache = {}
        self._cover_pending = set()
        self._cover_retry_at = {}
        self._cover_auto_retries = {}
        self._cover_pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="HongguoCover")
        self._analysis_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="HongguoReadMovie")
        self._search_date_pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="HongguoSearchDate")
        self._poll_job = None
        self._filter_job = None
        self._map_job = None
        self._last_snapshot_at = 0.0
        self._last_cover_refresh = 0.0
        self._global_rendered = {}
        self._empty_shown = True
        self._last_detail_refresh = 0.0
        self._build()
        self.queue_query_var.trace_add("write", lambda *_: self._debounce_queue_filter())
        self.queue_filter_var.trace_add("write", lambda *_: self._refresh_cards())
        self._refresh_cards()
        self._poll_job = self.after(150, self._poll)
        self.bind("<Map>", self._on_mapped, add=True)
        self.bind("<Destroy>", self._on_destroy, add=True)

    @property
    def busy(self) -> bool:
        return bool(self._queue.busy or self._analysis_inputs or self._search_busy)

    def _default_root(self) -> Path:
        if self.max_episode_number is not None:
            root = self.library_root() if callable(self.library_root) else self.library_root
            return Path(root) if root else self.data_dir.parent.parent / "Movies"
        return Path(r"D:\Download")

    def _read_settings(self) -> dict:
        try:
            data = json.loads(self.settings_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_settings(self) -> None:
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            temp = self.settings_path.with_suffix(".tmp")
            temp.write_text(json.dumps({"input": self.link_var.get(), "search": self.search_var.get(),
                                       "folder": self.folder_var.get(),
                                       "hide_completed": self.hide_completed_var.get(),
                                       "parallel_downloads": normalize_parallel(self.parallel_var.get())},
                                      ensure_ascii=False, indent=2), encoding="utf-8")
            temp.replace(self.settings_path)
        except OSError:
            logging.exception("Could not save downloader preferences")

    def _build(self) -> None:
        ttk.Label(self, text="Tải phim Hongguo", style="Section.TLabel").pack(anchor="w")
        ttk.Label(self, text="Mỗi phim một thẻ · Tải toàn bộ hoặc chọn khoảng tập · Có thể xếp nhiều phim",
                  style="Sub.TLabel").pack(anchor="w", pady=(3, 8))
        row = ttk.Frame(self, style="Panel.TFrame")
        row.pack(fill="x", pady=(0, 6))
        ttk.Label(row, text="Link / mã:", style="Sub.TLabel", width=11).pack(side="left")
        self.link_entry = ttk.Entry(row, textvariable=self.link_var)
        self.link_entry.pack(side="left", fill="x", expand=True)
        self.link_entry.bind("<Return>", lambda _e: self.analyze())
        ttk.Button(row, text="Dán", command=self.paste).pack(side="left", padx=(6, 0))
        self.analyze_button = ttk.Button(row, text="Thêm phim từ link", command=self.analyze)
        self.analyze_button.pack(side="left", padx=(6, 0))
        row = ttk.Frame(self, style="Panel.TFrame")
        row.pack(fill="x", pady=(0, 6))
        ttk.Label(row, text="Tên phim:", style="Sub.TLabel", width=11).pack(side="left")
        self.search_entry = ttk.Entry(row, textvariable=self.search_var)
        self.search_entry.pack(side="left", fill="x", expand=True)
        self.search_entry.bind("<Return>", lambda _e: self.search_by_name())
        self.search_button = ttk.Button(row, text="Tìm trên Hongguo", command=self.search_by_name)
        self.search_button.pack(side="left", padx=(6, 0))
        row = ttk.Frame(self, style="Panel.TFrame")
        row.pack(fill="x", pady=(0, 6))
        ttk.Label(row, text="Thư mục gốc:", style="Sub.TLabel", width=11).pack(side="left")
        ttk.Entry(row, textvariable=self.folder_var).pack(side="left", fill="x", expand=True)
        ttk.Button(row, text="Chọn…", command=self.choose_folder).pack(side="left", padx=(6, 10))
        ttk.Label(row, text="Luồng mỗi phim:", style="Sub.TLabel").pack(side="left")
        self.parallel_spin = ttk.Spinbox(row, from_=1, to=10, width=4, textvariable=self.parallel_var,
                                         command=self.apply_parallel)
        self.parallel_spin.pack(side="left", padx=6)
        self.parallel_spin.bind("<FocusOut>", lambda _e: self.apply_parallel())
        self.parallel_spin.bind("<Return>", lambda _e: self.apply_parallel())
        ttk.Label(row, text="Tối đa 20 lượt toàn hàng đợi", style="Sub.TLabel").pack(side="left")
        row = ttk.Frame(self, style="Panel.TFrame")
        row.pack(fill="x", pady=(3, 6))
        self.start_button = ttk.Button(row, text="▶ Tiếp tục tải", command=self.start_queue)
        self.start_button.pack(side="left")
        self.pause_button = ttk.Button(row, text="Ⅱ Tạm dừng hàng đợi", command=self.pause_queue)
        self.pause_button.pack(side="left", padx=(6, 0))
        ttk.Button(row, text="Tải lại các phim lỗi", command=self.retry_all_failed).pack(side="left", padx=(6, 0))
        self.source_update_bar = SourceUpdateBar(
            self, self.data_dir, getattr(self._queue, "probe_episode_id", lambda: None))
        self.source_update_bar.pack(fill="x", pady=(0, 6))
        ttk.Label(self, textvariable=self.count_var, style="Section.TLabel").pack(anchor="w", pady=(2, 6))
        filters = ttk.Frame(self, style="Panel.TFrame")
        filters.pack(fill="x", pady=(0, 7))
        ttk.Label(filters, text="Lọc hàng đợi:", style="Sub.TLabel").pack(side="left", padx=(0, 6))
        self.queue_query_entry = ttk.Entry(filters, textvariable=self.queue_query_var, width=25)
        self.queue_query_entry.pack(side="left", fill="x", expand=True)
        self.queue_filter_combo = ttk.Combobox(filters, values=list(QUEUE_FILTERS), state="readonly", width=15,
                                               textvariable=self.queue_filter_var)
        self.queue_filter_combo.pack(side="left", padx=8)
        self.hide_completed_check = ttk.Checkbutton(filters, text="Ẩn phim đã xong", variable=self.hide_completed_var,
                                                     command=self._filter_preferences_changed)
        self.hide_completed_check.pack(side="left")
        if self.recovery_var.get():
            ttk.Label(self, textvariable=self.recovery_var, style="Sub.TLabel", wraplength=1050).pack(anchor="w", pady=(0, 6))
            self.status_var.set(self.recovery_var.get())
        body = ttk.Frame(self, style="Panel.TFrame")
        body.pack(fill="both", expand=True)
        self.canvas = tk.Canvas(body, highlightthickness=0, background="#fff7ed")
        scroll = ttk.Scrollbar(body, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=scroll.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        self.card_host = ttk.Frame(self.canvas, style="Panel.TFrame")
        self._canvas_window = self.canvas.create_window((0, 0), window=self.card_host, anchor="nw")
        self.card_host.bind("<Configure>", lambda _e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", self._resize_cards)
        self.canvas.bind("<MouseWheel>", self._scroll_cards)
        self.empty_label = ttk.Label(self.card_host, text="Chưa có phim. Dán link hoặc tìm tên phim ở phía trên.",
                                     style="Sub.TLabel", padding=24)
        self.empty_label.pack(anchor="center")
        ttk.Label(self, textvariable=self.status_var, style="Sub.TLabel", wraplength=1150).pack(anchor="w", pady=(8, 0))

    def _scroll_cards(self, event):
        self.canvas.yview_scroll(-int(event.delta / 120), "units")
        return "break"

    def _resize_cards(self, event) -> None:
        self.canvas.itemconfigure(self._canvas_window, width=event.width)
        wrap = max(250, event.width - 180)
        for card in self._cards.values():
            for key in ("title", "meta", "status", "destination", "telemetry"):
                self._configure_card(card, key, wraplength=wrap)

    @staticmethod
    def _configure_card(card, name, **options):
        cached = card.setdefault("rendered", {})
        changed = {key: value for key, value in options.items() if cached.get((name, key), object()) != value}
        if changed:
            card[name].configure(**changed)
            cached.update({(name, key): value for key, value in changed.items()})

    def _configure_global(self, name, **options):
        changed = {key: value for key, value in options.items()
                   if self._global_rendered.get((name, key), object()) != value}
        if changed:
            getattr(self, name).configure(**changed)
            self._global_rendered.update({(name, key): value for key, value in changed.items()})

    @staticmethod
    def _is_visible(widget) -> bool:
        try:
            return widget is not None and bool(widget.winfo_ismapped())
        except tk.TclError:
            return False

    def _on_mapped(self, event) -> None:
        if event.widget is self and not self._closed and self._map_job is None:
            self._map_job = self.after_idle(self._refresh_on_map)

    def _refresh_on_map(self) -> None:
        self._map_job = None
        if not self._closed and self._is_visible(self):
            self._refresh_cards()
            self._schedule_poll(250)

    def _debounce_queue_filter(self) -> None:
        if self._closed:
            return
        if self._filter_job is not None:
            self.after_cancel(self._filter_job)
        self._filter_job = self.after(180, self._apply_queue_filter)

    def _apply_queue_filter(self) -> None:
        self._filter_job = None
        self._refresh_cards()

    def _filter_preferences_changed(self) -> None:
        self._save_settings()
        self._refresh_cards()

    def _matches_filter(self, row: dict) -> bool:
        state = row.get("state", "waiting")
        if (self.hide_completed_var.get() and state == "completed"
                and not row.get("cleanup_pending") and not row.get("cleanup_running")):
            return False
        selected = QUEUE_FILTERS.get(self.queue_filter_var.get())
        if selected and not (state == selected or selected == "waiting" and state == "draft"):
            return False
        query = self.queue_query_var.get().strip().casefold()
        return not query or query in str(row.get("title", "")).casefold() or query in str(row.get("series_id", ""))

    def paste(self) -> None:
        try:
            self.link_var.set(self.clipboard_get().strip())
        except tk.TclError:
            self.status_var.set("Clipboard chưa có văn bản để dán.")

    def choose_folder(self) -> None:
        value = filedialog.askdirectory(parent=self, title="Thư mục gốc cho phim thêm tiếp theo",
                                        initialdir=self.folder_var.get() or str(self._default_root()))
        if value:
            self.folder_var.set(value)
            self._save_settings()
            self.status_var.set("Đã đổi thư mục cho phim thêm tiếp theo. Các phim đã xếp hàng giữ nguyên nơi lưu.")

    def apply_parallel(self) -> None:
        value = normalize_parallel(self.parallel_var.get())
        self.parallel_var.set(str(value))
        try:
            self._queue.set_workers(value)
            self._save_settings()
        except Exception as exc:
            self.status_var.set(str(exc))

    def start_queue(self) -> None:
        self.apply_parallel()
        self._queue.start()
        self.status_var.set("Hàng đợi đang chạy. Có thể tiếp tục thêm phim.")
        self._refresh_cards()

    def pause_queue(self) -> None:
        self._queue.pause()
        self.status_var.set("Đang tạm dừng hàng đợi. File tải dở được giữ để tiếp tục.")
        self._refresh_cards()

    def cancel(self) -> None:
        self.pause_queue()

    def load_movie(self, row: dict) -> bool:
        if self._closed:
            return False
        if "search_query" in row:
            self.search_var.set(str(row.get("search_query") or "").strip())
            self.search_entry.focus_set()
            if self.search_var.get():
                self.search_by_name()
            else:
                self.status_var.set("Nhập tên phim rồi bấm Tìm trên Hongguo.")
            return True
        value = str(row.get("series_id") or row.get("url") or "").strip()
        if not value:
            self.status_var.set("Chưa có link hoặc mã phim để đọc.")
            return False
        self.link_var.set(value)
        if row.get("download_missing"):
            self._analyze_missing(value, row)
            return True
        self._analyze_input(value, row.get("episode_count"),
                            "Kết quả tìm kiếm" if row.get("count_origin") == "search" else "Lần quét trước")
        return True

    def analyze(self) -> None:
        self._analyze_input(self.link_var.get().strip())

    def _analyze_input(self, text: str, scanned_count=None, origin="") -> None:
        if self._closed:
            return
        if not text:
            self.status_var.set("Dán link chia sẻ hoặc mã phim Hongguo.")
            return
        if text in self._analysis_inputs:
            self.status_var.set("Đang đọc phim này; các lượt tải hiện tại vẫn tiếp tục.")
            return
        self._analysis_inputs.add(text)
        self._save_settings()
        self.status_var.set("Đang đọc tên, ảnh bìa và danh sách tập để thêm thẻ phim…")
        def work():
            try:
                value = resolve_series(text)
                self._events.put(("series", (text, value, scanned_count, origin)))
            except Exception as exc:
                self._events.put(("analysis_error", (text, str(exc))))
        self._analysis_pool.submit(work)

    def _analyze_missing(self, text: str, row: dict) -> None:
        folder = Path(str(row.get("local_folder_path") or ""))
        if not folder.is_absolute():
            self.status_var.set("Chưa có đường dẫn đầy đủ tới thư mục phim trên máy; hãy quét lại thư viện.")
            return
        # A separate key lets the missing-episode action coexist with a normal analysis.
        key = "missing:" + text + ":" + str(folder)
        if key in self._analysis_inputs:
            self.status_var.set("Đang đối chiếu tập trong thư mục phim này.")
            return
        root_value = row.get("library_root")
        library_root = Path(root_value) if root_value else None
        self._analysis_inputs.add(key)
        self.status_var.set("Đang đọc danh sách tập và đối chiếu nhanh tên file trên máy; chưa kiểm tra nội dung video…")
        def work():
            try:
                series = resolve_series(text)
                plan = plan_missing_episodes(series, folder, library_root=library_root)
                self._events.put(("missing_plan", (key, series, plan)))
            except Exception as exc:
                self._events.put(("analysis_error", (key, str(exc))))
        self._analysis_pool.submit(work)

    def _enqueue_missing_plan(self, series, plan: dict) -> None:
        try:
            numbers = list(plan["numbers"])
            note = str(plan.get("note") or "")
            if not numbers:
                self.status_var.set(note or "Không có tập cần tải thêm trong phạm vi vừa đối chiếu.")
                return
            folder = Path(plan["target_folder"])
            if not folder.is_absolute():
                raise ValueError("Thư mục đích chưa phải đường dẫn đầy đủ.")
            self.apply_parallel()
            key = str(self._queue.add(series, folder.parent, numbers, target_folder=folder))
            self._last_states.setdefault(key, "waiting")
            self._queue.resume_task(key)
            self._queue.start()
            self._refresh_cards()
            self.status_var.set(f"Đã xếp {len(numbers)} tập của {series.title} vào đúng thư mục hiện có. {note}".strip())
        except Exception as exc:
            self.status_var.set(f"Chưa thể tải thêm tập: {exc}")

    def pause_movie(self, key: str) -> None:
        try:
            self._queue.pause_task(key)
            self.status_var.set("Đang tạm dừng phim này; các phim khác tiếp tục tải.")
            self._refresh_cards()
        except Exception as exc:
            self.status_var.set(f"Chưa tạm dừng được phim: {exc}")

    def resume_movie(self, key: str) -> None:
        try:
            self._queue.resume_task(key)
            self.status_var.set("Đã cho phép phim này tiếp tục. Bấm Tiếp tục tải để mở hàng đợi."
                                if self._queue.paused else "Phim này đã trở lại hàng đợi.")
            self._refresh_cards()
        except Exception as exc:
            self.status_var.set(f"Chưa tiếp tục được phim: {exc}")

    def prioritize_movie(self, key: str) -> None:
        try:
            self._queue.prioritize_task(key)
            self.status_var.set("Đã ưu tiên phim này; các phim khác vẫn có lượt tải.")
            self._refresh_cards()
        except Exception as exc:
            self.status_var.set(f"Chưa đặt ưu tiên được: {exc}")

    def _add_draft(self, series, scanned_count=None, origin="") -> None:
        existing = any(str(snapshot["series_id"]) == str(series.series_id) for snapshot in self._queue.snapshots())
        key = "draft:" + str(series.series_id)
        self._drafts[key] = {"series": series, "scanned_count": scanned_count, "origin": origin, "existing": existing}
        self.queue_query_var.set("")
        self.queue_filter_var.set("Tất cả")
        self._refresh_cards()
        self.status_var.set(f"Đã thêm {series.title} · {series.episode_count} tập. Chọn toàn bộ hoặc khoảng tập rồi bấm Tải phim.")
        self.canvas.yview_moveto(1)

    def enqueue_draft(self, key: str, start=True) -> None:
        draft, card = self._drafts.get(key), self._cards.get(key)
        if self._closed or not draft or not card:
            return
        opened = self._download_dialogs.get(key)
        if opened is not None and opened.winfo_exists():
            opened.lift()
            opened.channel_combo.focus_set()
            return
        series = draft["series"]
        try:
            numbers = chosen_numbers(card["mode"].get(), card["first"].get(), card["last"].get(), series.episode_count)
            folder = self.folder_var.get().strip()
            if not folder:
                raise ValueError("Chọn thư mục gốc trước khi tải.")
            base = Path(folder).expanduser()
            if not base.is_absolute():
                raise ValueError("Chọn đường dẫn thư mục gốc đầy đủ.")
            if base.exists() and not base.is_dir():
                raise ValueError("Thư mục gốc đang là một file; chọn thư mục khác.")
            if base.is_symlink() or base.is_junction():
                raise ValueError("Chọn thư mục gốc trực tiếp, không dùng đường dẫn liên kết.")
        except Exception as exc:
            self.status_var.set(f"Chưa thêm vào hàng đợi: {exc}")
            return
        pending = {"task_id": None}

        def confirm(channel):
            if self._closed or key not in self._drafts:
                raise ValueError("Thẻ phim đã đóng; hãy thêm lại phim.")
            # Explicit blank clears a remembered channel before allocation.
            download_library.set_movie_channel(self.data_dir, channel, series_id=series.series_id, title=series.title)
            self.apply_parallel()
            if pending["task_id"] is None:
                pending["task_id"] = str(self._queue.add(series, base, numbers))
            task_id = pending["task_id"]
            existing = task_id in self._last_states
            if not existing:
                self._last_states[task_id] = "waiting"
            if start:
                self._queue.start()
            self._drafts.pop(key)
            self._save_settings()
            self._refresh_cards()
            self.status_var.set("Phạm vi này đã có trong danh sách. Dùng Tải lại tập thiếu để tải bù."
                                if existing else f"Đã xếp {series.title} · {len(numbers)} tập." +
                                (" Bấm Tiếp tục tải khi sẵn sàng." if self._queue.paused else ""))
        editor = card.get("channel")
        initial = editor.value.get() if editor and editor._dirty else None
        try:
            self._download_dialogs[key] = choose_download_channel(self, self.data_dir,
                series_id=series.series_id, title=series.title, initial_channel=initial,
                action="Tải phim" if start else "Thêm hàng đợi", on_confirm=confirm,
                on_closed=lambda: self._download_dialogs.pop(key, None))
        except Exception as exc:
            self.status_var.set(f"Chưa mở được lựa chọn kênh: {exc}")

    def retry_missing(self, key: str) -> None:
        try:
            self._queue.retry_missing(key)
            self._queue.resume_task(key)
            self._queue.start()
            self.status_var.set("Đối chiếu nhanh để tải bù; giữ các tập đã hoàn tất còn khớp. "
                                "File thay đổi hoặc chưa xác nhận sẽ được kiểm tra kỹ.")
            self._refresh_cards()
        except Exception as exc:
            self.status_var.set(f"Chưa thể tải lại: {exc}")

    def retry_all_failed(self) -> None:
        errors = []
        ids = [str(row["id"]) for row in self._queue.snapshots() if row["state"] == "failed"]
        for key in ids:
            try:
                self._queue.retry_missing(key)
                self._queue.resume_task(key)
            except Exception as exc:
                errors.append(str(exc))
        if ids:
            self._queue.start()
        self.status_var.set("; ".join(errors) if errors else
                            f"Đã yêu cầu tải bù {len(ids)} phim lỗi; giữ các tập đã hoàn tất còn khớp.")
        self._refresh_cards()

    def retry_cleanup(self, key: str) -> None:
        try:
            self._queue.retry_cleanup(key)
            self.status_var.set("Đã yêu cầu dọn file phụ; không tải lại video.")
            self._refresh_cards()
            self._refresh_details()
        except Exception as exc:
            self.status_var.set(f"Chưa thể dọn file phụ: {exc}")

    def remove_card(self, key: str) -> None:
        try:
            dialog = self._download_dialogs.get(key)
            if dialog is not None:
                dialog.destroy()
            if key in self._drafts:
                self._drafts.pop(key)
            else:
                self._queue.remove(key)
            self._close_details(key)
            self._refresh_cards()
            self.status_var.set("Đã gỡ thẻ khỏi danh sách. Các file trên máy được giữ nguyên.")
        except Exception as exc:
            self.status_var.set(f"Chưa gỡ được thẻ: {exc}")

    def open_folder(self, key: str) -> None:
        snapshot = self._summaries.get(key, {})
        folder = Path(snapshot.get("destination") or self.folder_var.get()).expanduser()
        if not folder.is_dir():
            self.status_var.set("Thư mục phim chưa được tạo.")
            return
        try:
            os.startfile(str(folder))
        except OSError as exc:
            self.status_var.set(f"Không mở được thư mục: {exc}")

    def _make_card(self, key: str, snapshot: dict, draft=False) -> dict:
        frame = ttk.Frame(self.card_host, style="Panel.TFrame", padding=12, relief="solid", borderwidth=1)
        frame.pack(fill="x", padx=2, pady=(0, 8))
        cover = ttk.Label(frame, text="Đang tải\nảnh bìa", width=14, anchor="center")
        cover.pack(side="left", fill="y", padx=(0, 12))
        body = ttk.Frame(frame, style="Panel.TFrame")
        body.pack(side="left", fill="both", expand=True)
        title = ttk.Label(body, font=("Microsoft YaHei UI", 11, "bold"), wraplength=850)
        title.pack(anchor="w")
        meta = ttk.Label(body, style="Sub.TLabel", wraplength=850)
        meta.pack(anchor="w", pady=(4, 4))
        channel = MovieChannelEditor(body, self.data_dir,
            series_id=snapshot.get("series_id", ""), title=snapshot.get("title", ""),
            folder=snapshot.get("destination", ""), on_saved=self._channel_saved)
        channel.pack(fill="x", pady=(0, 6))
        controls = ttk.Frame(body, style="Panel.TFrame")
        if draft:
            controls.pack(fill="x", pady=(0, 5))
        mode, first, last = tk.StringVar(value="all"), tk.StringVar(value="1"), tk.StringVar(value=str(snapshot["episode_count"]))
        if draft:
            ttk.Radiobutton(controls, text="Toàn bộ", value="all", variable=mode).pack(side="left")
            ttk.Radiobutton(controls, text="Từ tập", value="range", variable=mode).pack(side="left", padx=(12, 4))
            first_entry = ttk.Entry(controls, textvariable=first, width=6)
            first_entry.pack(side="left")
            first_entry.bind("<FocusIn>", lambda _event: mode.set("range"))
            ttk.Label(controls, text="đến", style="Sub.TLabel").pack(side="left", padx=5)
            last_entry = ttk.Entry(controls, textvariable=last, width=6)
            last_entry.pack(side="left")
            last_entry.bind("<FocusIn>", lambda _event: mode.set("range"))
        activity = ttk.Frame(body, style="Panel.TFrame")
        activity.pack(fill="x")
        progress = ttk.Progressbar(activity, maximum=100)
        progress.pack(fill="x", pady=(0, 4))
        telemetry = ttk.Label(activity, style="Sub.TLabel", wraplength=850)
        telemetry.pack(anchor="w")
        # Keep status outside the collapsible area so persistence errors remain visible.
        status = ttk.Label(body, style="Sub.TLabel", wraplength=850)
        status.pack(anchor="w", pady=(0, 5))
        destination = ttk.Label(activity, style="Sub.TLabel", wraplength=850)
        destination.pack(anchor="w", pady=(2, 5))
        task_controls = ttk.Frame(body, style="Panel.TFrame")
        pause = priority = None
        if not draft:
            task_controls.pack(fill="x", pady=(0, 5))
            pause = ttk.Button(task_controls, text="Tạm dừng phim", command=lambda: self.pause_movie(key))
            pause.pack(side="left")
            priority = ttk.Button(task_controls, text="Ưu tiên phim", command=lambda: self.prioritize_movie(key))
            priority.pack(side="left", padx=(6, 0))
        buttons = ttk.Frame(body, style="Panel.TFrame")
        buttons.pack(fill="x")
        retry = cleanup = None
        if draft:
            ttk.Button(buttons, text="⬇ Tải phim", style="Primary.TButton",
                       command=lambda: self.enqueue_draft(key, True)).pack(side="left")
            ttk.Button(buttons, text="Thêm hàng đợi", command=lambda: self.enqueue_draft(key, False)).pack(side="left", padx=(6, 0))
        else:
            retry = ttk.Button(buttons, text="Tải lại tập thiếu", command=lambda: self.retry_missing(key))
            retry.pack(side="left")
            cleanup = ttk.Button(buttons, text="Dọn file phụ", command=lambda: self.retry_cleanup(key))
        expand = ttk.Button(buttons, text="Mở rộng", command=lambda: self.toggle_completed_card(key))
        ttk.Button(buttons, text="Chi tiết", command=lambda: self.show_details(key)).pack(side="left", padx=(6, 0))
        ttk.Button(buttons, text="Mở thư mục", command=lambda: self.open_folder(key)).pack(side="left", padx=(6, 0))
        remove = ttk.Button(buttons, text="Gỡ khỏi danh sách", command=lambda: self.remove_card(key))
        remove.pack(side="right")
        for widget in (frame, cover, body, title, meta, status, destination, telemetry):
            widget.bind("<MouseWheel>", self._scroll_cards)
        return {"frame": frame, "cover": cover, "title": title, "meta": meta, "progress": progress,
                "status": status, "destination": destination, "retry": retry, "cleanup": cleanup, "remove": remove,
                "telemetry": telemetry, "activity": activity, "buttons": buttons, "task_controls": task_controls,
                "pause": pause, "priority": priority, "expand": expand, "expanded": False,
                "mode": mode, "first": first, "last": last, "draft": draft, "cover_url": None, "photo": None,
                "channel": channel}

    def _channel_saved(self, _channel) -> None:
        self._refresh_card_channels(force=True)
        self._refresh_search_remarks(force=True)

    def _refresh_card_channels(self, *, force=False) -> None:
        now = time.monotonic()
        if not force and now - self._last_channel_check < 1:
            return
        self._last_channel_check = now
        try:
            revision = download_library.library_revision(self.data_dir)
            cards = [self._cards[key] for key in self._visible_keys if key in self._cards]
            if (not force and revision == self._channel_revision
                    and all(card.get("channel_revision") == revision
                            and not getattr(card.get("channel"), "_read_error", False) for card in cards)):
                return
            self._channel_revision = revision
            changed = [card for card in cards if card.get("channel")
                       and (force or card.get("channel_revision") != revision or card["channel"]._read_error)]
            requests = [{"key": str(index), "series_id": card["channel"]._identity[0],
                         "title": card["channel"]._identity[1], "folder": card["channel"]._identity[2]}
                        for index, card in enumerate(changed)]
            channels = download_library.get_movie_channels(self.data_dir, requests)
            choices = ("", *download_library.channel_choices(self.data_dir))
            for index, card in enumerate(changed):
                editor = card.get("channel")
                if card.get("channel_choices") != choices:
                    editor.combo.configure(values=choices)
                    card["channel_choices"] = choices
                if not editor._dirty:
                    value = channels.get(str(index), "")
                    if editor.value.get() != value:
                        editor._set_value(value)
                    if editor.status.get():
                        editor.status.set("")
                editor._read_error = False
                card["channel_revision"] = revision
        except Exception:
            self.status_var.set("Chưa đọc được dữ liệu kênh; giữ lựa chọn đang nhập.")

    def toggle_completed_card(self, key: str) -> None:
        card = self._cards.get(key)
        if card:
            card["expanded"] = not card["expanded"]
            self._refresh_cards()

    def _set_card_layout(self, card: dict, state: str) -> None:
        layout = (state, card["expanded"], card["draft"])
        if card.get("layout") == layout:
            return
        card["layout"] = layout
        compact = state == "completed" and not card["expanded"]
        if compact:
            card["activity"].pack_forget()
        elif not card["activity"].winfo_manager():
            card["activity"].pack(fill="x", before=card["status"])
        if not card["draft"]:
            if state in {"completed", "failed"}:
                card["task_controls"].pack_forget()
            elif not card["task_controls"].winfo_manager():
                card["task_controls"].pack(fill="x", pady=(0, 5), before=card["buttons"])
        if state == "completed":
            self._configure_card(card, "expand", text="Thu gọn" if card["expanded"] else "Mở rộng")
            if not card["expand"].winfo_manager():
                card["expand"].pack(side="left", padx=(6, 0))
        else:
            card["expand"].pack_forget()

    def _refresh_cards(self, *, render=True) -> None:
        if self._closed:
            return
        summaries = self._queue.snapshots()
        self._last_snapshot_at = time.monotonic()
        rows = {str(row["id"]): dict(row) for row in summaries}
        for key, draft in self._drafts.items():
            series = draft["series"]
            rows[key] = {"id": key, "title": series.title, "series_id": series.series_id,
                         "episode_count": series.episode_count, "selected_count": series.episode_count,
                         "completed": 0, "failed": 0, "state": "draft", "progress": 0,
                          "scanned_count": draft["scanned_count"], "origin": draft["origin"],
                         "destination": "", "cover_url": getattr(series, "cover_url", ""),
                         "status_text": ("Đã có lượt tải; tập hoàn tất sẽ được bỏ qua. " if draft.get("existing") else "")
                                        + "Chọn số tập rồi bấm Tải phim. Ảnh bìa và 简介.txt được lưu cùng phim.", "error": ""}
        self._summaries = rows
        refresh_library = False
        for key, row in rows.items():
            state = row.get("state", "waiting")
            if state == "completed" and self._last_states.get(key) != "completed" and not self._first_snapshot:
                refresh_library = True
            self._last_states[key] = state
        self._first_snapshot = False
        if not render:
            if refresh_library and self.on_complete:
                try:
                    self.on_complete()
                except Exception:
                    logging.exception("Cannot refresh library after queue completion")
            return
        for key in set(self._cards) - set(rows):
            self._cards.pop(key)["frame"].destroy()
            self._close_details(key)
        visible = tuple(key for key, row in rows.items() if self._matches_filter(row))
        visible_set = set(visible)
        for key, row in rows.items():
            if key not in visible_set:
                continue
            draft = key in self._drafts
            card = self._cards.get(key)
            if card is None or card["draft"] != draft:
                if card:
                    card["frame"].destroy()
                card = self._cards[key] = self._make_card(key, row, draft)
                if not draft:
                    # A card needs only the compact selection summary. Copy the
                    # full episode list only when the user opens its details.
                    card["range_text"] = (row.get("selection_text")
                        or range_text(row.get("numbers", []), row["episode_count"])
                        or (f"Toàn bộ 1–{row['episode_count']}" if row.get("selected_count") == row["episode_count"]
                            else f"Đã chọn {row.get('selected_count', 0)} tập"))
            state = row.get("state", "waiting")
            render_key = (row, card["expanded"], self.folder_var.get() if draft else "")
            if card.get("snapshot") == render_key:
                self._apply_cover(card, row.get("cover_url") or "")
                continue
            card["snapshot"] = render_key
            self._configure_card(card, "title", text=row["title"])
            identity = (row.get("series_id", ""), row.get("title", ""), row.get("destination", ""))
            if card.get("channel") and identity != card.get("channel_identity"):
                card["channel"].set_movie(series_id=identity[0], title=identity[1], folder=identity[2])
                card["channel_identity"] = identity
            cleanup_waiting = bool(row.get("cleanup_pending") or row.get("cleanup_running"))
            state_label = ("Đã tải đủ · Đang dọn file phụ" if row.get("cleanup_running") else
                           "Đã tải đủ · Chờ dọn file phụ" if state == "completed" and cleanup_waiting
                           else STATE_LABELS.get(state, state))
            meta = f"{state_label} · Tổng {row['episode_count']} tập"
            if not draft:
                if row.get("serial"):
                    meta += f" · STT {row['serial']}"
                if row.get("priority"):
                    meta += " · Ưu tiên"
                meta += (" · " + card["range_text"] if card.get("range_text") else "")
                meta += f" · Đã lưu {row.get('completed', 0)}/{row.get('selected_count', 0)} tập · {row.get('failed', 0)} lỗi"
            elif self._drafts[key]["scanned_count"] is not None:
                meta += f" · {self._drafts[key]['origin']}: {self._drafts[key]['scanned_count']} tập"
            self._configure_card(card, "meta", text=meta)
            self._configure_card(card, "progress", value=row.get("progress", 0))
            error, status_text = row.get("error") or "", row.get("status_text") or ""
            if state == "running" and error and status_text and error != status_text:
                status_text = f"{status_text}\nLỗi gần nhất: {error}"
            else:
                status_text = error or status_text
            cleanup_text = cleanup_status(row)
            if cleanup_text:
                status_text = (status_text + "\n" if status_text else "") + cleanup_text
            self._configure_card(card, "status", text=status_text)
            self._configure_card(card, "telemetry", text=telemetry_text(row))
            self._configure_card(card, "destination", text=f"Lưu: {row.get('destination') or self.folder_var.get()}")
            self._configure_card(card, "remove", state="disabled" if state == "running" or row.get("cleanup_running") else "normal")
            if card["retry"]:
                self._configure_card(card, "retry", state="normal" if state in {"completed", "failed", "paused"}
                                     and not row.get("cleanup_running") else "disabled")
            if card.get("cleanup"):
                show_cleanup = state == "completed" and cleanup_waiting
                if show_cleanup:
                    self._configure_card(card, "cleanup", state="disabled" if row.get("cleanup_running") else "normal")
                    if not card["cleanup"].winfo_manager():
                        card["cleanup"].pack(side="left", padx=(6, 0), after=card["retry"])
                elif card["cleanup"].winfo_manager():
                    card["cleanup"].pack_forget()
            if card["pause"]:
                paused = bool(row.get("individually_paused"))
                if card.get("pause_mode") != paused:
                    self._configure_card(card, "pause", text="Tiếp tục phim" if paused else "Tạm dừng phim",
                        command=(lambda task=key: self.resume_movie(task)) if paused else (lambda task=key: self.pause_movie(task)))
                    card["pause_mode"] = paused
                self._configure_card(card, "priority", text="Đang ưu tiên" if row.get("priority") else "Ưu tiên phim",
                                     state="disabled" if row.get("priority") else "normal")
            self._set_card_layout(card, state)
            url = row.get("cover_url") or ""
            if card["cover_url"] != url:
                card["cover_url"] = url
                card["cover_done"] = False
                self._request_cover(url)
            self._apply_cover(card, url)
        if visible != self._visible_keys:
            for card in self._cards.values():
                card["frame"].pack_forget()
            for key in visible:
                self._cards[key]["frame"].pack(fill="x", padx=2, pady=(0, 8))
            self._visible_keys = visible
        self._refresh_card_channels()
        if visible:
            if self._empty_shown:
                self.empty_label.pack_forget()
                self._empty_shown = False
        else:
            self._configure_global("empty_label", text="Không có phim khớp bộ lọc. Lịch sử tải vẫn được giữ."
                                   if rows else "Chưa có phim. Dán link hoặc tìm tên phim ở phía trên.")
            if not self._empty_shown:
                self.empty_label.pack(anchor="center")
                self._empty_shown = True
        counts = {state: sum(row["state"] == state for row in rows.values()) for state in STATE_LABELS}
        waiting_cleanup = sum(row.get("state") == "completed" and bool(row.get("cleanup_pending") or row.get("cleanup_running"))
                              for row in rows.values())
        count_text = (f"Tổng {len(rows)} lượt tải · Sẵn sàng {counts['draft']} · Chờ {counts['waiting']} · Dừng {counts['paused']}"
                      f" · Đang tải {counts['running']} · Xong {counts['completed'] - waiting_cleanup} · Lỗi {counts['failed']}"
                      + (f" · Chờ dọn {waiting_cleanup}" if waiting_cleanup else ""))
        if self._global_rendered.get("count_text") != count_text:
            self.count_var.set(count_text)
            self._global_rendered["count_text"] = count_text
        self._configure_global("start_button", state="normal" if self._queue.paused else "disabled")
        self._configure_global("pause_button", state="disabled" if self._queue.paused else "normal")
        if refresh_library and self.on_complete:
            try:
                self.on_complete()
            except Exception:
                logging.exception("Cannot refresh library after queue completion")

    def _request_cover(self, url: str, *, force=False) -> bool:
        if self._closed or not url or url in self._cover_pending:
            return False
        if url in self._cover_cache:
            if self._cover_cache[url] is not None:
                return False
            if not force:
                if (time.monotonic() < self._cover_retry_at.get(url, float("inf"))
                        or self._cover_auto_retries.get(url, 0) >= 1):
                    return False
                self._cover_auto_retries[url] = self._cover_auto_retries.get(url, 0) + 1
            self._cover_cache.pop(url, None)
        self._cover_pending.add(url)
        def work():
            picture = None
            try:
                fetch_url = _cover_url(url)
                if fetch_url:
                    with urlopen(Request(fetch_url, headers={"User-Agent": "Mozilla/5.0"}), timeout=12) as response:
                        raw = response.read(6_000_001)
                    if len(raw) <= 6_000_000:
                        with Image.open(io.BytesIO(raw)) as opened:
                            if opened.width * opened.height <= 25_000_000:
                                picture = ImageOps.exif_transpose(opened).convert("RGB")
                                picture.thumbnail((105, 140))
            except Exception:
                pass
            self._events.put(("cover", (url, picture)))
        self._cover_pool.submit(work)
        return True

    def _apply_cover(self, card: dict, url: str) -> None:
        if url in self._cover_cache and self._cover_cache[url] is None:
            self._request_cover(url)
        if url not in self._cover_cache:
            if not url and not card.get("cover_done"):
                self._configure_card(card, "cover", text="Chưa có\nảnh bìa", image="")
                card["cover_done"] = True
            return
        photo = self._cover_cache[url]
        if card["photo"] is photo and card.get("cover_done"):
            return
        card["photo"] = photo
        card["cover_done"] = True
        self._configure_card(card, "cover", image=photo or "", text="" if photo else "Chưa tải\nđược ảnh")

    def show_details(self, key: str) -> None:
        if key in self._details:
            self._details[key]["window"].lift()
            return
        row = self._summaries.get(key)
        if not row:
            return
        window = tk.Toplevel(self)
        window.title("Chi tiết tải · " + row["title"])
        window.geometry("900x460")
        window.transient(self.winfo_toplevel())
        body = ttk.Frame(window, padding=12)
        body.pack(fill="both", expand=True)
        label = ttk.Label(body, text=row["title"], font=("Microsoft YaHei UI", 11, "bold"))
        label.pack(anchor="w", pady=(0, 8))
        cleanup_label = ttk.Label(body, style="Sub.TLabel", wraplength=850)
        tree = ttk.Treeview(body, columns=("number", "state", "quality", "note"), show="headings")
        for name, title, width in (("number", "Tập", 60), ("state", "Trạng thái", 140), ("quality", "Chất lượng", 90), ("note", "File / lỗi", 520)):
            tree.heading(name, text=title)
            tree.column(name, width=width, stretch=name == "note")
        scrollbar = ttk.Scrollbar(body, command=tree.yview)
        tree.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        tree.pack(fill="both", expand=True)
        self._details[key] = {"window": window, "tree": tree, "values": {}, "cleanup_label": cleanup_label}
        window.protocol("WM_DELETE_WINDOW", lambda: self._close_details(key))
        self._refresh_details(force=True)

    def _refresh_details(self, *, force=False) -> None:
        for key, view in list(self._details.items()):
            if not force and not self._is_visible(view["window"]):
                continue
            summary = self._summaries.get(key)
            if not force and summary and summary.get("state") != "running" and view.get("summary") == summary:
                continue
            cleanup_text = cleanup_status(summary or {})
            if view.get("cleanup_text") != cleanup_text:
                view["cleanup_label"].configure(text=cleanup_text)
                if cleanup_text and not view["cleanup_label"].winfo_manager():
                    view["cleanup_label"].pack(fill="x", pady=(0, 8), before=view["tree"])
                elif not cleanup_text:
                    view["cleanup_label"].pack_forget()
                view["cleanup_text"] = cleanup_text
            if key in self._drafts:
                episodes = [{"number": item.number, "state": "Chưa xếp hàng", "quality": "", "path": "", "error": ""}
                            for item in self._drafts[key]["series"].episodes]
            else:
                try:
                    episodes = self._queue.details(key).get("episodes", [])
                except Exception:
                    self._close_details(key)
                    continue
            tree, cached = view["tree"], view["values"]
            for episode in episodes:
                item = str(episode["number"])
                state = episode.get("state", "")
                value = (episode["number"], STATE_LABELS.get(state, state), episode.get("quality", ""),
                         episode.get("error") or episode.get("path") or "")
                if cached.get(item) == value:
                    continue
                if item in cached:
                    tree.item(item, values=value)
                else:
                    tree.insert("", "end", iid=item, values=value)
                cached[item] = value
            view["summary"] = dict(summary) if summary else None

    def _close_details(self, key: str) -> None:
        view = self._details.pop(key, None)
        if view:
            try:
                view["window"].destroy()
            except tk.TclError:
                pass

    def search_by_name(self) -> None:
        if self._search_busy or self._closed:
            return
        query = self.search_var.get().strip()
        if not query:
            self.status_var.set("Nhập tên phim cần tìm trên Hongguo.")
            self.search_entry.focus_set()
            return
        self._close_search_results()
        self._save_settings()
        self._search_busy = True
        self.search_button.configure(state="disabled")
        self.status_var.set(f"Đang tìm trên Hongguo: {query}…")
        def work():
            try:
                rows = search_movies(query)
                try:
                    rows = enrich_search_seasons(rows, query, self.data_dir)
                except Exception:
                    logging.exception("Không đọc được phần đã lưu; giữ kết quả tìm kiếm từ nguồn")
                try:
                    rows = enrich_search_release_dates(rows, self.data_dir)
                except Exception:
                    logging.exception("Không đọc được ngày đã lưu; giữ kết quả tìm kiếm từ nguồn")
                self._events.put(("search_results", (query, rows)))
            except Exception as exc:
                self._events.put(("search_error", str(exc)))
        # Search owns the same provider process; let it finish cleanup before atexit.
        threading.Thread(target=work, daemon=False, name="HongguoNameSearch").start()

    def _close_search_results(self) -> None:
        self._search_date_cancel.set()
        for future in self._search_date_pending.values():
            future.cancel()
        self._search_date_generation += 1
        self._search_date_cancel = threading.Event()
        self._search_date_pending.clear()
        self._search_date_waiting.clear()
        self._search_date_attempted.clear()
        window, self._search_window = self._search_window, None
        self._search_tree = None
        self._search_records = {}
        self._search_cover_states = {}
        self._search_photos = {}
        self._search_library_revision = None
        self._search_history_warning = False
        self._search_channel_editor = None
        self._search_channel_label = None
        self._search_choose_button = None
        self._search_retry_button = None
        self._search_date_retry_button = None
        self._search_select_all_button = None
        self._search_clear_button = None
        self._search_horizontal_scrollbar = None
        self._search_selected_count_var.set("Đã chọn 0 phim")
        self._search_date_status_var.set("")
        if window:
            try:
                window.destroy()
            except tk.TclError:
                pass

    def _show_search_results(self, query: str, movies: list[dict]) -> None:
        if self._closed:
            return
        self._close_search_results()
        self._search_records = {str(row["series_id"]): dict(row) for row in movies if row.get("series_id") and row.get("title")}
        count = len(self._search_records)
        if not count:
            self.status_var.set("Không tìm thấy phim. Thử tên gốc tiếng Trung hoặc rút ngắn tên.")
            return
        self.status_var.set(f"Tìm thấy {count} kết quả. Chọn phim để thêm thẻ.")
        window = self._search_window = tk.Toplevel(self)
        window.title("Tìm phim Hongguo · " + query)
        window.transient(self.winfo_toplevel())
        window.geometry("1220x540")
        window.minsize(980, 420)
        body = ttk.Frame(window, padding=12)
        body.pack(fill="both", expand=True)
        local_seasons = sum(row.get("discovery_source") == "local-catalogue-season"
                            for row in self._search_records.values())
        self._search_summary_text = (f"{count} kết quả"
            + (f" · {local_seasons} phần từ danh mục đã lưu" if local_seasons else "")
            + " · Tích ô để chọn nhiều phim · Ctrl/Shift vẫn dùng được")
        self._search_summary_var.set(self._search_summary_text)
        ttk.Label(body, textvariable=self._search_summary_var, wraplength=1060).pack(anchor="w", pady=(0, 8))
        ttk.Label(body, textvariable=self._search_date_status_var, wraplength=1060).pack(anchor="w", pady=(0, 4))
        # Reserve footer space before the expanding table; Treeview's requested
        # ten thumbnail rows must never push selection/action controls offscreen.
        footer = ttk.Frame(body)
        footer.pack(side="bottom", fill="x", pady=(8, 0))
        table = ttk.Frame(body)
        table.pack(fill="both", expand=True)
        ttk.Style(self).configure("HongguoSearch.Treeview", rowheight=82, font=("Microsoft YaHei UI", 10))
        tree = self._search_tree = ttk.Treeview(table, columns=("selected", "title", "season", "remark", "channel", "count", "released", "duration", "kind"),
                                              show="tree headings", selectmode="extended", style="HongguoSearch.Treeview")
        tree.heading("#0", text="Ảnh bìa")
        tree.column("#0", width=92, minwidth=92, stretch=False, anchor="center")
        tree.heading("selected", text="Chọn")
        tree.column("selected", width=44, minwidth=44, stretch=False, anchor="center")
        for name, title, width in (("title", "Tên phim", 250), ("season", "Phần", 80), ("remark", "Remark", 175),
                                   ("channel", "Kênh", 90), ("count", "Số tập", 65),
                                   ("released", "Ngày lên Hongguo", 145),
                                   ("duration", "Thời lượng", 130), ("kind", "Loại phim", 105)):
            tree.heading(name, text=title)
            tree.column(name, width=width, minwidth=200 if name == "title" else width,
                        stretch=name == "title", anchor="center" if name == "season" else "w")
        horizontal = self._search_horizontal_scrollbar = ttk.Scrollbar(table, orient="horizontal", command=tree.xview)
        horizontal.pack(side="bottom", fill="x")
        scrollbar = ttk.Scrollbar(table, command=tree.yview)
        tree.configure(yscrollcommand=scrollbar.set, xscrollcommand=horizontal.set)
        scrollbar.pack(side="right", fill="y")
        tree.pack(fill="both", expand=True)
        for key, row in self._search_records.items():
            kind = row.get("content_type") or ""
            season = parse_title(row["title"])["season"]
            tree.insert("", "end", iid=key, values=("☐", row["title"], f"Phần {season}" if season else "Chưa rõ",
                                                   "", "", row.get("episode_count") or "Chưa rõ",
                                                   format_release_date(row.get("source_visible_at")),
                                                   format_total_duration(row.get("total_duration_seconds")),
                                                   TYPE_LABELS.get(kind, kind or "Chưa phân loại")))
            self._request_cover(row.get("cover_url") or "")
        self._search_channel_label = ttk.Label(footer, text="Chọn một phim để gán kênh.", wraplength=1000)
        self._search_channel_label.pack(anchor="w", pady=(0, 3))
        self._search_channel_editor = MovieChannelEditor(footer, self.data_dir, on_saved=self._channel_saved)
        self._search_channel_editor.pack(fill="x")
        self._refresh_search_remarks(force=True)
        self._apply_search_covers()
        first = next(iter(self._search_records))
        tree.selection_set(first)
        tree.focus(first)
        tree.bind("<<TreeviewSelect>>", lambda _event: self._search_selection_changed())
        tree.bind("<Button-1>", self._on_search_click)
        tree.bind("<Double-1>", self._on_search_double_click)
        tree.bind("<space>", self._on_search_space)
        tree.bind("<Return>", lambda _e: self.choose_search_result())
        actions = ttk.Frame(footer)
        actions.pack(fill="x", pady=(8, 0))
        self._search_select_all_button = ttk.Button(actions, text="Chọn tất cả", command=self.select_all_search_results)
        self._search_select_all_button.pack(side="left")
        self._search_clear_button = ttk.Button(actions, text="Bỏ chọn", command=self.clear_search_selection)
        self._search_clear_button.pack(side="left", padx=(6, 0))
        self._search_retry_button = ttk.Button(actions, text="Tải lại ảnh", command=self.retry_search_covers)
        self._search_retry_button.pack(side="left", padx=(6, 0))
        self._search_date_retry_button = ttk.Button(actions, text="Tải lại ngày", command=self.retry_search_dates)
        self._search_date_retry_button.pack(side="left", padx=(6, 0))
        ttk.Label(actions, textvariable=self._search_selected_count_var).pack(side="left", padx=(12, 0))
        self._search_choose_button = ttk.Button(actions, text="Thêm phim đã chọn", style="Primary.TButton",
                                                command=self.choose_search_result)
        self._search_choose_button.pack(side="right")
        self._search_selection_changed()
        window.protocol("WM_DELETE_WINDOW", self._close_search_results)
        window.bind("<Destroy>", lambda event: self._close_search_results()
                    if event.widget is window and self._search_window is window else None, add=True)
        self._start_search_dates()

    def _start_search_dates(self, *, retry=False) -> None:
        """Fill only missing dates after rows are visible, without rebuilding them."""
        if self._closed or self._search_tree is None:
            return
        for sid, row in self._search_records.items():
            value = row.get("source_visible_at")
            if format_release_date(value) != "—":
                self._search_release_cache[sid] = value
                continue
            cached = self._search_release_cache.get(sid)
            if format_release_date(cached) != "—":
                row["source_visible_at"] = cached
                self._search_tree.set(sid, "released", format_release_date(cached))
                continue
            if (ID_PATTERN.fullmatch(sid) and sid not in self._search_date_pending
                    and sid not in self._search_date_waiting
                    and (retry or sid not in self._search_date_attempted)):
                self._search_date_waiting.append(sid)
        self._pump_search_dates()

    def _pump_search_dates(self) -> None:
        if self._closed or self._search_tree is None:
            return
        generation, cancel = self._search_date_generation, self._search_date_cancel
        events, data_dir = self._events, self.data_dir

        def work(sid):
            if cancel.is_set():
                return
            value = None
            try:
                value = fetch_search_release_date(sid)
            except Exception:
                # Optional metadata must not hide a usable search result or
                # leak a source URL/error body into the UI or log.
                logging.warning("Chưa lấy được ngày lên Hongguo cho kết quả tìm kiếm")
            if cancel.is_set():
                return
            if format_release_date(value) == "—":
                value = None
            if value is not None:
                try:
                    cache_search_release_dates(data_dir, {sid: value})
                except Exception:
                    logging.warning("Chưa lưu được ngày lên Hongguo; vẫn hiển thị ngày vừa đọc")
            if not cancel.is_set():
                events.put(("search_date", (generation, sid, value)))

        while self._search_date_waiting and len(self._search_date_pending) < 3:
            sid = self._search_date_waiting.pop(0)
            self._search_date_attempted.add(sid)
            self._search_date_pending[sid] = self._search_date_pool.submit(work, sid)
        self._update_search_date_status()

    def _apply_search_date(self, generation, sid, value) -> None:
        if self._closed or generation != self._search_date_generation or self._search_tree is None:
            return
        self._search_date_pending.pop(sid, None)
        if sid in self._search_records and format_release_date(value) != "—":
            self._search_release_cache[sid] = value
            self._search_records[sid]["source_visible_at"] = value
            try:
                if self._search_tree.exists(sid):
                    self._search_tree.set(sid, "released", format_release_date(value))
            except tk.TclError:
                return
        self._pump_search_dates()

    def _update_search_date_status(self) -> None:
        missing = [sid for sid, row in self._search_records.items()
                   if format_release_date(row.get("source_visible_at")) == "—"]
        remaining = len(self._search_date_pending) + len(self._search_date_waiting)
        if remaining:
            text = f"Đang lấy ngày… còn {remaining} phim."
            unknown = len(missing) - remaining
            if unknown > 0:
                text += f" {unknown} phim chưa xác nhận được ngày."
        else:
            total = len(self._search_records)
            text = f"Ngày lên Hongguo: {total - len(missing)}/{total} phim."
            if missing:
                text += f" {len(missing)} phim chưa có ngày; có thể bấm Tải lại ngày."
        self._search_date_status_var.set(text)
        if self._search_date_retry_button is not None:
            enabled = not remaining and any(ID_PATTERN.fullmatch(sid) for sid in missing)
            self._search_date_retry_button.configure(state="normal" if enabled else "disabled")

    def retry_search_dates(self) -> None:
        if not self._search_date_pending and not self._search_date_waiting:
            self._start_search_dates(retry=True)

    def _search_selection_changed(self) -> None:
        tree = self._search_tree
        if tree is None:
            return
        try:
            selected = set(tree.selection())
            for key in tree.get_children():
                label = "☑" if key in selected else "☐"
                if tree.set(key, "selected") != label:
                    tree.set(key, "selected", label)
            count = len(selected)
            self._search_selected_count_var.set(f"Đã chọn {count} phim")
            if self._search_choose_button is not None:
                self._search_choose_button.configure(text=f"Thêm {count} phim đã chọn",
                                                     state="normal" if count else "disabled")
            self._select_search_channel()
        except tk.TclError:
            return

    def toggle_search_selection(self, key: str) -> None:
        tree = self._search_tree
        if tree is None or not key or not tree.exists(key):
            return
        if key in tree.selection():
            tree.selection_remove(key)
        else:
            tree.selection_add(key)
        tree.focus(key)
        self._search_selection_changed()

    def select_all_search_results(self) -> None:
        if self._search_tree is not None:
            self._search_tree.selection_set(*self._search_tree.get_children())
            self._search_selection_changed()

    def clear_search_selection(self) -> None:
        if self._search_tree is not None:
            self._search_tree.selection_set(())
            self._search_selection_changed()

    def _on_search_click(self, event):
        tree = self._search_tree
        if (tree is not None and tree.identify_region(event.x, event.y) == "cell"
                and tree.identify_column(event.x) == "#1"):
            key = tree.identify_row(event.y)
            if key:
                tree.focus_set()
                self.toggle_search_selection(key)
            # Stop the class binding from replacing the other selected rows.
            return "break"
        return None

    def _on_search_space(self, _event):
        if self._search_tree is not None:
            self.toggle_search_selection(self._search_tree.focus())
        return "break"

    def _on_search_double_click(self, event):
        tree = self._search_tree
        if tree is None:
            return "break"
        # The first click already toggles a checkbox. The second must never
        # submit all selected movies or run the Treeview class selection code.
        if tree.identify_column(event.x) == "#1":
            return "break"
        if tree.identify_row(event.y) and tree.identify_region(event.x, event.y) in {"tree", "cell"}:
            self.choose_search_result()
        return "break"

    def retry_search_covers(self) -> None:
        """Retry failed images in the current results; keep successes and selection."""
        if self._closed or self._search_tree is None:
            return
        urls = {row.get("cover_url") or "" for row in self._search_records.values()}
        for url in urls:
            if url and url in self._cover_cache and self._cover_cache[url] is None:
                self._request_cover(url, force=True)
        self._apply_search_covers()

    def _select_search_channel(self) -> None:
        tree, editor = self._search_tree, self._search_channel_editor
        if tree is None or editor is None:
            return
        selected = tree.selection()
        row = self._search_records.get(selected[0]) if len(selected) == 1 else None
        if row:
            self._search_channel_label.configure(text="Kênh cho phim: " + row["title"])
            editor.set_movie(series_id=row["series_id"], title=row["title"])
        else:
            self._search_channel_label.configure(text="Chọn một phim để gán kênh; vẫn có thể thêm nhiều phim cùng lúc.")
            editor.set_movie()

    def _refresh_search_remarks(self, *, force=False) -> None:
        tree = self._search_tree
        if self._closed or tree is None:
            return
        now = time.monotonic()
        if not force and now - self._last_search_library_check < 1:
            return
        self._last_search_library_check = now
        try:
            if not tree.winfo_exists():
                return
            revision = download_library.library_revision(self.data_dir)
            if not force and revision == self._search_library_revision:
                return
            marks = download_library.get_download_marks(self.data_dir)
            channels = download_library.get_movie_channels(self.data_dir, [dict(row, key=key)
                for key, row in self._search_records.items() if re.fullmatch(r"\d{8,24}", key)])
            self._search_history_warning = False
            self._search_summary_var.set(self._search_summary_text)
            for key, row in self._search_records.items():
                if tree.exists(key):
                    mark = download_library.mark_for_movie(marks, key, row.get("title") or "")
                    remark = download_library.format_remark(mark, total_count=row.get("episode_count"))
                    if tree.set(key, "remark") != remark:
                        tree.set(key, "remark", remark)
                    channel = channels.get(key, "")
                    if tree.set(key, "channel") != channel:
                        tree.set(key, "channel", channel)
            if self._search_channel_editor:
                self._search_channel_editor.refresh()
            self._search_library_revision = revision
        except tk.TclError:
            return
        except Exception:
            if not self._search_history_warning:
                logging.exception("Không đọc được lịch sử tải cho kết quả tìm phim")
            self._search_history_warning = True
            self._search_summary_var.set(self._search_summary_text +
                                         "\nChưa đọc được lịch sử tải hoặc kênh; giữ dữ liệu lần trước.")

    def _apply_search_covers(self) -> None:
        """Attach only current result URLs; cover workers never retain Tk widgets."""
        tree = self._search_tree
        if tree is None:
            return
        try:
            if not tree.winfo_exists():
                return
            for key, row in self._search_records.items():
                if not tree.exists(key):
                    continue
                url = row.get("cover_url") or ""
                photo = None
                if not url:
                    state, label = "missing", "Chưa có"
                elif url not in self._cover_cache:
                    state, label = "loading", "Đang tải"
                elif self._cover_cache[url] is None:
                    self._request_cover(url)
                    state, label = ("loading", "Đang tải") if url in self._cover_pending else ("failed", "Lỗi ảnh")
                else:
                    if url not in self._search_cover_cache:
                        picture = ImageTk.getimage(self._cover_cache[url])
                        picture.thumbnail((54, 72), Image.Resampling.LANCZOS)
                        self._search_cover_cache[url] = ImageTk.PhotoImage(picture)
                    photo = self._search_cover_cache[url]
                    state, label = str(photo), ""
                marker = (url, state)
                if self._search_cover_states.get(key) == marker:
                    continue
                tree.item(key, image=photo or "", text=label)
                self._search_cover_states[key] = marker
                if photo is not None:
                    self._search_photos[key] = photo
                else:
                    self._search_photos.pop(key, None)
        except tk.TclError:
            # A result window may have been destroyed while old cover requests
            # were still in flight. Their cache remains useful to movie cards.
            return

    def choose_search_result(self) -> None:
        if self._search_tree is None:
            return
        rows = [dict(self._search_records[key], count_origin="search") for key in self._search_tree.selection()
                if key in self._search_records]
        if not rows:
            self._search_selection_changed()
            self.status_var.set("Tích chọn ít nhất một phim để thêm thẻ.")
            return
        self._close_search_results()
        for row in rows:
            self.load_movie(row)

    def _poll(self) -> None:
        if self._closed:
            return
        if self._poll_job is not None:
            try:
                self.after_cancel(self._poll_job)
            except tk.TclError:
                pass
            self._poll_job = None
        cover_changed = False
        try:
            for _ in range(100):
                event, payload = self._events.get_nowait()
                if event == "series":
                    text, series, scanned, origin = payload
                    self._analysis_inputs.discard(text)
                    self._add_draft(series, scanned, origin)
                elif event == "missing_plan":
                    text, series, plan = payload
                    self._analysis_inputs.discard(text)
                    self._enqueue_missing_plan(series, plan)
                elif event == "analysis_error":
                    text, error = payload
                    self._analysis_inputs.discard(text)
                    self.status_var.set(f"Không đọc được phim: {error}")
                elif event == "cover":
                    url, picture = payload
                    self._cover_pending.discard(url)
                    self._cover_cache[url] = ImageTk.PhotoImage(picture) if picture else None
                    if picture is None:
                        self._cover_retry_at[url] = time.monotonic() + COVER_RETRY_SECONDS
                    else:
                        self._cover_retry_at.pop(url, None)
                    cover_changed = True
                elif event == "search_results":
                    self._search_busy = False
                    self.search_button.configure(state="normal")
                    self._show_search_results(*payload)
                elif event == "search_error":
                    self._search_busy = False
                    self.search_button.configure(state="normal")
                    self.status_var.set(f"Không tìm được phim: {payload}")
                elif event == "search_date":
                    self._apply_search_date(*payload)
        except queue.Empty:
            pass
        now = time.monotonic()
        visible = self._is_visible(self)
        active = any(row.get("state") in {"running", "waiting"} for row in self._summaries.values())
        snapshot_interval = .4 if visible and active else 1.0 if visible else 2.0
        if now - self._last_snapshot_at >= snapshot_interval:
            self._refresh_cards(render=visible and self._filter_job is None)
        elif visible and cover_changed:
            for key in self._visible_keys:
                if key in self._cards:
                    self._apply_cover(self._cards[key], self._summaries[key].get("cover_url") or "")
        search_visible = self._is_visible(self._search_window)
        if cover_changed or search_visible and now - self._last_cover_refresh >= 1:
            self._apply_search_covers()
            self._last_cover_refresh = now
        if search_visible:
            self._refresh_search_remarks()
        details_visible = any(self._is_visible(view["window"]) for view in self._details.values())
        if details_visible and now - self._last_detail_refresh >= .5:
            self._refresh_details()
            self._last_detail_refresh = now
        pending_input = bool(self._analysis_inputs or self._search_busy or self._search_date_pending or self._cover_pending)
        delay = 200 if pending_input else 250 if details_visible or search_visible or visible and active else 1000 if visible else 2000
        self._schedule_poll(delay)

    def _schedule_poll(self, delay) -> None:
        if self._closed:
            return
        if self._poll_job is not None:
            try:
                self.after_cancel(self._poll_job)
            except tk.TclError:
                pass
        self._poll_job = self.after(delay, self._poll)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if getattr(self, "source_update_bar", None) is not None:
            self.source_update_bar.close()
        for name in ("_poll_job", "_filter_job", "_map_job"):
            if getattr(self, name, None):
                try:
                    self.after_cancel(getattr(self, name))
                except tk.TclError:
                    pass
                setattr(self, name, None)
        self._close_search_results()
        for window in list(self._download_dialogs.values()):
            try:
                window.destroy()
            except tk.TclError:
                pass
        self._download_dialogs.clear()
        for key in list(self._details):
            self._close_details(key)
        self._cover_pool.shutdown(wait=False, cancel_futures=True)
        self._analysis_pool.shutdown(wait=False, cancel_futures=True)
        self._search_date_pool.shutdown(wait=False, cancel_futures=True)
        self._analysis_inputs.clear()
        try:
            self._queue.close()
        finally:
            close_playback_client()

    def _on_destroy(self, event) -> None:
        if event.widget is self:
            self.close()

