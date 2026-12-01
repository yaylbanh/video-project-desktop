"""Persistent fair movie queue with ten workers per film and twenty shared slots."""
from __future__ import annotations

from collections import deque
from concurrent.futures import CancelledError, ThreadPoolExecutor
from dataclasses import asdict, fields, replace
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import threading
import time
import uuid
from contextlib import contextmanager

from hongguo_download_assets import prepare_series_folder
from hongguo_download_library import DownloadLibrary
from hongguo_download_media import download_episode
from hongguo_download_source import Episode, Series, SourceError, close_playback_client, resolve_episode, resolve_episodes
from hongguo_download_state import cleanup_completed, configure_state_root, read_metadata
from hongguo_download_pending import PENDING_NAME, mark_pending, finish_pending, has_cleanup_artifacts
from hongguo_download_transfer import DownloadCancelled, DownloadError, safe_filename


# One shared metadata request stream, regardless of parallel video downloads.
# A source-wide outage stays active at a slow cadence until recovery/user stop.
SOURCE_RETRY_DELAYS = (15.0, 30.0, 60.0)
EPISODE_SOURCE_ATTEMPTS = 3
# Scattered empty models are common. Only a sustained run across distinct
# episodes is evidence of a shared outage, rather than one unavailable clip.
EMPTY_RESPONSE_OUTAGE_THRESHOLD = 8
VERIFY_WORKERS = 4
TRANSFER_WORKERS = 20
SOURCE_BATCH_SIZE = 10
SOURCE_BATCH_GATHER_SECONDS = 0.05
SUMMARY_INTERVAL = 0.4
UNAVAILABLE_EPISODE_MESSAGE = "Empty source từ Hongguo"
# Also covers checks performed by transfer workers or another queue instance.
_verification_slots = threading.BoundedSemaphore(VERIFY_WORKERS)


class EpisodeDeferred(Exception):
    """Release the worker slot until this episode's retry deadline."""
    pass


def _next_pending_episode(ctx, occupied, now):
    """Interleave due source retries with untouched work within one movie.

    Keep FIFO order within each group, including EMPTY_RESPONSE probes that
    were requeued at the tail. The caller still enforces the global cooldown,
    movie quota and cancellation before choosing a slot.
    """
    candidates = [None, None]  # Ordinary work, then a previously attempted retry.
    for number in ctx["pending"]:
        row = ctx["task"]["episodes"][str(number)]
        key = (ctx["destination_key"], number)
        retry_at = row.get("retry_at", 0)
        if retry_at > now or key in occupied:
            continue
        retry = int(retry_at > 0 and row.get("source_attempts", 0) > 0)
        if candidates[retry] is None:
            candidates[retry] = number, key
        if candidates[0] is not None and candidates[1] is not None:
            break
    if candidates[0] is not None and candidates[1] is not None:
        retry_turn = bool(ctx.get("retry_turn", False))
        chosen = candidates[int(retry_turn)]
        ctx["retry_turn"] = not retry_turn
    else:
        chosen = candidates[0] or candidates[1]
    if chosen is not None:
        ctx["pending"].remove(chosen[0])
    return chosen


def _numbers(series: Series, values) -> list[int]:
    if (not isinstance(values, (list, tuple)) or not values
            or any(not isinstance(n, int) or isinstance(n, bool) or not 1 <= n <= len(series.episodes) for n in values)
            or len(set(values)) != len(values)):
        raise ValueError("Chọn các số tập hợp lệ, không trùng nhau, nằm trong bộ phim.")
    return sorted(values)


def _restore_series(data: dict) -> Series:
    allowed = {field.name for field in fields(Series)}
    values = {key: value for key, value in data.items() if key in allowed}
    values["episodes"] = [Episode(**episode) for episode in values["episodes"]]
    series = Series(**values)
    if (not re.fullmatch(r"\d{8,24}", series.series_id) or not series.title
            or series.episode_count != len(series.episodes)
            or [e.number for e in series.episodes] != list(range(1, series.episode_count + 1))
            or len({e.video_id for e in series.episodes}) != series.episode_count):
        raise ValueError("invalid saved catalogue")
    return series


def _catalogue_key(series: Series) -> str:
    payload = [series.series_id, [(episode.number, episode.video_id) for episode in series.episodes]]
    return hashlib.sha256(json.dumps(payload, separators=(",", ":")).encode()).hexdigest()


def _prior_completion_matches(row, series, number, path, stamp) -> bool:
    """Missing-only reuse trusts a prior completion, not a new integrity audit.

    Old completed queue rows predate completion stamps. Their original path,
    catalogue, actual quality and positive exact size remain the evidence;
    newer rows must also retain the mtime recorded after full verification.
    """
    if (row.get("state") != "completed" or stamp is None or not stat.S_ISREG(stamp.st_mode)
            or getattr(stamp, "st_file_attributes", 0) & 0x400):
        return False
    previous = row.get("path")
    if (not isinstance(previous, str) or not os.path.isabs(previous)
            or os.path.normcase(os.path.abspath(previous)) != os.path.normcase(os.path.abspath(path))):
        return False
    size, total = row.get("downloaded_bytes"), row.get("total_bytes")
    if type(size) is not int or size <= 0 or type(total) is not int or total != size or stamp.st_size != size:
        return False
    quality = row.get("quality")
    if (not isinstance(quality, str) or not re.fullmatch(r"[1-9][0-9]{0,4}p", quality)
            or not 1 <= int(quality[:-1]) <= 16384
            or (series.quality == "1080p" and quality != "1080p")):
        return False
    proof = row.get("completion_stamp")
    if proof is None:
        return True
    expected = f"hongguo:{series.series_id}:{series.episodes[number-1].video_id}:{quality}"
    return (isinstance(proof, dict) and proof.get("version") == 1
            and type(proof.get("size")) is int and proof["size"] == size
            and type(proof.get("mtime_ns")) is int and proof["mtime_ns"] == stamp.st_mtime_ns
            and proof.get("source_id") == expected)


def _file_identity(value):
    # Windows path stat and handle fstat can expose different ctime semantics
    # (creation versus change time). Compare stable identity, size and mtime.
    return (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns)


def _verified_file(series: Series, episode: Episode, path: Path, known_quality="", cancel=None, *, proof=None):
    """Reuse only a file whose provenance and bytes match a playable result."""
    acquired = False
    try:
        try:
            path.stat(follow_symlinks=False)
        except FileNotFoundError:
            return False, "", ""
        # Missing files take no verification slot and can start downloading
        # while the shared pool hashes existing episodes.
        while not acquired:
            if cancel is not None and cancel.is_set():
                raise DownloadCancelled("Đã tạm dừng.")
            acquired = _verification_slots.acquire(timeout=0.05)
        try:
            before = path.stat(follow_symlinks=False)
        except FileNotFoundError:
            return False, "", ""
        if not stat.S_ISREG(before.st_mode):
            raise ValueError("not a regular file")
        metadata = read_metadata(path)
        quality = str(metadata.get("quality") or known_quality or "")
        source_id = f"hongguo:{series.series_id}:{episode.video_id}:{quality}"
        if (not quality or not metadata.get("playable")
                or metadata.get("state") not in ("complete", "ready")
                or metadata.get("source_id", source_id) != source_id
                or metadata.get("vid", episode.video_id) not in ("", episode.video_id)
                or metadata.get("source") != hashlib.sha256(source_id.encode()).hexdigest()
                or metadata.get("size") != before.st_size):
            raise ValueError("provenance mismatch")
        if series.quality in ("1080p", "prefer1080"):
            verification = metadata.get("verification")
            dimensions = (verification.get("width"), verification.get("height")) if isinstance(verification, dict) else (None, None)
            known_dimensions = all(type(value) is int and 1 <= value <= 16384 for value in dimensions)
            if (not known_dimensions or quality != f"{min(dimensions)}p"
                    or (series.quality == "1080p" and min(dimensions) != 1080)):
                expected = "đúng 1080p" if series.quality == "1080p" else "chất lượng gốc khớp kích thước video"
                return False, "", f"File có sẵn chưa được xác nhận {expected}; app giữ nguyên và chưa tính tập này hoàn tất. Hãy chuyển file đó ra ngoài nếu muốn tải lại."
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            opened = os.fstat(stream.fileno())
            if _file_identity(opened) != _file_identity(before):
                raise ValueError("file replaced before hashing")
            while block := stream.read(1024 * 1024):
                if cancel is not None and cancel.is_set():
                    raise DownloadCancelled("Đã tạm dừng.")
                digest.update(block)
            after = os.fstat(stream.fileno())
            if (_file_identity(after) != _file_identity(opened)
                    or after.st_ctime_ns != opened.st_ctime_ns
                    or _file_identity(path.stat(follow_symlinks=False)) != _file_identity(opened)):
                raise ValueError("file changed while hashing")
        if cancel is not None and cancel.is_set():
            raise DownloadCancelled("Đã tạm dừng.")
        if digest.hexdigest() != metadata.get("sha256"):
            raise ValueError("file changed")
        if proof is not None:
            proof.update(version=1, size=opened.st_size, mtime_ns=opened.st_mtime_ns, source_id=source_id)
        return True, quality, ""
    except DownloadCancelled:
        raise
    except (OSError, ValueError, TypeError, AttributeError):
        return False, "", "File có sẵn chưa được xác minh hoặc đã bị sửa; app giữ nguyên, không ghi đè. Hãy chuyển file đó ra ngoài rồi tải lại tập thiếu."
    finally:
        if acquired:
            _verification_slots.release()


