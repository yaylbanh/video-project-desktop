"""Public Hongguo live-action catalogue monitor and its durable local state.

The first successful, complete catalogue crawl establishes a silent baseline.
"New" subsequently means an ID first discovered by this monitor, not a verified
release date. No private API, login, or video download is used.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
import json
import logging
import math
import ntpath
import os
from pathlib import Path
import re
import sqlite3
import time
import unicodedata
import hashlib
from contextlib import ExitStack
from typing import Callable, Iterator
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from urllib.parse import urlsplit, parse_qs


CONTENT_TYPES = {"real-drama": "Phim người đóng", "comic-drama": "Phim hoạt hình", "ai-drama": "Phim AI"}
EVENT_KINDS = {"new_title": "new_movie", "episodes": "episode_update", "season": "new_season"}
CATALOGUE_URL = "https://hongguoduanju.com/category/real-drama"
DEFAULT_SETTINGS = {"enabled": False, "times": ["09:00", "21:00"], "content_types": ["real-drama"], "deep_search": False,
                    "agent_enabled": False, "agent_batch_size": 12, "agent_min_remaining_percent": 20,
                    "agent_cli_path": ""}
MAX_PAGES = 250
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
REQUEST_TIMEOUT = 25
MAX_DATE_RECOVERIES_PER_SCAN = 10
MAX_RANK_DATE_LOOKUPS = 200
RANK_NEW_DAYS = 30
RANK_DEFAULT_GENRES = 6
RELEASE_WINDOW_DAYS = 7
# Hongguo often creates a title's ID weeks before it goes public (seen: 33 days).
RELEASE_LOOKBACK_DAYS = 45
MAX_RELEASE_LOOKUPS = 800
# Older IDs with no known first-visible day, checked once each, newest first.
MAX_RELEASE_PROBES = 500
RELEASE_FRESH_SECONDS = 2 * 3600
MAX_ORIENTATION_LOOKUPS = 400
SEARCH_CACHE_TTL = 11 * 60 * 60
SEARCH_FAILURE_BACKOFF = 5 * 60
SEARCH_CIRCUIT_FAILURES = 5
Progress = Callable[[str], None]
logger = logging.getLogger(__name__)


class MonitorError(RuntimeError):
    """A failed scan that must not replace the previous catalogue state."""


class CatalogueChanged(MonitorError):
    """Pagination changed during a crawl; retry the entire snapshot."""


class CatalogueSnapshot(list):
    """A list of public records with any bounded upstream count discrepancies."""
    def __init__(self, movies: list[dict], warnings: list[str], advertised_total: int) -> None:
        super().__init__(movies)
        self.warnings = warnings
        self.advertised_total = advertised_total


def genres_match(genres: list[str], tags: list[str]) -> bool:
    """True when the tags hit a chosen genre and none of the "-" excluded ones."""
    wanted = {genre for genre in genres if not genre.startswith("-")}
    excluded = {genre.lstrip("-").strip() for genre in genres if genre.startswith("-")}
    return bool(wanted & set(tags)) and not excluded & set(tags)


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _source_date_backoff(attempts: int) -> int:
    """Retry unresolved post-baseline details after 1h, 2h, 4h ... at most daily."""
    return 0 if attempts <= 0 else min(24 * 60 * 60, 60 * 60 * (2 ** min(attempts - 1, 5)))


def local_library_snapshot(root: Path) -> list[dict]:
    from hongguo_watch import LocalLibrary
    return LocalLibrary(root).snapshot()


def match_local_catalogue(entries: list[dict], movies: list[dict]) -> dict:
    from hongguo_watch import match_catalogue
    return match_catalogue(entries, movies)


def _search_key(text: str) -> str:
    return "".join(character for character in unicodedata.normalize("NFKC", text).casefold()
                   if unicodedata.category(character)[0] in {"L", "N"})


def _search_family_priority(entries: list[dict], stable_index: int) -> tuple[int, int, int, int]:
    """Prefer recently downloaded source material; project numbers only order work."""
    newest_day = 0
    newest_project = (0, 0)
    for entry in entries:
        date = re.search(r"\b(20\d{2})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})",
                         str(entry.get("source_visible_text", "")))
        if date:
            try:
                newest_day = max(newest_day, datetime(*(int(value) for value in date.groups())).toordinal())
            except ValueError:
                pass
        # This is a queue priority, never a season or an episode count.
        project = re.match(r"^\s*(\d{1,4})(?:[.,-](\d{1,3}))?(?:[.\s_-]+|(?=[\u3400-\u9fff]))",
                           str(entry.get("folder_name", "")))
        if project:
            newest_project = max(newest_project, (int(project.group(1)), int(project.group(2) or 0)))
    return (-newest_day, -newest_project[0], -newest_project[1], stable_index)


def _folder_path_key(value: object) -> str:
    """Compare stored Windows folder paths without touching the filesystem."""
    if not isinstance(value, (str, Path)) or not str(value).strip():
        return ""
    value = str(value).replace("/", "\\")
    unc = value.startswith("\\\\")
    value = re.sub(r"\\+", lambda _match: "\\", value)
    if unc:
        value = "\\" + value
    return ntpath.normcase(ntpath.normpath(value))


def _search_cache_key(base: str, selected: list[str]) -> str:
    return hashlib.sha256(json.dumps([base, sorted(selected)], ensure_ascii=False).encode("utf-8")).hexdigest()


def _positive_int(value: object, label: str, *, allow_zero: bool = False) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise MonitorError(f"Hongguo trả về {label} không hợp lệ.")
    if value < (0 if allow_zero else 1):
        raise MonitorError(f"Hongguo trả về {label} không hợp lệ.")
    return value


def parse_catalogue_page(html: str, expected_page: int, content_type: str = "real-drama") -> dict:
    """Parse and validate the public server-rendered data, without executing JS."""
    marker = re.search(r"\b_ROUTER_DATA\s*=\s*", html)
    if marker is None:
        raise MonitorError("Không đọc được danh mục Hongguo; trang có thể đã đổi hoặc yêu cầu xác minh.")
    try:
        root, _ = json.JSONDecoder().raw_decode(html[marker.end():].lstrip())
        data = root["loaderData"]["category_$"]
        pagination = data["pagination"]
        category = data["categoryRoute"]["contentType"]
        raw_movies = data["recommendList"]
    except (ValueError, TypeError, KeyError) as exc:
        raise MonitorError("Cấu trúc dữ liệu danh mục Hongguo đã thay đổi.") from exc
    if content_type not in CONTENT_TYPES:
        raise MonitorError("Loại phim Hongguo chưa được hỗ trợ.")
    if data.get("isSuccess") is not True or category != content_type:
        raise MonitorError(f"Hongguo không trả về đúng danh mục {CONTENT_TYPES[content_type]} ({content_type}).")
    if not isinstance(pagination, dict) or not isinstance(raw_movies, list):
        raise MonitorError("Danh mục Hongguo thiếu thông tin phân trang.")
    total = _positive_int(pagination.get("total"), "tổng số phim")
    page_size = _positive_int(pagination.get("pageSize"), "số phim mỗi trang")
    total_pages = _positive_int(pagination.get("totalPages"), "tổng số trang")
    page_num = _positive_int(pagination.get("pageNum"), "số trang")
    if total_pages > MAX_PAGES or page_size > 200:
        raise MonitorError("Phân trang Hongguo vượt giới hạn an toàn; cần kiểm tra lại nguồn.")
    if total_pages != math.ceil(total / page_size) or page_num != expected_page:
        raise MonitorError("Hongguo trả về phân trang không nhất quán hoặc sai trang yêu cầu.")
    expected_count = min(page_size, total - (page_num - 1) * page_size)
    returned_count = len(raw_movies)
    # Hongguo can remove a hidden/unavailable record after counting its slots:
    # real-drama page 31 has consistently returned 23 valid records for 24 slots.
    # Accept one missing slot, but reject empty, oversized or more-underfilled
    # pages. The full crawl separately bounds the aggregate discrepancy.
    if expected_count <= 0 or not returned_count or not 0 <= expected_count - returned_count <= 1:
        raise CatalogueChanged(
            f"Trang Hongguo {page_num}/{total_pages}: dự kiến {expected_count} phim, "
            f"thực nhận {returned_count}; danh mục thiếu dữ liệu hoặc vừa thay đổi.")
    warnings = []
    if returned_count != expected_count:
        warnings.append(f"Trang {page_num}/{total_pages} của Hongguo hiển thị {returned_count}/{expected_count} vị trí phim.")
    movies = []
    ids = set()
    for raw in raw_movies:
        if not isinstance(raw, dict):
            raise MonitorError("Có mục phim Hongguo không hợp lệ.")
        series_id = raw.get("series_id")
        title = raw.get("series_name")
        tags = raw.get("tags")
        cover = raw.get("series_cover", "")
        intro = raw.get("series_intro", "")
        if not isinstance(series_id, str) or not re.fullmatch(r"\d{1,32}", series_id):
            raise MonitorError("Có phim Hongguo thiếu mã định danh hợp lệ.")
        if not isinstance(title, str) or not title.strip():
            raise MonitorError("Có phim Hongguo thiếu tên.")
        if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
            raise MonitorError("Có phim Hongguo thiếu thông tin thể loại.")
        if not isinstance(cover, str) or not isinstance(intro, str):
            raise MonitorError("Có phim Hongguo có mô tả không hợp lệ.")
        if cover and not cover.startswith("https://"):
            raise MonitorError("Địa chỉ ảnh phim Hongguo không hợp lệ.")
        episode_count = _positive_int(raw.get("episode_cnt"), "số tập", allow_zero=True)
        if series_id in ids:
            raise CatalogueChanged("Hongguo trả về mã phim lặp trong cùng một trang.")
        ids.add(series_id)
        movies.append({
            "series_id": series_id,
            "title": title.strip(),
            "cover_url": cover,
            "intro": intro,
            "tags": tags,
            "episode_count": episode_count,
            "content_type": content_type,
            "url": f"https://hongguoduanju.com/detail?series_id={series_id}",
        })
    return {"movies": movies, "warnings": warnings, "pagination": {
        "total": total, "pageSize": page_size, "totalPages": total_pages, "pageNum": page_num,
    }}


def fetch_catalogue_page(page: int, content_type: str = "real-drama") -> dict:
    if content_type not in CONTENT_TYPES:
        raise MonitorError("Loại phim Hongguo chưa được hỗ trợ.")
    catalogue_url = f"https://hongguoduanju.com/category/{content_type}"
    url = catalogue_url if page == 1 else f"{catalogue_url}?page={page}"
    request = Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) VideoProjectManager/1.0",
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.5",
    })
    last_error: Exception | None = None
    for attempt in range(3):
        try:
            with urlopen(request, timeout=REQUEST_TIMEOUT) as response:
                if response.status != 200:
                    raise MonitorError(f"Hongguo trả về HTTP {response.status} ở trang {page}.")
                if response.url.split("?", 1)[0] != catalogue_url:
                    raise MonitorError("Hongguo chuyển hướng khỏi danh mục phim yêu cầu.")
                body = response.read(MAX_RESPONSE_BYTES + 1)
                if len(body) > MAX_RESPONSE_BYTES:
                    raise MonitorError("Trang danh mục Hongguo lớn bất thường.")
                html = body.decode("utf-8")
            return parse_catalogue_page(html, page, content_type)
        except HTTPError as exc:
            last_error = exc
            if exc.code not in (408, 429, 500, 502, 503, 504):
                break
        except (URLError, TimeoutError, OSError, UnicodeDecodeError) as exc:
            last_error = exc
        if attempt < 2:
            time.sleep(0.75 * (attempt + 1))
    raise MonitorError(f"Không tải được trang {page} của Hongguo: {last_error}") from last_error


def parse_source_visible_at(html: str, expected_id: str) -> str | None:
    """Return the site's first-visible timestamp, which is not a release-date guarantee."""
    marker = re.search(r"\b_ROUTER_DATA\s*=\s*", html)
    if marker is None:
        raise MonitorError("Trang chi tiết Hongguo thiếu dữ liệu ngày hiển thị.")
    try:
        root, _ = json.JSONDecoder().raw_decode(html[marker.end():].lstrip())
        detail = root["loaderData"]["detail_page"]["seriesDetail"]
        actual_id = detail.get("series_id")
        value = detail.get("first_visible_time")
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise MonitorError("Không đọc được ngày hiển thị đầu tiên từ chi tiết Hongguo.") from exc
    if actual_id is not None and str(actual_id) != expected_id:
        raise MonitorError("Hongguo trả về chi tiết của một mã phim khác.")
    if value in (None, "", "0", 0):
        return None
    if isinstance(value, bool) or not isinstance(value, (str, int)) or not str(value).isdigit():
        raise MonitorError("Ngày hiển thị đầu tiên trên Hongguo không hợp lệ.")
    timestamp = int(value)
    if not 946684800 <= timestamp <= int(time.time()) + 7 * 24 * 60 * 60:
        raise MonitorError("Ngày hiển thị đầu tiên trên Hongguo vượt phạm vi hợp lý.")
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="seconds")


def fetch_source_visible_at(series_id: str) -> str | None:
    if not re.fullmatch(r"\d{1,32}", series_id):
        raise MonitorError("Mã phim không hợp lệ khi tra ngày hiển thị đầu tiên.")
    request = Request(f"https://hongguoduanju.com/detail?series_id={series_id}", headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) VideoProjectManager/1.0",
        "Accept": "text/html,application/xhtml+xml",
    })
    last_error: Exception | None = None
    for attempt in range(2):
        try:
            with urlopen(request, timeout=15) as response:
                if response.status != 200 or not response.url.startswith("https://hongguoduanju.com/detail?"):
                    raise MonitorError("Hongguo không trả về trang chi tiết phim yêu cầu.")
                body = response.read(MAX_RESPONSE_BYTES + 1)
                if len(body) > MAX_RESPONSE_BYTES:
                    raise MonitorError("Trang chi tiết phim Hongguo lớn bất thường.")
                html = body.decode("utf-8")
            return parse_source_visible_at(html, series_id)
        except (URLError, TimeoutError, OSError, UnicodeDecodeError) as exc:
            last_error = exc
            if attempt == 0:
                time.sleep(0.5)
    raise MonitorError(f"Không tra được ngày hiển thị đầu tiên của phim {series_id}: {last_error}") from last_error


def parse_watched_movie(html: str, known_movie: dict) -> dict:
    """Validate a watched detail page, preserving its catalogue-verified type.

    The detail SSR currently has no category field. This function never assigns
    a category to an unknown ID: callers supply an already stored movie from an
    enabled category, and the exact response ID must match it.
    """
    expected_id = known_movie["series_id"]
    expected_type = known_movie.get("content_type")
    if expected_type not in CONTENT_TYPES:
        raise MonitorError("Bộ đang theo dõi chưa có loại phim được xác minh từ danh mục.")
    marker = re.search(r"\b_ROUTER_DATA\s*=\s*", html)
    if marker is None:
        raise MonitorError("Trang chi tiết bộ đang theo dõi thiếu dữ liệu.")
    try:
        root, _ = json.JSONDecoder().raw_decode(html[marker.end():].lstrip())
        route = root["loaderData"]["detail_page"]
        raw = route["seriesDetail"]
    except (ValueError, TypeError, KeyError) as exc:
        raise MonitorError("Cấu trúc chi tiết bộ đang theo dõi đã thay đổi.") from exc
    if route.get("isSuccess") is not True or not isinstance(raw, dict) or raw.get("series_id") != expected_id:
        raise MonitorError("Chi tiết Hongguo không đúng mã bộ phim đang theo dõi.")
    reported_type = raw.get("content_type", raw.get("contentType"))
    if reported_type is not None and reported_type != expected_type:
        raise MonitorError("Loại phim trong trang chi tiết mâu thuẫn với danh mục đã xác minh.")
    title = raw.get("series_name")
    tags = raw.get("tags")
    cover = raw.get("series_cover", "")
    intro = raw.get("series_intro", "")
    if (not isinstance(title, str) or not title.strip() or not isinstance(tags, list)
            or not all(isinstance(tag, str) for tag in tags) or not isinstance(cover, str)
            or (cover and not cover.startswith("https://")) or not isinstance(intro, str)):
        raise MonitorError("Chi tiết Hongguo thiếu tên, thể loại hoặc mô tả hợp lệ.")
    count = _positive_int(raw.get("episode_cnt"), "số tập bộ đang theo dõi")
    source_visible_at = known_movie.get("source_visible_at")
    try:
        source_visible_at = parse_source_visible_at(html, expected_id) or source_visible_at
    except MonitorError:
        pass
    return {**known_movie, "title": title.strip(), "tags": tags, "intro": intro,
            "cover_url": cover, "episode_count": count, "source_visible_at": source_visible_at}


