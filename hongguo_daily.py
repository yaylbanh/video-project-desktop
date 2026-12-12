"""Storage for the tab "⚡ Phim mới theo ngày" and local episode updates.

Keeps its own SQLite file (``daily.sqlite3``). The monitor's ``hongguo.sqlite3``
is only read (read-only connection) to learn which series are being made on
this computer, so new seasons of them can be flagged.

Only landscape comic/AI titles are kept. Portrait titles go to the exclusion
list the first time they are seen (ID and name only) and are skipped from then
on; titles can also be excluded by hand.
"""
from __future__ import annotations

import json
import hashlib
import math
import logging
import re
import sqlite3
import threading
import time
from collections.abc import Mapping
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Callable, Iterator

from hongguo_rank import series_created_at
from hongguo_watch import parse_title
from hongguo_download_state import series_manifest_path
from hongguo_labels import GENRE_NOTES, atomic_genres, genre_search_terms, normalize_genre_search
from hongguo_recommendations import (MIN_SAMPLE_GAP, RETENTION, SOURCES, TREND_WINDOW, SCORE_FORMULA_VERSION,
                                     evaluate_score_updates, metric_values, observation_timestamp,
                                     parse_timestamp, valid_sid, score_point_payload, score_backfill_epochs,
                                     retain_score_point)

logger = logging.getLogger(__name__)

HOST = "hongguoduanju.com"
# Only animated and AI titles: live-action is not made here, so it is never kept.
CONTENT_LABELS = {"comic-drama": "Hoạt hình", "ai-drama": "Phim AI"}
DEFAULT_TYPES = ("comic-drama", "ai-drama")
RANK_REFRESH_HOURS = 3      # rankings change slowly; re-read them at most this often
RANK_BADGE_MAX_AGE = timedelta(hours=36)  # older board snapshots no longer mark a film as ranked
FILTER_FACT_TTL = timedelta(hours=2)
FILTER_FACT_LIMIT = 5000
_VIDEO_EXTENSIONS = {".mp4", ".mkv", ".mov", ".m4v", ".webm", ".avi", ".ts"}
_EPISODE_NAME = re.compile(
    r"^(?:([0-9]{1,5})|(?:tập|tap|ep|episode)[ ._-]*([0-9]{1,5})(?:[ ._-]+[0-9]{3,4}p)?|第?([0-9]{1,5})集)$", re.I)


