"""Prepare Chinese-named drama folders with source cover and synopsis.

Existing files are never replaced. The identity manifest only owns assets this
module created; it never adopts pre-existing video files.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import re
import threading
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
import uuid

from PIL import Image, ImageOps, UnidentifiedImageError

from hongguo_download_transfer import DownloadError, _cancelled, _file_lock, safe_filename
from hongguo_download_state import series_manifest_path
from hongguo_download_pending import PENDING_NAME, owned_pending


MAX_COVER_BYTES = 10 * 1024 * 1024
MAX_COVER_PIXELS = 25_000_000
COVER_HOSTS = ("byteimg.com",)


def _text(value) -> str:
    if not isinstance(value, str):
        return ""
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", value).strip()


def _single_line(value) -> str:
    return " ".join(_text(value).split())


def _names(value) -> str:
    if isinstance(value, str):
        return _single_line(value)
    if isinstance(value, (list, tuple)):
        names = [_single_line(item) for item in value if isinstance(item, str)]
        return " / ".join(dict.fromkeys(name for name in names if name))
    return ""


def format_description(series) -> str:
    """The user's 简介.txt layout; unknown metadata is omitted, never guessed."""
    title = _single_line(getattr(series, "title", ""))
    description = _text(getattr(series, "description", ""))
    if not title or not description:
        raise DownloadError("Hongguo chưa cung cấp tên hoặc phần giới thiệu phim; chưa tạo 简介.txt. Hãy đọc lại link.")
    metadata = getattr(series, "metadata", {})
    if not isinstance(metadata, dict):
        metadata = {}
    lines = ["剧名：" + title]
    tags = getattr(series, "tags", [])
    if isinstance(tags, (list, tuple)):
        labels = [_single_line(tag) for tag in tags if isinstance(tag, str)]
        labels = list(dict.fromkeys(label for label in labels if label))
        if labels:
            lines.append("类型：" + "/".join(labels))
    author = _names(metadata.get("author"))
    actors = _names(metadata.get("actors"))
    if author:
        lines.append("作者：" + author)
    if actors:
        lines.append("演员：" + actors)
    count = getattr(series, "episode_count", None)
    if isinstance(count, int) and not isinstance(count, bool) and count > 0:
        lines.append(f"总集数：{count}")
    stamp = metadata.get("first_visible_time")
    if isinstance(stamp, (int, float)) and not isinstance(stamp, bool) and stamp > 0:
        try:
            visible = datetime.fromtimestamp(stamp, timezone(timedelta(hours=8)))
            lines.append("上线时间：" + visible.strftime("%Y-%m-%d %H:%M") + "（北京时间）")
        except (ValueError, OverflowError, OSError):
            pass
    record = _single_line(metadata.get("record_number"))
    if record:
        lines.append("备案号：" + record)
    lines.extend(["简介：", description])
    return "\n".join(lines) + "\n"


def _cover_url(url: str) -> str:
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except (TypeError, ValueError):
        raise DownloadError("Địa chỉ ảnh bìa Hongguo không hợp lệ.") from None
    if (parsed.scheme != "https" or parsed.username or parsed.password or port not in (None, 443)
            or not any(parsed.hostname == host or (parsed.hostname or "").endswith("." + host)
                       for host in COVER_HOSTS)):
        raise DownloadError("Ảnh bìa chưa có địa chỉ HTTPS từ nguồn ảnh Hongguo được hỗ trợ.")
    return url


class _CoverRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return super().redirect_request(req, fp, code, msg, headers, _cover_url(newurl))


