"""Read the lists the HG app (HG短剧助手) already shows, through WebView2 remote debugging.

The HG app gets its lists from the Hongguo mobile API, which lists far more
new titles than the public website. This module does not call that API and
does not sign anything: it asks the running, logged-in HG window to load its
own lists in "quiet" mode (the same call HG makes when you scroll, which HG
does not charge for) and copies the results it receives.

Lists read:
- 漫剧上新 / AI上新: newest first, only the latest ~220 titles (2-3 hours), so
  they are read regularly and paging stops at the first page with nothing new;
- 日历 of today: a short mixed list that also carries titles the feeds dropped;
- 热播榜 / 新剧榜 of comic and AI dramas (99 titles each), at most every few hours.

Portrait (vertical) titles are only reported by ID so they can be excluded;
nothing else is processed for them.

Requirements: HG is open and was started with remote debugging on
127.0.0.1:PORT (``open_hg`` or ``open_hg_debug.bat`` does that).
"""
from __future__ import annotations

import asyncio
import glob
import json
import logging
import os
import re
import subprocess
import time
import urllib.request
from datetime import date, datetime, timezone
from typing import Callable

logger = logging.getLogger(__name__)

PORT = 9333
HG_GLOB = r"D:\Download\HG*.exe"
FEEDS = {"comic": "comic-drama", "ai": "ai-drama"}   # HG list key -> our content type
# list key -> (HG category, HG sub item, our content type, label)
# Every ranking HG offers: key -> (HG category, HG sub item, our content type or None, label).
# "Tất cả" boards mix every kind; live-action is dropped and the rest is kept with an unsure type.
_BOARDS = {
    "comic_series_rank": ("comic-drama", "Hoạt hình", [
        ("comic_series_hot_rank", "推荐榜"), ("comic_series_hot_play", "热播榜"),
        ("comic_series_new_rank", "新剧榜"), ("comic_series_hot_search", "热搜榜")]),
    "ai_playlet": ("ai-drama", "Phim AI", [
        ("ai_playlet_hot_sc", "推荐榜"), ("ai_playlet_hot_play", "热播榜"), ("ai_playlet_new_rank", "新剧榜"),
        ("ai_playlet_must_watch", "必看榜"), ("ai_playlet_followed", "收藏榜"), ("ai_playlet_hot_search", "热搜榜")]),
    "all": (None, "Tất cả", [
        ("ranklist_subscribe", "预约榜"), ("ranklist_hot_sc", "推荐榜"), ("ranklist_hot_play_sc", "热播榜"),
        ("ranklist_prestige", "臻果榜"), ("ranklist_new_rank_sc", "新剧榜"), ("ranklist_must_watch", "必看榜"),
        ("ranklist_followed", "收藏榜"), ("ranklist_hot_search_sc", "热搜榜")]),
}
RANKS = {sub: (category, sub, content_type, f"{group} · {name}")
         for category, (content_type, group, subs) in _BOARDS.items() for sub, name in subs}
DEFAULT_RANKS = ("comic_series_hot_play", "comic_series_new_rank", "ai_playlet_hot_play", "ai_playlet_new_rank")
MAX_FEED_PAGES = 15        # the feeds end after ~11 pages (~220 titles)
MAX_CALENDAR_PAGES = 3     # the 日历 list repeats itself after ~3 pages
MAX_RANK_PAGES = 12        # rankings hold 99 titles, 10 per page
PAGE_TIMEOUT_MS = 30_000
PARALLEL = 6               # HG answers several lists at once much faster; keep it gentle

Progress = Callable[[str], None]


class BridgeError(RuntimeError):
    pass


# ---------------------------------------------------------------- launching

def find_hg_exe(saved: str | None = None) -> str | None:
    if saved and os.path.isfile(saved):
        return saved
    found = sorted(glob.glob(HG_GLOB), key=os.path.getmtime, reverse=True)
    return found[0] if found else None


def _targets(timeout: float = 2.0) -> list[dict]:
    with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/json/list", timeout=timeout) as response:
        return json.load(response)


def connected() -> bool:
    try:
        return any("ShellPage.html" in t.get("url", "") for t in _targets(1.0))
    except Exception:
        return False


def hg_running(exe: str | None) -> bool:
    if not exe:
        return False
    name = os.path.basename(exe).lower()
    try:
        out = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True, timeout=10,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
        text = out.decode("mbcs", errors="replace").lower()
    except Exception:
        return False
    return f'"{name}"' in text


def open_hg(exe: str) -> None:
    """Start HG with remote debugging. HG must not already be running."""
    env = dict(os.environ)
    env["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] = f"--remote-debugging-port={PORT}"
    subprocess.Popen([exe], env=env, cwd=os.path.dirname(exe), close_fds=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))


