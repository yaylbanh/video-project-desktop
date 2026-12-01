"""Independent name search through Hongguo's normal mobile search endpoint.

Uses the reviewed local runtime and an anonymous device. It neither talks to
HG's paid search bridge nor reads account cookies. Optional source dates may
be filled from the local catalogue after the independent search completes.
"""
from __future__ import annotations

import json
import math
from contextlib import closing
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import time
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, build_opener

from hongguo_download_source import ID_PATTERN, PlaybackClient, SourceError, _HongguoRedirect
from hongguo_daily import _release_time
from hongguo_watch import parse_title

_COVER_HOSTS = ("byteimg.com", "fqnovelpic.com", "fqnovelstatic.com", "douyinpic.com", "bytecdn.cn")
SEARCH_DATE_CACHE = "search-release-dates.sqlite3"
_MAX_DETAIL_BYTES = 4 * 1024 * 1024


class SearchError(SourceError):
    pass


def _release_detail_url(url: str, series_id: str) -> bool:
    try:
        parsed = urlsplit(url)
        return (parsed.scheme == "https" and parsed.hostname == "hongguoduanju.com"
                and parsed.port in (None, 443) and parsed.username is None and parsed.password is None
                and parsed.path.rstrip("/") == "/detail"
                and parse_qs(parsed.query).get("series_id") == [series_id])
    except (ValueError, TypeError):
        return False


class _SearchReleaseRedirect(_HongguoRedirect):
    max_redirections = 2
    max_repeats = 1

    def __init__(self, series_id, deadline):
        self.series_id, self.deadline = series_id, deadline

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0 or not _release_detail_url(newurl, self.series_id):
            raise SourceError("Trang ngày lên phim chuyển tới địa chỉ không phù hợp.")
        req.timeout = min(8, remaining)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch_search_release_date(series_id: str) -> str | None:
    """One optional source lookup for a missing date, with no retry or guesses.

    Intended for background workers after search results are displayed. Only
    the exact seriesDetail identity's first_visible_time is usable. Missing or
    unavailable metadata stays unknown; caller can abandon late results.
    """
    if not isinstance(series_id, str) or not ID_PATTERN.fullmatch(series_id):
        return None
    deadline = time.monotonic() + 8
    request = Request("https://hongguoduanju.com/detail?series_id=" + series_id,
                      headers={"User-Agent": "Mozilla/5.0", "Accept": "text/html"})
    try:
        with build_opener(_SearchReleaseRedirect(series_id, deadline)).open(request, timeout=8) as response:
            if getattr(response, "status", None) != 200 or not _release_detail_url(response.geturl(), series_id):
                return None
            body = bytearray()
            reader = getattr(response, "read1", response.read)
            while time.monotonic() < deadline:
                chunk = reader(min(65536, _MAX_DETAIL_BYTES + 1 - len(body)))
                if not chunk:
                    break
                body.extend(chunk)
                if len(body) > _MAX_DETAIL_BYTES:
                    return None
            if time.monotonic() >= deadline:
                return None
        text = body.decode("utf-8")
        marker = re.search(r"\b_ROUTER_DATA\s*=\s*", text)
        if marker is None:
            return None
        root, _ = json.JSONDecoder().raw_decode(text[marker.end():].lstrip())
        detail = root["loaderData"]["detail_page"]["seriesDetail"]
        if not isinstance(detail, dict) or detail.get("series_id") != series_id:
            return None
        return _release_time({"first_visible_time": detail.get("first_visible_time")})
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError, SourceError):
        return None


