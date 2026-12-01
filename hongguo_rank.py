"""Read the public Hongguo hot rankings (热播榜) for comic and AI dramas.

The ranking pages are server rendered and refreshed daily by the source. Each
entry shows a composite heat value (热度), score, favourites and likes. Heat is
the source's own blend of viewing and interaction; it is not a view count.
Any structural surprise raises ``RankError`` instead of returning guessed data.
"""
from __future__ import annotations

import html as html_lib
import json
import math
import re
import time
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


RANK_PATHS = {"comic-drama": "hot-comic-drama", "ai-drama": "hot-ai-drama"}
RANK_URL = "https://hongguoduanju.com/rank/{path}"
DETAIL_URL = "https://hongguoduanju.com/detail?series_id={series_id}"
PLAYER_URL = "https://hongguoduanju.com/player/{series_id}"
MAX_RANK_PAGES = 10
MAX_LISTING_PAGES = 40
MAX_RANK_BYTES = 4 * 1024 * 1024
_UNITS = {"": 1, "万": 10_000, "亿": 100_000_000}


class RankError(RuntimeError):
    """The ranking could not be read completely; keep the previous snapshot."""


def parse_count(text: str) -> int:
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(万|亿)?\s*", text or "")
    if match is None:
        raise RankError(f"Số liệu bảng xếp hạng không hợp lệ: {text!r}")
    return round(float(match.group(1)) * _UNITS[match.group(2) or ""])


def _text(fragment: str) -> str:
    # The source occasionally embeds NUL/control characters inside titles.
    return re.sub(r"[\x00-\x1f\x7f]+", "", html_lib.unescape(re.sub(r"<[^>]+>", "", fragment))).strip()


def _updated_text(page_html: str) -> str:
    marker = re.search(r"\b_ROUTER_DATA\s*=\s*", page_html)
    if marker is None:
        return ""
    try:
        root, _ = json.JSONDecoder().raw_decode(page_html[marker.end():].lstrip())
        pages = [value for key, value in root["loaderData"].items() if key.startswith("rank_") and isinstance(value, dict)]
    except (ValueError, TypeError, KeyError):
        return ""
    for page in pages:
        if isinstance(page.get("updatedText"), str):
            return page["updatedText"].strip()[:200]
    return ""


def parse_rank_page(page_html: str, content_type: str, first_position: int = 1) -> dict:
    """Return the entries of one rendered ranking page in displayed order."""
    if content_type not in RANK_PATHS:
        raise ValueError(f"Loại phim không có bảng xếp hạng: {content_type}")
    # The source injects NULs at random places (seen: aria-label="作品互动数\x00\x00据").
    page_html = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", page_html)
    covers = {_text(alt): src for src, alt in
              re.findall(r'<img[^>]*?src="(https://[^"]+)"[^>]*?alt="([^"]*?)封面"', page_html)}
    starts = list(re.finditer(r'id="rank-title-(\d{1,32})"', page_html))
    items = []
    for index, start in enumerate(starts):
        end = starts[index + 1].start() if index + 1 < len(starts) else len(page_html)
        block = page_html[start.start():end]
        title = re.search(r">([^<]+)</h2>", block)
        heat = re.search(r">\s*(\d+(?:\.\d+)?\s*(?:万|亿)?)\s*热度\s*<", block)
        stats = re.search(r'aria-label="作品互动数据"[^>]*>(.*?)</ul>', block, re.S)
        if title is None or heat is None or stats is None:
            raise RankError("Cấu trúc bảng xếp hạng Hongguo đã thay đổi; chưa lưu số liệu.")
        entry = {"series_id": start.group(1), "title": _text(title.group(1)),
                 "content_type": content_type, "position": first_position + index,
                 "heat": parse_count(heat.group(1)), "score": None, "collects": None, "likes": None,
                 "is_new_badge": False, "tags": []}
        for value in (_text(item) for item in re.findall(r"<li[^>]*>(.*?)</li>", stats.group(1), re.S)):
            if value == "新剧":
                entry["is_new_badge"] = True
            elif value.startswith("评分"):
                try:
                    entry["score"] = float(value[2:])
                except ValueError as exc:
                    raise RankError(f"Điểm bảng xếp hạng không hợp lệ: {value!r}") from exc
            elif value.endswith("收藏"):
                entry["collects"] = parse_count(value[:-2])
            elif value.endswith("点赞"):
                entry["likes"] = parse_count(value[:-2])
        tags = re.search(r"</ul>\s*<p[^>]*>(.*?)</p>", block, re.S)
        if tags:
            entry["tags"] = [tag for tag in (_text(span) for span in re.findall(r"<span[^>]*>(.*?)</span>", tags.group(1), re.S))
                             if tag and len(tag) <= 20 and not tag.isdigit()]  # 203/205 are format ids
        if not entry["title"]:
            raise RankError("Bảng xếp hạng có phim thiếu tên; chưa lưu số liệu.")
        entry["cover_url"] = covers.get(entry["title"], "")
        entry["url"] = f"https://hongguoduanju.com/detail?series_id={entry['series_id']}"
        items.append(entry)
    pages = [int(value) for value in re.findall(r'href="/rank/' + RANK_PATHS[content_type] + r'\?page=(\d+)"', page_html)]
    return {"items": items, "updated_text": _updated_text(page_html), "last_page": max(pages, default=1)}