# ---------------------------------------------------------------- page script

INSTALL_JS = r"""
(() => {
  // Event driven: a waiter is resolved as soon as HG posts the answer (timers are throttled
  // heavily when the HG window is minimised, so no polling loop).
  // Listeners left by older versions keep pushing into these; make that a no-op.
  for (const name of ['__hgCap', '__vpmCap']) if (window[name]) window[name] = { push() {}, length: 0 };
  if (!window.__vpmV2) {
    window.__vpmV2 = true;
    window.__vpmWaiters = [];
    window.chrome.webview.addEventListener('message', ev => {
      let d;
      try { d = typeof ev.data === 'string' ? JSON.parse(ev.data) : ev.data; } catch (e) { return; }
      if (!d || !d.type) return;
      // Only the answer to our own request (the user may be browsing HG at the same time).
      window.__vpmWaiters = window.__vpmWaiters.filter(w => {
        if (w.type !== d.type) return true;
        for (const [k, v] of Object.entries(w.match)) if (d[k] != null && String(d[k]) !== String(v)) return true;
        w.resolve(d);
        return false;
      });
    });
  }
  const compact = x => {
    const id = String(x.series_id || x.seriesId || x.book_id || '');
    const vertical = x.orientation === 'vertical' || x.vertical === true || x.isVertical === true;
    // Portrait titles: only the ID and name, so they can be excluded without further work.
    if (vertical) return { series_id: id, title: x.title || '', orientation: 'vertical' };
    return {
      series_id: id, title: x.title || '',
      first_online_time: x.first_online_time || x.firstOnlineTime || x.online_time || '',
      orientation: x.orientation || (x.vertical === false ? 'horizontal' : ''),
      episodes: x.episode_cnt || x.episodeCount || x.total_episode || '',
      category: x.category || x.drama_type || x.type || '', live: String(x.content_type || '') === '1',
      intro: x.intro || '', cover: x.cover || x.origin_cover || '', score: x.score || '',
      plays: x.play_cnt || x.play_count || x.series_play_cnt || '',
      collects: x.favorite_cnt || x.collect_cnt || '', tag: x.tag_text || x.tagText || '', author: x.author || ''
    };
  };
  const waitFor = (type, match, timeoutMs) => new Promise(resolve => {
    const waiter = { type, match, resolve };
    window.__vpmWaiters.push(waiter);
    setTimeout(() => {
      window.__vpmWaiters = window.__vpmWaiters.filter(w => w !== waiter);
      resolve(null);
    }, timeoutMs);
  });
  const answer = msg => {
    if (!msg) return { error: 'HG không trả lời.' };
    if (msg.error) return { error: msg.message || 'HG báo lỗi khi tải danh sách.' };
    return { more: !!msg.canLoadMore, filterIds: msg.filterIds || '', items: (msg.items || []).map(compact) };
  };
  const ready = () => {
    if (typeof isAuthenticated !== 'function') return 'Không nhận ra giao diện HG (HG đã đổi phiên bản?).';
    if (!isAuthenticated()) return 'App HG chưa đăng nhập hoặc hết hạn bản quyền.';
    return '';
  };
  window.__vpmPage = async (kind, key, page, timeoutMs) => {
    const problem = ready();
    if (problem) return { error: problem };
    const want = kind === 'calendar' ? 'calendarResults' : 'rankingResults';
    const reply = waitFor(want, kind === 'calendar' ? { requestKey: key, page } : { date: key, page }, timeoutMs);
    let sent;
    if (kind === 'calendar') {
      const view = calendarViews[key];
      if (!view) return { error: 'HG không có danh sách ' + key };
      if (page === 1) resetCalendarViewState(view);
      state[view.statePrefix + 'Loading'] = false;
      sent = requestCalendar(view, page, true);
    } else {
      if (page === 1) { state.rankingDate = key; resetRankingViewState(true); }
      state.rankingLoading = false;
      sent = requestRanking('calendar', page, true);
    }
    if (!sent) return { error: 'HG từ chối tải danh sách (đang bận).' };
    return answer(await reply);
  };
  window.__vpmRank = async (category, subItem, page, filterIds, timeoutMs) => {
    const problem = ready();
    if (problem) return { error: problem };
    const reply = waitFor('ranklistResults', { subItem, page }, timeoutMs);
    state.ranklistLoading = false;
    window.chrome.webview.postMessage({ type: 'loadRanklist', category, subItem, page,
      filterIds: page > 1 ? filterIds : '', append: page > 1, manual: false, charge: false });
    return answer(await reply);
  };
  return true;
})()
"""


