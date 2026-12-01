"""Permanent deletion of explicitly selected, direct child movie folders."""
from __future__ import annotations

from dataclasses import dataclass, field
import logging
import os
from pathlib import Path
import shutil
import stat
from typing import Callable, Iterable


_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_READONLY = getattr(stat, "FILE_ATTRIBUTE_READONLY", 0x1)


def _identity(info: os.stat_result) -> tuple[int, int, int | None]:
    return info.st_dev, info.st_ino, getattr(info, "st_birthtime_ns", None)


def _is_link(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & _REPARSE_POINT)


class ValidatedTargets(list[Path]):
    """A list retaining the file identities reviewed in the confirmation dialog."""

    def __init__(self, root: Path, paths: list[Path]) -> None:
        super().__init__(paths)
        self.root = root
        self.root_identity = _identity(root.stat())
        self.identities = {path: _identity(path.lstat()) for path in paths}


@dataclass
class DeleteResult:
    deleted: list[Path] = field(default_factory=list)
    errors: list[tuple[Path, str]] = field(default_factory=list)


def _checked_target(root: Path, path: str | Path) -> Path:
    candidate = Path(os.path.abspath(os.fspath(path)))
    try:
        if candidate.parent.resolve(strict=True) != root:
            raise ValueError(f"Chỉ được xóa folder nằm trực tiếp trong thư viện: {candidate}")
        info = candidate.lstat()
        if _is_link(info):
            raise ValueError(f"Không xóa folder liên kết/junction: {candidate}")
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"Mục đã chọn không phải folder: {candidate}")
        resolved = candidate.resolve(strict=True)
        if resolved == root or resolved.parent != root or resolved == Path(resolved.anchor):
            raise ValueError(f"Đường dẫn xóa không hợp lệ: {candidate}")
        # Never remove the running application or a directory containing it.
        module = Path(__file__).resolve()
        if resolved == module or resolved in module.parents:
            raise ValueError(f"Không được xóa folder chứa ứng dụng: {candidate}")
        return resolved
    except OSError as exc:
        raise ValueError(f"Không kiểm tra được folder {candidate}: {exc}") from exc


def validate_delete_targets(root: str | Path, paths: Iterable[str | Path]) -> ValidatedTargets:
    """Validate the whole batch before any deletion, deduplicating its paths.

    Pass the returned list unchanged to ``delete_folders`` after confirmation
    so replacing a folder while the dialog is open cannot select new data.
    """
    try:
        resolved_root = Path(root).resolve(strict=True)
        if not resolved_root.is_dir():
            raise ValueError(f"Thư viện không phải folder: {root}")
    except OSError as exc:
        raise ValueError(f"Không mở được thư viện {root}: {exc}") from exc
    selected = []
    seen = set()
    for path in paths:
        target = _checked_target(resolved_root, path)
        key = os.path.normcase(str(target))
        if key not in seen:
            seen.add(key)
            selected.append(target)
    return ValidatedTargets(resolved_root, selected)


def _verify_root(plan: ValidatedTargets) -> None:
    try:
        if plan.root.resolve(strict=True) != plan.root or _identity(plan.root.stat()) != plan.root_identity:
            raise ValueError("Folder thư viện đã thay đổi sau khi chọn; hãy quét lại và chọn lại.")
    except OSError as exc:
        raise ValueError("Không còn truy cập được thư viện; chưa xóa thêm folder.") from exc


def _retry_readonly(selected: Path, function, name: str, exc: BaseException) -> None:
    """Clear DOS read-only only on an ordinary item in the selected tree.

    A junction/symlink (including a parent) must never lead chmod outside the
    selected tree. Hard-linked files also keep their shared attributes intact.
    """
    if not isinstance(exc, PermissionError) or function not in (os.unlink, os.remove, os.rmdir):
        raise exc
    item = Path(os.path.abspath(name))
    try:
        item.relative_to(selected)
        current = item
        while True:
            info = current.lstat()
            if _is_link(info):
                raise exc
            if current == selected:
                break
            current = current.parent
        info = item.lstat()
        readonly = bool(getattr(info, "st_file_attributes", 0) & _READONLY)
        if not readonly or (not stat.S_ISDIR(info.st_mode) and info.st_nlink > 1):
            raise exc
    except (OSError, ValueError):
        raise exc
    os.chmod(item, info.st_mode | stat.S_IWRITE)
    function(name)


def delete_folders(
    root: str | Path,
    paths: Iterable[str | Path],
    *,
    on_deleted: Callable[[Path], None] | None = None,
) -> DeleteResult:
    """Permanently delete the confirmed folders and report partial failures.

    Invalid batches raise ValueError before deletion. Later filesystem errors
    are recorded per folder; successful deletions remain in ``deleted``.
    Python 3.12's Windows rmtree treats nested junctions/symlinks as links and
    removes the link itself without descending into its destination.
    """
    if isinstance(paths, ValidatedTargets):
        plan = paths
        try:
            if Path(root).resolve(strict=True) != plan.root:
                raise ValueError("Thư viện đã thay đổi sau khi chọn folder.")
        except OSError as exc:
            raise ValueError("Không còn truy cập được thư viện; chưa xóa folder.") from exc
        if len(plan) != len(plan.identities) or set(plan) != set(plan.identities):
            raise ValueError("Danh sách folder đã thay đổi sau khi xác nhận.")
        _verify_root(plan)
        # Check all identities before the first mutation as well as immediately
        # before each deletion, which catches changes while deleting earlier rows.
        for target in plan:
            checked = _checked_target(plan.root, target)
            if checked != target or _identity(target.lstat()) != plan.identities[target]:
                raise ValueError(f"Folder đã bị thay thế sau khi chọn: {target}")
    else:
        plan = validate_delete_targets(root, paths)
    result = DeleteResult()
    for target in plan:
        try:
            _verify_root(plan)
            checked = _checked_target(plan.root, target)
            if checked != target or _identity(target.lstat()) != plan.identities[target]:
                raise ValueError("Folder đã bị thay thế sau khi chọn; không xóa folder mới.")
            shutil.rmtree(target, onexc=lambda function, name, exc: _retry_readonly(target, function, name, exc))
            result.deleted.append(target)
        except (OSError, ValueError) as exc:
            result.errors.append((target, str(exc)))
            continue
        if on_deleted is not None:
            try:
                on_deleted(target)
            except Exception:
                logging.exception("Không cập nhật được tiến độ xóa folder: %s", target)
    return result
