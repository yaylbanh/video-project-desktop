# SPDX-License-Identifier: GPL-3.0-only
"""Bounded, independent Hongguo discovery using the reviewed mobile signer.

Catalogue requests need no HG window, login cookies, or device registration.
Premiere dates and local-title updates come from ordinary public detail pages;
the catalogue's latest sorting and new badges are never treated as dates.

Request schemas and JPEG compatibility mapping follow jackotom/hongguo-drama
src/native/hongguo-app-catalog.js and hongguo-app-new.js (GPL-3.0-only).
Source: https://github.com/jackotom/hongguo-drama/tree/main/src/native
The bundled runtime retains its upstream LICENSE/NOTICE; this Python adapter
adds bounded discovery, exact premiere enrichment, and local-series updates.
"""
from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from collections import deque
from contextlib import nullcontext
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from itertools import count
import html
import hashlib
import json
import queue
import re
import shutil
import subprocess
import threading
import time
from urllib.parse import urlsplit
from urllib.error import HTTPError
from urllib.request import Request, build_opener

from hongguo_download_search import _cover_url
from hongguo_download_source import ID_PATTERN, PlaybackClient, _HongguoRedirect
from hongguo_rank import RankError, parse_detail_stats, parse_rating
from hongguo_labels import atomic_genres
from hongguo_scan_filters import matches_scan_filters

FEEDS = {"comic-drama": ("comic_series", "comic_series", "Hoạt hình"),
         "ai-drama": ("ai_series", "ai_series", "Phim AI")}
SUPPORTED_RANKS = {
    "comic_series_hot_rank": ("comic_series_rank", "comic_series_hot_rank", "comic-drama", "Hoạt hình · 推荐榜"),
    "comic_series_hot_play": ("comic_series_rank", "comic_series_hot_play", "comic-drama", "Hoạt hình · 热播榜"),
    "comic_series_new_rank": ("comic_series_rank", "comic_series_new_rank", "comic-drama", "Hoạt hình · 新剧榜"),
    "comic_series_hot_search": ("comic_series_rank", "comic_series_hot_search", "comic-drama", "Hoạt hình · 热搜榜"),
    "ai_playlet_hot_sc": ("ai_playlet", "ai_playlet_hot_sc", "ai-drama", "Phim AI · 推荐榜"),
    "ai_playlet_hot_play": ("ai_playlet", "ai_playlet_hot_play", "ai-drama", "Phim AI · 热播榜"),
    "ai_playlet_new_rank": ("ai_playlet", "ai_playlet_new_rank", "ai-drama", "Phim AI · 新剧榜"),
    "ai_playlet_must_watch": ("ai_playlet", "ai_playlet_must_watch", "ai-drama", "Phim AI · 必看榜"),
    "ai_playlet_followed": ("ai_playlet", "ai_playlet_followed", "ai-drama", "Phim AI · 收藏榜"),
    "ai_playlet_hot_search": ("ai_playlet", "ai_playlet_hot_search", "ai-drama", "Phim AI · 热搜榜"),
}
CATALOG_INTERVAL = 1.0
CATALOG_REQUEST_TIMEOUT_MS = 30000
CATALOG_RETRY_DELAYS = (1.0, 3.0)
MAX_RECENT_CATALOG_IDS = 2000
MAX_CATALOG_OFFSET = 2**53-1
DETAIL_INTERVAL = 0.5
MAX_PAGE_BYTES = 4 * 1024 * 1024


class DiscoveryError(RuntimeError):
    def __init__(self, message, *, reason="source-error"):
        super().__init__(message)
        self.reason = reason


class DiscoveryCancelled(DiscoveryError):
    pass


class DiscoveryRateLimited(DiscoveryError):
    pass


class _SharedCancel:
    """Cooperate with user cancellation and a batch-wide provider stop."""
    def __init__(self, user_cancel, provider_stop, work_stop=None):
        self.user_cancel, self.provider_stop = user_cancel, provider_stop
        self.work_stop = work_stop

    def is_set(self):
        return (self.user_cancel.is_set() or self.provider_stop.is_set()
                or (self.work_stop is not None and self.work_stop.is_set()))

    def wait(self, timeout):
        until = time.monotonic()+max(0, timeout)
        while not self.is_set():
            remaining = until-time.monotonic()
            if remaining <= 0:
                return False
            self.provider_stop.wait(min(.05, remaining))
        return True


def _check(cancel, deadline):
    if cancel is not None and cancel.is_set():
        raise DiscoveryCancelled("Đã dừng quét nguồn Hongguo; dữ liệu đã lưu được giữ nguyên.")
    if time.monotonic() >= deadline:
        raise DiscoveryError("Hết thời gian quét; phần chưa đọc được giữ nguyên để lần sau cập nhật.", reason="deadline")


