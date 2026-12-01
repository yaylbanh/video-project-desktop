"""Download app-provided media and produce a verified, ordinary MP4.

Only uses the content key returned alongside the selected playable media.
Keys stay in memory; URLs/keys never enter the final provenance record.
"""
from __future__ import annotations

import hashlib
import math
import os
from pathlib import Path
import re
import threading
import uuid
from urllib.parse import urlsplit

from hongguo_download_state import read_metadata_path, record_cache_owner

from hongguo_download_transfer import (
    DownloadCancelled, DownloadError, _cancelled, _digest, _file_lock,
    _read_download_metadata, _write_metadata, download_mp4, validate_mp4,
)


MAX_VERIFICATIONS = min(2, max(1, (os.cpu_count() or 1) // 6))
_VERIFICATION_SLOTS = threading.BoundedSemaphore(MAX_VERIFICATIONS)


def _av():
    try:
        import av
        return av
    except ImportError as exc:
        raise DownloadError("Bản app thiếu bộ xử lý video PyAV; cần dùng bản cài đã đóng gói đầy đủ.") from exc


def _video_dimensions(value) -> tuple[int, int] | None:
    if not isinstance(value, dict):
        return None
    dimensions = (value.get("width"), value.get("height"))
    if any(type(number) not in (int, float) or not 1 <= number <= 16384
           or not math.isfinite(number) or number != int(number) for number in dimensions):
        return None
    return tuple(int(number) for number in dimensions)


def _cache_binding(media: dict, source_id: str) -> tuple[str, str]:
    """Bind raw bytes to a rendition while keeping final episode identity stable.

    Legacy callers without codec/rendition metadata retain their cache identity.
    The runtime's renditionId excludes signed URLs and content keys. For older
    adapters, a URL-path hash separates alternate files without expiring a cache
    when a signed query or CDN host rotates. Raw URLs/keys are never persisted.
    """
    aliases = {"h264": "h264", "avc": "h264", "avc1": "h264",
               "hevc": "hevc", "h265": "hevc", "hvc1": "hevc", "hev1": "hevc",
               "bytevc1": "hevc", "bytevc2": "bytevc2", "bvc2": "bytevc2"}
    codec = media.get("codec")
    codec = aliases.get(codec.strip().lower(), "") if isinstance(codec, str) and len(codec) <= 32 else ""
    rendition = media.get("renditionId")
    if rendition is not None:
        if not isinstance(rendition, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", rendition):
            raise DownloadError("Mã phiên bản nguồn phát không hợp lệ; chưa tải dữ liệu.")
        rendition = rendition.lower()
    if not codec and rendition is None:
        return hashlib.sha256(source_id.encode("utf-8")).hexdigest(), "hongguo-source:" + source_id
    if rendition is None:
        try:
            path = urlsplit(media["url"]).path
        except ValueError:
            raise DownloadError("Link nguồn phát không hợp lệ; chưa tải dữ liệu.") from None
        rendition = hashlib.sha256(path.encode("utf-8")).hexdigest()
    binding = source_id + ":rendition:" + (codec or "unknown") + ":" + rendition
    return hashlib.sha256(binding.encode("utf-8")).hexdigest(), "hongguo-source:" + binding


def _retire_completed_legacy_cache(cache: Path, source_id: str, cancel=None) -> bool:
    """Remove only our intact, completed legacy cache after publishing an MP4.

    Unknown, partial, modified or busy payloads remain untouched. This cleanup
    is optional: a lock/disk failure must not invalidate the newly saved movie.
    """
    try:
        if (not cache.is_file() or cache.is_symlink() or cache.parent.is_symlink()
                or (hasattr(cache.parent, "is_junction") and cache.parent.is_junction())
                or cache.with_name(cache.name + ".part").exists()):
            return False
        lock = cache.with_name(cache.name + ".download.lock")
        with _file_lock(lock):
            if (not cache.is_file() or cache.is_symlink()
                    or cache.with_name(cache.name + ".part").exists()):
                return False
            metadata_path = read_metadata_path(cache)
            metadata = _read_download_metadata(cache)
            expected = hashlib.sha256(("id:hongguo-source:" + source_id).encode("utf-8")).hexdigest()
            if (metadata.get("source") != expected or metadata.get("state") not in ("ready", "complete")
                    or not isinstance(metadata.get("size"), int) or isinstance(metadata.get("size"), bool)
                    or metadata["size"] != cache.stat().st_size or metadata["size"] <= 0
                    or not re.fullmatch(r"[0-9a-f]{64}", str(metadata.get("sha256") or ""))
                    or metadata["sha256"] != _digest(cache, cancel)):
                return False
            cache.unlink()
            metadata_path.unlink(missing_ok=True)
        return True
    except (DownloadError, OSError, ValueError):
        return False


def _remux_error(exc: Exception, phase: str) -> DownloadError:
    """Expose only a fixed phase, exception class and numeric error code."""
    name = type(exc).__name__
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", name):
        name = "MediaError"
    number = getattr(exc, "errno", None)
    code = f", mã {number}" if type(number) is int and -(2 ** 31) <= number < 2 ** 31 else ""
    return DownloadError(f"Không chuyển được nguồn phát thành MP4 ({phase}: {name}{code}).")


def verify_playable(path: Path | str, *, cancel: threading.Event | None = None,
                    full_decode: bool = False) -> dict:
    """Decode video/audio at the beginning and end; optionally decode all frames."""
    # Completed conversions and ordinary downloads share this limit. Keep the
    # wait cancellable before opening codecs or allocating their frame buffers.
    _cancelled(cancel)
    while not _VERIFICATION_SLOTS.acquire(timeout=0.1):
        _cancelled(cancel)
    try:
        _cancelled(cancel)
        return _verify_playable(path, cancel=cancel, full_decode=full_decode)
    finally:
        _VERIFICATION_SLOTS.release()


def _verify_playable(path: Path | str, *, cancel: threading.Event | None = None,
                     full_decode: bool = False) -> dict:
    av = _av()
    path = Path(path)
    validate_mp4(path)
    _cancelled(cancel)
    try:
        with av.open(str(path)) as container:
            videos, audios = list(container.streams.video), list(container.streams.audio)
            if not videos:
                raise DownloadError("File tải về không có hình ảnh video.")
            selected = videos[:1] + audios[:1]
            for stream in selected:
                stream.codec_context.options = {"err_detect": "explode"}
                stream.codec_context.thread_count = 1
            duration = float(container.duration or 0) / av.time_base
            result = {"duration": duration, "width": videos[0].codec_context.width,
                      "height": videos[0].codec_context.height,
                      "video_codec": videos[0].codec_context.name,
                      "audio_codec": audios[0].codec_context.name if audios else "",
                      "video_frames": 0, "audio_frames": 0, "full_decode": full_decode}
            for packet in container.demux(selected):
                _cancelled(cancel)
                for frame in packet.decode():
                    if getattr(frame, "is_corrupt", False):
                        raise DownloadError("Video có khung hình bị lỗi; chưa đánh dấu tải xong.")
                    result[packet.stream.type + "_frames"] += 1
                if not full_decode and result["video_frames"] >= 3 and (not audios or result["audio_frames"] >= 3):
                    break
            if not result["video_frames"] or (audios and not result["audio_frames"]):
                raise DownloadError("Chưa giải mã được đầy đủ hình/tiếng; chưa lưu thành video hoàn tất.")
            if not full_decode and duration > 6:
                container.seek(int((duration - 3) * av.time_base), backward=True, any_frame=False)
                tail_video = tail_audio = 0
                for packet in container.demux(selected):
                    _cancelled(cancel)
                    for frame in packet.decode():
                        if getattr(frame, "is_corrupt", False):
                            raise DownloadError("Đoạn cuối video có lỗi; chưa đánh dấu tải xong.")
                        if packet.stream.type == "video":
                            tail_video += 1
                        else:
                            tail_audio += 1
                if not tail_video or (audios and not tail_audio):
                    raise DownloadError("Không đọc được hình/tiếng ở cuối video.")
                result.update(tail_video_frames=tail_video, tail_audio_frames=tail_audio)
            return result
    except DownloadError:
        raise
    except Exception as exc:
        # PyAV exceptions can contain options/URLs. Keep public errors generic.
        raise DownloadError("Không giải mã được video MP4; nguồn hoặc khóa phát có thể đã thay đổi. Hãy đọc lại link.") from exc


def _remux(source: Path, target: Path, key: str, cancel) -> float:
    av = _av()
    options = {"decryption_key": key} if key else {}
    phase = "mở nguồn"
    try:
        with av.open(str(source), options=options) as inp:
            duration = float(inp.duration or 0) / av.time_base
            phase = "đọc định dạng"
            if not inp.streams.video:
                raise DownloadError("Nguồn tải về không có hình ảnh video.")
            if any(stream.codec_context is None for stream in inp.streams.video):
                raise DownloadError("Bộ xử lý chưa nhận diện được codec video của nguồn; chưa lưu MP4 hoàn tất.")
            phase = "tạo MP4"
            with av.open(str(target), "w", format="mp4", options={"movflags": "+faststart"}) as out:
                phase = "tạo luồng video/âm thanh"
                mapping = {stream.index: out.add_stream_from_template(stream, opaque=True)
                           for stream in inp.streams if stream.type in ("video", "audio")}
                phase = "ghép dữ liệu"
                for packet in inp.demux():
                    _cancelled(cancel)
                    if packet.dts is None or packet.stream.index not in mapping:
                        continue
                    packet.stream = mapping[packet.stream.index]
                    out.mux(packet)
                phase = "hoàn tất MP4"
            return duration
    except DownloadError:
        raise
    except Exception as exc:
        raise _remux_error(exc, phase) from exc


def download_episode(media: dict, destination: Path | str, *, source_id: str,
                     cancel: threading.Event | None = None, progress=None, stage=None) -> Path:
    """Remux supported codecs, convert ByteVC2, verify, then publish MP4.

    ``media`` accepts the resolver's ``url``, ``contentKey`` (optional 32 hex
    characters), ``quality`` and ``vid``. ``source_id`` identifies the exact
    episode/quality. Byte progress covers transfer; verification follows it.
    """
    if not isinstance(media, dict) or not isinstance(media.get("url"), str):
        raise DownloadError("Nguồn chưa trả về link video hợp lệ.")
    if not source_id:
        raise DownloadError("Thiếu mã định danh tập phim.")
    required_quality = media.get("required_quality")
    if required_quality not in (None, "", "1080p", "native"):
        raise DownloadError("Yêu cầu chất lượng không được hỗ trợ; chưa tải video.")
    required_1080 = required_quality == "1080p"
    required_native = required_quality == "native"
    declared_dimensions = _video_dimensions(media)
    if required_1080 and (media.get("quality") != "1080p" or declared_dimensions is None
                          or min(declared_dimensions) != 1080):
        raise DownloadError("Nguồn chưa xác nhận đúng 1080p; không tải thay bằng chất lượng thấp hơn.")
    if required_native and (declared_dimensions is None or media.get("quality") != f"{min(declared_dimensions)}p"):
        raise DownloadError("Nguồn chưa xác nhận kích thước và chất lượng gốc; chưa tải video.")
    key = str(media.get("contentKey") or "")
    if key and not re.fullmatch(r"[0-9a-fA-F]{32}", key):
        raise DownloadError("Nguồn trả về khóa phát không hợp lệ.")
    cache_identity, cache_source_id = _cache_binding(media, source_id)
    bytevc2 = str(media.get("codec") or "").lower() in ("bytevc2", "bvc2")
    expected_duration = media.get("duration", 0)
    expected_dimensions = (media.get("width"), media.get("height"))
    if bytevc2 and (type(expected_duration) not in (int, float)
                   or not math.isfinite(expected_duration) or expected_duration <= 0
                   or any(type(value) not in (int, float) or not math.isfinite(value)
                          or value != int(value) or not 1 <= value <= 16384 for value in expected_dimensions)):
        raise DownloadError("Nguồn ByteVC2 thiếu thời lượng hoặc kích thước xác nhận; chưa tải.")
    _av()
    _cancelled(cancel)
    destination = Path(destination)
    if destination.suffix.lower() != ".mp4":
        raise DownloadError("Tên file tải về phải có đuôi .mp4.")
    destination.parent.mkdir(parents=True, exist_ok=True)
    identity = hashlib.sha256(source_id.encode("utf-8")).hexdigest()
    metadata_path = destination.with_name(destination.name + ".download.json")
    lock_path = destination.with_name(destination.name + ".download.lock")
    with _file_lock(lock_path):
        metadata = _read_download_metadata(destination)
        if metadata and metadata.get("source") != identity:
            raise DownloadError("Tên file này thuộc một tập/nguồn khác; hãy chọn thư mục khác.")
        if destination.exists():
            if stage:
                stage("validation")
            if (metadata.get("state") in ("complete", "ready") and metadata.get("playable")
                    and metadata.get("size") == destination.stat().st_size
                    and metadata.get("sha256") == _digest(destination, cancel)):
                verified_dimensions = _video_dimensions(metadata.get("verification"))
                if required_1080 and (metadata.get("quality") != "1080p" or verified_dimensions is None
                                      or min(verified_dimensions) != 1080):
                    raise DownloadError("File có sẵn chưa có xác nhận đúng 1080p; giữ nguyên file, không tính là tải xong 1080p.")
                if required_native and (verified_dimensions != declared_dimensions
                                        or metadata.get("quality") != media.get("quality")):
                    raise DownloadError("File có sẵn chưa có kích thước/chất lượng gốc khớp nguồn; giữ nguyên file.")
                if progress:
                    progress(destination.stat().st_size, destination.stat().st_size)
                return destination
            raise DownloadError(f"File đã có sẵn; app không ghi đè: {destination.name}.")
        cache_dir = destination.parent / ".hongguo-cache"
        cache_dir.mkdir(exist_ok=True)
        legacy_cache = cache_dir / (identity[:24] + ".source.mp4")
        cache = cache_dir / (cache_identity[:24] + ".source.mp4")
        output_stage = cache_dir / (cache_identity[:24] + "." + uuid.uuid4().hex + ".clear.mp4")
        try:
            record_cache_owner(cache, source_id, cache_source_id)
        except (OSError, ValueError) as exc:
            raise DownloadError("Không xác nhận được thông tin nguồn cache; giữ nguyên dữ liệu để kiểm tra.") from exc
        if stage:
            stage("download")
        download_mp4(media["url"], cache, source_id=cache_source_id,
                     referer="https://novel.snssdk.com/", cancel=cancel, progress=progress)
        try:
            if stage:
                stage("validation")
            if bytevc2:
                from hongguo_bytevc2 import convert_bytevc2
                if stage:
                    stage("conversion_wait")
                reported_conversion = False

                def conversion_progress(_seconds, _total):
                    nonlocal reported_conversion
                    if not reported_conversion and stage:
                        stage("conversion")
                        reported_conversion = True
                    if stage:
                        stage({"stage": "conversion", "seconds": _seconds, "duration": _total})

                convert_bytevc2(cache, output_stage, key, cancel, expected_duration,
                                progress=conversion_progress)
                source_duration = expected_duration
                if stage:
                    stage("validation")
            else:
                source_duration = _remux(cache, output_stage, key, cancel)
            verification = verify_playable(output_stage, cancel=cancel)
            if required_1080:
                decoded_dimensions = _video_dimensions(verification)
                if decoded_dimensions is None or min(decoded_dimensions) != 1080:
                    raise DownloadError("Video nhận được không đúng 1080p sau khi giải mã; chưa lưu hoàn tất, không dùng bản thấp hơn.")
                if decoded_dimensions != declared_dimensions:
                    raise DownloadError("Kích thước video 1080p sau giải mã không khớp nguồn; chưa lưu hoàn tất.")
            if required_native and _video_dimensions(verification) != declared_dimensions:
                raise DownloadError("Kích thước video gốc sau giải mã không khớp nguồn; chưa lưu hoàn tất.")
            if bytevc2:
                if (verification["width"], verification["height"]) != expected_dimensions:
                    raise DownloadError("Kích thước video sau chuyển đổi không khớp nguồn; chưa lưu hoàn tất.")
                verification["conversion"] = "bytevc2-to-h264"
            if source_duration and abs(verification["duration"] - source_duration) > max(0.5, source_duration * 0.02):
                raise DownloadError("Thời lượng file sau xử lý không khớp nguồn; chưa đánh dấu tải xong.")
            _cancelled(cancel)
            metadata = {"version": 1, "source": identity, "source_id": source_id,
                        "quality": str(media.get("quality") or ""), "vid": str(media.get("vid") or ""),
                        "state": "ready", "playable": True,
                        "size": output_stage.stat().st_size, "sha256": _digest(output_stage, cancel),
                        "verification": verification}
            _write_metadata(metadata_path, metadata)
            if os.name == "nt":
                os.rename(output_stage, destination)
            else:
                os.link(output_stage, destination)
                output_stage.unlink()
            metadata["state"] = "complete"
            _write_metadata(metadata_path, metadata)
            # Only this source's verified cache is removed. Failed/cancelled
            # transfers retain it so the next attempt can resume/reprocess.
            cache.unlink(missing_ok=True)
            cache.with_name(cache.name + ".download.json").unlink(missing_ok=True)
            if legacy_cache != cache:
                _retire_completed_legacy_cache(legacy_cache, source_id, cancel)
            return destination
        finally:
            output_stage.unlink(missing_ok=True)
