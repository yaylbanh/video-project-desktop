"""Keep completed-film provenance in app data, with safe legacy migration.

Only completion cleanup moves metadata. Reads remain side-effect free. Active
or unfinished episodes retain resumable cache; a verified final episode may
retire its proven, redundant cache, including abandoned partial transfers.
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import threading
import uuid

from app_paths import resolve_app_dir


STATE_DIRECTORY = ".hongguo-state"
_configured_root: Path | None = None
_CLEANUP_WORKERS = 4
_cleanup_slots = threading.BoundedSemaphore(_CLEANUP_WORKERS)


def _cleanup_report() -> dict:
    return {"archived": 0, "locks_removed": 0, "skipped": 0, "errors": []}


def _cleanup_results(items, worker):
    """Overlap SMB waits, with four active jobs shared by all film cleanups."""
    items = list(items)

    def run(item):
        with _cleanup_slots:
            return worker(item)

    if len(items) <= 1:
        for item in items:
            yield run(item)
        return
    with ThreadPoolExecutor(max_workers=min(_CLEANUP_WORKERS, len(items)),
                            thread_name_prefix="hongguo-cleanup") as pool:
        yield from pool.map(run, items)


def _run_cleanup_jobs(items, worker, report: dict, progress=None) -> None:
    """Only the coordinator aggregates reports and invokes progress callbacks."""
    for result in _cleanup_results(items, worker):
        for key in ("archived", "locks_removed", "skipped"):
            report[key] += result[key]
        report["errors"].extend(result["errors"])
        if progress is not None:
            progress()


def configure_state_root(data_dir: Path | str | None) -> None:
    """Select the app's data/hongguo directory before opening its queue."""
    global _configured_root
    _configured_root = Path(data_dir).resolve() / "download-state" if data_dir is not None else None


def state_storage_root() -> Path:
    if _configured_root is not None:
        return _configured_root
    app = resolve_app_dir(Path(__file__).resolve().parent, frozen=getattr(sys, "frozen", False),
                          executable=Path(sys.executable))
    return app / "data" / "hongguo" / "download-state"


class FileLockBusy(OSError):
    """Another download or cleanup owns this episode."""


def _folder_state(folder: Path | str) -> Path:
    canonical = os.path.normcase(str(Path(folder).resolve()))
    return state_storage_root() / hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _ensure_directory(path: Path) -> Path:
    root = state_storage_root()
    if path != root and root not in path.parents:
        raise OSError("Đường dẫn thông tin tải nằm ngoài thư mục dữ liệu app.")
    for parent in (path, *path.parents):
        if parent.is_symlink() or (hasattr(parent, "is_junction") and parent.is_junction()):
            raise OSError("Thư mục thông tin tải không được là liên kết.")
        if parent == root:
            break
    path.mkdir(parents=True, exist_ok=True)
    return path


def legacy_metadata_path(video: Path | str) -> Path:
    video = Path(video)
    return video.with_name(video.name + ".download.json")


def local_archived_metadata_path(video: Path | str) -> Path:
    video = Path(video)
    return video.parent / STATE_DIRECTORY / (video.name + ".download.json")


def archived_metadata_path(video: Path | str) -> Path:
    video = Path(video)
    return _folder_state(video.parent) / "episodes" / (video.name + ".download.json")


def _metadata_candidates(video: Path | str):
    return (legacy_metadata_path(video), local_archived_metadata_path(video), archived_metadata_path(video))


def read_metadata_path(video: Path | str) -> Path:
    """Prefer newest local record; use read_metadata for race-safe reads."""
    paths = _metadata_candidates(video)
    return next((path for path in paths if path.exists()), paths[-1])


def series_manifest_path(folder: Path | str) -> Path:
    """Locate identity for legacy folders and cleaned completed folders."""
    folder = Path(folder)
    local = folder / ".hongguo-series.json"
    central = _folder_state(folder) / "series.json"
    return local if local.exists() or local.is_symlink() or not central.exists() else central


def _decode_metadata(raw: bytes) -> dict:
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict) or data.get("version") != 1:
        raise ValueError("Thông tin tải không hợp lệ.")
    return data