def cache_search_release_dates(data_dir: Path | str, dates: dict) -> int:
    """Best-effort positive-only cache; independent per-SID SQLite upserts.

    Concurrent search workers never perform a shared read/modify/write JSON
    merge, and this helper does not construct or migrate the daily catalogue.
    """
    if not isinstance(dates, dict) or len(dates) > 400:
        return 0
    values = []
    for sid, value in dates.items():
        if isinstance(sid, str) and ID_PATTERN.fullmatch(sid):
            stamp = _release_time({"visible_at": value})
            if stamp is not None:
                values.append((sid, stamp))
    if not values:
        return 0
    try:
        directory = Path(data_dir).expanduser().resolve()
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / SEARCH_DATE_CACHE
        if path.is_symlink() or path.is_junction():
            return 0
        with closing(sqlite3.connect(path, timeout=2)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS release_dates(series_id TEXT PRIMARY KEY,source_visible_at TEXT NOT NULL)")
            db.executemany("INSERT INTO release_dates VALUES(?,?) ON CONFLICT(series_id) DO UPDATE SET "
                           "source_visible_at=excluded.source_visible_at", values)
        return len(values)
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return 0


_SEARCH_JS = r"""
'use strict';
const fs = require('node:fs');
const w = require('./worker.cjs');
const app = w.loadModule('./app-source');
const device = w.loadModule('./playback-device');
const control = new AbortController();
const timer = setTimeout(() => control.abort(Object.assign(new Error('Timeout'), {name:'TimeoutError'})), 30000);
function collect(tab) {
  const rows = [];
  let visited = 0;
  function walk(node, depth = 0) {
    if (++visited > 3000 || depth > 8 || !node || rows.length >= 200) return;
    if (Array.isArray(node)) { for (const item of node) walk(item, depth + 1); return; }
    if (typeof node !== 'object') return;
    const labels = (node.cell_long_press_action?.new_long_press_action_card_playlet || [])
      .map(item => item?.selection_text).filter(item => typeof item === 'string');
    const videos = Array.isArray(node.video_data) ? node.video_data : [];
    for (const video of videos) {
      if (!video || typeof video !== 'object') continue;
      const detail = video.video_detail || {};
      const sameSeries = typeof detail.series_id_str === 'string' &&
        (video.series_id == null || video.series_id === detail.series_id_str);
      rows.push({series_id: video.series_id, series_id_str: detail.series_id_str,
        title: sameSeries && typeof detail.series_title === 'string' && detail.series_title.trim()
          ? detail.series_title : video.title,
        episode_count: video.episode_cnt ?? detail.episode_cnt,
        vertical: video.vertical, labels, cover_url: video.cover || detail.series_cover || '',
        // The detail object identifies the series; episode publish/create
        // timestamps are deliberately not used as the series' source date.
        first_visible_time: sameSeries ? detail.first_visible_time ?? null : null,
        // Only an explicitly series-level total with seconds in its name.
        total_duration_seconds: detail.total_duration_seconds ?? video.total_duration_seconds ?? null});
    }
    if (Array.isArray(node.cell_data)) walk(node.cell_data, depth + 1);
    if (Array.isArray(node.data)) walk(node.data, depth + 1);
    if (typeof node.lynx_data === 'string' && node.lynx_data.length <= 1024 * 1024) {
      try { walk(JSON.parse(app.preserveLargeJsonIntegers(node.lynx_data,
        ['series_id','book_id','vid','search_result_id'])), depth + 1); } catch (_) {}
    }
  }
  walk(tab.data);
  return rows;
}
(async () => {
  const input = fs.readFileSync(0, 'utf8');
  if (Buffer.byteLength(input) > 4096) throw new Error('INVALID_REQUEST');
  const {query} = JSON.parse(input);
  if (typeof query !== 'string' || !query.trim() || query.length > 80 || /[\x00-\x1f\x7f]/.test(query)) throw new Error('INVALID_REQUEST');
  const identity = await device.getPlaybackDevice(app.requestJson);
  const deadline = Date.now() + 22000;
  const candidates = [];
  let cursor;
  for (let page = 1; page <= 2; page++) {
    const signed = app.signedSearchRequest({keyword:query, page, cursor, identity});
    const payload = await app.requestJson(signed.url, {headers:signed.headers,
      preserveLargeIntegerFields:['series_id','book_id','vid','search_result_id']}, deadline, control.signal);
    if (Number(payload.code ?? payload.Code ?? 0) !== 0) throw Object.assign(new Error('Search rejected'), {code:'BUSINESS_REJECTED'});
    const tab = Array.isArray(payload.search_tabs) ? payload.search_tabs.find(item => item.tab_type === 11) : null;
    if (!tab || !Array.isArray(tab.data)) throw Object.assign(new Error('Missing search results'), {code:'INVALID_RESPONSE'});
    candidates.push(...collect(tab));
    if (!tab.has_more || candidates.length >= 80 || page === 2) break;
    if (!Number.isSafeInteger(tab.next_offset) || tab.next_offset < 0 ||
        typeof tab.search_id !== 'string' || typeof tab.passback !== 'string') break;
    cursor = {search_id:tab.search_id,passback:tab.passback,next_offset:tab.next_offset};
  }
  process.stdout.write(JSON.stringify({ok:true,candidates}) + '\n');
})().catch(error => {
  process.stdout.write(JSON.stringify({ok:false,error:w.safeError(error)}) + '\n');
}).finally(() => clearTimeout(timer));
"""


def _query(value: str) -> str:
    if (not isinstance(value, str) or not value.strip() or len(value.strip()) > 80
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise SearchError("Nhập tên phim từ 1 đến 80 ký tự; có thể dán tên tiếng Trung trong app.")
    return value.strip()


def _cover_url(value) -> str:
    """Validate cover origins and use the CDN's readable rendition for HEIC.

    The mobile source serves novel-pic HEIC covers which Pillow cannot decode.
    This is the same asset-preserving JPEG mapping already used by catalogue
    discovery; signed query/fragment data is not sent to the alternate host.
    """
    if (not isinstance(value, str) or len(value) > 8192
            or any(ord(char) < 32 or ord(char) == 127 for char in value)
            or "\\" in value):
        return ""
    value = value.strip()
    try:
        parsed = urlsplit(value)
        host = parsed.hostname or ""
        if (parsed.scheme != "https" or parsed.username is not None or parsed.password is not None
                or parsed.port not in (None, 443)
                or not any(host == allowed or host.endswith("." + allowed) for allowed in _COVER_HOSTS)):
            return ""
    except ValueError:
        return ""
    if (parsed.path.lower().endswith(".heic") and parsed.path.startswith("/novel-pic/")
            and "~" in parsed.path
            and any(host == allowed or host.endswith("." + allowed)
                    for allowed in ("fqnovelpic.com", "byteimg.com"))):
        asset = parsed.path.split("~", 1)[0]
        if asset != "/novel-pic/" and not any(part in (".", "..") for part in asset.split("/")):
            return "https://p3-novel.byteimg.com" + asset + "~tplv-shrink:640:0.image"
    return value


def parse_candidates(payload: dict) -> list[dict]:
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        error = payload.get("error", {}) if isinstance(payload, dict) else {}
        code = error.get("code") if isinstance(error, dict) else None
        if code == "DEVICE_REGISTRATION_FAILED":
            raise SearchError("Nguồn Hongguo chưa sẵn sàng cho tìm kiếm. Kiểm tra mạng và thử lại sau một lúc.")
        if code in {"ETIMEDOUT", "ERR_CANCELED"}:
            raise SearchError("Tìm kiếm Hongguo quá thời gian chờ. Thử lại hoặc nhập tên ngắn hơn.")
        raise SearchError("Nguồn app Hongguo chưa trả kết quả tìm kiếm hợp lệ. Thử lại sau một lúc.")
    rows = payload.get("candidates")
    if not isinstance(rows, list) or len(rows) > 400:
        raise SearchError("Định dạng kết quả tìm kiếm Hongguo đã thay đổi; chưa thể đọc tên phim.")
    result, seen = [], set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        direct, detailed = row.get("series_id"), row.get("series_id_str")
        values = [value for value in (direct, detailed) if isinstance(value, str) and ID_PATTERN.fullmatch(value)]
        if not values or len(set(values)) != 1:
            continue
        series_id = values[0]
        title, count = row.get("title"), row.get("episode_count")
        if (series_id in seen or not isinstance(title, str) or not title.strip() or len(title) > 1000
                or not isinstance(count, int) or isinstance(count, bool) or not 1 <= count <= 10000):
            continue
        labels = row.get("labels") if isinstance(row.get("labels"), list) else []
        kind = next((kind for label, kind in [("AI剧", "ai-drama"), ("真人剧", "real-drama"), ("漫剧", "comic-drama")]
                     if label in labels), "")
        vertical = row.get("vertical")
        total_duration = row.get("total_duration_seconds")
        if (not isinstance(total_duration, (int, float)) or isinstance(total_duration, bool)
                or not math.isfinite(total_duration) or not 0 < total_duration <= 365 * 86400):
            total_duration = None
        seen.add(series_id)
        result.append({"series_id": series_id, "title": title.strip(), "episode_count": count,
                       "content_type": kind, "orientation": "vertical" if vertical is True else "horizontal" if vertical is False else "unknown",
                       "cover_url": _cover_url(row.get("cover_url")),
                       # Generic duration/video_duration describes one video;
                       # only the explicit series-total seconds field is usable.
                       "total_duration_seconds": total_duration,
                       "source_visible_at": _release_time({"first_visible_time": row.get("first_visible_time")}),
                       "url": f"https://hongguoduanju.com/detail?series_id={series_id}",
                       "discovery_source": "official-app-name-search"})
    return result


def enrich_search_seasons(rows: list[dict], query: str, data_dir: Path | str) -> list[dict]:
    """Restore explicit seasons by exact ID and include cached exact-family parts.

    The mobile search sometimes drops season suffixes and entire older seasons.
    Only a full family-name match can add catalogue entries; abbreviated queries
    keep the source's results. This bounded read never creates/migrates a store or
    starts downloads. Live counts and identities remain authoritative.
    """
    result = [dict(row) for row in rows]
    wanted = {row.get("series_id") for row in result
              if isinstance(row.get("series_id"), str) and ID_PATTERN.fullmatch(row["series_id"])}
    if len(wanted) > 400:
        return result
    requested = parse_title(query) if isinstance(query, str) and len(query) <= 80 else {}
    family = requested.get("base_title", "")
    if len(family) < 4:
        family = ""
    if not wanted and not family:
        return result

    def title_family(title):
        return parse_title(title)["base_title"] if isinstance(title, str) and len(title) <= 1000 else ""

    try:
        path = (Path(data_dir) / "daily.sqlite3").resolve()
        if not path.is_file():
            return result
        deadline = time.monotonic() + 1.0
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=.15)) as db:
            db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 100)
            db.create_function("search_title_family", 1, title_family)
            placeholders = ",".join("?" for _ in wanted) or "NULL"
            cached = db.execute(
                "SELECT series_id,title,episode_count,content_type,cover_url,visible_at FROM series "
                f"WHERE series_id IN ({placeholders}) OR (?<>'' AND search_title_family(title)=?) LIMIT 400",
                (*sorted(wanted), family, family)).fetchall()
    except (sqlite3.Error, OSError, ValueError, TypeError):
        return result

    by_id = {sid: title for sid, title, *_ in cached
             if isinstance(title, str) and title.strip() and len(title) <= 1000}
    for row in result:
        title = by_id.get(row.get("series_id"))
        if title and isinstance(row.get("title"), str):
            live, known = parse_title(row["title"]), parse_title(title)
            if live["season"] is None and known["season"] is not None and live["base_title"] == known["base_title"]:
                row["title"] = title.strip()

    extra = []
    for sid, title, count, kind, cover, visible in cached:
        if (sid in wanted or not isinstance(sid, str) or not ID_PATTERN.fullmatch(sid)
                or not isinstance(title, str) or not title.strip() or len(title) > 1000
                or not isinstance(count, int) or isinstance(count, bool) or not 1 <= count <= 10000):
            continue
        parsed = parse_title(title)
        if (not family or parsed["base_title"] != family or parsed["season"] is None
                or requested.get("season") is not None and parsed["season"] != requested["season"]):
            continue
        extra.append({"series_id": sid, "title": title.strip(), "episode_count": count,
                      "content_type": kind, "orientation": "unknown", "cover_url": _cover_url(cover),
                      "total_duration_seconds": None, "source_visible_at": _release_time({"visible_at": visible}),
                      "url": f"https://hongguoduanju.com/detail?series_id={sid}",
                      "discovery_source": "local-catalogue-season"})
    if not family:
        return result
    related = [row for row in result if title_family(row.get("title")) == family]
    first = next((i for i, row in enumerate(result) if title_family(row.get("title")) == family), 0)
    others = [row for row in result if title_family(row.get("title")) != family]
    parts = sorted(related + extra, key=lambda row: (parse_title(row["title"])["season"] or 0, row["series_id"]))
    return others[:first] + parts + others[first:]


