"""Daily releases, rankings and local-library updates from either Hongguo source."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from copy import deepcopy
import io
import logging
import math
import os
from pathlib import Path
import queue
import re
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk
import urllib.request
import webbrowser

from PIL import Image, ImageOps, ImageTk

import hongguo_hg_bridge as hg
import hongguo_app_discovery as app_source
import hongguo_download_library as download_library
import hongguo_windows
from hongguo_channel_ui import edit_movie_channel
from hongguo_daily import CONTENT_LABELS, DEFAULT_TYPES, DailyStore
from hongguo_hot_ui import COVER_SIZE, format_count, parse_day
from hongguo_labels import genre_labels, rank_label, normalize_genre_search
from hongguo_watch import has_later_season_marker

MODE_DAY = "Phim mới theo ngày"
LEGACY_MODE_SEASONS = "🆕 Mùa mới của bộ đang làm"
LEGACY_LOCAL_MODE_SEASONS = "Phim trên máy có cập nhật"
MODE_SEASONS = "Phim theo dõi có cập nhật"
MODE_RANK = "🏆 Bảng xếp hạng"
MODE_RECOMMENDATIONS = "Đề xuất nên làm"
MODES = (MODE_DAY, MODE_SEASONS, MODE_RANK, MODE_RECOMMENDATIONS)
COLUMNS = (
    ("rank", "Hạng", 110), ("time", "Giờ lên", 105), ("serial", "STT", 100),
    ("title", "Tên phim", 330), ("remark", "Remark", 195),
    ("channel", "Kênh", 105), ("kind", "Loại", 85),
    ("tags", "Thể loại", 285), ("episodes", "Tập", 50), ("score", "Điểm Hongguo", 105), ("plays", "Xem (nguồn app)", 135),
    ("collects", "Lưu", 75), ("likes", "Thích", 85), ("note", "Ghi chú", 230),
)
DAY_DISPLAY = tuple(column[0] for column in COLUMNS[:4]) + ("recommendation", "delta", "growth") + tuple(column[0] for column in COLUMNS[4:])
RECOMMENDATION_COLUMNS = (("recommendation", "Điểm đề xuất", 125), ("growth", "Lưu/phút", 105),
                          ("age", "Tuổi lúc đo", 160),
                          ("reason", "Lý do", 270), ("delta", "Δ Điểm", 105))
RECOMMENDATION_DISPLAY = ("serial", "title", "rank", "age", "recommendation", "delta", "growth", "reason", "episodes", "collects", "likes",
                          "remark", "channel", "time", "kind", "tags", "score", "plays", "note")
RANGES = {"1 ngày": 1, "3 ngày": 3, "7 ngày": 7, "14 ngày": 14}
AUTO_MINUTES = 30
DAY_BUTTONS = 7
SCAN_SCOPE = "phim lên nguồn hôm nay · theo bộ lọc đang chọn"
SOURCE_HG = "hg"
SOURCE_APP = "official-app"
SOURCE_LABELS = {SOURCE_HG: "app HG", SOURCE_APP: "ứng dụng Hongguo"}
SCORE_LEGEND = ("Điểm = tổng lượt lưu ÷ tuổi phim tính bằng phút tại lúc đo. Ví dụ: 250 lưu / 25 phút = 10 điểm. "
                "Có điểm từ lần đo đầu khi biết lượt lưu và tuổi phim lớn hơn 0; —: thiếu dữ liệu. "
                "Δ Điểm: thay đổi lưu/phút giữa hai lần đo của phim; bấm cột để xếp mức tăng. "
                "*: điểm đã lưu; chọn phim xem giờ đo.")


def format_recommendation_number(value, *, approximate: bool = False, retained: bool = False) -> str:
    if type(value) not in (int, float) or not math.isfinite(value):
        return "—"
    precision = 4 if 0 < abs(value) < .01 else 2
    return ("≈" if approximate else "") + f"{value:.{precision}f}".replace(".", ",") + ("*" if retained else "")


def format_score_delta(value, *, approximate: bool = False, retained: bool = False) -> str:
    if type(value) not in (int, float) or not math.isfinite(value):
        return "—"
    precision = 4 if 0 < abs(value) < .01 else 2
    text = f"{value:+.{precision}f}" if value else "0,00"
    return ("≈" if approximate else "") + text.replace(".", ",").replace("-", "−") + ("*" if retained else "")


def format_measurement_time(value) -> str:
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is not None and stamp.utcoffset() is not None:
            return stamp.astimezone().strftime("%d/%m/%Y %H:%M")
    except (TypeError, ValueError, OverflowError, OSError):
        pass
    return "—"


def merge_metric_observations(items, updates) -> list[dict]:
    """One observation per exact ID from this response, without cached values."""
    merged = {}
    for group in (items, updates):
        for row in group or ():
            if not isinstance(row, dict):
                continue
            sid = row.get("series_id")
            if not isinstance(sid, str) or not re.fullmatch(r"[0-9]{8,24}", sid):
                continue
            target = merged.setdefault(sid, {"series_id": sid})
            target.update({key: value for key, value in row.items() if value is not None})
    return [row for row in merged.values() if not row.get("portrait")]


def format_movie_age(row: dict) -> str:
    if row.get("tracking_finished"):
        return "Đã qua 48 giờ"
    age = row.get("age_hours")
    if type(age) not in (int, float) or not math.isfinite(age) or age < 0:
        return "—"
    if age > 48:
        return "Đã qua 48 giờ"
    label = f"{age:.1f}".rstrip("0").rstrip(".").replace(".", ",") + " giờ"
    group = row.get("age_group")
    return label + (f" · {group}" if isinstance(group, str) and group else "")


def _genre_keys(values) -> tuple[str, ...]:
    if not isinstance(values, (list, tuple, set)):
        return ()
    return tuple(sorted({value.strip() for value in values if isinstance(value, str) and value.strip()}))


class _GenreExclusionDialog(tk.Toplevel):
    """Search all raw tags while only mounting the visible native checkboxes."""
    ROW_HEIGHT = 30

    def __init__(self, parent, options, selected, on_apply):
        super().__init__(parent)
        self.title("Thể loại không muốn xem")
        self.transient(parent.winfo_toplevel())
        self.geometry("640x540")
        self.minsize(480, 340)
        self._on_apply = on_apply
        self.draft = set(_genre_keys(selected))
        self.keys = _genre_keys([*options, *self.draft])
        self.labels = {key: genre_labels([key]) for key in self.keys}
        self.search_text = {key: normalize_genre_search(self.labels[key]) for key in self.keys}
        self.query_var = tk.StringVar()
        self.count_var = tk.StringVar()
        self.visible_keys = self.keys
        self._rows = []
        ttk.Label(self, text="Đánh dấu để ẩn phim có bất kỳ thể loại nào được chọn.",
                  padding=(12, 12, 12, 6)).pack(anchor="w")
        ttk.Label(self, text="Tìm thể loại (Việt / Trung):", padding=(12, 0, 12, 4)).pack(anchor="w")
        search = ttk.Entry(self, textvariable=self.query_var)
        search.pack(fill="x", padx=12, pady=(0, 6))
        ttk.Label(self, textvariable=self.count_var, padding=(12, 0, 12, 6)).pack(anchor="w")
        body = ttk.Frame(self)
        body.pack(fill="both", expand=True, padx=12)
        self.canvas = tk.Canvas(body, highlightthickness=0, borderwidth=0)
        scrollbar = ttk.Scrollbar(body, orient="vertical", command=self._scroll)
        self.canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.canvas.bind("<Configure>", lambda _event: self._render())
        self.canvas.bind("<MouseWheel>", self._wheel)
        buttons = ttk.Frame(self, padding=12)
        buttons.pack(fill="x")
        self.clear_button = ttk.Button(buttons, text="Bỏ chọn tất cả", command=self.clear_all)
        self.clear_button.pack(side="left")
        self.apply_button = ttk.Button(buttons, text="Áp dụng", command=self.apply)
        self.apply_button.pack(side="right")
        self.cancel_button = ttk.Button(buttons, text="Hủy", command=self.destroy)
        self.cancel_button.pack(side="right", padx=(0, 8))
        self.bind("<Escape>", lambda _event: self.destroy())
        self.query_var.trace_add("write", lambda *_args: self._filter())
        self._filter()
        self.grab_set()
        search.focus_set()

    def _count(self):
        self.count_var.set(f"Đã chọn {len(self.draft)} thể loại · {len(self.visible_keys)}/{len(self.keys)} mục")

    def _filter(self):
        query = normalize_genre_search(self.query_var.get())
        self.visible_keys = tuple(key for key in self.keys if query in self.search_text[key])
        self.canvas.yview_moveto(0)
        self._render()

    def _render(self):
        height = max(1, self.canvas.winfo_height())
        width = max(1, self.canvas.winfo_width())
        self.canvas.configure(scrollregion=(0, 0, width, len(self.visible_keys) * self.ROW_HEIGHT))
        first = max(0, int(self.canvas.canvasy(0)) // self.ROW_HEIGHT)
        keys = self.visible_keys[first:first + height // self.ROW_HEIGHT + 2]
        while len(self._rows) < len(keys):
            variable = tk.BooleanVar()
            button = ttk.Checkbutton(self.canvas, variable=variable)
            button.bind("<MouseWheel>", self._wheel)
            item = self.canvas.create_window(0, 0, anchor="nw", window=button)
            self._rows.append((item, button, variable))
        for offset, (item, button, variable) in enumerate(self._rows):
            if offset >= len(keys):
                self.canvas.itemconfigure(item, state="hidden")
                continue
            key = keys[offset]
            variable.set(key in self.draft)
            button.configure(text=self.labels[key], command=lambda key=key, variable=variable: self._toggle(key, variable.get()))
            self.canvas.coords(item, 0, (first + offset) * self.ROW_HEIGHT)
            self.canvas.itemconfigure(item, state="normal", width=width, height=self.ROW_HEIGHT)
        self._count()

    def _toggle(self, key, checked):
        if checked:
            self.draft.add(key)
        else:
            self.draft.discard(key)
        self._count()

    def _scroll(self, *args):
        self.canvas.yview(*args)
        self._render()

    def _wheel(self, event):
        if event.delta:
            self._scroll("scroll", -1 if event.delta > 0 else 1, "units")
        return "break"

    def clear_all(self):
        self.draft.clear()
        self._render()

    def apply(self):
        self._on_apply(tuple(sorted(self.draft)))
        self.destroy()


def update_kind(row: dict) -> str:
    return row.get("update_kind") or ("new_season" if row.get("new_season") or row.get("tracking_new_season") else "")


def matches_new_or_updated(row: dict) -> bool:
    """Release scope defines newness; downloading a first season never hides it."""
    if update_kind(row):
        return True
    return (row.get("season") or 1) <= 1 and not has_later_season_marker(row.get("title") or "")


def tracking_channels_text(row: dict) -> str:
    return ", ".join(dict.fromkeys(channel.strip() for channel in row.get("tracking_channels", ())
                                  if isinstance(channel, str) and channel.strip()))


def season_update_note(row: dict) -> str:
    text = "Mùa mới"
    if row.get("local_season") is not None:
        text += f" · máy đang có mùa {row['local_season']}"
    elif row.get("tracked_season") is not None:
        text += f" · đã theo dõi đến mùa {row['tracked_season']}"
    channels = tracking_channels_text(row)
    if channels:
        text += f" · Kênh: {channels}"
    return text


def episode_update_note(row: dict) -> str:
    machine = "máy ghi nhận" if row.get("local_count_origin") == "metadata" else "máy có"
    return f"Thêm tập: {machine} {row.get('local_episode_count', '—')} / nguồn có {row.get('episode_count', '—')}"


def local_note(row: dict) -> str:
    notes = []
    if row.get("season_following", True) is False:
        notes.append("Đã bỏ theo dõi bộ")
    if update_kind(row) == "more_episodes":
        notes.append(("✓ Đã xem · " if row.get("seen") else "➕ ") + episode_update_note(row))
    elif update_kind(row) == "new_season":
        notes.append(("✓ Đã xem · " if row.get("seen") else "🆕 ") + season_update_note(row))
    elif row.get("on_local"):
        notes.append("Đã có trên máy")
    if row.get("rank_badges"):
        notes.append("🔥 BXH: " + rank_badges_text(row))
    if row.get("badge"):
        notes.append(row["badge"])
    if row.get("source") == SOURCE_APP and row.get("width") is None and row.get("height") is None:
        notes.append("Chưa rõ khung hình")
    return " · ".join(notes)


def _rank_move(change) -> str:
    if change == "new":
        return " ✦"
    if isinstance(change, int) and change:
        return f" {'▲' if change > 0 else '▼'}{abs(change)}"
    return ""


def rank_text(row: dict) -> str:
    badges = row.get("rank_badges")
    if badges:
        # Outside the ranking view: best current position and its board.
        best = badges[0]
        more = f" +{len(badges) - 1}" if len(badges) > 1 else ""
        return f"🔥{best['position']} {best['board'].removesuffix('榜')}{_rank_move(best.get('change'))}{more}"
    return str(row.get("position") or "—") + _rank_move(row.get("rank_change"))


def rank_badges_text(row: dict) -> str:
    """Every board the film is currently on, e.g. 'Top 3 热播榜 (Thịnh hành) ▲2'."""
    return " · ".join(f"Top {item['position']} {rank_label(item['label'])}{_rank_move(item.get('change'))}"
                      for item in row.get("rank_badges") or ())


def attach_rank_badges(rows, badges) -> None:
    for row in rows:
        items = badges.get(str(row.get("series_id")))
        row["rank_badges"] = items or []
        if items:
            row["position"], row["rank_change"] = items[0]["position"], items[0].get("change")


class HongguoDailyPanel(ttk.Frame):
    def __init__(self, parent, data_dir, library_root=None, on_download=None, *, downloads_enabled=True) -> None:
        super().__init__(parent, style="Panel.TFrame", padding=12)
        self.downloads_enabled = bool(downloads_enabled)
        self.on_download = on_download if self.downloads_enabled else None
        self.store = DailyStore(data_dir, library_root)
        saved = self.store.get_meta("ui", {}) or {}
        self.scan_source = saved.get("scan_source") if saved.get("scan_source") in SOURCE_LABELS else SOURCE_APP
        self.scan_source_var = tk.StringVar(value=f"Tự quét mỗi {AUTO_MINUTES} phút: ứng dụng Hongguo · {SCAN_SCOPE}")
        types = [t for t in saved.get("types") or DEFAULT_TYPES if t in CONTENT_LABELS] or list(DEFAULT_TYPES)
        self.type_vars = {key: tk.BooleanVar(value=key in types) for key in CONTENT_LABELS}
        saved_mode = (MODE_SEASONS if saved.get("mode") in {LEGACY_MODE_SEASONS, LEGACY_LOCAL_MODE_SEASONS}
                      else saved.get("mode"))
        self.mode_var = tk.StringVar(value=saved_mode if saved_mode in MODES else MODE_DAY)
        boards = [key for key in self.store.get_meta("rank_lists", None) or hg.DEFAULT_RANKS if key in hg.RANKS]
        self.boards = boards or list(hg.DEFAULT_RANKS)
        self.rank_var = tk.StringVar(value=rank_label(hg.RANKS[saved["rank"]][3] if saved.get("rank") in self.boards
                                                    else hg.RANKS[self.boards[0]][3]))
        self.day_var = tk.StringVar(value=f"{date.today():%d/%m/%Y}")
        self.range_var = tk.StringVar(value=saved.get("range", "1 ngày"))
        self.query_var = tk.StringVar()
        self._genre_choices = {"Tất cả thể loại": ""}
        self.genre_var = tk.StringVar(value="Tất cả thể loại")
        self._saved_genre = saved.get("genre", "")
        self.excluded_genres = _genre_keys(saved.get("excluded_genres", ()))
        self.over_80_episodes_var = tk.BooleanVar(value=saved.get("over_80_episodes") is True)
        self.over_100_collects_var = tk.BooleanVar(value=saved.get("over_100_collects") is True)
        self.only_ranked_var = tk.BooleanVar(value=saved.get("only_ranked") is True)
        self.only_new_or_updated_var = tk.BooleanVar(value=saved.get("only_new_or_updated") is True)
        self._genre_dialog = None
        self.excluded_genres_var = tk.StringVar()
        self.excluded_var = tk.BooleanVar(value=False)
        self.show_seen_var = tk.BooleanVar(value=False)
        self.auto_var = tk.BooleanVar(value=bool(saved.get("auto", True)))
        self.status_var = tk.StringVar()
        self.progress_var = tk.StringVar()
        self.hg_var = tk.StringVar(value="⚪ Đang kiểm tra app HG…")
        self.records: dict[str, dict] = {}
        self._row_display: dict[str, tuple] = {}
        self._detail_state = None
        self._download_marks = {}
        self._library_revision = None
        self._last_library_check = 0.0
        self._library_warning = ""
        self._channels = {}
        self._family_numbers = {}
        self._channel_warning = ""
        self.sort_key, self.sort_reverse = "time", True
        self.busy = False
        self.connected = False
        self._events: queue.Queue = queue.Queue()
        self._cover_cache: dict[str, Image.Image | None] = {}
        self._cover_id: str | None = None
        self.cover_photo = None
        self._auto_job = None
        self._poll_job = None
        self._hg_job = None
        self._search_job = None
        self._delta_job = None
        self._delta_markers = []
        self._delta_marker_rows = {}
        self._closed = False
        self._scan_cancel = threading.Event()
        self._scan_thread = None
        self._active_source = self.scan_source
        self._view_lock = threading.Lock()
        self._view_request = 0
        self._view_state = {"pending": None, "running": False, "closed": False}
        self._view_thread = None
        self._view_loading = False
        self._library_thread = None
        self._build()
        self._mode_changed(save=False)
        self._poll_job = self.after(150, self._poll)
        self._hg_job = self.after(500, self._check_hg)
        self._schedule_auto()
        self.bind("<Destroy>", self._on_destroy, add=True)

    # ------------------------------------------------------------ layout
    def _build(self) -> None:
        ttk.Label(self, text="⚡ Phim mới theo ngày", style="Section.TLabel").pack(anchor="w")
        ttk.Label(self, style="Sub.TLabel", wraplength=1150, text=(
            "Ứng dụng Hongguo / tự quét: phim lên nguồn hôm nay theo bộ lọc đang chọn. "
            "Hiện phim mới trước, cập nhật chỉ số phim đã lưu sau. "
            "Quét theo ngày chỉ cập nhật chỉ số trong khoảng ngày đã chọn; chọn ngày cũ rồi quét để cập nhật ngày đó. "
            "Tự quét mỗi 30 phút không cần mở app HG; nút HG đọc danh mục hiện có của app HG. "
            "Lọc Hoạt hình và Phim AI; bỏ phim đã xác định là màn dọc."
        )).pack(anchor="w", pady=(4, 8))

        toolbar = ttk.Frame(self, style="Panel.TFrame")
        toolbar.pack(fill="x", pady=(0, 6))
        self.scan_button = ttk.Button(toolbar, text="🔄 Quét app HG", command=lambda: self.scan_now(source=SOURCE_HG))
        self.scan_button.pack(side="left")
        self.app_scan_button = ttk.Button(toolbar, text="Quét từ ứng dụng Hongguo", command=self.scan_from_app)
        self.app_scan_button.pack(side="left", padx=(8, 0))
        self.rank_button = ttk.Button(toolbar, text="🏆 Cập nhật bảng xếp hạng",
                                      command=lambda: self.scan_now(force_ranks=True, refresh_rank_stats=True))
        self.rank_button.pack(side="left", padx=(8, 0))
        if self.downloads_enabled:
            ttk.Button(toolbar, text="Tìm phim để tải", command=self.find_movie_to_download).pack(side="left", padx=(8, 0))
        self.stop_scan_button = ttk.Button(toolbar, text="Dừng quét", command=self.cancel_scan, state="disabled")
        self.stop_scan_button.pack(side="left", padx=(8, 0))
        ttk.Checkbutton(toolbar, text=f"Tự quét mỗi {AUTO_MINUTES} phút", variable=self.auto_var,
                        command=self._auto_changed).pack(side="right")
        connection_bar = ttk.Frame(self, style="Panel.TFrame")
        connection_bar.pack(fill="x", pady=(0, 6))
        ttk.Button(connection_bar, text="Mở app HG (đọc ké)", command=self.open_hg).pack(side="left")
        ttk.Button(connection_bar, text="📁 Chọn file app HG…", command=self.choose_hg_exe).pack(side="left", padx=(4, 0))
        self.hg_path_var = tk.StringVar()
        self._show_hg_path()
        ttk.Label(connection_bar, textvariable=self.hg_path_var, style="Sub.TLabel").pack(side="left", padx=(8, 0))
        ttk.Label(connection_bar, textvariable=self.hg_var, style="Sub.TLabel").pack(side="left", padx=(12, 0))
        ttk.Label(self, textvariable=self.scan_source_var, style="Sub.TLabel").pack(anchor="w")
        # Keep status messages on one line so longer updates do not move the controls/table.
        ttk.Label(self, textvariable=self.progress_var, style="Sub.TLabel").pack(anchor="w")
        ttk.Label(self, textvariable=self.status_var, style="Sub.TLabel").pack(anchor="w", pady=(2, 6))

        nav = ttk.Frame(self, style="Panel.TFrame")
        nav.pack(fill="x", pady=(0, 6))
        ttk.Label(nav, text="Xem:", style="Sub.TLabel").pack(side="left")
        mode = ttk.Combobox(nav, values=MODES, textvariable=self.mode_var, state="readonly", width=26)
        mode.pack(side="left", padx=(6, 10))
        mode.bind("<<ComboboxSelected>>", lambda _e: self._mode_changed())
        self.day_box = ttk.Frame(nav, style="Panel.TFrame")
        ttk.Button(self.day_box, text="◀", width=3, command=lambda: self.shift_day(-1)).pack(side="left", padx=(0, 2))
        entry = ttk.Entry(self.day_box, textvariable=self.day_var, width=12)
        entry.pack(side="left")
        entry.bind("<Return>", lambda _e: self.refresh())
        entry.bind("<FocusOut>", lambda _e: self.refresh())
        ttk.Button(self.day_box, text="▶", width=3, command=lambda: self.shift_day(1)).pack(side="left", padx=(2, 6))
        ttk.Button(self.day_box, text="Hôm nay", command=self.go_today).pack(side="left")
        ttk.Label(self.day_box, text="Khoảng:", style="Sub.TLabel").pack(side="left", padx=(10, 4))
        span = ttk.Combobox(self.day_box, values=tuple(RANGES), textvariable=self.range_var, state="readonly", width=8)
        span.pack(side="left")
        span.bind("<<ComboboxSelected>>", lambda _e: self._save_and_refresh())
        self.rank_box = ttk.Frame(nav, style="Panel.TFrame")
        self.rank_combo = ttk.Combobox(self.rank_box, values=[rank_label(hg.RANKS[key][3]) for key in self.boards],
                                       textvariable=self.rank_var, state="readonly", width=42)
        self.rank_combo.pack(side="left")
        self.rank_combo.bind("<<ComboboxSelected>>", lambda _e: self._save_and_refresh())
        ttk.Button(self.rank_box, text="Chọn bảng…", command=self.choose_boards).pack(side="left", padx=(6, 0))
        self.recommendation_box = ttk.Frame(nav, style="Panel.TFrame")
        ttk.Label(self.recommendation_box, text="Xếp hạng điểm", style="Sub.TLabel").pack(side="left", padx=(8, 6))
        ttk.Button(self.recommendation_box, text="Chọn bảng…", command=self.choose_boards).pack(side="left")
        self.filter_bar = ttk.Frame(self, style="Panel.TFrame")
        self.filter_bar.pack(fill="x", pady=(0, 6))
        ttk.Label(self.filter_bar, text="Thể loại:", style="Sub.TLabel").pack(side="left")
        self.genre_combo = ttk.Combobox(self.filter_bar, textvariable=self.genre_var,
                                        state="readonly", width=37, height=16)
        self.genre_combo.pack(side="left", padx=(6, 10))
        self.genre_combo.bind("<<ComboboxSelected>>", lambda _e: self._save_and_refresh())
        ttk.Label(self.filter_bar, text="Tìm tên / thể loại:", style="Sub.TLabel").pack(side="left")
        search = ttk.Entry(self.filter_bar, textvariable=self.query_var, width=26)
        search.pack(side="left", padx=(0, 10))
        search.bind("<KeyRelease>", lambda _e: self._search_later())
        if self.downloads_enabled:
            search.bind("<Return>", lambda _e: self.find_movie_to_download())
            self.hongguo_search_button = ttk.Button(
                self.filter_bar, text="Quét trên Hongguo", command=self.find_movie_to_download)
            self.hongguo_search_button.pack(side="left", padx=(0, 10))
        self.excluded_genres_button = ttk.Button(self.filter_bar, textvariable=self.excluded_genres_var,
                                                 command=self.choose_excluded_genres)
        self.excluded_genres_button.pack(side="left", padx=(0, 8))
        self._update_excluded_genres_label()
        self.filter_options = ttk.Frame(self, style="Panel.TFrame")
        self.filter_options.pack(fill="x", pady=(0, 6))
        self.over_80_episodes_check = ttk.Checkbutton(
            self.filter_options, text="Trên 80 tập", variable=self.over_80_episodes_var,
            command=self._save_and_refresh)
        self.over_80_episodes_check.pack(side="left")
        self.over_100_collects_check = ttk.Checkbutton(
            self.filter_options, text="Lượt lưu trên 100", variable=self.over_100_collects_var,
            command=self._save_and_refresh)
        self.over_100_collects_check.pack(side="left", padx=(16, 0))
        self.only_ranked_check = ttk.Checkbutton(
            self.filter_options, text="🔥 Chỉ phim đang nằm BXH", variable=self.only_ranked_var,
            command=self._save_and_refresh)
        self.only_ranked_check.pack(side="left", padx=(16, 0))
        self.only_new_or_updated_check = ttk.Checkbutton(
            self.filter_options, text="Chỉ phim mới / có phần mới",
            variable=self.only_new_or_updated_var, command=self._save_and_refresh)
        self.only_new_or_updated_check.pack(side="left", padx=(16, 0))
        self.type_box = ttk.Frame(self.filter_options, style="Panel.TFrame")
        self.type_box.pack(side="right")
        for key, label in CONTENT_LABELS.items():
            ttk.Checkbutton(self.type_box, text=label, variable=self.type_vars[key],
                            command=self._save_and_refresh).pack(side="left", padx=(0, 6))

        self.days_frame = ttk.Frame(self, style="Panel.TFrame")
        self.days_frame.pack(fill="x", pady=(0, 8))

        self.score_legend = ttk.Label(self, text=SCORE_LEGEND, style="Sub.TLabel", wraplength=1120)

        frame = ttk.Frame(self, style="Panel.TFrame")
        self._content_frame = frame
        frame.pack(fill="both", expand=True)
        preview = ttk.Frame(frame, style="Panel.TFrame", padding=(10, 0, 0, 0), width=COVER_SIZE[0] + 30)
        preview.pack(side="right", fill="y")
        preview.pack_propagate(False)
        self.cover_label = ttk.Label(preview, text="Chọn một phim để xem ảnh bìa.", style="Sub.TLabel",
                                     wraplength=COVER_SIZE[0], anchor="center", compound="top")
        self.cover_label.pack(anchor="n", fill="x")
        self.cover_title = tk.Text(preview, height=2, wrap="char", relief="flat", borderwidth=0,
                                   font=("Microsoft YaHei UI", 11), cursor="xterm")
        self.cover_title.pack(anchor="n", fill="x", pady=(8, 4))
        self.cover_title.bind("<Key>", lambda e: None if e.state & 0x4 and e.keysym.lower() == "c" else "break")
        self.copy_button = ttk.Button(preview, text="📋 Copy tên phim", command=self.copy_cover_title, state="disabled")
        self.copy_button.pack(anchor="n", fill="x")
        self.download_button = self.missing_button = None
        if self.downloads_enabled:
            self.download_button = ttk.Button(preview, text="⬇ Tải phim", style="Primary.TButton",
                                              command=self.download_selected_movie, state="disabled")
            self.download_button.pack(anchor="n", fill="x", pady=(6, 0))
            self.missing_button = ttk.Button(preview, text="Tải tập còn thiếu",
                                             command=self.download_missing_movies, state="disabled")
            self.missing_button.pack(anchor="n", fill="x", pady=(4, 0))
        self.channel_button = ttk.Button(preview, text="Chọn kênh…", command=self.choose_movie_channel,
                                         state="disabled")
        self.channel_button.pack(anchor="n", fill="x", pady=(4, 0))
        self.intro = tk.Text(preview, height=10, wrap="word", relief="flat", borderwidth=0,
                             font=("Microsoft YaHei UI", 9), cursor="arrow")
        self.intro.pack(anchor="n", fill="both", expand=True, pady=(8, 0))
        self.intro.bind("<Key>", lambda e: None if e.state & 0x4 and e.keysym.lower() == "c" else "break")

        table = ttk.Frame(frame, style="Panel.TFrame")
        table.pack(side="left", fill="both", expand=True)
        self.tree = ttk.Treeview(table, columns=[c[0] for c in COLUMNS + RECOMMENDATION_COLUMNS],
                                 displaycolumns=[c[0] for c in COLUMNS], show="headings", selectmode="extended",
                                 style="Hongguo.Treeview")
        for key, title, width in COLUMNS + RECOMMENDATION_COLUMNS:
            self.tree.heading(key, text=title, command=lambda key=key: self.sort_by(key))
            minimum = {"title": 180, "remark": 170, "channel": 90, "tags": 130, "note": 120,
                       "recommendation": 120, "delta": 85, "growth": 90, "age": 135, "reason": 200}.get(key, min(45, width))
            self.tree.column(key, width=width, minwidth=minimum, stretch=key in {"title", "tags", "note", "reason"},
                             anchor="w" if key in {"title", "remark", "channel", "tags", "kind", "note",
                                                    "recommendation", "delta", "growth", "age", "reason"} else "center")
        self.tree.tag_configure("new_season", background="#fff1b8")
        self.tree.tag_configure("ranked", background="#ffe8dc")
        scroll = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        self.horizontal_scroll = ttk.Scrollbar(table, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=lambda *args: self._delta_scroll(scroll, *args),
                            xscrollcommand=lambda *args: self._delta_scroll(self.horizontal_scroll, *args))
        self.tree.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        self.horizontal_scroll.grid(row=1, column=0, sticky="ew")
        table.rowconfigure(0, weight=1)
        table.columnconfigure(0, weight=1)
        self.tree.bind("<<TreeviewSelect>>", lambda _e: self.show_selected())
        self.tree.bind("<<TreeviewSelect>>", self._schedule_delta_indicators, add=True)
        self.tree.bind("<Configure>", self._schedule_delta_indicators, add=True)
        self.tree.bind("<Map>", self._schedule_delta_indicators, add=True)
        self.tree.bind("<FocusIn>", self._schedule_delta_indicators, add=True)
        self.tree.bind("<FocusOut>", self._schedule_delta_indicators, add=True)
        self.tree.bind("<Double-1>", self._double_click_movie)
        self.tree.bind("<Control-c>", self.copy_titles)
        self.tree.bind("<Control-C>", self.copy_titles)
        self.tree.bind("<Delete>", lambda _e: self.exclude_selected())

        buttons = ttk.Frame(self, style="Panel.TFrame", padding=(0, 8, 0, 0))
        # Reserve the action rows before the table consumes the remaining height.
        buttons.pack(side="bottom", fill="x", before=self._content_frame)
        ttk.Button(buttons, text="Mở phim trên Hongguo", command=self.open_movie).pack(side="left")
        ttk.Button(buttons, text="Copy tên phim (Ctrl+C)", command=self.copy_titles).pack(side="left", padx=(8, 0))
        self.exclude_button = ttk.Button(buttons, text="🚫 Loại trừ phim đã chọn", command=self.exclude_selected)
        self.exclude_button.pack(side="left", padx=(24, 0))
        self.excluded_check = ttk.Checkbutton(buttons, text="Xem danh sách loại trừ", variable=self.excluded_var,
                                              command=self._excluded_toggled)
        self.excluded_check.pack(side="left", padx=(12, 0))
        self.unexclude_button = ttk.Button(buttons, text="↩ Bỏ loại trừ", command=self.unexclude_selected)
        self.excluded_note = ttk.Label(buttons, style="Sub.TLabel")
        self.excluded_note.pack(side="left", padx=(12, 0))
        following_box = ttk.Frame(self, style="Panel.TFrame", padding=(0, 4, 0, 0))
        following_box.pack(side="bottom", fill="x", before=buttons)
        self.following_button = ttk.Button(following_box, text="Bỏ theo dõi bộ này",
                                            command=self.toggle_season_following, state="disabled")
        self.following_button.pack(side="left")
        self.watch_serial_button = ttk.Button(following_box, text="STT theo dõi…",
                                               command=self.edit_watch_serial, state="disabled")
        self.watch_serial_button.pack(side="left", padx=(6, 0))
        self.following_hint = ttk.Label(following_box,
            text="Bật/tắt thông báo cho cả bộ và các mùa sau; giữ phim và lịch sử tải.", style="Sub.TLabel")
        self.following_hint.pack(side="left", padx=(8, 0))
        # Share the row in Updates mode so details retain their vertical space.
        self.seen_box = ttk.Frame(following_box, style="Panel.TFrame")
        ttk.Button(self.seen_box, text="✓ Đánh dấu đã xem", command=self.mark_seen).pack(side="left")
        ttk.Button(self.seen_box, text="✓ Tất cả đã xem", command=self.mark_all_seen).pack(side="left", padx=(6, 0))
        ttk.Checkbutton(self.seen_box, text="Hiện cả cập nhật đã xem", variable=self.show_seen_var,
                        command=self.refresh).pack(side="left", padx=(10, 0))
        ttk.Button(self.seen_box, text="↺ Bỏ đã xem", command=self.unmark_seen).pack(side="left", padx=(6, 0))

    # ------------------------------------------------------------ view state
    def _types(self) -> list[str]:
        return [key for key, var in self.type_vars.items() if var.get()]

    def _rank_key(self) -> str:
        return next((key for key in self.boards if rank_label(hg.RANKS[key][3]) == self.rank_var.get()), self.boards[0])

    def _genre_key(self) -> str:
        return self._genre_choices.get(self.genre_var.get(), "")

    def _update_excluded_genres_label(self) -> None:
        self.excluded_genres_var.set(f"Ẩn thể loại ({len(self.excluded_genres)})…")

    def choose_excluded_genres(self) -> None:
        if self._genre_dialog is not None and self._genre_dialog.winfo_exists():
            self._genre_dialog.lift()
            return
        self._genre_dialog = _GenreExclusionDialog(self, self.store.genre_options(), self.excluded_genres,
                                                   self._apply_excluded_genres)

    def _apply_excluded_genres(self, selected) -> None:
        self.excluded_genres = _genre_keys(selected)
        self._update_excluded_genres_label()
        self._save_and_refresh()

    def _refresh_genres(self) -> None:
        selected = self._saved_genre or self._genre_key()
        self._apply_genres(self.store.genre_options(), selected)

    def _apply_genres(self, options, selected) -> None:
        self._saved_genre = ""
        self._genre_choices = {"Tất cả thể loại": ""}
        for raw in options:
            self._genre_choices[genre_labels([raw])] = raw
        if selected and selected not in self._genre_choices.values():
            self._genre_choices[genre_labels([selected])] = selected
        self.genre_combo.configure(values=list(self._genre_choices))
        self.genre_var.set(next(label for label, raw in self._genre_choices.items() if raw == selected))

    def choose_boards(self) -> None:
        """Pick the HG rankings to follow; fewer boards means faster scans."""
        window = tk.Toplevel(self)
        window.title("Chọn bảng xếp hạng theo dõi")
        window.transient(self.winfo_toplevel())
        ttk.Label(window, text="Nguồn ứng dụng Hongguo đọc Top 50 mỗi bảng đã chọn. Bảng chưa hỗ trợ sẽ giữ dữ liệu cũ.\n"
                               "Bảng “Tất cả” trộn mọi loại; phim người đóng và phim dọc vẫn tự bị bỏ.",
                  padding=10).pack(anchor="w")
        variables = {}
        groups: dict[str, list[str]] = {}
        for key, (_, _, _, label) in hg.RANKS.items():
            groups.setdefault(label.split(" · ")[0], []).append(key)
        body = ttk.Frame(window, padding=(10, 0, 10, 10))
        body.pack(fill="both")
        for column, (group, keys) in enumerate(groups.items()):
            box = ttk.LabelFrame(body, text=group, padding=6)
            box.grid(row=0, column=column, sticky="n", padx=4)
            for key in keys:
                variables[key] = tk.BooleanVar(value=key in self.boards)
                ttk.Checkbutton(box, text=rank_label(hg.RANKS[key][3].split(" · ")[1]),
                                variable=variables[key]).pack(anchor="w", pady=2)

        def save() -> None:
            chosen = [key for key, var in variables.items() if var.get()]
            if not chosen:
                messagebox.showinfo("Bảng xếp hạng", "Chọn ít nhất một bảng.", parent=window)
                return
            added = [key for key in chosen if key not in self.boards]
            self.boards = chosen
            self.store.set_meta("rank_lists", chosen)
            self.rank_combo.configure(values=[rank_label(hg.RANKS[key][3]) for key in chosen])
            if self._rank_key() not in chosen or self.rank_var.get() not in self.rank_combo["values"]:
                self.rank_var.set(rank_label(hg.RANKS[(added or chosen)[0]][3]))
            window.destroy()
            self._save_and_refresh()
            if added:
                self.progress_var.set(f"Đã thêm {len(added)} bảng; bấm 🏆 Cập nhật bảng xếp hạng để đọc ngay.")
        ttk.Button(window, text="Lưu", command=save).pack(pady=(0, 10))
        window.grab_set()

    def _save_ui(self) -> None:
        self.store.set_meta("ui", {"types": self._types(), "range": self.range_var.get(), "auto": self.auto_var.get(),
                                   "mode": self.mode_var.get(), "rank": self._rank_key(), "scan_source": self.scan_source,
                                   "genre": self._genre_key(), "excluded_genres": list(self.excluded_genres),
                                   "over_80_episodes": self.over_80_episodes_var.get(),
                                   "over_100_collects": self.over_100_collects_var.get(),
                                   "only_ranked": self.only_ranked_var.get(),
                                   "only_new_or_updated": self.only_new_or_updated_var.get()})

    def _save_and_refresh(self) -> None:
        self._save_ui()
        self.refresh()

    def _search_later(self) -> None:
        if self._closed:
            return
        # Typing fast should not reload the list on every key.
        if getattr(self, "_search_job", None):
            self.after_cancel(self._search_job)
        self._search_job = self.after(250, self.refresh)

    def _mode_changed(self, save: bool = True) -> None:
        mode = self.mode_var.get()
        self.day_box.pack_forget()
        self.rank_box.pack_forget()
        self.recommendation_box.pack_forget()
        self.seen_box.pack_forget()
        self.following_hint.pack_forget()
        if mode == MODE_SEASONS:
            self.seen_box.pack(side="left", fill="x", padx=(12, 0))
        else:
            self.following_hint.pack(side="left", padx=(8, 0))
        if mode in {MODE_DAY, MODE_RECOMMENDATIONS}:
            self.day_box.pack(side="left")
            if mode == MODE_DAY:
                self.days_frame.pack(fill="x", pady=(0, 8), before=self._content_frame)
            else:
                self.days_frame.pack_forget()
                self.recommendation_box.pack(side="left")
        else:
            self.days_frame.pack_forget()
            if mode == MODE_RANK:
                self.rank_box.pack(side="left")
        self.sort_key, self.sort_reverse = (("recommendation", True) if mode in {MODE_DAY, MODE_RECOMMENDATIONS} else
                                           ("rank", False) if mode == MODE_RANK else ("time", True))
        if save:
            self._save_ui()
        self.refresh()

    def _day(self) -> date:
        try:
            return parse_day(self.day_var.get()) or date.today()
        except ValueError:
            self.day_var.set(f"{date.today():%d/%m/%Y}")
            return date.today()

    def shift_day(self, delta: int) -> None:
        self.day_var.set(f"{self._day() + timedelta(days=delta):%d/%m/%Y}")
        self.refresh()

    def go_today(self) -> None:
        self.day_var.set(f"{date.today():%d/%m/%Y}")
        self.refresh()

    def pick_day(self, day: date) -> None:
        self.range_var.set("1 ngày")
        self.day_var.set(f"{day:%d/%m/%Y}")
        self._save_and_refresh()

    # ------------------------------------------------------------ data
    def refresh(self) -> None:
        """Capture Tk state only; one worker coalesces rapid filter/day changes."""
        if self._closed:
            return
        if self._search_job is not None:
            self.after_cancel(self._search_job)
            self._search_job = None
        mode, excluded = self.mode_var.get(), self.excluded_var.get()
        self.tree.configure(displaycolumns=(RECOMMENDATION_DISPLAY if mode == MODE_RECOMMENDATIONS else DAY_DISPLAY)
                            if mode in {MODE_DAY, MODE_RECOMMENDATIONS} and not excluded else [c[0] for c in COLUMNS])
        if mode in {MODE_DAY, MODE_RECOMMENDATIONS} and not excluded:
            self.score_legend.pack(fill="x", pady=(0, 6), before=self._content_frame)
        else:
            self.score_legend.pack_forget()
        request = {"mode": mode, "excluded": excluded, "types": self._types(),
            "query": self.query_var.get(), "genre": self._saved_genre or self._genre_key(),
            "excluded_genres": tuple(self.excluded_genres), "over_80": self.over_80_episodes_var.get(),
            "over_100": self.over_100_collects_var.get(), "show_seen": self.show_seen_var.get(),
            "only_ranked": self.only_ranked_var.get(),
            "only_new_or_updated": self.only_new_or_updated_var.get(),
            "day": self._day(), "range": self.range_var.get(), "rank_key": self._rank_key(),
            "boards": list(self.boards), "source": self.scan_source,
            "channels": dict(self._channels), "marks": deepcopy(self._download_marks),
            "family_numbers": dict(self._family_numbers)}
        self._view_request += 1
        self._view_loading = True
        self.status_var.set("Đang đọc danh sách và điểm đã lưu…")
        self._queue_view(self._view_request, request)

    def _queue_view(self, sequence, request) -> None:
        with self._view_lock:
            self._view_state["pending"] = (sequence, request, self.store)
            if self._view_state["running"]:
                return
            self._view_state["running"] = True
            self._view_thread = threading.Thread(target=HongguoDailyPanel._view_loop,
                args=(self._view_lock, self._view_state, self._events), daemon=True, name="hongguo-daily-view")
            self._view_thread.start()

    @staticmethod
    def _view_loop(lock, state, events) -> None:
        # Never retain a Tk widget in the worker, including after window close.
        while True:
            with lock:
                pending, state["pending"] = state["pending"], None
                if state["closed"] or pending is None:
                    state["running"] = False
                    return
            sequence, request, store = pending
            try:
                result, error = HongguoDailyPanel._load_view(store, request), None
            except Exception as exc:
                logging.exception("Không đọc được danh sách phim")
                result, error = None, str(exc)
            events.put(("view", (sequence, result, error)))
            if result and result.get("backfill_pending"):
                # Continue the bounded score work off Tk. A newer user request
                # always wins over another pass for the current view.
                with lock:
                    if not state["closed"] and state["pending"] is None:
                        state["pending"] = pending

    @staticmethod
    def _load_view(store, request) -> dict:
        # No Tk methods/variables are accessed below. Store connections are
        # short-lived and owned by this thread; all presentation happens in poll.
        mode, excluded, types, query = (request[k] for k in ("mode", "excluded", "types", "query"))
        genre, over_80, over_100 = (request[k] for k in ("genre", "over_80", "over_100"))
        if excluded:
            rows = store.list_titles(None, None, types, query, include_unknown=True, only_excluded=True,
                                          genre=genre, excluded_genres=request["excluded_genres"], over_80_episodes=over_80,
                                          over_100_collects=over_100)
            head = (f"Danh sách loại trừ: {len(rows)} phim tự loại (phim dọc không lưu thông tin nên không hiện ở đây). "
                    "Chọn phim rồi bấm ↩ Bỏ loại trừ để hiện lại.")
        elif mode == MODE_RECOMMENDATIONS:
            day = request["day"]
            start = day - timedelta(days=RANGES.get(request["range"], 1) - 1)
            rows = store.recommendation_rows(start, day, types, query, genre=genre,
                excluded_genres=request["excluded_genres"], over_80_episodes=over_80, over_100_collects=over_100,
                list_keys=list(request['boards']), limit=None)
            scope = f"{day:%d/%m/%Y}" if start == day else f"{start:%d/%m} – {day:%d/%m/%Y}"
            head = (f"Xếp hạng điểm · {len(rows)} phim lên nguồn {scope}; tham chiếu Top 50 của {len(request['boards'])} bảng đã chọn. "
                    "Theo 48 giờ đầu; giữ đánh giá ngày cũ. Xu hướng Hongguo, không bảo đảm lượt xem trên kênh. "
                    "Điểm = tổng lượt lưu / tuổi phim tính bằng phút. Có điểm từ lần đo đầu khi biết giờ lên phim và lượt lưu. "
                    "Δ Điểm cần hai số đo hợp lệ của chính phim.")
        elif mode == MODE_SEASONS:
            rows = store.list_titles(None, None, types, query, include_unknown=True, only_new_seasons=True,
                                          include_seen=request["show_seen"], genre=genre, excluded_genres=request["excluded_genres"],
                                          over_80_episodes=over_80, over_100_collects=over_100)
            unseen = sum(1 for row in rows if not row["seen"])
            head = (f"{unseen} cập nhật chưa xem của phim theo dõi: mùa mới hoặc thêm tập. "
                    "Chọn phim rồi bấm ✓ Đánh dấu đã xem để ẩn.")
        elif mode == MODE_RANK:
            key = request["rank_key"]
            rows = [row for row in store.rank_rows(key, query, genre=genre, excluded_genres=request["excluded_genres"],
                                                       over_80_episodes=over_80, over_100_collects=over_100)
                    if row["content_type"] in types or not types]
            when = store.rank_time(key)
            head = (f"{rank_label(hg.RANKS[key][3])}: Top 50 · {len(rows)} phim hiển thị"
                    + (f", đọc lúc {datetime.fromisoformat(when).astimezone():%d/%m %H:%M}." if when
                       else ". Chưa đọc lần nào, bấm 🏆 Cập nhật bảng xếp hạng.")
                    + " ▲▼ so với ngày trước, ✦ mới vào bảng.")
            if request["source"] == SOURCE_APP and key not in app_source.SUPPORTED_RANKS:
                head += " Nguồn ứng dụng Hongguo chưa hỗ trợ bảng này; đang hiển thị dữ liệu đã lưu."
        else:
            day = request["day"]
            span = RANGES.get(request["range"], 1)
            start = day - timedelta(days=span - 1)
            rows = store.recommendation_rows(start, day, types, query, genre=genre,
                excluded_genres=request["excluded_genres"], over_80_episodes=over_80, over_100_collects=over_100,
                list_keys=list(request['boards']), limit=None)
            label = f"ngày {day:%d/%m/%Y}" if span == 1 else f"{start:%d/%m} – {day:%d/%m/%Y}"
            head = f"{len(rows)} phim lên nguồn {label}."
            fresh = sum(1 for row in rows if update_kind(row) and not row.get("seen"))
            if fresh:
                head += f" 🆕 Có {fresh} phim theo dõi có cập nhật (tô vàng)."
            head += " Điểm đề xuất dựa trên số đo 48 giờ đầu; chọn phim để xem công thức và dữ liệu."
        if request.get("only_new_or_updated") and not excluded:
            total = len(rows)
            rows = [row for row in rows if matches_new_or_updated(row)]
            head += (f" Phim mới / phần 1 (kể cả đã tải) và bộ theo dõi có cập nhật: {len(rows)} phim; "
                     f"ẩn {total - len(rows)} phim không khớp.")
        if mode != MODE_RANK and not excluded:
            attach_rank_badges(rows, store.rank_badges([row["series_id"] for row in rows]))
            ranked = sum(1 for row in rows if row["rank_badges"])
            if request.get("only_ranked"):
                rows = [row for row in rows if row["rank_badges"]]
                head += f" 🔥 Đang lọc phim nằm BXH (Top 50 các bảng đã đọc trong 36 giờ): {ranked} phim."
            elif ranked:
                head += f" 🔥 {ranked} phim đang nằm BXH (tô cam)."
        genres = store.genre_options()
        counts = store.excluded_counts()
        scan = store.get_meta("app_status" if request["source"] == SOURCE_APP else "hg_status", {}) or {}
        days = (store.day_counts(DAY_BUTTONS, types, excluded_genres=request["excluded_genres"],
                    over_80_episodes=over_80, over_100_collects=over_100)
                if mode == MODE_DAY and not excluded else None)
        library = HongguoDailyPanel._read_library(store.data_dir, rows, request["channels"], request["marks"],
                                                 request.get("family_numbers"))
        backfill_pending = bool(rows and not excluded and mode in {MODE_DAY, MODE_RECOMMENDATIONS}
                                and store.recommendation_backfill_pending(start, day, types))
        return dict(request=request, rows=rows, head=head, genres=genres, counts=counts,
                    scan=scan, days=days, backfill_pending=backfill_pending, **library)

    def _apply_view(self, sequence, result, error=None) -> None:
        if self._closed or sequence != self._view_request:
            return
        self._view_loading = bool(result and result.get("backfill_pending"))
        if error:
            self.status_var.set("Chưa đọc được danh sách; giữ bảng lần trước. " + error)
            return
        request, rows, head = result["request"], result["rows"], result["head"]
        mode, excluded, over_80, over_100 = (request[k] for k in ("mode", "excluded", "over_80", "over_100"))
        self._apply_genres(result["genres"], request["genre"])
        self._apply_library_state(result)
        if result["days"] is not None:
            self._render_days(request["types"], request["day"], counts=result["days"])
        channels = result["channels"]
        for row in rows:
            row["download_remark"] = self._download_remark(row)
            row["movie_serial"] = self._movie_serial(row)
            row["movie_channel"] = channels[str(row["series_id"])]
        rows.sort(key=self._sort_value, reverse=self.sort_reverse)
        self._sync_rows(rows)
        counts = result["counts"]
        self.excluded_note.configure(text=f"Đã loại trừ: {counts.get('portrait', 0)} phim dọc, "
                                          f"{counts.get('manual', 0)} phim tự chọn")
        scan = result["scan"]
        tail = (f" Quét {SOURCE_LABELS[request['source']]} lần cuối {datetime.fromisoformat(scan['at']):%d/%m %H:%M}." if scan.get("at")
                else f" Chưa quét bằng {SOURCE_LABELS[request['source']]}; chọn nút quét tương ứng phía trên.")
        if request["source"] == SOURCE_APP and isinstance(scan.get("coverage_note"), str) and scan["coverage_note"]:
            tail += " " + scan["coverage_note"]
        if request["source"] == SOURCE_APP and scan.get("partial"):
            errors = scan.get("errors") if isinstance(scan.get("errors"), list) else []
            errors = [" ".join(error.split()) for error in errors if isinstance(error, str) and error.strip()]
            tail += " Lượt quét chưa đầy đủ."
            if errors:
                tail += " " + (errors[0][:177] + "…" if len(errors[0]) > 180 else errors[0])
                if len(errors) > 1:
                    tail += f" (+{len(errors)-1} thông báo)"
        active_filters = []
        if over_80:
            active_filters.append("trên 80 tập (từ 81 tập)")
        if over_100:
            active_filters.append("lượt lưu trên 100")
        if active_filters:
            head += " Đang lọc: " + " và ".join(active_filters) + "."
        if mode in {MODE_DAY, MODE_RECOMMENDATIONS} and not excluded:
            if result.get("backfill_pending"):
                head += " Đang cập nhật điểm của các phim còn lại…"
            retained = sum(bool(row.get("score_retained"))
                           and format_recommendation_number(row.get("recommendation_score")) != "—" for row in rows)
            if retained:
                head += f" {retained} phim dùng điểm đã lưu (*); chọn phim xem giờ đo."
        self.status_var.set(head + tail + (" " + self._library_warning if self._library_warning else ""))
        self.show_selected()

    def _sync_rows(self, rows) -> None:
        """Keep surviving Tk rows, selection and the top visible movie intact."""
        previous = self.tree.get_children()
        records = {str(row["series_id"]): row for row in rows}
        ordered = tuple(records)
        reordered = previous != ordered
        top_key = None
        scroll = 0.0
        if reordered and previous:
            scroll = self.tree.yview()[0]
            top_key = previous[min(round(scroll * len(previous)), len(previous) - 1)]
        removed = tuple(key for key in previous if key not in records)
        changed = bool(removed)
        if removed:
            self.tree.delete(*removed)
            for key in removed:
                self._row_display.pop(key, None)
        existing = set(previous)
        for key, row in records.items():
            values = self._values(row)
            tags = (("new_season",) if update_kind(row) and not row.get("seen")
                    else ("ranked",) if row.get("rank_badges") else ())
            display = (values, tags)
            if key not in existing:
                self.tree.insert("", "end", iid=key, values=values, tags=tags)
                changed = True
            elif self._row_display.get(key) != display:
                self.tree.item(key, values=values, tags=tags)
                changed = True
            self._row_display[key] = display
        # Replacing children in one Tcl call is linear; repeated move(index)
        # traverses the sibling list for every row when sorting large results.
        if reordered:
            self.tree.set_children("", *ordered)
            if ordered:
                if top_key in records:
                    scroll = ordered.index(top_key) / len(ordered)
                self.tree.yview_moveto(scroll)
        self.records = records
        if changed or reordered:
            self._schedule_delta_indicators()

    def _render_days(self, types: list[str], current: date, *, counts=None) -> None:
        if counts is None:
            counts = self.store.day_counts(DAY_BUTTONS, types, excluded_genres=self.excluded_genres,
                over_80_episodes=self.over_80_episodes_var.get(), over_100_collects=self.over_100_collects_var.get())
        state = (current, tuple(counts))
        if getattr(self, "_days_display", None) == state:
            return
        self._days_display = state
        for child in self.days_frame.winfo_children():
            child.destroy()
        ttk.Label(self.days_frame, text="7 ngày gần đây:", style="Sub.TLabel").pack(side="left", padx=(0, 6))
        for day, count in state[1]:
            text = f"{'● ' if day == current else ''}{day:%d/%m}: {count}"
            ttk.Button(self.days_frame, text=text, command=lambda d=day: self.pick_day(d)).pack(side="left", padx=2)

    @staticmethod
    def _values(row: dict) -> tuple:
        visible = row.get("visible_local")
        return (rank_text(row) if row.get("position") else "", visible.strftime("%d/%m %H:%M") if visible else "Chưa rõ",
                row.get("movie_serial") or "—", row["title"], row.get("download_remark", ""), row.get("movie_channel", ""),
                CONTENT_LABELS.get(row["content_type"], row["content_type"]), genre_labels(row["tags"]),
                row["episode_count"] or "—", "—" if row["score"] is None else f"{row['score']:.1f}".replace(".", ","),
                format_count(row.get("plays")), format_count(row["collects"]), format_count(row.get("likes")), local_note(row),
                format_recommendation_number(row.get("recommendation_score"), approximate=bool(row.get("score_approximate")),
                                             retained=bool(row.get("score_retained"))),
                format_recommendation_number(row.get("average_collects_per_minute")), format_movie_age(row),
                row.get("score_reason") or "Chưa đủ dữ liệu để tính điểm.",
                format_score_delta(row.get("score_delta"), approximate=bool(row.get("score_delta_approximate")),
                                   retained=bool(row.get("delta_retained"))))

    def _sort_value(self, row: dict):
        key = self.sort_key
        if key == "note":
            value = 2 if update_kind(row) else 1 if row.get("on_local") else None
        elif key == "reason":
            value = row.get("score_reason") or "Chưa đủ dữ liệu để tính điểm."
        elif key == "serial":
            parts = re.findall(r"\d+", row.get("movie_serial") or "")
            value = tuple(int(part) for part in parts) if parts else None
        else:
            value = row.get({"time": "visible_at", "kind": "content_type", "episodes": "episode_count",
                             "rank": "position", "remark": "download_remark", "channel": "movie_channel",
                             "recommendation": "recommendation_score", "delta": "score_delta", "growth": "average_collects_per_minute",
                             "age": "age_hours", "reason": "recommendation_reason"}.get(key, key))
        if isinstance(value, list):
            value = ", ".join(value)
        if key in {"recommendation", "delta", "growth"} and (type(value) not in (int, float) or not math.isfinite(value)):
            value = None
        missing = value is None
        return (missing != self.sort_reverse, value if not missing else 0)

    def _delta_scroll(self, scrollbar, *fractions) -> None:
        scrollbar.set(*fractions)
        self._schedule_delta_indicators()

    def _schedule_delta_indicators(self, _event=None) -> None:
        if not self._closed and self._delta_job is None:
            self._delta_job = self.after_idle(self._paint_delta_indicators)

    def _hide_delta_indicators(self) -> None:
        self._delta_marker_rows.clear()
        for marker in self._delta_markers:
            marker.place_forget()

    def _forward_delta_pointer(self, event, sequence: str) -> str:
        """The color marker must behave exactly like the underlying table cell."""
        if self._closed:
            return "break"
        marker = event.widget
        values = {"x": marker.winfo_x() + event.x, "y": marker.winfo_y() + event.y,
                  "state": event.state}
        if sequence == "<MouseWheel>":
            values["delta"] = event.delta
        elif sequence in {"<ButtonPress-1>", "<ButtonRelease-1>"}:
            values["time"] = event.time
        self.tree.event_generate(sequence, **values)
        return "break"

    def _paint_delta_indicators(self) -> None:
        """Reuse a viewport-sized pool; Treeview retains all numeric cell text."""
        self._delta_job = None
        self._hide_delta_indicators()
        if (self._closed or not self.tree.winfo_ismapped()
                or "delta" not in self.tree["displaycolumns"]):
            return
        width, height = self.tree.winfo_width(), self.tree.winfo_height()
        style = ttk.Style(self)
        name = str(self.tree["style"]) or "Treeview"
        font = style.lookup(name, "font") or "TkDefaultFont"
        normal_background = style.lookup(name, "background") or "white"
        selected_background = style.lookup(name, "background", ("selected",)) or "#0078d7"
        selected = set(self.tree.selection())
        y, used = 0, 0
        while y < height and used < 64:
            key = self.tree.identify_row(y)
            if not key:
                y += 4
                continue
            row_box = self.tree.bbox(key)
            if not row_box:
                y += 4
                continue
            y = max(y + 1, row_box[1] + row_box[3])
            cell = self.tree.bbox(key, "delta")
            delta = self.records.get(key, {}).get("score_delta")
            if not cell or type(delta) not in (int, float) or not math.isfinite(delta) or delta == 0:
                continue
            x, top, cell_width, cell_height = cell
            arrow_x = x + cell_width - 17
            # A clipped/hidden column or long value needs its native text more
            # than an icon. Never cover a number or paint over another column.
            text_width = int(self.tk.call("font", "measure", font, self.tree.set(key, "delta")))
            if (arrow_x < 0 or arrow_x + 14 > width or top < 0 or top + cell_height > height
                    or text_width + 23 > cell_width):
                continue
            if used == len(self._delta_markers):
                marker = tk.Label(self.tree, borderwidth=0, highlightthickness=0, padx=0, pady=0,
                                  font=("Segoe UI", 9, "bold"), cursor="arrow", takefocus=False)
                for sequence in ("<ButtonPress-1>", "<ButtonRelease-1>", "<B1-Motion>",
                                 "<MouseWheel>", "<Button-4>", "<Button-5>"):
                    marker.bind(sequence, lambda event, kind=sequence: self._forward_delta_pointer(event, kind))
                self._delta_markers.append(marker)
            marker = self._delta_markers[used]
            background = (selected_background if key in selected else
                          "#fff1b8" if "new_season" in self.tree.item(key, "tags") else normal_background)
            marker.configure(text="▲" if delta > 0 else "▼", foreground="#16803c" if delta > 0 else "#c42b28",
                             background=background)
            marker.place(x=arrow_x, y=top + 1, width=14, height=max(1, cell_height - 2))
            self._delta_marker_rows[marker] = key
            used += 1

    def _load_download_marks(self, *, force=False) -> bool:
        self._last_library_check = time.monotonic()
        try:
            revision = download_library.library_revision(self.store.data_dir)
            if not force and revision == self._library_revision:
                return False
            marks = download_library.get_download_marks(self.store.data_dir)
        except Exception:
            warning = "Chưa đọc được lịch sử tải; Remark giữ dữ liệu lần trước."
            if not self._library_warning:
                logging.exception("Không đọc được lịch sử tải để cập nhật Remark")
            self._set_library_warning(warning)
            return False
        self._download_marks = marks
        self._library_revision = revision
        self._set_library_warning("")
        return True

    def _set_library_warning(self, warning: str) -> None:
        text = self.status_var.get()
        if self._library_warning:
            text = text.removesuffix(" " + self._library_warning)
        self._library_warning = warning
        self.status_var.set(text + (" " + warning if warning else ""))

    def _download_remark(self, row: dict) -> str:
        mark = download_library.mark_for_movie(self._download_marks, str(row["series_id"]), row.get("title") or "")
        return download_library.format_remark(mark,
                                               total_count=row.get("episode_count"))

    def _movie_serial(self, row: dict) -> str:
        """Show an allocated run exactly; a family number never reserves a season."""
        sid = str(row["series_id"])
        mark = download_library.mark_for_movie(self._download_marks, sid, row.get("title") or "")
        if mark and mark.get("serial"):
            return str(mark["serial"])
        number = self._family_numbers.get(sid)
        return f"Bộ {number}" if type(number) is int and number > 0 else row.get("tracking_serial") or ""

    def _refresh_download_remarks(self) -> None:
        """Check revisions off Tk, then recompute tracking through the normal view."""
        if self._closed or self._view_loading or self._library_thread is not None:
            return
        self._last_library_check = time.monotonic()
        sequence = self._view_request
        previous = self._library_revision
        data_dir, events = self.store.data_dir, self._events
        def work():
            try:
                changed = download_library.library_revision(data_dir) != previous
                result = {"changed": True} if changed else None
            except Exception:
                result = {"warning": "Chưa đọc được lịch sử tải; Remark giữ dữ liệu lần trước."}
            events.put(("library", (sequence, result)))
        self._library_thread = threading.Thread(target=work, daemon=True, name="hongguo-daily-library")
        self._library_thread.start()

    @staticmethod
    def _read_library(data_dir, rows, old_channels, old_marks, old_numbers=None) -> dict:
        """Read a library snapshot without touching Tk or sharing mutable rows."""
        warning, channel_warning = "", ""
        try:
            revision = download_library.library_revision(data_dir)
            marks = download_library.get_download_marks(data_dir)
        except Exception:
            revision, marks = None, old_marks
            warning = "Chưa đọc được lịch sử tải; Remark giữ dữ liệu lần trước."
        try:
            numbers = download_library.get_movie_family_numbers(data_dir, rows)
        except Exception:
            numbers = dict(old_numbers or {})
            warning = "Chưa đọc được STT; giữ dữ liệu lần trước."
            revision = None
        try:
            channels = download_library.get_movie_channels(data_dir, rows)
        except Exception:
            channels = {str(row["series_id"]): old_channels.get(str(row["series_id"]), row.get("movie_channel", ""))
                        for row in rows}
            channel_warning = "Chưa đọc được kênh; giữ dữ liệu lần trước."
            revision = None
        return dict(marks=marks, channels=channels, family_numbers=numbers,
                    revision=revision, warning=warning, channel_warning=channel_warning)

    def _apply_library_state(self, result) -> None:
        self._download_marks = result["marks"]
        self._family_numbers.update(result.get("family_numbers", {}))
        self._channels.update(result["channels"])
        self._library_revision = result["revision"]
        self._last_library_check = time.monotonic()
        self._set_library_warning(result["warning"])
        old_channel_warning = self._channel_warning
        self._channel_warning = result["channel_warning"]
        if old_channel_warning and not self._channel_warning and self.progress_var.get() == old_channel_warning:
            self.progress_var.set("")
        if self._channel_warning:
            self.progress_var.set(self._channel_warning)

    def _apply_library_refresh(self, sequence, result) -> None:
        self._library_thread = None
        if self._closed or sequence != self._view_request or result is None:
            return
        if result.get("changed"):
            self.refresh()
            return
        if "marks" not in result:
            self._set_library_warning(result["warning"])
            return
        self._apply_library_state(result)
        channels = result["channels"]
        for key, row in self.records.items():
            changed = False
            serial = self._movie_serial(row)
            if serial != row.get("movie_serial"):
                row["movie_serial"] = serial
                if self.tree.exists(key):
                    self.tree.set(key, "serial", serial or "—")
                changed = True
            remark = self._download_remark(row)
            if remark != row.get("download_remark"):
                row["download_remark"] = remark
                if self.tree.exists(key):
                    self.tree.set(key, "remark", remark)
                changed = True
            channel = channels.get(str(row["series_id"]), row.get("movie_channel", ""))
            if channel != row.get("movie_channel"):
                row["movie_channel"] = channel
                if self.tree.exists(key):
                    self.tree.set(key, "channel", channel)
                changed = True
            if changed:
                self._row_display[key] = (self._values(row),
                    ("new_season",) if update_kind(row) and not row.get("seen") else ())

    def _movie_channels(self, rows) -> dict[str, str]:
        channels = {}
        failed = False
        for row in rows:
            key = str(row.get("series_id") or "")
            if not re.fullmatch(r"\d{8,24}", key):
                channels[key] = ""
                continue
            try:
                channel = download_library.get_movie_channel(self.store.data_dir, series_id=key,
                    title=row.get("title") or "")
            except Exception:
                if not failed and not self._channel_warning:
                    logging.exception("Không đọc được kênh của phim")
                failed = True
                channel = self._channels.get(key, row.get("movie_channel", ""))
            else:
                self._channels[key] = channel
            channels[key] = channel
        if failed:
            self._channel_warning = "Chưa đọc được kênh; giữ dữ liệu lần trước."
            self.progress_var.set(self._channel_warning)
            self._library_revision = None  # Retry the failed read on the next library poll.
        else:
            if self._channel_warning and self.progress_var.get() == self._channel_warning:
                self.progress_var.set("")
            self._channel_warning = ""
        return channels

    def choose_movie_channel(self) -> None:
        rows = self._selected()
        if len(rows) != 1:
            self.progress_var.set("Chọn một phim để gán kênh.")
            return
        row = rows[0]
        if not re.fullmatch(r"\d{8,24}", str(row.get("series_id") or "")):
            self.progress_var.set("Phim chưa có mã hợp lệ để gán kênh.")
            return
        edit_movie_channel(self, self.store.data_dir, series_id=str(row.get("series_id") or ""),
                           title=row.get("title") or "",
                           on_saved=lambda _channel: self._channel_saved())

    def _channel_saved(self) -> None:
        self._library_revision = None
        self.refresh()

    def toggle_season_following(self) -> None:
        rows = self._selected()
        if len(rows) != 1 or not self._can_toggle_following(rows[0]):
            self.progress_var.set("Chọn một phim để bật hoặc tắt theo dõi cả bộ.")
            return
        row = rows[0]
        following = not self._is_followed(row)
        serial = None
        if following:
            serial = self._ask_watch_serial(row)
            if serial is None:
                return
        try:
            if following:
                download_library.follow_movie(self.store.data_dir, series_id=str(row["series_id"]),
                                               title=row.get("title") or "", serial=serial,
                                               season=row.get("season") if type(row.get("season")) is int
                                               and row["season"] > 0 else None)
            else:
                download_library.set_movie_season_following(
                    self.store.data_dir, series_id=str(row["series_id"]), title=row.get("title") or "",
                    following=False, folder=row.get("local_folder_path") or "")
        except Exception as exc:
            self.progress_var.set(f"Chưa đổi được theo dõi bộ phim: {exc}")
            return
        self._library_revision = None
        self.progress_var.set(("Đã theo dõi cả bộ: " if following else
                               "Đã bỏ theo dõi cả bộ; các mùa sau sẽ không thông báo: ") + row["title"])
        self.refresh()

    @staticmethod
    def _can_toggle_following(row) -> bool:
        return bool(re.fullmatch(r"\d{8,24}", str(row.get("series_id") or "")) and row.get("title"))

    @staticmethod
    def _is_followed(row) -> bool:
        return bool(row.get("season_following", True) is not False and (
            row.get("tracked_family") or row.get("local_season") or row.get("on_local")
            or row.get("movie_serial") or "manual" in row.get("tracking_origins", ())))

    def _ask_watch_serial(self, row):
        initial = row.get("tracking_serial_input") or row.get("movie_serial") or ""
        if initial.startswith("Bộ "):
            initial = initial[3:]
        return simpledialog.askstring("STT theo dõi bộ phim",
            f"{row['title']}\n\nNhập STT đang dùng, ví dụ 908 hoặc 908.1.\n"
            "Có thể để trống. Không cần tải phim hoặc có folder trên máy.",
            initialvalue=initial, parent=self)

    def edit_watch_serial(self) -> None:
        rows = self._selected()
        if len(rows) != 1 or "manual" not in rows[0].get("tracking_origins", ()):
            return
        row = rows[0]
        serial = self._ask_watch_serial(row)
        if serial is None:
            return
        try:
            download_library.set_movie_watch_serial(self.store.data_dir, series_id=str(row["series_id"]),
                                                     title=row["title"], serial=serial)
        except Exception as exc:
            self.progress_var.set(f"Chưa lưu được STT theo dõi: {exc}")
            return
        self._library_revision = None
        self.progress_var.set("Đã lưu STT theo dõi: " + row["title"])
        self.refresh()

    def _double_click_movie(self, event):
        key = self.tree.identify_row(event.y)
        column = self.tree.identify_column(event.x)
        if not key or self.tree.identify_region(event.x, event.y) != "cell":
            return
        self.tree.selection_set(key)
        self.tree.focus(key)
        if self.tree.column(column, "id") == "channel":
            self.choose_movie_channel()
        else:
            self.open_movie()
        return "break"

    def sort_by(self, key: str) -> None:
        if self.sort_key == key:
            self.sort_reverse = not self.sort_reverse
        else:
            self.sort_key, self.sort_reverse = key, key not in {"title", "kind", "tags", "rank", "channel", "serial",
                                                               "age", "reason"}
        # Sorting the already loaded rows is presentation-only, not a new
        # scoring request or DB read. A pending view uses this latest sort too.
        self._sync_rows(sorted(self.records.values(), key=self._sort_value, reverse=self.sort_reverse))

    # ------------------------------------------------------------ seen seasons
    def mark_seen(self) -> None:
        rows = self._selected()
        if not rows:
            self.progress_var.set("Chọn cập nhật cần đánh dấu đã xem (giữ Ctrl/Shift để chọn nhiều).")
            return
        count = self.store.mark_seen([row["series_id"] for row in rows])
        self.progress_var.set(f"Đã đánh dấu {count} cập nhật là đã xem; lần tăng số tập tiếp theo sẽ hiện lại.")
        self.refresh()

    def mark_all_seen(self) -> None:
        rows = [row for row in self.records.values() if not row.get("seen")]
        if not rows:
            return
        if not messagebox.askyesno("Đánh dấu đã xem", f"Đánh dấu {len(rows)} cập nhật đang hiện là đã xem?",
                                   parent=self.winfo_toplevel()):
            return
        count = self.store.mark_seen([row["series_id"] for row in rows])
        self.progress_var.set(f"Đã đánh dấu {count} cập nhật là đã xem.")
        self.refresh()

    def unmark_seen(self) -> None:
        rows = [row for row in self._selected() if row.get("seen")]
        if not rows:
            self.progress_var.set("Bật “Hiện cả cập nhật đã xem”, chọn dòng đã xem rồi bấm ↺ Bỏ đã xem.")
            return
        count = self.store.unmark_seen([row["series_id"] for row in rows])
        self.progress_var.set(f"Đã bỏ đánh dấu {count} cập nhật.")
        self.refresh()

    # ------------------------------------------------------------ exclusion
    def _excluded_toggled(self) -> None:
        if self.excluded_var.get():
            self.exclude_button.pack_forget()
            self.unexclude_button.pack(side="left", padx=(12, 0), before=self.excluded_note)
        else:
            self.unexclude_button.pack_forget()
            self.exclude_button.pack(side="left", padx=(24, 0), before=self.excluded_check)
        self.refresh()

    def exclude_selected(self) -> None:
        if self.excluded_var.get():
            return
        rows = self._selected()
        if not rows:
            self.progress_var.set("Chọn phim cần loại trừ trước (giữ Ctrl/Shift để chọn nhiều).")
            return
        added = self.store.exclude([row["series_id"] for row in rows])
        self.progress_var.set(f"Đã loại trừ {added} phim; các lượt quét sau sẽ bỏ qua.")
        self.refresh()

    def unexclude_selected(self) -> None:
        rows = self._selected()
        removed = self.store.unexclude([row["series_id"] for row in rows])
        self.progress_var.set(f"Đã bỏ loại trừ {removed} phim.")
        self.refresh()

    # ------------------------------------------------------------ scanning
    def scan_from_app(self, *, automatic: bool = False) -> None:
        self.scan_now(force_ranks=True, source=SOURCE_APP, automatic=automatic)

    def _set_scanning(self, busy: bool) -> None:
        self.busy = busy
        for button in (self.scan_button, self.app_scan_button, self.rank_button):
            button.configure(state="disabled" if busy else "normal")
        self.stop_scan_button.configure(state="normal" if busy else "disabled")

    def scan_now(self, force_ranks: bool = False, *, source: str | None = None,
                 automatic: bool = False, refresh_rank_stats: bool | None = None) -> None:
        if self.busy or self._closed:
            return
        selected = source if source in SOURCE_LABELS else self.scan_source
        calendar_now = datetime.now(timezone.utc)
        calendar_day = calendar_now.astimezone().date()
        selected_day_view = not automatic and self.mode_var.get() in {MODE_DAY, MODE_RECOMMENDATIONS}
        scan_day = self._day() if selected_day_view else calendar_day
        scan_span = RANGES.get(self.range_var.get(), 1) if selected_day_view else 1
        scan_start = scan_day - timedelta(days=scan_span - 1)
        # The legacy HG reader has no date-range request. Honor a selected
        # historical range through the direct source instead of silently
        # reading today's feed when the user presses the older scan button.
        if selected == SOURCE_HG and (scan_start != calendar_day or scan_day != calendar_day):
            selected = SOURCE_APP
        # A daily scan owns exactly its selected calendar interval. Automatic
        # scans use today without changing the user's displayed date filter.
        rank_statistics = not automatic and (self.mode_var.get() == MODE_RANK
            if refresh_rank_stats is None else refresh_rank_stats)
        self.scan_source = selected
        self._save_ui()
        scan_types = tuple(self._types())
        if selected == SOURCE_APP and not scan_types:
            self.progress_var.set("Chọn Hoạt hình hoặc Phim AI trước khi quét.")
            return
        if selected == SOURCE_HG and not hg.connected():
            self.progress_var.set("App HG chưa mở ở chế độ đọc ké. Bấm “Mở app HG (đọc ké)” rồi quét lại.")
            return
        self._set_scanning(True)
        self._active_source = selected
        self._scan_cancel = threading.Event()
        cancel = self._scan_cancel
        self.progress_var.set(f"Đang đọc từ {SOURCE_LABELS[selected]}…")
        def progress(text):
            if cancel.is_set():
                raise InterruptedError("Đã dừng quét.")
            self._events.put(("progress", text))
        ranks = []
        rank_scan = not automatic and (self.mode_var.get() == MODE_RANK or refresh_rank_stats is True)
        if rank_scan:
            boards = [self._rank_key()] if self.mode_var.get() == MODE_RANK else list(self.boards)
            ranks = boards if force_ranks or self.store.ranks_due(boards) else []
        else:
            # Ordinary scans also re-read the selected boards (at most every
            # few hours) so each film shows whether it is on a ranking now.
            boards = [key for key in self.boards if selected != SOURCE_APP or key in app_source.SUPPORTED_RANKS]
            ranks = boards if boards and self.store.ranks_due(boards) else []
        scope_text = (SCAN_SCOPE if scan_start == scan_day == calendar_day else
                      f"phim từ {scan_start:%d/%m/%Y} đến {scan_day:%d/%m/%Y} · theo bộ lọc đang chọn")
        if ranks and rank_scan:
            scope_text = f"Top 50 của {len(ranks)} bảng đã chọn · theo bộ lọc đang chọn"
        elif ranks:
            scope_text += f" · kèm Top 50 của {len(ranks)} bảng xếp hạng"
        if selected == SOURCE_APP:
            self.progress_var.set(f"Đang đọc từ ứng dụng Hongguo: {scope_text}…")
        excluded_genres = tuple(self.excluded_genres)
        over_80 = self.over_80_episodes_var.get()
        over_100 = self.over_100_collects_var.get()
        scan_filters = {"query": self.query_var.get().strip(),
                        "genre": self._saved_genre or self._genre_key(),
                        "excluded_genres": excluded_genres,
                        "over_80_episodes": over_80, "over_100_collects": over_100}
        scan_limits = {"timeout": None}
        if not rank_statistics:
            scan_limits["max_feed_pages"] = None

        def work():
            started = time.monotonic()
            started_at = datetime.now().astimezone()
            added = 0
            batches_saved = False
            last_notification_check = None
            notification_warning = ""
            season_scope = dict(since=started_at, content_types=scan_types,
                                day_from=scan_start, day_to=scan_day, **scan_filters)

            def notify_fresh_seasons(*, force=False):
                nonlocal last_notification_check, notification_warning
                now = time.monotonic()
                if not force and last_notification_check is not None and now - last_notification_check < 60:
                    return
                last_notification_check = now
                try:
                    self.store.notify_season_updates(
                        lambda events: hongguo_windows.show_notification(self.store.data_dir.parent.parent, events),
                        **season_scope)
                    notification_warning = ""
                except Exception:
                    logging.exception("Chưa gửi được thông báo mùa mới của phim theo dõi")
                    notification_warning = "Chưa gửi được thông báo Windows cho mùa mới; phim đã được lưu trong danh sách."

            def save_discovered(items):
                nonlocal added, batches_saved
                if cancel.is_set():
                    raise InterruptedError("Đã dừng quét.")
                if not items:
                    return
                added += self.store.save_app(items)
                batches_saved = True
                # Discovery runs on the scan worker. Only the Tk event loop
                # may refresh widgets, while the saved rows survive a later
                # cancellation or failure during older statistics requests.
                self._events.put(("scan_items", added))
                notify_fresh_seasons()

            try:
                if selected == SOURCE_APP:
                    result = app_source.read_app(self.store.known_ids(), progress, ranks=ranks, cancel=cancel,
                                                 on_items=save_discovered, content_types=scan_types,
                                                 cached_dates=self.store.confirmed_premiere_dates(),
                                                 cached_filter_facts=({} if rank_statistics else self.store.filter_facts()),
                                                 cached_items=({} if rank_statistics else self.store.scan_filter_cache(
                                                     scan_start, scan_day, content_types=scan_types)),
                                                 refresh_ids=([] if rank_statistics else self.store.stats_refresh_ids(
                                                     scan_start, scan_day, content_types=scan_types, **scan_filters)),
                                                 today=calendar_day, day_from=scan_start, day_to=scan_day,
                                                 rank_limit=50, refresh_rank_stats=rank_statistics,
                                                 include_feeds=not rank_statistics, **scan_limits, **scan_filters)
                else:
                    result = hg.read_hg(self.store.known_ids(), progress, ranks=ranks)
                observed_at = datetime.now(timezone.utc)
                if cancel.is_set():
                    raise InterruptedError("Đã dừng quét.")
                added += self.store.save_app(result["items"]) if selected == SOURCE_APP else self.store.save_hg(result["items"])
                if selected == SOURCE_APP:
                    batches_saved = batches_saved or bool(result["items"])
                    self.store.save_app_updates(result.get("updates", []))
                    self.store.cache_premiere_dates(result.get("premiere_dates", {}))
                    self.store.cache_filter_facts(result.get("filter_facts", {}))
                if cancel.is_set():
                    raise InterruptedError("Đã dừng quét.")
                self.store.save_ranks(result["ranks"])
                observation_warning = ""
                try:
                    measurements = merge_metric_observations(result.get("items", []), result.get("updates", []))
                    self.store.record_metric_observations(
                        measurements, source=selected, observed_at=observed_at,
                        observation_times={row["series_id"]: row["metric_observed_at"] for row in measurements
                                           if row.get("metric_observed_at") is not None})
                except Exception:
                    logging.exception("Chưa lưu được lần đo chỉ số Hongguo")
                    observation_warning = "Chưa lưu được lần đo chỉ số; đề xuất chưa nhận dữ liệu của lượt quét này."
                portraits = sum(1 for item in result["items"] if item.get("portrait"))
                coverage_note = result.get("coverage_note") if isinstance(result.get("coverage_note"), str) else ""
                scan_errors = result.get("errors") if isinstance(result.get("errors"), list) else []
                scan_errors = [error for error in scan_errors if isinstance(error, str) and error.strip()]
                if observation_warning:
                    scan_errors.append(observation_warning)
                partial = bool(result.get("partial") or scan_errors)
                self.store.set_meta("app_status" if selected == SOURCE_APP else "hg_status",
                                    {"at": datetime.now().astimezone().isoformat(timespec="seconds"),
                                     "pages": result["pages"], "added": added,
                                     **({"rank_scope": result.get("rank_scope", {}),
                                         "feed_scope": result.get("feed_scope", {}),
                                         "release_day": scan_day.isoformat(),
                                         "release_day_from": scan_start.isoformat(),
                                         "release_day_to": scan_day.isoformat(),
                                         "stats_refreshed": result.get("stats_refreshed", 0),
                                         "stats_failed": result.get("stats_failed", 0),
                                         "stats_deferred": result.get("stats_deferred", 0),
                                         "catalog_requests": result.get("catalog_requests", 0),
                                         "detail_requests": result.get("detail_requests", 0),
                                         "deadline_exceeded": bool(result.get("deadline_exceeded")),
                                         "provider_stop_reason": result.get("provider_stop_reason", ""),
                                         "collects_refreshed": result.get("collects_refreshed", 0),
                                         "collects_missing": result.get("collects_missing", 0),
                                         "coverage_note": coverage_note,
                                         "partial": partial,
                                         "errors": scan_errors} if selected == SOURCE_APP else {})})
                new_label = "phim mới" if selected == SOURCE_APP else "phim ngang mới"
                notes = [f"{SOURCE_LABELS[selected]}: {added} {new_label}, {portraits} phim dọc bỏ qua, {result['pages']} trang"
                         + (f", cập nhật {len(result['ranks'])} bảng xếp hạng" if result["ranks"] else "") + "."]
                if observation_warning:
                    notes.append(observation_warning)
                if selected == SOURCE_APP:
                    notes.append(scope_text + ".")
                    if result.get("stats_refreshed"):
                        saved_count = result.get("collects_refreshed")
                        detail_note = f", gồm lượt lưu của {saved_count} phim" if type(saved_count) is int else ""
                        notes.append(f"Đã làm mới chỉ số {result['stats_refreshed']} phim{detail_note}.")
                    if coverage_note:
                        notes.append(coverage_note)
                notes += [str(error) for error in result.get("errors", [])]
                fresh = self.store.new_seasons(**season_scope)
                if fresh:
                    names = ", ".join(row["title"] + (f" (Kênh: {tracking_channels_text(row)})"
                                     if tracking_channels_text(row) else "") for row in fresh[:5])
                    names += "…" if len(fresh) > 5 else ""
                    seasons = sum(update_kind(row) == "new_season" for row in fresh)
                    additions = sum(update_kind(row) == "more_episodes" for row in fresh)
                    notes.append(f"Phim theo dõi: {seasons} mùa mới, {additions} bộ thêm tập: {names}")
                notify_fresh_seasons(force=True)
                if notification_warning:
                    notes.append(notification_warning)
                self._events.put(("done", {"seconds": round(time.monotonic() - started), "notes": notes,
                                          "partial": partial}))
            except Exception as exc:
                retained = f" Đã giữ {added} phim mới tìm được trước đó." if batches_saved else ""
                if batches_saved:
                    notify_fresh_seasons(force=True)
                    if notification_warning:
                        retained += " " + notification_warning
                if selected == SOURCE_APP and batches_saved:
                    interrupted = "Đã dừng quét." if cancel.is_set() else "Lượt quét bị gián đoạn."
                    try:
                        self.store.set_meta("app_status", {
                            "at": datetime.now().astimezone().isoformat(timespec="seconds"),
                            "added": added, "partial": True, "interrupted": True,
                            "release_day_from": scan_start.isoformat(), "release_day_to": scan_day.isoformat(),
                            "errors": [interrupted + retained],
                        })
                    except Exception:
                        logging.exception("Chưa lưu được trạng thái lượt quét gián đoạn")
                if cancel.is_set():
                    self._events.put(("cancelled", retained))
                else:
                    logging.warning("Quét %s lỗi: %s", SOURCE_LABELS[selected], exc)
                    self._events.put(("error", str(exc) + retained))
        self._scan_thread = threading.Thread(target=work, daemon=selected == SOURCE_HG, name="hongguo-daily-scan")
        self._scan_thread.start()

    def cancel_scan(self) -> None:
        if self.busy:
            self._scan_cancel.set()
            self.stop_scan_button.configure(state="disabled")
            self.progress_var.set("Đang dừng quét; chờ yêu cầu hiện tại kết thúc. Các lượt tải phim vẫn tiếp tục.")

    def _poll(self) -> None:
        if self._closed:
            return
        try:
            while True:
                kind, payload = self._events.get_nowait()
                if kind == "view":
                    self._apply_view(*payload)
                elif kind == "library":
                    self._apply_library_refresh(*payload)
                elif kind == "progress":
                    self.progress_var.set(payload)
                elif kind == "scan_items":
                    self.progress_var.set(f"Đã lưu {payload} phim mới; lượt quét đang tiếp tục.")
                    self.refresh()
                elif kind == "cover":
                    self._apply_cover(*payload)
                elif kind == "hg":
                    self._show_hg(payload)
                elif kind in {"error", "done", "cancelled"}:
                    self._set_scanning(False)
                    if kind == "error":
                        self.progress_var.set(f"Chưa đọc được {SOURCE_LABELS[self._active_source]}: {payload}")
                    elif kind == "cancelled":
                        self.progress_var.set("Đã dừng quét." + (payload or ""))
                    else:
                        status = "⚠ Lượt quét chưa đầy đủ" if payload.get("partial") else "✅ Quét xong"
                        self.progress_var.set(f"{status} lúc {datetime.now():%H:%M} ({payload['seconds']} giây): "
                                              + " ".join(payload["notes"]))
                    self.refresh()
        except queue.Empty:
            pass
        if time.monotonic() - self._last_library_check >= 1:
            self._refresh_download_remarks()
        self._poll_job = self.after(150, self._poll)

    def _auto_changed(self) -> None:
        self._save_ui()
        self._schedule_auto()

    def _schedule_auto(self) -> None:
        if self._closed:
            return
        if self._auto_job is not None:
            self.after_cancel(self._auto_job)
            self._auto_job = None
        if self.auto_var.get():
            self._auto_job = self.after(AUTO_MINUTES * 60 * 1000, self._auto_tick)

    def _auto_tick(self) -> None:
        self._auto_job = None
        if self._closed:
            return
        if self.auto_var.get():
            # Automatic scans always use the direct app source, including ranks;
            # a manual HG scan and saved legacy preferences cannot change it.
            self.scan_from_app(automatic=True)
        self._schedule_auto()

    # ------------------------------------------------------------ HG app
    def _check_hg(self) -> None:
        if self._closed:
            return
        threading.Thread(target=lambda: self._events.put(("hg", hg.connected())), daemon=True).start()
        self._hg_job = self.after(5000, self._check_hg)

    def _show_hg(self, ok: bool) -> None:
        self.connected = ok
        self.hg_var.set("🟢 Đã kết nối app HG" if ok else "⚪ Chưa kết nối app HG")

    def _show_hg_path(self) -> None:
        saved = self.store.get_meta("hg_exe")
        if saved and not os.path.isfile(saved):
            self.hg_path_var.set("⚠ Không thấy file app HG đã chọn, bấm 📁 để chọn lại")
            return
        exe = hg.find_hg_exe(saved)
        if not exe:
            self.hg_path_var.set("App HG: chưa chọn file")
            return
        name = os.path.basename(exe)
        self.hg_path_var.set(f"App HG: …\\{os.path.basename(os.path.dirname(exe))}\\{name}")

    def choose_hg_exe(self) -> str | None:
        """Let the user point at the HG app (any folder); remembered for next time."""
        current = hg.find_hg_exe(self.store.get_meta("hg_exe"))
        exe = filedialog.askopenfilename(
            title="Chọn file app HG (HG短剧助手 …exe)", filetypes=[("App", "*.exe")],
            initialdir=os.path.dirname(current) if current else None, parent=self.winfo_toplevel()) or None
        if not exe:
            return None
        exe = os.path.normpath(exe)
        self.store.set_meta("hg_exe", exe)
        self._show_hg_path()
        self.progress_var.set(f"Đã lưu đường dẫn app HG: {exe}")
        return exe

    def open_hg(self) -> None:
        if hg.connected():
            self.progress_var.set("App HG đã mở ở chế độ đọc ké.")
            return
        exe = hg.find_hg_exe(self.store.get_meta("hg_exe")) or self.choose_hg_exe()
        if not exe:
            return
        if hg.hg_running(exe):
            messagebox.showinfo("App HG", "App HG đang mở theo cách thường nên chưa đọc ké được.\n"
                                "Tắt hẳn app HG (cả biểu tượng dưới khay đồng hồ) rồi bấm lại nút này.",
                                parent=self.winfo_toplevel())
            return
        hg.open_hg(exe)
        self.progress_var.set("Đang mở app HG ở chế độ đọc ké… Kết nối xong, bấm “Quét app HG” để đọc.")

    # ------------------------------------------------------------ selection
    def _selected(self) -> list[dict]:
        return [self.records[key] for key in self.tree.selection() if key in self.records]

    def show_selected(self) -> None:
        rows = self._selected()
        missing_ready = bool(rows and self.on_download and all(row.get("on_local") and row.get("local_folder_path") for row in rows))
        # Tk queues a selection event when filtered rows disappear. The view
        # also refreshes details explicitly, so render the same state only once.
        state = (tuple(row["series_id"] for row in rows), dict(rows[0]) if rows else None,
                 bool(self.on_download), missing_ready)
        if self._detail_state == state:
            return
        self._detail_state = state
        channel_ready = len(rows) == 1 and re.fullmatch(r"\d{8,24}", str(rows[0].get("series_id") or ""))
        self.channel_button.configure(state="normal" if channel_ready else "disabled")
        self.following_button.configure(
            state="normal" if len(rows) == 1 and self._can_toggle_following(rows[0]) else "disabled",
            text="Theo dõi lại bộ này" if len(rows) == 1 and rows[0].get("season_following", True) is False
            else "Bỏ theo dõi bộ này" if len(rows) == 1 and self._is_followed(rows[0]) else "Theo dõi bộ này")
        self.watch_serial_button.configure(state="normal" if len(rows) == 1
            and "manual" in rows[0].get("tracking_origins", ()) else "disabled")
        if self.download_button is not None:
            self.download_button.configure(state="normal" if rows and self.on_download else "disabled",
                                       text=(f"⬇ Thêm {len(rows)} phim vào tải" if len(rows) > 1 else
                                             f"⬇ Tải phim · {rows[0]['episode_count']} tập"
                                             if rows and rows[0].get("episode_count") else "⬇ Tải phim"))
        missing_text = "Tải bù các tập thiếu"
        if len(rows) > 1:
            missing_text = f"Tải bù {len(rows)} bộ đã chọn"
        elif rows:
            count = rows[0].get("additional_episodes", 0)
            if rows[0].get("local_count_origin") == "metadata":
                missing_text = f"Tải tập mới · khoảng {count} tập" if count else "Kiểm tra tập mới để tải"
            elif count:
                missing_text = f"Tải tập thiếu · khoảng {count} tập"
        if self.missing_button is not None:
            self.missing_button.configure(state="normal" if missing_ready else "disabled", text=missing_text)
        if not rows:
            self._cover_id = None
            self.copy_button.configure(state="disabled")
            self.cover_title.delete("1.0", "end")
            self.intro.delete("1.0", "end")
            self.cover_label.configure(image="", text="Chọn một phim để xem ảnh bìa.")
            return
        row = rows[0]
        self._cover_id = row["series_id"]
        self.cover_title.delete("1.0", "end")
        self.cover_title.insert("1.0", row["title"])
        self.copy_button.configure(state="normal")
        self.intro.delete("1.0", "end")
        visible = row.get("visible_local")
        info = [f"Lên nguồn: {visible:%d/%m/%Y %H:%M}" if visible else "Lên nguồn: chưa rõ",
                (f"STT: {row['movie_serial']}" + (" · mùa này chưa có số lượt tải" if row['movie_serial'].startswith("Bộ ") else ""))
                if row.get("movie_serial") else "STT: chưa được cấp",
                f"STT theo dõi đã nhập: {row['tracking_serial_input']}" if row.get("tracking_serial_input") else "",
                "Thông báo cập nhật: đã tắt cho cả bộ." if row.get("season_following", True) is False else "",
                ("🔥 Đang nằm BXH: " + rank_badges_text(row)) if row.get("rank_badges") else
                ("Chưa nằm Top 50 bảng xếp hạng nào đã đọc gần đây." if "rank_badges" in row else ""),
                f"Số tập: {row['episode_count'] or '—'}",
                "Điểm Hongguo: " + ("—" if row.get("score") is None else f"{row['score']:.1f}".replace(".", ",")),
                f"Lượt thích: {format_count(row.get('likes'))}",
                f"Xem (nguồn app): {format_count(row.get('plays'))}",
                "Số xem do nguồn app trả về, chưa xác minh là tổng lượt xem; có thể là số đã lưu từ lần quét trước.",
                f"Mã: {row['series_id']}",
                f"Thể loại: {genre_labels(row['tags'])}" if row.get("tags") else "",
                ((episode_update_note(row) + f" (+{row.get('additional_episodes', 0)} tập).\nFolder: {row.get('local_folder', '')}")
                 if update_kind(row) == "more_episodes" else
                 ("🆕 " + season_update_note(row)
                  + (f"\nTrên máy: {row['local_folder']}" if row.get("local_folder") else ""))
                 if update_kind(row) == "new_season" else
                 f"Đã có trên máy: {row['local_folder']}" if row.get("on_local") else "")]
        text = "\n".join(line for line in info if line)
        if "recommendation_score" in row or row.get("recommendation"):
            text += "\n\nĐiểm đề xuất: " + format_recommendation_number(
                row.get("recommendation_score"), approximate=bool(row.get("score_approximate")),
                retained=bool(row.get("score_retained")))
            if row.get("score_retained") and format_recommendation_number(row.get("recommendation_score")) != "—":
                as_of = row.get("score_as_of") or row.get("score_current_at")
                text += "\nĐiểm lưu lúc: " + format_measurement_time(as_of)
                reason = row.get("score_retention_reason")
                text += "\n" + (reason if isinstance(reason, str) and reason.strip() else
                                 "Điểm đã quá 90 phút; cần quét lại." if row.get("score_stale") else
                                 "Chưa có điểm mới đủ dữ liệu; giữ lần đo đã lưu.")
                attempt = format_measurement_time(row.get("score_latest_attempt_at"))
                if attempt != "—" and attempt != format_measurement_time(as_of):
                    text += "\nLượt lấy số đo gần nhất: " + attempt + " (chưa thay điểm đã lưu)."
                if row.get("tracking_finished") and not row.get("tracking_complete"):
                    text += "\nĐã qua 48 giờ; điểm lưu chưa có đủ số đo đến cuối mốc 48 giờ."
                    age = format_recommendation_number(row.get("age_hours"))
                    if age != "—":
                        text += "\nTuổi phim ở lần đo đã lưu: " + age + " giờ."
            text += "\nCông thức: tổng lượt lưu ÷ tuổi phim tính bằng phút tại lúc đo."
            text += "\nLượt lưu dùng tính điểm: " + format_count(row.get("score_collects"))
            text += "\nTuổi dùng tính điểm: " + format_recommendation_number(row.get("age_minutes")) + " phút."
            text += "\nLưu/phút trung bình: " + format_recommendation_number(row.get("average_collects_per_minute"))
            text += " (từ lúc lên phim đến lần đo lượt lưu)."
            if row.get("score_provisional") and format_recommendation_number(row.get("recommendation_score")) != "—":
                text += "\nĐiểm sơ bộ: có thể chấm từ lần đo đầu; chưa đủ lịch sử để xác nhận xu hướng tăng."
            confidence = row.get("confidence_label") or row.get("recommendation")
            if confidence:
                text += "\nĐộ tin cậy xu hướng: " + confidence
            text += "\nLý do: " + (row.get("score_reason") or "Chưa đủ dữ liệu để tính điểm.")
            samples = row.get("sample_count")
            if type(samples) is int and samples >= 0:
                text += f"\nSố lần đo đủ khoảng cách: {samples}."
            text += "\nTuổi lúc đo: " + format_movie_age(row)
            text += "\n\nΔ Điểm: " + format_score_delta(
                row.get("score_delta"), approximate=bool(row.get("score_delta_approximate")),
                retained=bool(row.get("delta_retained")))
            text += "\nLần trước: " + format_recommendation_number(row.get("score_previous"))
            text += " · " + format_measurement_time(row.get("score_previous_at"))
            text += "\nLần này: " + format_recommendation_number(
                row.get("recommendation_score"), approximate=bool(row.get("score_approximate")),
                retained=bool(row.get("score_retained")))
            text += " · " + format_measurement_time(row.get("score_current_at"))
            text += "\nΔ Lưu/phút trung bình: " + format_score_delta(row.get("score_delta_rate"))
            text += "\n" + (row.get("score_delta_reason") or "Chưa có hai lần quét đủ dữ liệu để so sánh điểm.")
            comparison = row.get("cohort_label") or row.get("season_group")
            if isinstance(comparison, str) and comparison:
                text += "\nNhóm tham khảo xu hướng: " + comparison
            text += "\nTăng lưu/giờ giữa các lần đo: " + format_recommendation_number(row.get("growth_per_hour"))
            if row.get("growth_text"):
                text += "\nTăng lượt lưu giữa các lần đo: " + row["growth_text"]
            if row.get("recommendation_detail"):
                text += "\n" + row["recommendation_detail"]
            elif row.get("recommendation_reason"):
                text += "\n" + row["recommendation_reason"]
        if row.get("intro"):
            text += "\n\n" + row["intro"]
        self.intro.insert("1.0", text)
        url = row.get("cover_url") or ""
        if url in self._cover_cache:
            self._apply_cover(row["series_id"], self._cover_cache[url])
            return
        self.cover_photo = None
        self.cover_label.configure(image="", text="Đang tải ảnh…")
        threading.Thread(target=self._fetch_cover, args=(row["series_id"], url), daemon=True).start()

    def download_selected_movie(self) -> None:
        if getattr(self, "downloads_enabled", True) is False:
            return
        rows = self._selected()
        if not rows:
            self.progress_var.set("Chọn một phim trong danh sách để tải.")
            return
        if self.on_download:
            for row in rows:
                self.on_download(dict(row))
            self.progress_var.set(f"Đã chuyển {len(rows)} phim đã chọn sang tab tải. Chọn phạm vi tập trên mỗi thẻ.")

    def download_missing_movies(self) -> None:
        if getattr(self, "downloads_enabled", True) is False:
            return
        rows = self._selected()
        if not rows or not self.on_download:
            return
        if not all(row.get("on_local") and row.get("local_folder_path") for row in rows):
            self.progress_var.set("Chọn phim đã có thư mục cùng mùa trên máy để tải bù.")
            return
        root = self.store.library_root() if callable(self.store.library_root) else self.store.library_root
        for row in rows:
            self.on_download(dict(row, download_missing=True, library_root=str(Path(root).resolve()) if root else None))
        self.progress_var.set(f"Đang đối chiếu thư mục và xếp tải phần còn thiếu / mới của {len(rows)} phim.")

    def find_movie_to_download(self) -> None:
        if getattr(self, "downloads_enabled", True) and self.on_download:
            self.on_download({"search_query": self.query_var.get().strip()})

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
            logging.warning("Hongguo daily cover download failed: %s", url)
        self._cover_cache[url] = image
        self._events.put(("cover", (series_id, image)))

    def _apply_cover(self, series_id: str, image) -> None:
        if series_id != self._cover_id:
            return
        if image is not None:
            image = image.copy()
            height = self.cover_label.master.winfo_height()
            if height > 1:
                # Keep count/update details readable below the image at 800px.
                image.thumbnail((COVER_SIZE[0], max(120, min(COVER_SIZE[1], height - 310))))
        self.cover_photo = ImageTk.PhotoImage(image) if image is not None else None
        self.cover_label.configure(image=self.cover_photo or "", text="" if image is not None else "Chưa tải được ảnh.")

    def copy_cover_title(self) -> None:
        title = self.cover_title.get("1.0", "end").strip()
        if title:
            self.clipboard_clear()
            self.clipboard_append(title)
            self.progress_var.set(f"Đã copy tên phim: {title}")

    def open_movie(self) -> None:
        rows = self._selected()
        if rows:
            webbrowser.open(rows[0]["url"])

    def copy_titles(self, _event=None) -> str:
        titles = [row["title"] for row in self._selected()]
        if titles:
            self.clipboard_clear()
            self.clipboard_append("\n".join(titles))
            self.progress_var.set(f"Đã copy {len(titles)} tên phim.")
        return "break"

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with self._view_lock:
            self._view_state.update(pending=None, closed=True)
            self._view_request += 1
        self._scan_cancel.set()
        if self._genre_dialog is not None and self._genre_dialog.winfo_exists():
            self._genre_dialog.destroy()
        for name in ("_poll_job", "_auto_job", "_hg_job", "_search_job", "_delta_job"):
            token = getattr(self, name, None)
            if token is not None:
                try:
                    self.after_cancel(token)
                except tk.TclError:
                    pass
                setattr(self, name, None)
        for marker in self._delta_markers:
            try:
                marker.destroy()
            except tk.TclError:
                pass
        self._delta_markers.clear()
        self._delta_marker_rows.clear()

    def _on_destroy(self, event) -> None:
        if event.widget is self:
            self.close()