def fetch_cover_jpeg(url: str, *, cancel: threading.Event | None = None) -> bytes:
    _cancelled(cancel)
    request = Request(_cover_url(url), headers={"User-Agent": "Mozilla/5.0", "Accept": "image/*"})
    try:
        with build_opener(_CoverRedirect()).open(request, timeout=30) as response:
            _cover_url(response.geturl())
            declared = response.headers.get("Content-Length")
            if declared is not None and (not declared.isdecimal() or int(declared) > MAX_COVER_BYTES):
                raise DownloadError("Ảnh bìa vượt giới hạn 10 MB hoặc máy chủ trả kích thước không hợp lệ.")
            data = bytearray()
            while True:
                _cancelled(cancel)
                block = response.read(min(65536, MAX_COVER_BYTES + 1 - len(data)))
                if not block:
                    break
                data.extend(block)
                if len(data) > MAX_COVER_BYTES:
                    raise DownloadError("Ảnh bìa vượt giới hạn 10 MB.")
            if declared is not None and len(data) != int(declared):
                raise DownloadError("Ảnh bìa tải chưa đủ dữ liệu; hãy thử lại.")
    except DownloadError:
        raise
    except (HTTPError, URLError, TimeoutError, OSError) as exc:
        raise DownloadError("Không tải được ảnh bìa Hongguo; kiểm tra mạng và thử lại.") from exc
    _cancelled(cancel)
    try:
        with Image.open(io.BytesIO(data)) as image:
            if image.width < 1 or image.height < 1 or image.width * image.height > MAX_COVER_PIXELS:
                raise DownloadError("Kích thước ảnh bìa không hợp lệ hoặc quá lớn.")
            image.verify()
        with Image.open(io.BytesIO(data)) as image:
            image = ImageOps.exif_transpose(image).convert("RGB")
            output = io.BytesIO()
            image.save(output, format="JPEG", quality=92, optimize=True)
            result = output.getvalue()
    except DownloadError:
        raise
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError) as exc:
        raise DownloadError("Nguồn ảnh bìa không phải hình ảnh đọc được; chưa tạo cover.jpg.") from exc
    _cancelled(cancel)
    return result