def _fetch(url: str) -> str | None:
    """Return page HTML, or None when the source says the page does not exist."""
    request = Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) VideoProjectManager/1.0",
        "Accept": "text/html,application/xhtml+xml",
    })
    last_error: Exception | None = None
    for attempt in range(2):
        try:
            with urlopen(request, timeout=20) as response:
                if response.status != 200 or not response.url.startswith("https://hongguoduanju.com/rank/"):
                    raise RankError("Hongguo không trả về trang bảng xếp hạng.")
                body = response.read(MAX_RANK_BYTES + 1)
                if len(body) > MAX_RANK_BYTES:
                    raise RankError("Trang bảng xếp hạng lớn bất thường.")
                return body.decode("utf-8")
        except HTTPError as exc:
            if exc.code == 404:
                return None
            last_error = exc
        except (URLError, TimeoutError, OSError, UnicodeDecodeError) as exc:
            last_error = exc
        if attempt == 0:
            time.sleep(0.5)
    raise RankError(f"Không tải được bảng xếp hạng Hongguo: {last_error}") from last_error


def series_created_at(series_id: str) -> datetime | None:
    """Creation time embedded in the high bits of a Hongguo series ID.

    A title is never visible on the source before its ID was created, so this
    bounds which catalogue titles can still be new without a detail lookup.
    """
    try:
        seconds = int(series_id) >> 32
    except ValueError:
        return None
    if not 1_420_070_400 <= seconds <= time.time() + 7 * 86400:  # 2015 .. one week ahead
        return None
    return datetime.fromtimestamp(seconds, timezone.utc)


def _optional_count(value: object, label: str) -> int | None:
    if value in (None, ""):
        return None
    if isinstance(value, bool) or not str(value).isdigit():
        raise RankError(f"{label} trên trang chi tiết Hongguo không hợp lệ: {value!r}")
    return int(value)


def parse_rating(value: object) -> float | None:
    """Accept a Hongguo 0–10 rating supplied as a number or decimal text."""
    original = value
    if value is None or value == "":
        return None
    if isinstance(value, str):
        value = value.strip()
        if len(value) > 32 or re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value) is None:
            raise RankError(f"Điểm Hongguo không hợp lệ: {original!r}")
        value = float(value)
    if type(value) not in (int, float) or not 0 <= value <= 10 or not math.isfinite(value):
        raise RankError(f"Điểm Hongguo không hợp lệ: {original!r}")
    return float(value)


def parse_detail_stats(page_html: str, expected_id: str) -> dict:
    """Read the first-visible time and public interaction numbers of one title."""
    marker = re.search(r"\b_ROUTER_DATA\s*=\s*", page_html)
    if marker is None:
        raise RankError("Trang chi tiết Hongguo thiếu dữ liệu.")
    try:
        root, _ = json.JSONDecoder().raw_decode(page_html[marker.end():].lstrip())
        page = root["loaderData"]["detail_page"]
        detail = page["seriesDetail"]
        social = page.get("seriesSocialInfo") or {}
    except (ValueError, TypeError, KeyError) as exc:
        raise RankError("Cấu trúc trang chi tiết Hongguo đã thay đổi.") from exc
    if not isinstance(detail, dict) or not isinstance(social, dict):
        raise RankError("Cấu trúc trang chi tiết Hongguo đã thay đổi.")
    if str(detail.get("series_id", expected_id)) != expected_id:
        raise RankError("Hongguo trả về chi tiết của một mã phim khác.")
    visible = _optional_count(detail.get("first_visible_time"), "Ngày lên nguồn")
    if visible is not None and not 946_684_800 <= visible <= time.time() + 7 * 86400:
        raise RankError("Ngày lên nguồn trên Hongguo vượt phạm vi hợp lý.")
    hot = social.get("hot_score_data") or {}
    rating = parse_rating(social.get("rating"))
    return {
        "series_id": expected_id,
        "source_visible_at": (datetime.fromtimestamp(visible, timezone.utc).isoformat(timespec="seconds")
                              if visible else None),
        "heat": _optional_count(hot.get("score") if isinstance(hot, dict) else None, "Độ hot"),
        "likes": _optional_count(social.get("series_like_count"), "Lượt thích"),
        "collects": _optional_count(social.get("series_favorite_count"), "Lượt lưu"),
        "score": float(rating) if rating else None,
        "rating_count": _optional_count(social.get("rating_count"), "Số người chấm"),
    }


