"""Hongguo catalogue metadata and the independent mobile playback adapter.

Complete public catalogues remain usable; preview-only web lists are replaced by
the verified mobile catalogue. Playback never uses public preview identifiers.
"""
from __future__ import annotations

import atexit
from dataclasses import dataclass, field
import html
import json
import math
from pathlib import Path
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


BASE = "https://hongguoduanju.com"
HOSTS = {"hongguoduanju.com", "www.hongguoduanju.com", "novelquickapp.com", "www.novelquickapp.com"}
ID_PATTERN = re.compile(r"[0-9]{8,24}\Z")
EMPTY_RECOVERY_MIN_IDS = 2
EMPTY_RECOVERY_SECONDS = 60
PROVEN_RECOVERY_REARM_IDS = 10
PROVEN_RECOVERY_REARM_SECONDS = 60
PLAYBACK_BOOTSTRAP_TIMEOUT_MS = 120_000
PLAYBACK_WARM_TIMEOUT_MS = 45_000
TRANSIENT_TRANSPORT_CODES = {"ETIMEDOUT", "ECONNABORTED", "ERR_NETWORK", "ENOTFOUND", "EAI_AGAIN",
                             "ECONNRESET", "ECONNREFUSED", "EHOSTUNREACH", "ENETUNREACH", "EPIPE"}


class SourceError(RuntimeError):
    """Public, sanitized playback diagnostics; never carries media or secrets."""
    def __init__(self, message, *, code="", retryable=False, source_wide=False,
                 retry_after=0.0, status=None, registration_failure="", network_failure="",
                 retry_after_present=False):
        super().__init__(message)
        self.code = code
        self.retryable = bool(retryable)
        self.source_wide = bool(source_wide)
        self.retry_after = float(retry_after)
        self.retry_after_present = retry_after_present is True
        self.status = status
        self.registration_failure = registration_failure
        self.network_failure = network_failure