def fetch_watched_movie(known_movie: dict) -> dict:
    series_id = known_movie.get("series_id", "")
    if not isinstance(series_id, str) or not re.fullmatch(r"\d{1,32}", series_id):
        raise MonitorError("Mã bộ đang theo dõi không hợp lệ.")
    request = Request(f"https://hongguoduanju.com/detail?series_id={series_id}", headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) VideoProjectManager/1.0",
        "Accept": "text/html,application/xhtml+xml",
    })
    last_error: Exception | None = None
    for attempt in range(2):
        try:
            with urlopen(request, timeout=15) as response:
                if response.status != 200 or not response.url.startswith("https://hongguoduanju.com/detail?"):
                    raise MonitorError("Hongguo không trả về chi tiết bộ đang theo dõi.")
                body = response.read(MAX_RESPONSE_BYTES + 1)
                if len(body) > MAX_RESPONSE_BYTES:
                    raise MonitorError("Trang chi tiết bộ đang theo dõi lớn bất thường.")
                return parse_watched_movie(body.decode("utf-8"), known_movie)
        except (URLError, TimeoutError, OSError, UnicodeDecodeError) as exc:
            last_error = exc
            if not attempt:
                time.sleep(0.5)
    raise MonitorError(f"Không tải được chi tiết bộ đang theo dõi {series_id}: {last_error}") from last_error


def parse_agent_detail(html: str, expected_id: str) -> dict:
    """Read current official facts without adopting the model's genre or count."""
    marker = re.search(r"\b_ROUTER_DATA\s*=\s*", html)
    if marker is None:
        raise MonitorError("Trang nguồn không có dữ liệu chi tiết phim để xác minh AI.")
    try:
        root, _ = json.JSONDecoder().raw_decode(html[marker.end():].lstrip())
        route = root["loaderData"]["detail_page"]
        raw = route["seriesDetail"]
    except (ValueError, TypeError, KeyError) as exc:
        raise MonitorError("Không đọc được chi tiết phim do AI đề xuất.") from exc
    if route.get("isSuccess") is not True or not isinstance(raw, dict) or raw.get("series_id") != expected_id:
        raise MonitorError("Nguồn chi tiết không khớp mã phim AI đề xuất.")
    title, tags = raw.get("series_name"), raw.get("tags")
    cover, intro = raw.get("series_cover", ""), raw.get("series_intro", "")
    if (not isinstance(title, str) or not title.strip() or not isinstance(tags, list)
            or not all(isinstance(tag, str) for tag in tags) or not isinstance(intro, str)
            or not isinstance(cover, str) or (cover and not cover.startswith("https://"))):
        raise MonitorError("Nguồn chi tiết thiếu tên, ảnh hoặc thể loại hợp lệ.")
    count = _positive_int(raw.get("episode_cnt"), "số tập nguồn xác minh AI", allow_zero=True)
    content_type = raw.get("content_type", raw.get("contentType"))
    if content_type not in CONTENT_TYPES:
        content_type = next((kind for label, kind in (("AI剧", "ai-drama"), ("漫剧", "comic-drama"),
                                                      ("真人剧", "real-drama")) if label in tags), None)
    visible = None
    try:
        visible = parse_source_visible_at(html, expected_id)
    except MonitorError:
        pass
    return {"series_id": expected_id, "title": title.strip(), "tags": tags, "episode_count": count,
            "cover_url": cover, "intro": intro, "source_visible_at": visible,
            "content_type": content_type, "url": f"https://hongguoduanju.com/detail?series_id={expected_id}"}


def fetch_agent_detail(series_id: str) -> dict:
    if not isinstance(series_id, str) or not re.fullmatch(r"\d{1,32}", series_id):
        raise MonitorError("Mã phim AI đề xuất không hợp lệ.")
    request = Request(f"https://hongguoduanju.com/detail?series_id={series_id}", headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) VideoProjectManager/1.0",
        "Accept": "text/html,application/xhtml+xml",
    })
    last_error: Exception | None = None
    for attempt in range(2):
        try:
            with urlopen(request, timeout=15) as response:
                if response.status != 200 or not response.url.startswith("https://hongguoduanju.com/detail?"):
                    raise MonitorError("Hongguo không trả về nguồn chi tiết AI đề xuất.")
                body = response.read(MAX_RESPONSE_BYTES + 1)
                if len(body) > MAX_RESPONSE_BYTES:
                    raise MonitorError("Nguồn chi tiết AI đề xuất lớn bất thường.")
                return parse_agent_detail(body.decode("utf-8"), series_id)
        except (URLError, TimeoutError, OSError, UnicodeDecodeError) as exc:
            last_error = exc
            if not attempt:
                time.sleep(0.5)
    raise MonitorError(f"Chưa xác minh được phim AI đề xuất {series_id}: {last_error}") from last_error


def refresh_watched_movies(movies: list[dict], progress: Progress | None = None) -> tuple[list[dict], list[str]]:
    refreshed = []
    warnings = []
    if not movies:
        return refreshed, warnings
    if progress is not None:
        progress(f"Đang dò trực tiếp {len(movies)} bộ đã ghép, nằm ngoài các trang danh mục…")
    with ThreadPoolExecutor(max_workers=3, thread_name_prefix="hongguo-watch") as pool:
        futures = {pool.submit(fetch_watched_movie, movie): movie for movie in movies}
        for future in as_completed(futures):
            movie = futures[future]
            try:
                refreshed.append(future.result())
            except Exception as exc:
                warning = f"Chưa dò được tập mới của {movie['title']} ({movie['series_id']}): {exc}; giữ mốc tập trước."
                warnings.append(warning)
                logger.warning(warning)
    return refreshed, warnings


def enrich_source_dates(movies: list[dict], progress: Progress | None = None) -> tuple[dict[str, str | None], list[str]]:
    """Optional detail lookups must never discard successfully discovered movie IDs."""
    dates: dict[str, str | None] = {}
    warnings: list[str] = []
    if not movies:
        return dates, warnings
    if progress is not None:
        progress(f"Đang tra ngày hiển thị đầu tiên cho {len(movies)} phim mới phát hiện…")
    with ThreadPoolExecutor(max_workers=3, thread_name_prefix="hongguo-date") as pool:
        futures = {pool.submit(fetch_source_visible_at, movie["series_id"]): movie["series_id"] for movie in movies}
        for future in as_completed(futures):
            series_id = futures[future]
            try:
                dates[series_id] = future.result()
            except Exception as exc:
                dates[series_id] = None
                warning = f"Không tra được ngày hiển thị đầu tiên của phim {series_id}: {exc}"
                warnings.append(warning)
                logger.warning(warning)
    return dates, warnings


def crawl_catalogue(progress: Progress | None = None, content_type: str = "real-drama") -> list[dict]:
    """Collect every page, rejecting partial or inconsistent catalogue snapshots."""
    def report(message: str) -> None:
        if progress is not None:
            progress(f"{CONTENT_TYPES[content_type]}: {message}")

    def fetch(page: int) -> dict:
        # Preserve the original one-argument helper for the default category.
        return fetch_catalogue_page(page) if content_type == "real-drama" else fetch_catalogue_page(page, content_type)

    if content_type not in CONTENT_TYPES:
        raise MonitorError("Loại phim Hongguo chưa được hỗ trợ.")

    for snapshot_attempt in range(2):
        try:
            first = fetch(1)
            pagination = first["pagination"]
            pages = {1: first["movies"]}
            page_warnings = list(first.get("warnings", []))
            total_pages = pagination["totalPages"]
            report(f"Đang dò Hongguo: 1/{total_pages} trang…")
            with ThreadPoolExecutor(max_workers=3, thread_name_prefix="hongguo") as pool:
                futures = {pool.submit(fetch, page): page for page in range(2, total_pages + 1)}
                try:
                    for future in as_completed(futures):
                        page = futures[future]
                        result = future.result()
                        current = result["pagination"]
                        if any(current[key] != pagination[key] for key in ("total", "pageSize", "totalPages")):
                            raise CatalogueChanged("Danh mục Hongguo đổi số trang trong lúc dò.")
                        pages[page] = result["movies"]
                        page_warnings.extend(result.get("warnings", []))
                        report(f"Đang dò Hongguo: {len(pages)}/{total_pages} trang…")
                except BaseException:
                    for future in futures:
                        future.cancel()
                    raise
            movies = [movie for page in range(1, total_pages + 1) for movie in pages[page]]
            if len({movie["series_id"] for movie in movies}) != len(movies):
                raise CatalogueChanged("Danh mục Hongguo có mã phim lặp giữa các trang; cần dò lại.")
            missing = pagination["total"] - len(movies)
            max_missing = min(total_pages, max(2, math.ceil(pagination["total"] * 0.01)))
            if missing < 0 or missing > max_missing:
                raise CatalogueChanged(
                    f"Hongguo thông báo {pagination['total']} vị trí nhưng thực nhận {len(movies)} phim "
                    f"sau {total_pages}/{total_pages} trang; sai lệch vượt giới hạn {max_missing}.")
            if missing:
                warning = (f"Đã đọc đủ {total_pages}/{total_pages} trang Hongguo: {len(movies)} phim công khai "
                           f"trên {pagination['total']} vị trí; nguồn có {missing} vị trí không hiển thị phim.")
                page_warnings.insert(0, warning)
                logger.warning(warning)
            return CatalogueSnapshot(movies, page_warnings, pagination["total"])
        except CatalogueChanged:
            if snapshot_attempt:
                raise
            report("Danh mục vừa thay đổi; đang dò lại để tránh bỏ sót phim…")
            time.sleep(1)
    raise MonitorError("Không lấy được danh mục Hongguo hoàn chỉnh.")


@contextmanager
def _scan_lock(path: Path) -> Iterator[bool]:
    """OS file locks are released automatically even after a crashed scan."""
    handle = path.open("a+b")
    locked = False
    try:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except (BlockingIOError, OSError):
            pass
        yield locked
    finally:
        if locked:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