_JS = r"""
'use strict';
const readline = require('node:readline');
const worker = require('./worker.cjs');
const app = worker.loadModule('./app-source');
const config = /*CONFIG*/;
function fail(code) { return Object.assign(new Error(code), {code}); }
function compact(row) {
  if (!row || typeof row !== 'object') return null;
  const result = {};
  for (const key of ['series_id','title','series_title','series_name','cover','episode_cnt','vertical',
    'content_type','video_desc','series_intro','width','height','score','play_cnt','disable_play']) {
    if (typeof row[key] === 'string' || typeof row[key] === 'number' || typeof row[key] === 'boolean') result[key] = row[key];
  }
  result.labels = (Array.isArray(row.sub_title_list) ? row.sub_title_list : []).slice(0,20)
    .map(item => item?.content).filter(item => typeof item === 'string');
  result.badge = typeof row.tag_info?.text === 'string' ? row.tag_info.text : '';
  return result;
}
async function page(input) {
  if (!input || !['feed','rank'].includes(input.kind) || !Number.isSafeInteger(input.page) || input.page < 1 ||
      !Number.isSafeInteger(input.offset) || input.offset < 0 ||
      typeof input.session_id !== 'string' || input.session_id.length > 4096 ||
      !Array.isArray(input.seen) || input.seen.length > 2000 || input.seen.some(x => typeof x !== 'string' || !/^\d{8,24}$/.test(x))) throw fail('INVALID_REQUEST');
  const rank = input.kind === 'rank', spec = (rank ? config.ranks : config.feeds)[input.key];
  if (!spec) throw fail('INVALID_REQUEST');
  const values = rank ? {tab_type:input.page === 1?'26':'18',client_req_type:'2',client_template:'2',
    background_selected_items:'',category_id:'0',limit:'20',cell_sub_id:'0',gender:'2',
    cell_id:'7470092475068071998',selected_items:spec[0],sub_selected_items:spec[1],panel_selected_items:'',
    offset:String(input.offset),session_id:input.session_id,filter_ids:input.seen.join(','),unlimited_selector_change_type:'0'} : {};
  const body = rank ? null : {filter_ids:input.seen.join(','),req_scene:spec[0],offset:input.offset,
    need_selector_panel:input.page === 1,limit:50,select_items:{genre:[spec[1]],sort:['online_time'],
    category_dim_theme:[],category_dim_role:[],category_dim_epoch:[],gender:[],online_time:['days_7'],creation_status:[]},
    session_id:input.session_id,req_type:input.page === 1?'default':'only_content',client_req_type:3};
  const signed = app.signedMetadataRequest(rank ? '/reading/bookapi/bookmall/cell/change/v' : '/reading/distribution/category/landpage/v/', values, body);
  const controller = new AbortController();
  let timedOut = false;
  const timer = setTimeout(()=>{timedOut = true;controller.abort();}, config.request_timeout_ms);
  try {
    const payload = await app.requestJson(signed.url,{method:rank?'GET':'POST',headers:signed.headers,data:signed.body,
      preserveLargeIntegerFields:['series_id','series_id_str','book_id','vid']},Date.now()+config.request_timeout_ms,controller.signal);
    if (!payload || typeof payload !== 'object' || !Object.hasOwn(payload,'code') || Number(payload.code)!==0) throw fail('BUSINESS_REJECTED');
    const data = payload.data;
    if (!data || typeof data !== 'object') throw fail('INVALID_RESPONSE');
    const view = data.cell_view;
    let raw, selected='', subSelected='';
    if (rank) {
      if (!Array.isArray(view?.cell_data)) throw fail('INVALID_RESPONSE');
      const outer = view.cell_selector?.outer_row?.items?.find(x=>x.is_selected === true);
      const child = outer?.sub_cell_selector?.outer_row?.items?.find(x=>x.is_selected === true);
      selected=outer?.selector_item_id || '';subSelected=child?.selector_item_id || '';
      if ((input.page === 1 || selected) && (selected !== spec[0] || subSelected !== spec[1])) throw fail('WRONG_RANK');
      raw=view.cell_data.flatMap(cell=>Array.isArray(cell?.video_data)?cell.video_data:cell?.video_data?[cell.video_data]:[]);
      if (!raw.length && view.cell_data.some(cell=>cell?.ugc_user_data?.length)) throw fail('WRONG_RANK');
    } else {
      if (!Array.isArray(data.video_data)) throw fail('INVALID_RESPONSE');
      raw=data.video_data;
    }
    if (raw.length > 200) throw fail('INVALID_RESPONSE');
    return {ok:true,rows:raw.map(compact).filter(Boolean),more:data.has_more ?? view?.has_more,
      next_offset:data.next_offset ?? view?.next_offset,session_id:data.session_id ?? view?.session_id ?? '',
      selected,sub_selected:subSelected};
  } catch (error) {
    if (timedOut) throw fail('ETIMEDOUT');
    throw error;
  } finally {clearTimeout(timer);}
}
let chain=Promise.resolve();
readline.createInterface({input:process.stdin,crlfDelay:Infinity}).on('line',line=>{
  chain=chain.then(async()=>{
    let result,input;
    try {if(Buffer.byteLength(line)>65536)throw fail('INVALID_REQUEST');input=JSON.parse(line);result=await page(input);}
    catch(error){result={ok:false,error:worker.safeError(error)};}
    result.request_id=input?.request_id;
    process.stdout.write(JSON.stringify(result)+'\n');
  });
});
""".replace("/*CONFIG*/", json.dumps({"feeds": FEEDS, "ranks": SUPPORTED_RANKS,
                                    "request_timeout_ms": CATALOG_REQUEST_TIMEOUT_MS}, ensure_ascii=False))