def _playback_error(value) -> SourceError:
    """Use only enumerated codes/numbers from the worker, never its raw message."""
    value = value if isinstance(value, dict) else {}
    known = {"DEVICE_REGISTRATION_FAILED", "EMPTY_RESPONSE", "MISSING_MODEL", "INVALID_RESPONSE",
             "NO_COMPATIBLE_SOURCE", "QUALITY_UNAVAILABLE", "BUSINESS_REJECTED", "SECURITY_BLOCKED",
             "SOURCE_INTEGRITY", "INVALID_REQUEST", "QUEUE_FULL", "REQUEST_TOO_LARGE", "RESPONSE_TOO_LARGE",
             "ETIMEDOUT", "ECONNABORTED", "ERR_CANCELED", "ERR_NETWORK", "RUNTIME_ERROR",
             "ENOTFOUND", "EAI_AGAIN", "ECONNRESET", "ECONNREFUSED", "EHOSTUNREACH", "ENETUNREACH", "EPIPE",
             "CERT_HAS_EXPIRED", "CERT_NOT_YET_VALID", "DEPTH_ZERO_SELF_SIGNED_CERT", "SELF_SIGNED_CERT_IN_CHAIN",
             "UNABLE_TO_VERIFY_LEAF_SIGNATURE", "UNABLE_TO_GET_ISSUER_CERT", "UNABLE_TO_GET_ISSUER_CERT_LOCALLY",
             "ERR_TLS_CERT_ALTNAME_INVALID"}
    raw_code = value.get("code")
    code = raw_code if isinstance(raw_code, str) and raw_code in known else "RUNTIME_ERROR"
    registration = value.get("registration_failure", "")
    if not isinstance(registration, str) or not re.fullmatch(r"HTTP_[345]\d{2}|TIMEOUT|NETWORK_ERROR|EMPTY_RESPONSE|INVALID_RESPONSE|BUSINESS_REJECTED|SECURITY_BLOCKED|UNKNOWN", registration):
        registration = ""
    network = value.get("network_failure") if value.get("network_failure") in ("DNS", "CONNECTION", "TLS") else ""
    status = value.get("status")
    if type(status) is not int or not 300 <= status <= 599:
        status = None
    if status is None and registration.startswith("HTTP_"):
        status = int(registration[5:])
    retry_after = value.get("retry_after", value.get("retry_after_seconds", 0))
    if (not isinstance(retry_after, (int, float)) or isinstance(retry_after, bool)
            or not math.isfinite(retry_after) or not 0 <= retry_after <= 31 * 86400):
        retry_after = 0
    network_codes = TRANSIENT_TRANSPORT_CODES
    temporary = (code in network_codes | {"DEVICE_REGISTRATION_FAILED", "EMPTY_RESPONSE", "MISSING_MODEL", "INVALID_RESPONSE", "QUEUE_FULL"}
                 or status in (408, 425, 429, 500, 502, 503, 504))
    if code == "DEVICE_REGISTRATION_FAILED" and (registration in ("SECURITY_BLOCKED", "BUSINESS_REJECTED") or status in (401, 403)):
        temporary = False
    source_wide = code in network_codes | {"DEVICE_REGISTRATION_FAILED", "QUEUE_FULL"} or status in (429, 500, 502, 503, 504)
    if code == "EMPTY_RESPONSE" and retry_after > 0:
        source_wide = True
    if status in (401, 403):
        # A rejected playback session applies to the request stream, not just
        # one episode. Pause instead of repeating it across the whole series.
        temporary, source_wide = False, True
    messages = {
        "DEVICE_REGISTRATION_FAILED": "Hongguo chưa cấp được phiên phát hợp lệ",
        "EMPTY_RESPONSE": "Hongguo trả về dữ liệu phát rỗng",
        "MISSING_MODEL": "Hongguo chưa trả về nguồn phát của tập này",
        "INVALID_RESPONSE": "Thông tin phát Hongguo trả về chưa hợp lệ",
        "NO_COMPATIBLE_SOURCE": "Tập này chưa có định dạng video app hỗ trợ",
        "QUALITY_UNAVAILABLE": "Nguồn chưa xác nhận được kích thước video phù hợp yêu cầu chất lượng",
        "BUSINESS_REJECTED": "Hongguo chưa cho phát tập này",
        "SECURITY_BLOCKED": "Nguồn trả về địa chỉ phát không được hỗ trợ",
        "SOURCE_INTEGRITY": "Bộ đọc nguồn không khớp phiên bản đã kiểm tra",
    }
    message = messages.get(code, "Chưa kết nối/đọc được nguồn phát Hongguo")
    details = [code]
    if registration:
        details.append(registration)
    if network:
        details.append(network)
    if status is not None:
        details.append(f"HTTP {status}")
    return SourceError(message + " (" + "/".join(details) + ").", code=code,
                       retryable=temporary, source_wide=source_wide, retry_after=retry_after,
                       status=status, registration_failure=registration, network_failure=network,
                       retry_after_present=value.get("retry_after_present") is True)


@dataclass(frozen=True)
class Episode:
    number: int
    video_id: str
    title: str
    available: bool = True


@dataclass(frozen=True)
class Series:
    series_id: str
    title: str
    episode_count: int
    episodes: list[Episode]
    source_url: str
    quality: str = "prefer1080"
    note: str = "Nguồn phát từ app Hongguo. Ưu tiên 1080p; nếu thiếu thì tải nguồn gốc có độ phân giải cao nhất được xác nhận, không nâng độ phân giải."
    cover_url: str = ""
    description: str = ""
    tags: list[str] = field(default_factory=list)
    metadata: dict = field(default_factory=dict)


def _validate_url(url: str) -> str:
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except (TypeError, ValueError):
        raise SourceError("Hãy dán link chia sẻ từ app Hongguo hoặc mã phim.") from None
    if (parsed.scheme not in {"http", "https"} or parsed.hostname not in HOSTS
            or parsed.username or parsed.password or port not in {None, 80, 443}):
        raise SourceError("Hãy dán link chia sẻ từ app Hongguo hoặc mã phim.")
    return parsed._replace(scheme="https", fragment="").geturl()


class _HongguoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return super().redirect_request(req, fp, code, msg, headers, _validate_url(newurl))


def _fetch_page(url: str) -> tuple[str, str]:
    request = Request(_validate_url(url), headers={"User-Agent": "Mozilla/5.0", "Accept": "text/html"})
    try:
        with build_opener(_HongguoRedirect()).open(request, timeout=30) as response:
            final = _validate_url(response.url)
            raw = response.read(2_000_001)
    except HTTPError as exc:
        raise SourceError(f"Hongguo trả lỗi HTTP {exc.code}; thử đọc lại sau.") from None
    except (URLError, TimeoutError, OSError) as exc:
        raise SourceError("Không kết nối được Hongguo; kiểm tra mạng và thử lại.") from exc
    if len(raw) > 2_000_000:
        raise SourceError("Trang trả về quá lớn; chưa đọc được danh sách tập.")
    return final, raw.decode("utf-8", errors="replace")