def parse_listing_page(page_html: str, content_type: str) -> dict:
    """Titles, page count and genre sub-lists of one public category listing."""
    marker = re.search(r"\b_ROUTER_DATA\s*=\s*", page_html)
    if marker is None:
        raise RankError("Trang danh mục Hongguo thiếu dữ liệu.")
    try:
        root, _ = json.JSONDecoder().raw_decode(page_html[marker.end():].lstrip())
        data = root["loaderData"]["category_$"]
        raw_items = data["recommendList"]
        total_pages = int(data["pagination"]["totalPages"])
        route = data["categoryRoute"]["contentType"]
        selectors = data.get("selectorList") or []
    except (ValueError, TypeError, KeyError) as exc:
        raise RankError("Cấu trúc danh mục Hongguo đã thay đổi.") from exc
    if route != content_type or not isinstance(raw_items, list):
        raise RankError("Hongguo trả về sai danh mục yêu cầu.")
    items = []
    for raw in raw_items:
        series_id, title, tags = raw.get("series_id"), raw.get("series_name"), raw.get("tags")
        if not (isinstance(series_id, str) and re.fullmatch(r"\d{1,32}", series_id) and isinstance(title, str)
                and title.strip() and isinstance(tags, list) and all(isinstance(tag, str) for tag in tags)):
            raise RankError("Danh mục Hongguo có phim thiếu mã, tên hoặc thể loại.")
        cover = raw.get("series_cover") if isinstance(raw.get("series_cover"), str) else ""
        episodes = raw.get("episode_cnt")
        items.append({"series_id": series_id, "title": _text(title), "tags": tags, "content_type": content_type,
                      "cover_url": cover if cover.startswith("https://") else "",
                      "episode_count": episodes if isinstance(episodes, int) and not isinstance(episodes, bool) else None})
    genres = [item["selector_item_id"] for row in selectors if isinstance(row, dict)
              for item in row.get("items") or [] if isinstance(item, dict)
              and re.fullmatch(r"[a-z][a-z-]{0,40}", str(item.get("selector_item_id", "")))]
    return {"items": items, "total_pages": min(max(total_pages, 1), MAX_LISTING_PAGES), "genres": genres}


def _fetch_listing(url: str) -> str:
    request = Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) VideoProjectManager/1.0",
        "Accept": "text/html,application/xhtml+xml",
    })
    last_error: Exception | None = None
    for attempt in range(2):
        try:
            with urlopen(request, timeout=20) as response:
                if response.status != 200 or not response.url.startswith("https://hongguoduanju.com/category/"):
                    raise RankError("Hongguo không trả về trang danh mục.")
                body = response.read(MAX_RANK_BYTES + 1)
                if len(body) > MAX_RANK_BYTES:
                    raise RankError("Trang danh mục lớn bất thường.")
                return body.decode("utf-8")
        except (URLError, TimeoutError, OSError, UnicodeDecodeError) as exc:
            last_error = exc
        if attempt == 0:
            time.sleep(0.5)
    raise RankError(f"Không tải được danh mục Hongguo: {last_error}") from last_error


def discover_recent(content_type: str, since: float, fetch=_fetch_listing, workers: int = 6) -> dict:
    """Recent titles from the whole category and each genre sub-list.

    The source lists are not ordered by date and cap at 800 titles each, so a
    title missing from the main list often appears in one of its genre lists.
    Only titles whose ID was created at or after ``since`` are kept.
    """
    from concurrent.futures import ThreadPoolExecutor
    base = f"https://hongguoduanju.com/category/{content_type}"
    first = parse_listing_page(fetch(base), content_type)
    lists = [base] + [f"{base}/{genre}" for genre in dict.fromkeys(first["genres"])]
    found: dict[str, dict] = {}
    failed = 0

    def read(url: str) -> list[dict]:
        return parse_listing_page(fetch(url), content_type)["items"]

    def keep(items: list[dict]) -> None:
        for item in items:
            created = series_created_at(item["series_id"])
            if created is not None and created.timestamp() >= since:
                found.setdefault(item["series_id"], item)
    keep(first["items"])
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="hongguo-list") as pool:
        firsts = {url: pool.submit(lambda u: parse_listing_page(fetch(u), content_type), url) for url in lists[1:]}
        pages = [f"{base}?page={number}" for number in range(2, first["total_pages"] + 1)]
        for url, future in firsts.items():
            try:
                parsed = future.result()
            except Exception:
                failed += 1
                continue
            keep(parsed["items"])
            pages += [f"{url}?page={number}" for number in range(2, parsed["total_pages"] + 1)]
        for future in [pool.submit(read, url) for url in pages]:
            try:
                keep(future.result())
            except Exception:
                failed += 1
    return {"items": list(found.values()), "lists": len(lists), "failed_pages": failed}