class _Page:
    """One DevTools connection; answers are dispatched by id so calls can overlap."""

    def __init__(self, ws) -> None:
        self.ws = ws
        self._id = 0
        self._waiting: dict[int, asyncio.Future] = {}
        self._slots = asyncio.Semaphore(PARALLEL)
        self._reader = asyncio.create_task(self._read())

    async def _read(self) -> None:
        try:
            async for raw in self.ws:
                message = json.loads(raw)
                future = self._waiting.pop(message.get("id"), None)
                if future is not None and not future.done():
                    future.set_result(message)
        except Exception:
            pass
        for future in self._waiting.values():
            if not future.done():
                future.set_exception(BridgeError("Mất kết nối với app HG (HG vừa đóng?)."))

    async def evaluate(self, expression: str, timeout: float = 60):
        self._id += 1
        call_id = self._id
        future = asyncio.get_running_loop().create_future()
        self._waiting[call_id] = future
        await self.ws.send(json.dumps({"id": call_id, "method": "Runtime.evaluate", "params": {
            "expression": expression, "awaitPromise": True, "returnByValue": True}}))
        try:
            message = await asyncio.wait_for(future, timeout)
        except (asyncio.TimeoutError, TimeoutError):
            self._waiting.pop(call_id, None)
            raise BridgeError("App HG không phản hồi (cửa sổ HG có đang bị treo không?).") from None
        result = message.get("result") or {}
        if "exceptionDetails" in result:
            details = result["exceptionDetails"]
            text = (details.get("exception") or {}).get("description") or details.get("text")
            raise BridgeError(f"Lỗi khi đọc giao diện HG: {str(text)[:200]}")
        return (result.get("result") or {}).get("value")

    async def call(self, expression: str) -> dict:
        async with self._slots:
            result = await self.evaluate(expression, timeout=PAGE_TIMEOUT_MS / 1000 + 15)
        if not isinstance(result, dict):
            raise BridgeError("App HG trả dữ liệu lạ.")
        return result

    async def close(self) -> None:
        self._reader.cancel()


async def _with_page(work):
    import websockets  # imported lazily so the tab still opens without it
    try:
        page = next(t for t in _targets() if "ShellPage.html" in t.get("url", ""))
    except StopIteration:
        raise BridgeError("App HG đang mở nhưng chưa tải xong giao diện.") from None
    except Exception as exc:
        raise BridgeError("Chưa kết nối được app HG. Mở HG bằng nút “Mở app HG (đọc ké)”.") from exc
    async with websockets.connect(page["webSocketDebuggerUrl"], max_size=64 * 1024 * 1024, open_timeout=10) as ws:
        session = _Page(ws)
        try:
            await session.evaluate(INSTALL_JS)
            return await work(session)
        finally:
            await session.close()


# ---------------------------------------------------------------- normalising

_COUNT = re.compile(r"^\s*([\d.]+)\s*(万|亿)?\s*$")


def parse_count(value) -> int | None:
    """'1234', '987.5万' or '1.2亿' -> int."""
    match = _COUNT.match(str(value or ""))
    if not match:
        return None
    try:
        number = float(match.group(1))
    except ValueError:
        return None
    return int(round(number * {"万": 10_000, "亿": 100_000_000}.get(match.group(2), 1)))


def _visible_iso(raw) -> str | None:
    try:
        seconds = int(str(raw))
    except ValueError:
        return None
    if not 946_684_800 <= seconds <= time.time() + 7 * 86400:
        return None
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="seconds")


def normalise(item: dict, content_type: str, type_sure: bool = True) -> dict | None:
    """One stored row, or None for live-action / malformed items.

    Portrait items come back with ``portrait=True`` and only ID and title.
    """
    series_id = str(item.get("series_id") or "")
    if not series_id.isdigit() or not item.get("title") or item.get("live"):
        return None
    if item.get("orientation") == "vertical":
        return {"series_id": series_id, "title": str(item["title"]).strip(), "portrait": True}
    try:
        score = float(item.get("score")) if item.get("score") not in (None, "") else None
    except ValueError:
        score = None
    landscape = item.get("orientation") == "horizontal"
    category = str(item.get("category") or "").strip()
    cover = str(item.get("cover") or "")
    return {"series_id": series_id, "title": str(item["title"]).strip(), "portrait": False,
            "content_type": content_type, "type_sure": type_sure,
            "visible_at": _visible_iso(item.get("first_online_time")),
            "width": 16 if landscape else None, "height": 9 if landscape else None,
            "episode_count": parse_count(item.get("episodes")),
            "tags": [tag for tag in re.split(r"[/、,，]", category) if tag.strip()],
            "intro": str(item.get("intro") or "").strip(), "cover_url": cover if cover.startswith("https://") else "",
            "score": score if score is None or 0 <= score <= 10 else None,
            "plays": parse_count(item.get("plays")), "collects": parse_count(item.get("collects")),
            "badge": str(item.get("tag") or "")}