def _id_in_url(url: str, *, share: bool = False) -> str | None:
    parsed = urlsplit(url)
    match = re.fullmatch(r"/player/(\d+)(?:/\d+)?/?", parsed.path)
    if match and ID_PATTERN.fullmatch(match[1]):
        return match[1]
    params = parse_qs(parsed.query)
    keys = ["series_id", "book_id"]
    if share and "/hongguo/ug/pages/" in parsed.path:
        keys.append("video_id")
    for key in keys:
        value = params.get(key, [""])[0]
        if ID_PATTERN.fullmatch(value):
            return value
    return None


def _metadata_text(value, limit: int = 1000) -> str:
    if not isinstance(value, str) or len(value) > limit:
        return ""
    # Keep source Chinese and line breaks, but not NUL/terminal control bytes.
    return "".join(char for char in value if ord(char) >= 32 or char in "\n\t").strip()


def _series_metadata(detail: dict) -> dict:
    cover = _metadata_text(detail.get("series_cover"), 8192)
    try:
        image = urlsplit(cover)
        if (image.scheme != "https" or image.username or image.password or image.port not in {None, 443}
                or not any(image.hostname == host or (image.hostname or "").endswith("." + host)
                           for host in ("byteimg.com", "fqnovelpic.com", "fqnovelstatic.com", "douyinpic.com", "bytecdn.cn"))):
            cover = ""
    except (TypeError, ValueError):
        cover = ""
    tags = []
    raw_tags = detail.get("tags")
    if isinstance(raw_tags, list):
        for value in raw_tags[:100]:
            tag = _metadata_text(value, 128)
            if tag and tag not in tags:
                tags.append(tag)
    metadata = {}
    for key in ("record_number", "episode_right_text"):
        text = _metadata_text(detail.get(key))
        if text:
            metadata[key] = text
    visible = detail.get("first_visible_time")
    if isinstance(visible, str) and re.fullmatch(r"[1-9]\d{0,9}", visible):
        visible = int(visible)
    if isinstance(visible, int) and not isinstance(visible, bool) and 0 < visible < 10_000_000_000:
        metadata["first_visible_time"] = visible
    episode_info = detail.get("series_episode_info")
    if isinstance(episode_info, dict):
        status, total = episode_info.get("series_status"), episode_info.get("episode_total_cnt")
        if isinstance(status, int) and not isinstance(status, bool) and 0 <= status <= 9:
            metadata["series_status"] = status
        if isinstance(total, int) and not isinstance(total, bool) and 1 <= total <= 10000:
            metadata["episode_total_count"] = total
    celebrities = []
    raw_people = detail.get("celebrities")
    if isinstance(raw_people, list):
        for person in raw_people[:200]:
            if not isinstance(person, dict) or person.get("is_label") is True:
                continue
            name = _metadata_text(person.get("nickname"), 200)
            if not name:
                continue
            credit = _metadata_text(person.get("sub_title"), 500)
            item = {"name": name}
            if credit:
                item["credit"] = credit
                if credit.startswith("饰") and credit[1:].strip():
                    item["role"] = credit[1:].strip()
            identifier = person.get("celebrity_id")
            if isinstance(identifier, str) and ID_PATTERN.fullmatch(identifier):
                item["id"] = identifier
            if item not in celebrities:
                celebrities.append(item)
    if celebrities:
        metadata["celebrities"] = celebrities
    return {"cover_url": cover, "description": _metadata_text(detail.get("series_intro"), 50000),
            "tags": tags, "metadata": metadata}


def _page_series_detail(page: str, expected_id: str) -> dict:
    marker = re.search(r"\b_ROUTER_DATA\s*=\s*", page)
    if not marker:
        raise SourceError("Hongguo đã đổi định dạng trang; chưa đọc được danh sách tập.")
    try:
        data, _ = json.JSONDecoder().raw_decode(page[marker.end():].lstrip())
        route = data["loaderData"]["player_(series_id)/page"]
        detail = route["seriesDetail"]
        count = detail["episode_cnt"]
        title = detail["series_name"]
        if (route.get("isSuccess") is not True or str(detail["series_id"]) != expected_id
                or not isinstance(title, str) or not title.strip()
                or not isinstance(count, int) or isinstance(count, bool) or not 1 <= count <= 10000):
            raise ValueError("inconsistent catalogue")
    except (KeyError, TypeError, ValueError):
        raise SourceError("Danh sách tập chưa đầy đủ hoặc không khớp mã phim; chưa cho tải để tránh sai tập.") from None
    return detail