class MovieStore:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "hongguo.sqlite3"
        self.lock_path = self.data_dir / "hongguo-scan.lock"
        self.notification_lock_path = self.data_dir / "hongguo-notify.lock"
        with self._connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS movies (
                    series_id TEXT PRIMARY KEY, title TEXT NOT NULL, cover_url TEXT NOT NULL,
                    intro TEXT NOT NULL, tags_json TEXT NOT NULL, episode_count INTEGER NOT NULL,
                    first_seen TEXT NOT NULL, last_seen TEXT NOT NULL, is_new INTEGER NOT NULL DEFAULT 0,
                    source_visible_at TEXT, source_date_eligible INTEGER NOT NULL DEFAULT 0,
                    source_date_attempts INTEGER NOT NULL DEFAULT 0, source_date_last_attempt INTEGER,
                    content_type TEXT NOT NULL DEFAULT 'real-drama', origin TEXT NOT NULL DEFAULT 'catalogue'
                );
                CREATE TABLE IF NOT EXISTS notification_outbox (
                    series_id TEXT PRIMARY KEY REFERENCES movies(series_id),
                    created_at TEXT NOT NULL, notified_at TEXT
                );
                CREATE TABLE IF NOT EXISTS watch_episode_state (
                    series_id TEXT PRIMARY KEY REFERENCES movies(series_id),
                    initial_count INTEGER NOT NULL, last_count INTEGER NOT NULL,
                    high_water_count INTEGER NOT NULL, last_checked TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS watch_updates (
                    event_key TEXT PRIMARY KEY, kind TEXT NOT NULL,
                    series_id TEXT NOT NULL REFERENCES movies(series_id),
                    payload_json TEXT NOT NULL, created_at TEXT NOT NULL,
                    is_new INTEGER NOT NULL DEFAULT 1, notified_at TEXT
                );
                CREATE TABLE IF NOT EXISTS watch_search_cache (
                    cache_key TEXT PRIMARY KEY, query TEXT NOT NULL,
                    result_json TEXT NOT NULL DEFAULT '{}', checked_at INTEGER,
                    last_attempt INTEGER, last_error TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS watch_agent_cache (
                    cache_key TEXT PRIMARY KEY, family_key TEXT NOT NULL, query TEXT NOT NULL,
                    result_json TEXT NOT NULL DEFAULT '{}', checked_at INTEGER,
                    last_attempt INTEGER, last_error TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS watch_agent_reviews (
                    review_id TEXT PRIMARY KEY, family_key TEXT NOT NULL, query TEXT NOT NULL,
                    payload_json TEXT NOT NULL, reason TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'needs_review',
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS rank_snapshots (
                    snapshot_date TEXT NOT NULL, content_type TEXT NOT NULL, series_id TEXT NOT NULL,
                    position INTEGER NOT NULL, heat INTEGER NOT NULL, score REAL, collects INTEGER, likes INTEGER,
                    is_new_badge INTEGER NOT NULL DEFAULT 0, fetched_at TEXT NOT NULL,
                    PRIMARY KEY (snapshot_date, content_type, series_id)
                );
                CREATE TABLE IF NOT EXISTS rank_series (
                    series_id TEXT PRIMARY KEY, content_type TEXT NOT NULL, title TEXT NOT NULL,
                    tags_json TEXT NOT NULL, cover_url TEXT NOT NULL DEFAULT '',
                    first_ranked TEXT NOT NULL, last_ranked TEXT NOT NULL, source_visible_at TEXT,
                    date_attempts INTEGER NOT NULL DEFAULT 0, notify INTEGER NOT NULL DEFAULT 0, notified_at TEXT
                );
                CREATE TABLE IF NOT EXISTS release_stats (
                    snapshot_date TEXT NOT NULL, series_id TEXT NOT NULL, source_visible_at TEXT,
                    heat INTEGER, likes INTEGER, collects INTEGER, score REAL, rating_count INTEGER,
                    fetched_at TEXT NOT NULL, PRIMARY KEY (snapshot_date, series_id)
                );
                CREATE TABLE IF NOT EXISTS release_series (
                    series_id TEXT PRIMARY KEY, content_type TEXT NOT NULL, title TEXT NOT NULL,
                    tags_json TEXT NOT NULL, cover_url TEXT NOT NULL DEFAULT '', episode_count INTEGER,
                    first_found TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS series_orientation (
                    series_id TEXT PRIMARY KEY, width INTEGER NOT NULL, height INTEGER NOT NULL,
                    checked_at TEXT NOT NULL
                );
            """)
            columns = {row["name"] for row in db.execute("PRAGMA table_info(movies)")}
            migrations = {
                "source_visible_at": "TEXT",
                "source_date_eligible": "INTEGER NOT NULL DEFAULT 0",
                "source_date_attempts": "INTEGER NOT NULL DEFAULT 0",
                "source_date_last_attempt": "INTEGER",
                "content_type": "TEXT NOT NULL DEFAULT 'real-drama'",
                "origin": "TEXT NOT NULL DEFAULT 'catalogue'",
            }
            for name, declaration in migrations.items():
                if name in columns:
                    continue
                try:
                    db.execute(f"ALTER TABLE movies ADD COLUMN {name} {declaration}")
                except sqlite3.OperationalError as exc:
                    if "duplicate column name" not in str(exc).lower():
                        raise
            # An outbox entry exists only for an ID discovered after baseline.
            # This also recovers eligibility for rows saved by the earlier schema.
            db.execute("UPDATE movies SET source_date_eligible=1 WHERE source_date_eligible=0 "
                       "AND series_id IN (SELECT series_id FROM notification_outbox)")
            for old_kind, new_kind in EVENT_KINDS.items():
                db.execute("UPDATE watch_updates SET kind=? WHERE kind=?", (new_kind, old_kind))
            meta = self._read_meta(db)
            if "category_baselines" not in meta:
                self._set_meta(db, "category_baselines", {"real-drama": True} if meta.get("baseline_initialized") else {})

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(str(self.db_path), timeout=15)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _set_meta(db: sqlite3.Connection, key: str, value: object) -> None:
        db.execute("INSERT INTO meta(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                   (key, json.dumps(value, ensure_ascii=False)))

    @staticmethod
    def _read_meta(db: sqlite3.Connection) -> dict:
        return {row["key"]: json.loads(row["value"]) for row in db.execute("SELECT key,value FROM meta")}

    def settings(self) -> dict:
        with self._connection() as db:
            saved = self._read_meta(db).get("settings", {})
        return {**DEFAULT_SETTINGS, "times": list(DEFAULT_SETTINGS["times"]),
                "content_types": list(DEFAULT_SETTINGS["content_types"]), **saved}

    def save_settings(self, settings: dict) -> None:
        merged = {**self.settings(), **settings}
        times = merged.get("times")
        if not isinstance(merged.get("enabled"), bool):
            raise ValueError("Trạng thái tự động dò phải là bật hoặc tắt.")
        if not isinstance(merged.get("deep_search"), bool):
            raise ValueError("Trạng thái tra thêm theo tên phải là bật hoặc tắt.")
        if not isinstance(merged.get("agent_enabled"), bool):
            raise ValueError("Trạng thái AI agent phải là bật hoặc tắt.")
        batch = merged.get("agent_batch_size")
        if isinstance(batch, bool) or not isinstance(batch, int) or not 1 <= batch <= 30:
            raise ValueError("Mỗi lượt AI agent được kiểm tra từ 1 đến 30 nhóm phim.")
        minimum = merged.get("agent_min_remaining_percent")
        if isinstance(minimum, bool) or not isinstance(minimum, (int, float)) or not 0 <= minimum <= 100:
            raise ValueError("Ngưỡng hạn mức AI còn lại phải từ 0 đến 100 phần trăm.")
        if not isinstance(merged.get("agent_cli_path"), str):
            raise ValueError("Đường dẫn Codex CLI không hợp lệ.")
        if (not isinstance(times, list) or len(times) != 2 or len(set(str(value) for value in times)) != 2
                or not all(isinstance(value, str) and re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value) for value in times)):
            raise ValueError("Nhập hai giờ khác nhau theo dạng HH:MM, ví dụ 09:00 và 21:00.")
        merged["times"] = sorted(times)
        types = merged.get("content_types")
        if not isinstance(types, list) or not types or any(not isinstance(value, str) or value not in CONTENT_TYPES for value in types):
            raise ValueError("Chọn ít nhất một loại phim được hỗ trợ: người đóng, hoạt hình hoặc AI.")
        merged["content_types"] = list(dict.fromkeys(types))
        with self._connection() as db:
            self._set_meta(db, "settings", merged)

    @staticmethod
    def _movie(row: sqlite3.Row) -> dict:
        return {
            "series_id": row["series_id"], "title": row["title"], "cover_url": row["cover_url"],
            "intro": row["intro"], "tags": json.loads(row["tags_json"]),
            "episode_count": row["episode_count"], "first_seen": row["first_seen"],
            "is_new": bool(row["is_new"]),
            "source_visible_at": row["source_visible_at"],
            "source_date_attempts": row["source_date_attempts"],
            "source_date_last_attempt": row["source_date_last_attempt"],
            "content_type": row["content_type"],
            "origin": row["origin"],
            "url": f"https://hongguoduanju.com/detail?series_id={row['series_id']}",
        }

    def list_movies(self, only_new: bool = False, query: str = "", *, include_all_types: bool = False) -> list[dict]:
        with self._connection() as db:
            rows = db.execute("SELECT * FROM movies" + (" WHERE is_new=1" if only_new else "")
                              + " ORDER BY first_seen DESC, rowid DESC").fetchall()
        movies = [self._movie(row) for row in rows]
        selected = set(self.settings()["content_types"])
        if not include_all_types:
            movies = [movie for movie in movies if movie["content_type"] in selected]
        needle = unicodedata.normalize("NFKC", query).strip().casefold()
        compact = _search_key(query)
        if needle:
            movies = [movie for movie in movies if needle in unicodedata.normalize("NFKC", movie["title"] + " "
                      + movie["intro"] + " " + " ".join(movie["tags"])).casefold()
                      or (compact and compact in _search_key(movie["title"] + " " + " ".join(movie["tags"])))]
        return movies

    def mark_all_seen(self) -> None:
        with self._connection() as db:
            db.execute("UPDATE movies SET is_new=0 WHERE is_new=1")

    def sync_local_library(self, root: Path) -> dict:
        root = Path(root).resolve()
        if not root.is_dir():
            raise ValueError(f"Thư mục phim trên máy không tồn tại: {root}")
        entries = local_library_snapshot(root)
        if not isinstance(entries, list):
            raise MonitorError("Không đọc được danh sách phim trên máy.")
        with self._connection() as db:
            synced_meta = self._read_meta(db)
            links = synced_meta.get("watch_links", {})
        effective_entries = self._linked_entries(entries, links)
        selected = set(self.settings()["content_types"])
        matches = match_local_catalogue(effective_entries, [movie for movie in self.list_movies() if movie["content_type"] in selected])
        with self._connection() as db:
            self._set_meta(db, "watch_root", str(root))
            self._set_meta(db, "watch_entries", entries)
            self._set_meta(db, "watch_synced_at", _now())
            self._set_meta(db, "watch_matches", self._watch_counts(matches))
            if "watch_deleted_paths" in synced_meta:
                # A fresh filesystem snapshot can legitimately discover a new
                # download recreated at the same previously deleted path.
                present = {_folder_path_key(entry.get("folder_path")) for entry in entries}
                tombstones = [_folder_path_key(path) for path in self._read_meta(db).get("watch_deleted_paths", [])]
                self._set_meta(db, "watch_deleted_paths", sorted(set(tombstones) - present - {""}))
        return self.watch_summary()

    @staticmethod
    def _linked_entries(entries: list[dict], links: dict) -> list[dict]:
        effective = []
        for entry in entries:
            entry = dict(entry)
            override = links.get(entry.get("folder_path"))
            if override is not None:
                entry["metadata_series_id"] = entry.get("series_id")
                entry["series_id"] = override
                entry["link_override"] = True
            effective.append(entry)
        return effective

    def link_local(self, folder_path: str, series_id: str | None) -> None:
        with self._connection() as db:
            meta = self._read_meta(db)
            if not any(entry.get("folder_path") == folder_path for entry in meta.get("watch_entries", [])):
                raise ValueError("Thư mục này chưa có trong thư viện phim đang theo dõi.")
            links = dict(meta.get("watch_links", {}))
            if series_id is None:
                links.pop(folder_path, None)
            else:
                series_id = str(series_id)
                found = db.execute("SELECT content_type FROM movies WHERE series_id=?", (series_id,)).fetchone()
                if found is None:
                    raise ValueError("Mã phim chưa có trong danh mục Hongguo đã dò.")
                selected = meta.get("settings", {}).get("content_types", DEFAULT_SETTINGS["content_types"])
                if found["content_type"] not in selected:
                    raise ValueError("Bộ phim này không thuộc loại phim hiện được chọn theo dõi.")
                links[folder_path] = series_id
            self._set_meta(db, "watch_links", links)

    def remove_deleted_local_folders(self, paths: list[str | Path]) -> dict:
        """Forget confirmed-deleted local folders without deleting files or catalogue history.

        Call only with folders successfully removed by the filesystem backend.
        Unknown historical paths remain attached to alerts unless the current
        library snapshot proves they belonged to this root and no longer remain.
        """
        from hongguo_watch import parse_title

        path_key = _folder_path_key

        def family_key(record: dict) -> str:
            base = record.get("base_title") or record.get("family_key")
            if base:
                return _search_key(str(base))
            title = record.get("title") or record.get("local_title")
            if title:
                return parse_title(str(title))["base_title"]
            return parse_title(ntpath.basename(str(record.get("folder_path", ""))), folder=True)["base_title"]

        counts = {key: 0 for key in ("removed_entries", "removed_links", "removed_updates", "updated_updates",
                                    "removed_search_cache", "removed_agent_cache", "removed_reviews", "updated_reviews")}
        if isinstance(paths, (str, Path)):
            paths = [paths]
        deleted = {path_key(path) for path in paths} - {""}
        if not deleted:
            return counts
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            meta = self._read_meta(db)
            tombstones = {path_key(path) for path in meta.get("watch_deleted_paths", [])}
            self._set_meta(db, "watch_deleted_paths", sorted((tombstones | deleted) - {""}))
            entries = meta.get("watch_entries", [])
            removed_entries = [entry for entry in entries if path_key(entry.get("folder_path")) in deleted]
            remaining = [entry for entry in entries if path_key(entry.get("folder_path")) not in deleted]
            counts["removed_entries"] = len(removed_entries)
            links = meta.get("watch_links", {})
            remaining_links = {path: value for path, value in links.items() if path_key(path) not in deleted}
            counts["removed_links"] = len(links) - len(remaining_links)
            remaining_by_path = {path_key(entry.get("folder_path")): entry for entry in remaining}
            remaining_by_family: dict[str, list[dict]] = {}
            for entry in remaining:
                remaining_by_family.setdefault(family_key(entry), []).append(entry)
            affected_families = {family_key(entry) for entry in removed_entries} - {""}
            root_key = path_key(meta.get("watch_root"))
            initialized = bool(root_key and isinstance(meta.get("watch_entries"), list))

            def prune_payload(payload: dict, family: str) -> tuple[str, dict]:
                raw_folders = payload.get("local_folders", [])
                folders = [path for path in raw_folders if path_key(path)] if isinstance(raw_folders, list) else []
                touched = any(path_key(path) in deleted for path in folders)
                if not touched:
                    return "keep", payload
                if family:
                    affected_families.add(family)
                survivors = [path for path in folders if path_key(path) not in deleted]
                # A newly added season may be absent from an older alert payload.
                # Keep the alert if that family still has a watched local folder.
                for entry in remaining_by_family.get(family, []):
                    if path_key(entry["folder_path"]) not in {path_key(path) for path in survivors}:
                        survivors.append(entry["folder_path"])
                same_root = initialized and all(path_key(ntpath.dirname(str(path))) == root_key for path in survivors)
                if not survivors or (same_root and not any(path_key(path) in remaining_by_path for path in survivors)):
                    return "remove", payload
                updated = dict(payload)
                updated["local_folders"] = survivors
                known_titles = [remaining_by_path.get(path_key(path), {}).get("title") for path in survivors]
                old_titles = payload.get("local_titles", [])
                if all(known_titles):
                    titles = list(dict.fromkeys(known_titles))
                elif isinstance(old_titles, list) and len(old_titles) == len(folders):
                    titles = list(dict.fromkeys(title for path, title in zip(folders, old_titles)
                                               if path_key(path) not in deleted))
                else:
                    titles = old_titles if isinstance(old_titles, list) else []
                if titles:
                    updated["local_titles"] = titles
                    updated["local_title"] = "; ".join(str(title) for title in titles)
                return "update", updated

            for row in db.execute("SELECT event_key,payload_json FROM watch_updates").fetchall():
                payload = json.loads(row["payload_json"])
                action, payload = prune_payload(payload, family_key(payload))
                if action == "remove":
                    db.execute("DELETE FROM watch_updates WHERE event_key=?", (row["event_key"],))
                    counts["removed_updates"] += 1
                elif action == "update":
                    db.execute("UPDATE watch_updates SET payload_json=? WHERE event_key=?",
                               (json.dumps(payload, ensure_ascii=False), row["event_key"]))
                    counts["updated_updates"] += 1

            gone_families = affected_families - set(remaining_by_family)
            for row in db.execute("SELECT review_id,family_key,payload_json FROM watch_agent_reviews").fetchall():
                payload = json.loads(row["payload_json"])
                family = _search_key(row["family_key"])
                action, payload = prune_payload(payload, family)
                folders = payload.get("local_folders", [])
                # Old reviews may not retain paths; the removed local entry is
                # still enough to identify its now-empty family in this library.
                family_gone = family in gone_families and (not folders or (initialized and
                    all(path_key(ntpath.dirname(str(path))) == root_key for path in folders)))
                if action == "remove" or family_gone:
                    db.execute("DELETE FROM watch_agent_reviews WHERE review_id=?", (row["review_id"],))
                    counts["removed_reviews"] += 1
                elif action == "update":
                    db.execute("UPDATE watch_agent_reviews SET payload_json=? WHERE review_id=?",
                               (json.dumps(payload, ensure_ascii=False), row["review_id"]))
                    counts["updated_reviews"] += 1

            gone_families = affected_families - set(remaining_by_family)
            for row in db.execute("SELECT cache_key,query FROM watch_search_cache").fetchall():
                family = parse_title(row["query"])["base_title"]
                if family in gone_families:
                    db.execute("DELETE FROM watch_search_cache WHERE cache_key=?", (row["cache_key"],))
                    counts["removed_search_cache"] += 1
            for row in db.execute("SELECT cache_key,family_key FROM watch_agent_cache").fetchall():
                if _search_key(row["family_key"]) in gone_families:
                    db.execute("DELETE FROM watch_agent_cache WHERE cache_key=?", (row["cache_key"],))
                    counts["removed_agent_cache"] += 1
            if "watch_entries" in meta:
                self._set_meta(db, "watch_entries", remaining)
                selected = meta.get("settings", {}).get("content_types", DEFAULT_SETTINGS["content_types"])
                movies = [self._movie(row) for row in db.execute("SELECT * FROM movies") if row["content_type"] in selected]
                matches = match_local_catalogue(self._linked_entries(remaining, remaining_links), movies)
                self._set_meta(db, "watch_matches", self._watch_counts(matches))
            if "watch_links" in meta:
                self._set_meta(db, "watch_links", remaining_links)
        return counts

    def watch_details(self) -> dict:
        with self._connection() as db:
            meta = self._read_meta(db)
        entries = self._linked_entries(meta.get("watch_entries", []), meta.get("watch_links", {}))
        selected = set(self.settings()["content_types"])
        movies = [movie for movie in self.list_movies() if movie["content_type"] in selected]
        matches = match_local_catalogue(entries, movies) if entries else {"confirmed": [], "families": [], "unmatched": [], "ambiguous": []}
        return {"entries": entries, **matches}

    @staticmethod
    def _watch_counts(matches: dict) -> dict:
        return {
            "matched_families": sum(bool(family.get("matched")) for family in matches.get("families", [])),
            "matched_titles": len({item["series_id"] for item in matches.get("confirmed", [])}),
            "unmatched": len(matches.get("unmatched", [])),
            "ambiguous": len(matches.get("ambiguous", [])),
            "unmatched_entries": matches.get("unmatched", []),
            "ambiguous_entries": matches.get("ambiguous", []),
        }

    def watch_summary(self) -> dict:
        with self._connection() as db:
            meta = self._read_meta(db)
            updates = db.execute("SELECT COUNT(*), COALESCE(SUM(is_new),0) FROM watch_updates").fetchone()
            watched = db.execute("SELECT COUNT(*) FROM watch_episode_state").fetchone()[0]
        return {"root": meta.get("watch_root", ""), "local_count": len(meta.get("watch_entries", [])),
                "matched_families": 0, "matched_titles": 0, "unmatched": 0, "ambiguous": 0,
                **meta.get("watch_matches", {}), "updates_count": updates[0], "new_updates": updates[1],
                "episode_watch_count": watched, "last_checked": meta.get("watch_last_checked", ""),
                "last_synced": meta.get("watch_synced_at", ""), "search_status": meta.get("search_status", {})}

    @staticmethod
    def _update(row: sqlite3.Row) -> dict:
        payload = json.loads(row["payload_json"])
        return {**payload, "kind": EVENT_KINDS.get(row["kind"], row["kind"]), "event_key": row["event_key"],
                "notification_key": f"update:{row['event_key']}", "first_seen": row["created_at"],
                "created_at": row["created_at"], "is_new": bool(row["is_new"])}

    def list_updates(self, only_new: bool = False, query: str = "", *, include_all_types: bool = False) -> list[dict]:
        with self._connection() as db:
            rows = db.execute("SELECT * FROM watch_updates" + (" WHERE is_new=1" if only_new else "")
                              + " ORDER BY created_at DESC, rowid DESC").fetchall()
        updates = [self._update(row) for row in rows]
        selected = set(self.settings()["content_types"])
        if not include_all_types:
            updates = [update for update in updates if update.get("content_type", "real-drama") in selected]
        needle = query.strip().casefold()
        return [update for update in updates if not needle or needle in
                (str(update.get("title", "")) + " " + str(update.get("local_title", "")) + " "
                 + str(update.get("base_title", "")) + " "
                 + " ".join(str(folder) for folder in update.get("local_folders", []))).casefold()]

    def mark_all_updates_seen(self) -> None:
        with self._connection() as db:
            db.execute("UPDATE watch_updates SET is_new=0 WHERE is_new=1")

    def _record_watch(self, db: sqlite3.Connection, matches: dict, movies: list[dict], timestamp: str,
                      *, update_summary: bool = True) -> list[dict]:
        """Record confirmed episode increases and explicit higher local-family seasons."""
        source_by_id = {movie["series_id"]: movie for movie in movies}
        created: list[dict] = []
        deleted_paths = {_folder_path_key(path) for path in self._read_meta(db).get("watch_deleted_paths", [])}

        def record(event_key: str, kind: str, movie: dict, extra: dict) -> None:
            folders = extra.get("local_folders", [])
            if folders and all(_folder_path_key(path) in deleted_paths for path in folders):
                return
            row = db.execute("SELECT * FROM movies WHERE series_id=?", (movie["series_id"],)).fetchone()
            if row is None:
                return
            payload = {**self._movie(row), **extra, "kind": kind}
            inserted = db.execute(
                "INSERT OR IGNORE INTO watch_updates(event_key,kind,series_id,payload_json,created_at) VALUES (?,?,?,?,?)",
                (event_key, kind, movie["series_id"], json.dumps(payload, ensure_ascii=False), timestamp)).rowcount
            if inserted:
                created.append({**payload, "event_key": event_key, "notification_key": f"update:{event_key}",
                                "first_seen": timestamp, "created_at": timestamp, "is_new": True})

        by_id: dict[str, list[dict]] = {}
        for match in matches.get("confirmed", []):
            if match.get("series_id") in source_by_id:
                by_id.setdefault(match["series_id"], []).append(match)
        for series_id, confirmed in by_id.items():
            movie = source_by_id[series_id]
            count = movie["episode_count"]
            trusted_counts = [match.get("local_episode_count") for match in confirmed]
            trusted_counts = [value for value in trusted_counts if isinstance(value, int) and not isinstance(value, bool) and value > 0]
            local_count = max(trusted_counts) if trusted_counts else None
            state = db.execute("SELECT * FROM watch_episode_state WHERE series_id=?", (series_id,)).fetchone()
            floor = max(state["high_water_count"], local_count or 0) if state else (local_count if local_count is not None else count)
            if count > floor:
                first = confirmed[0]
                record(f"episodes:{series_id}:{count}", "episode_update", movie, {
                    "from_episode_count": floor, "to_episode_count": count, "added_episode_count": count - floor,
                    "old_episode_count": floor, "new_episode_count": count,
                    "local_season": first.get("local_season"), "source_season": first.get("source_season"),
                    "local_episode_count": local_count, "local_title": first.get("local_title", ""),
                    "local_titles": list(dict.fromkeys(match.get("local_title", "") for match in confirmed)),
                    "local_folders": [match.get("folder_path", "") for match in confirmed],
                    "base_title": first.get("base_title", ""),
                    "evidence": (f"Nguồn có {count} tập, vượt mốc đã theo dõi {floor} tập. "
                                 + (f"Metadata tải về ghi {local_count} tập." if local_count is not None else "Đối chiếu bằng mã phim/tên khớp chính xác.")),
                })
            if state is None:
                db.execute("INSERT INTO watch_episode_state(series_id,initial_count,last_count,high_water_count,last_checked) VALUES (?,?,?,?,?)",
                           (series_id, local_count if local_count is not None else count, count, max(count, floor), timestamp))
            else:
                db.execute("UPDATE watch_episode_state SET last_count=?,high_water_count=?,last_checked=? WHERE series_id=?",
                           (count, max(count, floor), timestamp, series_id))
        for family in matches.get("families", []):
            local_max = family.get("local_max_season")
            if not family.get("matched") or not isinstance(local_max, int) or local_max < 1:
                continue
            for movie in family.get("source_movies", []):
                season = movie.get("source_season", movie.get("season"))
                if not isinstance(season, int) or isinstance(season, bool) or season <= local_max:
                    continue
                series_id = movie.get("series_id")
                if series_id not in source_by_id or series_id in family.get("local_series_ids", []):
                    continue
                if source_by_id[series_id]["episode_count"] <= 0:
                    continue
                record(f"season:{family['base_title']}:{season}", "new_season", source_by_id[series_id], {
                    "base_title": family["base_title"], "source_season": season, "local_max_season": local_max,
                    "local_season": local_max, "old_episode_count": None, "new_episode_count": source_by_id[series_id]["episode_count"],
                    "local_title": "; ".join(family.get("local_titles", [])),
                    "local_titles": family.get("local_titles", []),
                    "local_folders": family.get("local_folders", []),
                    "evidence": f"Cùng tên bộ khớp chính xác; trên máy cao nhất phần {local_max}, nguồn có phần {season}.",
                })
        if update_summary:
            self._set_meta(db, "watch_matches", self._watch_counts(matches))
            self._set_meta(db, "watch_last_checked", timestamp)
        return created

    @staticmethod
    def _search_movie(raw: dict, selected: list[str]) -> dict | None:
        """Require explicitly evidenced browser format and usable public metadata."""
        if (not isinstance(raw, dict) or raw.get("content_type") not in selected
                or not raw.get("type_evidence") or not isinstance(raw.get("series_id"), str)
                or not re.fullmatch(r"\d{1,32}", raw["series_id"])
                or not isinstance(raw.get("title"), str) or not raw["title"].strip()
                or not isinstance(raw.get("episode_count"), int) or isinstance(raw["episode_count"], bool)
                or raw["episode_count"] <= 0):
            return None
        tags = raw.get("tags", [])
        if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
            return None
        cover = raw.get("cover_url", "")
        if not isinstance(cover, str) or (cover and not cover.startswith("https://")):
            cover = ""
        return {**raw, "title": raw["title"].strip(), "cover_url": cover,
                "intro": str(raw.get("intro", "")), "tags": tags, "origin": "watch_search",
                "url": f"https://hongguoduanju.com/detail?series_id={raw['series_id']}"}

    def _apply_search_result(self, db: sqlite3.Connection, family_entries: list[dict], result: dict,
                             selected: list[str], timestamp: str, *, cached: bool,
                             origin: str = "watch_search") -> tuple[list[dict], list[dict], list[str]]:
        raw_movies = result.get("movies", [])
        if not isinstance(raw_movies, list):
            raise MonitorError("Kết quả tra tên Hongguo không có danh sách phim hợp lệ.")
        candidates = [movie for raw in raw_movies if (movie := self._search_movie(raw, selected)) is not None]
        candidates = [{**movie, "origin": origin} for movie in candidates]
        skipped = len(raw_movies) - len(candidates)
        warnings = [f"Bỏ qua {skipped} kết quả thiếu mã, số tập hoặc bằng chứng loại phim."] if skipped else []
        matches = match_local_catalogue(family_entries, candidates)
        allowed_ids = {match["series_id"] for match in matches.get("confirmed", [])}
        for family in matches.get("families", []):
            # Keep ambiguous candidates for manual linking. Exact, unique
            # same-season matches can still report episode increases; inferred
            # higher-season alerts require the stricter whole-family match.
            allowed_ids.update(movie["series_id"] for movie in family.get("source_movies", []))
        accepted = []
        for movie in candidates:
            if movie["series_id"] not in allowed_ids:
                continue
            existing = db.execute("SELECT content_type FROM movies WHERE series_id=?", (movie["series_id"],)).fetchone()
            if existing is not None and existing["content_type"] != movie["content_type"]:
                warnings.append(f"Mã phim {movie['series_id']} có loại phim tra tên mâu thuẫn; giữ dữ liệu đã xác minh.")
                continue
            db.execute("""
                INSERT INTO movies(series_id,title,cover_url,intro,tags_json,episode_count,first_seen,last_seen,is_new,
                                   source_visible_at,source_date_eligible,content_type,origin)
                VALUES (?,?,?,?,?,?,?,?,0,?,0,?,?)
                ON CONFLICT(series_id) DO NOTHING
            """, (movie["series_id"], movie["title"], movie["cover_url"], movie["intro"],
                  json.dumps(movie["tags"], ensure_ascii=False), movie["episode_count"], timestamp, timestamp,
                  movie.get("source_visible_at"), movie["content_type"], origin))
            if not cached:
                db.execute("UPDATE movies SET title=?,cover_url=?,intro=?,tags_json=?,episode_count=?,last_seen=? WHERE series_id=?",
                           (movie["title"], movie["cover_url"], movie["intro"], json.dumps(movie["tags"], ensure_ascii=False),
                            movie["episode_count"], timestamp, movie["series_id"]))
            accepted.append(movie)
        rows = db.execute("SELECT * FROM movies WHERE content_type IN (" + ",".join("?" for _ in selected) + ")", selected).fetchall()
        known = [self._movie(row) for row in rows]
        final_matches = match_local_catalogue(family_entries, known)
        updates = self._record_watch(db, final_matches, known, timestamp, update_summary=False)
        return accepted, updates, warnings

    def _deep_search(self, progress: Progress | None, *, force: bool, limit: int | None) -> dict:
        """Checkpoint one exact local-title family at a time, independently of the catalogue scan."""
        settings = self.settings()
        selected = settings["content_types"]
        with self._connection() as db:
            meta = self._read_meta(db)
            cache = {row["cache_key"]: dict(row) for row in db.execute("SELECT * FROM watch_search_cache")}
        entries = self._linked_entries(meta.get("watch_entries", []), meta.get("watch_links", {}))
        groups: dict[str, list[dict]] = {}
        for entry in entries:
            base = entry.get("base_title") or _search_key(str(entry.get("title", "")))
            if base:
                groups.setdefault(base, []).append(entry)
        indexed_groups = list(enumerate(groups.items()))
        indexed_groups.sort(key=lambda item: (
            bool(cache.get(_search_cache_key(item[1][0], selected), {}).get("last_error")),
            *_search_family_priority(item[1][1], item[0])))
        groups = dict(group for _, group in indexed_groups)
        status = {"total": len(groups), "checked": 0, "remaining": len(groups), "partial": 0,
                  "failed": 0, "queried": 0, "cached": 0, "deferred": 0,
                  "circuit_broken": False, "running": True}
        try:
            from hongguo_search import BrowserSearch, search_query
        except Exception as exc:
            status.update({"failed": 1, "running": False, "coverage_complete": False, "fatal_error": str(exc)})
            with self._connection() as db:
                self._set_meta(db, "search_status", status)
            return {**status, "updates": [], "warnings": [f"Chưa tra thêm theo tên: {exc}"]}
        updates = []
        warnings = []
        app_dir = self.data_dir.parent.parent
        known_type_map = {movie["series_id"]: movie["content_type"] for movie in self.list_movies()}
        consecutive_failures = 0

        def checkpoint() -> None:
            status["remaining"] = status["total"] - status["checked"]
            status["last_updated"] = _now()
            with self._connection() as db:
                self._set_meta(db, "search_status", dict(status))
            if progress is not None:
                progress(f"Tra thêm theo tên: {status['checked']}/{status['total']} nhóm; còn {status['remaining']}; "
                         f"{status['queried']} lượt tra, {status['partial']} nhóm kết quả chưa đầy đủ…")

        checkpoint()
        with ExitStack() as stack:
            browser = None
            for base, family_entries in groups.items():
                query = search_query(family_entries[0])
                if not query:
                    status["failed"] += 1
                    continue
                cache_key = _search_cache_key(base, selected)
                cached = cache.get(cache_key)
                if (not force and cached and cached["last_error"] and cached["last_attempt"] is not None
                        and int(time.time()) - cached["last_attempt"] < SEARCH_FAILURE_BACKOFF):
                    status["deferred"] += 1
                    continue
                fresh = bool(cached and not cached["last_error"] and cached["checked_at"] is not None
                             and int(time.time()) - cached["checked_at"] < SEARCH_CACHE_TTL)
                use_cache = fresh and not force
                cached_result = None
                if use_cache:
                    try:
                        cached_result = json.loads(cached["result_json"])
                    except (TypeError, ValueError):
                        use_cache = False
                    if not isinstance(cached_result, dict):
                        use_cache = False
                    elif (cached_result.get("has_more") is True and cached_result.get("pages_checked") == 1
                          and not cached_result.get("coverage_reason")):
                        # Older searches could stop after a short or mixed first
                        # page even though more pages existed. Retry those once
                        # with the pagination fix instead of waiting 11 hours.
                        use_cache = False
                if not use_cache and limit is not None and status["queried"] >= max(0, limit):
                    continue
                try:
                    if use_cache:
                        result = cached_result
                        status["cached"] += 1
                    else:
                        if browser is None:
                            browser = stack.enter_context(BrowserSearch(app_dir))
                        status["queried"] += 1
                        result = browser.search(query, selected, expected_family_key=base, known_type_map=known_type_map)
                    if not isinstance(result, dict):
                        raise MonitorError("Tra tên Hongguo không trả về kết quả hợp lệ.")
                    if result.get("source_error") and not result.get("movies"):
                        raise MonitorError(str(result.get("warning") or result["source_error"]))
                    timestamp = _now()
                    with self._connection() as db:
                        accepted, created, query_warnings = self._apply_search_result(db, family_entries, result, selected,
                                                                                   timestamp, cached=use_cache)
                        result = {**result, "movies": accepted}
                        if not use_cache:
                            now_epoch = int(time.time())
                            db.execute("""INSERT INTO watch_search_cache(cache_key,query,result_json,checked_at,last_attempt,last_error)
                                          VALUES (?,?,?,?,?,?) ON CONFLICT(cache_key) DO UPDATE SET query=excluded.query,
                                          result_json=excluded.result_json,checked_at=excluded.checked_at,
                                          last_attempt=excluded.last_attempt,last_error=excluded.last_error""",
                                       (cache_key, query, json.dumps(result, ensure_ascii=False), now_epoch, now_epoch,
                                        str(result.get("warning") or "Một phần kết quả chưa tải được") if result.get("source_error") else ""))
                    updates.extend(created)
                    known_type_map.update({movie["series_id"]: movie["content_type"] for movie in accepted})
                    status["checked"] += 1
                    if not use_cache:
                        if result.get("source_error"):
                            consecutive_failures += 1
                            status["failed"] += 1
                        else:
                            consecutive_failures = 0
                    partial = bool(result.get("has_more") or result.get("warning") or query_warnings)
                    if partial:
                        status["partial"] += 1
                        warnings.append(f"Tra '{query}' chưa bao quát hết kết quả: " +
                                        str(result.get("warning") or result.get("coverage_reason") or "nguồn còn trang kết quả"))
                    warnings.extend(query_warnings)
                except Exception as exc:
                    status["failed"] += 1
                    consecutive_failures += 1
                    warning = f"Chưa tra được nhóm '{query}': {exc}"
                    warnings.append(warning)
                    logger.warning(warning)
                    with self._connection() as db:
                        db.execute("""INSERT INTO watch_search_cache(cache_key,query,result_json,last_attempt,last_error)
                                      VALUES (?,?,'{}',?,?) ON CONFLICT(cache_key) DO UPDATE SET
                                      last_attempt=excluded.last_attempt,last_error=excluded.last_error""",
                                   (cache_key, query, int(time.time()), str(exc)))
                checkpoint()
                if consecutive_failures >= SEARCH_CIRCUIT_FAILURES:
                    status["circuit_broken"] = True
                    warnings.insert(0, f"Đã tạm dừng tra tên sau {consecutive_failures} lần nguồn lỗi liên tiếp; "
                                    "các nhóm đã kiểm tra được lưu, có thể tiếp tục sau ít nhất 5 phút.")
                    break
        status["running"] = False
        status["coverage_complete"] = not (status["total"] - status["checked"] or status["partial"])
        checkpoint()
        details = self.watch_details()
        with self._connection() as db:
            self._set_meta(db, "watch_matches", self._watch_counts(details))
            self._set_meta(db, "watch_last_checked", _now())
        if status["remaining"] or status["partial"]:
            warnings.insert(0, f"Tra theo tên đã kiểm tra {status['checked']}/{status['total']} nhóm; "
                            f"còn {status['remaining']} nhóm, {status['partial']} nhóm có kết quả chưa đầy đủ. "
                            "Chưa thể kết luận toàn bộ thư viện đã được kiểm tra hết.")
        warnings = list(dict.fromkeys(warnings))
        if len(warnings) > 5:
            warnings = warnings[:4] + [f"Còn {len(warnings) - 4} lưu ý theo nhóm; chi tiết được lưu trong bộ nhớ tra tên."]
        return {**status, "updates": updates, "warnings": warnings}

    def agent_status(self) -> dict:
        with self._connection() as db:
            meta = self._read_meta(db)
            reviews = db.execute("SELECT COUNT(*) FROM watch_agent_reviews WHERE status='needs_review'").fetchone()[0]
        return {"running": False,
                "checked": 0, "total": 0, "remaining": 0, "failed": 0,
                "quota_limited": False, **meta.get("agent_status", {}), "reviews_pending": reviews,
                "enabled": bool(self.settings().get("agent_enabled"))}

    def list_agent_reviews(self, only_pending: bool = True) -> list[dict]:
        with self._connection() as db:
            rows = db.execute("SELECT * FROM watch_agent_reviews" +
                              (" WHERE status='needs_review'" if only_pending else "") +
                              " ORDER BY updated_at DESC, rowid DESC").fetchall()
        selected = set(self.settings()["content_types"])
        reviews = [{**json.loads(row["payload_json"]), "review_id": row["review_id"], "family_key": row["family_key"],
                    "query": row["query"], "reason": row["reason"], "status": row["status"],
                    "created_at": row["created_at"], "updated_at": row["updated_at"]} for row in rows]
        return [review for review in reviews if not review.get("verified_content_type")
                or review["verified_content_type"] in selected]

    @staticmethod
    def _agent_query(entry: dict) -> str:
        from hongguo_watch import parse_title
        title = parse_title(str(entry.get("title", "")))["title"]
        if entry.get("season"):
            base = entry.get("base_title")
            shortened = re.sub(r"(?:\(\s*)?第\s*[0-9零〇一二两三四五六七八九十百]+\s*季\s*\)?$", "", title).strip()
            if _search_key(shortened) == base:
                return shortened
            if title[-1:] in "23456789" and _search_key(title[:-1]) == base:
                return title[:-1].strip()
        return title

    def _agent_families(self) -> list[dict]:
        with self._connection() as db:
            meta = self._read_meta(db)
            approved = [(row["family_key"], json.loads(row["payload_json"]).get("series_id"))
                        for row in db.execute("SELECT family_key,payload_json FROM watch_agent_reviews WHERE status='approved'")]
        entries = self._linked_entries(meta.get("watch_entries", []), meta.get("watch_links", {}))
        known = self.list_movies()
        known_by_id = {movie["series_id"]: movie for movie in known}
        from hongguo_watch import parse_title
        matches = match_local_catalogue(entries, known) if entries else {"families": [], "confirmed": [], "ambiguous": []}
        grouped: dict[str, list[dict]] = {}
        for entry in entries:
            base = entry.get("base_title") or _search_key(str(entry.get("title", "")))
            if base:
                grouped.setdefault(base, []).append(entry)
        family_matches = {family["base_title"]: family for family in matches.get("families", [])}
        ambiguous = {family["base_title"] for family in matches.get("ambiguous", [])}
        families = []
        for index, (base, group) in enumerate(grouped.items()):
            matched = family_matches.get(base, {})
            trusted = [entry.get("episode_count") for entry in group]
            trusted = [value for value in trusted if isinstance(value, int) and not isinstance(value, bool) and value > 0]
            source_by_id = {movie["series_id"]: movie for movie in matched.get("source_movies", [])}
            linked_ids = {item["series_id"] for item in matches.get("confirmed", []) if item.get("base_title") == base}
            linked_ids.update(str(series_id) for family_key, series_id in approved if family_key == base and series_id)
            for series_id in linked_ids:
                if series_id in known_by_id:
                    source_by_id.setdefault(series_id, known_by_id[series_id])
            source_records = [{**movie, "source_season": movie.get("source_season") or parse_title(movie["title"])["season"]}
                              for movie in source_by_id.values()]
            source_records.sort(key=lambda movie: movie.get("source_season") or 0, reverse=True)
            families.append({"family_key": base, "query": self._agent_query(group[0]),
                             "local_titles": list(dict.fromkeys(entry.get("title", "") for entry in group))[:4],
                             "local_max_season": matched.get("local_max_season", max((entry.get("season") or 0 for entry in group), default=0)),
                             "local_episode_count": max(trusted) if trusted else None,
                             "known_sources": [{key: movie.get(key) for key in ("series_id", "title", "episode_count", "source_season", "content_type")}
                                               for movie in source_records[:6]],
                             "selected_content_types": list(self.settings()["content_types"]),
                             "match_status": "ambiguous" if base in ambiguous else ("matched" if matched.get("matched") else "unmatched"),
                             "_entries": group, "_priority": _search_family_priority(group, index)})
        return families

    def _save_agent_review(self, db: sqlite3.Connection, family: dict, candidate: dict, reason: str,
                           detail: dict | None = None) -> str:
        series_id = str(candidate.get("series_id", ""))
        review_id = hashlib.sha256(f"{family['family_key']}:{series_id}".encode("utf-8")).hexdigest()
        detail = detail or {}
        payload = {**candidate, **{key: value for key, value in detail.items() if key != "content_type"},
                   "series_id": series_id, "agent_title": candidate.get("title", ""),
                   "title": detail.get("title") or candidate.get("title", ""),
                   "url": f"https://hongguoduanju.com/detail?series_id={series_id}" if re.fullmatch(r"\d{1,32}", series_id) else "",
                   "verified_content_type": detail.get("content_type"),
                   "local_titles": family.get("local_titles", []),
                   "local_folders": [entry.get("folder_path", "") for entry in family.get("_entries", [])]}
        now = _now()
        db.execute("""INSERT INTO watch_agent_reviews(review_id,family_key,query,payload_json,reason,status,created_at,updated_at)
                      VALUES (?,?,?,?,?,'needs_review',?,?) ON CONFLICT(review_id) DO UPDATE SET
                      query=excluded.query,payload_json=excluded.payload_json,reason=excluded.reason,
                      status=CASE WHEN watch_agent_reviews.status='approved' THEN 'approved' ELSE 'needs_review' END,
                      updated_at=excluded.updated_at""",
                   (review_id, family["family_key"], family["query"], json.dumps(payload, ensure_ascii=False), reason, now, now))
        return review_id

    def _agent_source_type(self, candidate: dict, detail: dict, known_types: dict[str, str],
                           selected: list[str], proof_pages: dict) -> tuple[str | None, str]:
        source_id = detail["series_id"]
        stored_type = known_types.get(source_id)
        explicit_type = detail.get("content_type")
        if stored_type and explicit_type and stored_type != explicit_type:
            return None, "Loại phim nguồn chi tiết mâu thuẫn với danh mục đã xác minh."
        verified = stored_type or explicit_type
        if verified is None:
            for url in candidate.get("source_urls", []):
                if not isinstance(url, str):
                    continue
                parsed = urlsplit(url)
                if parsed.scheme != "https" or parsed.hostname != "hongguoduanju.com":
                    continue
                match = re.fullmatch(r"/category/(real-drama|comic-drama|ai-drama)/?", parsed.path)
                if not match or match[1] not in selected:
                    continue
                page_text = parse_qs(parsed.query).get("page", ["1"])[0]
                if not page_text.isdigit() or not 1 <= int(page_text) <= MAX_PAGES:
                    continue
                key = (match[1], int(page_text))
                if key not in proof_pages:
                    try:
                        proof_pages[key] = fetch_catalogue_page(key[1], key[0])
                    except Exception:
                        proof_pages[key] = None
                proof = proof_pages[key]
                if proof and any(movie["series_id"] == source_id and _search_key(movie["title"]) == _search_key(detail["title"])
                                 for movie in proof["movies"]):
                    verified = key[0]
                    break
        if verified not in selected:
            return None, ("Nguồn thuộc loại phim chưa được chọn." if verified else
                          "Chưa có bằng chứng nguồn chính thức phân biệt phim AI/hoạt hình/người đóng; cần xác nhận.")
        proposed_type = candidate.get("content_type")
        if proposed_type not in (None, "unknown", verified):
            return None, "Loại phim AI đề xuất không khớp nguồn đã xác minh."
        return verified, "official-detail-or-category"

    def _validate_agent_family(self, family: dict, result: dict, *, web_search_used: bool,
                               proof_pages: dict) -> tuple[list[dict], list[str], int, int]:
        selected = self.settings()["content_types"]
        with self._connection() as db:
            known_types = {row["series_id"]: row["content_type"] for row in db.execute("SELECT series_id,content_type FROM movies")}
        known_movies = {movie["series_id"]: movie for movie in self.list_movies()}
        warnings = []
        accepted = []
        reviews = 0
        candidates = result.get("candidates", [])
        if not isinstance(candidates, list):
            raise MonitorError("AI không trả về danh sách phim hợp lệ.")
        if len(candidates) > 10:
            warnings.append("AI trả về hơn 10 ứng viên; chỉ xác minh 10 ứng viên đầu, phạm vi vẫn chưa đầy đủ.")
        for candidate in candidates[:10]:
            if not isinstance(candidate, dict):
                continue
            detail = None
            reason = ""
            try:
                detail = fetch_agent_detail(str(candidate.get("series_id", "")))
                if not isinstance(candidate.get("title"), str) or _search_key(candidate["title"]) != _search_key(detail["title"]):
                    reason = "Tên phim AI nêu không khớp tên thật của mã phim trên nguồn."
                elif detail["episode_count"] <= 0:
                    reason = "Nguồn chưa có tập khả dụng; chưa báo mùa mới có thể xem."
                else:
                    content_type, proof = self._agent_source_type(candidate, detail, known_types, selected, proof_pages)
                    if content_type is None:
                        reason = proof
                    elif (not web_search_used or result.get("status") not in ("confirmed", "uncertain")
                          or candidate.get("relation") not in ("same_series", "new_season")):
                        reason = "AI chưa xác nhận chắc quan hệ cùng bộ/mùa mới bằng lượt tìm web; cần người dùng kiểm tra."
                    else:
                        movie = {**detail, "content_type": content_type, "type_evidence": proof, "origin": "agent_search"}
                        combined = {**known_movies, movie["series_id"]: movie}
                        matches = match_local_catalogue(family["_entries"], list(combined.values()))
                        exact_ids = {item["series_id"] for item in matches.get("confirmed", [])}
                        exact_ids.update(source["series_id"] for group in matches.get("families", []) if group.get("matched")
                                         for source in group.get("source_movies", []))
                        if movie["series_id"] not in exact_ids:
                            reason = "AI đề xuất tên khác/bản có thể liên quan; chưa đủ tên hoặc mã khớp chính xác để tự ghép."
                        else:
                            accepted.append(movie)
                            known_movies[movie["series_id"]] = movie
            except Exception as exc:
                reason = f"Chưa xác minh được nguồn AI đề xuất: {exc}"
            with self._connection() as db:
                if reason:
                    self._save_agent_review(db, family, candidate, reason, detail)
                    reviews += 1
                else:
                    review_id = hashlib.sha256(f"{family['family_key']}:{detail['series_id']}".encode("utf-8")).hexdigest()
                    db.execute("UPDATE watch_agent_reviews SET status='resolved',updated_at=? WHERE review_id=? AND status='needs_review'",
                               (_now(), review_id))
        with self._connection() as db:
            _, updates, apply_warnings = self._apply_search_result(db, family["_entries"], {"movies": accepted}, selected,
                                                                  _now(), cached=False, origin="agent_search")
        warnings.extend(apply_warnings)
        return updates, warnings, reviews, len(accepted)

    def approve_agent_review(self, review_id: str, content_type: str) -> dict:
        selected = self.settings()["content_types"]
        if content_type not in selected:
            raise ValueError("Chỉ được xác nhận loại phim đang được chọn theo dõi.")
        with self._connection() as db:
            row = db.execute("SELECT * FROM watch_agent_reviews WHERE review_id=?", (review_id,)).fetchone()
            if row is None:
                raise ValueError("Không tìm thấy ứng viên AI cần duyệt.")
            review = json.loads(row["payload_json"])
            meta = self._read_meta(db)
            stored = db.execute("SELECT content_type FROM movies WHERE series_id=?", (str(review.get("series_id", "")),)).fetchone()
        detail = fetch_agent_detail(str(review.get("series_id", "")))
        if _search_key(detail["title"]) != _search_key(str(review.get("title", ""))):
            raise ValueError("Tên nguồn đã thay đổi so với ứng viên hiển thị; cần tra/xem lại trước khi ghép.")
        if detail["episode_count"] <= 0:
            raise ValueError("Nguồn chưa có tập khả dụng để xác nhận cập nhật.")
        if (detail.get("content_type") and detail["content_type"] != content_type) or (stored and stored["content_type"] != content_type):
            raise ValueError("Loại phim được chọn mâu thuẫn bằng chứng nguồn đã xác minh.")
        from hongguo_watch import parse_title
        source_season = parse_title(detail["title"])["season"]
        folders = set(review.get("local_folders", []))
        entries = [entry for entry in meta.get("watch_entries", []) if entry.get("folder_path") in folders]
        if not entries:
            raise ValueError("Các folder của ứng viên không còn trong thư viện đang theo dõi.")
        movie = {**detail, "content_type": content_type, "origin": "agent_search"}
        timestamp = _now()
        local_max = max((entry.get("season") or 0 for entry in entries), default=0)
        higher_season = source_season is not None and local_max >= 1 and source_season > local_max
        eligible = [] if higher_season else [entry for entry in entries if entry.get("season") == source_season
                                              or (source_season == 1 and entry.get("season") is None)]
        if not higher_season and not eligible and len(entries) == 1:
            eligible = entries
        with self._connection() as db:
            db.execute("""INSERT INTO movies(series_id,title,cover_url,intro,tags_json,episode_count,first_seen,last_seen,is_new,
                                             source_visible_at,source_date_eligible,content_type,origin)
                          VALUES (?,?,?,?,?,?,?,?,0,?,0,?,'agent_search')
                          ON CONFLICT(series_id) DO UPDATE SET title=excluded.title,cover_url=excluded.cover_url,
                          intro=excluded.intro,tags_json=excluded.tags_json,episode_count=excluded.episode_count,
                          last_seen=excluded.last_seen,source_visible_at=COALESCE(excluded.source_visible_at,movies.source_visible_at)""",
                       (movie["series_id"], movie["title"], movie["cover_url"], movie["intro"], json.dumps(movie["tags"], ensure_ascii=False),
                        movie["episode_count"], timestamp, timestamp, movie.get("source_visible_at"), content_type))
            links = dict(meta.get("watch_links", {}))
            for entry in eligible:
                links[entry["folder_path"]] = movie["series_id"]
            self._set_meta(db, "watch_links", links)
            if higher_season:
                matches = {"confirmed": [], "families": [{"base_title": row["family_key"], "matched": True,
                           "local_max_season": local_max, "local_titles": review.get("local_titles", []),
                           "local_folders": list(folders), "local_series_ids": [],
                           "source_movies": [{**movie, "source_season": source_season}]}]}
            else:
                matches = match_local_catalogue(self._linked_entries(entries, links), [movie])
            updates = self._record_watch(db, matches, [movie], timestamp, update_summary=False)
            db.execute("UPDATE watch_agent_reviews SET status='approved',reason=?,updated_at=? WHERE review_id=?",
                       ("Người dùng xác nhận quan hệ bộ phim và loại phim; đã đọc lại nguồn trước khi lưu.", timestamp, review_id))
        return {"status": "approved", "updates_count": len(updates), "updates": updates,
                "linked_folders": len(eligible), "manual_link_required": not higher_season and not eligible,
                "series_id": movie["series_id"], "content_type": content_type}

    def ingest_agent_result(self, response: dict) -> dict:
        """Validate existing authorized research without another inference call.

        The caller supplies the actual structured AgentClient result or research
        performed by the current chat's schedule. Public source verification,
        review gates and event deduplication run identically for both transports.
        """
        if (not isinstance(response, dict) or response.get("backend") not in ("codex-chatgpt", "chat-schedule")
                or not isinstance(response.get("families"), list)):
            raise ValueError("Cần kết quả nghiên cứu thực tế từ AgentClient ChatGPT hoặc lịch của chat hiện tại.")
        with _scan_lock(self.lock_path) as locked:
            if not locked:
                raise MonitorError("Một lượt dò khác đang chạy; hãy nhập kết quả AI sau khi lượt đó hoàn tất.")
            families = {family["family_key"]: family for family in self._agent_families()}
            selected = self.settings()["content_types"]
            rows = []
            for raw in response["families"]:
                if not isinstance(raw, dict) or raw.get("family_key") not in families:
                    continue
                family = families[raw["family_key"]]
                key = _search_cache_key(family["family_key"], selected)
                raw = {**raw, "_web_search_used": response.get("web_search_used") is True,
                       "_agent_coverage_complete": response.get("coverage_complete") is True, "_validation_pending": True}
                rows.append((family, key, raw))
            if not rows:
                raise ValueError("Kết quả AI không có nhóm phim nào thuộc thư viện hiện tại.")
            with self._connection() as db:
                for family, key, raw in rows:
                    db.execute("""INSERT INTO watch_agent_cache(cache_key,family_key,query,result_json,last_attempt,last_error)
                                  VALUES (?,?,?,?,?,'') ON CONFLICT(cache_key) DO UPDATE SET
                                  result_json=excluded.result_json,last_attempt=excluded.last_attempt,last_error=''""",
                               (key, family["family_key"], family["query"], json.dumps(raw, ensure_ascii=False), int(time.time())))
            updates, warnings, reviews, verified = [], [], 0, 0
            proof_pages = {}
            for family, key, raw in rows:
                created, notes, review_count, verified_count = self._validate_agent_family(
                    family, raw, web_search_used=raw["_web_search_used"], proof_pages=proof_pages)
                updates.extend(created)
                warnings.extend(notes)
                reviews += review_count
                verified += verified_count
                partial = bool(raw.get("status") == "uncertain" or review_count or not raw["_web_search_used"]
                               or not raw["_agent_coverage_complete"])
                with self._connection() as db:
                    db.execute("UPDATE watch_agent_cache SET result_json=?,checked_at=?,last_error='' WHERE cache_key=?",
                               (json.dumps({**raw, "_validation_pending": False, "_partial": partial}, ensure_ascii=False),
                                int(time.time()), key))
            keys = {_search_cache_key(base, selected) for base in families}
            with self._connection() as db:
                cache = [dict(row) for row in db.execute("SELECT * FROM watch_agent_cache") if row["cache_key"] in keys]
                fresh = [row for row in cache if row["checked_at"] is not None and int(time.time()) - row["checked_at"] < SEARCH_CACHE_TTL]
                partial_count = sum(bool(json.loads(row["result_json"]).get("_partial")) for row in fresh)
                status = {"backend": response["backend"], "running": False, "total": len(families),
                          "checked": len(fresh), "processed": len(fresh), "remaining": len(families) - len(fresh),
                          "checked_ever": sum(row["checked_at"] is not None for row in cache), "failed": 0,
                          "partial": partial_count, "uncertain_count": partial_count, "review_count": reviews,
                          "verified_sources": verified, "verified_candidates": verified, "quota_limited": False,
                          "login_required": False, "research_calls": 0, "imported_results": len(rows),
                          "coverage_complete": not (len(families) - len(fresh) or partial_count), "last_updated": _now()}
                self._set_meta(db, "agent_status", status)
            details = self.watch_details()
            with self._connection() as db:
                self._set_meta(db, "watch_matches", self._watch_counts(details))
            return {"updates_count": len(updates), "updates": updates, "agent_status": status, "warnings": warnings,
                    "inference_calls": 0}

    def _agent_research(self, progress: Progress | None, *, force: bool, limit: int | None) -> dict:
        settings = self.settings()
        families = self._agent_families()
        selected = settings["content_types"]
        with self._connection() as db:
            cache = {row["cache_key"]: dict(row) for row in db.execute("SELECT * FROM watch_agent_cache")}
        now_epoch = int(time.time())
        status = {"backend": "codex-chatgpt", "enabled": True, "running": True, "total": len(families),
                  "checked": 0, "checked_ever": 0, "remaining": len(families), "failed": 0, "partial": 0,
                  "quota_limited": False, "login_required": False, "usage_unknown": False,
                  "batch_size": settings["agent_batch_size"], "batch_processed": 0, "research_calls": 0,
                  "review_count": 0, "verified_sources": 0, "network_error": False}
        warnings = []
        updates = []
        proof_pages = {}

        def checkpoint() -> None:
            status["remaining"] = max(0, status["total"] - status["checked"])
            status["last_updated"] = _now()
            with self._connection() as db:
                self._set_meta(db, "agent_status", dict(status))
            if progress is not None:
                progress(f"AI agent: đã kiểm tra {status['checked']}/{status['total']} nhóm trong chu kỳ; "
                         f"còn {status['remaining']}; {status['review_count']} ứng viên cần duyệt…")

        eligible = []
        pending = []
        counted_partial_keys = set()
        for family in families:
            key = _search_cache_key(family["family_key"], selected)
            saved = cache.get(key)
            if saved and saved["checked_at"] is not None:
                status["checked_ever"] += 1
                if now_epoch - saved["checked_at"] < SEARCH_CACHE_TTL:
                    status["checked"] += 1
            raw = json.loads(saved["result_json"]) if saved else {}
            if saved and saved["checked_at"] is not None and now_epoch - saved["checked_at"] < SEARCH_CACHE_TTL and raw.get("_partial"):
                status["partial"] += 1
                counted_partial_keys.add(key)
            if raw.get("_validation_pending"):
                pending.append((family, key, raw))
                continue
            if not force and saved and saved["checked_at"] is not None and now_epoch - saved["checked_at"] < SEARCH_CACHE_TTL:
                continue
            if saved and saved["last_error"] and saved["last_attempt"] and now_epoch - saved["last_attempt"] < SEARCH_FAILURE_BACKOFF and not force:
                continue
            rank = (bool(saved and saved["checked_at"] is not None), bool(saved and saved["last_error"]),
                    saved["checked_at"] if saved and saved["checked_at"] is not None else 0, *family["_priority"])
            eligible.append((rank, family, key))
        eligible.sort(key=lambda item: item[0])
        batch_size = settings["agent_batch_size"] if limit is None else min(settings["agent_batch_size"], max(0, int(limit)))
        batch = eligible[:batch_size]
        checkpoint()

        def validate_checkpoint(family: dict, key: str, raw: dict) -> None:
            created, notes, review_count, verified_count = self._validate_agent_family(family, raw,
                web_search_used=raw.get("_web_search_used") is True, proof_pages=proof_pages)
            updates.extend(created)
            warnings.extend(notes)
            status["review_count"] += review_count
            status["verified_sources"] += verified_count
            status["batch_processed"] += 1
            if key in counted_partial_keys:
                status["partial"] -= 1
                counted_partial_keys.remove(key)
            partial = bool(raw.get("status") == "uncertain" or review_count or raw.get("_web_search_used") is not True
                           or raw.get("_agent_coverage_complete") is False)
            if partial:
                status["partial"] += 1
            previous = cache.get(key)
            if not previous or previous["checked_at"] is None or now_epoch - previous["checked_at"] >= SEARCH_CACHE_TTL:
                status["checked"] += 1
            if not previous or previous["checked_at"] is None:
                status["checked_ever"] += 1
            raw = {**raw, "_validation_pending": False, "_partial": partial}
            with self._connection() as db:
                db.execute("UPDATE watch_agent_cache SET result_json=?,checked_at=?,last_error='' WHERE cache_key=?",
                           (json.dumps(raw, ensure_ascii=False), int(time.time()), key))
            checkpoint()

        try:
            for family, key, raw in pending:
                validate_checkpoint(family, key, raw)
            if batch:
                from hongguo_agent import AgentClient
                client = AgentClient(self.data_dir.parent.parent, cli_path=settings.get("agent_cli_path") or None)
                connection = client.check_connection()
                if not connection.get("logged_in") or connection.get("auth_mode") != "chatgpt":
                    status["login_required"] = True
                    warnings.append("AI agent cần Codex CLI đăng nhập bằng tài khoản ChatGPT; không dùng API key dự phòng.")
                else:
                    if connection.get("cli_path"):
                        self.save_settings({"agent_cli_path": str(connection["cli_path"])})
                    try:
                        usage = client.usage()
                    except Exception as exc:
                        usage = {"available": False, "remaining_percent": None, "error": str(exc)}
                    with self._connection() as db:
                        self._set_meta(db, "agent_usage", usage)
                    remaining = usage.get("remaining_percent")
                    known_usage = (usage.get("available") is True and isinstance(remaining, (int, float))
                                   and not isinstance(remaining, bool) and math.isfinite(remaining) and 0 <= remaining <= 100)
                    status["remaining_percent"] = remaining if known_usage else None
                    status["usage_unknown"] = not known_usage
                    if usage.get("ordinary_usage_allowed") is False or (known_usage and remaining <= settings["agent_min_remaining_percent"]):
                        status["quota_limited"] = True
                        warnings.append(f"Đã giữ lại hạn mức AI: " +
                                        (f"còn {remaining:g}%, chạm ngưỡng {settings['agent_min_remaining_percent']:g}%; " if known_usage else "tài khoản hiện chưa cho phép lượt nghiên cứu; ")
                                        + "chưa gọi nghiên cứu.")
                    else:
                        if not known_usage:
                            warnings.append(f"Chưa đọc được hạn mức AI hiện tại; chỉ chạy một lô tối đa {batch_size} nhóm sau khi xác nhận đăng nhập ChatGPT.")
                        request = [{key: value for key, value in family.items() if not key.startswith("_")}
                                   for _, family, _ in batch]
                        status["research_calls"] += 1
                        response = client.research(request, progress=progress)
                        if not isinstance(response, dict) or not isinstance(response.get("families"), list):
                            raise MonitorError("AI agent không trả về kết quả theo nhóm hợp lệ.")
                        returned = {item.get("family_key"): item for item in response["families"] if isinstance(item, dict)}
                        for _, family, key in batch:
                            raw = returned.get(family["family_key"])
                            if raw is None:
                                status["failed"] += 1
                                warnings.append(f"AI chưa trả lời nhóm '{family['query']}'; sẽ tiếp tục ở lượt sau.")
                                with self._connection() as db:
                                    db.execute("""INSERT INTO watch_agent_cache(cache_key,family_key,query,last_attempt,last_error)
                                                  VALUES (?,?,?,?,?) ON CONFLICT(cache_key) DO UPDATE SET
                                                  last_attempt=excluded.last_attempt,last_error=excluded.last_error""",
                                               (key, family["family_key"], family["query"], int(time.time()), "AI không trả lời nhóm yêu cầu"))
                                continue
                            raw = {**raw, "_web_search_used": response.get("web_search_used") is True,
                                   "_agent_coverage_complete": response.get("coverage_complete") is True,
                                   "_validation_pending": True}
                            with self._connection() as db:
                                db.execute("""INSERT INTO watch_agent_cache(cache_key,family_key,query,result_json,last_attempt,last_error)
                                              VALUES (?,?,?,?,?,'') ON CONFLICT(cache_key) DO UPDATE SET
                                              result_json=excluded.result_json,last_attempt=excluded.last_attempt,last_error=''""",
                                           (key, family["family_key"], family["query"], json.dumps(raw, ensure_ascii=False), int(time.time())))
                        for _, family, key in batch:
                            if family["family_key"] in returned:
                                raw = {**returned[family["family_key"]], "_web_search_used": response.get("web_search_used") is True,
                                       "_agent_coverage_complete": response.get("coverage_complete") is True,
                                       "_validation_pending": True}
                                validate_checkpoint(family, key, raw)
        except Exception as exc:
            name = type(exc).__name__.lower()
            status["failed"] += 1
            status["login_required"] = "auth" in name
            status["quota_limited"] = "quota" in name
            status["network_error"] = not (status["login_required"] or status["quota_limited"])
            warnings.append(f"AI agent chưa hoàn tất: {exc}; đã giữ các kết quả đã xác minh.")
            for _, family, key in batch:
                with self._connection() as db:
                    db.execute("""INSERT INTO watch_agent_cache(cache_key,family_key,query,last_attempt,last_error)
                                  VALUES (?,?,?,?,?) ON CONFLICT(cache_key) DO UPDATE SET
                                  last_attempt=excluded.last_attempt,last_error=excluded.last_error""",
                               (key, family["family_key"], family["query"], int(time.time()), str(exc)))
        status["running"] = False
        status["processed"] = status["checked"]
        status["verified_candidates"] = status["verified_sources"]
        status["uncertain_count"] = status["partial"]
        status["coverage_complete"] = not (status["remaining"] or status["partial"] or status["failed"])
        checkpoint()
        details = self.watch_details()
        with self._connection() as db:
            self._set_meta(db, "watch_matches", self._watch_counts(details))
            self._set_meta(db, "watch_last_checked", _now())
        if status["remaining"] or status["partial"]:
            warnings.insert(0, f"AI đã kiểm tra {status['checked']}/{status['total']} nhóm trong chu kỳ; còn {status['remaining']}. "
                            f"Mỗi lượt giới hạn {batch_size} nhóm để giữ hạn mức; kết quả chưa đại diện toàn bộ thư viện.")
        return {**status, "updates": updates, "warnings": list(dict.fromkeys(warnings))[:5]}

    def metadata(self) -> dict:
        with self._connection() as db:
            meta = self._read_meta(db)
            selected = meta.get("settings", {}).get("content_types", DEFAULT_SETTINGS["content_types"])
            slots = ",".join("?" for _ in selected)
            total_history = db.execute("SELECT COUNT(*) FROM movies").fetchone()[0]
            count = db.execute(f"SELECT COUNT(*) FROM movies WHERE content_type IN ({slots})", selected).fetchone()[0]
            new_count = db.execute(f"SELECT COUNT(*) FROM movies WHERE is_new=1 AND content_type IN ({slots})", selected).fetchone()[0]
            unresolved = db.execute(f"SELECT COUNT(*) FROM movies WHERE source_date_eligible=1 "
                                    f"AND source_visible_at IS NULL AND content_type IN ({slots})", selected).fetchone()[0]
        return {
            "baseline_initialized": all(meta.get("category_baselines", {}).get(content_type) for content_type in selected),
            "last_scan": meta.get("last_scan", ""), "last_error": meta.get("last_error", ""),
            "movie_count": count, "new_count": new_count,
            "historical_movie_count": total_history,
            "catalogue_count": meta.get("catalogue_count", 0),
            "advertised_total": meta.get("advertised_total", 0),
            "last_attempt": meta.get("last_attempt", ""),
            "last_warning": meta.get("last_warning", ""),
            "unresolved_source_dates": unresolved,
            "category_baselines": meta.get("category_baselines", {}),
            "category_counts": meta.get("category_counts", {}),
            "watched_refreshed_count": meta.get("watched_refreshed_count", 0),
            "search_status": meta.get("search_status", {}),
            "search_checked": meta.get("search_status", {}).get("checked", 0),
            "search_total": meta.get("search_status", {}).get("total", 0),
            "search_remaining": meta.get("search_status", {}).get("remaining", 0),
            "search_partial": meta.get("search_status", {}).get("partial", 0),
            "agent_status": meta.get("agent_status", {}),
            "agent_usage": meta.get("agent_usage", {}),
        }

    def suggested_rank_genres(self) -> list[str]:
        """Genres most common among the source titles matched to the local library."""
        with self._connection() as db:
            rows = db.execute("SELECT m.tags_json FROM watch_episode_state w JOIN movies m USING(series_id)").fetchall()
        counts: dict[str, int] = {}
        for row in rows:
            for tag in json.loads(row["tags_json"]):
                counts[tag] = counts.get(tag, 0) + 1
        ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
        return [tag for tag, count in ranked if count * 10 >= len(rows)][:RANK_DEFAULT_GENRES]

    def rank_genres(self) -> list[str]:
        with self._connection() as db:
            saved = self._read_meta(db).get("rank_genres")
        return list(saved) if isinstance(saved, list) else self.suggested_rank_genres()

    def save_rank_genres(self, genres: list[str]) -> None:
        cleaned = []
        for genre in genres:
            text = str(genre).strip()
            name = text.lstrip("-").strip()
            if name:
                cleaned.append(("-" if text.startswith("-") else "") + name)
        cleaned = list(dict.fromkeys(cleaned))
        if any(len(genre.lstrip("-")) > 20 for genre in cleaned):
            raise ValueError("Mỗi thể loại dài tối đa 20 ký tự.")
        with self._connection() as db:
            self._set_meta(db, "rank_genres", cleaned)

    def refresh_rankings(self, progress: Progress | None = None, fetch_ranking=None,
                         fetch_date=None, fetch_size=None) -> dict:
        """Save today's hot rankings; a failed list keeps its previous snapshot."""
        from hongguo_rank import RANK_PATHS, fetch_ranking as default_fetch
        fetch_ranking = fetch_ranking or default_fetch
        fetch_date = fetch_date or fetch_source_visible_at
        genres = self.rank_genres()
        timestamp = _now()
        today = datetime.now().astimezone().date().isoformat()
        status = {"fetched_at": timestamp, "counts": {}, "updated_text": {}, "warnings": [], "new_entries": 0}
        for content_type in RANK_PATHS:
            if progress is not None:
                progress(f"Đang đọc bảng xếp hạng {CONTENT_TYPES[content_type]}…")
            try:
                ranking = fetch_ranking(content_type)
            except Exception as exc:
                warning = f"Chưa đọc được bảng xếp hạng {CONTENT_TYPES[content_type]}: {exc}; giữ số liệu lần trước."
                logger.warning(warning)
                status["warnings"].append(warning)
                continue
            items = ranking["items"]
            with self._connection() as db:
                db.execute("BEGIN IMMEDIATE")
                baseline = db.execute("SELECT COUNT(*) FROM rank_series WHERE content_type=?", (content_type,)).fetchone()[0] == 0
                db.execute("DELETE FROM rank_snapshots WHERE snapshot_date=? AND content_type=?", (today, content_type))
                for item in items:
                    db.execute("INSERT INTO rank_snapshots(snapshot_date,content_type,series_id,position,heat,score,collects,"
                               "likes,is_new_badge,fetched_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                               (today, content_type, item["series_id"], item["position"], item["heat"], item["score"],
                                item["collects"], item["likes"], int(item["is_new_badge"]), timestamp))
                    # The first reading of a list is a silent baseline, like the catalogue.
                    notify = int(not baseline and genres_match(genres, item["tags"]))
                    inserted = db.execute(
                        "INSERT INTO rank_series(series_id,content_type,title,tags_json,cover_url,first_ranked,last_ranked,notify) "
                        "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(series_id) DO NOTHING",
                        (item["series_id"], content_type, item["title"], json.dumps(item["tags"], ensure_ascii=False),
                         item.get("cover_url", ""), timestamp, timestamp, notify)).rowcount
                    status["new_entries"] += bool(inserted and notify)
                    if not inserted:
                        db.execute("UPDATE rank_series SET title=?,tags_json=?,cover_url=COALESCE(NULLIF(?,''),cover_url),"
                                   "last_ranked=? WHERE series_id=?",
                                   (item["title"], json.dumps(item["tags"], ensure_ascii=False), item.get("cover_url", ""),
                                    timestamp, item["series_id"]))
                known = {row["series_id"]: row["source_visible_at"] for row in
                         db.execute("SELECT series_id,source_visible_at FROM movies WHERE source_visible_at IS NOT NULL")}
                db.executemany("UPDATE rank_series SET source_visible_at=? WHERE series_id=? AND source_visible_at IS NULL",
                               [(value, series_id) for series_id, value in known.items()])
            status["counts"][content_type] = len(items)
            status["updated_text"][content_type] = ranking.get("updated_text", "")
        with self._connection() as db:
            missing = [row["series_id"] for row in db.execute(
                "SELECT series_id FROM rank_series WHERE source_visible_at IS NULL AND date_attempts < 3 "
                "ORDER BY first_ranked DESC LIMIT ?", (MAX_RANK_DATE_LOOKUPS,))]
        if missing:
            if progress is not None:
                progress(f"Đang tra ngày lên nguồn của {len(missing)} phim trong bảng xếp hạng…")
            dates: dict[str, str | None] = {}
            with ThreadPoolExecutor(max_workers=3, thread_name_prefix="hongguo-rank") as pool:
                futures = {pool.submit(fetch_date, series_id): series_id for series_id in missing}
                for future in as_completed(futures):
                    try:
                        dates[futures[future]] = future.result()
                    except Exception as exc:
                        logger.warning("Chưa tra được ngày lên nguồn %s: %s", futures[future], exc)
                        dates[futures[future]] = None
            with self._connection() as db:
                db.executemany("UPDATE rank_series SET source_visible_at=COALESCE(?,source_visible_at),"
                               "date_attempts=date_attempts+1 WHERE series_id=?",
                               [(value, series_id) for series_id, value in dates.items()])
        failed_sizes = self.fill_orientations(self.list_rankings(), progress, fetch_size)
        if failed_sizes:
            status["warnings"].append(f"Chưa kiểm tra được màn ngang/dọc của {failed_sizes} phim; thử lại lượt sau.")
        with self._connection() as db:
            previous = self._read_meta(db).get("rank_status", {})
            if not status["counts"]:
                status = {**previous, "warnings": status["warnings"], "last_attempt": timestamp}
            else:
                status = {**status, "counts": {**previous.get("counts", {}), **status["counts"]},
                          "updated_text": {**previous.get("updated_text", {}), **status["updated_text"]}}
            self._set_meta(db, "rank_status", status)
        return status

    def rank_status(self) -> dict:
        with self._connection() as db:
            return self._read_meta(db).get("rank_status", {})

    def orientations(self) -> dict[str, str]:
        """Saved screen orientation per title: 'landscape' or 'portrait'."""
        with self._connection() as db:
            return {row["series_id"]: "landscape" if row["width"] > row["height"] else "portrait"
                    for row in db.execute("SELECT series_id, width, height FROM series_orientation")}

    def fill_orientations(self, rows: list[dict], progress: Progress | None = None, fetch_size=None) -> int:
        """Read the video size of titles not checked yet; a title keeps it for good.

        Titles in the chosen genres go first. Returns how many lookups failed;
        those titles are retried on the next refresh.
        """
        from hongguo_rank import fetch_player_size
        fetch_size = fetch_size or fetch_player_size
        known = self.orientations()
        genres = self.rank_genres()
        pending = {row["series_id"]: genres_match(genres, row["tags"]) for row in rows if row["series_id"] not in known}
        wanted = sorted(pending, key=lambda series_id: not pending[series_id])[:MAX_ORIENTATION_LOOKUPS]
        if not wanted:
            return 0
        if progress is not None:
            progress(f"Đang kiểm tra màn ngang/dọc của {len(wanted)} phim…")
        sizes, failed = [], 0
        with ThreadPoolExecutor(max_workers=6, thread_name_prefix="hongguo-size") as pool:
            futures = {pool.submit(fetch_size, series_id): series_id for series_id in wanted}
            for future in as_completed(futures):
                try:
                    width, height = future.result()
                    sizes.append((futures[future], width, height, _now()))
                except Exception as exc:
                    failed += 1
                    logger.warning("Chưa đọc được kích thước video %s: %s", futures[future], exc)
        with self._connection() as db:
            db.executemany("INSERT OR REPLACE INTO series_orientation(series_id,width,height,checked_at) VALUES (?,?,?,?)",
                           sizes)
        return failed

    def list_rankings(self, content_type: str | None = None, *, only_mine: bool = False,
                      only_new: bool = False, query: str = "", visible_from: date | None = None,
                      visible_to: date | None = None, only_landscape: bool = False) -> list[dict]:
        """Latest saved ranking rows with their change since the previous saved day.

        ``visible_from``/``visible_to`` bound the local calendar day the title
        first appeared on the source; rows without a known day are excluded
        whenever either bound is given.
        """
        from hongguo_watch import parse_title
        genres = self.rank_genres()
        orientations = self.orientations()
        with self._connection() as db:
            meta = self._read_meta(db)
            dates = {row["content_type"]: row["latest"] for row in db.execute(
                "SELECT content_type, MAX(snapshot_date) AS latest FROM rank_snapshots GROUP BY content_type")}
            rows = []
            for kind, latest in dates.items():
                if content_type and kind != content_type:
                    continue
                before = db.execute("SELECT MAX(snapshot_date) FROM rank_snapshots WHERE content_type=? AND snapshot_date<?",
                                    (kind, latest)).fetchone()[0]
                previous = {row["series_id"]: row for row in db.execute(
                    "SELECT * FROM rank_snapshots WHERE content_type=? AND snapshot_date=?", (kind, before))} if before else {}
                for row in db.execute("SELECT s.*, r.title, r.tags_json, r.cover_url, r.first_ranked, r.source_visible_at "
                                      "FROM rank_snapshots s JOIN rank_series r USING(series_id) "
                                      "WHERE s.content_type=? AND s.snapshot_date=? ORDER BY s.position", (kind, latest)):
                    old = previous.get(row["series_id"])
                    rows.append({**dict(row), "tags": json.loads(row["tags_json"]), "previous_date": before,
                                 "heat_change": row["heat"] - old["heat"] if old else None,
                                 "position_change": old["position"] - row["position"] if old else None,
                                 "new_in_rank": bool(before) and old is None})
        local_bases = {entry.get("base_title") for entry in meta.get("watch_entries", []) if entry.get("base_title")}
        cutoff = datetime.now(timezone.utc).timestamp() - RANK_NEW_DAYS * 86400
        needle = query.strip().casefold()
        result = []
        for row in rows:
            try:
                visible_at = datetime.fromisoformat(row["source_visible_at"]) if row["source_visible_at"] else None
            except ValueError:
                visible_at = None
            visible = visible_at.timestamp() if visible_at else None
            row["visible_day"] = visible_at.astimezone().date() if visible_at else None
            row["is_recent"] = bool(row["is_new_badge"]) or (visible is not None and visible >= cutoff)
            if (visible_from or visible_to) and (row["visible_day"] is None
                                                 or (visible_from and row["visible_day"] < visible_from)
                                                 or (visible_to and row["visible_day"] > visible_to)):
                continue
            row["matches_genres"] = genres_match(genres, row["tags"])
            row["on_local"] = parse_title(row["title"])["base_title"] in local_bases
            row["url"] = f"https://hongguoduanju.com/detail?series_id={row['series_id']}"
            row["orientation"] = orientations.get(row["series_id"])
            if only_mine and not row["matches_genres"]:
                continue
            # Titles not checked yet stay visible so nothing is hidden by mistake.
            if only_landscape and row["orientation"] == "portrait":
                continue
            if only_new and not row["is_recent"]:
                continue
            if needle and needle not in (row["title"] + " " + " ".join(row["tags"])).casefold():
                continue
            result.append(row)
        return result

    def refresh_new_releases(self, progress: Progress | None = None, fetch_stats=None, discover=None,
                             fetch_size=None) -> dict:
        """Find recent comic/AI titles and read today's numbers for them.

        Titles come from the saved catalogue plus every genre list of the
        source (kept in ``release_series`` so the catalogue features are
        untouched). Candidates have no known first-visible day older than the
        window. An ID created before the window is probed once (limited per
        scan), because a title can go public weeks after its ID is created.
        Failed lookups keep that title's earlier numbers.
        """
        from hongguo_rank import RANK_PATHS, discover_recent, fetch_detail_stats, series_created_at
        fetch_stats = fetch_stats or fetch_detail_stats
        discover = discover or discover_recent
        timestamp = _now()
        today = datetime.now().astimezone().date()
        cutoff = datetime.now(timezone.utc).timestamp() - (RELEASE_WINDOW_DAYS + 1) * 86400
        lookback = datetime.now(timezone.utc).timestamp() - RELEASE_LOOKBACK_DAYS * 86400
        warnings = []
        for content_type in RANK_PATHS:
            if progress is not None:
                progress(f"Đang tìm phim mới ra trong {CONTENT_TYPES[content_type]}…")
            try:
                found = discover(content_type, lookback)
            except Exception as exc:
                logger.warning("Chưa dò được phim mới %s: %s", content_type, exc)
                warnings.append(f"Chưa dò được phim mới {CONTENT_TYPES[content_type]}: {exc}")
                continue
            if found.get("failed_pages"):
                warnings.append(f"{CONTENT_TYPES[content_type]}: {found['failed_pages']} trang danh mục chưa đọc được.")
            with self._connection() as db:
                db.executemany(
                    "INSERT INTO release_series(series_id,content_type,title,tags_json,cover_url,episode_count,first_found) "
                    "VALUES (?,?,?,?,?,?,?) ON CONFLICT(series_id) DO UPDATE SET title=excluded.title,"
                    "tags_json=excluded.tags_json,cover_url=excluded.cover_url,episode_count=excluded.episode_count",
                    [(item["series_id"], content_type, item["title"], json.dumps(item["tags"], ensure_ascii=False),
                      item.get("cover_url", ""), item.get("episode_count"), timestamp) for item in found["items"]])
        slots = ",".join("?" for _ in RANK_PATHS)
        with self._connection() as db:
            rows = db.execute(f"SELECT series_id FROM movies WHERE content_type IN ({slots}) "
                              "UNION SELECT series_id FROM release_series", list(RANK_PATHS)).fetchall()
            known_visible = {row["series_id"]: row["source_visible_at"] for row in db.execute(
                f"SELECT series_id, source_visible_at FROM movies WHERE source_visible_at IS NOT NULL "
                f"AND content_type IN ({slots}) UNION ALL SELECT series_id, source_visible_at FROM release_stats "
                "WHERE source_visible_at IS NOT NULL", list(RANK_PATHS))}
            last_read = {row["series_id"]: row["fetched_at"] for row in db.execute(
                "SELECT series_id, MAX(fetched_at) AS fetched_at FROM release_stats GROUP BY series_id")}
        now = datetime.now(timezone.utc).timestamp()
        candidates, probes, fresh = [], [], 0
        for row in rows:
            created = series_created_at(row["series_id"])
            visible = known_visible.get(row["series_id"])
            if created is None or created.timestamp() < lookback:
                continue
            if visible and datetime.fromisoformat(visible).timestamp() < cutoff:
                continue
            # Repeated clicks or a scan right after a refresh skip numbers just read.
            if row["series_id"] in last_read and now - datetime.fromisoformat(last_read[row["series_id"]]).timestamp() < RELEASE_FRESH_SECONDS:
                fresh += 1
                continue
            (probes if not visible and created.timestamp() < cutoff else candidates).append((created, row["series_id"]))
        candidates = [series_id for _, series_id in sorted(candidates, reverse=True)[:MAX_RELEASE_LOOKUPS]
                      + sorted(probes, reverse=True)[:MAX_RELEASE_PROBES]]
        if progress is not None and candidates:
            progress(f"Đang đọc số liệu {len(candidates)} phim mới ra…")
        stats, failed = [], 0
        with ThreadPoolExecutor(max_workers=6, thread_name_prefix="hongguo-release") as pool:
            futures = {pool.submit(fetch_stats, series_id): series_id for series_id in candidates}
            for future in as_completed(futures):
                try:
                    stats.append(future.result())
                except Exception as exc:
                    failed += 1
                    logger.warning("Chưa đọc được số liệu phim mới %s: %s", futures[future], exc)
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            db.executemany(
                "INSERT INTO release_stats(snapshot_date,series_id,source_visible_at,heat,likes,collects,score,"
                "rating_count,fetched_at) VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(snapshot_date,series_id) DO UPDATE SET "
                "source_visible_at=excluded.source_visible_at,heat=excluded.heat,likes=excluded.likes,"
                "collects=excluded.collects,score=excluded.score,rating_count=excluded.rating_count,fetched_at=excluded.fetched_at",
                [(today.isoformat(), item["series_id"], item["source_visible_at"], item["heat"], item["likes"],
                  item["collects"], item["score"], item["rating_count"], timestamp) for item in stats])
            if failed:
                warnings.append(f"Chưa đọc được số liệu {failed}/{len(candidates)} phim (Hongguo đã gỡ trang hoặc mạng lỗi); "
                                "bộ đã có số liệu cũ vẫn hiện, bộ chưa từng đọc được thì chưa hiện.")
        failed_sizes = self.fill_orientations(self.list_new_releases(), progress, fetch_size)
        if failed_sizes:
            warnings.append(f"Chưa kiểm tra được màn ngang/dọc của {failed_sizes} phim; thử lại lượt sau.")
        with self._connection() as db:
            status = {"fetched_at": timestamp, "checked": len(stats) + fresh, "candidates": len(candidates) + fresh,
                      "warnings": warnings}
            self._set_meta(db, "release_status", status)
        return status

    def release_status(self) -> dict:
        with self._connection() as db:
            return self._read_meta(db).get("release_status", {})

    def list_new_releases(self, content_type: str | None = None, *, only_mine: bool = False, query: str = "",
                          visible_from: date | None = None, visible_to: date | None = None,
                          only_landscape: bool = False) -> list[dict]:
        """Latest numbers of each recent title, with the change since its previous reading.

        Titles without a known first-visible day are shown only when no date
        bound is given; their ID creation time keeps them inside the window.
        """
        from hongguo_rank import series_created_at
        from hongguo_watch import parse_title
        genres = self.rank_genres()
        orientations = self.orientations()
        with self._connection() as db:
            meta = self._read_meta(db)
            rows = db.execute(
                "SELECT s.*, COALESCE(m.title,r.title) AS title, COALESCE(m.tags_json,r.tags_json) AS tags_json, "
                "COALESCE(m.cover_url,r.cover_url) AS cover_url, COALESCE(m.content_type,r.content_type) AS content_type, "
                "COALESCE(m.episode_count,r.episode_count) AS episode_count FROM release_stats s "
                "LEFT JOIN movies m USING(series_id) LEFT JOIN release_series r USING(series_id) "
                "WHERE COALESCE(m.title,r.title) IS NOT NULL AND s.snapshot_date="
                "(SELECT MAX(snapshot_date) FROM release_stats WHERE series_id=s.series_id)").fetchall()
            previous = {row["series_id"]: row for row in db.execute(
                "SELECT s.* FROM release_stats s JOIN (SELECT series_id, MAX(snapshot_date) AS latest FROM release_stats "
                "GROUP BY series_id) l USING(series_id) WHERE s.snapshot_date=(SELECT MAX(snapshot_date) FROM release_stats "
                "WHERE series_id=s.series_id AND snapshot_date<l.latest)")}
            ranked = {row["series_id"]: row["position"] for row in db.execute(
                "SELECT series_id, position FROM rank_snapshots s WHERE snapshot_date="
                "(SELECT MAX(snapshot_date) FROM rank_snapshots WHERE content_type=s.content_type)")}
        local_bases = {entry.get("base_title") for entry in meta.get("watch_entries", []) if entry.get("base_title")}
        earliest = datetime.now().astimezone().date() - timedelta(days=RELEASE_WINDOW_DAYS)
        needle = query.strip().casefold()
        result = []
        for raw in rows:
            row = {**dict(raw), "tags": json.loads(raw["tags_json"])}
            if content_type and row["content_type"] != content_type:
                continue
            visible_at = datetime.fromisoformat(row["source_visible_at"]) if row["source_visible_at"] else None
            row["visible_day"] = visible_at.astimezone().date() if visible_at else None
            created = series_created_at(row["series_id"])
            if (row["visible_day"] or (created.astimezone().date() if created else earliest)) < earliest:
                continue
            if (visible_from or visible_to) and (row["visible_day"] is None
                                                 or (visible_from and row["visible_day"] < visible_from)
                                                 or (visible_to and row["visible_day"] > visible_to)):
                continue
            old = previous.get(row["series_id"])
            row["heat_change"] = (row["heat"] - old["heat"]) if old and row["heat"] is not None and old["heat"] is not None else None
            row["likes_change"] = (row["likes"] - old["likes"]) if old and row["likes"] is not None and old["likes"] is not None else None
            row["previous_date"] = old["snapshot_date"] if old else None
            row["rank_position"] = ranked.get(row["series_id"])
            row["matches_genres"] = genres_match(genres, row["tags"])
            row["on_local"] = parse_title(row["title"])["base_title"] in local_bases
            row["url"] = f"https://hongguoduanju.com/detail?series_id={row['series_id']}"
            row["orientation"] = orientations.get(row["series_id"])
            if only_mine and not row["matches_genres"]:
                continue
            # Titles not checked yet stay visible so nothing is hidden by mistake.
            if only_landscape and row["orientation"] == "portrait":
                continue
            if needle and needle not in (row["title"] + " " + " ".join(row["tags"])).casefold():
                continue
            result.append(row)
        return result

    def pending_notifications(self) -> list[dict]:
        with self._connection() as db:
            rows = db.execute("SELECT m.* FROM notification_outbox n JOIN movies m USING(series_id) "
                              "WHERE n.notified_at IS NULL ORDER BY n.created_at, m.rowid").fetchall()
            updates = db.execute("SELECT * FROM watch_updates WHERE notified_at IS NULL ORDER BY created_at, rowid").fetchall()
            ranked = db.execute(
                "SELECT r.*, s.heat FROM rank_series r JOIN rank_snapshots s USING(series_id) "
                # Portrait titles are never alerted; the user only makes landscape videos.
                "WHERE r.notify=1 AND r.notified_at IS NULL "
                "AND r.series_id NOT IN (SELECT series_id FROM series_orientation WHERE height>=width) AND s.snapshot_date="
                "(SELECT MAX(snapshot_date) FROM rank_snapshots WHERE series_id=r.series_id) "
                "ORDER BY r.first_ranked, s.position").fetchall()
        selected = set(self.settings()["content_types"])
        records = [{**self._movie(row), "kind": "new_movie", "event_key": f"movie:{row['series_id']}",
                    "notification_key": f"movie:{row['series_id']}"} for row in rows] + [self._update(row) for row in updates]
        # Hot-ranking alerts follow the chosen genres, not the catalogue scope.
        return [record for record in records if record.get("content_type", "real-drama") in selected] + [
            {"series_id": row["series_id"], "title": row["title"], "content_type": row["content_type"],
             "heat": row["heat"], "kind": "hot_rank", "event_key": f"rank:{row['series_id']}",
             "notification_key": f"rank:{row['series_id']}"} for row in ranked]

    def mark_notified(self, ids: list[str]) -> None:
        with self._connection() as db:
            for key in ids:
                key = str(key)
                if key.startswith("update:"):
                    db.execute("UPDATE watch_updates SET notified_at=? WHERE event_key=? AND notified_at IS NULL", (_now(), key[7:]))
                elif key.startswith("rank:"):
                    db.execute("UPDATE rank_series SET notified_at=? WHERE series_id=? AND notified_at IS NULL", (_now(), key[5:]))
                else:
                    series_id = key[6:] if key.startswith("movie:") else key
                    db.execute("UPDATE notification_outbox SET notified_at=? WHERE series_id=? AND notified_at IS NULL", (_now(), series_id))

    def notify_pending(self, sender: Callable[[list[dict]], None]) -> int:
        """Send and acknowledge one outbox batch while excluding other senders.

        The OS lock spans reading, sending and acknowledgement, so a scheduled
        worker and an open GUI cannot both send the same pending batch. A failed
        sender leaves every item pending for the next attempt.
        """
        with _scan_lock(self.notification_lock_path) as locked:
            if not locked:
                return 0
            movies = self.pending_notifications()
            if not movies:
                return 0
            sender(movies)
            self.mark_notified([movie.get("notification_key", movie["series_id"]) for movie in movies])
            return len(movies)

    def scan(self, progress: Progress | None = None, *, force_search: bool = False,
             search_limit: int | None = None, agent_limit: int | None = None) -> dict:
        with _scan_lock(self.lock_path) as locked:
            if not locked:
                return {"status": "busy", "total": self.metadata()["movie_count"],
                        "new_count": 0, "new_movies": [], "updates_count": 0, "updates": []}
            try:
                settings = self.settings()
                selected_types = settings["content_types"]
                with self._connection() as db:
                    self._set_meta(db, "last_attempt", _now())
                    before = self._read_meta(db)
                # Independent of the catalogue: a catalogue failure below must
                # not discard today's hot-ranking numbers, and vice versa.
                try:
                    rank_warnings = self.refresh_rankings(progress)["warnings"]
                except Exception as exc:
                    logger.warning("Bảng xếp hạng chưa cập nhật: %s", exc)
                    rank_warnings = [f"Bảng xếp hạng chưa cập nhật: {exc}"]
                if before.get("watch_root"):
                    self.sync_local_library(Path(before["watch_root"]))
                movies_by_id: dict[str, dict] = {}
                catalogue_warnings: list[str] = []
                advertised_total = 0
                category_counts = {}
                for content_type in selected_types:
                    snapshot = crawl_catalogue(progress) if content_type == "real-drama" else crawl_catalogue(progress, content_type)
                    if not snapshot or len({movie["series_id"] for movie in snapshot}) != len(snapshot):
                        raise MonitorError(f"Không lưu danh mục {content_type}: dữ liệu rỗng hoặc lặp mã phim.")
                    category_counts[content_type] = len(snapshot)
                    advertised_total += getattr(snapshot, "advertised_total", len(snapshot))
                    catalogue_warnings.extend(f"{CONTENT_TYPES[content_type]}: {warning}" for warning in getattr(snapshot, "warnings", []))
                    for source_movie in snapshot:
                        movie = {**source_movie, "content_type": source_movie.get("content_type", content_type)}
                        if movie["content_type"] != content_type:
                            raise MonitorError(f"Danh mục {content_type} chứa bản ghi sai loại phim.")
                        previous = movies_by_id.get(movie["series_id"])
                        if previous is not None:
                            if any(previous.get(key) != movie.get(key) for key in ("title", "episode_count", "intro", "cover_url", "tags")):
                                raise MonitorError(f"Mã phim {movie['series_id']} có dữ liệu mâu thuẫn giữa các danh mục; chưa lưu lần dò này.")
                        else:
                            movies_by_id[movie["series_id"]] = movie
                catalogue_count = len(movies_by_id)
                with self._connection() as db:
                    current_meta = self._read_meta(db)
                    category_baselines = dict(current_meta.get("category_baselines", {}))
                    known_before_enrichment = {row[0] for row in db.execute("SELECT series_id FROM movies")}
                    unresolved_rows = db.execute(
                        "SELECT * FROM movies WHERE source_date_eligible=1 AND source_visible_at IS NULL "
                        "ORDER BY COALESCE(source_date_last_attempt,0), first_seen, rowid").fetchall()
                entries = self._linked_entries(current_meta.get("watch_entries", []), current_meta.get("watch_links", {}))
                watch_warnings = []
                refreshed = []
                if entries:
                    known_selected = self.list_movies()
                    previous_matches = match_local_catalogue(entries, known_selected)
                    wanted_ids = {item["series_id"] for item in previous_matches.get("confirmed", [])}
                    missing_watched = [movie for movie in known_selected if movie["series_id"] in wanted_ids
                                       and movie["series_id"] not in movies_by_id]
                    refreshed, watch_warnings = refresh_watched_movies(missing_watched, progress)
                    for movie in refreshed:
                        movies_by_id[movie["series_id"]] = movie
                movies = list(movies_by_id.values())
                initial_baseline = not any(category_baselines.get(content_type) for content_type in selected_types)
                candidates = [movie for movie in movies if category_baselines.get(movie["content_type"])
                              and movie["series_id"] not in known_before_enrichment]
                lookup_epoch = int(time.time())
                due_rows = [row for row in unresolved_rows if row["content_type"] in selected_types and
                            (row["source_date_last_attempt"] is None or lookup_epoch - row["source_date_last_attempt"]
                             >= _source_date_backoff(row["source_date_attempts"]))]
                candidates.extend(self._movie(row) for row in due_rows[:MAX_DATE_RECOVERIES_PER_SCAN])
                source_dates, source_warnings = enrich_source_dates(candidates, progress)
                matches = match_local_catalogue(entries, movies) if entries else None
                timestamp = _now()
                with self._connection() as db:
                    db.execute("BEGIN IMMEDIATE")
                    meta = self._read_meta(db)
                    category_baselines = dict(meta.get("category_baselines", {}))
                    known = {row[0] for row in db.execute("SELECT series_id FROM movies")}
                    new_movies = []
                    for movie in movies:
                        new = (bool(category_baselines.get(movie["content_type"])) and movie["series_id"] not in known
                               and movie.get("origin", "catalogue") != "watch_search")
                        db.execute("""
                            INSERT INTO movies(series_id,title,cover_url,intro,tags_json,episode_count,first_seen,last_seen,is_new,source_visible_at,source_date_eligible,content_type)
                                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                            ON CONFLICT(series_id) DO UPDATE SET title=excluded.title,cover_url=excluded.cover_url,
                                intro=excluded.intro,tags_json=excluded.tags_json,episode_count=excluded.episode_count,
                                last_seen=excluded.last_seen,content_type=excluded.content_type,
                                source_visible_at=COALESCE(excluded.source_visible_at,movies.source_visible_at)
                        """, (movie["series_id"], movie["title"], movie["cover_url"], movie["intro"],
                              json.dumps(movie["tags"], ensure_ascii=False), movie["episode_count"],
                              timestamp, timestamp, int(new), source_dates.get(movie["series_id"], movie.get("source_visible_at")), int(new), movie["content_type"]))
                        if new:
                            db.execute("INSERT OR IGNORE INTO notification_outbox(series_id,created_at) VALUES (?,?)",
                                       (movie["series_id"], timestamp))
                            new_movies.append({**movie, "first_seen": timestamp, "is_new": True,
                                               "source_visible_at": source_dates.get(movie["series_id"])})
                    db.executemany(
                        "UPDATE movies SET source_visible_at=COALESCE(?,source_visible_at), "
                        "source_date_attempts=source_date_attempts+1,source_date_last_attempt=? "
                        "WHERE series_id=? AND source_date_eligible=1",
                        [(value, lookup_epoch, series_id) for series_id, value in source_dates.items()])
                    updates = self._record_watch(db, matches, movies, timestamp) if matches is not None else []
                    unresolved_count = db.execute("SELECT COUNT(*) FROM movies WHERE source_date_eligible=1 "
                                                  "AND source_visible_at IS NULL").fetchone()[0]
                    unresolved_warnings = ([f"Còn {unresolved_count} phim mới phát hiện chưa có ngày hiển thị đầu tiên; "
                                            "sẽ tự thử lại có giới hạn ở những lần dò sau."] if unresolved_count else [])
                    initialized_types = [content_type for content_type in selected_types if not category_baselines.get(content_type)]
                    category_baselines.update({content_type: True for content_type in selected_types})
                    self._set_meta(db, "category_baselines", category_baselines)
                    self._set_meta(db, "baseline_initialized", all(category_baselines.get(content_type) for content_type in selected_types))
                    self._set_meta(db, "last_scan", timestamp)
                    self._set_meta(db, "catalogue_count", catalogue_count)
                    self._set_meta(db, "category_counts", category_counts)
                    self._set_meta(db, "advertised_total", advertised_total)
                    self._set_meta(db, "watched_refreshed_count", len(refreshed))
                    self._set_meta(db, "last_error", "")
                    self._set_meta(db, "last_warning", "\n".join(catalogue_warnings + watch_warnings + source_warnings
                                                                + unresolved_warnings + rank_warnings))
                # Needs the catalogue just saved; its failure must not fail the scan.
                try:
                    release_warnings = self.refresh_new_releases(progress)["warnings"]
                except Exception as exc:
                    logger.warning("Phim mới ra chưa cập nhật: %s", exc)
                    release_warnings = [f"Phim mới ra chưa cập nhật: {exc}"]
                if release_warnings:
                    with self._connection() as db:
                        previous_warning = self._read_meta(db).get("last_warning", "")
                        self._set_meta(db, "last_warning", "\n".join(([previous_warning] if previous_warning else [])
                                                                  + release_warnings))
                search_result = None
                agent_result = None
                if settings.get("agent_enabled"):
                    try:
                        agent_result = self._agent_research(progress, force=force_search, limit=agent_limit)
                        updates.extend(agent_result["updates"])
                        if agent_result["warnings"]:
                            with self._connection() as db:
                                previous_warning = self._read_meta(db).get("last_warning", "")
                                self._set_meta(db, "last_warning", "\n".join(([previous_warning] if previous_warning else [])
                                                                          + agent_result["warnings"]))
                    except Exception as exc:
                        logger.warning("AI agent chưa hoàn tất: %s", exc)
                        with self._connection() as db:
                            failure_meta = self._read_meta(db)
                            previous_warning = failure_meta.get("last_warning", "")
                            failed_agent = dict(failure_meta.get("agent_status", {}))
                            failed_agent.update({"failed": failed_agent.get("failed", 0) + 1, "running": False,
                                                 "coverage_complete": False, "network_error": True,
                                                 "fatal_error": str(exc)})
                            failed_agent["remaining"] = max(0, failed_agent.get("total", 0) - failed_agent.get("checked", 0))
                            self._set_meta(db, "agent_status", failed_agent)
                            self._set_meta(db, "last_warning", "\n".join(([previous_warning] if previous_warning else [])
                                                                       + [f"AI agent chưa hoàn tất: {exc}; các kết quả đã xác minh được giữ lại."]))
                            agent_result = {**failed_agent, "updates": [], "warnings": []}
                elif settings.get("deep_search"):
                    try:
                        search_result = self._deep_search(progress, force=force_search, limit=search_limit)
                        updates.extend(search_result["updates"])
                        if search_result["warnings"]:
                            with self._connection() as db:
                                previous_warning = self._read_meta(db).get("last_warning", "")
                                self._set_meta(db, "last_warning", "\n".join(([previous_warning] if previous_warning else [])
                                                                          + search_result["warnings"]))
                    except Exception as exc:
                        logger.warning("Tra thêm theo tên chưa hoàn tất: %s", exc)
                        with self._connection() as db:
                            failure_meta = self._read_meta(db)
                            previous_warning = failure_meta.get("last_warning", "")
                            failed_search = dict(failure_meta.get("search_status", {}))
                            failed_search.update({"failed": failed_search.get("failed", 0) + 1, "running": False,
                                                  "coverage_complete": False, "fatal_error": str(exc)})
                            failed_search["remaining"] = max(0, failed_search.get("total", 0) - failed_search.get("checked", 0))
                            self._set_meta(db, "search_status", failed_search)
                            search_result = {**failed_search, "updates": [], "warnings": []}
                            self._set_meta(db, "last_warning", "\n".join(([previous_warning] if previous_warning else [])
                                                                       + [f"Tra thêm theo tên chưa hoàn tất: {exc}; các nhóm đã tra được lưu để tiếp tục."]))
                return {"status": "baseline" if initial_baseline else "ok", "total": len(movies),
                        "new_count": len(new_movies), "new_movies": new_movies,
                        "updates_count": len(updates), "updates": updates,
                        "initialized_categories": initialized_types, "watch_summary": self.watch_summary(),
                        "agent_status": {key: value for key, value in agent_result.items() if key not in ("updates", "warnings")} if agent_result else {},
                        "search_status": {key: value for key, value in search_result.items() if key not in ("updates", "warnings")} if search_result else {}}
            except Exception as exc:
                with self._connection() as db:
                    self._set_meta(db, "last_error", str(exc))
                raise