def _hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _new_asset(path: Path, data: bytes) -> bool:
    """Publish without replacing a file that another program just created."""
    stage = path.with_name("." + path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with stage.open("xb") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        try:
            if os.name == "nt":
                os.rename(stage, path)
            else:
                os.link(stage, path)
                stage.unlink()
        except FileExistsError:
            return False
        return True
    finally:
        stage.unlink(missing_ok=True)


def _save_manifest(path: Path, value: dict) -> None:
    stage = path.with_name(path.name + ".tmp")
    stage.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(stage, path)


def prepare_series_folder(series, base: Path | str,
                          cancel: threading.Event | None = None, *,
                          target_folder: Path | str | None = None,
                          allocated_folder: Path | str | None = None) -> Path:
    """Create ``base/<Chinese title>`` with cover.jpg and 简介.txt.

    Raises DownloadError on source/assets errors so downloads do not silently
    produce folders lacking the requested assets. Existing assets are retained;
    videos are never read, replaced, renamed, or adopted by this function.
    """
    _cancelled(cancel)
    identifier = str(getattr(series, "series_id", ""))
    title = _text(getattr(series, "title", ""))
    if not re.fullmatch(r"[0-9]{8,24}", identifier) or not title:
        raise DownloadError("Thiếu mã hoặc tên bộ phim; hãy đọc lại link trước khi tải.")
    base = Path(base).expanduser().resolve()
    folder = base / safe_filename(title)
    if target_folder is not None and allocated_folder is not None:
        raise DownloadError("Thư mục tải có hai đích khác nhau; hãy thêm lại phim.")
    if target_folder is not None:
        requested = Path(target_folder).expanduser()
        if (not requested.is_absolute() or not requested.is_dir() or requested.is_symlink()
                or requested.is_junction() or requested.resolve().parent != base):
            raise DownloadError("Thư mục tải bù không còn hợp lệ; hãy quét lại thư mục phim.")
        folder = requested.resolve()
    if allocated_folder is not None:
        requested = Path(allocated_folder).expanduser()
        if (not requested.is_absolute() or requested.is_symlink() or requested.is_junction()
                or requested.resolve().parent != base or (requested.exists() and not requested.is_dir())):
            raise DownloadError("Thư mục được đánh số không còn hợp lệ; hãy kiểm tra thư mục tải.")
        folder = requested.resolve()
    if folder.exists() and (not folder.is_dir() or folder.resolve().parent != base):
        raise DownloadError("Đường dẫn thư mục phim không hợp lệ; hãy chọn thư mục lưu khác.")
    try:
        if (allocated_folder is not None and folder.exists() and not series_manifest_path(folder).exists()
                and any(child.name != PENDING_NAME or not owned_pending(child) for child in folder.iterdir())):
            raise DownloadError("Thư mục được đánh số đã có dữ liệu chưa rõ nguồn; app giữ nguyên, không ghép phim.")
        folder.mkdir(parents=True, exist_ok=True)
        with _file_lock(folder / ".hongguo-series.lock"):
            manifest_path = series_manifest_path(folder)
            if manifest_path.is_symlink():
                raise DownloadError("Thông tin bộ phim là liên kết; hãy chọn thư mục khác.")
            if manifest_path.exists():
                try:
                    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                    if not isinstance(manifest, dict) or manifest.get("version") != 1:
                        raise ValueError()
                except (ValueError, OSError):
                    raise DownloadError("Không đọc được thông tin bộ phim trong thư mục này; hãy chọn thư mục khác.") from None
                if manifest.get("series_id") != identifier:
                    raise DownloadError("Thư mục cùng tên đang thuộc bộ phim có mã khác; hãy chọn thư mục lưu gốc khác.")
            else:
                if allocated_folder is not None and any(
                        child.name != ".hongguo-series.lock" and
                        (child.name != PENDING_NAME or not owned_pending(child)) for child in folder.iterdir()):
                    raise DownloadError("Thư mục được đánh số đã có dữ liệu chưa rõ nguồn; app giữ nguyên, không ghép phim.")
                manifest = {"version": 1, "series_id": identifier, "title": title,
                            "managed_assets": {}, "preserved_assets": [], "video_files_adopted": False}
                if allocated_folder is not None:
                    # This reserved, empty folder is ours even if the cover
                    # service fails. Persist identity before that request so a
                    # retry does not mistake our surviving lock for user data.
                    _save_manifest(manifest_path, manifest)
            managed = manifest.get("managed_assets", {})
            preserved = manifest.get("preserved_assets", [])
            if not isinstance(managed, dict) or not isinstance(preserved, list):
                raise DownloadError("Thông tin ảnh/giới thiệu trong thư mục bị lỗi; hãy chọn thư mục khác.")
            cover, description = folder / "cover.jpg", folder / "简介.txt"
            for target in (cover, description):
                if target.exists() and not target.is_file():
                    raise DownloadError(f"{target.name} hiện là thư mục; hãy chọn thư mục lưu khác.")
                if target.is_symlink():
                    raise DownloadError(f"{target.name} là liên kết tới file ngoài; hãy chọn thư mục lưu khác.")
            # Validate description before the network request or any asset write.
            description_data = None if description.exists() else format_description(series).encode("utf-8")
            cover_data = None if cover.exists() else fetch_cover_jpeg(getattr(series, "cover_url", ""), cancel=cancel)
            _cancelled(cancel)
            _save_manifest(manifest_path, manifest)
            for target, content in ((cover, cover_data), (description, description_data)):
                _cancelled(cancel)
                if content is not None and _new_asset(target, content):
                    managed[target.name] = hashlib.sha256(content).hexdigest()
                elif target.name not in managed or _hash(target) != managed[target.name]:
                    if target.name not in preserved:
                        preserved.append(target.name)
                manifest["managed_assets"], manifest["preserved_assets"] = managed, preserved
                _save_manifest(manifest_path, manifest)
            return folder
    except DownloadError:
        raise
    except OSError as exc:
        raise DownloadError("Không tạo được thư mục, ảnh bìa hoặc file giới thiệu; kiểm tra quyền ghi và dung lượng ổ đĩa.") from exc