def parse_series_page(page: str, expected_id: str) -> Series:
    detail = _page_series_detail(page, expected_id)
    ids, count, title = detail.get("vid_list"), detail["episode_cnt"], detail["series_name"]
    if (not isinstance(ids, list) or len(ids) != count
            or any(not isinstance(item, str) or not ID_PATTERN.fullmatch(item) for item in ids)
            or len(set(ids)) != count):
        raise SourceError("Trang web chỉ trả danh sách xem thử hoặc mã tập không đầy đủ; cần đọc danh sách từ app Hongguo.",
                          code="WEB_CATALOGUE_INCOMPLETE")
    return Series(expected_id, title.strip(), count,
                  [Episode(index, vid, f"Tập {index}") for index, vid in enumerate(ids, 1)],
                  f"{BASE}/player/{expected_id}", **_series_metadata(detail))


def parse_app_series(payload: dict, expected_id: str) -> Series:
    """Accept only a complete, explicitly numbered catalogue of the exact film."""
    try:
        if (not isinstance(payload, dict) or type(payload.get("code")) is not int
                or payload["code"] != 0):
            raise ValueError("invalid status")
        detail = payload["data"]["video_data"]
        count, title, rows = detail["episode_cnt"], detail["series_title"], detail["video_list"]
        if (detail.get("series_id") != expected_id
                or not isinstance(title, str) or not title.strip() or len(title) > 1000
                or type(count) is not int or not 1 <= count <= 10000
                or not isinstance(rows, list) or len(rows) != count):
            raise ValueError("inconsistent catalogue")
        episodes, seen_ids, seen_numbers = [], set(), set()
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("invalid episode")
            vid, number = row.get("vid"), row.get("vid_index")
            disabled = row.get("disable_play", False)
            if (not isinstance(vid, str) or not ID_PATTERN.fullmatch(vid) or vid in seen_ids
                    or type(number) is not int or not 1 <= number <= count or number in seen_numbers
                    or ("series_id" in row and row["series_id"] != expected_id)
                    or type(disabled) is not bool):
                raise ValueError("invalid episode identity or index")
            seen_ids.add(vid)
            seen_numbers.add(number)
            episodes.append(Episode(number, vid, _metadata_text(row.get("title")) or f"Tập {number}",
                                    available=not disabled))
        if seen_numbers != set(range(1, count + 1)):
            raise ValueError("incomplete numbering")
        episodes.sort(key=lambda episode: episode.number)
    except (KeyError, TypeError, ValueError, AttributeError):
        raise SourceError("Nguồn app chưa trả đủ danh sách tập đúng mã phim và thứ tự; chưa cho tải để tránh sai tập.",
                          code="APP_CATALOGUE_INVALID") from None
    metadata = _series_metadata(detail)
    metadata["metadata"]["catalogue_source"] = "official-app"
    return Series(expected_id, title.strip(), count, episodes, f"{BASE}/player/{expected_id}", **metadata)


def resolve_series(text: str) -> Series:
    text = text.strip()
    if ID_PATTERN.fullmatch(text):
        series_id = text
    else:
        match = re.search(r"https?://[^\s<>\"']+", text)
        if not match:
            raise SourceError("Dán cả lời chia sẻ, link Hongguo hoặc mã phim vào ô nhập.")
        url = _validate_url(html.unescape(match[0]).rstrip("。），,。~】》)"))
        series_id = _id_in_url(url, share=True)
        if not series_id:
            final, _ = _fetch_page(url)
            series_id = _id_in_url(final, share=True)
        if not series_id:
            raise SourceError("Link chia sẻ chưa cung cấp mã bộ phim; thử chia sẻ lại từ app.")
    _, page = _fetch_page(f"{BASE}/player/{series_id}")
    try:
        return parse_series_page(page, series_id)
    except SourceError as error:
        if error.code != "WEB_CATALOGUE_INCOMPLETE":
            raise
    # The web page still identifies the film, but since 2026-11-27 its vid_list
    # can contain only three opaque v1_ previews. Never send those to playback.
    from hongguo_download_catalogue import fetch_app_catalogue
    detail = _page_series_detail(page, series_id)
    series = parse_app_series(fetch_app_catalogue(series_id), series_id)
    if series.episode_count < detail["episode_cnt"]:
        raise SourceError("Nguồn app trả ít tập hơn tổng số tập của phim; chưa cho tải để tránh thiếu tập.",
                          code="APP_CATALOGUE_INCOMPLETE")
    web = _series_metadata(detail)
    return Series(series.series_id, detail["series_name"].strip(), series.episode_count, series.episodes,
                  series.source_url, cover_url=web["cover_url"] or series.cover_url,
                  description=web["description"] or series.description, tags=web["tags"] or series.tags,
                  metadata={**web["metadata"], **series.metadata})