def _positive_count(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 100000 else None


def _release_time(item: dict) -> str | None:
    """Validated source premiere time, never inferred from a series ID or scan time."""
    try:
        if "first_visible_time" in item:
            value = item["first_visible_time"]
            if isinstance(value, bool) or not re.fullmatch(r"[0-9]{1,12}", str(value)):
                return None
            when = datetime.fromtimestamp(int(value), timezone.utc)
        else:
            when = datetime.fromisoformat(item.get("visible_at") or "")
            if when.tzinfo is None:
                return None
            when = when.astimezone(timezone.utc)
        if datetime(2000, 1, 1, tzinfo=timezone.utc) <= when <= datetime.now(timezone.utc) + timedelta(days=7):
            return when.isoformat(timespec="seconds")
    except (ValueError, TypeError, OverflowError, OSError):
        pass
    return None


def _local_inventory(entry: dict) -> dict:
    """Count distinct finished episode names; metadata is a labelled legacy fallback."""
    folder_value = entry.get("folder_path")
    numbers: set[int] = set()
    managed = False
    preserved_intro = False
    if folder_value:
        folder = Path(folder_value)
        paths = [folder]
        metadata_folder = None
        metadata = entry.get("metadata_path")
        if metadata:
            nested = Path(metadata).parent
            if nested != folder and nested.parent == folder and not nested.is_symlink():
                paths.append(nested)
                metadata_folder = nested
        manifest_path = series_manifest_path(folder)
        if (not manifest_path.exists() and not manifest_path.is_symlink()
                and metadata_folder is not None):
            # The nested source folder has its own identity, even after its
            # metadata has been archived in the app's data directory.
            manifest_path = series_manifest_path(metadata_folder)
        managed = manifest_path.exists() or manifest_path.is_symlink()
        if managed and manifest_path.is_file() and not manifest_path.is_symlink():
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                preserved = manifest.get("preserved_assets") if isinstance(manifest, dict) else None
                preserved_intro = (isinstance(manifest, dict) and manifest.get("version") == 1
                                   and isinstance(preserved, list) and "简介.txt" in preserved)
            except (OSError, ValueError):
                pass
        try:
            for path in paths:
                if path.is_symlink():
                    continue
                for file in path.iterdir():
                    if file.suffix.lower() not in _VIDEO_EXTENSIONS or file.is_symlink():
                        continue
                    match = _EPISODE_NAME.fullmatch(file.stem)
                    if match and file.is_file() and file.stat().st_size > 0:
                        number = int(next(value for value in match.groups() if value is not None))
                        if 1 <= number <= 100000:
                            numbers.add(number)
        except OSError:
            # A partial inventory is not a reliable count.
            return {"numbers": None, "count": None, "origin": "unknown"}
    recorded = None
    if not managed or preserved_intro:
        recorded = _positive_count(entry.get("local_episode_count")) or _positive_count(entry.get("episode_count"))
    if numbers:
        if recorded is not None and min(numbers) > recorded:
            # A processed legacy folder may keep old episodes in a merged file.
            # New numbered tail files add to its recorded baseline, which must
            # remain labelled as metadata rather than verified old episodes.
            return {"numbers": numbers, "count": recorded + len(numbers), "origin": "metadata"}
        return {"numbers": numbers, "count": len(numbers), "origin": "files"}
    return {"numbers": None, "count": recorded, "origin": "metadata" if recorded is not None else "unknown"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _utc(day: date) -> str:
    """Start of a local day as a UTC ISO string comparable with stored times."""
    local = datetime.combine(day, datetime.min.time()).astimezone()
    return local.astimezone(timezone.utc).isoformat(timespec="seconds")


@lru_cache(maxsize=1024)
def _json_genres(value: str) -> frozenset[str]:
    """Decode source tags and SQL-bound filters; never rewrite stored metadata."""
    try:
        tags = json.loads(value or "[]")
    except (ValueError, TypeError):
        return frozenset()
    return frozenset(atomic_genres(tags)) if isinstance(tags, (list, str)) else frozenset()


def _genres_overlap(tags_json: str, wanted_json: str) -> bool:
    return not _json_genres(tags_json).isdisjoint(_json_genres(wanted_json))


def _search_conditions(where: list[str], params: list, query: str, genre: str,
                       excluded_genres=(), over_80_episodes: bool = False,
                       over_100_collects: bool = False) -> None:
    if over_80_episodes:
        where.append("s.episode_count > 80")
    if over_100_collects:
        where.append("s.collects > 100")
    query = query.strip()
    if query:
        aliases = genre_search_terms(query)
        clause = "s.title LIKE ? OR s.tags_json LIKE ?"
        params.extend([f"%{query}%"] * 2)
        if aliases:
            clause += " OR hg_genres_overlap(s.tags_json, ?)"
            params.append(json.dumps(aliases, ensure_ascii=False))
        where.append(f"({clause})")
    if genre.strip():
        where.append("hg_genres_overlap(s.tags_json, ?)")
        params.append(json.dumps([genre.strip()], ensure_ascii=False))
    # Exclusions are view preferences, not deleted/excluded movie records.
    # One matching atomic tag is enough; missing tags remain visible.
    if isinstance(excluded_genres, (str, list, tuple, set, frozenset)):
        hidden = sorted(set(atomic_genres(excluded_genres)))
        if hidden:
            where.append("NOT hg_genres_overlap(s.tags_json, ?)")
            params.append(json.dumps(hidden, ensure_ascii=False))


class DailyStore:
    def __init__(self, data_dir: Path, library_root: Callable[[], Path] | None = None) -> None:
        self.data_dir = Path(data_dir)
        self.library_root = library_root
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "daily.sqlite3"
        self.main_db_path = self.data_dir / "hongguo.sqlite3"
        self._local_cache: tuple[object, dict[str, dict]] | None = None
        self._local_cache_at = 0.0
        self._season_tracking = {}
        self._tracking_read_status = threading.local()
        self.tracking_warning = ""
        # Only pure, epoch-anchored evaluations are reused. The key includes the
        # actual inputs (including ranks and global sequel-title evidence), not
        # view filters or a guessed file timestamp. Wall freshness is reapplied.
        self._score_cache_lock = threading.Lock()
        self._score_epoch_cache = {}
        with self._connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS series (
                    series_id TEXT PRIMARY KEY, content_type TEXT NOT NULL, title TEXT NOT NULL,
                    tags_json TEXT NOT NULL DEFAULT '[]', cover_url TEXT NOT NULL DEFAULT '',
                    intro TEXT NOT NULL DEFAULT '', episode_count INTEGER, created_at TEXT,
                    visible_at TEXT, heat INTEGER, score REAL, rating_count INTEGER, collects INTEGER,
                    likes INTEGER, stats_at TEXT, first_found TEXT NOT NULL, last_seen TEXT NOT NULL,
                    detail_failures INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS series_visible ON series(visible_at);
                CREATE TABLE IF NOT EXISTS excluded (
                    series_id TEXT PRIMARY KEY, reason TEXT NOT NULL, title TEXT NOT NULL DEFAULT '',
                    excluded_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS hg_rank (
                    snapshot_at TEXT NOT NULL, list_key TEXT NOT NULL, position INTEGER NOT NULL,
                    series_id TEXT NOT NULL, PRIMARY KEY (snapshot_at, list_key, position)
                );
                CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS seen (series_id TEXT PRIMARY KEY, seen_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS season_notifications (
                    event_key TEXT PRIMARY KEY, series_id TEXT NOT NULL, notified_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS metric_observations (
                    series_id TEXT NOT NULL, source TEXT NOT NULL, observed_at TEXT NOT NULL,
                    collects INTEGER, plays INTEGER, episode_count INTEGER, score REAL,
                    PRIMARY KEY(series_id, source, observed_at)
                );
                CREATE INDEX IF NOT EXISTS metric_observations_time ON metric_observations(observed_at);
                CREATE TABLE IF NOT EXISTS recommendation_points (
                    context_key TEXT NOT NULL, series_id TEXT NOT NULL, as_of TEXT NOT NULL,
                    payload TEXT NOT NULL, PRIMARY KEY(context_key,series_id)
                );
                CREATE TABLE IF NOT EXISTS recommendation_point_contexts (
                    context_key TEXT PRIMARY KEY, signature TEXT NOT NULL, pending_epochs TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS hg_rank_board_time ON hg_rank(list_key,snapshot_at);
            """)
            columns = {row["name"] for row in db.execute("PRAGMA table_info(series)")}
            for name, kind in (("vid_at", "TEXT"), ("width", "INTEGER"), ("height", "INTEGER"),
                               ("source", "TEXT NOT NULL DEFAULT 'web'"), ("plays", "INTEGER"), ("badge", "TEXT"),
                               ("episode_updated_at", "TEXT")):
                if name not in columns:
                    db.execute(f"ALTER TABLE series ADD COLUMN {name} {kind}")
            db.execute("CREATE INDEX IF NOT EXISTS series_found ON series(first_found)")
            seen_columns = {row["name"] for row in db.execute("PRAGMA table_info(seen)")}
            if "episode_count" not in seen_columns:
                db.execute("ALTER TABLE seen ADD COLUMN episode_count INTEGER")
                db.execute("UPDATE seen SET episode_count=(SELECT episode_count FROM series WHERE series.series_id=seen.series_id)")
            # Older versions stored portrait titles; exclude them once.
            self._exclude_portraits(db)

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.db_path, timeout=30)
        db.row_factory = sqlite3.Row
        db.create_function("hg_genres_overlap", 2, _genres_overlap, deterministic=True)
        try:
            db.execute("PRAGMA journal_mode=WAL")
            yield db
            db.commit()
        finally:
            db.close()

    # meta -----------------------------------------------------------
    def get_meta(self, key: str, default=None):
        with self._connection() as db:
            row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    def set_meta(self, key: str, value) -> None:
        with self._connection() as db:
            db.execute("INSERT INTO meta(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                       (key, json.dumps(value, ensure_ascii=False)))

    # exclusion --------------------------------------------------------
    @staticmethod
    def _exclude_portraits(db: sqlite3.Connection) -> None:
        db.execute("INSERT OR IGNORE INTO excluded(series_id, reason, title, excluded_at) "
                   "SELECT series_id, 'portrait', title, ? FROM series WHERE width IS NOT NULL AND height IS NOT NULL "
                   "AND height >= width", (_now(),))

    def exclude(self, series_ids: list[str]) -> int:
        with self._connection() as db:
            before = db.total_changes
            db.executemany("INSERT OR IGNORE INTO excluded(series_id, reason, title, excluded_at) "
                           "SELECT series_id, 'manual', title, ? FROM series WHERE series_id=?",
                           [(_now(), sid) for sid in series_ids])
            return db.total_changes - before

    def unexclude(self, series_ids: list[str]) -> int:
        """Only manual exclusions can be undone; portrait titles stay out."""
        with self._connection() as db:
            before = db.total_changes
            db.executemany("DELETE FROM excluded WHERE series_id=? AND reason='manual'", [(sid,) for sid in series_ids])
            return db.total_changes - before

    def excluded_counts(self) -> dict[str, int]:
        with self._connection() as db:
            return {row["reason"]: row["n"] for row in db.execute(
                "SELECT reason, COUNT(*) AS n FROM excluded GROUP BY reason")}

    # saving HG data -----------------------------------------------------
    def known_ids(self) -> set[str]:
        """Every title seen before, including excluded ones (they stop the feed paging too)."""
        with self._connection() as db:
            return {row[0] for row in db.execute("SELECT series_id FROM series UNION SELECT series_id FROM excluded")}

    def stats_refresh_ids(self, day_from: date, day_to: date, *, content_types=None,
                          query="", genre="", excluded_genres=(), over_80_episodes=False,
                          over_100_collects=False) -> list[str]:
        """Known source titles matching the selected dates, types and view filters.

        Metadata filters limit which stored statistics are requested. Cached
        episode/save counts may be stale, so numeric thresholds are verified
        against fresh source data rather than permanently hiding growing films.
        Reading this scope never walks the local library or
        substitutes discovery/creation times for a confirmed release date.
        """
        wanted = [kind for kind in (DEFAULT_TYPES if content_types is None else content_types)
                  if kind in CONTENT_LABELS]
        if day_from > day_to or not wanted:
            return []
        bounds = (_utc(day_from), _utc(day_to + timedelta(days=1)))
        where = ["s.visible_at >= ?", "s.visible_at < ?",
                 "s.content_type IN (" + ",".join("?" for _ in wanted) + ")"]
        params = [*bounds, *wanted]
        _search_conditions(where, params, query, genre, excluded_genres)
        with closing(sqlite3.connect(self.db_path.resolve().as_uri() + "?mode=ro",
                                     uri=True, timeout=30)) as db:
            db.create_function("hg_genres_overlap", 2, _genres_overlap)
            rows = db.execute(
                "SELECT s.series_id FROM series s WHERE " + " AND ".join(where)
                + " ORDER BY s.visible_at,s.series_id", params).fetchall()
        return [row[0] for row in rows]

    def scan_filter_cache(self, day_from: date, day_to: date, *, content_types=None) -> dict:
        """Reuse observed genre exclusions when a source card omits those tags."""
        wanted = [kind for kind in (DEFAULT_TYPES if content_types is None else content_types)
                  if kind in CONTENT_LABELS]
        if day_from > day_to or not wanted:
            return {}
        with closing(sqlite3.connect(self.db_path.resolve().as_uri() + "?mode=ro",
                                     uri=True, timeout=30)) as db:
            rows = db.execute(
                "SELECT series_id,title,tags_json FROM series WHERE visible_at >= ? AND visible_at < ? "
                "AND content_type IN (" + ",".join("?" for _ in wanted) + ")",
                (_utc(day_from), _utc(day_to + timedelta(days=1)), *wanted)).fetchall()
        return {sid: {"title": title, "tags": list(_json_genres(tags))} for sid, title, tags in rows}

    @staticmethod
    def _valid_filter_facts(values) -> dict:
        """Short-lived genre evidence only; never an interaction-statistics cache."""
        if not isinstance(values, dict):
            return {}
        now = datetime.now(timezone.utc)
        valid = {}
        for sid, value in values.items():
            if (not isinstance(sid, str) or not re.fullmatch(r"[0-9]{1,30}", sid)
                    or not isinstance(value, dict) or not isinstance(value.get("content_type"), str)
                    or value.get("content_type") not in CONTENT_LABELS):
                continue
            signature, tags = value.get("preview_signature"), value.get("tags")
            if (not isinstance(signature, str) or not 1 <= len(signature) <= 1024
                    or not isinstance(tags, list) or len(tags) > 100
                    or any(not isinstance(tag, str) or len(tag) > 300 for tag in tags)):
                continue
            try:
                observed = datetime.fromisoformat(value.get("observed_at") or "")
                if observed.tzinfo is None or not timedelta(0) <= now - observed < FILTER_FACT_TTL:
                    continue
            except (TypeError, ValueError, OverflowError):
                continue
            visible = _release_time({"visible_at": value.get("visible_at")})
            if visible is None:
                continue
            valid[sid] = {"tags": atomic_genres(tags), "preview_signature": signature,
                          "content_type": value["content_type"], "visible_at": visible,
                          "observed_at": observed.astimezone(timezone.utc).isoformat()}
        ordered = sorted(valid, key=lambda sid: valid[sid]["observed_at"], reverse=True)
        return {sid: valid[sid] for sid in ordered[:FILTER_FACT_LIMIT]}

    def filter_facts(self) -> dict:
        return self._valid_filter_facts(self.get_meta("app_filter_facts", {}))

    def cache_filter_facts(self, values) -> None:
        """Keep rejected previews out of series while avoiding repeated detail calls."""
        previous = self.get_meta("app_filter_facts", {})
        merged = self._valid_filter_facts(previous)
        for sid, fact in self._valid_filter_facts(values).items():
            if sid not in merged or fact["observed_at"] > merged[sid]["observed_at"]:
                merged[sid] = fact
        merged = self._valid_filter_facts(merged)
        if merged != previous:
            self.set_meta("app_filter_facts", merged)

    def tracking_refresh_ids(self, now=None, content_types=None, excluded_genres=()) -> list[str]:
        """Eligible titles inside exact first48h; never gate on stale counts."""
        stamp = observation_timestamp(now)
        wanted = [kind for kind in (DEFAULT_TYPES if content_types is None else content_types)
                  if kind in CONTENT_LABELS]
        if not wanted:
            return []
        where = ["e.series_id IS NULL", "s.content_type IN (" + ",".join("?" for _ in wanted) + ")",
                 "julianday(s.visible_at) BETWEEN julianday(?)-2 AND julianday(?)",
                 "NOT (s.width IS NOT NULL AND s.height IS NOT NULL AND s.height >= s.width)"]
        params = [*wanted, stamp, stamp]
        _search_conditions(where, params, "", "", excluded_genres)
        with self._connection() as db:
            rows = db.execute(
                "SELECT s.series_id FROM series s LEFT JOIN excluded e USING(series_id) WHERE "
                + " AND ".join(where) + " ORDER BY s.visible_at,s.series_id", params).fetchall()
        return [row[0] for row in rows]

    def confirmed_premiere_dates(self) -> dict[str, str]:
        """Reuse source premiere dates without scanning the local movie library.

        Missing dates stay missing: creation IDs, first-found times and badges
        are not evidence of when a movie premiered.
        """
        dates = self._valid_premiere_dates(self.get_meta("app_premiere_dates", {}))
        with self._connection() as db:
            rows = db.execute("SELECT series_id,visible_at FROM series WHERE visible_at IS NOT NULL").fetchall()
        dates.update(self._valid_premiere_dates({row["series_id"]: row["visible_at"] for row in rows}))
        return dates

    @staticmethod
    def _valid_premiere_dates(values) -> dict[str, str]:
        if not isinstance(values, dict):
            return {}
        dates = {}
        for sid, value in values.items():
            if not isinstance(sid, str) or not re.fullmatch(r"[0-9]{1,30}", sid):
                continue
            when = _release_time({"visible_at": value})
            if when is not None:
                dates[sid] = when
        return dates

    def cache_premiere_dates(self, values) -> None:
        """Keep confirmed dates of feed candidates outside today's result set."""
        dates = self._valid_premiere_dates(values)
        if not dates:
            return
        previous = self._valid_premiere_dates(self.get_meta("app_premiere_dates", {}))
        merged = {**previous, **dates}
        if merged != previous:
            self.set_meta("app_premiere_dates", merged)

    def save_hg(self, items: list[dict]) -> int:
        """Store titles read from the HG app; returns how many landscape titles were new."""
        return self.save_source(items, source="hg")

    def save_app(self, items: list[dict]) -> int:
        """Store direct app rows, correcting known premiere dates when valid."""
        return self.save_source(items, source="official-app")

    def save_source(self, items: list[dict], *, source: str) -> int:
        if source not in {"hg", "official-app"}:
            raise ValueError("Nguồn phim không được hỗ trợ.")
        if not items:
            return 0
        authoritative = source == "official-app"
        timestamp = _now()
        portraits = [item for item in items if item.get("portrait")]
        rows = [item for item in items if not item.get("portrait") and item.get("content_type") in CONTENT_LABELS]
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            known = {row[0] for row in db.execute("SELECT series_id FROM series")}
            db.executemany("INSERT OR IGNORE INTO excluded(series_id, reason, title, excluded_at) "
                           "VALUES (?, 'portrait', ?, ?)",
                           [(item["series_id"], item["title"], timestamp) for item in portraits])
            db.executemany(
                "INSERT INTO series(series_id,content_type,title,tags_json,cover_url,intro,episode_count,created_at,"
                "visible_at,score,collects,plays,likes,heat,rating_count,width,height,badge,first_found,last_seen,source,episode_updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(series_id) DO UPDATE SET "
                "content_type=CASE WHEN ? THEN excluded.content_type ELSE series.content_type END,"
                "visible_at=CASE WHEN ? THEN COALESCE(excluded.visible_at,series.visible_at) "
                "ELSE COALESCE(series.visible_at,excluded.visible_at) END,"
                "width=COALESCE(excluded.width, series.width),height=COALESCE(excluded.height, series.height),"
                "episode_updated_at=CASE WHEN excluded.episode_count>COALESCE(series.episode_count,0) "
                "THEN excluded.last_seen ELSE series.episode_updated_at END,"
                "episode_count=COALESCE(excluded.episode_count, series.episode_count),"
                "score=COALESCE(excluded.score, series.score),collects=COALESCE(excluded.collects, series.collects),"
                "plays=COALESCE(excluded.plays, series.plays),likes=COALESCE(excluded.likes, series.likes),"
                "heat=COALESCE(excluded.heat, series.heat),rating_count=COALESCE(excluded.rating_count, series.rating_count),"
                "last_seen=excluded.last_seen,"
                "badge=COALESCE(NULLIF(excluded.badge,''), series.badge),"
                "cover_url=CASE WHEN series.cover_url='' THEN excluded.cover_url ELSE series.cover_url END,"
                "intro=CASE WHEN series.intro='' THEN excluded.intro ELSE series.intro END,"
                "tags_json=CASE WHEN series.tags_json='[]' THEN excluded.tags_json ELSE series.tags_json END,"
                "source=CASE WHEN excluded.source='official-app' THEN 'official-app' "
                "WHEN series.source='web' THEN 'web+hg' ELSE series.source END",
                [(item["series_id"], item["content_type"], item["title"], json.dumps(item.get("tags", []), ensure_ascii=False),
                  item.get("cover_url", ""), item.get("intro", ""), _positive_count(item.get("episode_count")),
                  (series_created_at(item["series_id"]).isoformat(timespec="seconds")
                   if series_created_at(item["series_id"]) else None),
                  _release_time(item), item.get("score"), item.get("collects"), item.get("plays"),
                  item.get("likes"), item.get("heat"), item.get("rating_count"), item.get("width"), item.get("height"),
                  item.get("badge") or "", timestamp, timestamp, source, timestamp,
                  bool(item.get("type_sure", True)), authoritative)
                 for item in rows])
        return len({item["series_id"] for item in rows} - known)

    def save_app_updates(self, updates: list[dict]) -> int:
        """Merge partial detail refreshes only into known titles; preserve local decisions."""
        merged = []
        with self._connection() as db:
            for update in updates:
                if not isinstance(update, dict) or not isinstance(update.get("series_id"), str):
                    continue
                previous = db.execute("SELECT * FROM series WHERE series_id=?", (update["series_id"],)).fetchone()
                if previous is None:
                    continue
                item = dict(previous)
                item["tags"] = json.loads(item.pop("tags_json") or "[]")
                for name in ("episode_count", "first_visible_time", "visible_at", "score", "collects", "plays",
                             "likes", "heat", "rating_count",
                             "title", "cover_url", "intro", "tags"):
                    if name in update and update[name] is not None:
                        item[name] = update[name]
                item["type_sure"] = False
                merged.append(item)
        self.save_app(merged)
        return len(merged)

    def local_refresh_ids(self) -> list[str]:
        """Known same-season local titles needing a fresh source episode count."""
        return [row["series_id"] for row in self._rows([], []) if row["on_local"]]

    def record_metric_observations(self, items, *, source: str = "official-app", observed_at=None,
                                   observation_times=None) -> int:
        """Record newly returned raw metrics, never the COALESCE-merged series row.

        Each SID may supply its actual measurement time; observed_at is the
        fallback for older callers. Retrying a measurement merges only non-null
        fields at that exact timestamp; a later reading with missing collects
        keeps collects NULL. All timestamps are validated before one transaction.
        Returns the number of known SIDs written, including idempotent upserts.
        """
        if source not in SOURCES:
            raise ValueError("Nguồn chỉ số không được hỗ trợ.")
        if observation_times is None:
            observation_times = {}
        if not isinstance(observation_times, Mapping):
            raise ValueError("Thời điểm đo phải được gắn theo mã phim.")
        fallback_stamp = observation_timestamp(observed_at)
        when = parse_timestamp(fallback_stamp)
        now = datetime.now(timezone.utc)
        if when > now + timedelta(minutes=1):
            raise ValueError("Thời điểm ghi chỉ số nằm trong tương lai.")
        cutoff = observation_timestamp(now - RETENTION)
        merged = {}
        stamps = {}
        for item in items or ():
            if not isinstance(item, dict) or not valid_sid(item.get("series_id")):
                continue
            values = metric_values(item)
            if not any(value is not None for value in values.values()):
                continue
            sid = item["series_id"]
            if sid not in stamps:
                stamp = fallback_stamp
                if sid in observation_times:
                    measured = parse_timestamp(observation_times[sid])
                    if measured is None or measured > now + timedelta(minutes=1):
                        raise ValueError("Thời điểm đo chỉ số không hợp lệ hoặc nằm trong tương lai.")
                    stamp = observation_timestamp(measured)
                stamps[sid] = stamp
            previous = merged.setdefault(sid, {})
            previous.update({key: value for key, value in values.items() if value is not None})
        count = 0
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            # Launch observations remain available for historical release days.
            # Only unrelated/unknown-date old data has the 30-day retention.
            db.execute(
                "DELETE FROM metric_observations WHERE observed_at < ? AND NOT EXISTS "
                "(SELECT 1 FROM series s WHERE s.series_id=metric_observations.series_id "
                "AND julianday(metric_observations.observed_at) BETWEEN julianday(s.visible_at) "
                "AND julianday(s.visible_at)+2)", (cutoff,))
            for sid, values in merged.items():
                stamp = stamps[sid]
                cursor = db.execute(
                    "INSERT INTO metric_observations(series_id,source,observed_at,collects,plays,episode_count,score) "
                    "SELECT series_id,?,?,?,?,?,? FROM series WHERE series_id=? "
                    "AND (? >= ? OR julianday(?) BETWEEN julianday(visible_at) AND julianday(visible_at)+2) "
                    "ON CONFLICT(series_id,source,observed_at) DO UPDATE SET "
                    "collects=COALESCE(excluded.collects,metric_observations.collects),"
                    "plays=COALESCE(excluded.plays,metric_observations.plays),"
                    "episode_count=COALESCE(excluded.episode_count,metric_observations.episode_count),"
                    "score=COALESCE(excluded.score,metric_observations.score)",
                    (source, stamp, values.get("collects"), values.get("plays"),
                     values.get("episode_count"), values.get("score"), sid, stamp, cutoff, stamp))
                count += cursor.rowcount
        return count

    def recommendation_backfill_pending(self, day_from: date, day_to: date, content_types=None) -> bool:
        """Whether the bounded score pass has more saved readings to process."""
        kinds = sorted({kind for kind in (content_types if content_types is not None else DEFAULT_TYPES)
                        if kind in CONTENT_LABELS})
        if day_from > day_to or not kinds:
            return False
        context = json.dumps([SCORE_FORMULA_VERSION, _utc(day_from),
                              _utc(day_to+timedelta(days=1)), kinds], separators=(",", ":"))
        with self._connection() as db:
            row = db.execute("SELECT pending_epochs FROM recommendation_point_contexts WHERE context_key=?",
                             (context,)).fetchone()
        try:
            return bool(row and json.loads(row[0]))
        except (ValueError, TypeError):
            return False

    def recommendation_rows(self, day_from: date, day_to: date, content_types=None, query: str = "",
                            genre: str = "", excluded_genres=(), over_80_episodes: bool = False,
                            over_100_collects: bool = False, list_keys=(), limit: int | None = 20) -> list[dict]:
        """Recommend only confirmed releases in the selected inclusive day range.

        Selected ranking boards provide context for those SIDs, not additional
        candidates outside the dates. No history is synthesized from old totals.
        Each score uses only that film's measured saves and age in minutes.
        Search, genre, exclusion and count filters only select displayed rows.
        ``limit=None`` returns the complete filtered table in the same order as
        the default Top20 prefix, without truncating large daily lists.
        """
        if day_from > day_to:
            return []
        # Keep the saved measurement context stable across presentation filters.
        # A search or hidden genre must never change a film's measured score.
        wanted_types = sorted({kind for kind in (content_types if content_types is not None else DEFAULT_TYPES) if kind in CONTENT_LABELS})
        if not wanted_types:
            return []
        where = ["e.series_id IS NULL", "s.content_type IN (" + ",".join("?" for _ in wanted_types) + ")",
                 "s.visible_at >= ?", "s.visible_at < ?"]
        params = [*wanted_types, _utc(day_from), _utc(day_to+timedelta(days=1))]
        _search_conditions(where, params, query, genre, excluded_genres, over_80_episodes, over_100_collects)
        with self._connection() as db:
            display_ids = {item[0] for item in db.execute(
                "SELECT s.series_id FROM series s LEFT JOIN excluded e USING(series_id) WHERE "
                + " AND ".join(where), params)}
        if not display_ids:
            return []
        rows = self.list_titles(day_from, day_to, wanted_types, only_excluded=None)
        rows = [row for row in rows if row.get("excluded_reason") != "portrait"
                and not (row.get("width") is not None and row.get("height") is not None
                         and row["height"] >= row["width"])]
        if not rows:
            return []
        now = datetime.now(timezone.utc)
        sids = [row["series_id"] for row in rows]
        wanted = set(sids)
        observations = {}
        ranks = {}
        context_key = json.dumps([SCORE_FORMULA_VERSION, _utc(day_from),
                                  _utc(day_to+timedelta(days=1)), wanted_types], separators=(",", ":"))
        saved_points = {}
        context_state = None
        keys = list(dict.fromkeys(key for key in (list_keys or ()) if isinstance(key, str) and key))
        from hongguo_hg_bridge import RANKS
        from hongguo_labels import rank_label
        with self._connection() as db:
            db.execute("BEGIN")
            for item in db.execute("SELECT series_id,payload FROM recommendation_points WHERE context_key=?", (context_key,)):
                try:
                    payload = json.loads(item["payload"])
                    if isinstance(payload,dict): saved_points[item["series_id"]] = payload
                except (ValueError,TypeError):
                    pass
            context_state = db.execute("SELECT signature,pending_epochs FROM recommendation_point_contexts WHERE context_key=?", (context_key,)).fetchone()
            known_titles = ([item[0] for item in db.execute("SELECT title FROM series")]
                            if any(re.search(r"[2-9]\s*$", row["title"]) for row in rows) else [])
            # Read actual launch observations so a missing/partial newest scan
            # can recover the last qualified saved point, including cold upgrades.
            for start in range(0, len(sids), 400):
                batch = sids[start:start + 400]
                marks = ",".join("?" for _ in batch)
                raw = db.execute(
                    "SELECT m.* FROM metric_observations m JOIN series s USING(series_id) "
                    f"WHERE m.series_id IN ({marks}) AND julianday(m.observed_at) BETWEEN julianday(s.visible_at) "
                    "AND MIN(julianday(?),julianday(s.visible_at)+2)",
                    [*batch, observation_timestamp(now)]).fetchall()
                for item in raw:
                    value = dict(item)
                    observations[(value["series_id"], value["source"], value["observed_at"])] = value
            for key in keys:
                snaps = [item[0] for item in db.execute(
                    "SELECT DISTINCT snapshot_at FROM hg_rank WHERE list_key=? ORDER BY snapshot_at DESC LIMIT 400", (key,))]
                valid = [(stamp, parse_timestamp(stamp)) for stamp in snaps]
                valid = [(stamp, when) for stamp, when in valid if when is not None and when <= now]
                if not valid:
                    continue
                latest_stamp, latest_when = valid[0]
                previous = next(((stamp, when) for stamp, when in valid[1:]
                                 if MIN_SAMPLE_GAP <= latest_when - when <= TREND_WINDOW), None)
                old = ({item["series_id"]: item["position"] for item in db.execute(
                    "SELECT series_id,position FROM hg_rank WHERE list_key=? AND snapshot_at=?", (key, previous[0]))}
                       if previous else {})
                for item in db.execute("SELECT series_id,position FROM hg_rank WHERE list_key=? "
                                       "AND snapshot_at=? AND position BETWEEN 1 AND 50", (key, latest_stamp)):
                    if item["series_id"] in wanted:
                        ranks.setdefault(item["series_id"], []).append({
                            "list_key": key, "list_label": rank_label(RANKS[key][3]) if key in RANKS else key,
                            "position": item["position"], "snapshot_at": latest_stamp,
                            "previous_position": old.get(item["series_id"]),
                            "previous_snapshot_at": previous[0] if previous else None})
        records = list(observations.values())
        cache_key = (context_key, hashlib.sha256(json.dumps(
            [rows, records, ranks, sorted(known_titles)], ensure_ascii=False,
            sort_keys=True, default=str, separators=(",", ":")).encode()).hexdigest())
        with self._score_cache_lock:
            evaluation_cache = dict(self._score_epoch_cache.get(cache_key, {}))
        evaluated = evaluate_score_updates(rows, records, ranks=ranks, now=now, limit=None,
                                            known_titles=known_titles, _evaluation_cache=evaluation_cache)
        # A view may materialize historical qualified points, never new raw
        # observations. Identical source epochs cannot be rewritten on repaint.
        signature = hashlib.sha256(json.dumps([
            sorted((r["series_id"],r.get("title"),r.get("content_type"),r.get("visible_at")) for r in rows),
            sorted((r["series_id"],r["source"],r["observed_at"],r.get("collects"),r.get("plays"),r.get("episode_count"),r.get("score")) for r in records),
            sorted(known_titles)
        ],ensure_ascii=False,separators=(",", ":")).encode()).hexdigest()
        owners = None
        if context_state and context_state["signature"] == signature:
            try:
                pending = [stamp for value in json.loads(context_state["pending_epochs"]) if (stamp := parse_timestamp(value)) is not None]
            except (ValueError,TypeError):
                pending = None
        else:
            pending = None
        if pending is None or pending:
            owners = score_backfill_epochs(rows,records,now=now,existing=saved_points,
                                          known_titles=known_titles,with_owners=True)
            if pending is None:
                pending = sorted(owners,reverse=True)
        updates = {}
        started = time.monotonic()
        processed = 0
        evaluations = 0
        for anchor in pending:
            if not any(parse_timestamp(updates.get(sid,saved_points.get(sid,{})).get("score_current_at")) is None
                       or anchor > parse_timestamp(updates.get(sid,saved_points.get(sid,{}))["score_current_at"])
                       for sid in owners.get(anchor,())):
                processed += 1
                continue
            if evaluations >= 12 or (evaluations and time.monotonic()-started > 5):
                break
            points = evaluate_score_updates(rows,records,now=anchor,ranks=ranks,known_titles=known_titles,
                                             limit=None,_evaluation_cache=evaluation_cache)
            for point in points:
                sid, value = point["series_id"], point.get("recommendation_score")
                stamp = parse_timestamp(point.get("score_current_at"))
                measured = parse_timestamp(point.get("score_observed_at"))
                prior = updates.get(sid,saved_points.get(sid,{}))
                prior_at = parse_timestamp(prior.get("score_current_at"))
                if (type(value) in (int,float) and math.isfinite(value) and stamp == anchor == measured
                        and (prior_at is None or anchor > prior_at)):
                    updates[sid] = score_point_payload(point)
            processed += 1
            evaluations += 1
        remaining = pending[processed:]
        if updates or not context_state or context_state["signature"] != signature or processed:
            with self._connection() as db:
                db.execute("BEGIN IMMEDIATE")
                for sid, point in updates.items():
                    db.execute("INSERT INTO recommendation_points(context_key,series_id,as_of,payload) VALUES (?,?,?,?) "
                               "ON CONFLICT(context_key,series_id) DO UPDATE SET as_of=excluded.as_of,payload=excluded.payload "
                               "WHERE excluded.as_of > recommendation_points.as_of",
                               (context_key,sid,point["score_current_at"],json.dumps(point,ensure_ascii=False,separators=(",", ":"),allow_nan=False)))
                db.execute("INSERT INTO recommendation_point_contexts VALUES (?,?,?) ON CONFLICT(context_key) DO UPDATE "
                           "SET signature=excluded.signature,pending_epochs=excluded.pending_epochs",
                           (context_key,signature,json.dumps([observation_timestamp(at) for at in remaining])))
                # A concurrent newer scan can win; never return an older write.
                saved_points = {item["series_id"]:json.loads(item["payload"]) for item in db.execute(
                    "SELECT series_id,payload FROM recommendation_points WHERE context_key=?",(context_key,))}
        latest_attempts = {}
        for item in records:
            at = parse_timestamp(item["observed_at"])
            if at is not None:
                latest_attempts[item["series_id"]] = max(at,latest_attempts.get(item["series_id"],at))
        evaluated = [retain_score_point(row,saved_points.get(row["series_id"],{}),now=now,
                     latest_attempt=latest_attempts.get(row["series_id"])) for row in evaluated]
        with self._score_cache_lock:
            self._score_epoch_cache[cache_key] = {at: evaluation_cache[at]
                for at in sorted(evaluation_cache, reverse=True)[:2]}
            # One active view plus one recently visited date/type context.
            while len(self._score_epoch_cache) > 2:
                del self._score_epoch_cache[next(iter(self._score_epoch_cache))]
        evaluated.sort(key=lambda row:(row["recommendation_score"] is None,
                       -row["recommendation_score"] if row["recommendation_score"] is not None else 0,
                       -row["score_rate"] if row["score_rate"] is not None else float("inf"),row["series_id"]))
        displayed = [row for row in evaluated if row["series_id"] in display_ids]
        bounded = len(displayed) if limit is None else max(0, int(limit))
        for order, row in enumerate(displayed[:bounded], 1):
            row["recommendation_order"] = order
        return displayed[:bounded]

    def save_ranks(self, ranks: dict[str, list[dict]]) -> None:
        """One snapshot per ranking; positions count every title, portrait ones included."""
        ranks = {key: rows for key, rows in (ranks or {}).items() if rows}
        if not ranks:
            return
        timestamp = _now()
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            for list_key, rows in ranks.items():
                db.executemany("INSERT INTO hg_rank(snapshot_at, list_key, position, series_id) VALUES (?,?,?,?)",
                               [(timestamp, list_key, position, row["series_id"])
                                for position, row in enumerate(rows, 1)])
            # Two weeks of snapshots is enough for the day-to-day change.
            cutoff = (datetime.now(timezone.utc) - timedelta(days=14)).isoformat(timespec="seconds")
            db.execute("DELETE FROM hg_rank WHERE snapshot_at < ?", (cutoff,))
        status = self.get_meta("rank_status", {}) or {}
        status.update({key: timestamp for key in ranks})
        self.set_meta("rank_status", status)

    def ranks_due(self, list_keys) -> bool:
        status = self.get_meta("rank_status", {}) or {}
        if any(key not in status for key in list_keys):
            return True
        oldest = min(datetime.fromisoformat(status[key]) for key in list_keys)
        return datetime.now(timezone.utc) - oldest >= timedelta(hours=RANK_REFRESH_HOURS)

    def rank_time(self, list_key: str) -> str | None:
        return (self.get_meta("rank_status", {}) or {}).get(list_key)

    # seen new seasons -----------------------------------------------------
    def mark_seen(self, series_ids) -> int:
        with self._connection() as db:
            before = db.total_changes
            db.executemany("INSERT INTO seen(series_id, seen_at, episode_count) "
                           "SELECT series_id, ?, episode_count FROM series WHERE series_id=? "
                           "ON CONFLICT(series_id) DO UPDATE SET seen_at=excluded.seen_at,episode_count=excluded.episode_count",
                           [(_now(), sid) for sid in series_ids])
            return db.total_changes - before

    def unmark_seen(self, series_ids) -> int:
        with self._connection() as db:
            before = db.total_changes
            db.executemany("DELETE FROM seen WHERE series_id=?", [(sid,) for sid in series_ids])
            return db.total_changes - before

    # local series -------------------------------------------------------
    def local_series(self) -> dict[str, dict]:
        """Series being made on this computer.

        Read from the film folder itself (folder names and 简介.txt) when a
        library root is given, else from the monitor's saved folder list.
        Groups exact normalized families with separate inventory for every local season.
        """
        root = self.library_root() if self.library_root else None
        if root is not None and Path(root).is_dir():
            return self._local_from_folders(Path(root))
        if not self.main_db_path.is_file():
            return {}
        stamp = self.main_db_path.stat().st_mtime
        wal = self.main_db_path.with_name(self.main_db_path.name + "-wal")
        if wal.is_file():
            stamp = max(stamp, wal.stat().st_mtime)
        if self._local_cache and self._local_cache[0] == stamp and time.monotonic() - self._local_cache_at < 5:
            return self._local_cache[1]
        local: dict[str, dict] = {}
        try:
            db = sqlite3.connect(self.main_db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
            try:
                row = db.execute("SELECT value FROM meta WHERE key='watch_entries'").fetchone()
            finally:
                db.close()
            entries = json.loads(row[0]) if row else []
        except (sqlite3.Error, ValueError) as exc:
            logger.info("Daily: không đọc được danh sách bộ trên máy: %s", exc)
            entries = []
        local = self._group_local(entries)
        self._local_cache = (stamp, local)
        self._local_cache_at = time.monotonic()
        return local

    def _local_from_folders(self, root: Path) -> dict[str, dict]:
        # A finished episode changes its film folder, not the library root.
        try:
            stamp = (str(root), root.stat().st_mtime_ns, tuple(sorted(
                (path.name, path.stat().st_mtime_ns) for path in root.iterdir()
                if path.is_dir() and not path.is_symlink() and not path.name.startswith("."))))
        except OSError:
            stamp = None
        if stamp is not None and self._local_cache and self._local_cache[0] == stamp and time.monotonic() - self._local_cache_at < 5:
            return self._local_cache[1]
        from hongguo_watch import LocalLibrary
        try:
            entries = LocalLibrary(root).snapshot()
        except (OSError, ValueError) as exc:
            logger.info("Daily: không đọc được thư mục phim %s: %s", root, exc)
            entries = []
        local = self._group_local(entries)
        self._local_cache = (stamp, local)
        self._local_cache_at = time.monotonic()
        return local

    def forget_local(self) -> None:
        self._local_cache = None

    def season_tracking(self) -> dict:
        """Saved channel/download intent is independent of current disk inventory."""
        from hongguo_download_library import get_season_tracking
        try:
            self._season_tracking = get_season_tracking(self.data_dir)
            self._tracking_read_status.failed = False
            self.tracking_warning = ""
        except (OSError, ValueError, sqlite3.Error, RuntimeError) as exc:
            self._tracking_read_status.failed = True
            self.tracking_warning = "Chưa đọc được danh sách theo dõi kênh; giữ dữ liệu lần trước."
            logger.warning("Daily: không đọc được danh sách theo dõi kênh: %s", exc)
        return self._season_tracking

    @staticmethod
    def _mark_tracking(row: dict, tracking: dict, candidates=None) -> None:
        from hongguo_download_library import tracking_for_movie, tracking_blocks_movie, season_following_for_movie
        row["season_following"] = season_following_for_movie(
            tracking, row["series_id"], row["title"], folder=row.get("local_folder_path") or "")
        tracked = tracking_for_movie(tracking, row["series_id"], row["title"])
        if tracked is None and tracking_blocks_movie(tracking, row["series_id"], row["title"]):
            row["new_season"] = False
            row["update_kind"] = "more_episodes" if row["additional_episodes"] else ""
        if tracked and candidates is not None:
            tracked = tracking_for_movie(tracking, row["series_id"], row["title"],
                candidate_ids=candidates.get((tracked["family_key"], tracked["candidate_season"]), ()))
            if tracked is None:
                # A conflicting catalogue version is not a confirmed sequel,
                # even when an old local folder has the same family name.
                row["new_season"] = False
                row["update_kind"] = "more_episodes" if row["additional_episodes"] else ""
        row["tracked_season"] = tracked["season"] if tracked else None
        row["tracking_channels"] = list(tracked.get("channels", [])) if tracked else []
        row["tracking_origins"] = list(tracked.get("origins", [])) if tracked else []
        row["tracked_family"] = tracked.get("family_key") if tracked else None
        row["tracking_manual"] = "manual" in row["tracking_origins"]
        row["tracking_serial_input"] = tracked.get("manual_serial", "") if tracked else ""
        row["tracking_serial_season"] = tracked.get("manual_serial_season") if tracked else None
        row["tracking_family_number"] = tracked.get("manual_family_number") if tracked else None
        row["tracking_serial"] = ""
        if row["tracking_serial_input"]:
            if tracked["candidate_season"] == row["tracking_serial_season"]:
                row["tracking_serial"] = row["tracking_serial_input"]
            elif type(row["tracking_family_number"]) is int and row["tracking_family_number"] > 0:
                row["tracking_serial"] = f"Bộ {row['tracking_family_number']}"
        row["tracking_new_season"] = bool(tracked and tracked["candidate_season"] >
                                         max(tracked["season"], row.get("local_season") or 0))
        if tracked:
            row["season"] = tracked["candidate_season"]
            row["new_season"] = row["tracking_new_season"]
            row["update_kind"] = ("new_season" if row["new_season"] else
                                  "more_episodes" if row["additional_episodes"] else "")
        if not row["season_following"]:
            # An explicit family opt-out overrides both durable tracking and
            # the physical-folder fallback, without altering local inventory.
            row["new_season"] = row["tracking_new_season"] = False
            row["update_kind"] = ""

    @staticmethod
    def _group_local(entries) -> dict[str, dict]:
        local: dict[str, dict] = {}
        for entry in entries if isinstance(entries, list) else []:
            base = entry.get("base_title") if isinstance(entry, dict) else None
            if not base:
                continue
            season = _positive_count(entry.get("season")) or 1
            folder = entry.get("folder_name") or entry.get("title") or base
            folder_path = entry.get("folder_path")
            if not isinstance(folder_path, str) or not Path(folder_path).is_absolute():
                folder_path = None
            family = local.setdefault(base, {"season": season, "folder": folder, "seasons": {}})
            inventory = _local_inventory(entry)
            current = family["seasons"].setdefault(season, {"folder": folder, "folder_path": folder_path, "count": None,
                                                            "origin": "unknown", "numbers": set(), "metadata_count": None,
                                                            "best_count": -1})
            if inventory["count"] is not None and inventory["count"] > current["best_count"]:
                current.update(folder=folder, folder_path=folder_path, best_count=inventory["count"])
            if inventory["origin"] == "files":
                current["numbers"].update(inventory["numbers"])
            elif inventory["origin"] == "metadata":
                current["metadata_count"] = max(current["metadata_count"] or 0, inventory["count"])
            if current["numbers"] and len(current["numbers"]) >= (current["metadata_count"] or 0):
                current.update(count=len(current["numbers"]), origin="files")
            elif current["metadata_count"] is not None:
                current.update(count=current["metadata_count"], origin="metadata")
            if season >= family["season"]:
                family.update(season=season, folder=folder)
        return local

    @staticmethod
    def _mark_local(row: dict, local: dict[str, dict]) -> None:
        parsed = parse_title(row["title"])
        mine = local.get(parsed["base_title"])
        season = parsed["season"] or 1
        same = mine.get("seasons", {}).get(season) if mine else None
        row["season"] = season
        row["local_season"] = mine["season"] if mine else None
        row["local_folder"] = same["folder"] if same else mine["folder"] if mine else None
        row["local_folder_path"] = same.get("folder_path") if same else None
        row["new_season"] = bool(mine) and season > mine["season"]
        row["on_local"] = same is not None
        row["local_episode_count"] = same["count"] if same else None
        row["local_count_origin"] = same["origin"] if same else "unknown"
        remote = _positive_count(row.get("episode_count"))
        count = row["local_episode_count"]
        row["additional_episodes"] = max(0, remote - count) if remote is not None and count is not None else 0
        row["update_kind"] = "new_season" if row["new_season"] else "more_episodes" if row["additional_episodes"] else ""

    # queries ----------------------------------------------------------
    def _rows(self, where: list[str], params: list, only_excluded: bool | None = False) -> list[dict]:
        exclusion = ([] if only_excluded is None else
                     ["e.series_id IS NOT NULL" if only_excluded else "e.series_id IS NULL"])
        clauses = [*exclusion, "s.content_type IN ('comic-drama','ai-drama')", *where]
        sql = ("SELECT s.*, e.reason AS excluded_reason, v.seen_at,v.episode_count AS seen_episode_count "
               "FROM series s LEFT JOIN excluded e USING(series_id) "
               "LEFT JOIN seen v USING(series_id) WHERE "
               + " AND ".join(clauses))
        tracking = self.season_tracking()
        with self._connection() as db:
            raw = db.execute(sql, params).fetchall()
            catalogue = db.execute("SELECT series_id,title FROM series").fetchall()
        local = self.local_series()
        # Identity ambiguity is global: a view filter hiding a conflicting
        # version must never make the remaining record a confirmed sequel.
        from hongguo_download_library import tracking_for_movie
        candidates = {}
        local_candidates = {}
        for candidate in catalogue:
            parsed = parse_title(candidate["title"])
            local_candidates.setdefault((parsed["base_title"], parsed["season"] or 1), set()).add(candidate["series_id"])
            match = tracking_for_movie(tracking, candidate["series_id"], candidate["title"])
            if match:
                candidates.setdefault((match["family_key"], match["candidate_season"]), set()).add(candidate["series_id"])
        result = []
        for item in raw:
            row = dict(item)
            row["tags"] = json.loads(row.pop("tags_json") or "[]")
            visible = datetime.fromisoformat(row["visible_at"]).astimezone() if row["visible_at"] else None
            row["visible_local"] = visible
            row["visible_day"] = visible.date() if visible else None
            row["url"] = f"https://{HOST}/detail?series_id={row['series_id']}"
            seen_at = row.pop("seen_at", None)
            seen_count = row.pop("seen_episode_count", None)
            row["seen"] = bool(seen_at) and not ((_positive_count(row.get("episode_count")) or 0) > (seen_count or 0))
            self._mark_local(row, local)
            parsed = parse_title(row["title"])
            if row.get("new_season") and len(local_candidates.get((parsed["base_title"], row["season"]), ())) > 1:
                row["new_season"] = False
                row["update_kind"] = "more_episodes" if row["additional_episodes"] else ""
            self._mark_tracking(row, tracking, candidates)
            result.append(row)
        return result

    def list_titles(self, day_from: date | None = None, day_to: date | None = None, content_types=None,
                    query: str = "", include_unknown: bool = False, only_excluded: bool | None = False,
                    only_new_seasons: bool = False, include_seen: bool = False, genre: str = "",
                    excluded_genres=(), over_80_episodes: bool = False,
                    over_100_collects: bool = False) -> list[dict]:
        where, params = [], []
        if content_types:
            wanted = [t for t in content_types if t in CONTENT_LABELS]
            where.append("s.content_type IN (" + ",".join("?" for _ in wanted) + ")" if wanted else "0")
            params += wanted
        if day_from or day_to:
            bounds = []
            if day_from:
                bounds.append("s.visible_at >= ?")
                params.append(_utc(day_from))
            if day_to:
                bounds.append("s.visible_at < ?")
                params.append(_utc(day_to + timedelta(days=1)))
            where.append("((" + " AND ".join(bounds) + ")" + (" OR s.visible_at IS NULL)" if include_unknown else ")"))
        elif not include_unknown:
            where.append("s.visible_at IS NOT NULL")
        _search_conditions(where, params, query, genre, excluded_genres, over_80_episodes, over_100_collects)
        rows = self._rows(where, params, only_excluded)
        if only_new_seasons:
            rows = [row for row in rows if row["update_kind"] and (include_seen or not row["seen"])]
        return rows

    def new_seasons(self, since: datetime | None = None, *, excluded_genres=(),
                    over_80_episodes: bool = False, over_100_collects: bool = False,
                    content_types=None, query: str = "", genre: str = "",
                    day_from: date | None = None, day_to: date | None = None) -> list[dict]:
        """Updates for local or saved families, restricted to the requested scan."""
        where, params = [], []
        if content_types is not None:
            wanted = [value for value in content_types if value in CONTENT_LABELS]
            where.append("s.content_type IN (" + ",".join("?" for _ in wanted) + ")" if wanted else "0")
            params.extend(wanted)
        if day_from:
            where.append("s.visible_at >= ?")
            params.append(_utc(day_from))
        if day_to:
            where.append("s.visible_at < ?")
            params.append(_utc(day_to + timedelta(days=1)))
        if since is not None:
            where.append("(s.first_found >= ? OR s.episode_updated_at >= ?)")
            stamp = since.astimezone(timezone.utc).isoformat(timespec="seconds")
            params.extend([stamp, stamp])
        _search_conditions(where, params, query, genre, excluded_genres, over_80_episodes, over_100_collects)
        return [row for row in self._rows(where, params) if row["update_kind"] and not row["seen"]]

    def notify_season_updates(self, notifier, **scope) -> int:
        """Notify each real season once, without marking its in-app alert as read.

        Failed deliveries stay eligible. The OS lock covers the check and send
        across simultaneous GUI processes; no source request is issued here.
        """
        from hongguo_monitor import _scan_lock
        with _scan_lock(self.data_dir / "daily-season-notify.lock") as locked:
            if not locked:
                return 0
            # A failed toast must remain retryable on the next scan/restart;
            # its first_found timestamp then predates the new scan's start.
            scope.pop("since", None)
            rows = [row for row in self.new_seasons(**scope)
                    if row.get("new_season") and _positive_count(row.get("episode_count"))]
            if self.tracking_warning or getattr(self._tracking_read_status, "failed", False):
                # On a cold restart a failed preference read has no cached
                # opt-outs. Local folders may still populate the view, but
                # cannot authorize a toast until tracking is verified again.
                return 0
            with self._connection() as db:
                notified = {row[0] for row in db.execute("SELECT event_key FROM season_notifications")}
            events = {}
            for row in rows:
                family = row.get("tracked_family") or parse_title(row["title"])["base_title"]
                event_key = f"season:{family}:{row['season']}:{row['content_type']}"
                if event_key not in notified:
                    events.setdefault(event_key, {**row, "kind": "new_season", "event_key": event_key})
            if not events:
                return 0
            if notifier(list(events.values())) is False:
                return 0
            with self._connection() as db:
                db.executemany("INSERT OR IGNORE INTO season_notifications VALUES (?,?,?)",
                               [(key, row["series_id"], _now()) for key, row in events.items()])
            return len(events)

    def day_counts(self, days: int = 7, content_types=None, *, excluded_genres=(),
                   over_80_episodes: bool = False, over_100_collects: bool = False) -> list[tuple[date, int]]:
        today = datetime.now().astimezone().date()
        counts = {today - timedelta(days=n): 0 for n in range(days)}
        wanted = [t for t in (content_types or DEFAULT_TYPES) if t in CONTENT_LABELS] or ["-"]
        where = ["e.series_id IS NULL", "s.visible_at >= ?",
                 "s.content_type IN (" + ",".join("?" for _ in wanted) + ")"]
        params = [_utc(today - timedelta(days=days - 1)), *wanted]
        _search_conditions(where, params, "", "", excluded_genres, over_80_episodes, over_100_collects)
        with self._connection() as db:
            raw = db.execute(
                "SELECT s.visible_at FROM series s LEFT JOIN excluded e USING(series_id) WHERE "
                + " AND ".join(where), params).fetchall()
        for (visible,) in raw:
            day = datetime.fromisoformat(visible).astimezone().date()
            if day in counts:
                counts[day] += 1
        return sorted(counts.items(), reverse=True)

    def genre_options(self) -> list[str]:
        """Distinct raw atomic tags, including excluded rows for that view's filter."""
        with self._connection() as db:
            raw = db.execute("SELECT DISTINCT tags_json FROM series "
                             "WHERE content_type IN ('comic-drama','ai-drama')").fetchall()
        genres = {genre for row in raw for genre in _json_genres(row[0])}
        return sorted(genres, key=lambda tag: (normalize_genre_search(GENRE_NOTES.get(tag, tag)), tag))

    def rank_rows(self, list_key: str, query: str = "", genre: str = "", excluded_genres=(),
                  over_80_episodes: bool = False, over_100_collects: bool = False) -> list[dict]:
        """Top 50 source positions, then local filters; retain older snapshots intact."""
        with self._connection() as db:
            snaps = [row[0] for row in db.execute(
                "SELECT DISTINCT snapshot_at FROM hg_rank WHERE list_key=? ORDER BY snapshot_at DESC LIMIT 40",
                (list_key,))]
            if not snaps:
                return []
            latest = {row["series_id"]: row["position"] for row in db.execute(
                "SELECT series_id, position FROM hg_rank WHERE list_key=? AND snapshot_at=? AND position BETWEEN 1 AND 50",
                (list_key, snaps[0]))}
            if not latest:
                return []
            # Compare with the last snapshot of an earlier day, so several reads a day still show the daily move.
            latest_day = datetime.fromisoformat(snaps[0]).astimezone().date()
            earlier = next((snap for snap in snaps[1:]
                            if datetime.fromisoformat(snap).astimezone().date() < latest_day), None)
            previous = ({row["series_id"]: row["position"] for row in db.execute(
                "SELECT series_id, position FROM hg_rank WHERE list_key=? AND snapshot_at=?", (list_key, earlier))}
                if earlier else {})
        where = ["s.series_id IN (" + ",".join("?" for _ in latest) + ")"]
        params: list = list(latest)
        _search_conditions(where, params, query, genre, excluded_genres, over_80_episodes, over_100_collects)
        rows = self._rows(where, params)
        for row in rows:
            row["position"] = latest[row["series_id"]]
            old = previous.get(row["series_id"])
            row["rank_change"] = None if not previous else ("new" if old is None else old - row["position"])
        rows.sort(key=lambda row: row["position"])
        return rows

    def rank_badges(self, series_ids, *, top: int = 50, max_age: timedelta = RANK_BADGE_MAX_AGE,
                    now: datetime | None = None) -> dict[str, list[dict]]:
        """Where each film sits on the latest saved snapshot of every board.

        Only boards read within ``max_age`` count, so an old snapshot never
        marks a film as currently ranked. ``change`` compares with the last
        snapshot of an earlier local day, like the ranking view: positive means
        the film climbed, ``"new"`` means it was not on that board before.
        """
        wanted = {str(sid) for sid in series_ids or () if sid}
        if not wanted:
            return {}
        now = now or datetime.now(timezone.utc)
        from hongguo_hg_bridge import RANKS
        badges: dict[str, list[dict]] = {}
        with self._connection() as db:
            keys = [row[0] for row in db.execute("SELECT DISTINCT list_key FROM hg_rank")]
            for key in keys:
                snaps = [row[0] for row in db.execute(
                    "SELECT DISTINCT snapshot_at FROM hg_rank WHERE list_key=? ORDER BY snapshot_at DESC LIMIT 40",
                    (key,))]
                latest_at = parse_timestamp(snaps[0]) if snaps else None
                if latest_at is None or latest_at > now + timedelta(minutes=5) or now - latest_at > max_age:
                    continue
                latest = {row["series_id"]: row["position"] for row in db.execute(
                    "SELECT series_id, position FROM hg_rank WHERE list_key=? AND snapshot_at=? "
                    "AND position BETWEEN 1 AND ?", (key, snaps[0], top))
                    if row["series_id"] in wanted}
                if not latest:
                    continue
                latest_day = latest_at.astimezone().date()
                earlier = next((snap for snap in snaps[1:] if (when := parse_timestamp(snap)) is not None
                                and when.astimezone().date() < latest_day), None)
                previous = ({row["series_id"]: row["position"] for row in db.execute(
                    "SELECT series_id, position FROM hg_rank WHERE list_key=? AND snapshot_at=?", (key, earlier))}
                    if earlier else {})
                label = RANKS[key][3] if key in RANKS else key
                board = label.rpartition(" · ")[2]
                for sid, position in latest.items():
                    old = previous.get(sid)
                    badges.setdefault(sid, []).append({
                        "list_key": key, "label": label, "board": board, "position": position,
                        "change": None if not previous else ("new" if old is None else old - position),
                        "snapshot_at": snaps[0]})
        for items in badges.values():
            items.sort(key=lambda item: (item["position"], item["list_key"]))
        return badges
