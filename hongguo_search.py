"""Read public Hongguo search through an ordinary, isolated Windows browser.

The browser navigates public pages and runs the site's own JavaScript.  We only
read its already-returned search response; no signed/private requests are made.
"""
from __future__ import annotations

import base64
from collections import deque
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
from urllib.parse import quote, urlsplit
from urllib.request import urlopen
import uuid

from hongguo_watch import normalize_title, parse_title, readable_family_title


logger = logging.getLogger(__name__)
CONTENT_TYPES = {"real-drama", "comic-drama", "ai-drama"}
QUERY_TIMEOUT = 25.0


class SearchError(RuntimeError):
    pass


def search_query(entry: dict) -> str:
    """A readable family query, removing only a season already established locally."""
    title = parse_title(str(entry.get("title", "")))["title"]
    base = entry.get("base_title")
    if entry.get("season"):
        candidate = readable_family_title(title)
        if normalize_title(candidate) == base:
            return candidate
        if title[-1:] in "23456789" and normalize_title(title[:-1]) == base:
            return title[:-1].strip()
    return title


def find_browser() -> Path:
    """Find an installed vendor browser; never borrow a user's browser profile."""
    candidates = []
    for variable in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        parent = os.environ.get(variable)
        if parent:
            candidates.extend([Path(parent) / "Google/Chrome/Application/chrome.exe",
                               Path(parent) / "Microsoft/Edge/Application/msedge.exe"])
    for path in candidates:
        if path.is_file():
            return path.resolve()
    raise SearchError("Cần Chrome hoặc Microsoft Edge đã cài để tìm phim ngoài danh mục Hongguo.")


def _read_debug_port(profile: Path, deadline: float) -> int:
    """Chrome may create and briefly lock this file before finishing its write."""
    port_path = profile / "DevToolsActivePort"
    while time.monotonic() < deadline:
        try:
            lines = port_path.read_text(encoding="utf-8").splitlines()
            if len(lines) >= 2:
                port = int(lines[0])
                if 1 <= port <= 65535 and re.fullmatch(r"/devtools/browser/[A-Za-z0-9-]+", lines[1]):
                    return port
        except (FileNotFoundError, PermissionError, ValueError):
            pass
        time.sleep(0.1)
    raise SearchError("Trình duyệt tìm kiếm chưa cung cấp cổng nội bộ hợp lệ sau 10 giây.")


def _valid_types(content_types: list[str]) -> set[str]:
    if not isinstance(content_types, list) or not content_types or any(not isinstance(item, str) or item not in CONTENT_TYPES for item in content_types):
        raise ValueError("Danh sách loại phim tìm kiếm không hợp lệ.")
    return set(content_types)


def _same_family(title: str, expected_family_key: str) -> bool:
    parsed = parse_title(title)
    cleaned = parsed["title"]
    return (parsed["base_title"] == expected_family_key
            or (cleaned[-1:] in "23456789" and normalize_title(cleaned[:-1]) == expected_family_key))