def fetch_detail_stats(series_id: str) -> dict:
    if not re.fullmatch(r"\d{1,32}", series_id):
        raise RankError("Mã phim không hợp lệ.")
    request = Request(DETAIL_URL.format(series_id=series_id), headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) VideoProjectManager/1.0",
        "Accept": "text/html,application/xhtml+xml",
    })
    last_error: Exception | None = None
    for attempt in range(2):
        try:
            with urlopen(request, timeout=15) as response:
                if response.status != 200 or not response.url.startswith("https://hongguoduanju.com/detail?"):
                    raise RankError("Hongguo không trả về trang chi tiết phim yêu cầu.")
                body = response.read(MAX_RANK_BYTES + 1)
                if len(body) > MAX_RANK_BYTES:
                    raise RankError("Trang chi tiết phim lớn bất thường.")
                return parse_detail_stats(body.decode("utf-8"), series_id)
        except (URLError, TimeoutError, OSError, UnicodeDecodeError) as exc:
            last_error = exc
        if attempt == 0:
            time.sleep(0.5)
    raise RankError(f"Không đọc được chi tiết phim {series_id}: {last_error}") from last_error


def parse_player_size(page_html: str) -> tuple[int, int]:
    """Width and height of the first public episode on a player page."""
    marker = re.search(r"\b_ROUTER_DATA\s*=\s*", page_html)
    if marker is None:
        raise RankError("Trang phát Hongguo thiếu dữ liệu.")
    try:
        root, _ = json.JSONDecoder().raw_decode(page_html[marker.end():].lstrip())
        seo = root["loaderData"]["player_(series_id)/page"]["publicVideoSeo"]
        width, height = seo["width"], seo["height"]
    except (ValueError, TypeError, KeyError) as exc:
        raise RankError("Trang phát Hongguo không có kích thước video.") from exc
    if not all(isinstance(value, int) and not isinstance(value, bool) and 0 < value <= 10_000 for value in (width, height)):
        raise RankError("Kích thước video trên Hongguo không hợp lệ.")
    return width, height


def fetch_player_size(series_id: str) -> tuple[int, int]:
    if not re.fullmatch(r"\d{1,32}", series_id):
        raise RankError("Mã phim không hợp lệ.")
    url = PLAYER_URL.format(series_id=series_id)
    request = Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) VideoProjectManager/1.0",
        "Accept": "text/html,application/xhtml+xml",
    })
    last_error: Exception | None = None
    for attempt in range(2):
        try:
            with urlopen(request, timeout=15) as response:
                if response.status != 200 or not response.url.startswith(url):
                    raise RankError("Hongguo không trả về trang phát phim yêu cầu.")
                body = response.read(MAX_RANK_BYTES + 1)
                if len(body) > MAX_RANK_BYTES:
                    raise RankError("Trang phát phim lớn bất thường.")
                return parse_player_size(body.decode("utf-8"))
        except (URLError, TimeoutError, OSError, UnicodeDecodeError) as exc:
            last_error = exc
        if attempt == 0:
            time.sleep(0.5)
    raise RankError(f"Không đọc được trang phát phim {series_id}: {last_error}") from last_error


def fetch_ranking(content_type: str, fetch=_fetch) -> dict:
    """Read every page of one ranking; any failed page fails the whole list."""
    base = RANK_URL.format(path=RANK_PATHS[content_type])
    items, seen, updated_text, last_page = [], set(), "", 1
    page = 1
    while page <= min(last_page, MAX_RANK_PAGES):
        url = base if page == 1 else f"{base}?page={page}"
        page_html = fetch(url)
        if page_html is None:
            if page == 1:
                raise RankError("Hongguo không còn trang bảng xếp hạng này.")
            break
        try:
            parsed = parse_rank_page(page_html, content_type, first_position=len(items) + 1)
        except RankError:
            # The source occasionally serves a partially rendered page once.
            page_html = fetch(url)
            if page_html is None:
                raise
            parsed = parse_rank_page(page_html, content_type, first_position=len(items) + 1)
        if not parsed["items"]:
            if page == 1:
                raise RankError("Bảng xếp hạng Hongguo không có phim; có thể cấu trúc trang đã thay đổi.")
            break
        updated_text = updated_text or parsed["updated_text"]
        last_page = max(last_page, parsed["last_page"])
        for item in parsed["items"]:
            if item["series_id"] in seen:
                continue
            seen.add(item["series_id"])
            items.append({**item, "position": len(items) + 1})
        page += 1
    return {"content_type": content_type, "items": items, "updated_text": updated_text}
