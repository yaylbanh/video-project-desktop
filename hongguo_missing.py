"""Plan additions to a matched local movie without adopting or replacing videos."""
from __future__ import annotations

import json
import os
import stat
from pathlib import Path

from hongguo_daily import _EPISODE_NAME, _VIDEO_EXTENSIONS
from hongguo_download_transfer import DownloadError
from hongguo_watch import _metadata, parse_title
from hongguo_download_state import series_manifest_path


def _directory_entries(folder: Path) -> list:
    # DirEntry caches the size/type returned by the Windows directory listing;
    # Path.is_file() plus Path.stat() would make extra SMB requests per episode.
    try:
        with os.scandir(folder) as entries:
            return list(entries)
    except OSError:
        raise DownloadError("Chưa đọc đủ danh sách file trên máy; chưa tự chọn các tập cần tải.") from None


def _folder_identity(folder: Path, series_id: str) -> tuple[str | None, bool]:
    manifest_path = series_manifest_path(folder)
    if not manifest_path.exists() and not manifest_path.is_symlink():
        return None, False
    if manifest_path.is_symlink():
        raise DownloadError("Thông tin folder là liên kết ngoài; chưa tải thêm vào đây.")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict) or manifest.get("version") != 1:
            raise ValueError()
        known_id = str(manifest["series_id"])
        preserved = manifest.get("preserved_assets")
    except (OSError, ValueError, KeyError, TypeError):
        raise DownloadError("Không đọc được mã phim trong folder; hãy kiểm tra lại thư mục.") from None
    if known_id != str(series_id):
        raise DownloadError("Folder đang thuộc bộ phim có mã khác; chưa tải thêm vào đây.")
    return known_id, isinstance(preserved, list) and "简介.txt" in preserved


def plan_missing_episodes(series, folder: Path, *, library_root: Path | None = None) -> dict:
    folder = Path(folder).expanduser()
    if (not folder.is_absolute() or not folder.is_dir() or folder.is_symlink()
            or folder.is_junction()):
        raise DownloadError("Không tìm thấy thư mục phim hợp lệ; hãy quét lại folder trên máy.")
    folder = folder.resolve()
    if library_root is not None and folder.parent != Path(library_root).expanduser().resolve():
        raise DownloadError("Thư mục phim đã đổi; hãy quét lại thư viện trước khi tải bù.")
    expected = parse_title(series.title)["normalized_title"]
    known_id, preserved_intro = _folder_identity(folder, series.series_id)
    metadata = {}
    entries = _directory_entries(folder)
    inventories = [entries]
    target_folder = folder
    intro = folder / "简介.txt"
    if intro.is_file() and not intro.is_symlink():
        metadata = _metadata(intro)
    # HG sometimes puts the source episodes in one immediate 'su ...' folder.
    nested = []
    for entry in entries:
        if entry.name.startswith(".") or not entry.is_dir(follow_symlinks=False) or entry.is_symlink():
            continue
        child = folder / entry.name
        if child.is_junction():
            continue
        text_path = child / "简介.txt"
        if text_path.is_file() and not text_path.is_symlink():
            child_meta = _metadata(text_path)
            if child_meta.get("title") and parse_title(child_meta["title"])["normalized_title"] == expected:
                if child_meta.get("series_id") and str(child_meta["series_id"]) != str(series.series_id):
                    raise DownloadError("Thư mục con cùng tên đang thuộc mã phim khác; chưa tự chọn tập để tải bù.")
                _folder_identity(child, series.series_id)
                nested.append((child, child_meta))
    if len(nested) > 1:
        raise DownloadError("Có nhiều thư mục tập phim bên trong; hãy chọn/kiểm tra lại bản cần tải bù.")
    if nested:
        inventories.append(_directory_entries(nested[0][0]))
        if not metadata:
            metadata = nested[0][1]
            target_folder = nested[0][0]
            known_id, preserved_intro = _folder_identity(target_folder, series.series_id)
    if metadata.get("series_id") and str(metadata["series_id"]) != str(series.series_id):
        raise DownloadError("Mã phim trong file giới thiệu khác nguồn đã chọn; chưa tải bù.")
    local_title = metadata.get("title") or parse_title(folder.name, folder=True)["title"]
    if not known_id and parse_title(local_title)["normalized_title"] != expected:
        raise DownloadError("Tên hoặc mùa phim trong folder không khớp nguồn; hãy chọn đúng bộ trước khi tải bù.")
    present = set()
    try:
        for inventory in inventories:
            for entry in inventory:
                name = Path(entry.name)
                if name.suffix.lower() not in _VIDEO_EXTENSIONS or entry.is_symlink():
                    continue
                match = _EPISODE_NAME.fullmatch(name.stem)
                if not match:
                    continue
                number = int(next(value for value in match.groups() if value is not None))
                if not 1 <= number <= series.episode_count:
                    continue
                info = entry.stat(follow_symlinks=False)
                if (stat.S_ISREG(info.st_mode) and info.st_size > 0
                        and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                    present.add(number)
    except OSError:
        raise DownloadError("Chưa đọc đủ danh sách file trên máy; chưa tự chọn các tập cần tải.") from None
    recorded = metadata.get("episode_count")
    legacy_baseline = (isinstance(recorded, int) and not isinstance(recorded, bool) and recorded > 0
                       and (not known_id or preserved_intro) and (not present or min(present) > recorded))
    strategy = "missing"
    if legacy_baseline:
        numbers = [n for n in range(recorded + 1, series.episode_count + 1) if n not in present]
        strategy = "new_after_metadata"
        note = (f"Tải tập mới sau tập {recorded} theo file giới thiệu; bỏ qua {len(present)} tập mới đã có file. "
                "Chưa kiểm tra được các tập cũ riêng lẻ.")
    elif present:
        numbers = [n for n in range(1, series.episode_count + 1) if n not in present]
        note = (f"Đối chiếu tên file: bỏ qua {len(present)} tập đã có; chỉ tải {len(numbers)} tập chưa có file. "
                "Giữ nguyên file cũ; chưa kiểm tra lại nội dung video.")
    else:
        numbers = list(range(1, series.episode_count + 1))
        note = "Chưa có file tập nhận diện được; tải các tập trong bộ phim."
    return {"numbers": numbers, "target_folder": str(target_folder), "present_count": len(present),
            "strategy": strategy, "note": note}