class DownloadQueue:
    def __init__(self, data_dir: Path, max_workers=10, *, max_episode_number: int | None = None):
        if max_episode_number is not None and (type(max_episode_number) is not int or max_episode_number < 1):
            raise ValueError("max_episode_number must be a positive integer or None")
        # An edition capability belongs to the running app, never the saved queue.
        self._max_episode_number = max_episode_number
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        configure_state_root(self.data_dir)
        self.path = self.data_dir / "download-queue.json"
        self._library = DownloadLibrary(self.data_dir)
        self._condition = threading.Condition(threading.RLock())
        self._resolve_lock = threading.Lock()
        # Prepared results belong only to already-dispatched workers in one run.
        # Never put signed media into the persisted task dictionary.
        self._source_results = {}
        self._source_wait_until = 0.0
        self._source_retry_until = 0.0  # UTC epoch deadline, persisted across app restarts.
        self._source_access_denied = False
        self._source_failures = 0
        self._empty_response_ids: set[str] = set()
        self._empty_response_candidates: dict[tuple[str, int], dict] = {}
        self._empty_response_requeues = deque()
        self._tasks: list[dict] = []
        self._summary_cache: dict[str, tuple] = {}
        self._snapshot_cache: tuple[dict, ...] = ()
        self._active: set[str] = set()
        self._task_cancels: dict[str, threading.Event] = {}
        self._network_events: dict[str, deque] = {}
        self._network_started: dict[str, float] = {}
        self._network_baselines: dict[tuple[str, int], int] = {}
        self._priority_next = True
        self._cancel = threading.Event()
        self._closed = False
        self._paused = False
        self._max_workers = 10
        self.load_error = ""
        self.persistence_error = ""
        self.set_workers(max_workers)
        self._load()
        # Old queues predate the shared-folder barrier. Backfill before the
        # manager starts; a failed write must prevent that task from running.
        for task in self._tasks:
            if task["state"] != "completed":
                folder = self._destination(task)
                if folder.exists():
                    try:
                        mark_pending(folder, task["id"])
                        task["cleanup_pending"] = True
                    except (OSError, ValueError) as exc:
                        task.update(state="failed", error=str(exc),
                                    status_text="Không tạo được dấu chờ dọn phim; chưa tiếp tục tải.")
        # Publish an initial lightweight view before workers can hold the queue
        # lock for a durable save. UI polling never waits for that disk work.
        self._refresh_snapshots_locked()
        self._manager = threading.Thread(target=self._loop, daemon=True, name="HongguoDownloadQueue")
        self._manager.start()

    @property
    def busy(self) -> bool:
        with self._condition:
            return bool(self._active) or (not self._paused and any(t["state"] == "waiting" for t in self._tasks))

    @property
    def paused(self) -> bool:
        # A boolean assignment is atomic; this display-only read must not make
        # Tk wait behind serialization or a worker's filesystem operation.
        return self._paused

    def can_probe_source(self) -> bool:
        """A source updater must respect the download provider's current stop."""
        with self._condition:
            return not (self._closed or self._source_access_denied
                        or self._source_retry_until > time.time()
                        or self._source_wait_until > time.monotonic())

    def probe_episode_id(self) -> str | None:
        """Choose a user's selected episode for a source health check, without I/O."""
        with self._condition:
            if not self.can_probe_source():
                return None
            tasks = list(reversed(self._tasks))
            for unfinished in (True, False):
                for task in tasks:
                    if unfinished and task.get("state") not in {"waiting", "running"}:
                        continue
                    episodes = task.get("series", {}).get("episodes", ())
                    for number in task.get("numbers", ()):
                        if not self._episode_allowed(number) or not 1 <= number <= len(episodes):
                            continue
                        if unfinished and task.get("episodes", {}).get(str(number), {}).get("state") == "completed":
                            continue
                        vid = episodes[number-1].get("video_id")
                        if isinstance(vid, str) and re.fullmatch(r"[1-9][0-9]{7,23}", vid):
                            return vid
        return None

    def _load(self):
        if not self.path.exists():
            return
        self._paused = True  # App restart never starts network downloads by itself.
        try:
            saved = json.loads(self.path.read_text(encoding="utf-8"))
            if saved.get("version") != 1 or not isinstance(saved.get("tasks"), list):
                raise ValueError()
            self._source_access_denied = saved.get("source_access_denied") is True
            source_retry_until = saved.get("source_retry_until", 0)
            now = time.time()
            if (isinstance(source_retry_until, (int, float)) and not isinstance(source_retry_until, bool)
                    and math.isfinite(source_retry_until) and now < source_retry_until <= now + 31 * 86400):
                self._source_retry_until = float(source_retry_until)
                self._source_wait_until = time.monotonic() + source_retry_until - now
            saved_workers = saved.get("max_workers")
            if isinstance(saved_workers, int) and not isinstance(saved_workers, bool) and 1 <= saved_workers <= 10:
                self._max_workers = saved_workers
            for record in saved["tasks"]:
                series = _restore_series(record["series"])
                selected = _numbers(series, record["numbers"])
                if not isinstance(record.get("id"), str) or not record.get("base"):
                    raise ValueError()
                record["base"] = str(Path(record["base"]).expanduser().resolve())
                record["numbers"] = selected
                record["individually_paused"] = record.get("individually_paused") is True
                record["retry_missing_only"] = record.get("retry_missing_only") is True
                record["cleanup_running"] = False
                # Retry cleanup independently after restart; never recreate a
                # barrier for a completed folder which was already cleaned/moved.
                record["cleanup_retry_at"] = 0
                record["cleanup_attempts"] = 0
                record["priority"] = record.get("priority") is True and not any(t.get("priority") for t in self._tasks)
                if record.get("target_folder"):
                    record["target_folder"] = self._validate_target(record["base"], record["target_folder"], existing=False)
                if record.get("allocated_folder"):
                    if record.get("target_folder"):
                        raise ValueError("conflicting destinations")
                    record["allocated_folder"] = self._validate_allocated(record["base"], record["allocated_folder"])
                # History retry only uses files verified in this running app.
                record["history_pending"] = []
                record["episodes"] = {str(n): dict(record.get("episodes", {}).get(str(n), self._new_episode(n))) for n in selected}
                for episode in record["episodes"].values():
                    retry_at = episode.get("retry_at", 0)
                    if (not isinstance(retry_at, (int, float)) or isinstance(retry_at, bool)
                            or not math.isfinite(retry_at) or not now < retry_at <= now + 31 * 86400):
                        episode["retry_at"] = 0
                    if episode.get("state") != "completed":
                        episode["state"] = "paused"
                    episode["stage"] = "completed" if episode["state"] == "completed" else "paused"
                if record.get("state") not in ("completed", "failed"):
                    record["state"] = "paused"
                record["status_text"] = "Đã khôi phục; bấm Bắt đầu để tiếp tục." if record["state"] == "paused" else record.get("status_text", "")
                self._apply_episode_limit(record)
                self._tasks.append(record)
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            self._tasks = []
            self.load_error = "Không đọc được hàng đợi đã lưu; file gốc được giữ lại."

    @staticmethod
    def _new_episode(number):
        return {"number": number, "state": "waiting", "error": "", "path": "", "quality": "",
                "downloaded_bytes": 0, "total_bytes": 0, "fraction": 0.0, "stage": "waiting"}

    def _episode_allowed(self, number):
        return self._max_episode_number is None or number <= self._max_episode_number

    @staticmethod
    def _unavailable_episode(row):
        row.pop("completion_stamp", None)
        row.update(state="failed", stage="failed", error=UNAVAILABLE_EPISODE_MESSAGE,
                   fraction=0.0, downloaded_bytes=0, total_bytes=0, quality="",
                   retry_at=0, source_attempts=0, episode_attempts=0, source_code="", source_wide_wait=False)

    def _apply_episode_limit(self, task):
        if self._max_episode_number is None:
            return
        blocked = [number for number in task["numbers"] if not self._episode_allowed(number)]
        for number in blocked:
            self._unavailable_episode(task["episodes"][str(number)])
        if blocked and (len(blocked) == len(task["numbers"]) or task["state"] == "completed"):
            task.update(state="failed", error=UNAVAILABLE_EPISODE_MESSAGE,
                        status_text=UNAVAILABLE_EPISODE_MESSAGE)

    @staticmethod
    def _validate_target(base, target, *, existing=True):
        candidate = Path(target)
        parent = Path(base).expanduser().resolve()
        if not candidate.is_absolute():
            raise ValueError("Thư mục phim phải là đường dẫn tuyệt đối.")
        resolved = candidate.resolve()
        if resolved.parent != parent or (existing and not resolved.is_dir()):
            raise ValueError("Chọn thư mục phim có sẵn nằm ngay trong thư mục tải.")
        return str(resolved)

    @staticmethod
    def _destination(task):
        return Path(task.get("target_folder") or task.get("allocated_folder")
                    or Path(task["base"]) / safe_filename(task["series"]["title"]))

    @staticmethod
    def _validate_allocated(base, target):
        candidate = Path(target)
        parent = Path(base).expanduser().resolve()
        if (not candidate.is_absolute() or candidate.is_symlink() or candidate.is_junction()
                or candidate.resolve().parent != parent or (candidate.exists() and not candidate.is_dir())):
            raise ValueError("Thư mục được đánh số phải nằm ngay trong thư mục tải và không được là liên kết.")
        return str(candidate.resolve())

    def _save(self):
        try:
            if self.load_error and self.path.exists():
                backup = self.path.with_name("download-queue.unreadable-" + uuid.uuid4().hex[:8] + ".json")
                self.path.rename(backup)
                self.load_error = ""
            stage = self.path.with_name(self.path.name + ".tmp")
            stage.write_text(json.dumps({"version": 1, "max_workers": self._max_workers,
                                        "source_retry_until": self._source_retry_until,
                                        "source_access_denied": self._source_access_denied, "tasks": self._tasks},
                                        ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
            os.replace(stage, self.path)
            self.persistence_error = ""
            return True
        except OSError:
            # Keep the manager alive and the old JSON intact. In-memory jobs can
            # still be paused/inspected; the UI displays this persistence warning.
            self.persistence_error = "Không lưu được hàng đợi vào ổ đĩa; trạng thái hiện tại chỉ còn trong app. Kiểm tra dung lượng/quyền ghi trước khi đóng app."
            return False
        finally:
            # Mutating APIs publish their result before releasing the lock, so
            # a busy worker cannot hide a newly added card or a save warning.
            self._refresh_snapshots_locked()

    def _find(self, identifier):
        for task in self._tasks:
            if task["id"] == identifier:
                return task
        raise KeyError("Không tìm thấy phim trong hàng đợi.")

    def _same_folder(self, task):
        key = os.path.normcase(str(self._destination(task)))
        return [other for other in self._tasks
                if os.path.normcase(str(self._destination(other))) == key]

    def _assert_cleanup_idle(self, folder):
        key = os.path.normcase(str(folder))
        if any(other.get("cleanup_running") and os.path.normcase(str(self._destination(other))) == key
               for other in self._tasks):
            raise ValueError("Thư mục đang dọn file phụ; chờ dọn xong trước khi thay đổi lượt tải.")

    def add(self, series: Series, base: Path, numbers: list[int], *, target_folder=None) -> str:
        series = replace(series, quality="prefer1080", note=Series.__dataclass_fields__["note"].default)
        selected = _numbers(series, numbers)
        _restore_series(asdict(series))
        base = str(Path(base).expanduser().resolve())
        target = self._validate_target(base, target_folder) if target_folder is not None else None
        with self._condition:
            if self._closed:
                raise RuntimeError("Hàng đợi đã đóng.")
            if target is not None:
                self._assert_cleanup_idle(target)
            for task in self._tasks:
                if (task["series"]["series_id"] == series.series_id and task["base"] == base
                        and task["numbers"] == selected and task.get("target_folder") == target
                        and task["state"] != "completed"):
                    mark_pending(self._destination(task), task["id"])
                    task["cleanup_pending"] = True
                    return task["id"]
            identifier = uuid.uuid4().hex
            allocated, serial, run_id = None, "", ""
            if target is None:
                reservation = self._library.reserve(series, Path(base), request_id=identifier)
                allocated = self._validate_allocated(base, reservation["folder"])
                serial, run_id = str(reservation["serial"]), str(reservation.get("run_id", ""))
                if not re.fullmatch(r"[1-9]\d*\.[1-9]\d*(?:-[2-9]\d*|-1\d+)?", serial):
                    raise ValueError("Số thư mục phim không hợp lệ.")
            task = {"id": identifier, "series": asdict(series), "base": base, "numbers": selected,
                    "state": "paused" if self._paused else "waiting", "error": "",
                    "individually_paused": False, "priority": False, "target_folder": target,
                    "allocated_folder": allocated, "serial": serial, "run_id": run_id,
                    "history_pending": [], "history_error": "", "cleanup_pending": True,
                    "status_text": "Đang chờ tải.", "episodes": {str(n): self._new_episode(n) for n in selected}}
            self._apply_episode_limit(task)
            self._assert_cleanup_idle(self._destination(task))
            mark_pending(self._destination(task), identifier)
            self._tasks.append(task)
            self._save()
            self._condition.notify_all()
            return identifier

    def start(self):
        with self._condition:
            if self._closed:
                return
            self._paused = False
            for task in self._tasks:
                if task["state"] == "paused" and task["id"] not in self._active and not task.get("individually_paused"):
                    task["state"] = "waiting"
                    task["status_text"] = "Đang chờ tải."
            self._save()
            self._condition.notify_all()

    def pause(self):
        with self._condition:
            self._paused = True
            self._empty_response_ids.clear()
            self._empty_response_candidates.clear()
            self._empty_response_requeues.clear()
            self._cancel.set()
            for cancel in self._task_cancels.values():
                cancel.set()
            for task in self._tasks:
                if task["state"] in ("waiting", "running"):
                    task["state"] = "paused"
                    task["status_text"] = "Đang tạm dừng…" if task["id"] in self._active else "Đã tạm dừng."
            self._save()
            self._condition.notify_all()

    def pause_task(self, task_id: str):
        with self._condition:
            task = self._find(task_id)
            if task["state"] in ("completed", "failed"):
                return
            task.update(individually_paused=True, state="paused", status_text="Đã tạm dừng riêng phim này.")
            if task_id in self._task_cancels:
                self._task_cancels[task_id].set()
            self._save()
            self._condition.notify_all()

    def resume_task(self, task_id: str):
        with self._condition:
            task = self._find(task_id)
            if self._closed:
                return
            task["individually_paused"] = False
            if task["state"] == "paused" and task_id not in self._active:
                task.update(state="paused" if self._paused else "waiting", status_text="Đang chờ tiếp tục tải.")
            self._save()
            self._condition.notify_all()

    def prioritize_task(self, task_id: str):
        with self._condition:
            self._find(task_id)
            for task in self._tasks:
                task["priority"] = task["id"] == task_id
            self._priority_next = True
            self._save()
            self._condition.notify_all()

    def set_workers(self, n: int):
        if not isinstance(n, int) or isinstance(n, bool) or not 1 <= n <= 10:
            raise ValueError("Số tập tải song song phải từ 1 đến 10.")
        with self._condition:
            self._max_workers = n

    def retry_missing(self, task_id: str):
        with self._condition:
            task = self._find(task_id)
            if task_id in self._active:
                raise ValueError("Hãy tạm dừng và chờ phim đang tải dừng hẳn trước khi tải lại tập thiếu.")
            self._assert_cleanup_idle(self._destination(task))
            mark_pending(self._destination(task), task_id)
            task["retry_missing_only"] = True
            task["retry_catalogue_key"] = _catalogue_key(_restore_series(task["series"]))
            task["reused_completed"] = 0
            task["cleanup_pending"] = True
            task.update(cleanup_error="", cleanup_retry_at=0, cleanup_attempts=0)
            task["state"] = "paused" if self._paused or task.get("individually_paused") else "waiting"
            task["error"] = ""
            task["status_text"] = "Sẽ đối chiếu tập đã hoàn tất và chỉ tải tập thiếu; file thay đổi sẽ được kiểm tra kỹ."
            for row in task["episodes"].values():
                if row.get("state") == "completed":
                    continue
                # Unknown/failed/partial episodes still require the ordinary
                # verifier; completed rows retain their original evidence.
                row.update(state="waiting", error="", fraction=0.0, retry_at=0, source_attempts=0, episode_attempts=0)
            self._apply_episode_limit(task)
            self._save()
            self._condition.notify_all()

    def retry_cleanup(self, task_id: str):
        """Schedule only local auxiliary cleanup; never resolve/download media."""
        with self._condition:
            task = self._find(task_id)
            if self._closed:
                raise ValueError("Hàng đợi đã đóng.")
            if task["state"] != "completed" or task_id in self._active:
                raise ValueError("Chỉ dọn file phụ khi lượt tải đã hoàn tất và dừng hẳn.")
            self._assert_cleanup_idle(self._destination(task))
            task.update(cleanup_pending=True, cleanup_error="", cleanup_retry_at=0,
                        cleanup_attempts=0, status_text="Đã tải đủ; đang chờ dọn lại file phụ…")
            self._save()
            self._condition.notify_all()

    def remove(self, task_id: str):
        with self._condition:
            if task_id in self._active:
                raise ValueError("Phim đang tải; hãy tạm dừng và chờ dừng hẳn trước khi bỏ khỏi hàng đợi.")
            task = self._find(task_id)
            self._tasks.remove(task)
            self._network_events.pop(task_id, None)
            self._network_started.pop(task_id, None)
            self._save()

    def _summary(self, task):
        records = list(task["episodes"].values())
        complete = sum(row["state"] == "completed" for row in records)
        failed = sum(row["state"] == "failed" for row in records)
        progress = sum(1.0 if row["state"] == "completed" else min(0.99, row.get("fraction", 0.0)) for row in records)
        series = task["series"]
        now = time.monotonic()
        running = [row for row in records if row["state"] == "running"]
        downloads = sum(row.get("stage") == "download" for row in running)
        validations = sum(row.get("stage") == "validation" for row in running)
        conversions = sum(row.get("stage") == "conversion" for row in running)
        conversion_waits = sum(row.get("stage") == "conversion_wait" for row in running)
        sources = sum(row.get("stage") == "source" for row in running)
        pending_source_retries = sum(row["state"] == "waiting" and row.get("stage") == "source_wait"
                                     and bool(row.get("source_code") or row.get("error")) for row in records)
        wall_now = time.time()
        # An expired retry remains queued, but no longer means the source is
        # cooling down. Other episodes can be downloading normally meanwhile.
        source_wait = task["state"] not in ("paused", "completed", "failed") and (
            self._source_wait_until > now or any(
                row["state"] == "running" and row.get("stage") == "source_wait"
                or row.get("retry_at", 0) > wall_now for row in records if row["state"] in ("waiting", "running")))
        events = self._network_events.get(task["id"], deque())
        while events and events[0][0] < now - 8:
            events.popleft()
        speed = (sum(count for _, count in events) / max(0.25, min(8, now - self._network_started.get(task["id"], now)))
                 if downloads and task["state"] == "running" and events else 0.0)
        remaining = [row for row in records if row["state"] != "completed"]
        remaining_bytes = (sum(max(0, row.get("total_bytes", 0) - row.get("downloaded_bytes", 0)) for row in remaining)
                           if all(row.get("total_bytes", 0) > 0 for row in remaining) else None)
        eta = (remaining_bytes / speed if remaining_bytes is not None and remaining_bytes > 0
               and speed > 0 and not source_wait and not pending_source_retries and not failed and not validations
               and not conversions and not conversion_waits else None)
        stage = ("cleanup" if task.get("cleanup_running") else
                 task["state"] if task["state"] in ("paused", "completed", "failed") else
                 "download" if downloads else "conversion" if conversions else "conversion_wait" if conversion_waits else
                 "validation" if validations or task.get("stage") == "validation" else
                 "source" if sources else "source_wait" if source_wait else
                 "preparing" if task.get("stage") == "preparing" else "waiting")
        status_text = task.get("status_text", "")
        if task["state"] == "running" and task.get("verification_incomplete"):
            checked = f"{task.get('verification_checked', 0)}/{task.get('verification_total', 0)}"
            status_text = ((f"Kiểm tra kỹ {checked} tập thay đổi hoặc chưa xác nhận. " if task.get("retry_missing_only") else
                            f"Đang kiểm tra {checked} tập đã có. ") + status_text)
        numbers = task["numbers"]
        selection = (f"Toàn bộ 1–{series['episode_count']}" if len(numbers) == series["episode_count"] else
                     f"Phạm vi {numbers[0]}–{numbers[-1]}" if numbers and len(numbers) == numbers[-1]-numbers[0]+1 else
                     f"Đã chọn {len(numbers)} tập")
        return {"id": task["id"], "title": series["title"], "series_id": series["series_id"],
                "episode_count": series["episode_count"], "selected_count": len(task["numbers"]),
                "selection_text": selection, "reused_completed": task.get("reused_completed", 0),
                "completed": complete, "failed": failed, "state": task["state"],
                "cleanup_pending": bool(task.get("cleanup_pending")),
                "cleanup_running": bool(task.get("cleanup_running")),
                "cleanup_error": task.get("cleanup_error", ""),
                "cleanup_done": task.get("cleanup_done", 0),
                "cleanup_total": task.get("cleanup_total", 0),
                "progress": round(100 * progress / max(1, len(records)), 2),
                "destination": str(self._destination(task)),
                "serial": task.get("serial", ""),
                "individually_paused": task.get("individually_paused", False), "priority": task.get("priority", False),
                "speed_bps": speed, "active_downloads": downloads, "active_validations": validations,
                "active_conversions": conversions, "waiting_conversions": conversion_waits,
                "active_source_requests": sources, "source_wait": source_wait, "stage": stage,
                "pending_source_retries": pending_source_retries,
                "eta_seconds": eta, "remaining_bytes": remaining_bytes,
                "cover_url": series.get("cover_url", ""),
                "error": "\n".join(value for value in (task.get("error", ""), task.get("history_error", ""), self.persistence_error) if value),
                "status_text": status_text,
                "downloaded_bytes": sum(row.get("downloaded_bytes", 0) for row in records),
                "total_bytes": sum(row.get("total_bytes", 0) for row in records)}

    def _refresh_snapshots_locked(self):
        """Reuse quiet cards; rebuild live metrics at most every display tick.

        Cache keys contain only scalar task/catalogue fields. Episode rows can
        change while a task is active, so those summaries expire quickly; quiet
        completed/failed/paused tasks are reused until their state changes.
        No filesystem reads or episode copies are needed for a cache hit.
        """
        now = time.monotonic()
        summaries = []
        identifiers = set()
        for task in self._tasks:
            identifier = task["id"]
            identifiers.add(identifier)
            series = task["series"]
            live = identifier in self._active or task["state"] in ("waiting", "running")
            key = (live, id(task["episodes"]), len(task["episodes"]), len(task["numbers"]),
                   tuple(task.get(field) for field in (
                       "state", "stage", "error", "history_error", "status_text", "serial", "base",
                       "target_folder", "allocated_folder", "individually_paused", "priority",
                       "verification_incomplete", "verification_checked", "verification_total", "reused_completed",
                       "cleanup_pending", "cleanup_running", "cleanup_error", "cleanup_done", "cleanup_total")),
                   series["series_id"], series["title"], series["episode_count"], series.get("cover_url", ""),
                   self.persistence_error)
            cached = self._summary_cache.get(identifier)
            if cached is None or cached[0] != key or (live and now >= cached[1]):
                summary = self._summary(task)
                cached = (key, now + SUMMARY_INTERVAL, summary)
                self._summary_cache[identifier] = cached
            summaries.append(cached[2])
        for identifier in self._summary_cache.keys() - identifiers:
            del self._summary_cache[identifier]
        self._snapshot_cache = tuple(summaries)

    def snapshots(self) -> list[dict]:
        # Use the previous published view during a save instead of freezing Tk.
        # Each caller gets its own scalar-only dictionaries, never mutable task
        # or episode records. A later poll picks up any intervening changes.
        if self._condition.acquire(blocking=False):
            try:
                self._refresh_snapshots_locked()
            finally:
                self._condition.release()
        return [dict(summary) for summary in self._snapshot_cache]

    def details(self, task_id: str) -> dict:
        with self._condition:
            task = self._find(task_id)
            return dict(self._summary(task), numbers=list(task["numbers"]),
                        episodes=[dict(task["episodes"][str(n)]) for n in task["numbers"]])

    def _loop(self):
        # Preparation is separate so checking a large existing film never blocks
        # another film. All movies share one bounded transfer pool.
        contexts, preparing, active, verifying, cleanups = {}, {}, {}, {}, {}
        rotation = deque()
        verification_rotation = deque()
        occupied = set()
        verification_saved_at = time.monotonic()
        with ThreadPoolExecutor(max_workers=3, thread_name_prefix="HongguoPrepare") as prep_pool, \
             ThreadPoolExecutor(max_workers=VERIFY_WORKERS, thread_name_prefix="HongguoVerify") as verify_pool, \
             ThreadPoolExecutor(max_workers=TRANSFER_WORKERS, thread_name_prefix="HongguoEpisode") as pool:
            while True:
                with self._condition:
                    for future in [f for f in cleanups if f.done()]:
                        identifier = cleanups.pop(future)
                        task = self._find(identifier)
                        self._active.discard(identifier)
                        task["cleanup_running"] = False
                        try:
                            report = future.result()
                        except Exception as exc:
                            report = {"errors": [str(exc) or type(exc).__name__]}
                        if self._save():
                            self._finish_cleanup_marker(task, report)
                        else:
                            # A completed row must be durable before removing
                            # the last merge barrier, just like normal finish.
                            self._defer_cleanup(task, self.persistence_error)
                            self._refresh_snapshots_locked()
                    for future in [f for f in preparing if f.done()]:
                        identifier = preparing.pop(future)
                        ctx = contexts[identifier]
                        ctx["preparing"] = False
                        try:
                            ctx["series"], ctx["folder"], numbers, existing, retained = future.result()
                            ctx["pending"] = deque(numbers)
                            ctx["verify_pending"] = deque(existing)
                            ctx["retained_numbers"] = retained
                        except DownloadCancelled:
                            pass
                        except Exception as exc:
                            if ctx["cancel"].is_set():
                                continue
                            ctx["failure"] = str(exc)
                            ctx["task"]["reused_completed"] = 0
                            for row in ctx["task"]["episodes"].values():
                                # No inventory result was accepted. A previous
                                # completion cannot certify the file is still
                                # present after a failed folder preparation.
                                row.update(state="failed", stage="failed", fraction=0.0, error=str(exc))
                    verification_changed = False
                    for future in [f for f in verifying if f.done()]:
                        identifier, number, key = verifying.pop(future)
                        occupied.discard(key)
                        ctx = contexts[identifier]
                        ctx["verify_active"] -= 1
                        task, row = ctx["task"], ctx["task"]["episodes"][str(number)]
                        verification_changed = True
                        try:
                            valid, quality, error, proof = future.result()
                        except (DownloadCancelled, CancelledError):
                            row.update(state="paused", stage="paused")
                            continue
                        except Exception as exc:
                            valid, quality, error, proof = False, "", str(exc), {}
                        task["verification_checked"] += 1
                        if valid:
                            row.update(state="completed", stage="completed", quality=quality, error="", fraction=1.0,
                                       downloaded_bytes=proof["size"], total_bytes=proof["size"], completion_stamp=proof)
                            task["history_pending"] = sorted(set(task.get("history_pending", [])) | {number})
                        elif ctx["cancel"].is_set():
                            row.update(state="paused", stage="paused")
                        elif error:
                            row.update(state="failed", stage="failed", error=error, fraction=0.0)
                        else:
                            # A file removed before hashing is genuinely absent;
                            # the ordinary worker will recheck it before HTTP.
                            row.update(state="waiting", stage="waiting", error="", fraction=0.0)
                            ctx["pending"].append(number)
                        if not ctx["verify_pending"] and not ctx["verify_active"]:
                            task.update(verification_incomplete=False, stage="waiting")
                    # Progress is immediately visible from memory. Avoid
                    # rewriting a large queue JSON for every four hash results;
                    # pause/close/terminal paths already force their own save.
                    if verification_changed and time.monotonic() - verification_saved_at >= 2.0:
                        self._save()
                        verification_saved_at = time.monotonic()
                    for future in [f for f in active if f.done()]:
                        identifier, number, key = active.pop(future)
                        occupied.discard(key)
                        ctx = contexts[identifier]
                        ctx["active"] -= 1
                        try:
                            future.result()
                        except Exception as exc:
                            ctx["task"]["episodes"][str(number)].update(
                                state="paused" if ctx["cancel"].is_set() else "failed", error="" if ctx["cancel"].is_set() else str(exc))
                        row = ctx["task"]["episodes"][str(number)]
                        if row["state"] == "waiting":
                            # A sustained empty-model outage may include an
                            # unavailable individual episode. Rotate that probe
                            # so a later healthy episode can prove recovery.
                            if row.get("source_wide_wait") and row.get("source_code") != "EMPTY_RESPONSE":
                                ctx["pending"].appendleft(number)
                            else:
                                ctx["pending"].append(number)
                    # An outage can be proven after an early EMPTY already
                    # exhausted its saved episode budget. Recover only that
                    # exact attempt, including an already-drained context.
                    while self._empty_response_requeues:
                        candidate = self._empty_response_requeues.popleft()
                        if not self._empty_candidate_current(candidate):
                            continue
                        task, row, number = candidate["task"], candidate["row"], candidate["number"]
                        identifier = task["id"]
                        ctx = contexts.get(identifier)
                        if ctx is None:
                            ctx = candidate.get("context")
                            if ctx is None or task["state"] != "failed":
                                continue
                            # Reusing the exact prepared context avoids retrying
                            # unrelated failed rows or revalidating saved files.
                            contexts[identifier] = ctx
                            rotation.append(identifier)
                            verification_rotation.append(identifier)
                            self._active.add(identifier)
                            self._task_cancels[identifier] = ctx["cancel"]
                            ctx.pop("history_retry", None)
                            task.update(state="running", stage="source_wait",
                                        status_text="Nguồn đang chờ hồi phục; sẽ tự thử lại các tập bị ảnh hưởng.")
                        if row["state"] not in ("failed", "waiting", "running"):
                            continue
                        row.update(state="waiting", stage="source_wait")
                        key = (ctx["destination_key"], number)
                        if key not in occupied and number not in ctx["pending"]:
                            ctx["pending"].append(number)
                        self._save()
                    for identifier, ctx in list(contexts.items()):
                        if (not ctx["preparing"] and not ctx["active"] and not ctx["verify_active"]
                                and (not ctx["verify_pending"] or ctx["cancel"].is_set())
                                and (not ctx["pending"] or ctx["cancel"].is_set())):
                            if ctx["task"].get("history_pending") and not ctx.get("history_retry"):
                                ctx["history_retry"] = prep_pool.submit(self._record_verified_history,
                                    ctx["task"], ctx.get("series") or _restore_series(ctx["task"]["series"]),
                                    ctx.get("folder") or self._destination(ctx["task"]),
                                    list(ctx["task"]["history_pending"]))
                                continue
                            history_retry = ctx.get("history_retry")
                            if history_retry is not None and not history_retry.done():
                                continue
                            complete = all(row["state"] == "completed" for row in ctx["task"]["episodes"].values())
                            if complete and ctx.get("folder") is not None and not ctx.get("cleanup"):
                                paths = [ctx["folder"] / f"{n:02d}.mp4" for n in ctx["task"]["numbers"]]
                                retained = {ctx["folder"] / f"{n:02d}.mp4":
                                    f"hongguo:{ctx['series'].series_id}:{ctx['series'].episodes[n-1].video_id}:"
                                    f"{ctx['task']['episodes'][str(n)]['quality']}"
                                    for n in ctx.get("retained_numbers", ())}
                                ctx["cleanup"] = prep_pool.submit(self._cleanup_task_folder, ctx["task"],
                                                                  ctx["folder"], paths, retained)
                                ctx["task"]["status_text"] = "Đã tải đủ; đang dọn file phụ và lưu thông tin tải tiếp…"
                                ctx["task"]["stage"] = "cleanup"
                                ctx["task"]["cleanup_running"] = True
                                ctx["task"].update(cleanup_done=0, cleanup_total=len(paths))
                                continue
                            cleanup = ctx.get("cleanup")
                            if cleanup is not None and not cleanup.done():
                                continue
                            self._finish_task(ctx["task"], ctx.get("failure", ""), ctx["cancel"])
                            ctx["task"]["cleanup_running"] = False
                            report = None
                            if cleanup is not None:
                                try:
                                    report = cleanup.result()
                                    if report.get("skipped") or report.get("errors") or report.get("artifacts_remain"):
                                        ctx["task"]["status_text"] += " Một số file phụ đang bận hoặc chưa dọn được; video đã lưu đủ."
                                    else:
                                        ctx["task"]["status_text"] += " Đã dọn file phụ."
                                except Exception as exc:
                                    report = {"errors": [str(exc) or type(exc).__name__]}
                                    ctx["task"]["status_text"] += " Chưa dọn được file phụ; video đã lưu đủ."
                            # Keep at most the current unconfirmed EMPTY
                            # streak's drained contexts, not a second task queue.
                            for candidate in self._empty_response_candidates.values():
                                if candidate["task"] is ctx["task"] and candidate["cancel"] is ctx["cancel"]:
                                    candidate["context"] = ctx
                            contexts.pop(identifier)
                            for key in list(self._source_results):
                                if key[:2] == (identifier, ctx["cancel"]):
                                    self._source_results.pop(key, None)
                            rotation.remove(identifier)
                            verification_rotation.remove(identifier)
                            self._active.discard(identifier)
                            self._task_cancels.pop(identifier, None)
                            if self._save():
                                self._finish_cleanup_marker(ctx["task"], report)
                    if self._closed and not contexts and not cleanups:
                        return
                    # Cleanup is local work and can run while downloads are
                    # paused. One worker/backoff avoids retry storms on SMB or
                    # unknown files; same-folder downloading always takes priority.
                    if not self._closed and not cleanups:
                        for task in self._tasks:
                            if (task["state"] != "completed" or not task.get("cleanup_pending")
                                    or task["id"] in self._active
                                    or task.get("cleanup_retry_at", 0) > time.time()):
                                continue
                            if any(other["state"] != "completed" or other["id"] in self._active
                                   for other in self._same_folder(task)):
                                self._defer_cleanup(task, "Còn lượt tải khác trong cùng thư mục chưa hoàn tất; chưa dọn chung.")
                                self._save()
                                continue
                            task.update(cleanup_running=True, cleanup_done=0, cleanup_total=len(task["numbers"]),
                                        status_text="Đã tải đủ; đang dọn lại file phụ…")
                            self._active.add(task["id"])
                            future = prep_pool.submit(self._cleanup_only, task)
                            cleanups[future] = task["id"]
                            future.add_done_callback(self._wake_manager)
                            self._save()
                            break
                    if not contexts and self._cancel.is_set() and not self._paused and not self._closed:
                        self._cancel = threading.Event()
                    if not self._paused and not self._closed and not self._cancel.is_set():
                        preparing_destinations = {contexts[key]["destination_key"] for key in preparing.values()}
                        for task in sorted(self._tasks, key=lambda item: not item.get("priority", False)):
                            if len(preparing) >= 3:
                                break
                            if task["state"] != "waiting" or task["id"] in contexts or task.get("individually_paused"):
                                continue
                            destination_key = os.path.normcase(str(self._destination(task).resolve()))
                            if destination_key in preparing_destinations:
                                continue
                            identifier = task["id"]
                            task_cancel = threading.Event()
                            self._task_cancels[identifier] = task_cancel
                            contexts[identifier] = {"task":task, "pending":deque(), "active":0, "preparing":True,
                                                    "verify_pending":deque(), "verify_active":0,
                                                    "destination_key":destination_key, "cancel":task_cancel,
                                                    "retry_turn":False}
                            preparing_destinations.add(destination_key)
                            rotation.append(identifier)
                            verification_rotation.append(identifier)
                            self._active.add(identifier)
                            task.update(state="running", stage="preparing", error="", status_text="Đang kiểm tra tập đã có và chuẩn bị phim…")
                            preparing[prep_pool.submit(self._prepare_task, task, task_cancel)] = identifier
                            self._save()
                        # Bounded globally, with round-robin submissions across
                        # movies. Never enqueue an entire thousand-episode film.
                        while len(verifying) < VERIFY_WORKERS:
                            chosen = None
                            for _ in range(len(verification_rotation)):
                                identifier = verification_rotation[0]
                                verification_rotation.rotate(-1)
                                ctx = contexts[identifier]
                                if (ctx["preparing"] or ctx["cancel"].is_set()
                                        or ctx["task"].get("individually_paused")):
                                    continue
                                for _ in range(len(ctx["verify_pending"])):
                                    number = ctx["verify_pending"].popleft()
                                    key = (ctx["destination_key"], number)
                                    if key not in occupied:
                                        chosen = identifier, number, key
                                        break
                                    ctx["verify_pending"].append(number)
                                if chosen:
                                    break
                            if chosen is None:
                                break
                            identifier, number, key = chosen
                            ctx = contexts[identifier]
                            row = ctx["task"]["episodes"][str(number)]
                            row.update(state="running", stage="validation", error="")
                            ctx["verify_active"] += 1
                            occupied.add(key)
                            future = verify_pool.submit(self._verify_existing, ctx["series"], number,
                                ctx["folder"], row.get("quality", ""), ctx["cancel"])
                            verifying[future] = chosen
                            future.add_done_callback(self._wake_manager)
                        # Round robin across eligible films. Retry waits consume
                        # no transfer slot; one film cannot monopolize all slots.
                        while len(active) < TRANSFER_WORKERS and time.monotonic() >= self._source_wait_until:
                            now = time.time()
                            ready = [key for key in rotation if not contexts[key]["preparing"]
                                     and not contexts[key]["cancel"].is_set() and not contexts[key]["task"].get("individually_paused")
                                     and any(contexts[key]["task"]["episodes"][str(n)].get("retry_at", 0) <= now
                                             for n in contexts[key]["pending"])]
                            if not ready:
                                break
                            quota = min(self._max_workers, max(1, math.ceil(TRANSFER_WORKERS / len(ready))))
                            selected = None
                            priority = next((key for key in ready if contexts[key]["task"].get("priority")), None) if self._priority_next else None
                            used_bonus = False
                            for turn in range(len(rotation) + bool(priority)):
                                bonus = bool(priority) and turn == 0
                                identifier = priority if bonus else rotation[0]
                                if not bonus:
                                    rotation.rotate(-1)
                                ctx = contexts[identifier]
                                if identifier not in ready or ctx["active"] >= quota:
                                    continue
                                pending = _next_pending_episode(ctx, occupied, now)
                                if pending is not None:
                                    number, key = pending
                                    selected = (identifier, number, key)
                                    used_bonus = bonus
                                if selected:
                                    break
                            if selected is None:
                                break
                            identifier, number, key = selected
                            # At most one priority bonus between ordinary round-robin
                            # turns; every other eligible film keeps making progress.
                            self._priority_next = not used_bonus
                            ctx = contexts[identifier]
                            ctx["active"] += 1
                            occupied.add(key)
                            row = ctx["task"]["episodes"][str(number)]
                            row["state"] = "running"
                            active[pool.submit(self._run_episode, ctx["task"], ctx["series"], number,
                                               ctx["folder"], ctx["cancel"])] = selected
                    # With no live context every state transition that can
                    # start work notifies this condition. Completed/paused
                    # libraries therefore need no 20-Hz background polling.
                    idle = not contexts and (self._paused or self._closed or not any(
                        task["state"] == "waiting" and not task.get("individually_paused")
                        for task in self._tasks))
                    retry_times = [task.get("cleanup_retry_at", 0) for task in self._tasks
                                   if task["state"] == "completed" and task.get("cleanup_pending")
                                   and task["id"] not in self._active] if not self._closed and not cleanups else []
                    timeout = (max(0.05, min(retry_times) - time.time()) if retry_times else None) if idle else 0.05
                    self._condition.wait(timeout=timeout)

    def _wake_manager(self, _future):
        with self._condition:
            self._condition.notify_all()

    def _finish_task(self, task, failure, cancel):
        self._apply_episode_limit(task)
        rows = list(task["episodes"].values())
        if failure:
            task.update(state="failed", error=failure,
                        status_text="Không chuẩn bị/kiểm tra được phim; xem lỗi rồi bấm Tải lại tập thiếu.")
        elif all(row["state"] == "completed" for row in rows):
            task.update(state="completed", error="", status_text=f"Đã tải đủ {len(rows)} tập đã chọn.")
        elif cancel.is_set():
            for row in rows:
                if row["state"] in ("waiting", "running"):
                    row.update(state="paused", stage="paused")
            task.update(state="paused" if self._paused or self._closed or task.get("individually_paused") else "waiting",
                        status_text="Đã tạm dừng; các file hoàn tất được giữ lại.")
        else:
            missing = sum(row["state"] != "completed" for row in rows)
            first_error = next((row.get("error", "") for row in rows if row.get("error")), "")
            task.update(state="failed", error=first_error,
                        status_text=f"Còn {missing} tập chưa xong; bấm Tải lại tập thiếu.")

    @staticmethod
    def _cleanup_folder(folder, paths, retained_paths=(), *, progress=None):
        options = {"progress": progress} if progress is not None else {}
        if retained_paths:
            options["retained_paths"] = retained_paths
        report = cleanup_completed(folder, paths, **options)
        # This scan can involve SMB: run in the preparation pool, not while
        # holding the queue condition or on the UI thread.
        report["artifacts_remain"] = has_cleanup_artifacts(folder)
        # A successfully listed folder with no marker is already unblocked.
        # Do not recreate it just to finish an obsolete in-memory claim.
        with os.scandir(folder) as entries:
            report["pending_absent"] = not any(entry.name.lower() == PENDING_NAME for entry in entries)
        return report

    def _cleanup_task_folder(self, task, folder, paths, retained_paths=()):
        def progress(done, total):
            # Cleanup workers report only lightweight in-memory progress. The
            # terminal path persists once before removing the merge barrier.
            with self._condition:
                task.update(cleanup_done=done, cleanup_total=total)
        if retained_paths:
            return self._cleanup_folder(folder, paths, retained_paths, progress=progress)
        return self._cleanup_folder(folder, paths, progress=progress)

    def _cleanup_only(self, task):
        """Reuse prior completed evidence, never rehash unrelated clean MP4s."""
        folder = self._destination(task)
        try:
            info = folder.stat(follow_symlinks=False)
        except FileNotFoundError:
            # exists() alone cannot distinguish an unavailable share. Only a
            # successful parent listing proves the old name is no longer there.
            with os.scandir(folder.parent) as entries:
                if any(os.path.normcase(entry.name) == os.path.normcase(folder.name) for entry in entries):
                    raise OSError("Thư mục phim chưa truy cập được; sẽ thử dọn lại.")
            return {"errors": [], "skipped": 0, "artifacts_remain": False, "folder_missing": True}
        if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise OSError("Thư mục phim không hợp lệ hoặc là liên kết; giữ nguyên file phụ.")
        series = _restore_series(task["series"])
        needed = {f"{number:02d}.mp4": number for number in task["numbers"]}
        inventory, pending_present = {}, False
        with os.scandir(folder) as entries:
            for entry in entries:
                pending_present = pending_present or entry.name.lower() == PENDING_NAME
                if entry.name in needed:
                    inventory[entry.name] = entry
        if not pending_present and not has_cleanup_artifacts(folder):
            # A merger may have moved the inputs after cleanup already finished.
            # This only reconciles stale cleanup status, never re-certifies files.
            return {"errors": [], "skipped": 0, "artifacts_remain": False, "pending_absent": True}
        retained = {}
        for name, number in needed.items():
            path = folder / name
            row = task["episodes"][str(number)]
            entry = inventory.get(name)
            info = entry.stat(follow_symlinks=False) if entry is not None else None
            if not _prior_completion_matches(row, series, number, path, info):
                raise OSError(f"Tập {number} không còn khớp thông tin đã hoàn tất; giữ file phụ, bấm Tải lại tập thiếu để kiểm tra.")
            retained[path] = f"hongguo:{series.series_id}:{series.episodes[number-1].video_id}:{row['quality']}"
        return self._cleanup_task_folder(task, folder, list(retained), retained)

    @staticmethod
    def _defer_cleanup(task, reason):
        attempts = min(10, int(task.get("cleanup_attempts", 0)) + 1)
        delay = min(300, 30 * 2 ** min(attempts-1, 4))
        task.update(cleanup_pending=True, cleanup_error=str(reason)[:1000], cleanup_attempts=attempts,
                    cleanup_retry_at=time.time() + delay,
                    status_text=f"Đã tải đủ; chờ dọn file phụ, tự thử lại sau {delay} giây. Chưa ghép phim.")

    def _finish_cleanup_marker(self, task, report):
        """Called under the condition after this context has fully drained."""
        if task["state"] != "completed":
            return
        clean = (isinstance(report, dict) and not report.get("errors")
                 and not report.get("skipped") and not report.get("artifacts_remain"))
        same_folder = self._same_folder(task)
        all_done = all(other["state"] == "completed" and other["id"] not in self._active for other in same_folder)
        removed = False
        reason = "Chưa dọn được file phụ."
        if isinstance(report, dict):
            errors = report.get("errors") or []
            reason = "; ".join(str(error) for error in errors[:3]) if isinstance(errors, list) else str(errors)
            if report.get("skipped"):
                reason = (reason + "; " if reason else "") + f"Còn {report['skipped']} mục đang bận hoặc chưa đủ bằng chứng để dọn."
            if report.get("artifacts_remain"):
                reason = (reason + "; " if reason else "") + "Vẫn còn file/thư mục phụ; giữ nguyên mục đang dùng hoặc chưa xác nhận được nguồn gốc."
        if clean and all_done and (report.get("pending_absent") or report.get("folder_missing")):
            removed = True
        elif clean:
            try:
                # The last clean context can retire all completed co-folder
                # claims. An unfinished removed card is retained in the file.
                identifiers = [other["id"] for other in same_folder] if all_done else [task["id"]]
                removed = finish_pending(self._destination(task), identifiers, allow_remove=all_done)
                if not removed:
                    reason = ("Dấu chờ còn lượt tải đã bị bỏ khỏi hàng đợi hoặc chưa xác nhận dọn xong; giữ nguyên để kiểm tra."
                              if all_done else "Còn lượt tải khác trong cùng thư mục chưa hoàn tất; chưa ghép phim.")
            except (OSError, ValueError) as exc:
                reason = str(exc) or type(exc).__name__
        if removed:
            for other in same_folder:
                other.update(cleanup_pending=False, cleanup_error="", cleanup_attempts=0, cleanup_retry_at=0,
                             status_text=("Thư mục cũ không còn trong thư mục tải; không tạo lại file phụ."
                                          if report.get("folder_missing") else
                                          f"Đã tải đủ {len(other['numbers'])} tập đã chọn. Đã dọn file phụ."))
        else:
            self._defer_cleanup(task, reason or "Chưa dọn được file phụ; sẽ tự thử lại.")
        self._save()

    def _prepare_task(self, task, cancel):
        mark_pending(self._destination(task), task["id"])
        series = replace(_restore_series(task["series"]), quality="prefer1080", note=Series.__dataclass_fields__["note"].default)
        with self._condition:
            task["series"] = asdict(series)
            self._apply_episode_limit(task)
        selected = [number for number in task["numbers"] if self._episode_allowed(number)]
        if not selected:
            return series, self._destination(task), [], [], []
        target = {"target_folder": Path(task["target_folder"])} if task.get("target_folder") else {}
        if task.get("allocated_folder"):
            target = {"allocated_folder": Path(task["allocated_folder"])}
        folder = prepare_series_folder(series, Path(task["base"]), cancel, **target)
        # One directory inventory is enough to identify candidates that are
        # absent. Workers still recheck each destination before any HTTP call.
        fast = (task.get("retry_missing_only") is True
                and task.get("retry_catalogue_key") == _catalogue_key(series))
        completed_names = {os.path.normcase(f"{n:02d}.mp4") for n in selected
                           if fast and task["episodes"][str(n)].get("state") == "completed"}
        names, stamps = set(), {}
        with os.scandir(folder) as entries:
            for entry in entries:
                if cancel.is_set():
                    raise DownloadCancelled("Đã tạm dừng.")
                name = os.path.normcase(entry.name)
                names.add(name)
                if name in completed_names:
                    try:
                        stamps[name] = entry.stat(follow_symlinks=False)
                    except OSError:
                        pass  # Ordinary verifier handles unreadable/changed files.
        pending, existing, retained = [], [], []
        for number in selected:
            if cancel.is_set():
                raise DownloadCancelled("Đã tạm dừng.")
            name = os.path.normcase(f"{number:02d}.mp4")
            if fast and _prior_completion_matches(task["episodes"][str(number)], series, number,
                                                  folder / f"{number:02d}.mp4", stamps.get(name)):
                retained.append(number)
            else:
                (existing if name in names else pending).append(number)
        if cancel.is_set():
            raise DownloadCancelled("Đã tạm dừng.")
        with self._condition:
            retained_set = set(retained)
            if retained and task.get("history_error"):
                # These are prior verified completions whose registry write
                # failed. Retry that batch once; ordinary reuse writes no
                # episode history and makes no fresh hash-verification claim.
                task["history_pending"] = sorted(set(task.get("history_pending", [])) | retained_set)
            for number in selected:
                row = task["episodes"][str(number)]
                if number in retained_set:
                    continue
                path = folder / f"{number:02d}.mp4"
                row.pop("completion_stamp", None)
                row.update(path=str(path), error="", fraction=0.0, state="waiting", stage="waiting",
                           downloaded_bytes=0, total_bytes=0)
            task.update(stage="validation" if existing else "waiting", verification_checked=0,
                        verification_total=len(existing), verification_incomplete=bool(existing), reused_completed=len(retained),
                        status_text=(f"Giữ {len(retained)} tập đã hoàn tất còn khớp; chỉ tải tập thiếu. " if fast else "")
                                    + ("Đang kiểm tra kỹ file thay đổi hoặc chưa xác nhận." if existing else
                                       f"Sẵn sàng tải; tối đa {self._max_workers} lượt mỗi phim, 20 lượt toàn hàng đợi."))
            self._save()
        return series, folder, pending, existing, retained

    @staticmethod
    def _verify_existing(series, number, folder, quality, cancel):
        proof = {}
        valid, found_quality, error = _verified_file(series, series.episodes[number - 1],
            folder / f"{number:02d}.mp4", quality, cancel, proof=proof)
        return valid, found_quality, error, proof

    def _record_verified_history(self, task, series, folder, numbers):
        """Record only this run's verified results; a DB failure is not a video failure."""
        verified = sorted(set(numbers))
        if not verified:
            return
        with self._condition:
            task["history_pending"] = sorted(set(task.get("history_pending", [])) | set(verified))
        try:
            self._library.record_verified(series, folder, verified)
        except Exception:
            with self._condition:
                task["history_error"] = "Video đã xác minh nhưng chưa lưu được lịch sử tải vào dữ liệu app; sẽ thử lưu lại khi phim dừng."
                self._save()
            return
        with self._condition:
            task["history_pending"] = sorted(set(task.get("history_pending", [])) - set(verified))
            if not task["history_pending"]:
                task["history_error"] = ""
            self._save()

    def _run_episode(self, task, series, number, folder, cancel):
        row = task["episodes"][str(number)]
        try:
            if not self._episode_allowed(number):
                with self._condition:
                    self._unavailable_episode(row)
                    self._save()
                return
            if cancel.is_set():
                raise DownloadCancelled("Đã tạm dừng.")
            with self._condition:
                row.update(state="running", stage="validation", error="")
            path = folder / f"{number:02d}.mp4"
            proof = {}
            valid, known_quality, error = _verified_file(series, series.episodes[number - 1], path, row.get("quality", ""), cancel,
                                                        proof=proof)
            if valid:
                with self._condition:
                    row.update(state="completed", stage="completed", quality=known_quality, error="", fraction=1.0,
                                downloaded_bytes=proof["size"], total_bytes=proof["size"], completion_stamp=proof)
                    self._save()
                self._record_verified_history(task, series, folder, [number])
                return
            if error:
                raise DownloadError(error)
            media = self._resolve_media_with_recovery(task, series, number, cancel)
            if cancel.is_set():
                raise DownloadCancelled("Đã tạm dừng.")
            quality = str(media.get("quality") or "auto")
            dimensions = (media.get("width"), media.get("height"))
            if (any(type(value) is not int or not 1 <= value <= 16384 for value in dimensions)
                    or quality != f"{min(dimensions)}p"):
                raise DownloadError("Nguồn chưa xác nhận chất lượng gốc và kích thước video; chưa tải tập này.")
            media = {**media, "required_quality": "1080p" if min(dimensions) == 1080 else "native"}
            source_id = f"hongguo:{series.series_id}:{series.episodes[number - 1].video_id}:{quality}"
            path = folder / f"{number:02d}.mp4"
            with self._condition:
                row.update(quality=quality, path=str(path))

            def stage(value):
                if isinstance(value, dict):
                    if value.get("stage") != "conversion":
                        return
                    seconds, duration = value.get("seconds"), value.get("duration")
                    if type(seconds) not in (int, float) or type(duration) not in (int, float):
                        return
                    try:
                        if not (math.isfinite(seconds) and math.isfinite(duration)
                                and duration > 0 and 0 <= seconds <= duration):
                            return
                        seconds, duration = float(seconds), float(duration)
                    except (ValueError, OverflowError):
                        return
                    if cancel.is_set():
                        raise DownloadCancelled("Đã tạm dừng.")
                    with self._condition:
                        row.update(stage="conversion", conversion_seconds=seconds, conversion_duration=duration)
                        percent = int(seconds / duration * 100)
                        task["status_text"] = f"Đang chuyển video tập {number}: {percent}%."
                    return
                if value not in ("download", "validation", "conversion", "conversion_wait"):
                    return
                if cancel.is_set():
                    raise DownloadCancelled("Đã tạm dừng.")
                with self._condition:
                    row["stage"] = value
                    if value == "download":
                        self._network_baselines.pop((task["id"], number), None)
                        self._network_started.setdefault(task["id"], time.monotonic())
                    task["status_text"] = {
                        "download": f"Đang tải tập {number}.",
                        "validation": f"Đang kiểm tra video tập {number}.",
                        "conversion_wait": f"Tập {number} đã tải; đang chờ lượt chuyển định dạng.",
                        "conversion": f"Đang chuyển video tập {number} sang MP4 tương thích.",
                    }[value]

            def progress(done, total):
                if cancel.is_set():
                    raise DownloadCancelled("Đã tạm dừng.")
                with self._condition:
                    row["downloaded_bytes"] = max(0, int(done))
                    row["total_bytes"] = max(0, int(total or 0))
                    if row.get("stage") == "download":
                        key = (task["id"], number)
                        previous = self._network_baselines.get(key)
                        self._network_baselines[key] = max(0, int(done))
                        if previous is not None and done > previous:
                            events = self._network_events.setdefault(task["id"], deque())
                            now = time.monotonic()
                            events.append((now, int(done) - previous))
                            while events and events[0][0] < now - 8:
                                events.popleft()
                    if total:
                        row["fraction"] = max(row.get("fraction", 0.0), min(0.99, done / total))
                    if time.monotonic() >= self._source_wait_until:
                        task["status_text"] = f"Đang tải tập {number}."

            download_episode(media, path, source_id=source_id, cancel=cancel, progress=progress, stage=stage)
            stage("validation")
            # Hash/provenance validation avoids accepting a buggy adapter that
            # merely returned a path without publishing a verified MP4.
            proof = {}
            valid, _, error = _verified_file(series, series.episodes[number - 1], path, quality, cancel, proof=proof)
            if not valid:
                raise DownloadError(error or "Video chưa được xác minh sau khi tải.")
            with self._condition:
                row.update(state="completed", stage="completed", error="", fraction=1.0,
                           downloaded_bytes=proof["size"], total_bytes=proof["size"], completion_stamp=proof)
                self._save()
            self._record_verified_history(task, series, folder, [number])
        except EpisodeDeferred:
            with self._condition:
                row["state"] = "paused" if cancel.is_set() else "waiting"
                row["stage"] = "paused" if cancel.is_set() else "source_wait"
                self._save()
                self._condition.notify_all()
        except DownloadCancelled:
            with self._condition:
                row.update(state="paused", stage="paused")
        except Exception as exc:
            with self._condition:
                candidate = getattr(exc, "_queue_empty_candidate", None)
                recovered = (candidate is not None and candidate.get("confirmed")
                             and self._empty_candidate_current(candidate))
                state = "paused" if cancel.is_set() else "waiting" if recovered else "failed"
                row.update(state=state, stage="source_wait" if state == "waiting" else state,
                           error="" if cancel.is_set() else str(exc))
                self._save()
        finally:
            with self._condition:
                self._network_baselines.pop((task["id"], number), None)

    @contextmanager
    def _source_turn(self, cancel, cache_key=None):
        while True:
            if cancel.is_set():
                raise DownloadCancelled("Đã tạm dừng.")
            if cache_key is not None:
                with self._condition:
                    prepared = cache_key in self._source_results
                if prepared:
                    # Ready CDN media must not wait behind another film's SDK
                    # call. The caller consumes only its own prepared result.
                    yield
                    return
            if self._resolve_lock.acquire(timeout=0.05):
                break
        try:
            yield
        finally:
            self._resolve_lock.release()

    def _resolve_media_with_recovery(self, task, series, number, cancel):
        """Fill dispatched slots together using one persistent source session."""
        if not self._episode_allowed(number):
            raise DownloadError(UNAVAILABLE_EPISODE_MESSAGE)
        if not series.episodes[number - 1].available:
            raise SourceError("Nguồn Hongguo chưa cho phát tập này.", code="BUSINESS_REJECTED")
        cache_key = (task["id"], cancel, number)
        row = task["episodes"][str(number)]
        with self._condition:
            # Another leader may already have prepared this worker's result.
            if cache_key not in self._source_results:
                row["stage"] = "source_wait"
        with self._source_turn(cancel, cache_key):
            with self._condition:
                if cancel.is_set():
                    self._source_results.pop(cache_key, None)
                    raise DownloadCancelled("Đã tạm dừng.")
                if cache_key in self._source_results:
                    result = self._source_results.pop(cache_key)
                    if isinstance(result, Exception):
                        raise result
                    return result
                remaining = self._source_wait_until - time.monotonic()
                if remaining > 0:
                    row.update(retry_at=self._source_retry_until, source_wide_wait=True)
                    task["status_text"] = (f"Nguồn đang chờ hồi phục; tự thử lại sau {math.ceil(remaining)} giây. "
                                           "Các video đã có nguồn vẫn tải tiếp.")
                    raise EpisodeDeferred()
            # Briefly coalesce workers after their existing-file checks. Never
            # resolve a pending/unselected episode just to fill a batch.
            if min(self._max_workers, SOURCE_BATCH_SIZE) > 1 and cancel.wait(SOURCE_BATCH_GATHER_SECONDS):
                raise DownloadCancelled("Đã tạm dừng.")
            with self._condition:
                numbers = [number]
                numbers.extend(n for n in task["numbers"] if n != number
                    and self._episode_allowed(n)
                    and series.episodes[n - 1].available
                    and task["episodes"][str(n)].get("state") == "running"
                    and task["episodes"][str(n)].get("stage") == "source_wait"
                    and (task["id"], cancel, n) not in self._source_results)
                numbers = sorted(numbers[:min(SOURCE_BATCH_SIZE, self._max_workers)])
                for n in numbers:
                    task["episodes"][str(n)]["stage"] = "source"
            episodes = [series.episodes[n-1] for n in numbers]
            try:
                outcomes = ({episodes[0].video_id: resolve_episode(series, episodes[0])}
                            if len(episodes) == 1 else resolve_episodes(series, episodes))
                if not isinstance(outcomes, dict):
                    raise SourceError("Nguồn chưa trả kết quả các tập hợp lệ.",
                                      code="INVALID_RESPONSE", retryable=True)
            except SourceError as exc:
                outcomes = {episode.video_id: exc for episode in episodes}
            results = {}
            for n, episode in zip(numbers, episodes):
                value = outcomes.get(episode.video_id)
                if isinstance(value, SourceError):
                    # Recovery adds episode-local evidence to an exception.
                    # A whole-batch failure therefore needs independent copies.
                    value = SourceError(str(value), code=value.code, retryable=value.retryable,
                        source_wide=value.source_wide, retry_after=value.retry_after, status=value.status,
                        registration_failure=value.registration_failure, network_failure=value.network_failure,
                        retry_after_present=value.retry_after_present)
                elif not isinstance(value, dict):
                    value = SourceError("Nguồn chưa trả tập được yêu cầu.", code="MISSING_MODEL", retryable=True)
                results[n] = value
            batch_wait = {}
            # Cached successful media may continue during a source cooldown.
            # Apply successes first so no late cached success clears that wait.
            for n in sorted(numbers, key=lambda n: isinstance(results[n], Exception)):
                try:
                    results[n] = self._apply_source_outcome(task, series, n, cancel, results[n], batch_wait)
                except (SourceError, EpisodeDeferred, DownloadCancelled) as exc:
                    results[n] = exc
            with self._condition:
                self._source_results.update({(task["id"], cancel, n): value for n, value in results.items()})
                self._save()
                result = self._source_results.pop(cache_key)
            if isinstance(result, Exception):
                raise result
            return result

    def _apply_source_outcome(self, task, series, number, cancel, outcome, batch_wait):
        """Apply each requested episode once, while the shared source turn is held."""
        row = task["episodes"][str(number)]
        if cancel.is_set():
            raise DownloadCancelled("Đã tạm dừng.")
        try:
            with self._condition:
                row["stage"] = "source"
            if isinstance(outcome, Exception):
                raise outcome
            media = outcome
            with self._condition:
                self._source_wait_until = self._source_retry_until = 0.0
                self._source_access_denied = False
                self._source_failures = 0
                self._empty_response_ids.clear()
                self._empty_response_candidates.clear()
                row.update(error="", source_code="", retry_at=0, source_wide_wait=False,
                           source_attempts=row.get("source_attempts", 0) + 1)
                task["error"] = ""
                task["status_text"] = f"Nguồn đã phản hồi; đang tải tập {number}."
            return media
        except SourceError as exc:
            if cancel.is_set():
                raise DownloadCancelled("Đã tạm dừng.") from None
            with self._condition:
                candidate = None
                if exc.code == "EMPTY_RESPONSE" and exc.retryable and exc.status not in (401, 403):
                    if len(self._empty_response_ids) < EMPTY_RESPONSE_OUTAGE_THRESHOLD:
                        key = (task["id"], number)
                        candidate = self._empty_response_candidates.get(key)
                        if candidate is None or candidate["cancel"] is not cancel or candidate["row"] is not row:
                            candidate = {"task": task, "row": row, "number": number, "cancel": cancel,
                                         "baseline": row.get("episode_attempts", 0)}
                            self._empty_response_candidates[key] = candidate
                        self._empty_response_ids.add(series.episodes[number - 1].video_id)
                else:
                    self._empty_response_ids.clear()
                    self._empty_response_candidates.clear()
                source_wide = exc.source_wide or len(self._empty_response_ids) >= EMPTY_RESPONSE_OUTAGE_THRESHOLD
                attempt = row.get("source_attempts", 0) + 1
                episode_attempt = row.get("episode_attempts", 0) + (0 if source_wide else 1)
                row.update(source_attempts=attempt, episode_attempts=episode_attempt)
                if candidate is not None:
                    candidate["attempt"] = attempt
                if not exc.retryable and exc.source_wide:
                    # An explicit access rejection needs user intervention;
                    # do not repeat it against hundreds of other episodes.
                    self._source_access_denied = True
                    self.pause()
                    task["error"] = str(exc)
                    task["status_text"] = "Nguồn từ chối yêu cầu; cần kiểm tra lỗi trước khi tiếp tục."
                    raise DownloadCancelled("Nguồn từ chối yêu cầu.") from None
                if not exc.retryable or (not source_wide and episode_attempt >= EPISODE_SOURCE_ATTEMPTS):
                    row.update(error=str(exc), source_code=exc.code, retry_at=0, source_wide_wait=source_wide)
                    if candidate is not None:
                        candidate["terminal"] = True
                        exc._queue_empty_candidate = candidate
                    raise
                if source_wide and "retry_until" not in batch_wait:
                    self._source_failures += 1
                index = (self._source_failures if source_wide else episode_attempt) - 1
                delay = max(exc.retry_after, SOURCE_RETRY_DELAYS[min(max(0, index), len(SOURCE_RETRY_DELAYS) - 1)])
                retry_at = time.time() + delay
                if source_wide:
                    # One failed source batch shares one backoff; its other
                    # episode errors do not count as separate HTTP attempts.
                    retry_at = batch_wait.setdefault("retry_until", retry_at)
                    retry_at = batch_wait["retry_until"] = max(retry_at, time.time() + exc.retry_after)
                    delay = max(0.0, retry_at - time.time())
                row.update(error=str(exc), source_code=exc.code, retry_at=retry_at,
                           source_wide_wait=source_wide)
                if source_wide:
                    self._source_wait_until = max(self._source_wait_until, time.monotonic() + delay)
                    self._source_retry_until = max(self._source_retry_until, retry_at)
                    if len(self._empty_response_ids) >= EMPTY_RESPONSE_OUTAGE_THRESHOLD:
                        self._confirm_empty_outage()
                task["error"] = str(exc)
                task["status_text"] = (f"Đang chờ; tự thử lại tập {number} sau {math.ceil(delay)} giây. "
                                       + ("Nguồn đang chờ hồi phục; các video đã có nguồn vẫn tải tiếp."
                                          if source_wide else "Đang nhường lượt cho tập và phim khác."))
            raise EpisodeDeferred() from None

    def _empty_candidate_current(self, candidate):
        """Check run ownership before undoing a provisional episode failure."""
        task, row = candidate["task"], candidate["row"]
        current_cancel = self._task_cancels.get(task["id"])
        return (self._episode_allowed(candidate["number"])
                and not self._paused and not self._closed and not candidate["cancel"].is_set()
                and not task.get("individually_paused") and task["state"] not in ("paused", "completed")
                and any(item is task for item in self._tasks)
                and task["episodes"].get(str(candidate["number"])) is row
                and (current_cancel is candidate["cancel"] or current_cancel is None and task["state"] == "failed")
                and row.get("source_attempts", 0) == candidate["attempt"]
                and row.get("source_code") == "EMPTY_RESPONSE")

    def _confirm_empty_outage(self):
        # The first probes were charged as isolated failures. Only this
        # uninterrupted, now-confirmed outage can refund those exact charges.
        for candidate in self._empty_response_candidates.values():
            if not self._empty_candidate_current(candidate):
                continue
            row = candidate["row"]
            row.update(episode_attempts=candidate["baseline"], source_wide_wait=True,
                       retry_at=max(row.get("retry_at", 0), self._source_retry_until))
            candidate["confirmed"] = True
            if candidate.get("terminal"):
                self._empty_response_requeues.append(candidate)
        self._empty_response_candidates.clear()
        self._condition.notify_all()

    def close(self):
        with self._condition:
            if self._closed:
                return
            self._closed = True
            self._paused = True
            self._cancel.set()
            for cancel in self._task_cancels.values():
                cancel.set()
            for task in self._tasks:
                if task["state"] in ("waiting", "running"):
                    task["state"] = "paused"
            self._save()
            self._condition.notify_all()
        close_playback_client()
        self._manager.join(timeout=3)
