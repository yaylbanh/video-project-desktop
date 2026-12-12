from __future__ import annotations

from contextlib import ExitStack
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import queue
import subprocess
import sys
import threading
from pathlib import Path

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from PIL import Image, ImageOps, ImageTk

from folder_delete import delete_folders, validate_delete_targets
from app_paths import resolve_app_dir
from tk_gc import TkGarbageCollector


APP_DIR = resolve_app_dir(Path(__file__).resolve().parent,
                          frozen=getattr(sys, "frozen", False), executable=Path(sys.executable))
SETTINGS_PATH = APP_DIR / "data" / "settings.json"
APP_FOLDER_NAMES = {"video-project-desktop", "video-project-manager"}
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
DEFAULT_ROOT = Path(r"E:\Download")


def sell_app_dir() -> Path:
    """Keep the Sell edition isolated from an installed full edition."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent / "sell"


def default_library_root(downloads_enabled: bool = True, *, sell_mode: bool = False) -> Path:
    if downloads_enabled and not sell_mode and DEFAULT_ROOT.is_dir():
        return DEFAULT_ROOT
    folder = APP_DIR / "Movies"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


class Scanner:
    def __init__(self, root: Path) -> None:
        self.root = root

    def iter_movie_folders(self) -> list[Path]:
        with os.scandir(self.root) as entries:
            folders = [Path(item.path) for item in entries
                       if item.name not in APP_FOLDER_NAMES and item.is_dir()]
        return sorted(folders, key=lambda p: p.name.lower())

    def list_images(self, folder: Path) -> list[Path]:
        try:
            with os.scandir(folder) as entries:
                files = [Path(item.path) for item in entries
                         if os.path.splitext(item.name)[1].lower() in IMAGE_EXTENSIONS and item.is_file()]
        except OSError:
            return []
        return sorted(files, key=self._image_sort_key)

    @staticmethod
    def _image_sort_key(path: Path) -> tuple[int, str]:
        preferred = {"cover": 0, "folder": 1, "poster": 2}
        return (preferred.get(path.stem.lower(), 10), path.name.lower())


class ThumbnailCache:
    def __init__(self) -> None:
        self.cache: dict[str, ImageTk.PhotoImage] = {}

    def get(self, image_path: str | Path | None) -> ImageTk.PhotoImage:
        key = str(image_path) if image_path else "__placeholder__"
        if key in self.cache:
            return self.cache[key]

        if image_path and Path(image_path).exists():
            try:
                image = Image.open(image_path)
                image = ImageOps.exif_transpose(image)
                image.thumbnail((48, 64))
                canvas = Image.new("RGB", (48, 64), "#f3f4f6")
                x = (48 - image.width) // 2
                y = (64 - image.height) // 2
                canvas.paste(image.convert("RGB"), (x, y))
            except OSError:
                canvas = self._placeholder_image()
        else:
            canvas = self._placeholder_image()

        photo = ImageTk.PhotoImage(canvas)
        self.cache[key] = photo
        return photo

    def get_grid(self, image_paths: list[Path]) -> ImageTk.PhotoImage:
        if len(image_paths) <= 1:
            return self.get(image_paths[0] if image_paths else None)

        selected_paths = image_paths[:4]
        key = "grid:" + "|".join(str(path) for path in selected_paths)
        if key in self.cache:
            return self.cache[key]

        canvas = Image.new("RGB", (64, 64), "#f3f4f6")
        cells = [(1, 1), (33, 1), (1, 33), (33, 33)]
        for image_path, (x, y) in zip(selected_paths, cells):
            tile = self._tile_image(image_path, (30, 30))
            canvas.paste(tile, (x, y))

        photo = ImageTk.PhotoImage(canvas)
        self.cache[key] = photo
        return photo

    def get_gallery_tile(self, image_path: Path, size: tuple[int, int] = (120, 160)) -> ImageTk.PhotoImage:
        key = f"gallery:{size[0]}x{size[1]}:{image_path}"
        if key in self.cache:
            return self.cache[key]
        tile = self._tile_image(image_path, size)
        photo = ImageTk.PhotoImage(tile)
        self.cache[key] = photo
        return photo

    def clear(self) -> None:
        self.cache.clear()

    @staticmethod
    def _placeholder_image() -> Image.Image:
        return Image.new("RGB", (48, 64), "#d1d5db")

    @staticmethod
    def _tile_image(image_path: Path, size: tuple[int, int]) -> Image.Image:
        tile = Image.new("RGB", size, "#e5e7eb")
        try:
            image = Image.open(image_path)
            image = ImageOps.exif_transpose(image)
            image.thumbnail(size)
            x = (size[0] - image.width) // 2
            y = (size[1] - image.height) // 2
            tile.paste(image.convert("RGB"), (x, y))
        except OSError:
            pass
        return tile


class HoverTooltip:
    def __init__(self, widget: tk.Widget) -> None:
        self.widget = widget
        self.tipwindow: tk.Toplevel | None = None
        self.label: tk.Label | None = None

    def show(self, text: str, x: int, y: int) -> None:
        if not text:
            self.hide()
            return
        if self.tipwindow is None:
            self.tipwindow = tk.Toplevel(self.widget)
            self.tipwindow.wm_overrideredirect(True)
            self.tipwindow.attributes("-topmost", True)
            self.label = tk.Label(
                self.tipwindow,
                justify="left",
                background="#111827",
                foreground="#f9fafb",
                relief="solid",
                borderwidth=1,
                padx=8,
                pady=6,
                wraplength=320,
                font=("Segoe UI", 9),
            )
            self.label.pack()
        if self.label is not None:
            self.label.config(text=text)
        self.tipwindow.geometry(f"+{x + 16}+{y + 12}")
        self.tipwindow.deiconify()

    def hide(self) -> None:
        if self.tipwindow is not None:
            self.tipwindow.withdraw()


class ImageHoverPreview:
    def __init__(self, widget: tk.Widget) -> None:
        self.widget = widget
        self.popup: tk.Toplevel | None = None
        self.image_label: tk.Label | None = None
        self.photo: ImageTk.PhotoImage | None = None
        self.current_key = ""

    def show(self, image_paths: list[Path], x: int, y: int) -> None:
        existing_paths = [path for path in image_paths if path.exists()]
        if not existing_paths:
            self.hide()
            return

        key = "|".join(str(path) for path in existing_paths[:4])
        if self.popup is None:
            self.popup = tk.Toplevel(self.widget)
            self.popup.wm_overrideredirect(True)
            self.popup.attributes("-topmost", True)
            self.popup.configure(bg="#111827")
            self.image_label = tk.Label(self.popup, background="#111827", borderwidth=0, padx=8, pady=8)
            self.image_label.pack()

        if key != self.current_key:
            canvas = self._make_preview_canvas(existing_paths[:4])
            self.photo = ImageTk.PhotoImage(canvas)
            if self.image_label is not None:
                self.image_label.configure(image=self.photo)
                self.image_label.image = self.photo
            self.current_key = key

        self.popup.geometry(f"+{x + 18}+{y + 14}")
        self.popup.deiconify()

    def hide(self) -> None:
        self.current_key = ""
        if self.popup is not None:
            self.popup.withdraw()

    @staticmethod
    def _make_preview_canvas(image_paths: list[Path]) -> Image.Image:
        if len(image_paths) == 1:
            canvas = Image.new("RGB", (340, 250), "#111827")
            tile = ImageHoverPreview._fit_image(image_paths[0], (324, 234), "#1f2937")
            canvas.paste(tile, (8, 8))
            return canvas

        canvas = Image.new("RGB", (356, 276), "#111827")
        cells = [(8, 8), (182, 8), (8, 142), (182, 142)]
        for image_path, (x, y) in zip(image_paths, cells):
            tile = ImageHoverPreview._fit_image(image_path, (166, 126), "#1f2937")
            canvas.paste(tile, (x, y))
        return canvas

    @staticmethod
    def _fit_image(image_path: Path, size: tuple[int, int], background: str) -> Image.Image:
        tile = Image.new("RGB", size, background)
        try:
            image = Image.open(image_path)
            image = ImageOps.exif_transpose(image)
            image.thumbnail(size)
            x = (size[0] - image.width) // 2
            y = (size[1] - image.height) // 2
            tile.paste(image.convert("RGB"), (x, y))
        except OSError:
            pass
        return tile


class ProjectManagerApp:
    def __init__(self, root: tk.Tk, *, downloads_enabled: bool = True, sell_mode: bool = False) -> None:
        self.root = root
        self.downloads_enabled = bool(downloads_enabled)
        self.sell_mode = bool(sell_mode)
        self.app_title = "Video Project Manager"
        self.download_root = self._load_download_root()
        self.scanner = Scanner(self.download_root)
        self.thumbs = ThumbnailCache()
        self.main_tooltip: HoverTooltip | None = None
        self.image_hover_preview: ImageHoverPreview | None = None
        self.search_var = tk.StringVar(value="")
        self.root_path_var = tk.StringVar(value=f"Folder gốc hiện tại: {self.download_root}")
        self.selected_folder_path: str | None = None
        self.channel_data_dir = APP_DIR / "data" / "hongguo"
        self._main_channel_revision = None
        self.gallery_popup: tk.Toplevel | None = None
        self.gallery_popup_image: ImageTk.PhotoImage | None = None
        self.gallery_photos: list[ImageTk.PhotoImage] = []
        self._thumb_jobs: queue.Queue = queue.Queue()
        self._thumb_results: queue.Queue = queue.Queue()
        self._thumb_generation = 0
        self._folder_photos: dict[str, ImageTk.PhotoImage] = {}
        self._folder_image_paths: dict[str, list[Path]] = {}
        self._main_search_job = None
        self._deleting_folders = False
        self._confirming_folder_delete = False
        self._folder_delete_results: queue.Queue = queue.Queue()
        for _ in range(2):
            threading.Thread(target=self._thumbnail_worker, daemon=True).start()

        self.root.title(self.app_title)
        self.root.geometry("1300x820")
        self.root.minsize(1000, 640)
        self.root.configure(bg="#fff7ed")

        self.style = ttk.Style()
        self.style.theme_use("clam")
        self._configure_styles()
        self._build_ui()
        self._apply_tree_tags()
        self.refresh_main_view()
        self.root.after(100, self._poll_thumbnails)
        self.root.protocol("WM_DELETE_WINDOW", self._request_close)

    def _configure_styles(self) -> None:
        self.style.configure("App.TFrame", background="#fff7ed")
        self.style.configure("Panel.TFrame", background="#fffdf8")
        self.style.configure("Header.TLabel", background="#fff7ed", foreground="#7c2d12", font=("Segoe UI", 18, "bold"))
        self.style.configure("Sub.TLabel", background="#fff7ed", foreground="#9a3412", font=("Segoe UI", 10))
        self.style.configure("Section.TLabel", background="#fffdf8", foreground="#7c2d12", font=("Segoe UI", 11, "bold"))
        self.style.configure(
            "Treeview",
            rowheight=72,
            font=("Segoe UI", 10),
            borderwidth=0,
            background="#fffdf8",
            fieldbackground="#fffdf8",
            foreground="#3f3f46",
        )
        self.style.map(
            "Treeview",
            background=[("selected", "#fde68a")],
            foreground=[("selected", "#7c2d12")],
        )
        self.style.configure(
            "Treeview.Heading",
            font=("Segoe UI", 10, "bold"),
            background="#fed7aa",
            foreground="#7c2d12",
            relief="flat",
            borderwidth=0,
        )
        self.style.map("Treeview.Heading", background=[("active", "#fdba74")])
        self.style.configure(
            "Primary.TButton",
            font=("Segoe UI", 10, "bold"),
            padding=(14, 10),
            background="#fb7185",
            foreground="#ffffff",
            borderwidth=0,
            focusthickness=0,
        )
        self.style.map(
            "Primary.TButton",
            background=[("active", "#f43f5e"), ("pressed", "#e11d48")],
            foreground=[("active", "#ffffff"), ("pressed", "#ffffff")],
        )

    def _build_ui(self) -> None:
        outer = ttk.Frame(self.root, style="App.TFrame", padding=16)
        outer.pack(fill="both", expand=True)

        header = ttk.Frame(outer, style="App.TFrame")
        header.pack(fill="x")

        title_wrap = ttk.Frame(header, style="App.TFrame")
        title_wrap.pack(side="left", fill="x", expand=True)
        ttk.Label(title_wrap, text=self.app_title, style="Header.TLabel").pack(anchor="w")
        ttk.Label(title_wrap, textvariable=self.root_path_var, style="Sub.TLabel").pack(anchor="w", pady=(4, 0))

        toolbar = ttk.Frame(header, style="App.TFrame")
        toolbar.pack(side="right")

        ttk.Label(toolbar, text="Search", style="Sub.TLabel").pack(side="left", padx=(0, 6))
        self.search_entry = ttk.Entry(toolbar, textvariable=self.search_var, width=24, font=("Segoe UI", 10))
        self.search_entry.pack(side="left", padx=(0, 8))
        self.search_entry.bind("<KeyRelease>", self._schedule_main_search)
        self.search_entry.bind("<Escape>", lambda _event: self.clear_search())
        self.clear_search_button = ttk.Button(toolbar, text="Xóa search", style="Primary.TButton", command=self.clear_search)
        self.clear_search_button.pack(side="left", padx=(0, 8))

        self.choose_root_button = ttk.Button(toolbar, text="Chọn folder", style="Primary.TButton", command=self.choose_root_folder)
        self.choose_root_button.pack(side="left", padx=(0, 8))
        self.rescan_button = ttk.Button(toolbar, text="Quét lại", style="Primary.TButton", command=self.rescan_folders)
        self.rescan_button.pack(side="left")

        self.status_var = tk.StringVar(value="Sẵn sàng.")
        ttk.Label(outer, textvariable=self.status_var, style="Sub.TLabel").pack(anchor="w", pady=(10, 12))

        self.notebook = ttk.Notebook(outer)
        self.notebook.pack(fill="both", expand=True)
        main_frame = ttk.Frame(self.notebook, style="Panel.TFrame", padding=12)
        self.main_frame = main_frame
        self.notebook.add(main_frame, text="  Folder trên máy  ")
        self._build_main_view(main_frame)
        self.style.configure("Hongguo.Treeview", rowheight=40)
        # The old Hongguo tabs (web catalogue, watch list, hot/new rankings) were retired:
        # everything now comes from the HG app through the "Phim mới theo ngày" tab.
        self.hongguo_daily_panel = None
        self.hongguo_download_panel = None
        try:
            from hongguo_daily_ui import HongguoDailyPanel
            self.hongguo_daily_panel = HongguoDailyPanel(self.notebook, APP_DIR / "data" / "hongguo",
                                                         library_root=lambda: self.download_root,
                                                         on_download=self.open_hongguo_download if self.downloads_enabled else None,
                                                         downloads_enabled=self.downloads_enabled)
            self.notebook.add(self.hongguo_daily_panel, text="  ⚡ Phim mới theo ngày  ")
        except Exception:
            logging.exception("Không mở được tab Phim mới theo ngày")
        if self.downloads_enabled:
            try:
                from hongguo_download_ui import HongguoDownloadPanel
                self.hongguo_download_panel = HongguoDownloadPanel(
                    self.notebook, APP_DIR / "data" / "hongguo", library_root=lambda: self.download_root,
                    on_complete=self.rescan_folders, max_episode_number=3 if self.sell_mode else None)
                self.notebook.add(self.hongguo_download_panel, text="  ⬇ Tải phim Hongguo  ")
            except Exception:
                logging.exception("Không mở được tab Tải phim Hongguo")
        self.notebook.bind("<<NotebookTabChanged>>", self._on_notebook_tab_changed, add="+")

    def open_hongguo_download(self, row: dict) -> None:
        if getattr(self, "downloads_enabled", True) is False:
            return
        panel = self.hongguo_download_panel
        if panel is None:
            self.status_var.set("Chưa mở được chức năng tải phim. Kiểm tra nhật ký ứng dụng.")
            return
        self.notebook.select(panel)
        panel.load_movie(row)

    def _build_main_view(self, parent: ttk.Frame) -> None:
        left, right = self._make_split(parent, 0.66)

        actions = ttk.Frame(left, style="Panel.TFrame")
        actions.pack(fill="x", pady=(0, 8))
        self.folder_selection_var = tk.StringVar(value="Chưa chọn folder")
        ttk.Label(actions, textvariable=self.folder_selection_var, style="Sub.TLabel").pack(side="left")
        self.delete_folders_button = ttk.Button(actions, text="Xóa folder… (Delete)", command=self.delete_selected_folders, state="disabled")
        self.delete_folders_button.pack(side="right")
        ttk.Label(left, text="Ctrl / Shift: chọn nhiều · Ctrl+A: chọn tất cả đang hiển thị · Delete: xóa vĩnh viễn", style="Sub.TLabel", wraplength=580).pack(anchor="w", pady=(0, 6))
        self.main_tree = ttk.Treeview(left, columns=["folder", "channel", "open"], show="tree headings", selectmode="extended")
        self.main_tree.heading("#0", text="Ảnh")
        self.main_tree.column("#0", width=86, anchor="center", stretch=False)
        self.main_tree.heading("folder", text="Tên folder")
        self.main_tree.column("folder", width=260, anchor="w", stretch=True)
        self.main_tree.heading("channel", text="Kênh")
        self.main_tree.column("channel", width=95, minwidth=70, anchor="w", stretch=False)
        self.main_tree.heading("open", text="")
        self.main_tree.column("open", width=42, anchor="center", stretch=False)

        yscrollbar = ttk.Scrollbar(left, orient="vertical", command=self.main_tree.yview)
        yscrollbar.pack(side="right", fill="y")
        self.main_tree.configure(yscrollcommand=yscrollbar.set)
        self.main_tree.pack(fill="both", expand=True)

        self.main_tree.bind("<<TreeviewSelect>>", self.on_main_select)
        self.main_tree.bind("<Button-1>", self.on_main_tree_click)
        self.main_tree.bind("<Delete>", self.delete_selected_folders)
        self.main_tree.bind("<Control-a>", self.select_all_folders)
        self.main_tree.bind("<Control-A>", self.select_all_folders)
        self.main_tree.bind("<Motion>", self.on_main_tree_motion)
        self.main_tree.bind("<Leave>", lambda _event: self._hide_main_hover_popups())
        self.main_tooltip = HoverTooltip(self.main_tree)
        self.image_hover_preview = ImageHoverPreview(self.main_tree)

        self._build_detail_panel(right)

    def _build_detail_panel(self, parent: ttk.Frame) -> None:
        ttk.Label(parent, text="Chi tiết", style="Section.TLabel").pack(anchor="w")
        self.detail_text = tk.StringVar(value="Chọn một folder để xem ảnh bên trong.")
        ttk.Label(
            parent, textvariable=self.detail_text, style="Sub.TLabel", wraplength=420, justify="left"
        ).pack(anchor="w", pady=(8, 8))

        action_row = ttk.Frame(parent, style="Panel.TFrame")
        action_row.pack(anchor="w", fill="x")
        ttk.Button(action_row, text="Copy tên folder", style="Primary.TButton", command=self.copy_selected_name).pack(side="left")
        ttk.Button(action_row, text="Mở folder", style="Primary.TButton", command=self.open_selected_in_explorer).pack(side="left", padx=(8, 0))
        ttk.Button(action_row, text="Chọn kênh", command=self.edit_selected_channel).pack(side="left", padx=(8, 0))

        ttk.Label(parent, text="Ảnh trong folder", style="Section.TLabel").pack(anchor="w", pady=(16, 6))
        gallery_frame = ttk.Frame(parent, style="Panel.TFrame")
        gallery_frame.pack(fill="both", expand=True)

        self.gallery_canvas = tk.Canvas(gallery_frame, highlightthickness=0, background="#fffdf8")
        gallery_scrollbar = ttk.Scrollbar(gallery_frame, orient="vertical", command=self.gallery_canvas.yview)
        self.gallery_inner = ttk.Frame(self.gallery_canvas, style="Panel.TFrame")
        self.gallery_inner.bind("<Configure>", lambda _e: self.gallery_canvas.configure(scrollregion=self.gallery_canvas.bbox("all")))
        self.gallery_canvas.create_window((0, 0), window=self.gallery_inner, anchor="nw")
        self.gallery_canvas.configure(yscrollcommand=gallery_scrollbar.set)
        self.gallery_canvas.pack(side="left", fill="both", expand=True)
        gallery_scrollbar.pack(side="right", fill="y")

    def _make_split(self, parent: ttk.Frame, left_ratio: float) -> tuple[ttk.Frame, ttk.Frame]:
        wrapper = ttk.Frame(parent, style="Panel.TFrame")
        wrapper.pack(fill="both", expand=True)

        left = ttk.Frame(wrapper, style="Panel.TFrame")
        right = ttk.Frame(wrapper, style="Panel.TFrame", padding=(16, 0, 0, 0))
        left.place(relx=0, rely=0, relwidth=left_ratio, relheight=1)
        right.place(relx=left_ratio, rely=0, relwidth=1 - left_ratio, relheight=1)
        return left, right

    def _apply_tree_tags(self) -> None:
        if not hasattr(self, "main_tree"):
            return
        self.main_tree.tag_configure("odd", background="#fff7ed")
        self.main_tree.tag_configure("even", background="#fffbf5")

    def rescan_folders(self) -> None:
        if self._deleting_folders:
            return
        self.thumbs.clear()
        self.refresh_main_view()
        self.status_var.set("Đã quét lại danh sách folder.")

    def _schedule_main_search(self, _event=None) -> None:
        if self._deleting_folders:
            return
        previous = getattr(self, "_main_search_job", None)
        if previous is not None:
            self.root.after_cancel(previous)
        self._main_search_job = self.root.after(220, self.refresh_main_view)

    def refresh_main_view(self) -> None:
        if self._deleting_folders:
            return
        previous = getattr(self, "_main_search_job", None)
        if previous is not None:
            self.root.after_cancel(previous)
            self._main_search_job = None
        self._thumb_generation += 1
        self._folder_photos.clear()
        self._folder_image_paths = {}
        # Discard superseded cover requests before queuing the new view.
        try:
            while True:
                self._thumb_jobs.get_nowait()
        except queue.Empty:
            pass
        for item in self.main_tree.get_children():
            self.main_tree.delete(item)

        folders = self.scanner.iter_movie_folders() if self.download_root.exists() else []
        query = self.search_var.get().strip().casefold()
        if query:
            folders = [folder for folder in folders if query in folder.name.casefold()]

        for index, folder in enumerate(folders):
            image = self.thumbs.get(None)
            tag = "even" if index % 2 == 0 else "odd"
            self.main_tree.insert(
                "", "end",
                iid=str(folder),
                text="",
                image=image,
                values=[folder.name, "", "📁"],
                tags=(tag,),
            )
            # Directory/cover I/O belongs to the existing thumbnail workers.
            self._thumb_jobs.put((self._thumb_generation, str(folder), None))

        self.selected_folder_path = None
        self.folder_selection_var.set("Chưa chọn folder")
        self.delete_folders_button.configure(state="disabled")
        self._clear_gallery()
        search_text = self.search_var.get().strip()
        search_suffix = f"\nĐang search: {search_text}" if search_text else ""
        self.detail_text.set(f"Chọn một folder để xem ảnh bên trong.\nTổng {len(folders)} folder" + search_suffix)
        self._refresh_main_channels(force=True)

    def _on_notebook_tab_changed(self, _event=None) -> None:
        if self.notebook.select() == str(self.main_frame):
            self._refresh_main_channels()

    def _refresh_main_channels(self, *, force=False) -> None:
        if self._deleting_folders:
            return
        from hongguo_download_library import get_movie_channels, library_revision
        data_dir = getattr(self, "channel_data_dir", APP_DIR / "data" / "hongguo")
        try:
            revision = library_revision(data_dir)
            if not force and revision == getattr(self, "_main_channel_revision", None):
                return
            updates = get_movie_channels(data_dir, ({"key": row, "title": Path(row).name, "folder": row}
                                                  for row in self.main_tree.get_children()))
            for row, channel in updates.items():
                if self.main_tree.set(row, "channel") != channel:
                    self.main_tree.set(row, "channel", channel)
            self._main_channel_revision = revision
        except Exception:
            logging.exception("Không đọc được kênh của thư viện phim")
            self.status_var.set("Chưa đọc được kênh đã lưu; dữ liệu cũ được giữ nguyên.")

    def edit_selected_channel(self) -> None:
        if self._deleting_folders:
            return
        selected = self.main_tree.selection()
        if len(selected) != 1:
            messagebox.showinfo("Chọn kênh", "Chọn một bộ phim để đặt kênh.", parent=self.root)
            return
        from hongguo_channel_ui import edit_movie_channel
        folder = selected[0]
        def saved(channel):
            self._refresh_main_channels(force=True)
            self.status_var.set(f"Đã lưu kênh: {channel}" if channel else "Đã bỏ kênh của bộ phim.")
        edit_movie_channel(self.root, getattr(self, "channel_data_dir", APP_DIR / "data" / "hongguo"),
                           title=Path(folder).name, folder=folder, on_saved=saved)

    def _thumbnail_worker(self) -> None:
        while True:
            generation, folder, paths = self._thumb_jobs.get()
            if generation != self._thumb_generation:
                continue
            try:
                if paths is None:
                    paths = self.scanner.list_images(Path(folder))
                if generation != self._thumb_generation:
                    continue
                if not paths:
                    self._thumb_results.put((generation, folder, None, []))
                    continue
                if len(paths) == 1:
                    canvas = ThumbnailCache._tile_image(paths[0], (48, 64))
                else:
                    canvas = Image.new("RGB", (64, 64), "#f3f4f6")
                    for path, position in zip(paths, [(1, 1), (33, 1), (1, 33), (33, 33)]):
                        canvas.paste(ThumbnailCache._tile_image(path, (30, 30)), position)
                self._thumb_results.put((generation, folder, canvas, paths))
            except Exception:
                logging.exception("Could not load folder thumbnail: %s", folder)

    def _poll_thumbnails(self) -> None:
        try:
            for _ in range(20):
                generation, folder, image, paths = self._thumb_results.get_nowait()
                if generation == self._thumb_generation and self.main_tree.exists(folder):
                    self._folder_image_paths[folder] = paths
                    if image is not None:
                        photo = ImageTk.PhotoImage(image)
                        self._folder_photos[folder] = photo
                        self.main_tree.item(folder, image=photo)
        except queue.Empty:
            pass
        self.root.after(100, self._poll_thumbnails)

    def clear_search(self) -> str:
        if self._deleting_folders:
            return "break"
        if self.search_var.get():
            self.search_var.set("")
            self.refresh_main_view()
        return "break"

    def on_main_select(self, _event: tk.Event | None) -> None:
        if self._deleting_folders:
            return
        selection = self.main_tree.selection()
        if not selection:
            self.selected_folder_path = None
            self.folder_selection_var.set("Chưa chọn folder")
            self.delete_folders_button.configure(state="disabled")
            return
        self.folder_selection_var.set(f"Đã chọn {len(selection)} folder")
        self.delete_folders_button.configure(state="disabled" if self._deleting_folders else "normal")
        focused = self.main_tree.focus()
        folder_path = focused if focused in selection else selection[-1]
        self.selected_folder_path = folder_path
        folder = Path(folder_path)
        images = self.scanner.list_images(folder) if folder.exists() else []
        prefix = f"Đã chọn {len(selection)} folder\n\n" if len(selection) > 1 else ""
        self.detail_text.set(prefix + f"Tên folder: {folder.name}\nĐường dẫn: {folder_path}\nSố ảnh: {len(images)}")
        self._show_gallery(images)

    def _clear_gallery(self) -> None:
        for widget in self.gallery_inner.winfo_children():
            widget.destroy()
        self.gallery_photos = []

    def _show_gallery(self, images: list[Path]) -> None:
        self._clear_gallery()
        if not images:
            ttk.Label(self.gallery_inner, text="Folder này chưa có ảnh.", style="Sub.TLabel").pack(anchor="w")
            return

        columns = 3
        for index, image_path in enumerate(images):
            photo = self.thumbs.get_gallery_tile(image_path)
            self.gallery_photos.append(photo)
            row, col = divmod(index, columns)
            label = tk.Label(self.gallery_inner, image=photo, background="#e5e7eb", cursor="hand2")
            label.image = photo
            label.grid(row=row, column=col, padx=6, pady=6)
            label.bind("<Button-1>", lambda _event, path=image_path: self._open_image_popup(path))

    def _open_image_popup(self, image_path: Path) -> None:
        if not image_path.exists():
            return
        if self.gallery_popup is not None and self.gallery_popup.winfo_exists():
            self.gallery_popup.destroy()

        popup = tk.Toplevel(self.root)
        popup.title(image_path.name)
        popup.geometry("900x700")
        popup.configure(bg="#111827")
        popup.transient(self.root)
        self.gallery_popup = popup

        image_label = ttk.Label(popup, background="#111827")
        image_label.pack(fill="both", expand=True, padx=12, pady=12)

        try:
            image = Image.open(image_path)
            image = ImageOps.exif_transpose(image)
            image.thumbnail((860, 660))
            self.gallery_popup_image = ImageTk.PhotoImage(image.convert("RGB"))
            image_label.configure(image=self.gallery_popup_image)
            image_label.image = self.gallery_popup_image
        except OSError:
            ttk.Label(popup, text="Không mở được ảnh.", style="Sub.TLabel").pack()

    def on_main_tree_click(self, event: tk.Event) -> str | None:
        if self._deleting_folders:
            return "break"
        row_id = self.main_tree.identify_row(event.y)
        column_id = self.main_tree.identify_column(event.x)
        if not row_id:
            return None
        # Preserve native Ctrl/Shift selection and keyboard focus.
        if event.state & (0x0001 | 0x0004):
            return None
        column_key = self._get_main_column_key(column_id)
        if column_key == "channel":
            self.main_tree.focus_set()
            self.main_tree.focus(row_id)
            self.main_tree.selection_set(row_id)
            self.edit_selected_channel()
            return "break"
        if column_key == "open":
            self.main_tree.focus_set()
            self.main_tree.focus(row_id)
            if row_id not in self.main_tree.selection():
                self.main_tree.selection_set(row_id)
            self.open_folder_in_explorer(row_id)
            return "break"
        if column_key == "folder":
            self.root.after_idle(lambda row=row_id: self._copy_clicked_folder_name(row))
        return None

    def _copy_clicked_folder_name(self, row_id: str) -> None:
        if not self._deleting_folders and self.main_tree.selection() == (row_id,):
            name = Path(row_id).name
            self._copy_to_clipboard(name, f"Đã copy: {name}")

    def select_all_folders(self, _event: tk.Event | None = None) -> str:
        if not self._deleting_folders:
            rows = self.main_tree.get_children()
            self.main_tree.selection_set(rows)
            if rows:
                self.main_tree.focus(rows[0])
        return "break"

    def _confirm_folder_delete(self, targets: list[Path]) -> bool:
        accepted = False
        dialog = tk.Toplevel(self.root)
        dialog.title("Xóa vĩnh viễn folder")
        dialog.transient(self.root)
        dialog.geometry("820x420")
        dialog.minsize(580, 300)
        body = ttk.Frame(dialog, padding=16)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text=f"Xóa vĩnh viễn {len(targets)} folder và toàn bộ dữ liệu bên trong?", font=("Segoe UI", 12, "bold"), wraplength=520).pack(anchor="w")
        ttk.Label(body, text="Không đưa vào Thùng rác. Không thể hoàn tác thao tác này.", foreground="#b91c1c").pack(anchor="w", pady=(6, 12))
        paths_frame = ttk.Frame(body)
        paths_frame.pack(fill="both", expand=True)
        paths = tk.Listbox(paths_frame, font=("Segoe UI", 10), activestyle="none")
        vertical = ttk.Scrollbar(paths_frame, orient="vertical", command=paths.yview)
        horizontal = ttk.Scrollbar(body, orient="horizontal", command=paths.xview)
        paths.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        vertical.pack(side="right", fill="y")
        paths.pack(side="left", fill="both", expand=True)
        horizontal.pack(fill="x")
        for target in targets:
            paths.insert("end", str(target))
        buttons = ttk.Frame(body)
        buttons.pack(fill="x", pady=(14, 0))
        def accept() -> None:
            nonlocal accepted
            accepted = True
            dialog.destroy()
        cancel = ttk.Button(buttons, text="Hủy", command=dialog.destroy)
        cancel.pack(side="right", padx=(10, 0))
        tk.Button(buttons, text="Xóa vĩnh viễn", command=accept, background="#b91c1c", foreground="white", padx=16, pady=4).pack(side="right")
        dialog.bind("<Escape>", lambda _event: dialog.destroy())
        dialog.protocol("WM_DELETE_WINDOW", dialog.destroy)
        dialog.update_idletasks()
        x = max(0, self.root.winfo_rootx() + (self.root.winfo_width() - 820) // 2)
        y = max(0, self.root.winfo_rooty() + (self.root.winfo_height() - 420) // 2)
        dialog.geometry(f"820x420+{x}+{y}")
        dialog.grab_set()
        dialog.after_idle(cancel.focus_set)
        self.root.wait_window(dialog)
        return accepted

    def delete_selected_folders(self, event: tk.Event | None = None) -> str:
        if self._deleting_folders or self._confirming_folder_delete:
            return "break"
        if event is not None and (self.root.focus_get() != self.main_tree or not self.main_tree.winfo_viewable()):
            return "break"
        selected = self.main_tree.selection()
        return self.delete_local_folders(selected)

    def delete_local_folders(self, selected) -> str:
        """One confirmation and deletion path for folder and watched-film views."""
        if self._deleting_folders or self._confirming_folder_delete:
            return "break"
        if not selected:
            self.status_var.set("Chọn folder cần xóa bằng Ctrl hoặc Shift.")
            return "break"
        root = self.download_root
        try:
            targets = validate_delete_targets(root, selected)
        except (OSError, ValueError) as exc:
            messagebox.showerror("Không thể xóa folder", str(exc), parent=self.root)
            return "break"
        self._confirming_folder_delete = True
        try:
            accepted = self._confirm_folder_delete(targets)
        finally:
            self._confirming_folder_delete = False
        if not accepted:
            return "break"
        self._deleting_folders = True
        self._thumb_generation += 1
        self._hide_main_hover_popups()
        self._clear_gallery()
        self._set_folder_delete_busy(True)
        self.status_var.set(f"Đang xóa vĩnh viễn {len(targets)} folder…")
        self.folder_selection_var.set(f"Đang xóa 0/{len(targets)} folder")
        def work() -> None:
            try:
                result = delete_folders(root, targets, on_deleted=lambda path: self._folder_delete_results.put(("progress", path)))
                self._folder_delete_results.put(("done", (result, "")))
            except Exception as exc:
                logging.exception("Folder deletion failed")
                self._folder_delete_results.put(("error", str(exc)))
        threading.Thread(target=work, daemon=True).start()
        self.root.after(100, lambda: self._poll_folder_deletion(len(targets), 0))
        return "break"

    def _set_folder_delete_busy(self, busy: bool) -> None:
        self.main_tree.state(["disabled"] if busy else ["!disabled"])
        for widget in (self.search_entry, self.clear_search_button, self.choose_root_button, self.rescan_button):
            widget.configure(state="disabled" if busy else "normal")
        self.delete_folders_button.configure(state="disabled")

    def _poll_folder_deletion(self, total: int, completed: int) -> None:
        try:
            while True:
                kind, payload = self._folder_delete_results.get_nowait()
                if kind == "progress":
                    completed += 1
                    self.folder_selection_var.set(f"Đã xóa {completed}/{total} folder")
                    continue
                self._deleting_folders = False
                self._set_folder_delete_busy(False)
                self.thumbs.clear()
                self.refresh_main_view()
                if kind == "error":
                    self.status_var.set("Xóa folder chưa hoàn tất.")
                    messagebox.showerror("Xóa folder chưa hoàn tất", payload, parent=self.root)
                else:
                    result, warning = payload
                    daily = getattr(self, "hongguo_daily_panel", None)
                    if daily is not None:
                        # Deleted folders change which seasons count as "on this computer".
                        try:
                            daily.store.forget_local()
                            daily.refresh()
                        except Exception:
                            logging.exception("Could not refresh the Hongguo tab after folder deletion")
                    self.status_var.set(f"Đã xóa vĩnh viễn {len(result.deleted)}/{total} folder." + warning)
                    if result.errors:
                        details = "\n\n".join(f"{path}\n{error}" for path, error in result.errors)
                        messagebox.showerror("Một số folder chưa xóa sạch", details, parent=self.root)
                return
        except queue.Empty:
            self.root.after(100, lambda: self._poll_folder_deletion(total, completed))

    def _request_close(self) -> None:
        if self._deleting_folders:
            messagebox.showinfo("Đang xóa folder", "Vui lòng chờ lượt xóa hoàn tất rồi đóng app.", parent=self.root)
            return
        panel = getattr(self, "hongguo_download_panel", None)
        if panel is not None:
            if panel.busy and not messagebox.askokcancel(
                    "Đang tải phim", "App đang đọc nguồn hoặc tải phim. Dừng và đóng app?\n"
                    "File tải dở sẽ được giữ để tiếp tục sau.", parent=self.root):
                return
            panel.close()
        self.root.destroy()

    def on_main_tree_motion(self, event: tk.Event) -> None:
        row_id = self.main_tree.identify_row(event.y)
        region = self.main_tree.identify_region(event.x, event.y)
        column_id = self.main_tree.identify_column(event.x)
        column_key = self._get_main_column_key(column_id)
        if row_id and column_id == "#0" and region in {"tree", "cell"}:
            self._hide_main_tooltip()
            images = getattr(self, "_folder_image_paths", {}).get(row_id, [])
            if images and self.image_hover_preview is not None:
                root_x = self.main_tree.winfo_rootx() + event.x
                root_y = self.main_tree.winfo_rooty() + event.y
                self.image_hover_preview.show(images[:4], root_x, root_y)
                self.main_tree.configure(cursor="hand2")
                return
        self._hide_image_hover_preview()
        clickable = {"folder", "channel", "open"}
        self.main_tree.configure(cursor="hand2" if column_key in clickable else "")

    def _hide_main_tooltip(self) -> None:
        if self.main_tooltip is not None:
            self.main_tooltip.hide()

    def _hide_image_hover_preview(self) -> None:
        if self.image_hover_preview is not None:
            self.image_hover_preview.hide()

    def _hide_main_hover_popups(self) -> None:
        self._hide_main_tooltip()
        self._hide_image_hover_preview()

    def _get_main_column_key(self, column_id: str) -> str | None:
        if column_id == "#0":
            return None
        if not column_id.startswith("#"):
            return None
        try:
            index = int(column_id[1:]) - 1
        except ValueError:
            return None
        columns = list(self.main_tree["columns"])
        if 0 <= index < len(columns):
            return columns[index]
        return None

    def copy_selected_name(self) -> None:
        if not self.selected_folder_path:
            self._copy_to_clipboard("", "")
            return
        folder = Path(self.selected_folder_path)
        self._copy_to_clipboard(folder.name, f"Đã copy: {folder.name}")

    def open_selected_in_explorer(self) -> None:
        if not self.selected_folder_path:
            return
        self.open_folder_in_explorer(self.selected_folder_path)

    def open_folder_in_explorer(self, folder_path: str) -> None:
        path = Path(folder_path)
        if not path.exists():
            self.status_var.set("Folder này hiện không còn tồn tại.")
            return
        try:
            subprocess.Popen(["explorer", str(path)])
        except Exception as exc:
            self.status_var.set(f"Mở folder thất bại: {exc}")
            return
        self.status_var.set(f"Đã mở folder: {path.name}")

    def _copy_to_clipboard(self, text: str, success_message: str) -> None:
        value = text.strip()
        if not value:
            self.status_var.set("Chưa chọn folder để copy tên.")
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(value)
        self.root.update()
        self.status_var.set(success_message)

    def choose_root_folder(self) -> None:
        if self._deleting_folders:
            return
        selected = filedialog.askdirectory(
            title="Chọn folder gốc để quản lý",
            initialdir=str(self.download_root if self.download_root.exists()
                           else default_library_root(getattr(self, "downloads_enabled", True),
                                                     sell_mode=getattr(self, "sell_mode", False))),
            mustexist=True,
        )
        if not selected:
            return

        new_root = Path(selected)
        self.download_root = new_root
        self.scanner = Scanner(new_root)
        self.thumbs.clear()
        self.root_path_var.set(f"Folder gốc hiện tại: {new_root}")
        self._save_download_root(new_root)
        self.status_var.set(f"Đã đổi folder gốc sang: {new_root}")
        self.refresh_main_view()

    def _load_download_root(self) -> Path:
        SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
        if SETTINGS_PATH.exists():
            try:
                data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
                root_str = str(data.get("download_root", "")).strip()
                if root_str:
                    candidate = Path(root_str)
                    if candidate.is_dir():
                        return candidate
            except (json.JSONDecodeError, OSError):
                pass
        return default_library_root(getattr(self, "downloads_enabled", True),
                                    sell_mode=getattr(self, "sell_mode", False))

    def _save_download_root(self, root_path: Path) -> None:
        SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
        SETTINGS_PATH.write_text(
            json.dumps({"download_root": str(root_path)}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )


def open_notification_results(app, request: dict) -> None:
    # Notifications of the retired tabs (or of an old scheduled scan) open the remaining Hongguo tab.
    panel = getattr(app, "hongguo_daily_panel", None)
    if panel is not None:
        app.notebook.select(panel)
        if request.get("view") == "updates":
            from hongguo_daily_ui import MODE_SEASONS
            panel.mode_var.set(MODE_SEASONS)
            panel.show_seen_var.set(True)
            panel.excluded_var.set(False)
            panel._mode_changed()


def open_download_request(app, arguments: list[str]) -> bool:
    """Open link analysis or name search, without starting a download."""
    if getattr(app, "downloads_enabled", True) is False:
        return False
    flag = next((value for value in ("--download-url", "--download-search") if value in arguments), None)
    if flag is None:
        return False
    index = arguments.index(flag) + 1
    if (index >= len(arguments) or arguments[index].startswith("--")
            or flag == "--download-search" and not arguments[index].strip()):
        app.status_var.set("Thiếu link sau --download-url." if flag == "--download-url"
                           else "Thiếu tên phim sau --download-search.")
        return False
    request = {"url": arguments[index]} if flag == "--download-url" else {"search_query": arguments[index].strip()}
    app.open_hongguo_download(request)
    return True


def resume_download_request(app, arguments: list[str]) -> bool:
    """Resume the saved queue only when explicitly requested at launch."""
    if getattr(app, "downloads_enabled", True) is False or "--resume-downloads" not in arguments:
        return False
    panel = app.hongguo_download_panel
    if panel is None:
        return False
    app.notebook.select(panel)
    panel.start_queue()
    return True


def main(*, downloads_enabled: bool = True, sell_mode: bool = False) -> None:
    global APP_DIR, SETTINGS_PATH
    if sell_mode or not downloads_enabled:
        APP_DIR = sell_app_dir()
        SETTINGS_PATH = APP_DIR / "data" / "settings.json"
    APP_DIR.mkdir(parents=True, exist_ok=True)
    log_dir = APP_DIR / "data" / "hongguo"
    log_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[RotatingFileHandler(log_dir / "hongguo.log", maxBytes=1_000_000, backupCount=2, encoding="utf-8")],
    )
    if "--hongguo-scan" in sys.argv:
        raise SystemExit(run_hongguo_scan(downloads_enabled=downloads_enabled, sell_mode=sell_mode))
    # Source and portable launches may resolve to the same data directory.
    # Hold one OS lock before either instance can read or later save the queue.
    from hongguo_download_state import FileLockBusy, _raw_file_lock
    with ExitStack() as desktop:
        try:
            desktop.enter_context(_raw_file_lock(log_dir / "desktop.lock"))
        except FileLockBusy:
            messagebox.showinfo("Ứng dụng đang mở",
                "Video Project Manager đã mở với thư mục dữ liệu này. "
                "Hãy dùng cửa sổ đang mở hoặc đóng cửa sổ đó trước khi mở lại.")
            return
        root = tk.Tk()
        collector = TkGarbageCollector(root)
        try:
            app = ProjectManagerApp(root, downloads_enabled=downloads_enabled, sell_mode=sell_mode)
            from hongguo_windows import parse_notification_request
            request = parse_notification_request(sys.argv[1:])
            if request is not None:
                open_notification_results(app, request)
            if downloads_enabled and any(flag in sys.argv for flag in ("--download-url", "--download-search")):
                root.after(0, lambda: open_download_request(app, sys.argv[1:]))
            if downloads_enabled and "--resume-downloads" in sys.argv:
                root.after(0, lambda: resume_download_request(app, sys.argv[1:]))
            root.mainloop()
        finally:
            collector.stop()


def run_hongguo_scan(*, downloads_enabled: bool = True, sell_mode: bool = False) -> int:
    """Task Scheduler entry point: no application window or console is created."""
    from hongguo_monitor import MovieStore
    from hongguo_windows import show_notification

    store = MovieStore(APP_DIR / "data" / "hongguo")
    if not store.settings()["enabled"]:
        logging.info("Hongguo scheduled scan skipped: disabled")
        return 0
    try:
        library_root = default_library_root(downloads_enabled, sell_mode=sell_mode)
        if SETTINGS_PATH.exists():
            data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
            candidate = Path(data.get("download_root", str(library_root)))
            if candidate.is_dir():
                library_root = candidate
        store.sync_local_library(library_root)
        result = store.scan(progress=lambda text: logging.info("%s", text))
        logging.info("Hongguo scan: status=%s total=%s new=%s", result["status"], result["total"], result["new_count"])
        if result["status"] != "busy":
            notified = store.notify_pending(lambda movies: show_notification(APP_DIR, movies))
            if notified:
                logging.info("Windows accepted notification for %s movie(s)", notified)
        metadata = store.metadata()
        config = store.settings()
        agent = metadata.get("agent_status", {})
        if config.get("agent_enabled"):
            if agent.get("quota_limited"):
                logging.warning("ChatGPT agent dừng để giữ hạn mức gói; remaining=%s", agent.get("remaining_percent"))
                return 0
            if agent.get("login_required"):
                logging.warning("ChatGPT agent cần đăng nhập bằng tài khoản ChatGPT trong Codex.")
                return 0
            if agent.get("failed") or agent.get("network_error"):
                logging.warning("ChatGPT agent chưa hoàn tất: %s", agent.get("error", "Lỗi kết nối hoặc dữ liệu"))
                return 1
        search = metadata.get("search_status", {})
        if not config.get("agent_enabled") and config.get("deep_search") and (search.get("failed") or search.get("circuit_broken")):
            logging.warning("Tra cứu theo tên còn lỗi: checked=%s total=%s remaining=%s failed=%s",
                            search.get("checked"), search.get("total"), search.get("remaining"), search.get("failed"))
            return 1
        return 0
    except Exception:
        logging.exception("Hongguo background scan failed")
        return 1


if __name__ == "__main__":
    main()