class _CatalogSession:
    def __init__(self, cancel, deadline):
        self.cancel, self.deadline = cancel, deadline
        self.process = None
        self.responses = queue.Queue()
        self.next_request = 0.0
        self.blocked = ""
        self.counter = 0

    def __enter__(self):
        runtime = PlaybackClient.runtime_dir()
        node = runtime / "node.exe"
        executable = str(node) if node.is_file() else shutil.which("node")
        if not executable or not (runtime / "worker.cjs").is_file():
            raise DiscoveryError("Thiếu bộ đọc nguồn Hongguo; hãy dùng bản app đầy đủ.")
        try:
            self.process = subprocess.Popen([executable, "-e", _JS], cwd=runtime, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError:
            raise DiscoveryError("Không mở được bộ đọc danh mục Hongguo.") from None
        def read():
            try:
                while line := self.process.stdout.readline(2_000_001):
                    if len(line) > 2_000_000:
                        break
                    self.responses.put(line)
            except (OSError, ValueError):
                pass
            finally:
                self.responses.put(None)
        threading.Thread(target=read, daemon=True, name="HongguoCatalogOutput").start()
        return self

    def __exit__(self, *_):
        if self.process is not None:
            if self.process.poll() is None:
                self.process.terminate()
                try:
                    self.process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=2)
            for stream in (self.process.stdin, self.process.stdout):
                try:
                    stream.close()
                except (OSError, ValueError):
                    pass

    def page(self, kind, key, number, offset, session_id, seen):
        _check(self.cancel, self.deadline)
        if self.blocked:
            raise DiscoveryError(self.blocked)
        pause = self.next_request - time.monotonic()
        if pause > 0 and self.cancel.wait(min(pause, max(0, self.deadline-time.monotonic()))):
            raise DiscoveryCancelled("Đã dừng quét nguồn Hongguo.")
        _check(self.cancel, self.deadline)
        self.next_request = time.monotonic() + CATALOG_INTERVAL
        self.counter += 1
        try:
            self.process.stdin.write(json.dumps({"request_id": self.counter, "kind": kind, "key": key, "page": number, "offset": offset,
                "session_id": session_id, "seen": list(seen)[-MAX_RECENT_CATALOG_IDS:]}, ensure_ascii=False) + "\n")
            self.process.stdin.flush()
            until = min(self.deadline, time.monotonic()+CATALOG_REQUEST_TIMEOUT_MS/1000+3)

            def check_response_deadline():
                _check(self.cancel, self.deadline)
                if time.monotonic() >= until:
                    raise DiscoveryError("Quá thời gian chờ bộ đọc danh mục Hongguo; giữ dữ liệu đã có.", reason="timeout")

            while True:
                check_response_deadline()
                try:
                    line = self.responses.get(timeout=min(.1, max(.01, until-time.monotonic())))
                    break
                except queue.Empty:
                    continue
            check_response_deadline()
            if line is None:
                raise ValueError()
            result = json.loads(line)
            if not isinstance(result, dict) or result.get("request_id") != self.counter:
                raise ValueError()
        except (OSError, ValueError):
            raise DiscoveryError("Bộ đọc danh mục Hongguo chưa trả dữ liệu hợp lệ.") from None
        if not isinstance(result, dict) or result.get("ok") is not True:
            error = result.get("error", {}) if isinstance(result, dict) else {}
            code = error.get("code", "") if isinstance(error, dict) else ""
            status = error.get("status") if isinstance(error, dict) else None
            provider_wait = (isinstance(error, dict) and (error.get("retry_after_present") is True
                             or (type(error.get("retry_after")) in (int, float) and error["retry_after"] > 0)))
            safe_code = code if isinstance(code, str) and re.fullmatch(r"[A-Z0-9_]{1,48}", code) else "SOURCE_ERROR"
            message = f"Hongguo chưa trả danh sách hợp lệ ({safe_code}); chưa thay thế danh sách cũ."
            if status in (429, 503) or provider_wait:
                self.blocked = "Nguồn Hongguo yêu cầu chờ; dừng lượt quét này và giữ dữ liệu cũ."
                raise DiscoveryRateLimited(self.blocked)
            if safe_code in ("ETIMEDOUT", "ECONNABORTED"):
                raise DiscoveryError("Nguồn danh mục Hongguo phản hồi quá chậm; giữ dữ liệu đã có.", reason="timeout")
            if safe_code == "EMPTY_RESPONSE":
                raise DiscoveryError(message, reason="empty-response")
            if safe_code == "ERR_NETWORK" or status in (500, 502, 504):
                raise DiscoveryError(message, reason="network")
            raise DiscoveryError(message)
        return result


def _text(value, limit=1000):
    if not isinstance(value, str) or len(value) > limit:
        return ""
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", html.unescape(re.sub(r"<[^>]*>", "", value))).strip()


def _integer(value, maximum=10**15):
    if isinstance(value, str) and re.fullmatch(r"\d{1,16}", value):
        value = int(value)
    return value if type(value) is int and 0 <= value <= maximum else None


def _cover(value):
    value = _cover_url(value)
    if value:
        parsed = urlsplit(value)
        if (parsed.path.lower().endswith(".heic") and parsed.path.startswith("/novel-pic/")
                and "~" in parsed.path and any((parsed.hostname or "").endswith("."+h) or parsed.hostname==h
                                               for h in ("fqnovelpic.com", "byteimg.com"))):
            return "https://p3-novel.byteimg.com" + parsed.path.split("~", 1)[0] + "~tplv-shrink:640:0.image"
    return value


def normalise(row, content_type):
    if not isinstance(row, dict) or content_type not in FEEDS:
        return None
    sid = row.get("series_id")
    title = _text(row.get("title") or row.get("series_title") or row.get("series_name"))
    if not isinstance(sid, str) or not ID_PATTERN.fullmatch(sid) or not title or row.get("content_type") not in (1004, "1004"):
        return None
    if row.get("vertical") is True:
        return {"series_id": sid, "title": title, "portrait": True, "source": "official-app"}
    # Orientation is explicit source metadata, never inferred from poster shape.
    horizontal = row.get("vertical") is False
    labels = row.get("labels") if isinstance(row.get("labels"), list) else []
    tags = [_text(label, 200) for label in labels if isinstance(label, str)]
    tags = list(dict.fromkeys(t for t in tags if t and not re.fullmatch(r"[\d.]+[万亿]?", t)
                             and t not in ("新剧", "今日上新")))[:10]
    try:
        score = parse_rating(row.get("score"))
    except RankError:
        score = None
    return {"series_id": sid, "title": title, "portrait": False, "content_type": content_type,
            "type_sure": True, "visible_at": None, "width": 16 if horizontal else None,
            "height": 9 if horizontal else None, "orientation": "horizontal" if horizontal else "unknown",
            "episode_count": _integer(row.get("episode_cnt"), 10000), "tags": tags,
            "intro": _text(row.get("video_desc") or row.get("series_intro"), 50000),
            "cover_url": _cover(row.get("cover")), "score": score, "collects": None,
            "plays": _integer(row.get("play_cnt")), "badge": _text(row.get("badge"), 200), "source": "official-app"}