def parse_search_payload(payload: dict, content_types: list[str], *, known_content_types: dict[str, str] | None = None,
                         expected_family_key: str | None = None) -> dict:
    """Validate the public response. Unknown format is never guessed from genre tags."""
    allowed = _valid_types(content_types)
    if not isinstance(payload, dict) or not isinstance(payload.get("searchList"), list):
        code = payload.get("code", "invalid_payload") if isinstance(payload, dict) else "invalid_payload"
        raise SearchError(f"Hongguo chưa trả về kết quả tìm kiếm hợp lệ ({str(code)[:80]}).")
    rows = payload["searchList"]
    if len(rows) > 100:
        raise SearchError("Kết quả tìm kiếm Hongguo lớn bất thường.")
    page = payload.get("pageNum")
    has_more = payload.get("hasMore")
    if isinstance(page, bool) or not isinstance(page, int) or page < 1 or not isinstance(has_more, bool):
        raise SearchError("Phân trang tìm kiếm Hongguo không hợp lệ.")
    known = known_content_types or {}
    movies, warnings, seen, titles = [], [], set(), []
    for row in rows:
        if not isinstance(row, dict) or row.get("doc_type") != 23:
            continue  # Actors and editorial suggestions are not drama records.
        video = row.get("video_data")
        if not isinstance(video, dict):
            continue
        series_id, title, count = video.get("series_id"), video.get("series_title"), video.get("episode_cnt")
        if isinstance(title, str) and title.strip() and len(title) <= 1000:
            titles.append(title)
            if expected_family_key and not _same_family(title, expected_family_key):
                continue
        if (not isinstance(series_id, str) or not re.fullmatch(r"[0-9]{1,32}", series_id)
                or not isinstance(title, str) or not title.strip() or len(title) > 1000
                or isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 100000):
            warnings.append("Đã bỏ một kết quả thiếu mã, tên hoặc số tập hợp lệ.")
            continue
        if series_id in seen:
            continue
        category_list = video.get("category_list", [])
        tags = [item["name"].strip() for item in category_list
                if isinstance(item, dict) and isinstance(item.get("name"), str) and item["name"].strip()] if isinstance(category_list, list) else []
        # The site's public search renderer maps genre 205 to the visible 漫剧
        # badge. 203 only means 短剧; it does NOT distinguish真人剧 from AI剧.
        explicit = video.get("content_type")
        known_type = known.get(series_id)
        if isinstance(known_type, str) and known_type in CONTENT_TYPES:
            content_type, evidence = known_type, "category-id"
        elif isinstance(explicit, str) and explicit in CONTENT_TYPES:
            content_type, evidence = explicit, "search-content-type"
        elif "AI剧" in tags:
            content_type, evidence = "ai-drama", "search-label:AI剧"
        elif "真人剧" in tags:
            content_type, evidence = "real-drama", "search-label:真人剧"
        elif str(video.get("genre", "")) == "205" or "漫剧" in tags:
            content_type, evidence = "comic-drama", "search-label:漫剧"
        else:
            warnings.append(f"Chưa xác định loại phim của mã {series_id}; chưa tự ghép.")
            continue
        if content_type not in allowed:
            continue
        cover, intro = video.get("series_cover", ""), video.get("series_intro", "")
        try:
            valid_cover = isinstance(cover, str) and (not cover or (urlsplit(cover).scheme == "https" and urlsplit(cover).hostname))
        except ValueError:
            valid_cover = False
        if not valid_cover or not isinstance(intro, str):
            warnings.append(f"Mã {series_id} có mô tả hoặc ảnh không hợp lệ; chưa tự ghép.")
            continue
        movies.append({"series_id": series_id, "title": title.strip(), "episode_count": count,
                       "cover_url": cover, "intro": intro, "tags": tags, "content_type": content_type,
                       "type_evidence": evidence, "url": f"https://hongguoduanju.com/detail?series_id={series_id}",
                       "discovery_source": "public-browser-search"})
        seen.add(series_id)
    return {"movies": movies, "has_more": has_more, "page_num": page, "raw_titles": titles,
            "warning": " ".join(dict.fromkeys(warnings))}


class _CDP:
    """Route responses by command ID while retaining interleaved browser events."""
    def __init__(self, socket) -> None:
        self.socket = socket
        self.sequence = 0
        self.events = deque()
        self.responses = {}

    def send(self, method: str, params: dict | None = None) -> int:
        self.sequence += 1
        self.socket.send(json.dumps({"id": self.sequence, "method": method, "params": params or {}}))
        return self.sequence

    def _receive(self, deadline: float) -> None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Hết thời gian chờ Hongguo.")
        message = json.loads(self.socket.recv(timeout=remaining))
        if "id" in message:
            self.responses[message["id"]] = message
        elif "method" in message:
            self.events.append(message)

    def command(self, method: str, params: dict | None, deadline: float) -> dict:
        identifier = self.send(method, params)
        while identifier not in self.responses:
            self._receive(deadline)
        response = self.responses.pop(identifier)
        if response.get("error"):
            raise SearchError(f"Trình duyệt không hoàn tất {method}: {response['error'].get('message', '')[:160]}")
        return response.get("result", {})

    def event(self, deadline: float) -> dict:
        while not self.events:
            self._receive(deadline)
        return self.events.popleft()