def read_metadata(video: Path | str) -> dict:
    """Read visible, old local archive, then app archive without adopting files."""
    for path in _metadata_candidates(video):
        try:
            if (path.is_symlink() or path.parent.is_symlink()
                    or (hasattr(path.parent, "is_junction") and path.parent.is_junction())):
                raise OSError("Thông tin tải không được là liên kết.")
            raw = path.read_bytes()
        except FileNotFoundError:
            continue
        # Malformed newer data never silently falls back to an older archive.
        return _decode_metadata(raw)
    return {}


@contextmanager
def _raw_file_lock(path: Path):
    if path.is_symlink():
        raise OSError("File khóa không được là liên kết.")
    with path.open("a+b") as stream:
        stream.seek(0, os.SEEK_END)
        if not stream.tell():
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise FileLockBusy("Tập này đang được tải bởi một tác vụ khác.") from exc
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == "nt":
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def _guard_path(lock: Path) -> Path:
    return _ensure_directory(_folder_state(lock.parent) / "locks") / (lock.name + ".guard")


@contextmanager
def _lock_pair(lock: Path, *, retire=False):
    """Central guard serializes new writers; both legacy locks remain honored."""
    old_guard = lock.parent / STATE_DIRECTORY / (lock.name + ".guard")
    if old_guard.parent.is_symlink() or (hasattr(old_guard.parent, "is_junction") and old_guard.parent.is_junction()):
        raise OSError("Thư mục khóa cũ không được là liên kết.")
    with _raw_file_lock(_guard_path(lock)):
        with ExitStack() as held:
            if old_guard.exists():
                held.enter_context(_raw_file_lock(old_guard))
            held.enter_context(_raw_file_lock(lock))
            yield
        if retire:
            # Windows refuses removal if a legacy process reopened either file.
            lock.unlink(missing_ok=True)
            old_guard.unlink(missing_ok=True)


@contextmanager
def download_file_lock(path: Path | str):
    with _lock_pair(Path(path)):
        yield


def _cache_binding(source_id: str, rendition) -> str | None:
    if not isinstance(source_id, str) or not source_id or len(source_id) > 512:
        return None
    if rendition is None:
        return source_id
    if (not isinstance(rendition, dict) or set(rendition) != {"codec", "id"}
            or rendition["codec"] not in {"h264", "hevc", "bytevc2", "unknown"}
            or not isinstance(rendition["id"], str) or not re.fullmatch(r"[0-9a-f]{64}", rendition["id"])):
        return None
    return source_id + ":rendition:" + rendition["codec"] + ":" + rendition["id"]