def enrich_search_release_dates(rows: list[dict], data_dir: Path | str) -> list[dict]:
    """Copy search rows, filling only missing source dates from exact-ID cache.

    This optional read never constructs DailyStore, creates a database or does
    network requests. Dates are first-visible/first-online source metadata,
    not the scan time, the title's encoded ID age, or a global release claim.
    At most 400 IDs and a bounded verified-date metadata object are inspected.
    """
    result = [dict(row) for row in rows]
    wanted = set()
    for row in result:
        row["source_visible_at"] = _release_time({"visible_at": row.get("source_visible_at")})
        sid = row.get("series_id")
        if (row["source_visible_at"] is None and isinstance(sid, str)
                and ID_PATTERN.fullmatch(sid) and len(wanted) < 400):
            wanted.add(sid)
    if not wanted:
        return result
    cached = {}
    try:
        path = (Path(data_dir) / "daily.sqlite3").resolve()
        if not path.is_file():
            raise FileNotFoundError()
        deadline = time.monotonic() + 1.0
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.15)) as db:
            db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
            placeholders = ",".join("?" for _ in wanted)
            try:
                values = db.execute(
                    f"SELECT series_id,visible_at FROM series WHERE series_id IN ({placeholders}) LIMIT 400",
                    tuple(sorted(wanted))).fetchall()
                for sid, value in values:
                    date = _release_time({"visible_at": value})
                    if sid in wanted and date is not None:
                        cached[sid] = date
            except sqlite3.Error:
                pass
            # Discovery caches confirmed dates even when a title is outside
            # today's filtered list. Series rows win, matching DailyStore.
            if wanted - cached.keys() and time.monotonic() < deadline:
                try:
                    value = db.execute("SELECT value FROM meta WHERE key=? AND length(value)<=? LIMIT 1",
                                       ("app_premiere_dates", 2 * 1024 * 1024)).fetchone()
                    dates = json.loads(value[0]) if value else None
                    if isinstance(dates, dict) and len(dates) <= 25000:
                        for sid in wanted - cached.keys():
                            date = _release_time({"visible_at": dates.get(sid)})
                            if date is not None:
                                cached[sid] = date
                except (sqlite3.Error, ValueError, TypeError, RecursionError):
                    pass
    except (sqlite3.Error, OSError, ValueError, TypeError):
        pass
    missing = wanted - cached.keys()
    if missing:
        try:
            path = (Path(data_dir) / SEARCH_DATE_CACHE).resolve()
            if path.is_file():
                deadline = time.monotonic() + .5
                with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=.15)) as db:
                    db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
                    placeholders = ",".join("?" for _ in missing)
                    for sid, value in db.execute(
                            f"SELECT series_id,source_visible_at FROM release_dates WHERE series_id IN ({placeholders}) LIMIT 400",
                            tuple(sorted(missing))):
                        stamp = _release_time({"visible_at": value})
                        if sid in missing and stamp is not None:
                            cached[sid] = stamp
        except (sqlite3.Error, OSError, ValueError, TypeError):
            pass
    for row in result:
        if row["source_visible_at"] is None:
            sid = row.get("series_id")
            row["source_visible_at"] = cached.get(sid) if isinstance(sid, str) else None
    return result