def _read_list(session, kind, key, max_pages, progress, keep, cancel, deadline, page_counter=None,
               *, item_limit=None, page_done=None):
    content_type = key if kind == "feed" else SUPPORTED_RANKS[key][2]
    label = FEEDS[key][2] if kind == "feed" else SUPPORTED_RANKS[key][3]
    seen, ordered = set(), []
    recent_seen = deque(maxlen=MAX_RECENT_CATALOG_IDS)
    offset, session_id, empty_pages, pages = 0, "", 0, 0
    for number in count(1):
        if max_pages is not None and number > max_pages:
            break
        _check(cancel, deadline)
        progress(f"Nguồn app Hongguo: {label}, trang {number}…")
        for attempt in range(len(CATALOG_RETRY_DELAYS)+1):
            try:
                result = session.page(kind, key, number, offset, session_id, set(recent_seen))
                break
            except (DiscoveryCancelled, DiscoveryRateLimited):
                raise
            except DiscoveryError as exc:
                if exc.reason not in {"timeout", "network", "empty-response"} or attempt >= len(CATALOG_RETRY_DELAYS):
                    raise
                progress(f"Nguồn app Hongguo: {label}, thử lại trang {number} "
                         f"(lần {attempt+2}/{len(CATALOG_RETRY_DELAYS)+1}) sau lỗi kết nối tạm thời…")
                delay = min(CATALOG_RETRY_DELAYS[attempt], max(0, deadline-time.monotonic()))
                if cancel.wait(delay):
                    raise DiscoveryCancelled("Đã dừng quét nguồn Hongguo.")
                _check(cancel, deadline)
        pages += 1
        if page_counter is not None:
            page_counter[0] += 1
        rows = result.get("rows")
        if not isinstance(rows, list) or len(rows) > 200 or type(result.get("more")) is not bool:
            raise DiscoveryError("Cấu trúc danh sách Hongguo đã thay đổi.", reason="schema")
        if kind == "rank":
            expected = SUPPORTED_RANKS[key]
            if (number == 1 or result.get("selected")) and (result.get("selected"), result.get("sub_selected")) != expected[:2]:
                raise DiscoveryError("Hongguo trả bảng xếp hạng khác; giữ nguyên bảng đã lưu.")
        fresh, page_items = 0, []
        for raw in rows:
            sid = raw.get("series_id") if isinstance(raw, dict) else None
            if not isinstance(sid, str) or not ID_PATTERN.fullmatch(sid):
                raise DiscoveryError("Danh sách có mã phim thiếu/chưa chính xác; chưa lưu bảng xếp hạng.")
            if sid in seen:
                continue
            seen.add(sid)
            recent_seen.append(sid)
            fresh += 1
            ordered.append({"series_id": sid})
            item = normalise(raw, content_type)
            if item:
                keep(item)
                page_items.append(item)
            # A requested prefix is complete at this exact source position,
            # including portrait/unsupported rows. Do not retain position 51.
            if item_limit is not None and len(ordered) >= item_limit:
                return ordered, pages, "requested-prefix"
        boundary = page_done(page_items) if page_done is not None else False
        if not result["more"]:
            return ordered, pages, "exhausted"
        if boundary:
            return ordered, pages, "verified-page-boundary"
        empty_pages = empty_pages+1 if fresh == 0 else 0
        next_offset = _integer(result.get("next_offset"), MAX_CATALOG_OFFSET)
        next_session = result.get("session_id")
        if (empty_pages >= 2 or next_offset is None or next_offset <= offset
                or not isinstance(next_session, str) or not next_session or len(next_session) > 4096):
            raise DiscoveryError("Con trỏ danh mục không tiến; dừng đọc, không coi danh sách là đầy đủ.", reason="cursor")
        offset, session_id = next_offset, next_session
    raise DiscoveryError(f"Đã đọc giới hạn {max_pages} trang; nguồn còn trang, kết quả lượt này chưa đầy đủ.", reason="page-limit")


def _detail_metadata(sid, cancel, deadline):
    _check(cancel, deadline)
    request = Request("https://hongguoduanju.com/detail?series_id="+sid, headers={"User-Agent":"Mozilla/5.0"})
    with build_opener(_HongguoRedirect()).open(request, timeout=min(8, max(1, deadline-time.monotonic()))) as response:
        data = bytearray()
        while True:
            _check(cancel, deadline)
            block = response.read(min(65536, MAX_PAGE_BYTES+1-len(data)))
            if not block:
                break
            data.extend(block)
            if len(data) > MAX_PAGE_BYTES:
                raise DiscoveryError("Trang chi tiết vượt giới hạn đọc.")
    page = data.decode("utf-8")
    stats = parse_detail_stats(page, sid)
    marker = re.search(r"\b_ROUTER_DATA\s*=\s*", page)
    root, _ = json.JSONDecoder().raw_decode(page[marker.end():].lstrip())
    detail = root["loaderData"]["detail_page"]["seriesDetail"]
    if detail.get("series_id") != sid:
        raise DiscoveryError("Chi tiết phim không khớp mã yêu cầu.")
    update = {"series_id": sid, "visible_at": stats.pop("source_visible_at", None),
              "episode_count": _integer(detail.get("episode_cnt"), 10000), **stats}
    stamp = _integer(detail.get("first_visible_time"), 10**10)
    if update["visible_at"] and stamp:
        update["first_visible_time"] = stamp
    update["title"] = _text(detail.get("series_name"))
    update["cover_url"] = _cover(detail.get("series_cover"))
    update["intro"] = _text(detail.get("series_intro"), 50000)
    update["tags"] = [_text(x, 200) for x in detail.get("tags", []) if isinstance(x, str)] if isinstance(detail.get("tags"), list) else []
    return update


def _confirmed_date(value):
    """Accept only an actual, timezone-aware premiere; labels are not dates."""
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if stamp.tzinfo is None or stamp.utcoffset() is None:
            return None
        stamp = stamp.astimezone(timezone.utc)
        if not datetime(2000, 1, 1, tzinfo=timezone.utc) <= stamp <= datetime.now(timezone.utc)+timedelta(days=7):
            return None
        return stamp
    except (ValueError, OverflowError):
        return None


