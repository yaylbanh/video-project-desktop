from __future__ import annotations

import os
import subprocess
from pathlib import Path
import queue
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk
import webbrowser

from PIL import ImageTk

from hongguo_ui import SCAN_ALL_TEXT, display_time
from local_covers import find_local_cover, folder_display_name, render_local_thumbnail
from cover_hover import CoverHover, PreviewRequest, PreviewResult, load_preview


class HongguoWatchPanel(ttk.Frame):
    def __init__(self, parent, owner) -> None:
        super().__init__(parent, style="Panel.TFrame", padding=12)
        self.owner = owner
        self.store = owner.store
        self.unread_var = tk.BooleanVar(value=True)
        self.query_var = tk.StringVar()
        self.summary_var = tk.StringVar()
        self.detail_var = tk.StringVar(value="Chọn một cập nhật hoặc một bộ trên máy để xem bằng chứng đối chiếu.")
        self.update_records = {}
        self.library_records = {}
        self.review_records = {}
        self.selected_movie = None
        self.selected_folder = None
        self.notification_view = False
        self._cover_jobs = queue.Queue()
        self._cover_results = queue.Queue()
        self._cover_pending = set()
        self._cover_cache = {}
        self._cover_rows = {}
        self._cover_closed = False
        self._build()
        self.cover_hover = CoverHover(self, self._cover_jobs,
                                     can_load=lambda: not getattr(self.owner, "local_delete_busy", False))
        for tree in (self.updates, self.library):
            self.cover_hover.attach(tree, lambda row, tree=tree: self._cover_rows.get(tree, {}).get(row, ()))
        self.refresh()
        threading.Thread(target=type(self)._cover_worker, args=(self._cover_jobs, self._cover_results), daemon=True).start()
        self.bind("<Destroy>", self._cover_destroyed, add="+")
        self.after(150, self._poll_covers)
        self.after(4000, self._periodic)

    def _build(self) -> None:
        ttk.Label(self, text="Theo dõi các bộ trên máy", style="Section.TLabel").pack(anchor="w")
        ttk.Label(self, text="Tìm mùa cao hơn mùa đã có và số tập tăng ở bộ đã ghép đúng. Kết quả chưa khớp được ghi rõ để kiểm tra.",
                  style="Sub.TLabel", wraplength=1150).pack(anchor="w", pady=(4, 8))
        toolbar = ttk.Frame(self, style="Panel.TFrame")
        toolbar.pack(fill="x", pady=(0, 6))
        ttk.Button(toolbar, text=SCAN_ALL_TEXT, command=self.owner.scan_now).pack(side="left")
        ttk.Button(toolbar, text="Ghép đúng phim…", command=self.link_movie).pack(side="left", padx=(8, 0))
        ttk.Button(toolbar, text="Bỏ ghép thủ công", command=self.unlink_movie).pack(side="left", padx=(8, 0))
        ttk.Button(toolbar, text="Cài đặt ChatGPT agent", command=lambda: self.master.select(self.owner)).pack(side="left", padx=(8, 0))
        ttk.Button(toolbar, text="Đánh dấu tất cả cập nhật đã xem", command=self.mark_seen).pack(side="right")
        local_actions = ttk.Frame(self, style="Panel.TFrame")
        local_actions.pack(fill="x", pady=(0, 6))
        ttk.Label(local_actions, text="Ctrl / Shift: chọn nhiều bộ · Ctrl+C: copy tên phim · Xóa phim sẽ chọn mọi folder của bộ trên máy.",
                  style="Sub.TLabel", wraplength=650).pack(side="left")
        self.delete_local_button = ttk.Button(local_actions, text="Xóa phim trên máy… (Delete)", command=self.delete_selected_local_movies)
        self.delete_local_button.pack(side="right")
        ttk.Button(local_actions, text="Copy tên phim (Ctrl+C)", command=self.copy_titles).pack(side="right", padx=(0, 8))
        ttk.Label(self, textvariable=self.summary_var, style="Sub.TLabel", wraplength=1150).pack(anchor="w", pady=(2, 4))
        ttk.Label(self, textvariable=self.owner.status_var, style="Sub.TLabel", wraplength=1150).pack(anchor="w", pady=(0, 8))

        filters = ttk.Frame(self, style="Panel.TFrame")
        filters.pack(fill="x", pady=(0, 8))
        ttk.Checkbutton(filters, text="Chỉ cập nhật chưa xem", variable=self.unread_var, command=self.refresh).pack(side="left")
        ttk.Label(filters, text="Tìm bộ:", style="Sub.TLabel").pack(side="left", padx=(16, 6))
        search = ttk.Entry(filters, textvariable=self.query_var, width=35)
        search.pack(side="left")
        search.bind("<KeyRelease>", lambda _e: self.refresh())
        ttk.Button(filters, text="Tra lại toàn bộ tên…", command=self.rescan_all_names).pack(side="right")

        self.tabs = ttk.Notebook(self)
        self.tabs.pack(fill="both", expand=True)
        update_frame = ttk.Frame(self.tabs, style="Panel.TFrame")
        library_frame = ttk.Frame(self.tabs, style="Panel.TFrame")
        review_frame = ttk.Frame(self.tabs, style="Panel.TFrame")
        self.tabs.add(update_frame, text="Có tập / mùa mới")
        self.tabs.add(library_frame, text="Các bộ đã đối chiếu")
        self.tabs.add(review_frame, text="Agent cần xác nhận")
        self.tabs.bind("<<NotebookTabChanged>>", self._select_active)
        ttk.Style(self).configure("HongguoWatch.Treeview", rowheight=94)
        self.updates = self._tree(update_frame, (
            ("kind", "Cập nhật", 100), ("local", "Folder trên máy", 320),
            ("source", "Phim trên nguồn", 310), ("comparison", "Đối chiếu", 180), ("date", "Phát hiện lúc", 135),
        ), with_cover=True, copy_after="source")
        self.library = self._tree(library_frame, (
            ("folder", "Bộ trên máy", 380), ("season", "Mùa đã có", 80),
            ("episodes", "Mốc tập lúc tải", 100), ("status", "Trạng thái ghép", 190), ("source", "Phim trên nguồn", 300),
        ), with_cover=True, copy_after="folder")
        self.reviews = self._tree(review_frame, (
            ("local", "Bộ đang làm", 320), ("source", "Agent tìm được", 350),
            ("reason", "Cần kiểm tra", 420),
        ), copy_after="source")
        review_actions = ttk.Frame(review_frame, style="Panel.TFrame", padding=(0, 8))
        review_actions.pack(fill="x")
        ttk.Label(review_actions, text="Sau khi mở nguồn và kiểm tra đúng bộ, xác nhận loại phim:", style="Sub.TLabel").pack(side="left", padx=(0, 8))
        self.review_type = tk.StringVar(value="Hoạt hình")
        self.review_type_box = ttk.Combobox(review_actions, values=("Hoạt hình", "Phim AI", "Người đóng"),
                                          textvariable=self.review_type, state="readonly", width=14)
        self.review_type_box.pack(side="left", padx=(0, 8))
        ttk.Button(review_actions, text="Xác nhận ghép", command=self.approve_review).pack(side="left")
        self.updates.bind("<<TreeviewSelect>>", self._select_active)
        self.library.bind("<<TreeviewSelect>>", self._select_active)
        for tree in (self.updates, self.library):
            tree.configure(selectmode="extended")
            tree.bind("<Delete>", self.delete_selected_local_movies)
        self.reviews.bind("<<TreeviewSelect>>", self._select_active)
        for tree in (self.updates, self.library, self.reviews):
            tree.bind("<Control-c>", self.copy_titles)
            tree.bind("<Control-C>", self.copy_titles)
            tree.bind("<Button-1>", self._copy_icon_click)
        self.updates.bind("<Double-1>", self._open_update_click)

        ttk.Label(self, textvariable=self.detail_var, style="Sub.TLabel", wraplength=1160, justify="left").pack(anchor="w", pady=(10, 6))
        buttons = ttk.Frame(self, style="Panel.TFrame")
        buttons.pack(fill="x")
        ttk.Button(buttons, text="Mở phim để kiểm tra", command=self.open_movie).pack(side="left")
        ttk.Button(buttons, text="Mở folder trên máy", command=self.open_folder).pack(side="left", padx=(8, 0))

    @staticmethod
    def _tree(parent, columns, with_cover=False, copy_after=None):
        frame = ttk.Frame(parent, style="Panel.TFrame")
        frame.pack(fill="both", expand=True)
        tree = ttk.Treeview(frame, columns=[column[0] for column in columns], show="tree headings" if with_cover else "headings", selectmode="browse", style="HongguoWatch.Treeview" if with_cover else "Hongguo.Treeview")
        if with_cover:
            tree.heading("#0", text="Cover máy")
            tree.column("#0", width=88, minwidth=88, stretch=False, anchor="center")
        for key, title, width in columns:
            tree.heading(key, text=title)
            tree.column(key, width=width, minwidth=min(80, width), stretch=True)
        if copy_after:
            data_columns = [column[0] for column in columns]
            tree.configure(columns=(*data_columns, "copy"))
            tree.heading("copy", text="Copy")
            tree.column("copy", width=42, minwidth=42, stretch=False, anchor="center")
            data_columns.insert(data_columns.index(copy_after) + 1, "copy")
            tree.configure(displaycolumns=data_columns)
        vertical = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        horizontal = ttk.Scrollbar(frame, orient="horizontal", command=tree.xview)
        tree.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        vertical.pack(side="right", fill="y")
        horizontal.pack(side="bottom", fill="x")
        tree.pack(fill="both", expand=True)
        return tree

    def refresh(self) -> None:
        query = self.query_var.get().strip()
        events = self.store.list_updates(only_new=self.unread_var.get(), query=query,
                                         include_all_types=self.notification_view)
        self.update_records = {event["event_key"]: event for event in events}
        selected = self.updates.selection()
        update_focus = self.updates.focus()
        update_scroll = self.updates.yview()
        self.updates.delete(*self.updates.get_children())
        self._cover_rows[self.updates] = {}
        for event in events:
            kind = "Mùa mới" if event["kind"] == "new_season" else "Thêm tập"
            folders = event.get("local_folders") or []
            local = Path(folders[-1]).name if folders else event.get("local_title", "")
            if len(folders) > 1:
                local += f" (+{len(folders) - 1} folder)"
            if event["kind"] == "new_season":
                comparison = f"Mùa {event.get('local_season', '?')} → {event.get('source_season', '?')}"
            else:
                comparison = f"{event.get('old_episode_count', '?')} → {event.get('new_episode_count', '?')} tập"
            self.updates.insert("", "end", iid=event["event_key"], values=(kind, local, event["title"], comparison, display_time(event.get("first_seen")), "📋"))
            self._register_cover(self.updates, event["event_key"], folders)
        surviving_updates = tuple(key for key in selected if key in self.update_records)
        if surviving_updates:
            self.updates.selection_set(surviving_updates)
        if update_focus in self.update_records:
            self.updates.focus(update_focus)
        elif surviving_updates:
            self.updates.focus(surviving_updates[0])
        if update_scroll:
            self.updates.yview_moveto(update_scroll[0])

        details = self.store.watch_details()
        confirmed = {}
        for match in details.get("confirmed", []):
            confirmed.setdefault(match["folder_path"], []).append(match)
        ambiguous_paths = set()
        for ambiguous in details.get("ambiguous", []):
            if isinstance(ambiguous, dict):
                ambiguous_paths.update(ambiguous.get("local_folders", []))
                if ambiguous.get("folder_path"):
                    ambiguous_paths.add(ambiguous["folder_path"])
        families = {}
        for family in details.get("families", []):
            if family.get("matched"):
                for path in family.get("local_folders", []):
                    families[path] = family
        catalogue = {movie["series_id"]: movie for movie in self.store.list_movies()}
        self.library_records = {}
        selection = self.library.selection()
        library_focus = self.library.focus()
        library_scroll = self.library.yview()
        self.library.delete(*self.library.get_children())
        self._cover_rows[self.library] = {}
        entries = details.get("entries", [])
        if not entries:
            entries = details.get("unmatched", [])
        for entry in entries:
            path = entry["folder_path"]
            matches = confirmed.get(path, [])
            sources = [catalogue[m["series_id"]] for m in matches if m["series_id"] in catalogue]
            status = "Đã ghép đúng" if matches else "Chưa thấy trong phạm vi dò"
            if not matches and path in families:
                status = "Cùng bộ · có mùa khác"
                sources = families[path].get("source_movies", [])
            if path in ambiguous_paths:
                status = "Nhiều kết quả · cần ghép"
            text = entry.get("title", entry.get("folder_name", path))
            if query and query.casefold() not in (text + " " + path + " " + status).casefold():
                continue
            self.library_records[path] = {"entry": entry, "sources": sources, "status": status}
            self.library.insert("", "end", iid=path, values=(
                entry.get("folder_name", text), entry.get("season") or "?",
                entry.get("episode_count") or entry.get("local_episode_count") or "?", status,
                " · ".join(source["title"] for source in sources),
                "📋",
            ))
            self._register_cover(self.library, path, [path])
        surviving_library = tuple(key for key in selection if key in self.library_records)
        if surviving_library:
            self.library.selection_set(surviving_library)
        if library_focus in self.library_records:
            self.library.focus(library_focus)
        elif surviving_library:
            self.library.focus(surviving_library[0])
        if library_scroll:
            self.library.yview_moveto(library_scroll[0])
        summary = self.store.watch_summary()
        root = summary.get("root", "Chưa đối chiếu folder")
        matched = len(set(confirmed) | set(families))
        meta = self.store.metadata()
        search = ""
        if self.store.settings().get("deep_search") and meta.get("search_total"):
            search = f"  |  Tra tên: {meta.get('search_checked', 0)}/{meta['search_total']}; còn {meta.get('search_remaining', 0)}"
            if meta.get("search_partial"):
                search += " · kết quả có giới hạn"
        self.summary_var.set(f"Folder: {root}  |  Đã đọc {len(entries)} folder; ghép rõ {matched}; còn {max(0, len(entries)-matched)} chưa ghép  |  {len(events)} cập nhật đang hiển thị" + search)
        agent = meta.get("agent_status", {})
        if self.store.settings().get("agent_enabled") and isinstance(agent, dict) and agent.get("total"):
            self.summary_var.set(self.summary_var.get() +
                                 f"  |  Agent đã xử lý {agent.get('checked', 0)}/{agent['total']}; còn {agent.get('remaining', 0)} nhóm")
        reviews = self.store.list_agent_reviews()
        reviews = reviews if isinstance(reviews, list) else []
        selected_review = self.reviews.selection()
        self.review_records = {str(review["review_id"]): review for review in reviews}
        self.reviews.delete(*self.reviews.get_children())
        for key, review in self.review_records.items():
            self.reviews.insert("", "end", iid=key, values=(review.get("query", review.get("family_key", "")),
                               review.get("title", ""), review.get("reason", "Chưa đủ bằng chứng để tự ghép"), "📋"))
        if selected_review and selected_review[0] in self.review_records:
            self.reviews.selection_set(selected_review[0])
        labels = {"comic-drama": "Hoạt hình", "ai-drama": "Phim AI", "real-drama": "Người đóng"}
        allowed = [labels[kind] for kind in self.store.settings().get("content_types", ["comic-drama", "ai-drama"]) if kind in labels]
        self.review_type_box.configure(values=allowed)
        if allowed and self.review_type.get() not in allowed:
            self.review_type.set(allowed[0])
        self._select_active()

    @staticmethod
    def _focused_selected_row(tree):
        selection = tree.selection()
        focused = tree.focus()
        return focused if focused in selection else selection[0] if selection else None

    @staticmethod
    def _local_path_key(value) -> str | None:
        if not isinstance(value, (str, Path)) or not str(value).strip():
            return None
        return os.path.normcase(os.path.abspath(os.fspath(value)))

    def _selected_movie_folders(self, tree) -> list[str]:
        """Use only explicit library metadata; a web result cannot invent a path."""
        folders = []
        if tree == self.updates:
            for key in tree.selection():
                folders.extend(self.update_records.get(key, {}).get("local_folders") or [])
        elif tree == self.library:
            details = self.store.watch_details()
            entries = details.get("entries") or details.get("unmatched") or []
            families = details.get("families") or []
            for key in tree.selection():
                record = self.library_records.get(key)
                if not record:
                    continue
                entry = record["entry"]
                selected_key = self._local_path_key(entry.get("folder_path"))
                if selected_key is None:
                    continue
                folders.append(entry["folder_path"])
                base = entry.get("base_title")
                if base:
                    folders.extend(item["folder_path"] for item in entries
                                   if item.get("base_title") == base and item.get("folder_path"))
                for family in families:
                    known = family.get("local_folders") or []
                    if selected_key in {self._local_path_key(path) for path in known}:
                        folders.extend(known)
                for event in self.update_records.values():
                    known = event.get("local_folders") or []
                    if selected_key in {self._local_path_key(path) for path in known}:
                        folders.extend(known)
        unique = []
        seen = set()
        for value in folders:
            key = self._local_path_key(value)
            if key is not None and key not in seen:
                seen.add(key)
                unique.append(str(value))
        return unique

    def delete_selected_local_movies(self, event=None) -> str:
        if getattr(self.owner, "local_delete_busy", False):
            return "break"
        if event is not None:
            tree = event.widget
            if tree not in (self.updates, self.library) or self.focus_get() != tree or not tree.winfo_viewable():
                return "break"
        else:
            index = self.tabs.index(self.tabs.select())
            tree = self.updates if index == 0 else self.library if index == 1 else None
        paths = self._selected_movie_folders(tree) if tree is not None else []
        if not paths:
            messagebox.showinfo("Xóa phim trên máy", "Chọn phim trong Có tập / mùa mới hoặc Các bộ đã đối chiếu có folder trên máy.", parent=self.winfo_toplevel())
            return "break"
        delete = getattr(self.owner, "delete_local_folders", None)
        if not callable(delete):
            messagebox.showerror("Xóa phim trên máy", "Chưa mở được thao tác xóa. Hãy mở lại ứng dụng rồi thử lại.", parent=self.winfo_toplevel())
            return "break"
        delete(paths)
        return "break"

    def show_notification(self, event_keys: list[str] | None = None, series_ids: list[str] | None = None) -> bool:
        """Reveal a saved alert without marking it read or changing scan settings."""
        self.notification_view = True
        self.unread_var.set(False)
        self.query_var.set("")
        self.selected_movie = None
        self.selected_folder = None
        self.updates.selection_remove(self.updates.selection())
        self.tabs.select(0)
        self.refresh()
        keys = event_keys or []
        ids = set(series_ids or [])
        wanted = next((key for key in keys if key in self.update_records), None)
        if wanted is None and ids:
            wanted = next((key for key, event in self.update_records.items() if event.get("series_id") in ids), None)
        if wanted is None and not keys and not ids and self.update_records:
            wanted = next(iter(self.update_records))
        if wanted is not None:
            self.updates.selection_set(wanted)
            self.updates.focus(wanted)
            self.updates.see(wanted)
            self.select_update()
            return True
        self.detail_var.set("Không tìm thấy kết quả của thông báo này. Danh sách hiện hiển thị mọi cập nhật đã lưu.")
        return False

    def _register_cover(self, tree, row, folders) -> None:
        key = tuple(dict.fromkeys(str(folder) for folder in folders if folder))
        self._cover_rows[tree][row] = key
        self._apply_cover(tree, row, key)

    def _apply_cover(self, tree, row, key) -> None:
        cached = self._cover_cache.get(key)
        if cached is None:
            return
        photo, label, preferred, _loaded = cached
        tree.item(row, image=photo or "", text="" if photo else "Chưa có ảnh")
        if tree == self.updates and label:
            suffix = f" (+{len(key) - 1} folder)" if len(key) > 1 else ""
            tree.set(row, "local", label + suffix)
            if row == self._focused_selected_row(tree) and preferred:
                self.selected_folder = preferred

    @staticmethod
    def _cover_worker(jobs, results) -> None:
        while True:
            key = jobs.get()
            if key is None:
                jobs.task_done()
                return
            try:
                if isinstance(key, PreviewRequest):
                    results.put(load_preview(key))
                    continue
                found = find_local_cover(key)
                label = folder_display_name(key)
                preferred = next((folder for folder in key if Path(folder).name == label), None)
                image = render_local_thumbnail(found[1]) if found else None
                results.put((key, image, label, preferred))
            except Exception:
                results.put((key, None, "", None))
            finally:
                jobs.task_done()

    def _poll_covers(self) -> None:
        if self._cover_closed:
            return
        if getattr(self.owner, "local_delete_busy", False):
            self.after(150, self._poll_covers)
            return
        try:
            while True:
                result = self._cover_results.get_nowait()
                if isinstance(result, PreviewResult):
                    self.cover_hover.deliver(result)
                    continue
                key, image, label, preferred = result
                photo = ImageTk.PhotoImage(image, master=self) if image is not None else None
                self._cover_cache[key] = (photo, label, preferred, time.monotonic())
                self._cover_pending.discard(key)
        except queue.Empty:
            pass
        # Only request images for visible rows. Library folders on a network
        # share are read by the worker, never in a Tk callback.
        for tree, records in self._cover_rows.items():
            if not tree.winfo_viewable():
                continue
            visible = {tree.identify_row(y) for y in range(28, tree.winfo_height(), 32)}
            for row in visible:
                if not row or row not in records:
                    continue
                key = records[row]
                self._apply_cover(tree, row, key)
                cached = self._cover_cache.get(key)
                lifetime = 120 if cached and cached[0] is not None else 15
                if key and key not in self._cover_pending and (cached is None or time.monotonic() - cached[3] > lifetime):
                    self._cover_pending.add(key)
                    self._cover_jobs.put(key)
        self.after(150, self._poll_covers)

    def _cover_destroyed(self, event) -> None:
        if event.widget == self:
            self._cover_closed = True
            self.cover_hover.close()
            self._cover_cache.clear()
            self._cover_jobs.put(None)

    def select_update(self, _event=None) -> None:
        selected = self._focused_selected_row(self.updates)
        if selected not in self.update_records:
            self._clear_selected()
            return
        record = self.update_records[selected]
        self.selected_movie = record
        folders = record.get("local_folders", [])
        cached = self._cover_cache.get(tuple(dict.fromkeys(str(folder) for folder in folders if folder)))
        self.selected_folder = cached[2] if cached and cached[2] else (folders[-1] if folders else None)
        evidence = record.get("evidence", "")
        self.detail_var.set(f"{record['title']}\n{evidence}\nPhát hiện lúc {display_time(record.get('first_seen'))}. Kiểm tra link nguồn trước khi tải phần mới.")

    def select_local(self, _event=None) -> None:
        selected = self._focused_selected_row(self.library)
        if selected not in self.library_records:
            self._clear_selected()
            return
        row = self.library_records[selected]
        self.selected_folder = selected
        self.selected_movie = row["sources"][0] if row["sources"] else None
        entry = row["entry"]
        explanation = "Khớp mã phim hoặc tên đã chuẩn hóa; mùa được đọc từ tên, số tập lấy từ thông tin đã lưu."
        if not row["sources"]:
            explanation = "Chưa ghép được không có nghĩa là chưa có phần mới. Chọn Ghép đúng phim để chỉ định bản trên nguồn nếu tìm thấy."
        self.detail_var.set(f"{entry.get('folder_name', entry.get('title', ''))}\n{row['status']}. {explanation}\n{selected}")

    def mark_seen(self) -> None:
        self.store.mark_all_updates_seen()
        self.refresh()

    def rescan_all_names(self) -> None:
        if messagebox.askyesno(
                "Tra lại toàn bộ tên",
                "Bỏ qua kết quả tra tên đã lưu và tra lại mọi bộ trên máy từ đầu? "
                "Với thư viện lớn việc này có thể mất hơn một giờ.",
                parent=self.winfo_toplevel()):
            self.owner.scan_now(force_search=True)

    def copy_titles(self, event=None) -> str:
        trees = (self.updates, self.library, self.reviews)
        tree = trees[self.tabs.index(self.tabs.select())]
        if event is not None and event.widget is not tree:
            return "break"
        return self._copy_title_values([self._row_title(tree, key) for key in tree.selection()])

    def _row_title(self, tree, key):
        if tree is self.updates:
            return self.update_records.get(key, {}).get("title", "")
        if tree is self.library:
            entry = self.library_records.get(key, {}).get("entry", {})
            return entry.get("title") or entry.get("folder_name", "")
        return self.review_records.get(key, {}).get("title", "")

    @staticmethod
    def _copy_icon_row(event):
        tree = event.widget
        if tree.identify_region(event.x, event.y) != "cell":
            return None
        column = tree.identify_column(event.x)
        if not column or tree.column(column, "id") != "copy":
            return None
        return tree.identify_row(event.y) or None

    def _copy_icon_click(self, event):
        self.cover_hover.hide()
        row = self._copy_icon_row(event)
        if row is None:
            return None
        tree = event.widget
        if row not in tree.selection():
            tree.selection_set(row)
        tree.focus(row)
        tree.focus_set()
        return self._copy_title_values([self._row_title(tree, row)])

    def _open_update_click(self, event):
        if self._copy_icon_row(event) is not None:
            return "break"
        self.open_movie()

    def _copy_title_values(self, titles) -> str:
        titles = [title.strip() for title in titles if isinstance(title, str) and title.strip()]
        titles = list(dict.fromkeys(titles))
        if not titles:
            self.owner.status_var.set("Chọn dòng phim muốn copy tên.")
            return "break"
        try:
            self.clipboard_clear()
            self.clipboard_append("\n".join(titles))
        except tk.TclError:
            self.owner.status_var.set("Chưa copy được tên phim; thử lại Ctrl+C.")
            return "break"
        self.owner.status_var.set("Đã copy tên phim: " + titles[0] if len(titles) == 1
                                  else f"Đã copy {len(titles)} tên phim, mỗi tên một dòng.")
        return "break"

    def select_review(self, _event=None) -> None:
        selected = self.reviews.selection()
        if not selected or selected[0] not in self.review_records:
            self._clear_selected()
            return
        review = self.review_records[selected[0]]
        self.selected_movie = review
        self.selected_folder = (review.get("local_folders") or [None])[0]
        self.detail_var.set(f"Agent đề xuất: {review.get('title', '')}\n{review.get('reason', '')}\n{review.get('evidence', '')}")

    def approve_review(self) -> None:
        selected = self.reviews.selection()
        if not selected or selected[0] not in self.review_records:
            return
        review_id = selected[0]
        content_type = {"Hoạt hình": "comic-drama", "Phim AI": "ai-drama", "Người đóng": "real-drama"}[self.review_type.get()]
        self.owner.status_var.set("Đang kiểm tra lại nguồn và lưu ghép phim…")
        def work():
            self.store.approve_agent_review(review_id, content_type)
            return "Đã xác nhận ghép từ đề xuất của agent."
        self.owner._start_job(work)

    def _clear_selected(self) -> None:
        self.selected_movie = None
        self.selected_folder = None
        self.detail_var.set("Chọn một cập nhật hoặc một bộ trên máy để xem bằng chứng đối chiếu.")

    def _select_active(self, _event=None) -> None:
        (self.select_update, self.select_local, self.select_review)[self.tabs.index(self.tabs.select())]()

    def open_movie(self) -> None:
        self._select_active()
        if self.selected_movie and self.selected_movie.get("url"):
            webbrowser.open(self.selected_movie["url"])

    def open_folder(self) -> None:
        self._select_active()
        if self.selected_folder:
            subprocess.Popen(["explorer", self.selected_folder])

    def unlink_movie(self) -> None:
        selected = self.library.selection()
        if not selected:
            messagebox.showinfo("Ghép phim", "Chọn một bộ trong mục Các bộ đã đối chiếu.", parent=self.winfo_toplevel())
            return
        self.store.link_local(selected[0], None)
        self.refresh()

    def link_movie(self) -> None:
        selected = self.library.selection()
        if not selected or selected[0] not in self.library_records:
            self.tabs.select(1)
            messagebox.showinfo("Ghép phim", "Chọn một bộ trong mục Các bộ đã đối chiếu rồi bấm Ghép đúng phim.", parent=self.winfo_toplevel())
            return
        folder_path = selected[0]
        entry = self.library_records[folder_path]["entry"]
        popup = tk.Toplevel(self)
        popup.title("Ghép đúng phim Hongguo")
        popup.geometry("850x520")
        popup.transient(self.winfo_toplevel())
        ttk.Label(popup, text="Bộ trên máy: " + entry.get("title", entry.get("folder_name", "")), wraplength=800).pack(anchor="w", padx=14, pady=12)
        query = tk.StringVar(value=entry.get("title", ""))
        search = ttk.Entry(popup, textvariable=query)
        search.pack(fill="x", padx=14)
        tree = self._tree(popup, (("title", "Tên phim trên nguồn", 560), ("count", "Tập", 60), ("type", "Loại", 120)))
        records = {}
        def fill(_event=None):
            records.clear()
            tree.delete(*tree.get_children())
            for movie in self.store.list_movies(query=query.get())[:250]:
                records[movie["series_id"]] = movie
                tree.insert("", "end", iid=movie["series_id"], values=(movie["title"], movie["episode_count"], movie.get("content_type", "")))
        def accept():
            chosen = tree.selection()
            if not chosen:
                return
            self.store.link_local(folder_path, chosen[0])
            popup.destroy()
            self.refresh()
            self.owner.status_var.set("Đã lưu ghép phim. Bấm Quét tất cả để đối chiếu lại.")
        search.bind("<KeyRelease>", fill)
        ttk.Button(popup, text="Ghép bộ đã chọn", command=accept).pack(pady=12)
        fill()
        search.focus_set()

    def _periodic(self) -> None:
        # Search checkpoints are committed while a long scan is still running.
        # Show those saved alerts without waiting for every family to finish.
        if not getattr(self.owner, "local_delete_busy", False):
            self.refresh()
        self.after(4000, self._periodic)