# ---------------------------------------------------------------- reading

def read_hg(known_ids: set[str], progress: Progress | None = None, *, ranks=(),
            today: date | None = None) -> dict:
    """Read the feeds (until already-known titles), today's 日历 and the given rankings (keys of RANKS)."""
    progress = progress or (lambda _t: None)
    today = today or datetime.now().astimezone().date()

    async def work(session) -> dict:
        found: dict[str, dict] = {}
        rank_lists: dict[str, list[dict]] = {}
        pages = 0

        def keep(rows: list[dict]) -> int:
            fresh = 0
            for row in rows:
                if row["series_id"] not in known_ids and row["series_id"] not in found:
                    fresh += 1
                current = found.get(row["series_id"])
                # A typed list (feed or ranking) wins over the mixed 日历 list.
                if current is None or (row.get("type_sure") and not current.get("type_sure")):
                    found[row["series_id"]] = row
            return fresh

        async def feed(key: str, content_type: str) -> None:
            nonlocal pages
            label = "Hoạt hình" if key == "comic" else "Phim AI"
            for number in range(1, MAX_FEED_PAGES + 1):
                progress(f"App HG: {label} 上新 trang {number}…")
                result = await session.call(f"window.__vpmPage('calendar', {json.dumps(key)}, {number}, {PAGE_TIMEOUT_MS})")
                if result.get("error"):
                    raise BridgeError(result["error"])
                pages += 1
                rows = [row for row in (normalise(x, content_type) for x in result.get("items") or []) if row]
                # Newest first: a page with nothing new means the rest was read before.
                if not keep(rows) or not result.get("more"):
                    break

        async def calendar() -> None:
            nonlocal pages
            for number in range(1, MAX_CALENDAR_PAGES + 1):
                result = await session.call(
                    f"window.__vpmPage('ranking', {json.dumps(today.isoformat())}, {number}, {PAGE_TIMEOUT_MS})")
                if result.get("error"):
                    return  # optional list; the feeds carry the essentials
                pages += 1
                rows = [row for row in (normalise(x, "comic-drama", type_sure=False)
                                        for x in result.get("items") or []) if row]
                if not keep(rows) or not result.get("more"):
                    return

        async def board(list_key: str) -> None:
            nonlocal pages
            category, sub_item, content_type, label = RANKS[list_key]
            ordered: list[dict] = []
            seen: set[str] = set()
            filter_ids = ""
            for number in range(1, MAX_RANK_PAGES + 1):
                progress(f"App HG: {label} trang {number}…")
                result = await session.call(
                    f"window.__vpmRank({json.dumps(category)}, {json.dumps(sub_item)}, {number}, "
                    f"{json.dumps(filter_ids)}, {PAGE_TIMEOUT_MS})")
                if result.get("error"):
                    raise BridgeError(f"{label}: {result['error']}")
                pages += 1
                filter_ids = result.get("filterIds") or filter_ids
                raw = [x for x in result.get("items") or [] if str(x.get("series_id") or "").isdigit()]
                raw = [x for x in raw if x["series_id"] not in seen]
                for x in raw:
                    seen.add(x["series_id"])
                    # Positions count every title on the board, also the ones not kept.
                    ordered.append({"series_id": x["series_id"]})
                keep([row for row in (normalise(x, content_type or "comic-drama", content_type is not None)
                                      for x in raw) if row])
                if not result.get("more") or not raw:
                    break
            rank_lists[list_key] = ordered

        jobs = [feed(key, content_type) for key, content_type in FEEDS.items()] + [calendar()]
        jobs += [board(key) for key in dict.fromkeys(ranks or ()) if key in RANKS]
        outcomes = await asyncio.gather(*jobs, return_exceptions=True)
        errors = [exc for exc in outcomes if isinstance(exc, BaseException)]
        if errors and not found and not rank_lists:
            raise errors[0] if isinstance(errors[0], BridgeError) else BridgeError(str(errors[0]))
        return {"items": list(found.values()), "ranks": rank_lists, "pages": pages,
                "errors": [str(exc) for exc in errors]}

    started = time.monotonic()
    result = asyncio.run(_with_page(work))
    result["seconds"] = round(time.monotonic() - started, 1)
    return result