def _preview_signature(item):
    fields = {"content_type": item.get("content_type"), "title": item.get("title"),
              "tags": sorted(atomic_genres(item.get("tags")))}
    return hashlib.sha256(json.dumps(fields, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def read_app(known_ids, progress=None, *, ranks=(), refresh_ids=(), cancel=None,
             cached_dates=None, today=None, day_from=None, day_to=None, rank_limit=50,
             max_feed_pages=12, max_rank_pages=12, timeout=600,
             visible_after=None, visible_before=None, on_items=None, refresh_rank_stats=True,
             content_types=None, query="", genre="", excluded_genres=(),
             over_80_episodes=False, over_100_collects=False, cached_items=None, include_feeds=True,
             cached_filter_facts=None):
    """Read an inclusive local-date range and top ranking positions.

    Rank snapshots cover the requested prefix, not the whole board. Feed
    ``feed_scope`` reports observed date boundaries/page limits: online_time
    sorting is not proof that all premieres for a calendar day were returned.
    Premiere dates are reusable; interaction statistics are refreshed once per
    requested title each scan. Explicit refresh_ids must already be known and
    can update old selected-day rows no longer returned by the recent feed.
    No unrelated library titles are fetched. Missing dates remain unknown.
    Optional timezone-aware visible bounds narrow the feed/explicit refresh
    scope to an exact interval, e.g. the first 48 hours across midnight.
    Selected ranking boards retain their independent Top-N scope.
    Discover and publish new feed/rank titles before refreshing saved metrics.
    on_items receives independent copies on the calling thread; its errors
    propagate so a failed save cannot be mistaken for a successful scan.
    refresh_rank_stats=False restricts rank detail refreshes to the date range;
    unknown premiere dates still require one detail lookup.
    content_types limits catalogue feeds and ranking boards. Explicit
    refresh_ids are supplied by the caller from that same selected scope.
    Preview filters skip only proven mismatches before detail requests. All
    source rows still contribute to observed date-boundary verification.
    Saved titles/tags may complete known preview cards; saved counts never
    decide whether a current film meets count thresholds. Ranking-only scans
    can disable feeds without changing ranking scope.
    Recent full-detail genre facts can skip excluded new films on unchanged
    preview cards, without making those films known or reusing old statistics.
    timeout=None removes the total scan deadline. max_feed_pages=None walks
    the selected feeds until the source ends, without using a sampled date
    boundary as proof about unseen pages. Individual requests remain bounded.
    """
    today = date.today() if today is None else today
    day_from = today if day_from is None else day_from
    day_to = today if day_to is None else day_to
    if (type(today) is not date or type(day_from) is not date or type(day_to) is not date or day_from > day_to
            or type(rank_limit) is not int or not 1 <= rank_limit <= 200
            or (max_feed_pages is not None and (type(max_feed_pages) is not int or max_feed_pages < 1))
            or type(max_rank_pages) is not int or not 1 <= max_rank_pages <= 20
            or (timeout is not None and not 1 <= timeout <= 1800)):
        raise ValueError("Giới hạn quét nguồn không hợp lệ.")
    for bound in (visible_after, visible_before):
        if bound is not None and (not isinstance(bound, datetime) or bound.tzinfo is None
                                  or bound.utcoffset() is None):
            raise ValueError("Mốc theo dõi phim phải có múi giờ.")
    if visible_after is not None and visible_before is not None and visible_after > visible_before:
        raise ValueError("Khoảng theo dõi phim không hợp lệ.")
    if on_items is not None and not callable(on_items):
        raise ValueError("Hàm nhận phim mới không hợp lệ.")
    if content_types is None:
        feed_keys = list(FEEDS)
    elif (not isinstance(content_types, (list, tuple, set, frozenset)) or not content_types
          or any(not isinstance(kind, str) or kind not in FEEDS for kind in content_types)):
        raise ValueError("Chọn ít nhất một loại phim hợp lệ để quét.")
    else:
        feed_keys = [key for key in FEEDS if key in content_types]
    if not isinstance(query, str) or not isinstance(genre, str):
        raise ValueError("Bộ lọc tên hoặc thể loại không hợp lệ.")
    if ((cached_items is not None and not isinstance(cached_items, dict))
            or (cached_filter_facts is not None and not isinstance(cached_filter_facts, dict))
            or type(include_feeds) is not bool):
        raise ValueError("Phạm vi hoặc bộ nhớ đệm quét phim không hợp lệ.")
    cached_items = cached_items or {}
    cached_filter_facts = cached_filter_facts or {}
    cancel = cancel or threading.Event()
    progress = progress or (lambda _: None)
    started, found, rankings, errors = time.monotonic(), {}, {}, []
    deadline = float("inf") if timeout is None else started+timeout
    known = {x for x in known_ids if isinstance(x, str) and ID_PATTERN.fullmatch(x)}
    refresh = {x for x in refresh_ids if isinstance(x, str) and ID_PATTERN.fullmatch(x) and x in known}
    dates = {}
    for sid, value in (cached_dates.items() if isinstance(cached_dates, dict) else ()):
        stamp = _confirmed_date(value)
        if isinstance(sid, str) and ID_PATTERN.fullmatch(sid) and stamp:
            dates[sid] = stamp.isoformat()
    page_counter, catalog_calls, detail_calls = [0], [0], [0]
    date_hits, premiere_dates, detail_attempted, failed_dates = set(), {}, set(), set()
    detail_scheduled, feed_refresh = set(), set()
    stats_requested, stats_succeeded, collects_succeeded = set(), set(), set()
    enriched = {}
    filter_facts, preview_signatures, detail_preview_signatures = {}, {}, {}
    ranked, feed_ids, feed_scope = set(), set(), {}
    next_start, pace = [0.0], threading.Lock()
    provider_stop = threading.Event()
    work_stop = threading.Event()
    shared_cancel = _SharedCancel(cancel, provider_stop, work_stop)
    callback_error = None

    def in_range(stamp):
        return (stamp is not None and day_from <= stamp.astimezone().date() <= day_to
                and (visible_after is None or stamp >= visible_after)
                and (visible_before is None or stamp <= visible_before))

    # The caller supplies the selected-day IDs, not the whole local library.
    # A known cached date outside the requested range cannot widen this scope.
    refresh = {sid for sid in refresh if sid not in dates or in_range(_confirmed_date(dates[sid]))}
    stats_requested.update(refresh)

    def excluded_cached_fact(item):
        sid = item.get("series_id")
        fact = cached_filter_facts.get(sid)
        if sid in enriched or not isinstance(fact, dict):
            return None
        if (fact.get("content_type") != item.get("content_type")
                or fact.get("content_type") not in feed_keys
                or fact.get("preview_signature") != preview_signatures.get(sid)):
            return None
        stamp = _confirmed_date(fact.get("visible_at"))
        if stamp is None or not in_range(stamp):
            return None
        try:
            observed = datetime.fromisoformat(fact.get("observed_at", "").replace("Z", "+00:00"))
            if observed.tzinfo is None or observed.utcoffset() is None:
                return None
            age = (datetime.now(timezone.utc)-observed).total_seconds()
        except (AttributeError, TypeError, ValueError, OverflowError):
            return None
        if not 0 <= age < 7200:
            return None
        tags = fact.get("tags")
        if not isinstance(tags, list) or any(not isinstance(tag, str) for tag in tags):
            return None
        if not set(atomic_genres(tags)).intersection(atomic_genres(excluded_genres)):
            return None
        return stamp.isoformat()

    def matches(item):
        sid = item.get("series_id")
        cached_date = excluded_cached_fact(item)
        if cached_date is not None:
            dates.setdefault(sid, cached_date)
            premiere_dates[sid] = dates[sid]
            return False
        cached = cached_items.get(sid) if sid in known and sid not in enriched else None
        if isinstance(cached, dict):
            item = {**item, "title": item.get("title") or cached.get("title") or "",
                    "tags": list(dict.fromkeys([*atomic_genres(item.get("tags")),
                                                *atomic_genres(cached.get("tags"))]))}
        return matches_scan_filters(item, query=query, genre=genre, excluded_genres=excluded_genres,
            over_80_episodes=over_80_episodes, over_100_collects=over_100_collects,
            complete=item.get("series_id") in enriched)

    def publish(ids, *, ranking=False):
        nonlocal callback_error
        if cancel.is_set():
            raise DiscoveryCancelled("Đã dừng quét nguồn Hongguo.")
        if on_items is None:
            return
        rows = []
        for sid in dict.fromkeys(ids):
            item = found.get(sid)
            if not item or item.get("portrait") or not matches(item):
                continue
            stamp = _confirmed_date(item.get("visible_at"))
            if ranking or stamp is None or in_range(stamp):
                rows.append(deepcopy(item))
        if rows:
            try:
                on_items(rows)
            except Exception as exc:
                callback_error = exc
                work_stop.set()
                raise

    def keep(item):
        sid = item["series_id"]
        if not item.get("portrait"):
            preview_signatures[sid] = _preview_signature(item)
        prior = found.get(sid)
        if prior and prior.get("content_type") and item.get("content_type") and prior["content_type"] != item["content_type"]:
            return
        # Ranking rows must not erase dates already verified in the feed.
        if prior:
            prior.update({key: value for key, value in item.items() if value is not None and value != "" and value != []})
        else:
            found[sid] = dict(item)
        # A later list/rank can lag the detail page fetched in this same scan.
        # Keep that authoritative count/date (and other returned detail fields).
        if sid in enriched:
            listed_count = found[sid].get("episode_count")
            found[sid].update(enriched[sid])
            if type(listed_count) is int and listed_count > (found[sid].get("episode_count") or 0):
                found[sid]["episode_count"] = listed_count
        if sid in dates and not item.get("portrait"):
            found[sid]["visible_at"] = dates[sid]

    def enrich(sid):
        with pace:
            _check(shared_cancel, deadline)
            delay = next_start[0]-time.monotonic()
            if delay > 0 and shared_cancel.wait(delay):
                raise DiscoveryCancelled("Đã dừng quét nguồn Hongguo.")
            _check(shared_cancel, deadline)
            next_start[0] = time.monotonic()+DETAIL_INTERVAL
            detail_calls[0] += 1
            detail_attempted.add(sid)
            detail_preview_signatures[sid] = preview_signatures.get(sid)
        try:
            return _detail_metadata(sid, shared_cancel, deadline)
        except HTTPError as exc:
            if exc.code in (429, 503):
                provider_stop.set()
                raise DiscoveryRateLimited("Nguồn Hongguo yêu cầu chờ; giữ chỉ số cũ.") from None
            raise

    def accept_detail(sid, update):
        if not isinstance(update, dict) or update.get("series_id") != sid:
            raise ValueError("wrong detail identity")
        clean = {key: value for key, value in update.items()
                 if value is not None and value != "" and value != []}
        # A full catalogue can take much longer than one film request. Keep the
        # measurement time with its returned metrics rather than dating every
        # film's counts at the end of the whole scan.
        clean["metric_observed_at"] = datetime.now(timezone.utc).isoformat(timespec="microseconds")
        stamp = _confirmed_date(update.get("visible_at"))
        clean.pop("first_visible_time", None)
        clean.pop("visible_at", None)
        if stamp is not None:
            dates[sid] = premiere_dates[sid] = stamp.isoformat()
        if sid in dates:
            clean["visible_at"] = dates[sid]
            failed_dates.discard(sid)
        elif sid in feed_ids:
            failed_dates.add(sid)
        # Counts can lag between list and detail caches. Never lower a count
        # observed from the current feed/rank during this same scan.
        listed_count = found.get(sid, {}).get("episode_count")
        if type(listed_count) is int and listed_count > (clean.get("episode_count") or 0):
            clean["episode_count"] = listed_count
        enriched[sid] = clean
        if sid in found:
            found[sid].update(clean)
        if any(update.get(key) is not None for key in ("episode_count", "collects", "score", "plays", "likes", "rating_count", "heat")):
            stats_succeeded.add(sid)
        if update.get("collects") is not None:
            collects_succeeded.add(sid)
        content_type = found.get(sid, {}).get("content_type")
        signature = detail_preview_signatures.get(sid)
        if (content_type in FEEDS and signature and sid in dates and isinstance(update.get("tags"), list)
                and all(isinstance(tag, str) for tag in update["tags"])):
            filter_facts[sid] = {"tags": atomic_genres(update["tags"]), "preview_signature": signature,
                "visible_at": dates[sid], "content_type": content_type,
                "observed_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}

    def refresh_details(targets):
        targets = sorted(set(targets), key=lambda sid: (sid in known, sid))
        stats_requested.update(targets)
        targets = [sid for sid in targets if sid not in detail_scheduled]
        iterator = iter(targets)
        completed = 0
        with ThreadPoolExecutor(max_workers=3, thread_name_prefix="HongguoAppDetail") as pool:
            pending = {}
            try:
                while True:
                    if cancel.is_set():
                        raise DiscoveryCancelled("Đã dừng quét nguồn Hongguo.")
                    while len(pending) < 3 and not shared_cancel.is_set() and time.monotonic() < deadline:
                        sid = next(iterator, None)
                        if sid is None:
                            break
                        detail_scheduled.add(sid)
                        pending[pool.submit(enrich, sid)] = sid
                    if not pending:
                        break
                    finished, _ = wait(pending, timeout=.1, return_when=FIRST_COMPLETED)
                    for future in finished:
                        sid = pending.pop(future)
                        completed += 1
                        try:
                            accept_detail(sid, future.result())
                        except DiscoveryRateLimited:
                            provider_stop.set()
                        except DiscoveryCancelled:
                            if cancel.is_set():
                                raise
                        except Exception:
                            if sid in feed_ids and sid not in dates:
                                failed_dates.add(sid)
                        progress(f"Nguồn app Hongguo: cập nhật chỉ số {completed}/{len(targets)} phim…")
            finally:
                if cancel.is_set():
                    work_stop.set()
                for future in pending:
                    future.cancel()

    def feed_page(items):
        candidates = [item["series_id"] for item in items if not item.get("portrait")]
        feed_ids.update(candidates)
        for sid in candidates:
            if sid in dates:
                if sid not in detail_attempted:
                    date_hits.add(sid)
                premiere_dates[sid] = dates[sid]
        targets = {sid for sid in candidates if matches(found[sid])
                   and (sid not in dates or in_range(_confirmed_date(dates[sid])))}
        feed_refresh.update(targets)
        stats_requested.update(targets)
        # Saved dated films need only their fresh list fields at this stage.
        # Reserve detail work for newly discovered/undated films until every
        # feed and selected ranking has had its turn.
        refresh_details(sid for sid in targets if sid not in known or sid not in dates)
        failed_dates.update(sid for sid in targets if sid not in dates)
        publish(candidates)
        # The observed page must have no unknown dates and no reversal before
        # stopping at an older day. This is bounded observed coverage, never a
        # promise about unseen pages ordered by a different upstream field.
        days = [datetime.fromisoformat(dates[sid]).astimezone().date() for sid in candidates if sid in dates]
        return bool(max_feed_pages is not None and days and len(days) == len(candidates) and days[-1] < day_from
                    and all(left >= right for left, right in zip(days, days[1:])))

    rank_keys = []
    for key in dict.fromkeys(ranks):
        if key in SUPPORTED_RANKS:
            if SUPPORTED_RANKS[key][2] in feed_keys:
                rank_keys.append(key)
        else:
            errors.append("Một bảng đã chọn chưa hỗ trợ ở nguồn trực tiếp; giữ nguyên bảng cũ.")

    class CountedSession:
        def __init__(self, session, calls):
            self.session, self.calls = session, calls

        def page(self, *args):
            _check(shared_cancel, deadline)
            self.calls[0] += 1
            try:
                return self.session.page(*args)
            except DiscoveryRateLimited:
                # A refusal from any board stops every other board, including
                # requests still waiting for their normal one-second spacing.
                provider_stop.set()
                raise

    # Feeds remain sequential: date enrichment and its three-worker pool do
    # not overlap independent rank sessions.
    # Read the new catalogue before any bulk refresh of saved film metrics.
    try:
        with (_CatalogSession(shared_cancel, deadline) if include_feeds else nullcontext()) as raw_session:
            session = CountedSession(raw_session, catalog_calls)
            for key in feed_keys if include_feeds else ():
                if shared_cancel.is_set() or time.monotonic() >= deadline:
                    break
                pages_before = page_counter[0]
                try:
                    _, pages, reason = _read_list(session, "feed", key, max_feed_pages, progress,
                        keep, shared_cancel, deadline, page_counter, page_done=feed_page)
                    feed_scope[key] = {"stop": reason, "pages": pages, "history_complete": False}
                except DiscoveryCancelled:
                    if callback_error is not None:
                        raise
                    if cancel.is_set():
                        raise
                    errors.append("Nguồn Hongguo yêu cầu chờ; giữ dữ liệu cũ cho phần chưa đọc.")
                    break
                except Exception as exc:
                    if callback_error is not None:
                        raise
                    label = FEEDS[key][2]
                    reason = exc.reason if isinstance(exc, DiscoveryError) else "source-error"
                    reasons = {"timeout": "nguồn phản hồi quá chậm",
                               "network": "kết nối nguồn vẫn lỗi sau các lần thử lại",
                               "empty-response": "nguồn vẫn trả dữ liệu rỗng sau các lần thử lại",
                               "deadline": "đã hết thời gian của lượt quét",
                               "page-limit": f"nguồn còn dữ liệu sau giới hạn {max_feed_pages} trang",
                               "cursor": "con trỏ danh mục không tiến",
                               "schema": "cấu trúc danh sách nguồn đã thay đổi",
                               "source-error": "nguồn chưa trả dữ liệu hợp lệ"}
                    if reason not in reasons:
                        reason = "source-error"
                    feed_scope[key] = {"stop": "partial", "reason": reason,
                                       "pages": page_counter[0]-pages_before, "history_complete": False}
                    errors.append(f"{label}: chưa đọc hết phạm vi yêu cầu ({reasons[reason]}); giữ bảng cũ và dữ liệu đã có.")
    except DiscoveryCancelled:
        if callback_error is not None:
            raise
        if cancel.is_set():
            raise
        errors.append("Nguồn Hongguo yêu cầu chờ; giữ dữ liệu cũ cho phần chưa đọc.")
    except Exception:
        if callback_error is not None:
            raise
        errors.append("Chưa kết nối được bộ đọc danh mục trực tiếp; giữ dữ liệu cũ.")

    messages = queue.Queue()

    def read_rank(key):
        # All mutable results belong to this worker; only the parent merges
        # them, so stale rank rows cannot race authoritative feed detail data.
        items, pages, calls, ordered = {}, [0], [0], None
        try:
            _check(shared_cancel, deadline)
            with _CatalogSession(shared_cancel, deadline) as raw_session:
                session = CountedSession(raw_session, calls)
                ordered, _, _ = _read_list(session, "rank", key, max_rank_pages,
                    messages.put, lambda item: items.update({item["series_id"]: item}),
                    shared_cancel, deadline, pages, item_limit=rank_limit)
        except DiscoveryRateLimited:
            provider_stop.set()
        except Exception:
            # Includes cancellation, which the parent distinguishes from a
            # provider stop. Owned child cleanup happens before this returns.
            pass
        return key, items, ordered, pages[0], calls[0]

    iterator = iter(rank_keys)
    pending = {}
    rank_results = {}
    if rank_keys and not shared_cancel.is_set() and time.monotonic() < deadline:
        with ThreadPoolExecutor(max_workers=3, thread_name_prefix="HongguoRank") as pool:
            try:
                while True:
                    if cancel.is_set():
                        raise DiscoveryCancelled("Đã dừng quét nguồn Hongguo.")
                    while len(pending) < 3 and not shared_cancel.is_set() and time.monotonic() < deadline:
                        key = next(iterator, None)
                        if key is None:
                            break
                        pending[pool.submit(read_rank, key)] = key
                    while True:
                        try:
                            progress(messages.get_nowait())
                        except queue.Empty:
                            break
                    if not pending:
                        break
                    finished, _ = wait(pending, timeout=.1, return_when=FIRST_COMPLETED)
                    for future in finished:
                        pending.pop(future)
                        key, items, ordered, pages, calls = future.result()
                        page_counter[0] += pages
                        catalog_calls[0] += calls
                        rank_results[key] = (items, ordered)
            finally:
                # Set before executor shutdown, allowing every in-flight page
                # wait to abort and every owned Node process to be closed.
                if pending:
                    work_stop.set()
                for future in pending:
                    future.cancel()
    # Merge in requested board order, never completion order. Retain the count
    # from this scan's fresh feed row when ranking duplicates can lag behind it.
    for key in rank_keys:
        if key not in rank_results:
            continue
        items, ordered = rank_results[key]
        for item in items.values():
            sid = item["series_id"]
            feed_metrics = ({name: found.get(sid, {}).get(name) for name in ("episode_count", "plays", "score")
                             if found.get(sid, {}).get(name) is not None} if sid in feed_ids else {})
            ranked.add(sid)
            keep(item)
            found[sid].update(feed_metrics)
        if ordered is not None:
            rankings[key] = ordered
            ranked.update(item["series_id"] for item in ordered)
        else:
            errors.append(f"{SUPPORTED_RANKS[key][3]}: chưa đọc hết phạm vi yêu cầu; giữ bảng cũ và dữ liệu đã có.")
    if rank_keys and len(rankings) < len(rank_keys):
        errors.append("Một số bảng chưa đọc đủ phạm vi; giữ nguyên các bảng đã lưu.")
    if cancel.is_set():
        raise DiscoveryCancelled("Đã dừng quét nguồn Hongguo.")
    rank_candidates = {sid for sid in ranked if sid in found and not found[sid].get("portrait")}
    rank_refresh = {sid for sid in rank_candidates if matches(found[sid])
                    and (refresh_rank_stats or sid not in dates or in_range(_confirmed_date(dates[sid])))}
    stats_requested.update(rank_refresh)
    refresh_details(sid for sid in rank_refresh if sid not in known or sid not in dates)
    publish(sorted(rank_candidates), ranking=True)
    # New films have already been published. Spend the remaining time on
    # saved films in the requested scope, without delaying their discovery.
    refresh_targets = refresh | feed_refresh | rank_refresh
    rejected = {sid for sid in refresh_targets if sid in found and not matches(found[sid])}
    stats_requested.difference_update(rejected - detail_attempted)
    refresh_details(refresh_targets - rejected)
    if failed_dates:
        errors.append(f"Chưa xác minh được ngày của {len(failed_dates)} phim; giữ ngày cũ, phim mới thiếu ngày để Chưa rõ.")
    stats_deferred = stats_requested - detail_attempted
    stats_failed = (stats_requested & detail_attempted) - stats_succeeded
    collects_missing = (stats_requested & detail_attempted) - collects_succeeded
    deadline_exceeded = time.monotonic() >= deadline
    if deadline_exceeded:
        errors.append("Hết thời gian quét; đã giữ các phim vừa tìm thấy, phần chưa đọc sẽ cập nhật ở lượt sau.")
    if provider_stop.is_set():
        errors.append("Nguồn Hongguo yêu cầu chờ; đã dừng mọi yêu cầu còn lại và giữ dữ liệu đã có.")
    if not page_counter[0]:
        errors.append("Chưa đọc được trang danh mục nào; chưa thể kết luận hôm nay không có phim mới.")
    if stats_deferred:
        errors.append(f"Chưa hỏi chỉ số của {len(stats_deferred)} phim trong lượt này; giữ các số đã lưu.")
    if stats_failed:
        errors.append(f"Chưa cập nhật được chỉ số của {len(stats_failed)} phim; giữ các số đã lưu.")
    if collects_missing:
        errors.append(f"Nguồn chưa trả lượt lưu mới của {len(collects_missing)} phim; giữ lượt lưu đã có.")
    scoped = {}
    for sid, item in found.items():
        stamp = _confirmed_date(item.get("visible_at"))
        if matches(item) and (sid in ranked or (sid in feed_ids and (stamp is None or in_range(stamp)))):
            scoped[sid] = item
    # Store applies updates after items. Use the final merged list metrics so
    # an earlier detail response cannot undo a newer/higher feed count.
    updates = [dict(found.get(sid, enriched[sid])) for sid in sorted(refresh)
               if sid in enriched and not found.get(sid, {}).get("portrait")]
    coverage_notes = []
    if any(scope.get("stop") == "verified-page-boundary" for scope in feed_scope.values()):
        coverage_notes.append("Phim trong khoảng ngày chọn lấy từ các trang đã đọc; chưa kiểm tra các trang cũ hơn.")
    if day_from < today - timedelta(days=6):
        note = ("Danh mục Hongguo hiện dùng phạm vi 7 ngày gần nhất. Phim đã lưu thuộc ngày cũ vẫn được cập nhật chỉ số; "
                "chưa bảo đảm tìm đủ phim chưa từng lưu của những ngày đó.")
        coverage_notes.append(note)
        errors.append(note)
    if not found and not rankings and not updates and errors:
        raise DiscoveryError("Không đọc được nguồn Hongguo trực tiếp. Dữ liệu cũ được giữ nguyên; hãy thử lại sau.")
    return {"items": list(scoped.values()), "ranks": rankings, "updates": updates, "filter_facts": filter_facts,
            "rank_scope": {key: rank_limit for key in rankings}, "release_day": day_to.isoformat(),
            "release_day_from": day_from.isoformat(), "release_day_to": day_to.isoformat(),
            "feed_scope": feed_scope, "premiere_dates": premiere_dates,
            "coverage_note": " ".join(coverage_notes),
            "pages": page_counter[0], "errors": list(dict.fromkeys(errors)), "seconds": round(time.monotonic()-started, 1),
            "catalog_requests": catalog_calls[0], "detail_requests": detail_calls[0], "cache_date_hits": len(date_hits),
            "stats_refreshed": len(stats_succeeded), "stats_failed": len(stats_failed),
            "stats_deferred": len(stats_deferred), "deadline_exceeded": deadline_exceeded,
            "provider_stop_reason": "rate-limit" if provider_stop.is_set() else "",
            "collects_refreshed": len(collects_succeeded), "collects_missing": len(collects_missing),
            "source": "official-app", "partial": bool(errors)}
