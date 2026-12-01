"""Lazy local cover tooltips; workers exchange only plain data and PIL images."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import time
import tkinter as tk
from typing import Callable

from PIL import Image, ImageTk

from local_covers import find_local_cover, render_local_thumbnail


@dataclass(frozen=True, slots=True)
class PreviewRequest:
    folders: tuple[str, ...]


@dataclass(slots=True)
class PreviewResult:
    folders: tuple[str, ...]
    image: Image.Image | None


def load_preview(request: PreviewRequest) -> PreviewResult:
    """Run in the existing file-reading worker, never on a Tk callback."""
    try:
        found = find_local_cover(request.folders)
        image = render_local_thumbnail(found[1], (280, 380)) if found else None
    except Exception:
        image = None
    return PreviewResult(request.folders, image)


class CoverHover:
    def __init__(self, parent, jobs, can_load: Callable[[], bool]) -> None:
        self.parent = parent
        self.jobs = jobs
        self.can_load = can_load
        self._resolvers = {}
        self._bindings = []
        self._notebooks = set()
        self._cache = OrderedDict()
        self._pending = set()
        self._target = None
        self._timer = None
        self._popup = None
        self._label = None
        self._photo = None
        self._closed = False
        self._bind(parent, "<Destroy>", self._destroyed)

    def _bind(self, widget, sequence, callback) -> None:
        binding = widget.bind(sequence, callback, add="+")
        self._bindings.append((widget, sequence, binding))

    def attach(self, tree, resolve_folders: Callable[[str], tuple[str, ...]]) -> None:
        self._resolvers[tree] = resolve_folders
        self._bind(tree, "<Motion>", self._motion)
        for sequence in ("<Leave>", "<ButtonPress>", "<MouseWheel>", "<KeyPress>", "<Unmap>", "<Configure>"):
            self._bind(tree, sequence, self._dismiss)
        ancestor = tree.master
        while ancestor is not None:
            if ancestor.winfo_class() == "TNotebook" and ancestor not in self._notebooks:
                self._notebooks.add(ancestor)
                self._bind(ancestor, "<<NotebookTabChanged>>", self._dismiss)
            ancestor = getattr(ancestor, "master", None)

    def _motion(self, event) -> None:
        if self._closed:
            return
        tree = event.widget
        row = tree.identify_row(event.y)
        if (not self.can_load() or tree.identify_region(event.x, event.y) != "tree"
                or tree.identify_column(event.x) != "#0" or not row):
            self._dismiss()
            return
        folders = tuple(self._resolvers[tree](row) or ())
        if not folders:
            self._dismiss()
            return
        target = (tree, row, folders)
        if target == self._target:
            return
        self._dismiss()
        self._target = target
        self._timer = self.parent.after(300, self._show_target)

    def _valid_target(self) -> bool:
        if self._closed or self._target is None or not self.can_load():
            return False
        tree, row, folders = self._target
        try:
            if (not tree.winfo_exists() or not tree.winfo_viewable() or not tree.exists(row)
                    or tuple(self._resolvers[tree](row) or ()) != folders):
                return False
            pointer_x, pointer_y = tree.winfo_pointerxy()
            x, y = pointer_x - tree.winfo_rootx(), pointer_y - tree.winfo_rooty()
            return (tree.identify_row(y) == row and tree.identify_column(x) == "#0"
                    and tree.identify_region(x, y) == "tree")
        except (tk.TclError, KeyError):
            return False

    def _show_target(self) -> None:
        self._timer = None
        if not self._valid_target():
            self._dismiss()
            return
        folders = self._target[2]
        cached = self._cache.get(folders)
        if cached is not None:
            image, loaded_at = cached
            lifetime = 120 if image is not None else 15
            if time.monotonic() - loaded_at < lifetime:
                self._cache.move_to_end(folders)
                self._display(image)
                return
        self._display(None, loading=True)
        if folders not in self._pending:
            self._pending.add(folders)
            self.jobs.put(PreviewRequest(folders))

    def _display(self, image, *, loading=False) -> None:
        if not self._valid_target():
            self._dismiss()
            return
        if self._popup is None:
            self._popup = tk.Toplevel(self.parent, takefocus=False)
            self._popup.withdraw()
            self._popup.overrideredirect(True)
            self._popup.attributes("-topmost", True)
            self._popup.configure(background="#9a3412")
            self._label = tk.Label(self._popup, background="#fff7ed", foreground="#9a3412",
                                   borderwidth=0, padx=7, pady=7, takefocus=False)
            self._label.pack(padx=1, pady=1)
        self._photo = ImageTk.PhotoImage(image, master=self.parent) if image is not None else None
        self._label.configure(image=self._photo or "", text="" if self._photo else
                              ("Đang tải ảnh…" if loading else "Chưa có ảnh cover"))
        self._popup.update_idletasks()
        tree, row, _folders = self._target
        box = tree.bbox(row, "#0")
        if not box:
            self._dismiss()
            return
        width, height = self._popup.winfo_reqwidth(), self._popup.winfo_reqheight()
        x = tree.winfo_rootx() + box[0] + box[2] + 12
        y = tree.winfo_rooty() + box[1]
        left, top = tree.winfo_vrootx(), tree.winfo_vrooty()
        right = left + tree.winfo_vrootwidth()
        bottom = top + tree.winfo_vrootheight()
        if x + width > right:
            x = tree.winfo_rootx() + box[0] - width - 12
        x = max(left, min(x, right - width))
        y = max(top, min(y, bottom - height))
        self._popup.geometry(f"+{x}+{y}")
        self._popup.deiconify()

    def deliver(self, result: PreviewResult) -> None:
        self._pending.discard(result.folders)
        if self._closed:
            if result.image is not None:
                result.image.close()
            return
        old = self._cache.pop(result.folders, None)
        if old is not None and old[0] is not None:
            old[0].close()
        self._cache[result.folders] = (result.image, time.monotonic())
        while len(self._cache) > 8:
            _key, (image, _loaded_at) = self._cache.popitem(last=False)
            if image is not None:
                image.close()
        if self._target is not None and self._target[2] == result.folders:
            if self._valid_target():
                self._display(result.image)
            else:
                self._dismiss()

    def _dismiss(self, _event=None) -> None:
        if self._timer is not None:
            try:
                self.parent.after_cancel(self._timer)
            except tk.TclError:
                pass
            self._timer = None
        self._target = None
        if self._popup is not None:
            try:
                self._popup.destroy()
            except tk.TclError:
                pass
            self._popup = None
            self._label = None
        self._photo = None

    def _destroyed(self, event) -> None:
        if event.widget is self.parent:
            self.close()

    def hide(self) -> None:
        self._dismiss()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._dismiss()
        for image, _loaded_at in self._cache.values():
            if image is not None:
                image.close()
        self._cache.clear()
        self._pending.clear()
        for widget, sequence, binding in self._bindings:
            try:
                widget.unbind(sequence, binding)
            except tk.TclError:
                pass
        self._bindings.clear()
        self._resolvers.clear()
        self._notebooks.clear()