def search_movies(query: str) -> list[dict]:
    """Return distinct ranked films, including a validated cover_url when present."""
    query = _query(query)
    runtime = PlaybackClient.runtime_dir()
    node_path = runtime / "node.exe"
    node = str(node_path) if node_path.is_file() else shutil.which("node")
    if not node or not (runtime / "worker.cjs").is_file():
        raise SearchError("Thiếu bộ tìm kiếm Hongguo. Hãy mở bản chương trình đầy đủ có kèm bộ đọc nguồn app.")
    try:
        completed = subprocess.run([node, "-e", _SEARCH_JS], cwd=runtime,
                                   input=json.dumps({"query": query}, ensure_ascii=False),
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                   text=True, encoding="utf-8", timeout=40,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        raise SearchError("Tìm kiếm Hongguo quá thời gian chờ. Kiểm tra mạng rồi thử lại.") from None
    except OSError:
        raise SearchError("Không khởi động được bộ tìm kiếm Hongguo. Kiểm tra bản chương trình đầy đủ.") from None
    if completed.returncode or len(completed.stdout) > 1024 * 1024:
        raise SearchError("Bộ tìm kiếm Hongguo chưa hoạt động đúng. Thử mở lại chương trình.")
    try:
        payload = json.loads(completed.stdout)
    except (TypeError, ValueError):
        raise SearchError("Không đọc được kết quả tìm kiếm Hongguo. Thử lại sau một lúc.") from None
    return parse_candidates(payload)
