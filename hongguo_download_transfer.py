"""Cancellable, resumable HTTP transfer for ordinary (unencrypted) MP4 files.

The caller resolves a fresh public media URL. This module only transfers bytes;
it does not resolve episodes, unlock content, or decrypt media.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import struct
import threading
import unicodedata
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from hongguo_download_state import FileLockBusy, download_file_lock, read_metadata


class DownloadError(RuntimeError):
    """A transfer could not safely produce a complete MP4."""


class DownloadCancelled(DownloadError):
    """The user stopped the transfer; the partial file is retained."""


def safe_filename(value: str, fallback: str = "phim", max_length: int = 120) -> str:
    """Keep Unicode titles while removing Windows path syntax/device names."""
    if max_length < 1:
        raise ValueError("max_length must be positive")
    name = unicodedata.normalize("NFC", str(value))
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "_", name)
    name = name.strip(" .")[:max_length].rstrip(" .")
    if not name:
        name = re.sub(r'[^\w -]', "_", str(fallback)).strip(" .")[:max_length] or "_"
    if re.fullmatch(r"CON|PRN|AUX|NUL|CLOCK\$|COM[1-9¹²³]|LPT[1-9¹²³]", name.split(".", 1)[0], re.I):
        name = ("_" + name)[:max_length]
    return name


def _cancelled(cancel: threading.Event | None) -> None:
    if cancel is not None and cancel.is_set():
        raise DownloadCancelled("Đã dừng tải; phần đã tải được giữ lại để tiếp tục.")


def _digest(path: Path, cancel: threading.Event | None = None) -> str:
    result = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            _cancelled(cancel)
            result.update(block)
    return result.hexdigest()


def _read_metadata(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("version") != 1:
            raise ValueError("invalid metadata")
        return data
    except (OSError, ValueError) as exc:
        raise DownloadError(f"Không đọc được thông tin tải: {path.name}") from exc


def _write_metadata(path: Path, data: dict) -> None:
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, path)


def _read_download_metadata(video: Path) -> dict:
    try:
        return read_metadata(video)
    except (OSError, ValueError) as exc:
        raise DownloadError(f"Không đọc được thông tin tải: {video.name}") from exc


@contextmanager
def _file_lock(path: Path):
    try:
        with download_file_lock(path):
            yield
    except FileLockBusy as exc:
        raise DownloadError("Tập này đang được tải bởi một tác vụ khác.") from exc


def validate_mp4(path: Path) -> None:
    """Reject HTML, missing media/index atoms, and incomplete MP4 boxes.

    This is a container check, not a codec/visual quality check.
    """
    length = path.stat().st_size
    found: set[bytes] = set()
    with path.open("rb") as stream:
        position = 0
        while position < length:
            header = stream.read(8)
            if len(header) != 8:
                raise DownloadError("Video MP4 chưa đầy đủ (thiếu phần đầu khối dữ liệu).")
            box_size, kind = struct.unpack(">I4s", header)
            header_size = 8
            if box_size == 1:
                extended = stream.read(8)
                if len(extended) != 8:
                    raise DownloadError("Video MP4 chưa đầy đủ.")
                box_size = struct.unpack(">Q", extended)[0]
                header_size = 16
            elif box_size == 0:
                box_size = length - position
            if box_size < header_size or position + box_size > length:
                raise DownloadError("Nguồn trả về dữ liệu không phải MP4 hoàn chỉnh.")
            if kind == b"ftyp" and box_size < header_size + 8:
                raise DownloadError("Định dạng MP4 không hợp lệ.")
            if kind != b"mdat" or box_size > header_size:
                found.add(kind)
            position += box_size
            stream.seek(position)
    if not {b"ftyp", b"moov", b"mdat"}.issubset(found):
        raise DownloadError("Nguồn không trả về video MP4 đầy đủ (có thể là trang lỗi hoặc đoạn tải dở).")


def _integer_header(value: str | None, name: str) -> int | None:
    if value is None:
        return None
    if not re.fullmatch(r"\d+", value.strip()):
        raise DownloadError(f"Máy chủ trả về {name} không hợp lệ.")
    return int(value)


def _validator(headers) -> tuple[str, str]:
    etag = headers.get("ETag", "")
    if etag and not etag.startswith("W/"):
        return "etag", etag
    modified = headers.get("Last-Modified", "")
    return ("modified", modified) if modified else ("", "")


def download_mp4(
    url: str,
    destination: Path | str,
    *,
    referer: str = "",
    cancel: threading.Event | None = None,
    progress=None,
    source_id: str | None = None,
    timeout: float = 30,
    retries: int = 2,
) -> Path:
    """Download to ``destination``; never overwrite an unrelated existing file.

    ``progress(downloaded_bytes, total_bytes_or_None)`` runs in the caller's
    thread. A stable ``source_id`` should include episode, quality, and whether
    this is a preview. It lets renewed signed URLs reuse completed downloads.
    Incomplete downloads resume only when HTTP validators establish identity.
    The caller should run this blocking function in its background worker.
    """
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
        raise DownloadError("Link video phải là địa chỉ HTTP hoặc HTTPS hợp lệ.")
    if retries < 0 or timeout <= 0:
        raise ValueError("retries must be nonnegative and timeout positive")
    _cancelled(cancel)
    destination = Path(destination)
    if destination.suffix.lower() != ".mp4":
        raise DownloadError("Tên file tải về phải có đuôi .mp4.")
    destination.parent.mkdir(parents=True, exist_ok=True)
    part = destination.with_name(destination.name + ".part")
    metadata_path = destination.with_name(destination.name + ".download.json")
    lock_path = destination.with_name(destination.name + ".download.lock")
    identity = hashlib.sha256(("id:" + source_id if source_id else "url:" + url).encode()).hexdigest()
    url_identity = hashlib.sha256(url.encode()).hexdigest()
    with _file_lock(lock_path):
        metadata = _read_download_metadata(destination)
        if metadata and metadata.get("source") != identity:
            raise DownloadError(f"Tên file đã thuộc một nguồn khác: {destination.name}. Hãy chọn tên/thư mục khác.")
        if destination.exists():
            if (metadata.get("state") in ("complete", "ready")
                    and metadata.get("size") == destination.stat().st_size
                    and metadata.get("sha256") == _digest(destination, cancel)):
                validate_mp4(destination)
                if progress:
                    progress(destination.stat().st_size, destination.stat().st_size)
                return destination
            raise DownloadError(f"File đã có sẵn; app không ghi đè: {destination.name}.")
        if part.exists() and not metadata:
            raise DownloadError(f"Có file tải dở chưa xác định nguồn: {part.name}. Hãy chọn tên/thư mục khác.")
        if not metadata:
            metadata = {"version": 1, "source": identity, "state": "partial", "url": url_identity}
            _write_metadata(metadata_path, metadata)

        last_error: Exception | None = None
        for attempt in range(retries + 1):
            _cancelled(cancel)
            try:
                _transfer_once(url, part, metadata_path, metadata, referer, cancel, progress, timeout, url_identity)
                validate_mp4(part)
                _cancelled(cancel)
                metadata.update(state="ready", size=part.stat().st_size, sha256=_digest(part, cancel))
                _write_metadata(metadata_path, metadata)
                # Windows rename refuses replacement and also works on exFAT.
                # POSIX rename overwrites, so use a non-replacing hard link there.
                if os.name == "nt":
                    os.rename(part, destination)
                else:
                    os.link(part, destination)
                    part.unlink()
                metadata["state"] = "complete"
                _write_metadata(metadata_path, metadata)
                return destination
            except DownloadCancelled:
                raise
            except HTTPError as exc:
                last_error = exc
                if exc.code not in (408, 416, 429, 500, 502, 503, 504):
                    raise DownloadError(f"Máy chủ từ chối tải (HTTP {exc.code}); hãy đọc lại link phim.") from exc
                if exc.code == 416:
                    # Do not assume a full-looking partial is complete: restart.
                    part.unlink(missing_ok=True)
                    metadata.pop("validator", None)
                    metadata.pop("validator_kind", None)
                    _write_metadata(metadata_path, metadata)
            except (URLError, TimeoutError, ConnectionError, http.client.HTTPException) as exc:
                last_error = exc
            except OSError as exc:
                raise DownloadError(f"Không ghi được file video: {exc}") from exc
            if attempt < retries:
                if cancel is not None:
                    if cancel.wait(min(0.5 * 2 ** attempt, 2.0)):
                        _cancelled(cancel)
                else:
                    threading.Event().wait(min(0.5 * 2 ** attempt, 2.0))
        raise DownloadError(f"Kết nối tải bị gián đoạn sau {retries + 1} lần thử; có thể bấm tải lại.") from last_error


def _transfer_once(url, part, metadata_path, metadata, referer, cancel, progress, timeout, url_identity):
    offset = part.stat().st_size if part.exists() else 0
    # Without a stable validator a range could stitch two different encodes.
    if offset and not metadata.get("validator"):
        offset = 0
    headers = {"User-Agent": "Mozilla/5.0", "Accept": "video/mp4,application/octet-stream;q=0.9,*/*;q=0.1",
               "Accept-Encoding": "identity"}
    if referer:
        headers["Referer"] = referer
    if offset:
        headers.update(Range=f"bytes={offset}-", **{"If-Range": metadata["validator"]})
    with urlopen(Request(url, headers=headers), timeout=timeout) as response:
        _cancelled(cancel)
        if urlsplit(response.geturl()).scheme not in ("http", "https"):
            raise DownloadError("Máy chủ chuyển hướng sang giao thức tải không hỗ trợ.")
        status = response.status
        content_type = response.headers.get("Content-Type", "").lower().split(";", 1)[0].strip()
        if content_type.startswith("text/") or content_type in ("application/json", "application/xml", "application/xhtml+xml"):
            raise DownloadError("Nguồn trả về trang lỗi/văn bản thay vì video; hãy đọc lại link phim.")
        if response.headers.get("Content-Encoding", "identity").lower() not in ("", "identity"):
            raise DownloadError("Máy chủ trả về nội dung nén không hỗ trợ tải tiếp an toàn.")
        remaining = _integer_header(response.headers.get("Content-Length"), "Content-Length")
        kind, validator = _validator(response.headers)
        total = remaining
        if status == 206:
            match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", response.headers.get("Content-Range", ""))
            if not match:
                raise DownloadError("Máy chủ trả về phạm vi tải không hợp lệ.")
            start, end, total = map(int, match.groups())
            if start != offset or end < start or end >= total or (remaining is not None and remaining != end - start + 1):
                raise DownloadError("Phạm vi tải tiếp không khớp file đang có; chưa ghi thêm dữ liệu.")
            if offset and (kind != metadata.get("validator_kind") or validator != metadata.get("validator")):
                raise DownloadError("Nguồn video đã thay đổi; hãy dùng thư mục khác để tải lại từ đầu.")
            if offset and metadata.get("total") not in (None, total):
                raise DownloadError("Kích thước video thay đổi; chưa nối vào file cũ.")
        elif status == 200:
            offset = 0  # Range ignored, or If-Range detects changed media.
        else:
            raise DownloadError(f"Máy chủ trả về trạng thái không hỗ trợ: HTTP {status}.")
        if total == 0:
            raise DownloadError("Nguồn trả về video rỗng.")
        metadata.update(state="partial", total=total, validator=validator, validator_kind=kind, url=url_identity)
        _write_metadata(metadata_path, metadata)
        received = 0
        with part.open("ab" if offset else "wb") as output:
            if progress:
                progress(offset, total)
            while True:
                _cancelled(cancel)
                block = response.read(128 * 1024)
                if not block:
                    break
                _cancelled(cancel)
                output.write(block)
                received += len(block)
                if progress:
                    progress(offset + received, total)
            output.flush()
            os.fsync(output.fileno())
        _cancelled(cancel)
        if (remaining is not None and received != remaining) or (total is not None and offset + received != total):
            raise http.client.IncompleteRead(b"", max(0, (total or 0) - offset - received))
        if not received and not offset:
            raise DownloadError("Nguồn trả về video rỗng.")