class BrowserSearch:
    def __init__(self, app_dir: Path, *, known_content_types: dict[str, str] | None = None) -> None:
        self.app_dir = Path(app_dir).resolve()
        self.known_content_types = dict(known_content_types or {})
        self.profile = None
        self.job = None
        self.process = None
        self.socket = None
        self.cdp = None

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *_args):
        self.close()

    def start(self) -> None:
        if self.cdp is not None:
            return
        if os.name != "nt":
            raise SearchError("Tìm kiếm trình duyệt tự động hiện dành cho Windows.")
        browser = find_browser()
        cache_root = (self.app_dir / "data/hongguo/search-browser-cache").resolve()
        if not cache_root.is_relative_to(self.app_dir):
            raise SearchError("Thư mục tạm trình duyệt nằm ngoài thư mục app.")
        cache_root.mkdir(parents=True, exist_ok=True)
        self.profile = Path(tempfile.mkdtemp(prefix="owned-", dir=cache_root)).resolve()
        try:
            import win32job
            import win32process
            from websockets.sync.client import connect
            self.job = win32job.CreateJobObject(None, "Local\\HongguoSearch-" + uuid.uuid4().hex)
            limits = win32job.QueryInformationJobObject(self.job, win32job.JobObjectExtendedLimitInformation)
            limits["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            win32job.SetInformationJobObject(self.job, win32job.JobObjectExtendedLimitInformation, limits)
            arguments = [str(browser), "--headless", "--no-first-run", "--no-default-browser-check",
                         "--remote-debugging-port=0", "--remote-debugging-address=127.0.0.1",
                         "--user-data-dir=" + str(self.profile), "about:blank"]
            self.process, thread, _pid, _tid = win32process.CreateProcess(
                None, subprocess.list2cmdline(arguments), None, None, False,
                subprocess.CREATE_NO_WINDOW | win32process.CREATE_SUSPENDED, None, str(self.app_dir), win32process.STARTUPINFO())
            try:
                # Assign before resuming: closing the GUI or a crash closes the job
                # handle and kills this browser tree, never the user's Chrome.
                win32job.AssignProcessToJobObject(self.job, self.process)
                win32process.ResumeThread(thread)
            except Exception:
                win32process.TerminateProcess(self.process, 1)
                raise
            finally:
                thread.Close()
            deadline = time.monotonic() + 10
            port = _read_debug_port(self.profile, deadline)
            with urlopen(f"http://127.0.0.1:{port}/json/list", timeout=3) as response:
                targets = json.loads(response.read(1024 * 1024))
            target = next(item for item in targets if item.get("type") == "page")
            endpoint = target["webSocketDebuggerUrl"]
            parts = urlsplit(endpoint)
            if parts.scheme != "ws" or parts.hostname not in {"127.0.0.1", "localhost"} or parts.port != port:
                raise SearchError("Trình duyệt trả về kết nối không phải localhost.")
            self.socket = connect(endpoint, open_timeout=3, close_timeout=1, max_size=16 * 1024 * 1024)
            self.cdp = _CDP(self.socket)
            deadline = time.monotonic() + 3
            self.cdp.command("Network.enable", {}, deadline)
            self.cdp.command("Page.enable", {}, deadline)
        except Exception as exc:
            self.close()
            if isinstance(exc, SearchError):
                raise
            raise SearchError(f"Không khởi động được trình duyệt tìm kiếm: {exc}") from exc

    def close(self) -> None:
        if self.socket is not None:
            try:
                self.socket.close()
            except Exception:
                pass
        self.socket = self.cdp = None
        if self.job is not None:
            self.job.Close()
            self.job = None
        if self.process is not None:
            try:
                import win32event
                win32event.WaitForSingleObject(self.process, 3000)
            finally:
                self.process.Close()
                self.process = None
        if self.profile is not None:
            profile, self.profile = self.profile, None
            cache_root = (self.app_dir / "data/hongguo/search-browser-cache").resolve()
            if profile.parent == cache_root and profile.name.startswith("owned-") and profile.is_relative_to(self.app_dir):
                for attempt in range(3):
                    try:
                        shutil.rmtree(profile)
                        break
                    except FileNotFoundError:
                        break
                    except OSError:
                        if attempt == 2:
                            logger.warning("Chưa xóa được thư mục tạm trình duyệt đã dừng: %s", profile.name)
                        else:
                            time.sleep(0.2)

    def _page(self, query: str, page: int, deadline: float) -> dict:
        self.cdp.events.clear()
        url = "https://hongguoduanju.com/search/" + quote(query, safe="")
        if page > 1:
            url += f"?page={page}"
        navigation = self.cdp.command("Page.navigate", {"url": url}, deadline)
        if navigation.get("errorText"):
            raise SearchError("Không mở được trang tìm kiếm Hongguo: " + navigation["errorText"])
        loader = navigation.get("loaderId")
        requests = set()
        while time.monotonic() < deadline:
            event = self.cdp.event(deadline)
            params = event.get("params", {})
            if event["method"] == "Network.responseReceived":
                response = params.get("response", {})
                parts = urlsplit(response.get("url", ""))
                if (parts.hostname == "hongguoduanju.com" and parts.path.rstrip("/") == "/api/search/result"
                        and (not loader or params.get("loaderId") == loader)):
                    status = response.get("status")
                    if status in {401, 403, 429}:
                        raise SearchError("Hongguo yêu cầu xác minh hoặc đang giới hạn tìm kiếm. Đã dừng tự động.")
                    if status != 200:
                        raise SearchError(f"Tìm kiếm Hongguo gặp lỗi HTTP {status}.")
                    requests.add(params["requestId"])
            elif event["method"] == "Network.loadingFinished" and params.get("requestId") in requests:
                response = self.cdp.command("Network.getResponseBody", {"requestId": params["requestId"]}, deadline)
                body = response.get("body", "")
                if response.get("base64Encoded"):
                    body = base64.b64decode(body, validate=True).decode("utf-8")
                if len(body) > 8 * 1024 * 1024:
                    raise SearchError("Kết quả tìm kiếm Hongguo lớn bất thường.")
                try:
                    return json.loads(body)
                except ValueError as exc:
                    raise SearchError("Hongguo không trả về dữ liệu tìm kiếm; có thể cần xác minh trên website.") from exc
            elif event["method"] == "Network.loadingFailed" and params.get("requestId") in requests:
                raise SearchError("Kết nối tìm kiếm Hongguo bị gián đoạn.")
        raise TimeoutError("Hết thời gian chờ Hongguo.")

    def search(self, query: str, content_types: list[str], max_pages: int = 3,
               expected_family_key: str | None = None, known_type_map: dict[str, str] | None = None) -> dict:
        _valid_types(content_types)
        if not isinstance(query, str) or not query.strip() or len(query) > 200 or any(ord(char) < 32 for char in query):
            raise ValueError("Tên phim dùng để tìm kiếm không hợp lệ.")
        if isinstance(max_pages, bool) or not isinstance(max_pages, int) or not 1 <= max_pages <= 3:
            raise ValueError("Chỉ đọc tối đa 3 trang tìm kiếm mỗi lần.")
        started = time.monotonic()
        deadline = started + QUERY_TIMEOUT
        self.start()
        query = query.strip()
        movies, warnings, seen = [], [], set()
        has_more, completed_pages = False, 0
        coverage_reason = ""
        source_error = ""
        known_types = {**self.known_content_types, **(known_type_map or {})}
        try:
            for page in range(1, max_pages + 1):
                result = parse_search_payload(self._page(query, page, deadline), content_types,
                                              known_content_types=known_types, expected_family_key=expected_family_key)
                if result["page_num"] != page:
                    raise SearchError("Hongguo trả về sai trang tìm kiếm yêu cầu.")
                completed_pages = page
                has_more = result["has_more"]
                if result["warning"]:
                    warnings.append(result["warning"])
                for movie in result["movies"]:
                    if movie["series_id"] not in seen:
                        movies.append(movie)
                        seen.add(movie["series_id"])
                if not has_more:
                    break
                # Results are relevance-ranked: once a whole page holds no
                # title of this family, later pages are only recommendations.
                if expected_family_key and not any(_same_family(title, expected_family_key)
                                                   for title in result["raw_titles"]):
                    has_more = False
                    break
                # Recommendations may be interleaved with exact seasons. A
                # mixed/short page does not prove that later pages lack them.
                # Follow the site's pagination within the existing time/page cap.
                if not expected_family_key and page == 1:
                    coverage_reason = "Chưa có tên bộ chuẩn để lọc các trang tìm kiếm tiếp theo."
                    break
        except Exception as exc:
            # A subsequent query starts a fresh browser after any transport/page
            # failure. Never report an unsuccessful first page as an empty result.
            self.close()
            if not completed_pages:
                if isinstance(exc, SearchError):
                    raise
                raise SearchError(f"Chưa hoàn tất tìm kiếm Hongguo trong {QUERY_TIMEOUT:g} giây: {exc}") from exc
            has_more = True
            source_error = str(exc)[:500]
            coverage_reason = "Nguồn lỗi khi đọc trang tìm kiếm tiếp theo."
            warnings.append("Chỉ lấy được một phần kết quả: " + str(exc))
        if has_more:
            if not coverage_reason:
                coverage_reason = f"Đã đạt giới hạn {max_pages} trang tìm kiếm cho một bộ."
            warnings.append(coverage_reason)
            warnings.append(f"Đã kiểm tra {completed_pages} trang kết quả; nguồn còn trang khác, chưa thể khẳng định đã tìm đủ mọi phần phim.")
        return {"movies": movies, "has_more": has_more, "warning": " ".join(dict.fromkeys(warnings)),
                "coverage_reason": coverage_reason, "source_error": source_error,
                "query": query, "pages_checked": completed_pages,
                "seconds": round(time.monotonic() - started, 2)}