def record_cache_owner(cache: Path | str, source_id: str, cache_source_id: str) -> None:
    """Bind a new/retried raw cache to its final episode before any HTTP bytes.

    The transfer preserves these fields while updating its ordinary state.
    Only hashes and the codec/rendition identifier are added; no URL or key.
    """
    cache = Path(cache)
    prefix = "hongguo-source:" + source_id
    if cache_source_id == prefix:
        rendition = None
    else:
        match = re.fullmatch(re.escape(prefix) + r":rendition:(h264|hevc|bytevc2|unknown):([0-9a-f]{64})", cache_source_id)
        if not match:
            raise ValueError("Mã nguồn cache không khớp tập phim.")
        rendition = {"codec": match[1], "id": match[2]}
    binding = _cache_binding(source_id, rendition)
    if (binding is None or cache.name != hashlib.sha256(binding.encode()).hexdigest()[:24] + ".source.mp4"
            or cache.parent.name != ".hongguo-cache" or cache.parent.is_symlink()
            or (hasattr(cache.parent, "is_junction") and cache.parent.is_junction())):
        raise ValueError("Đường dẫn cache không khớp nguồn đã chọn.")
    expected = hashlib.sha256(("id:" + cache_source_id).encode()).hexdigest()
    parent = hashlib.sha256(source_id.encode()).hexdigest()
    with _lock_pair(cache.with_name(cache.name + ".download.lock")):
        data = read_metadata(cache)
        if data:
            if (data.get("source") != expected or
                    (("parent_source" in data or "cache_rendition" in data)
                     and (data.get("parent_source") != parent or "cache_rendition" not in data
                          or data["cache_rendition"] != rendition))):
                raise ValueError("Cache đang thuộc một nguồn khác; giữ nguyên dữ liệu.")
        elif cache.exists() or cache.with_name(cache.name + ".part").exists():
            raise ValueError("Cache chưa xác định được nguồn; giữ nguyên dữ liệu.")
        else:
            data = {"version": 1, "state": "partial", "source": expected}
        data.update(parent_source=parent, cache_rendition=rendition)
        path = legacy_metadata_path(cache)
        if path.is_symlink():
            raise OSError("Thông tin cache không được là liên kết.")
        temporary = path.with_name(path.name + ".tmp-" + uuid.uuid4().hex)
        try:
            with temporary.open("xb") as stream:
                stream.write(json.dumps(data, ensure_ascii=False).encode("utf-8"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def _completed_metadata(raw: bytes, video: Path) -> dict:
    data = _decode_metadata(raw)
    if (data.get("state") not in ("ready", "complete")
            or not isinstance(data.get("size"), int) or isinstance(data.get("size"), bool)
            or data["size"] <= 0 or data["size"] != video.stat().st_size
            or not re.fullmatch(r"[0-9a-fA-F]{64}", str(data.get("sha256") or ""))
            or not re.fullmatch(r"[0-9a-fA-F]{64}", str(data.get("source") or ""))):
        raise ValueError("Tập chưa có thông tin tải hoàn tất hợp lệ.")
    return data


def _publish_archive(path: Path, raw: bytes) -> None:
    if path.is_symlink():
        raise OSError("Thông tin tải không được là liên kết.")
    _ensure_directory(path.parent)
    temporary = path.with_name(path.name + ".tmp-" + uuid.uuid4().hex)
    try:
        with temporary.open("xb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _archive_metadata(video: Path) -> bool:
    locals_ = (legacy_metadata_path(video), local_archived_metadata_path(video))
    archive = archived_metadata_path(video)
    records = []
    for path in (*locals_, archive):
        if path.is_symlink():
            raise OSError("Thông tin tải không được là liên kết.")
        try:
            records.append((path, path.read_bytes()))
        except FileNotFoundError:
            pass
    if not records:
        raise FileNotFoundError("Chưa có thông tin tải hoàn tất.")
    data = _completed_metadata(records[0][1], video)
    for _, raw in records[1:]:
        if _decode_metadata(raw).get("source") != data["source"]:
            raise ValueError("Bản lưu thông tin thuộc nguồn khác; giữ nguyên cả hai bản.")
    moved = any(path != archive for path, _ in records)
    if moved:
        _publish_archive(archive, records[0][1])
        for path in locals_:
            path.unlink(missing_ok=True)
    return moved


def _archive_series(folder: Path, report: dict) -> None:
    local = folder / ".hongguo-series.json"
    archive = _folder_state(folder) / "series.json"
    lock = folder / ".hongguo-series.lock"
    old_guard = folder / STATE_DIRECTORY / (lock.name + ".guard")
    if not local.exists() and not archive.exists() and not lock.exists() and not old_guard.exists():
        return
    with _lock_pair(lock, retire=True):
        if local.is_symlink() or archive.is_symlink():
            raise OSError("Thông tin bộ phim không được là liên kết.")
        if local.exists():
            raw = local.read_bytes()
            value = _decode_metadata(raw)
            if not re.fullmatch(r"[0-9]{8,24}", str(value.get("series_id") or "")):
                raise ValueError("Mã bộ phim trong thông tin thư mục không hợp lệ.")
            if archive.exists() and _decode_metadata(archive.read_bytes()).get("series_id") != value["series_id"]:
                raise ValueError("Thông tin bộ phim đã lưu thuộc mã khác; giữ nguyên cả hai bản.")
            _publish_archive(archive, raw)
            local.unlink()
    report["locks_removed"] += 1


def _remove_empty(path: Path) -> None:
    if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
        return
    try:
        path.rmdir()
    except OSError:
        pass  # A nonempty or busy folder always stays intact.


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _cache_paths(folder: Path) -> list[Path]:
    cache = folder / ".hongguo-cache"
    if not cache.is_dir() or cache.is_symlink() or (hasattr(cache, "is_junction") and cache.is_junction()):
        return []
    found = set()
    for directory in (cache, cache / STATE_DIRECTORY):
        if (not directory.is_dir() or directory.is_symlink()
                or (hasattr(directory, "is_junction") and directory.is_junction())):
            continue
        for path in directory.iterdir():
            match = re.fullmatch(r"([0-9a-f]{24}\.source\.mp4)(?:\.part|\.download\.json(?:\.tmp(?:-[0-9a-f]{32})?)?|\.download\.lock(?:\.guard)?)?", path.name)
            if match:
                found.add(cache / match[1])
    return sorted(found)


def _cache_temp_index(folder: Path) -> dict[Path, list[Path]]:
    """Only staging names written by our metadata writers, never workdirs."""
    found = {}
    cache_dir = folder / ".hongguo-cache"
    pattern = re.compile(r"([0-9a-f]{24}\.source\.mp4)\.download\.json\.tmp(?:-[0-9a-f]{32})?")
    for directory in (cache_dir, cache_dir / STATE_DIRECTORY):
        if (directory.is_symlink() or directory.is_junction() or not directory.is_dir()):
            continue
        with os.scandir(directory) as entries:
            for entry in entries:
                match = pattern.fullmatch(entry.name)
                if match:
                    found.setdefault(cache_dir / match[1], []).append(Path(entry.path))
    return found


def _temp_identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _read_cache_temp(path: Path) -> tuple[dict, bytes, tuple]:
    """Read a bounded, unchanged regular stage without following links."""
    if path.parent.is_symlink() or path.parent.is_junction():
        raise ValueError("Thư mục metadata tạm là liên kết; giữ nguyên.")
    before = path.lstat()
    if (not stat.S_ISREG(before.st_mode) or getattr(before, "st_file_attributes", 0) & 0x400
            or not 0 < before.st_size <= 65536):
        raise ValueError("Metadata tạm không hợp lệ hoặc quá lớn; giữ nguyên.")
    identity = _temp_identity(before)
    with path.open("rb") as stream:
        if _temp_identity(os.fstat(stream.fileno())) != identity:
            raise ValueError("Metadata tạm vừa thay đổi; giữ nguyên.")
        raw = stream.read(65537)
        if (len(raw) != before.st_size or _temp_identity(os.fstat(stream.fileno())) != identity
                or _temp_identity(path.lstat()) != identity):
            raise ValueError("Metadata tạm vừa thay đổi; giữ nguyên.")
    try:
        data = _decode_metadata(raw)
    except (ValueError, UnicodeError, RecursionError):
        raise ValueError("Metadata tạm chưa đầy đủ hoặc không đọc được; giữ nguyên.") from None
    if type(data.get("version")) is not int:
        raise ValueError("Phiên bản metadata tạm không hợp lệ; giữ nguyên.")
    if not isinstance(data.get("source"), str) or not re.fullmatch(r"[0-9a-fA-F]{64}", data["source"]):
        raise ValueError("Metadata tạm chưa có dấu nguồn hợp lệ; giữ nguyên.")
    if "parent_source" in data or "cache_rendition" in data:
        try:
            valid_binding = (isinstance(data.get("parent_source"), str)
                and re.fullmatch(r"[0-9a-fA-F]{64}", data["parent_source"])
                and "cache_rendition" in data and _cache_binding("stage", data["cache_rendition"]) is not None)
        except (TypeError, ValueError):
            valid_binding = False
        if not valid_binding:
            raise ValueError("Dấu sở hữu metadata tạm không hợp lệ; giữ nguyên.")
    return data, raw, identity


def _unlink_cache_temp(path: Path, raw: bytes, identity: tuple) -> None:
    _, current_raw, current_identity = _read_cache_temp(path)
    if current_identity != identity or current_raw != raw:
        raise ValueError("Metadata tạm vừa bị thay thế; giữ nguyên.")
    path.unlink()


def _cache_owned(data: dict, cache: Path, source_id: str) -> bool:
    parent = hashlib.sha256(source_id.encode()).hexdigest()
    if "parent_source" in data or "cache_rendition" in data:
        if data.get("parent_source") != parent or "cache_rendition" not in data:
            return False
        binding = _cache_binding(source_id, data["cache_rendition"])
    else:
        binding = source_id  # The old filename and source digest prove legacy ownership.
    return bool(binding and cache.name == hashlib.sha256(binding.encode()).hexdigest()[:24] + ".source.mp4"
                and data.get("source") == hashlib.sha256(("id:hongguo-source:" + binding).encode()).hexdigest())


def _retire_episode_caches(video: Path, caches: list[tuple[Path, dict]], report: dict, *, temp_index=None) -> None:
    """Called with the final episode lock held; preserve unprovable/busy bytes."""
    final = read_metadata(video)
    source_id = final.get("source_id")
    if (not isinstance(source_id, str) or not source_id or len(source_id) > 512
            or final.get("playable") is not True
            or final.get("source") != hashlib.sha256(source_id.encode()).hexdigest()):
        return
    owned = set()
    for cache, data in caches:
        if _cache_owned(data, cache, source_id):
            owned.add(cache)
    if not owned:
        return
    _completed_metadata(json.dumps(final).encode(), video)
    stamp = video.stat()
    if _sha256_file(video) != final["sha256"]:
        raise ValueError("Video hoàn tất đã thay đổi; chưa dọn cache của tập này.")
    for cache in owned:
        lock = cache.with_name(cache.name + ".download.lock")
        try:
            with _lock_pair(lock, retire=True):
                temporary = []
                for path in (temp_index or {}).get(cache, ()):
                    data, raw, identity = _read_cache_temp(path)
                    if not _cache_owned(data, cache, source_id):
                        raise ValueError("Metadata tạm thuộc nguồn khác; giữ nguyên.")
                    temporary.append((path, raw, identity))
                records = []
                for path in _metadata_candidates(cache):
                    if path.is_symlink() or path.parent.is_symlink() or (hasattr(path.parent, "is_junction") and path.parent.is_junction()):
                        raise ValueError("Thông tin cache là liên kết; giữ nguyên.")
                    if path.exists():
                        data = _decode_metadata(path.read_bytes())
                        if not _cache_owned(data, cache, source_id):
                            raise ValueError("Thông tin cache không thống nhất; giữ nguyên.")
                        records.append((path, data))
                part = cache.with_name(cache.name + ".part")
                if cache.is_symlink() or part.is_symlink() or (cache.exists() and part.exists()):
                    raise ValueError("Cache có file không thống nhất; giữ nguyên.")
                if not records:
                    # A stage may prove its own redundant ownership; it must
                    # never become canonical metadata for unverified payloads.
                    if not temporary or cache.exists() or part.exists():
                        raise ValueError("Cache mất thông tin nguồn; giữ nguyên.")
                data = records[0][1] if records else None
                if data is not None and cache.exists():
                    _completed_metadata(json.dumps(data).encode(), cache)
                    if _sha256_file(cache) != data["sha256"]:
                        raise ValueError("Nguồn cache đã thay đổi; giữ nguyên.")
                elif data is not None and part.exists():
                    size = part.stat().st_size
                    if data.get("state") == "ready":
                        _completed_metadata(json.dumps(data).encode(), part)
                        if _sha256_file(part) != data["sha256"]:
                            raise ValueError("Nguồn tải dở đã thay đổi; giữ nguyên.")
                    elif (data.get("state") != "partial" or (data.get("total") is not None
                          and (type(data["total"]) is not int or data["total"] <= 0 or size > data["total"]))):
                        raise ValueError("Thông tin tải dở không hợp lệ; giữ nguyên.")
                elif data is not None and data.get("state") not in {"partial", "ready", "complete"}:
                    raise ValueError("Trạng thái cache chưa xác định; giữ nguyên.")
                latest = video.stat()
                if (latest.st_size, latest.st_mtime_ns) != (stamp.st_size, stamp.st_mtime_ns):
                    raise ValueError("Video đã thay đổi trong lúc dọn; giữ nguyên cache.")
                # All files are inside this cache directory, identity checked,
                # and both the final-video and cache writer locks are held.
                for path, raw, identity in temporary:
                    _unlink_cache_temp(path, raw, identity)
                cache.unlink(missing_ok=True)
                part.unlink(missing_ok=True)
                for path, _ in records:
                    path.unlink(missing_ok=True)
            report["locks_removed"] += 1
        except FileLockBusy:
            report["skipped"] += 1
        except (OSError, ValueError) as exc:
            report["skipped"] += 1
            report["errors"].append(f"{cache.name}: {exc}")


def _cleanup_empty_cache(folder: Path, report: dict) -> None:
    cache = folder / ".hongguo-cache"
    if not cache.is_dir() or cache.is_symlink() or (hasattr(cache, "is_junction") and cache.is_junction()):
        return
    old_state = cache / STATE_DIRECTORY
    if old_state.is_symlink() or (hasattr(old_state, "is_junction") and old_state.is_junction()):
        report["errors"].append("Thư mục khóa cache cũ là liên kết; giữ nguyên để kiểm tra.")
        return
    locks = set(cache.glob("*.source.mp4.download.lock"))
    if old_state.is_dir() and not old_state.is_symlink():
        locks.update(cache / path.name.removesuffix(".guard") for path in old_state.glob("*.source.mp4.download.lock.guard"))
    def retire_lock(lock):
        result = _cleanup_report()
        payload = lock.with_name(lock.name.removesuffix(".download.lock"))
        try:
            if (payload.exists() or payload.with_name(payload.name + ".part").exists()
                    or any(path.exists() for path in _metadata_candidates(payload))):
                return result
            with _lock_pair(lock, retire=True):
                if (payload.exists() or payload.with_name(payload.name + ".part").exists()
                        or any(path.exists() for path in _metadata_candidates(payload))):
                    raise FileLockBusy("Cache vẫn đang được sử dụng.")
            result["locks_removed"] += 1
        except FileLockBusy:
            result["skipped"] += 1
        except (OSError, ValueError) as exc:
            result["errors"].append(f"{lock.name}: {exc}")
        return result

    _run_cleanup_jobs(sorted(locks), retire_lock, report)
    _remove_empty(old_state)
    _remove_empty(cache)


def _retained_clean_paths(folder: Path, retained_paths) -> set[str]:
    """Find already-clean retry files using directory entries, without opening them."""
    parents, wanted = {}, {}
    for supplied in retained_paths:
        path = Path(supplied)
        if path.suffix.lower() != ".mp4":
            continue
        # Resolve a shared parent once (also handles Windows short-name paths),
        # never perform one UNC resolve for every episode.
        if path.parent not in parents:
            parents[path.parent] = path.parent.resolve(strict=True) == folder
        if parents[path.parent]:
            wanted.setdefault(os.path.normcase(path.name), set()).add(os.path.normcase(str(path)))
    if not wanted:
        return set()
    present, artifacts = set(), set()
    old_state = None
    with os.scandir(folder) as entries:
        for entry in entries:
            name = os.path.normcase(entry.name)
            artifacts.add(name)
            if (name in wanted and not entry.is_symlink()
                    and entry.is_file(follow_symlinks=False)):
                present.add(name)
            if name == os.path.normcase(STATE_DIRECTORY):
                old_state = entry
    if old_state is not None:
        state_path = Path(old_state.path)
        if (old_state.is_symlink() or state_path.is_junction()
                or not old_state.is_dir(follow_symlinks=False)):
            return set()  # Let the existing guarded path report the problem.
        with os.scandir(state_path) as entries:
            artifacts.update(os.path.normcase(entry.name) for entry in entries)
    return {path for name in present if not any(name + suffix in artifacts for suffix in (
        ".download.json", ".download.lock", ".download.lock.guard")) for path in wanted[name]}


def cleanup_completed(folder: Path | str, completed_paths, *, retained_paths=(), progress=None) -> dict:
    """Archive provenance and retire only caches proven redundant by a final MP4.

    Videos and unknown/active caches are never deleted. Owned abandoned partial
    transfers can be removed only after checking the final video's source and
    SHA under both writer locks. Metadata and series identity remain archived.
    A missing-only retry may retain previously completed, already-clean files;
    those need no new metadata/lock work when no cache could belong to them.
    Independent episode and cache operations overlap up to four at a time.
    Optional progress(done, total) runs on the calling thread after each episode;
    remaining orphan locks and folder metadata are finalized afterwards.
    """
    report = _cleanup_report()
    try:
        folder = Path(folder).resolve(strict=True)
    except OSError as exc:
        report["errors"].append(f"Không mở được thư mục để dọn thông tin tải: {exc}")
        return report
    seen = set()
    seen_lock = threading.Lock()
    temp_index = {}
    try:
        caches = []
        cache_paths = _cache_paths(folder)
        if cache_paths:
            temp_index = _cache_temp_index(folder)

        def read_cache_records(cache):
            records, errors = [], []
            try:
                records.append((cache, read_metadata(cache)))
            except (OSError, ValueError):
                pass  # Unknown records stay visible and keep the pending barrier.
            for temporary in temp_index.get(cache, ()):
                try:
                    data, _, _ = _read_cache_temp(temporary)
                    records.append((cache, data))  # Ownership hint only, never read_metadata input.
                except (OSError, ValueError) as exc:
                    errors.append(f"{temporary.name}: {exc}")
            return records, errors

        for records, errors in _cleanup_results(cache_paths, read_cache_records):
            caches.extend(records)
            report["errors"].extend(errors)
    except OSError as exc:
        caches = []
        report["errors"].append(f"Không đọc được cache: {exc}")
    clean_retained = set()
    candidates = retained_paths
    if caches:
        # The queue can identify prior completed files without reopening all
        # archived metadata. Only possible cache owners need guarded cleanup;
        # unrelated or unknown cache bytes remain untouched and keep the barrier.
        candidates = ([path for path, source_id in retained_paths.items()
                       if isinstance(source_id, str) and 0 < len(source_id) <= 512
                       and not any(_cache_owned(data, cache, source_id) for cache, data in caches)]
                      if isinstance(retained_paths, Mapping) else ())
    try:
        clean_retained = _retained_clean_paths(folder, candidates)
    except OSError as exc:
        report["errors"].append(f"Chưa đọc được danh sách file phụ: {exc}")
    paths = list(dict.fromkeys(Path(supplied) for supplied in completed_paths))
    pending = [path for path in paths if os.path.normcase(str(path)) not in clean_retained]
    handled = len(paths) - len(pending)
    if progress is not None:
        progress(handled, len(paths))

    def completed():
        nonlocal handled
        handled += 1
        if progress is not None:
            progress(handled, len(paths))

    def clean_episode(supplied):
        result = _cleanup_report()
        video = Path(supplied)
        try:
            if video.is_symlink():
                raise ValueError("Không dọn thông tin của file liên kết.")
            video = video.resolve(strict=True)
            if video.parent != folder or video.suffix.lower() != ".mp4" or not video.is_file():
                raise ValueError("File không nằm trực tiếp trong thư mục phim.")
            with seen_lock:
                if video in seen:
                    return result
                seen.add(video)
            if not read_metadata_path(video).exists():
                result["skipped"] += 1
                return result
            lock = video.with_name(video.name + ".download.lock")
            with _lock_pair(lock, retire=True):
                _retire_episode_caches(video, caches, result, temp_index=temp_index)
                if _archive_metadata(video):
                    result["archived"] += 1
            result["locks_removed"] += 1
        except FileLockBusy:
            result["skipped"] += 1
        except (OSError, ValueError) as exc:
            result["skipped"] += 1
            result["errors"].append(f"{video.name}: {exc}")
        return result

    _run_cleanup_jobs(pending, clean_episode, report, completed)
    try:
        _archive_series(folder, report)
        _cleanup_empty_cache(folder, report)
        _remove_empty(folder / STATE_DIRECTORY)
    except FileLockBusy:
        report["skipped"] += 1
    except (OSError, ValueError) as exc:
        report["errors"].append(f"Thông tin thư mục: {exc}")
    return report