class PlaybackClient:
    """One persistent provider process; credentials stay in process memory."""
    def __init__(self, runtime_override=None, *, provider="current"):
        if provider not in ("current", "sdk"):
            raise ValueError("Unsupported playback provider")
        self._provider = provider
        self._runtime_override = Path(runtime_override).resolve() if runtime_override is not None else None
        self._worker_runtime = None
        self._lock = threading.Lock()
        self._state_lock = threading.RLock()
        self._process: subprocess.Popen | None = None
        self._responses: queue.Queue = queue.Queue()
        self._counter = 0
        # Registration alone does not prove that this worker can read playback
        # models. Allow one delayed bootstrap replacement, never a renewal loop.
        self._bootstrap_recovery_used = False
        # A worker that previously supplied valid media can later remain empty.
        # Re-arm its single recovery only after sustained, distinct valid media.
        self._proven_recovery_used = False
        self._reset_worker_evidence()

    def _reset_worker_evidence(self):
        self._worker_proven = False
        self._bootstrap_recovery_blocked = False
        self._bootstrap_empty_since = None
        self._bootstrap_empty_ids = set()
        self._proven_recovery_blocked = False
        self._transient_recovery_blocked = False
        self._proven_empty_since = None
        self._proven_empty_ids = set()
        self._clear_proven_health()

    def _clear_proven_health(self):
        self._proven_healthy_since = None
        self._proven_healthy_ids = set()

    def _record_proven_health(self, video_id):
        # Called only for fully validated media from the current worker. A wait,
        # close or a few isolated successes cannot grant another replacement.
        if (self._proven_recovery_blocked
                or not (self._proven_recovery_used or self._transient_recovery_blocked)):
            return
        now = time.monotonic()
        if self._proven_healthy_since is None:
            self._proven_healthy_since = now
        if len(self._proven_healthy_ids) < PROVEN_RECOVERY_REARM_IDS:
            self._proven_healthy_ids.add(video_id)
        if (len(self._proven_healthy_ids) >= PROVEN_RECOVERY_REARM_IDS
                and now - self._proven_healthy_since >= PROVEN_RECOVERY_REARM_SECONDS):
            self._proven_recovery_used = False
            self._transient_recovery_blocked = False
            self._clear_proven_health()

    def _bootstrap_recovery_due(self):
        return (not self._bootstrap_recovery_used and not self._worker_proven
                and not self._bootstrap_recovery_blocked
                and len(self._bootstrap_empty_ids) >= EMPTY_RECOVERY_MIN_IDS
                and self._bootstrap_empty_since is not None
                and time.monotonic() - self._bootstrap_empty_since >= EMPTY_RECOVERY_SECONDS)

    def _proven_recovery_due(self):
        return (not self._proven_recovery_used and self._worker_proven
                and not self._proven_recovery_blocked
                and not self._transient_recovery_blocked
                and len(self._proven_empty_ids) >= EMPTY_RECOVERY_MIN_IDS
                and self._proven_empty_since is not None
                and time.monotonic() - self._proven_empty_since >= EMPTY_RECOVERY_SECONDS)

    def _record_worker_error(self, process, video_id, error):
        with self._state_lock:
            if self._process is not process:
                return
            self._clear_proven_health()
            if (error.code != "EMPTY_RESPONSE" or error.status is not None
                    or error.retry_after or error.retry_after_present
                    or error.registration_failure or error.network_failure):
                # A transport interruption cannot trigger replacement. Unlike a
                # refusal or invalid metadata, it need not disable recovery for
                # this worker forever: require sustained validated health first.
                transient_transport = (error.retryable and error.status is None
                    and not error.retry_after and not error.retry_after_present
                    and error.network_failure in ("", "DNS", "CONNECTION")
                    and ((error.code in TRANSIENT_TRANSPORT_CODES and not error.registration_failure)
                         or (error.code == "DEVICE_REGISTRATION_FAILED"
                             and error.registration_failure in ("TIMEOUT", "NETWORK_ERROR"))))
                self._bootstrap_recovery_blocked = True
                self._bootstrap_empty_since = self._proven_empty_since = None
                self._bootstrap_empty_ids.clear()
                self._proven_empty_ids.clear()
                if transient_transport:
                    self._transient_recovery_blocked = True
                else:
                    self._proven_recovery_blocked = True
                return
            if self._bootstrap_empty_since is None:
                self._bootstrap_empty_since = time.monotonic()
            if len(self._bootstrap_empty_ids) < EMPTY_RECOVERY_MIN_IDS:
                self._bootstrap_empty_ids.add(video_id)
            if self._worker_proven:
                if self._proven_empty_since is None:
                    self._proven_empty_since = time.monotonic()
                if len(self._proven_empty_ids) < EMPTY_RECOVERY_MIN_IDS:
                    self._proven_empty_ids.add(video_id)

    @staticmethod
    def runtime_dir() -> Path:
        return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)) / "hongguo_runtime"

    def _selected_runtime(self) -> Path:
        if self._runtime_override is not None:
            return self._runtime_override
        try:
            from hongguo_source_runtime import selected_runtime
        except ImportError:
            return self.runtime_dir()
        return selected_runtime(self.runtime_dir())

    def _start(self):
        """Called with the short-lived state lock held, never while closing."""
        runtime = self._selected_runtime()
        bundled = runtime / "node.exe"
        node = str(bundled) if bundled.is_file() else shutil.which("node")
        worker = runtime / "worker.cjs"
        if not node or not worker.is_file():
            raise SourceError("Thiếu bộ đọc nguồn app Hongguo. Hãy dùng bản chương trình đầy đủ.")
        self._responses = queue.Queue()
        try:
            process = subprocess.Popen([node, str(worker)], cwd=runtime, stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                       text=True, encoding="utf-8", bufsize=1,
                                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError:
            raise SourceError("Không khởi động được bộ đọc nguồn app Hongguo. Kiểm tra bản chương trình đầy đủ.") from None
        self._process = process
        self._worker_runtime = runtime
        self._reset_worker_evidence()
        responses = self._responses
        def read():
            try:
                while True:
                    line = process.stdout.readline(2_000_001)
                    if not line:
                        break
                    if len(line) > 2_000_000:
                        responses.put(None)
                        return
                    responses.put(line)
            except (OSError, ValueError):
                pass
            finally:
                responses.put(None)
        threading.Thread(target=read, daemon=True, name="HongguoSourceOutput").start()

    def close(self):
        # Do not acquire _lock: the GUI must be able to interrupt a network wait.
        with self._state_lock:
            process, self._process = self._process, None
            self._worker_runtime = None
            responses = self._responses
            self._clear_proven_health()
        if process:
            responses.put(None)
            try:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=3)
            except (OSError, subprocess.TimeoutExpired):
                pass
            for stream in (process.stdin, process.stdout):
                if stream:
                    try:
                        stream.close()
                    except (OSError, ValueError):
                        pass

    @staticmethod
    def _validate_selection(video_ids, quality):
        if (not isinstance(video_ids, (list, tuple)) or not 1 <= len(video_ids) <= 10
                or any(not isinstance(video, str) or not ID_PATTERN.fullmatch(video) for video in video_ids)
                or len(set(video_ids)) != len(video_ids)):
            raise SourceError("Danh sách tập không hợp lệ; mỗi nhóm tối đa 10 tập.")
        if quality not in ("prefer1080", "1080p"):
            raise SourceError("Yêu cầu chất lượng không được hỗ trợ.")

    def _request_locked(self, video_ids, quality, *, batch):
        with self._state_lock:
            desired_runtime = self._selected_runtime()
            if self._worker_runtime is not None and self._worker_runtime != desired_runtime:
                # Activation takes effect between source batches, after the
                # previous response was fully consumed; CDN work is independent.
                self.close()
            if self._process is not None and self._process.poll() is None:
                bootstrap_due = self._bootstrap_recovery_due()
                proven_due = self._proven_recovery_due()
                if bootstrap_due or proven_due:
                    # Before the next normal request only: no recursive retry
                    # or extra request. Bootstrap is once per client; proven
                    # recovery requires fresh healthy evidence before reuse.
                    if bootstrap_due:
                        self._bootstrap_recovery_used = True
                    else:
                        self._proven_recovery_used = True
                    self.close()
            if self._process is None or self._process.poll() is not None:
                self.close()
                self._start()
            # Retain a matched process/queue pair if close() clears public state.
            process, responses = self._process, self._responses
            # The first playback includes registration and the source's two
            # SDK initialization exchanges. Once validated, use the shorter
            # ordinary episode budget. close() still interrupts either wait.
            timeout_ms = (PLAYBACK_WARM_TIMEOUT_MS if self._worker_proven
                          else PLAYBACK_BOOTSTRAP_TIMEOUT_MS)
        self._counter += 1
        identifier = self._counter
        try:
            process.stdin.write(json.dumps({"id": identifier,
                                           **({"video_ids": video_ids} if batch else {"video_id": video_ids[0]}),
                                           "provider": self._provider,
                                           "quality": quality, "timeout_ms": timeout_ms}) + "\n")
            process.stdin.flush()
            line = responses.get(timeout=timeout_ms / 1000 + 10)
            if line is None:
                raise ValueError("provider exited")
            response = json.loads(line)
            if not isinstance(response, dict) or type(response.get("id")) is not int or response.get("id") != identifier:
                raise ValueError("response mismatch")
        except (OSError, ValueError, queue.Empty):
            self.close()
            raise SourceError("Bộ đọc nguồn phát chưa phản hồi (PROVIDER_UNAVAILABLE).", code="PROVIDER_UNAVAILABLE",
                              retryable=True, source_wide=True) from None
        if response.get("ok") is not True:
            # The provider sanitizes upstream errors; do not log response payloads.
            payload = response.get("error")
            error = _playback_error(payload)
            if (isinstance(payload, dict) and payload.get("worker_fatal") is True
                    and payload.get("code") in {"RUNTIME_ERROR", "ETIMEDOUT", "ERR_CANCELED",
                                                "INVALID_RESPONSE", "RESPONSE_TOO_LARGE"}
                    and not any(key in payload for key in (
                        "status", "registration_failure", "network_failure", "retry_after",
                        "retry_after_seconds", "retry_after_present"))):
                # A dead private helper cannot recover inside this worker.
                # Release it; the next queued request starts normally after
                # the queue's delay. A server refusal/wait never triggers it.
                self.close()
                error.retryable = error.source_wide = True
            for video_id in video_ids:
                self._record_worker_error(process, video_id, error)
            raise error
        return process, response

    def _validated_media(self, process, video_id, quality, media):
        proven_recovery_was_blocked = True
        proven_health_before_validation = (None, set())
        with self._state_lock:
            if self._process is process:
                # A malformed success or unavailable resolution is not an
                # EMPTY bootstrap failure. Full proof is set after validation.
                self._bootstrap_recovery_blocked = True
                proven_recovery_was_blocked = self._proven_recovery_blocked
                self._proven_recovery_blocked = True
                # Invalid media breaks the healthy streak. Restore this
                # snapshot only after every media check below has passed.
                proven_health_before_validation = (self._proven_healthy_since, self._proven_healthy_ids)
                self._clear_proven_health()
        if (not isinstance(media, dict) or not isinstance(media.get("url"), str) or not media.get("url")
                or media.get("source") != "app" or media.get("vid") != video_id):
            raise SourceError("Nguồn app chưa trả về video hợp lệ.")
        key = media.get("contentKey")
        if key is not None and (not isinstance(key, str) or not re.fullmatch(r"[a-fA-F0-9]{32}", key)):
            raise SourceError("Nguồn app chưa trả về thông tin giải mã hợp lệ.")
        try:
            target = urlsplit(media["url"])
            port = target.port
        except (TypeError, ValueError):
            raise SourceError("Nguồn app trả về địa chỉ video không được hỗ trợ.") from None
        if (target.scheme != "https" or target.username or target.password
                or port not in {None, 443}
                or not any(target.hostname == host or (target.hostname or "").endswith("." + host)
                           for host in ("qznovelvod.com", "fqnovelvod.com", "douyinvod.com"))):
            raise SourceError("Nguồn app trả về địa chỉ video không được hỗ trợ.")
        dimensions = (media.get("width"), media.get("height"))
        if (any(type(value) is not int or not 1 <= value <= 16384 for value in dimensions)
                or media.get("quality") != f"{min(dimensions)}p"
                or (quality == "1080p" and min(dimensions) != 1080)):
            raise _playback_error({"code": "QUALITY_UNAVAILABLE"})
        # Enforce the requested resolution again against decoded file data
        # before the downloader publishes it, not just the provider label.
        with self._state_lock:
            if self._process is process:
                self._worker_proven = True
                # Valid media ends the empty streak but cannot undo a hard
                # restriction. Only sustained health can clear a transport wait.
                self._proven_recovery_blocked = proven_recovery_was_blocked
                self._proven_empty_since = None
                self._proven_empty_ids.clear()
                self._proven_healthy_since, self._proven_healthy_ids = proven_health_before_validation
                self._record_proven_health(video_id)
        return {**media, "required_quality": "1080p" if min(dimensions) == 1080 else "native"}

    def resolve(self, video_id: str, *, quality: str = "prefer1080") -> dict:
        self._validate_selection([video_id], quality)
        with self._lock:
            process, response = self._request_locked([video_id], quality, batch=False)
            return self._validated_media(process, video_id, quality, response.get("media"))

    def resolve_many(self, video_ids, *, quality: str = "prefer1080") -> dict:
        self._validate_selection(video_ids, quality)
        video_ids = list(video_ids)
        with self._lock:
            process, response = self._request_locked(video_ids, quality, batch=True)
            rows = response.get("results")
            if not isinstance(rows, dict) or set(rows) - set(video_ids):
                error = _playback_error({"code": "INVALID_RESPONSE"})
                for video_id in video_ids:
                    self._record_worker_error(process, video_id, error)
                raise error
            results = {}
            for video_id in video_ids:
                row = rows.get(video_id)
                try:
                    if not isinstance(row, dict):
                        raise _playback_error({"code": "MISSING_MODEL"})
                    if row.get("ok") is not True:
                        # Use the same fatal IPC/cooldown handling as a whole
                        # request, with a separate SourceError for each episode.
                        self._raise_entry_error(process, video_id, row.get("error"))
                    results[video_id] = self._validated_media(process, video_id, quality, row.get("media"))
                except SourceError as error:
                    self._record_worker_error(process, video_id, error)
                    results[video_id] = error
            if not any(isinstance(value, dict) for value in results.values()):
                for error in results.values():
                    if error.source_wide:
                        raise error
            return results

    def _raise_entry_error(self, process, video_id, payload):
        error = _playback_error(payload)
        if (isinstance(payload, dict) and payload.get("worker_fatal") is True
                and payload.get("code") in {"RUNTIME_ERROR", "ETIMEDOUT", "ERR_CANCELED", "INVALID_RESPONSE", "RESPONSE_TOO_LARGE"}
                and not any(key in payload for key in ("status", "registration_failure", "network_failure", "retry_after", "retry_after_seconds", "retry_after_present"))):
            self.close()
            error.retryable = error.source_wide = True
        raise error


_client = PlaybackClient()
atexit.register(_client.close)


def resolve_episode(series: Series, episode: Episode) -> dict:
    if (episode.number < 1 or episode.number > len(series.episodes)
            or series.episodes[episode.number - 1] != episode or not episode.available):
        raise SourceError("Tập được chọn không nằm trong danh sách của bộ phim.")
    quality = series.quality if series.quality in ("prefer1080", "1080p") else "prefer1080"
    return _client.resolve(episode.video_id, quality=quality)


def resolve_episodes(series: Series, episodes) -> dict:
    if not isinstance(episodes, (list, tuple)) or not 1 <= len(episodes) <= 10:
        raise SourceError("Mỗi nhóm tải cần từ 1 đến 10 tập.")
    for episode in episodes:
        if (not isinstance(episode, Episode) or episode.number < 1 or episode.number > len(series.episodes)
                or series.episodes[episode.number - 1] != episode or not episode.available):
            raise SourceError("Tập được chọn không nằm trong danh sách của bộ phim.")
    quality = series.quality if series.quality in ("prefer1080", "1080p") else "prefer1080"
    return _client.resolve_many([episode.video_id for episode in episodes], quality=quality)


def close_playback_client():
    _client.close()
