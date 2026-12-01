"""Durable folder numbers and verified download history, independent of queue cards."""
from __future__ import annotations

from contextlib import closing, contextmanager
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
import unicodedata
import uuid

from hongguo_download_transfer import DownloadError, safe_filename
from hongguo_watch import parse_title

DEFAULT_START = 800
DATABASE = "download-library.sqlite3"
MARKER = "download-library.marker"
_CACHE = {}
_CACHE_LOCK = threading.Lock()
CHANNEL_PRESETS = ("Truong", "Cáo", "Thùy", "Phúc")
_CHANNEL_CACHE = {}
_CHANNEL_LOCK = threading.RLock()
_SEASON_CACHE = {}


class LibraryError(DownloadError):
    pass


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def folder_serial(name: str) -> str:
    """A folder prefix, never a digit occurring inside its Chinese title."""
    match = re.match(r"^(\d{1,9})(?:\.(\d{1,3}))?(?:-(\d{1,6}))?(?:[.\s_]+|(?=[\u3400-\u9fff]))", name)
    if not match or int(match[1]) < 1:
        return ""
    main = str(int(match[1]))
    season = "." + str(int(match[2])) if match[2] and int(match[2]) > 0 else ""
    repeat = "-" + str(int(match[3])) if match[3] and int(match[3]) > 1 else ""
    return main + season + repeat


def _utf16_prefix(value: str, units: int) -> str:
    """Keep complete Unicode characters within a Windows component budget."""
    result = []
    used = 0
    for character in value:
        point = ord(character)
        # Lone JSON surrogates cannot be represented as a Windows filename.
        if 0xD800 <= point <= 0xDFFF:
            character, point = "_", ord("_")
        size = 2 if point > 0xFFFF else 1
        if used + size > units:
            break
        result.append(character)
        used += size
    return "".join(result).rstrip(" .")


def download_folder_name(serial: str, title: str, channel: str = "") -> str:
    """Name a new run; preserve its number and sanitized channel suffix.

    The Windows filename limit counts UTF-16 code units, not Python characters.
    Labeled names use at most 180 units for UNC/sidecar headroom, retaining the
    serial plus a bounded channel suffix and at least 32 units for the title.
    Unlabeled names retain the existing format within the Windows 255-unit
    ceiling. The full channel is retained in the DB. Existing reserved paths
    never use this formatter again when their label changes.
    """
    if not isinstance(serial, str) or not re.fullmatch(r"[1-9]\d{0,8}\.[1-9]\d{0,8}(?:-[1-9]\d{0,8})?", serial):
        raise LibraryError("Số thư mục phim không hợp lệ.")
    if not isinstance(channel, str):
        raise LibraryError("Tên kênh chưa hợp lệ.")
    prefix = serial + " "
    suffix = ""
    limit = 255
    if channel.strip():
        limit = 180
        label_budget = limit - len(prefix) - 3 - 32
        label = _utf16_prefix(safe_filename(channel, fallback="kenh", max_length=100), label_budget)
        suffix = " - " + label
    budget = limit - len(prefix.encode("utf-16-le")) // 2 - len(suffix.encode("utf-16-le")) // 2
    name = _utf16_prefix(safe_filename(title), budget)
    return prefix + (name or "_") + suffix


def _series(series):
    sid, title = str(series.series_id), str(series.title).strip()
    episodes = list(series.episodes)
    ids = [str(e.video_id) for e in episodes]
    if (not re.fullmatch(r"\d{8,24}", sid) or not title or not episodes
            or len(episodes) != series.episode_count or len(set(ids)) != len(ids)
            or [e.number for e in episodes] != list(range(1, len(episodes)+1))):
        raise LibraryError("Thông tin phim chưa hợp lệ để cấp số và lưu lịch sử.")
    parsed = parse_title(title)
    return sid, title, parsed["base_title"], parsed["season"] or 1, ids


def _canonical(path):
    return os.path.normcase(str(Path(path).expanduser().resolve()))


def _family_aliases(db):
    """Read audited, one-hop aliases only for a unique canonical family.

    An independently allocated alias family or duplicate canonical family is
    ambiguous. Never pick the largest number or collapse those identities.
    Older databases can still be read before their additive schema upgrade.
    """
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='family_aliases'").fetchone():
        return {}
    counts = dict(db.execute("SELECT family_key,COUNT(*) FROM families GROUP BY family_key"))
    return {alias: canonical for alias, canonical in db.execute("SELECT alias_key,family_key FROM family_aliases")
            if isinstance(alias, str) and isinstance(canonical, str) and alias and canonical
            and alias != canonical and not counts.get(alias) and counts.get(canonical) == 1
            and parse_title(alias)["normalized_title"] == alias
            and parse_title(canonical)["normalized_title"] == canonical}


def _known_title_identity(title, key, season, has_family, aliases=None):
    """Infer a season only from an exact known base or explicitly audited alias."""
    aliases = aliases or {}
    parsed_title = parse_title(title)
    title = parsed_title["title"]  # NFKC, including fullwidth terminal digits.

    def known_base(value):
        canonical = aliases.get(value, value)
        return canonical if has_family(canonical) else None

    fallback = (known_base(key) or key, season)
    if parsed_title["season"] is not None:
        return fallback
    matches = set()
    for marker in re.finditer(r"第\s*[0-9零〇一二两三四五六七八九十百]+\s*季", title):
        parsed = parse_title(title[:marker.end()])
        base = known_base(parsed["base_title"])
        if parsed["season"] and base:
            matches.add((base, parsed["season"]))
    paired = re.fullmatch(r"(.+?)([2-9])", title.rstrip(" .,!?:;。…、"))
    if paired and not paired[1].rstrip()[-1].isdigit():
        base = parse_title(paired[1])["normalized_title"]
        substantial = len(re.findall(r"[\u3400-\u9fff]", base)) >= 6 or sum(c.isalnum() for c in base) >= 12
        canonical = known_base(base)
        if substantial and canonical:
            matches.add((canonical, int(paired[2])))
    return next(iter(matches)) if len(matches) == 1 else fallback


def _known_season(db, title, key, season):
    return _known_title_identity(title, key, season,
        lambda base: db.execute("SELECT 1 FROM families WHERE family_key=?", (base,)).fetchone(),
        _family_aliases(db))


class DownloadMarks(dict):
    """SID history plus a local-only index for movies first seen in a future scan."""
    def __init__(self, values=(), *, local_index=None, family_aliases=None):
        super().__init__(values)
        self.local_index = local_index or {}
        self.family_keys = frozenset(key for key, season in self.local_index)
        self.family_aliases = family_aliases or {}


def _copy_marks(marks):
    return DownloadMarks({key: dict(value) for key, value in marks.items()},
        local_index={key: dict(value) for key, value in getattr(marks, "local_index", {}).items()},
        family_aliases=dict(getattr(marks, "family_aliases", {})))


def mark_for_movie(marks, series_id, title):
    """Exact downloaded ID first; otherwise a unique audited local season."""
    sid = str(series_id)
    if sid in marks:
        return marks[sid]
    index = getattr(marks, "local_index", {})
    if not index or not title:
        return None
    parsed = parse_title(title)
    key, season = _known_title_identity(title, parsed["base_title"], parsed["season"] or 1,
                                       lambda base: base in marks.family_keys, marks.family_aliases)
    mark = index.get((key, season))
    if mark and (not mark.get("known_series_ids") or sid in mark["known_series_ids"]):
        return dict(mark)
    return None


class DownloadLibrary:
    def __init__(self, data_dir, *, start_number=DEFAULT_START):
        self.data_dir = Path(data_dir).resolve()
        self.path, self.marker = self.data_dir / DATABASE, self.data_dir / MARKER
        if type(start_number) is not int or not 1 <= start_number <= 999_999_999:
            raise ValueError("Invalid starting number")
        self.data_dir.mkdir(parents=True, exist_ok=True)
        if self.marker.exists() and not self.path.exists():
            raise LibraryError("DB đánh số phim bị thiếu. Hãy khôi phục bản sao lưu; app không cấp lại số từ đầu.")
        if self.path.is_symlink() or self.marker.is_symlink():
            raise LibraryError("DB đánh số phim không được là đường dẫn liên kết.")
        try:
            with closing(sqlite3.connect(self.path, timeout=15)) as db, db:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("BEGIN IMMEDIATE")
                tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if tables and "library_meta" not in tables:
                    raise LibraryError("DB đánh số phim không đúng cấu trúc; dữ liệu cũ được giữ nguyên.")
                for sql in (
                    "CREATE TABLE IF NOT EXISTS library_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL)",
                    "CREATE TABLE IF NOT EXISTS families(id TEXT PRIMARY KEY,number INTEGER NOT NULL,family_key TEXT NOT NULL,UNIQUE(number,family_key))",
                    "CREATE TABLE IF NOT EXISTS family_aliases(alias_key TEXT PRIMARY KEY,family_key TEXT NOT NULL)",
                    "CREATE TABLE IF NOT EXISTS series(series_id TEXT PRIMARY KEY,title TEXT NOT NULL,family_id TEXT REFERENCES families(id),season INTEGER NOT NULL,catalogue TEXT NOT NULL,UNIQUE(family_id,season))",
                    "CREATE TABLE IF NOT EXISTS runs(run_id TEXT PRIMARY KEY,series_id TEXT NOT NULL REFERENCES series(series_id),attempt INTEGER NOT NULL,serial TEXT NOT NULL,folder TEXT NOT NULL,folder_key TEXT NOT NULL UNIQUE,created_at TEXT NOT NULL,UNIQUE(series_id,attempt))",
                    "CREATE TABLE IF NOT EXISTS verified_episodes(series_id TEXT NOT NULL REFERENCES series(series_id),video_id TEXT NOT NULL,episode_number INTEGER NOT NULL,verified_at TEXT NOT NULL,PRIMARY KEY(series_id,video_id))",
                    "CREATE TABLE IF NOT EXISTS legacy_folders(folder_key TEXT PRIMARY KEY,folder TEXT NOT NULL,title TEXT NOT NULL,family_key TEXT NOT NULL,number INTEGER,season INTEGER,attempt INTEGER NOT NULL DEFAULT 1,serial TEXT NOT NULL,series_id TEXT,episode_count INTEGER,imported_at TEXT NOT NULL)",
                    "CREATE TABLE IF NOT EXISTS legacy_inventory_notes(folder_key TEXT PRIMARY KEY REFERENCES legacy_folders(folder_key) ON UPDATE CASCADE,details TEXT NOT NULL)",
                    "CREATE INDEX IF NOT EXISTS family_names ON families(family_key)",
                    "CREATE TABLE IF NOT EXISTS folder_renames(batch_id TEXT NOT NULL,old_folder TEXT NOT NULL,new_folder TEXT NOT NULL,old_serial TEXT NOT NULL,new_serial TEXT NOT NULL,applied_at TEXT NOT NULL,PRIMARY KEY(batch_id,old_folder))",
                    "CREATE TABLE IF NOT EXISTS movie_channels(scope TEXT NOT NULL,identity TEXT NOT NULL,channel TEXT NOT NULL,family_key TEXT NOT NULL,season INTEGER NOT NULL,updated_at INTEGER NOT NULL,PRIMARY KEY(scope,identity))",
                    "CREATE TABLE IF NOT EXISTS season_following(scope TEXT NOT NULL,identity TEXT NOT NULL,following INTEGER NOT NULL CHECK(following IN (0,1)),family_key TEXT NOT NULL,season INTEGER NOT NULL,updated_at INTEGER NOT NULL,PRIMARY KEY(scope,identity))",
                    "CREATE TABLE IF NOT EXISTS manual_season_watches(series_id TEXT PRIMARY KEY,title TEXT NOT NULL,family_key TEXT NOT NULL,season INTEGER NOT NULL,serial TEXT NOT NULL,updated_at INTEGER NOT NULL,family_id TEXT REFERENCES families(id))",
                    "CREATE TABLE IF NOT EXISTS channel_names(name TEXT PRIMARY KEY)",
                ):
                    db.execute(sql)
                db.execute("INSERT OR IGNORE INTO library_meta VALUES ('version','1')")
                db.execute("INSERT OR IGNORE INTO library_meta VALUES ('next_number',?)", (str(start_number),))
                db.execute("INSERT OR IGNORE INTO library_meta VALUES ('identity',?)", (uuid.uuid4().hex,))
                meta = dict(db.execute("SELECT key,value FROM library_meta"))
                if meta.get("version") != "1" or not str(meta.get("next_number", "")).isdecimal():
                    raise LibraryError("Không đọc được bộ đếm số phim; hãy khôi phục DB từ bản sao lưu.")
                if self.marker.exists() and self.marker.read_text(encoding="ascii").strip() != meta["identity"]:
                    raise LibraryError("DB đánh số phim không khớp dấu nhận dạng; chưa cấp số mới.")
                db.commit()
            try:
                with self.marker.open("x", encoding="ascii") as stream:
                    stream.write(meta["identity"])
                    stream.flush()
                    os.fsync(stream.fileno())
            except FileExistsError:
                if self.marker.read_text(encoding="ascii").strip() != meta["identity"]:
                    raise LibraryError("Dấu nhận dạng DB đánh số phim không khớp.")
        except (sqlite3.Error, OSError, UnicodeError) as exc:
            raise LibraryError("Không mở được DB đánh số phim; dữ liệu cũ được giữ nguyên, chưa cấp số mới.") from exc

    @contextmanager
    def _write(self):
        if not self.path.exists() or not self.marker.exists():
            raise LibraryError("DB đánh số phim bị thiếu; chưa cấp số mới.")
        try:
            with closing(sqlite3.connect(self.path, timeout=15)) as db, db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("BEGIN IMMEDIATE")
                identity = db.execute("SELECT value FROM library_meta WHERE key='identity'").fetchone()
                if not identity or identity[0] != self.marker.read_text(encoding="ascii").strip():
                    raise LibraryError("DB đánh số phim không khớp dấu nhận dạng.")
                yield db
                db.commit()
        except (sqlite3.Error, OSError, UnicodeError) as exc:
            raise LibraryError("Không lưu được DB số phim/lịch sử tải; kiểm tra ổ đĩa và bản sao lưu.") from exc

    def _new_family(self, db, key, base):
        number = int(db.execute("SELECT value FROM library_meta WHERE key='next_number'").fetchone()[0])
        occupied = {row[0] for row in db.execute("SELECT number FROM families")}
        if base.is_dir():
            for folder in base.iterdir():
                label = folder_serial(folder.name) if folder.is_dir() else ""
                if label:
                    occupied.add(int(label.split('.')[0].split('-')[0]))
        while number in occupied:
            number += 1
        if number > 999_999_999:
            raise LibraryError("Bộ đếm số phim đã vượt giới hạn.")
        family = uuid.uuid4().hex
        db.execute("INSERT INTO families VALUES (?,?,?)", (family, number, key))
        db.execute("UPDATE library_meta SET value=? WHERE key='next_number'", (str(number+1),))
        return family, number

    def reserve(self, series, base, *, request_id=None):
        sid, title, key, season, ids = _series(series)
        base = Path(base).expanduser().resolve()
        request_id = request_id or uuid.uuid4().hex
        if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,100}", request_id):
            raise LibraryError("Mã lượt tải không hợp lệ.")
        with self._write() as db:
            key, season = _known_season(db, title, key, season)
            previous = db.execute("SELECT * FROM runs WHERE run_id=?", (request_id,)).fetchone()
            if previous:
                if previous["series_id"] != sid or Path(previous["folder"]).parent != base:
                    raise LibraryError("Mã lượt tải đã thuộc phim hoặc thư mục khác.")
                return dict(previous)
            record = db.execute("SELECT * FROM series WHERE series_id=?", (sid,)).fetchone()
            family = record["family_id"] if record else None
            if family:
                # A title changing later does not change its assigned season.
                season = record["season"]
                assigned = db.execute("SELECT number,family_key FROM families WHERE id=?", (family,)).fetchone()
                number, key = assigned["number"], assigned["family_key"]
            else:
                legacy_identity = list(db.execute("SELECT DISTINCT f.id,f.number,f.family_key,l.season FROM legacy_folders l JOIN families f ON f.number=l.number AND f.family_key=l.family_key WHERE l.series_id=?", (sid,)))
                if len(legacy_identity) == 1:
                    candidates = legacy_identity
                    key, season = candidates[0]["family_key"], candidates[0]["season"]
                else:
                    candidates = list(db.execute("SELECT * FROM families WHERE family_key=?", (key,)))
                candidate = candidates[0] if len(candidates) == 1 else None
                occupied = db.execute("SELECT series_id FROM series WHERE family_id=? AND season=?", (candidate["id"], season)).fetchone() if candidate else True
                if candidate and not occupied:
                    occupied = db.execute("SELECT 1 FROM legacy_folders WHERE family_key=? AND number=? AND season=? AND series_id IS NOT NULL AND series_id<>? LIMIT 1",
                                          (key, candidate["number"], season, sid)).fetchone()
                if candidate and not occupied and len(legacy_identity) != 1:
                    # Explicit channel/follow choices already identify an
                    # unallocated season. A different SID for that same season
                    # is a separate identity, not a free slot in this family.
                    occupied = _channel_snapshot(db)["known"].get((key, season), set()) - {sid}
                if candidate and not occupied:
                    family, number = candidate["id"], candidate["number"]
                else:
                    family, number = self._new_family(db, key, base)
            if record:
                previous_ids = json.loads(record["catalogue"])
                if len(ids) < len(previous_ids) and previous_ids[:len(ids)] == ids:
                    ids = previous_ids
            db.execute("INSERT INTO series VALUES (?,?,?,?,?) ON CONFLICT(series_id) DO UPDATE SET title=excluded.title,family_id=excluded.family_id,season=excluded.season,catalogue=excluded.catalogue",
                       (sid, title, family, season, json.dumps(ids)))
            _bind_movie_channel(db, sid, family, key, season)
            _bind_season_following(db, sid, family, key, season)
            assigned = db.execute("SELECT channel FROM movie_channels WHERE scope='family' AND identity=?", (family,)).fetchone()
            channel = assigned[0] if assigned else ""
            highest = db.execute("SELECT MAX(attempt) FROM runs WHERE series_id=?", (sid,)).fetchone()[0] or 0
            legacy = db.execute("SELECT MAX(attempt) FROM legacy_folders WHERE family_key=? AND number=? AND season=?", (key, number, season)).fetchone()[0] or 0
            attempt = max(highest, legacy) + 1
            while True:
                serial = f"{number}.{season}" + (f"-{attempt}" if attempt > 1 else "")
                folder = base / download_folder_name(serial, title, channel)
                if folder.resolve().parent != base or folder.is_symlink() or folder.is_junction():
                    raise LibraryError("Đường dẫn thư mục được cấp không an toàn; chưa tải phim.")
                if not folder.exists() and not db.execute("SELECT 1 FROM runs WHERE folder_key=?", (_canonical(folder),)).fetchone():
                    break
                # Never adopt or overwrite a folder owned outside this run.
                attempt += 1
                if attempt > 1_000_000:
                    raise LibraryError("Không cấp được tên thư mục phim không trùng.")
            db.execute("INSERT INTO runs VALUES (?,?,?,?,?,?,?)", (request_id, sid, attempt, serial, str(folder), _canonical(folder), _now()))
            return {"run_id": request_id, "serial": serial, "folder": str(folder), "attempt": attempt}

    def record_verified(self, series, folder, numbers):
        """Caller has verified/published these exact episode IDs, not just names."""
        sid, title, key, season, ids = _series(series)
        numbers = list(numbers)
        if any(type(n) is not int or not 1 <= n <= len(ids) for n in numbers):
            raise LibraryError("Số tập đã kiểm tra không hợp lệ.")
        if not numbers:
            return
        folder = Path(folder).resolve()
        with self._write() as db:
            row = db.execute("SELECT * FROM series WHERE series_id=?", (sid,)).fetchone()
            # An older queued range finishing later cannot shrink or replace
            # the catalogue from a newer reservation. Its verified IDs still
            # enter history and are counted only against the current version.
            catalogue = ids
            if row:
                previous_ids = json.loads(row["catalogue"])
                if not (len(ids) > len(previous_ids) and ids[:len(previous_ids)] == previous_ids):
                    catalogue = previous_ids
            db.execute("INSERT INTO series VALUES (?,?,?,?,?) ON CONFLICT(series_id) DO UPDATE SET title=excluded.title,catalogue=excluded.catalogue",
                       (sid, title, row["family_id"] if row else None, row["season"] if row else season, json.dumps(catalogue)))
            run = db.execute("SELECT series_id FROM runs WHERE folder_key=?", (_canonical(folder),)).fetchone()
            if run and run[0] != sid:
                raise LibraryError("Thư mục lịch sử tải đang thuộc mã phim khác.")
            if not run:
                # Explicit existing-folder retries keep their old name.
                serial = folder_serial(folder.name)
                run_id = "legacy-" + hashlib.sha256(_canonical(folder).encode()).hexdigest()
                attempt = (db.execute("SELECT MAX(attempt) FROM runs WHERE series_id=?", (sid,)).fetchone()[0] or 0) + 1
                db.execute("INSERT INTO runs VALUES (?,?,?,?,?,?,?)", (run_id, sid, attempt, serial, str(folder), _canonical(folder), _now()))
            db.executemany("INSERT INTO verified_episodes VALUES (?,?,?,?) ON CONFLICT(series_id,video_id) DO UPDATE SET episode_number=excluded.episode_number,verified_at=excluded.verified_at",
                           [(sid, ids[n-1], n, _now()) for n in set(numbers)])

    def import_legacy(self, records):
        """Import an audited library inventory; no folder or video is modified."""
        with self._write() as db:
            for record in records:
                folder = Path(record["folder"]).resolve()
                title = record["title"]
                parsed = parse_title(title)
                key = record.get("family_key") or parsed["base_title"]
                number, season = record.get("number"), record.get("season") or parsed["season"] or 1
                if not title or (number is not None and (type(number) is not int or number < 1)):
                    raise LibraryError("Thông tin nhập thư viện chưa hợp lệ.")
                if number is not None:
                    db.execute("INSERT OR IGNORE INTO families VALUES (?,?,?)", (uuid.uuid4().hex, number, key))
                db.execute("INSERT INTO legacy_folders VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(folder_key) DO UPDATE SET folder=excluded.folder,title=excluded.title,family_key=excluded.family_key,number=excluded.number,season=excluded.season,attempt=excluded.attempt,serial=excluded.serial,series_id=excluded.series_id,episode_count=excluded.episode_count,imported_at=excluded.imported_at",
                    (_canonical(folder), str(folder), title, key, number, season, record.get("attempt") or 1,
                     record.get("serial") or folder_serial(folder.name), record.get("series_id"), record.get("episode_count"), _now()))
                db.execute("INSERT INTO legacy_inventory_notes VALUES (?,?) ON CONFLICT(folder_key) DO UPDATE SET details=excluded.details",
                           (_canonical(folder), json.dumps(record, ensure_ascii=False, default=str)))
                if number is not None:
                    family = db.execute("SELECT id FROM families WHERE number=? AND family_key=?", (number, key)).fetchone()
                    _bind_season_following(db, record.get("series_id") or "", family[0], key, season)


def library_revision(data_dir):
    root = Path(data_dir).resolve()
    result = [str(root)]
    for name in (DATABASE, DATABASE + "-wal", MARKER):
        try:
            value = (root / name).stat()
            result.append((value.st_ino, value.st_size, value.st_mtime_ns))
        except FileNotFoundError:
            result.append(None)
    return tuple(result)


def _channel_snapshot(db):
    """Build indexes once per DB revision; row rendering performs no SQL."""
    families, family_numbers, pairs, by_key = {}, {}, {}, {}
    for row in db.execute("SELECT id,number,family_key FROM families"):
        identifier, number, key = row
        families[identifier] = key
        family_numbers[identifier] = number
        pairs[number, key] = identifier
        by_key.setdefault(key, set()).add(identifier)
    identities, folders, occupied, known = {}, {}, {}, {}

    def add(sid, key, season, family_ids):
        if sid:
            known.setdefault((key, season), set()).add(sid)
            for family in family_ids:
                occupied.setdefault((family, season), set()).add(sid)
            previous = identities.get(sid)
            if previous is None:
                identities[sid] = {"key": key, "season": season, "families": set(family_ids)}
            else:
                previous["families"].update(family_ids)

    # An allocated SID is authoritative even if an older imported folder used
    # a different title/number. Folder-based lookup still resolves that folder.
    authoritative = {}
    season_series, season_legacy = [], []
    for sid, title, family, season in db.execute("SELECT series_id,title,family_id,season FROM series"):
        season_series.append({"series_id": sid, "title": title, "family_id": family, "season": season})
        key = families.get(family) or parse_title(title)["base_title"]
        add(sid, key, season, {family} if family else set())
        if family:
            authoritative[sid] = dict(identities[sid], families={family})
    for folder, key, number, season, sid, title in db.execute("SELECT folder_key,family_key,number,season,series_id,title FROM legacy_folders"):
        season_legacy.append({"folder": folder, "series_id": sid, "title": title, "season": season or 1})
        family = pairs.get((number, key))
        info = {"sid": sid or "", "key": key, "season": season or 1, "families": {family} if family else set()}
        folders[folder] = info
        add(sid, key, season or 1, info["families"])
    identities.update(authoritative)
    for folder, sid in db.execute("SELECT folder_key,series_id FROM runs"):
        if sid in identities:
            folders[folder] = dict(identities[sid], sid=sid)
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assignments = {}
    if "movie_channels" in tables:
        for scope, identity, channel, key, season, stamp in db.execute("SELECT scope,identity,channel,family_key,season,updated_at FROM movie_channels"):
            assignments[scope, identity] = {"channel": channel, "key": key, "season": season, "stamp": stamp}
            if scope == "sid" and identity not in identities:
                add(identity, key, season, set())
    following = {}
    if "season_following" in tables:
        for scope, identity, enabled, key, season, stamp in db.execute("SELECT scope,identity,following,family_key,season,updated_at FROM season_following"):
            following[scope, identity] = {"following": bool(enabled), "key": key, "season": season, "stamp": stamp}
            if scope == "sid" and identity not in identities:
                add(identity, key, season, set())
    manual_watches = {}
    if "manual_season_watches" in tables:
        for sid, title, key, season, serial, stamp, family in db.execute("SELECT series_id,title,family_key,season,serial,updated_at,family_id FROM manual_season_watches"):
            manual_watches[sid] = {"title": title, "key": key, "season": season, "serial": serial,
                                   "stamp": stamp, "family_id": family}
            if sid not in identities:
                add(sid, key, season, {family} if family in families else set())
            elif family in families and not identities[sid]["families"]:
                # An explicit manual watch may bind an unallocated SID to a
                # uniquely known family without creating a download record.
                identities[sid]["families"].add(family)
    names = [row[0] for row in db.execute("SELECT name FROM channel_names")] if "channel_names" in tables else []
    return {"families": families, "family_numbers": family_numbers, "by_key": by_key, "identities": identities,
            "folders": folders, "occupied": occupied, "known": known,
            "assignments": assignments, "names": names, "family_aliases": _family_aliases(db),
            "season_series": season_series, "season_legacy": season_legacy, "season_following": following,
            "manual_watches": manual_watches}


def _read_channels(data_dir):
    root = Path(data_dir).resolve()
    revision = library_revision(root)
    with _CHANNEL_LOCK:
        cached = _CHANNEL_CACHE.get(str(root))
        if cached and cached[0] == revision:
            return cached[1]
        path = root / DATABASE
        if not path.exists():
            if (root / MARKER).exists():
                raise LibraryError("DB nhãn kênh bị thiếu; hãy khôi phục bản sao lưu.")
            return {"families": {}, "family_numbers": {}, "by_key": {}, "identities": {}, "folders": {},
                    "occupied": {}, "known": {}, "assignments": {}, "names": [], "family_aliases": {},
                    "season_following": {}, "manual_watches": {}}
        try:
            # SQLite may create an empty WAL during the first read. Settle that
            # revision here rather than opening another connection per UI row.
            # A concurrent writer also invalidates the read, so retry a bounded
            # number of times instead of caching an older snapshot as current.
            for _ in range(3):
                revision = library_revision(root)
                with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
                    db.execute("BEGIN")
                    identity = db.execute("SELECT value FROM library_meta WHERE key='identity'").fetchone()
                    if not identity or identity[0] != (root / MARKER).read_text(encoding="ascii").strip():
                        raise LibraryError("DB nhãn kênh không khớp dấu nhận dạng.")
                    snapshot = _channel_snapshot(db)
                if library_revision(root) == revision:
                    _CHANNEL_CACHE[str(root)] = (revision, snapshot)
                    break
        except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
            raise LibraryError("Không đọc được nhãn kênh; dữ liệu cũ được giữ nguyên.") from exc
        return snapshot


def _channel_subject(snapshot, series_id="", title="", folder=""):
    sid = str(series_id or "")
    if sid and not re.fullmatch(r"\d{8,24}", sid):
        raise LibraryError("Mã phim chưa hợp lệ để lưu kênh.")
    if not isinstance(title, str) or not isinstance(folder, (str, Path)):
        raise LibraryError("Thông tin phim chưa hợp lệ để lưu kênh.")
    folder_key = ""
    if folder:
        # The common path is already canonical: avoid resolving a network folder
        # for every displayed row. Resolve aliases only on a cache miss.
        folder_key = os.path.normcase(os.path.abspath(os.path.expanduser(str(folder))))
        if folder_key not in snapshot["folders"]:
            folder_key = _canonical(folder)
        info = snapshot["folders"].get(folder_key)
        if info:
            if sid and info["sid"] and sid != info["sid"]:
                raise LibraryError("Thư mục thuộc mã phim khác; chưa đổi kênh.")
            if len(info["families"]) == 1:
                return "family", next(iter(info["families"])), info["key"], info["season"]
            sid = sid or info["sid"]
            if not title:
                title = Path(folder).name
        elif not title:
            title = Path(folder).name
    exact = snapshot["identities"].get(sid)
    if exact and len(exact["families"]) == 1:
        return "family", next(iter(exact["families"])), exact["key"], exact["season"]
    if exact:
        key, season = exact["key"], exact["season"]
    else:
        parsed = parse_title(title, folder=bool(folder))
        key, season = _known_title_identity(parsed["title"], parsed["base_title"], parsed["season"] or 1,
                                           lambda value: value in snapshot["by_key"], snapshot.get("family_aliases"))
    if not key:
        if not sid:
            raise LibraryError("Chọn phim hoặc thư mục trước khi gán kênh.")
        return "sid", sid, "", 1
    candidates = snapshot["by_key"].get(key, set())
    known = snapshot["known"].get((key, season), set())
    if len(candidates) == 1 and (not sid or not (known - {sid})) and not (not sid and len(known) > 1):
        family = next(iter(candidates))
        return "family", family, key, season
    if sid:
        return "sid", sid, key, season
    if len(candidates) > 1 or len(known) > 1:
        if folder_key:
            return "folder", folder_key, key, season
        return "ambiguous", "", key, season
    return "title", key, key, season


def _provisional_channel_rows(snapshot, key, season, sid=""):
    """Only unambiguous provisional family intent can cross to another season."""
    if len(snapshot["by_key"].get(key, set())) > 1:
        return []
    if sid and snapshot["known"].get((key, season), set()) - {sid}:
        return []
    rows = []
    for (scope, identity), row in snapshot["assignments"].items():
        if row["key"] != key or scope not in ("sid", "title"):
            continue
        if scope == "sid" and snapshot["known"].get((key, row["season"]), set()) != {identity}:
            continue
        if scope == "title" and len(snapshot["known"].get((key, row["season"]), set())) > 1:
            continue
        rows.append(row)
    return rows


def _bind_movie_channel(db, sid, family, key, season):
    snapshot = _channel_snapshot(db)
    candidates = _provisional_channel_rows(snapshot, key, season, sid)
    direct = snapshot["assignments"].get(("sid", sid))
    existing = snapshot["assignments"].get(("family", family))
    candidates.extend(row for row in (direct, existing) if row is not None)
    if candidates:
        latest = max(candidates, key=lambda row: row["stamp"])
        db.execute("INSERT INTO movie_channels VALUES ('family',?,?,?,?,?) ON CONFLICT(scope,identity) DO UPDATE SET channel=excluded.channel,updated_at=excluded.updated_at",
                   (family, latest["channel"], key, season, latest["stamp"]))


def _following_snapshot(snapshot):
    return {**snapshot, "assignments": snapshot.get("season_following", {})}


def _bind_season_following(db, sid, family, key, season):
    """Attach an explicit pre-allocation choice; never invent an enabled state."""
    snapshot = _following_snapshot(_channel_snapshot(db))
    candidates = _provisional_channel_rows(snapshot, key, season, sid)
    candidates.extend(row for row in (snapshot["assignments"].get(("sid", sid)),
                                      snapshot["assignments"].get(("family", family))) if row is not None)
    if candidates:
        latest = max(candidates, key=lambda row: row["stamp"])
        db.execute("INSERT INTO season_following VALUES ('family',?,?,?,?,?) "
                   "ON CONFLICT(scope,identity) DO UPDATE SET following=excluded.following,updated_at=excluded.updated_at",
                   (family, int(latest["following"]), key, season, latest["stamp"]))


def channel_choices(data_dir) -> list[str]:
    names = _read_channels(data_dir)["names"]
    seen = {name.casefold() for name in CHANNEL_PRESETS}
    custom = []
    for name in sorted(names, key=str.casefold):
        if name.casefold() not in seen:
            custom.append(name)
            seen.add(name.casefold())
    return [*CHANNEL_PRESETS, *custom]


def get_movie_channel(data_dir, series_id="", title="", folder="") -> str:
    if not series_id and not title and not folder:
        return ""
    snapshot = _read_channels(data_dir)
    return _movie_channel_from_snapshot(snapshot, series_id, title, folder)


def get_movie_family_numbers(data_dir, rows) -> dict[str, int | None]:
    """Read existing family numbers; never reserve a serial for a future season."""
    rows = list(rows)
    if not rows:
        return {}
    snapshot = _read_channels(data_dir)
    numbers = snapshot.get("family_numbers", {})
    result = {}
    for row in rows:
        sid, title, folder = row.get("series_id", ""), row.get("title", ""), row.get("folder", "")
        key = str(row.get("key") or sid or folder or title or "")
        result[key] = None
        if sid and not re.fullmatch(r"\d{8,24}", str(sid)):
            continue
        if not isinstance(title, str) or not isinstance(folder, (str, Path)):
            continue
        if folder:
            folder = os.path.normcase(os.path.abspath(os.path.expanduser(str(folder))))
            if folder not in snapshot["folders"]:
                # Unknown folders cannot establish a persisted family identity.
                # Do not resolve/visit a network or missing movie directory.
                folder = ""
        try:
            scope, identity, _, _ = _channel_subject(snapshot, sid, title, folder)
        except LibraryError:
            continue
        number = numbers.get(identity) if scope == "family" else None
        if type(number) is int and number > 0:
            result[key] = number
    return result


class SeasonTracking(dict):
    """Durable watched families, with private exact-identity collision indexes.

    No entry asserts that a folder or completed episode exists on this machine.
    Use tracking_for_movie rather than a plain title lookup for candidate rows.
    """
    def __init__(self, values=(), *, by_sid=None, known=None, aliases=None, identities=None, blocked=None, following=None):
        super().__init__(values)
        self._by_sid = by_sid or {}
        self._known = known or {}
        self._aliases = aliases or {}
        self._identities = identities or {}
        self._blocked = set(blocked or ())
        self._following = following or {}


def _tracking_subject(snapshot, series_id="", title="", folder=""):
    scope, identity, key, season = _channel_subject(snapshot, series_id, title, folder)
    if not key or scope == "ambiguous":
        return None
    if scope == "sid":
        # Before allocation, distinct seasons may share an exact base. Two IDs
        # for the same season are independent until their identities are known.
        collision = (any(base == key and len(ids) > 1 for (base, _), ids in snapshot["known"].items())
                     or bool(series_id and snapshot["known"].get((key, season), set()) - {str(series_id)}))
        if not snapshot["by_key"].get(key) and not collision:
            scope, identity = "title", key
    return (scope, identity), key, season


def _build_season_tracking(snapshot):
    groups = {}

    def add(subject, title, origin, sid="", channel="", season=None):
        if subject is None:
            return
        identity, key, inferred = subject
        number = season if type(season) is int and season > 0 else inferred
        if type(number) is not int or number < 1:
            return
        target = groups.setdefault(identity, {"key": key, "season": number, "channels": set(),
            "series_ids": set(), "title": "", "origins": set(), "title_season": 0})
        target["season"] = max(target["season"], number)
        target["origins"].add(origin)
        if sid and re.fullmatch(r"\d{8,24}", str(sid)):
            target["series_ids"].add(str(sid))
        if channel:
            target["channels"].add(channel)
        if title and number > target["title_season"]:
            target.update(title=title, title_season=number)

    for row in snapshot.get("season_series", ()):
        sid, title = row["series_id"], row["title"]
        subject = _tracking_subject(snapshot, sid, title)
        channel = _movie_channel_from_snapshot(snapshot, sid, title)
        add(subject, title, "download", sid, channel, row["season"])

    for row in snapshot.get("season_legacy", ()):
        sid, title, folder = row["series_id"] or "", row["title"], row["folder"]
        exact = snapshot["identities"].get(sid)
        # A later allocated identity wins over an older imported folder title.
        subject = (_tracking_subject(snapshot, sid, title) if exact and len(exact["families"]) == 1
                   else _tracking_subject(snapshot, sid, title, folder))
        channel = _movie_channel_from_snapshot(snapshot, sid, title)
        add(subject, title, "download", sid, channel,
            exact["season"] if exact and len(exact["families"]) == 1 else row["season"])

    for (scope, identity), row in snapshot["assignments"].items():
        if not row["channel"]:
            continue
        sid, folder = identity if scope == "sid" else "", identity if scope == "folder" else ""
        if scope == "family":
            key = snapshot["families"].get(identity)
            subject = ((scope, identity), key, row["season"]) if key else None
            channel = row["channel"]
        elif scope in ("sid", "title", "folder"):
            subject = _tracking_subject(snapshot, sid, row["key"], folder)
            channel = _movie_channel_from_snapshot(snapshot, sid, row["key"], folder)
        else:
            continue
        if channel:
            # Effective channel lookup honors a newer explicit clear, rather
            # than resurrecting an older provisional SID/title assignment.
            add(subject, "", "channel", sid, channel, row["season"])

    for sid, row in snapshot.get("manual_watches", {}).items():
        subject = _tracking_subject(snapshot, sid, row["title"])
        add(subject, row["title"], "manual", sid, _movie_channel_from_snapshot(snapshot, sid, row["title"]), row["season"])
        if subject is not None:
            target = groups.get(subject[0])
            if target is not None and row["stamp"] >= target.get("manual_stamp", 0):
                target.update(manual_serial=row["serial"], manual_serial_season=row["season"],
                              manual_stamp=row["stamp"])

    by_key = {}
    frozen = {}
    for identity, target in groups.items():
        key = target["key"]
        by_key.setdefault(key, []).append(identity)
        frozen[identity] = {"season": target["season"], "channels": sorted(target["channels"], key=str.casefold),
            "series_ids": sorted(target["series_ids"]), "title": target["title"] or key,
            "origins": sorted(target["origins"])}
        if "manual_serial" in target:
            serial = target["manual_serial"]
            frozen[identity].update(manual_serial=serial, manual_serial_season=target["manual_serial_season"],
                                    manual_family_number=int(serial.split(".", 1)[0]) if serial else None)
    result = {}
    for key, identities in by_key.items():
        collision = any(base == key and len(ids) > 1 for (base, _), ids in snapshot["known"].items())
        if len(identities) == 1 and len(snapshot["by_key"].get(key, ())) <= 1 and not collision:
            result[key] = frozen[identities[0]]
    by_sid = {}
    for sid, exact in snapshot["identities"].items():
        subject = _tracking_subject(snapshot, sid, exact["key"])
        if subject is not None and subject[0] in frozen:
            by_sid[sid] = {**frozen[subject[0]], "family_key": subject[1], "candidate_season": exact["season"]}
    return SeasonTracking(result, by_sid=by_sid, known=deepcopy(snapshot["known"]),
                          aliases=dict(snapshot.get("family_aliases", {})), identities=deepcopy(snapshot["identities"]),
                          blocked=set(by_key) - set(result), following=deepcopy(_following_snapshot(snapshot)))


def get_season_tracking(data_dir) -> dict[str, dict]:
    """Read watched seasons from channels/allocated history without scanning folders.

    This uses the same read-only, marker-validated revision snapshot as channel
    labels. Missing databases stay missing; clearing a channel removes a purely
    channel-based target, while recorded download/allocation history remains.
    """
    root = str(Path(data_dir).resolve())
    snapshot = _read_channels(data_dir)
    with _CHANNEL_LOCK:
        cached = _SEASON_CACHE.get(root)
        if cached is None or cached[0] is not snapshot:
            cached = (snapshot, _build_season_tracking(snapshot))
            _SEASON_CACHE[root] = cached
        return deepcopy(cached[1])


def tracking_for_movie(tracking, series_id, title, *, candidate_ids=()):
    """Match an exact stored SID or one unambiguous, audited family/season.

    candidate_ids may contain all catalogue IDs for this canonical family and
    candidate season. Multiple unknown IDs suppress title-only inference.
    Returned candidate_season includes existing audited alias/suffix handling.
    """
    sid = str(series_id or "")
    exact = getattr(tracking, "_by_sid", {}).get(sid)
    if exact is not None:
        return deepcopy(exact)
    if sid in getattr(tracking, "_identities", {}):
        return None
    if not isinstance(title, str) or not title:
        return None
    parsed = parse_title(title)
    key, season = _known_title_identity(title, parsed["base_title"], parsed["season"] or 1,
                                       lambda value: value in tracking, getattr(tracking, "_aliases", {}))
    target = tracking.get(key)
    if target is None:
        return None
    known = getattr(tracking, "_known", {}).get((key, season), set())
    if known and (not sid or sid not in known):
        return None
    if len({str(value) for value in candidate_ids if value}) > 1:
        return None
    return {**deepcopy(target), "family_key": key, "candidate_season": season}


def tracking_blocks_movie(tracking, series_id, title) -> bool:
    """Distinguish an identity conflict from a genuinely local-only family.

    A caller may still use physical-folder tracking when no durable target
    exists. It must not use that fallback to undo a known remake/ID rejection.
    """
    sid = str(series_id or "")
    if sid in getattr(tracking, "_by_sid", {}):
        return False
    if not isinstance(title, str) or not title:
        return False
    known = getattr(tracking, "_known", {})
    blocked = getattr(tracking, "_blocked", set())
    keys = set(tracking) | blocked | {key for key, _ in known}
    parsed = parse_title(title)
    key, season = _known_title_identity(title, parsed["base_title"], parsed["season"] or 1,
                                       lambda value: value in keys, getattr(tracking, "_aliases", {}))
    if key in blocked:
        return True
    same_season = known.get((key, season), set())
    return bool(same_season and (not sid or sid not in same_season))


def _following_subject(snapshot, series_id, title, folder):
    if folder:
        folder = os.path.normcase(os.path.abspath(os.path.expanduser(str(folder))))
        if folder not in snapshot["folders"]:
            folder = ""
    return _channel_subject(snapshot, series_id, title, folder)


def season_following_for_movie(tracking, series_id, title, folder="") -> bool:
    """Read an explicit family preference, including movies with local-only rows."""
    snapshot = getattr(tracking, "_following", {})
    if not snapshot:
        return True
    try:
        scope, identity, key, season = _following_subject(snapshot, series_id, title, folder)
    except (LibraryError, TypeError, ValueError):
        return True
    direct = snapshot["assignments"].get((scope, identity))
    if direct is not None and scope in ("family", "folder"):
        return direct["following"]
    if scope == "ambiguous":
        return True
    candidates = _provisional_channel_rows(snapshot, key, season, str(series_id or ""))
    if direct is not None:
        candidates.append(direct)
    return max(candidates, key=lambda row: row["stamp"])["following"] if candidates else True


def set_movie_season_following(data_dir, *, series_id="", title="", following: bool, folder="") -> bool:
    """Change only a reversible watch preference, never numbering or downloads."""
    if type(following) is not bool:
        raise ValueError("Trạng thái theo dõi chưa hợp lệ.")
    library = DownloadLibrary(data_dir)
    with library._write() as db:
        snapshot = _channel_snapshot(db)
        try:
            scope, identity, key, season = _following_subject(snapshot, series_id, title, folder)
        except LibraryError as error:
            raise ValueError(str(error)) from None
        sid = str(series_id or "")
        ambiguous = (scope == "ambiguous" or not key or (scope == "sid" and (
            len(snapshot["by_key"].get(key, ())) > 1 or snapshot["known"].get((key, season), set()) - {sid})))
        # An existing exact SID preference can always be reversed without
        # changing a different, subsequently discovered same-name family.
        existing = snapshot.get("season_following", {}).get((scope, identity))
        if ambiguous and not (scope == "sid" and existing is not None):
            raise ValueError("Có nhiều phim trùng tên; chưa xác định chắc bộ phim để đổi theo dõi.")
        db.execute("INSERT INTO season_following VALUES (?,?,?,?,?,?) "
                   "ON CONFLICT(scope,identity) DO UPDATE SET following=excluded.following,family_key=excluded.family_key,"
                   "season=excluded.season,updated_at=excluded.updated_at",
                   (scope, identity, int(following), key, season, time.time_ns()))
    return following


def _manual_serial(serial):
    if not isinstance(serial, str):
        raise ValueError("STT phải là dạng 908, 908.1 hoặc 908.1-2.")
    serial = serial.strip()
    if serial and not re.fullmatch(r"[1-9][0-9]{0,8}(?:\.[1-9][0-9]{0,8}(?:-[1-9][0-9]{0,8})?)?", serial):
        raise ValueError("STT phải là dạng 908, 908.1 hoặc 908.1-2, các phần đều lớn hơn 0.")
    return serial


def _manual_watch_match(snapshot, sid, title):
    subject = _tracking_subject(snapshot, sid, title)
    candidates = []
    for anchor_sid, row in snapshot.get("manual_watches", {}).items():
        anchored = _tracking_subject(snapshot, anchor_sid, row["title"])
        if subject is not None and anchored is not None and subject[0] == anchored[0]:
            candidates.append((anchor_sid, row))
    return max(candidates, key=lambda item: item[1]["stamp"]) if candidates else None


def follow_movie(data_dir, *, series_id, title, serial="", season=None) -> dict:
    """Explicitly watch an anchor without reserving, downloading or assigning a channel."""
    sid = str(series_id or "")
    if not re.fullmatch(r"\d{8,24}", sid) or not isinstance(title, str) or not title.strip():
        raise ValueError("Chọn phim có mã và tên hợp lệ để theo dõi.")
    serial = _manual_serial(serial)
    if season is not None and (type(season) is not int or not 1 <= season <= 999):
        raise ValueError("Mùa đang theo dõi chưa hợp lệ.")
    title = title.strip()
    library = DownloadLibrary(data_dir)
    with library._write() as db:
        snapshot = _channel_snapshot(db)
        scope, identity, key, inferred = _channel_subject(snapshot, sid, title)
        explicit = parse_title(title)["season"]
        if season is not None and explicit is not None and season != explicit:
            raise ValueError("Mùa theo dõi không khớp tên phim đã chọn.")
        anchor = inferred if season is None else season
        family = identity if scope == "family" else None
        stamp = time.time_ns()
        existing = _manual_watch_match(snapshot, sid, title)
        if existing is not None:
            # Re-following from a newly discovered season is not an instruction
            # to attach the old manual serial to that new season or advance the
            # watch baseline. The original anchor stays stable.
            sid, previous = existing
            title, key, anchor = previous["title"], previous["key"], previous["season"]
            scope, identity, _, _ = _channel_subject(snapshot, sid, title)
            family = identity if scope == "family" else previous["family_id"]
            db.execute("UPDATE manual_season_watches SET serial=?,updated_at=? WHERE series_id=?", (serial, stamp, sid))
        else:
            db.execute("INSERT INTO manual_season_watches VALUES (?,?,?,?,?,?,?)",
                       (sid, title, key, anchor, serial, stamp, family))
        # Explicit Follow is the only manual-watch action that enables alerts.
        # A conflicting same-name SID remains a distinct anchor, not a merged family.
        follow_scope, follow_identity = ("family", family) if family else ("sid", sid)
        db.execute("INSERT INTO season_following VALUES (?,?,?,?,?,?) "
                   "ON CONFLICT(scope,identity) DO UPDATE SET following=1,family_key=excluded.family_key,"
                   "season=excluded.season,updated_at=excluded.updated_at",
                   (follow_scope, follow_identity, 1, key, anchor, stamp))
    return {"series_id": sid, "season": anchor, "serial": serial, "following": True}


def set_movie_watch_serial(data_dir, *, series_id, title, serial) -> dict:
    """Edit a manual label while preserving its anchor season and follow choice."""
    serial = _manual_serial(serial)
    sid = str(series_id or "")
    if not re.fullmatch(r"\d{8,24}", sid) or not isinstance(title, str) or not title.strip():
        raise ValueError("Chọn phim có mã và tên hợp lệ để sửa STT theo dõi.")
    library = DownloadLibrary(data_dir)
    with library._write() as db:
        snapshot = _channel_snapshot(db)
        match = _manual_watch_match(snapshot, sid, title)
        if match is None:
            raise ValueError("Phim chưa có theo dõi thủ công chắc chắn; chọn Theo dõi trước khi sửa STT.")
        anchor_sid, row = match
        db.execute("UPDATE manual_season_watches SET serial=?,updated_at=? WHERE series_id=?",
                   (serial, time.time_ns(), anchor_sid))
    return {"series_id": anchor_sid, "season": row["season"], "serial": serial}


def get_movie_channels(data_dir, rows) -> dict[str, str]:
    """Resolve a displayed batch from one consistent channel snapshot."""
    rows = list(rows)
    if not rows:
        return {}
    snapshot = _read_channels(data_dir)
    result = {}
    for row in rows:
        sid, title, folder = row.get("series_id", ""), row.get("title", ""), row.get("folder", "")
        key = str(row.get("key") or sid or folder or title or "")
        result[key] = _movie_channel_from_snapshot(snapshot, sid, title, folder) if sid or title or folder else ""
    return result


def _movie_channel_from_snapshot(snapshot, series_id="", title="", folder="") -> str:
    scope, identity, key, season = _channel_subject(snapshot, series_id, title, folder)
    direct = snapshot["assignments"].get((scope, identity))
    if direct is not None and scope in ("family", "folder"):
        return direct["channel"]
    if scope == "ambiguous":
        return ""
    candidates = _provisional_channel_rows(snapshot, key, season, str(series_id or ""))
    if direct is not None:
        candidates.append(direct)
    return max(candidates, key=lambda row: row["stamp"])["channel"] if candidates else ""


def set_movie_channel(data_dir, channel, *, series_id="", title="", folder="") -> str:
    if not isinstance(channel, str) or any(ord(char) < 32 or ord(char) == 127 for char in channel):
        raise LibraryError("Tên kênh phải là một dòng văn bản.")
    channel = unicodedata.normalize("NFC", channel).strip()
    if len(channel) > 100:
        raise LibraryError("Tên kênh tối đa 100 ký tự.")
    library = DownloadLibrary(data_dir)
    with library._write() as db:
        snapshot = _channel_snapshot(db)
        scope, identity, key, season = _channel_subject(snapshot, series_id, title, folder)
        if scope == "ambiguous":
            raise LibraryError("Có nhiều phim trùng tên; hãy chọn đúng mã phim hoặc thư mục để gán kênh.")
        # Reuse canonical spelling for presets and previously saved names.
        channel = next((name for name in (*CHANNEL_PRESETS, *snapshot["names"])
                        if name.casefold() == channel.casefold()), channel)
        if channel:
            db.execute("INSERT OR IGNORE INTO channel_names VALUES (?)", (channel,))
        db.execute("INSERT INTO movie_channels VALUES (?,?,?,?,?,?) ON CONFLICT(scope,identity) DO UPDATE SET channel=excluded.channel,family_key=excluded.family_key,season=excluded.season,updated_at=excluded.updated_at",
                   (scope, identity, channel, key, season, time.time_ns()))
    return channel


def get_download_marks(data_dir):
    root = Path(data_dir).resolve()
    revision = library_revision(root)
    with _CACHE_LOCK:
        cached = _CACHE.get(str(root))
        if cached and cached[0] == revision:
            return _copy_marks(cached[1])
    path = root / DATABASE
    if not path.exists():
        if (root / MARKER).exists():
            raise LibraryError("DB lịch sử tải bị thiếu; hãy khôi phục bản sao lưu.")
        return {}
    marks = DownloadMarks()
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=3)) as db, db:
            db.row_factory = sqlite3.Row
            identity = db.execute("SELECT value FROM library_meta WHERE key='identity'").fetchone()
            if not identity or identity[0] != (root / MARKER).read_text(encoding="ascii").strip():
                raise LibraryError("DB lịch sử tải không khớp dấu nhận dạng.")
            completed = {}
            for row in db.execute("SELECT series_id,video_id FROM verified_episodes"):
                completed.setdefault(row[0], set()).add(row[1])
            runs = {}
            for row in db.execute("SELECT * FROM runs ORDER BY attempt"):
                runs[row["series_id"]] = dict(row)
            for row in db.execute("SELECT * FROM series"):
                ids = set(json.loads(row["catalogue"]))
                count = len(ids & completed.get(row["series_id"], set()))
                run = runs.get(row["series_id"], {})
                marks[row["series_id"]] = {"serial": run.get("serial", ""), "folder": run.get("folder", ""),
                    "state": "complete" if ids and count == len(ids) else "partial" if count else "reserved",
                    "completed_count": count, "total_count": len(ids), "run_count": run.get("attempt", 0)}
            for row in db.execute("SELECT * FROM legacy_folders WHERE series_id IS NOT NULL ORDER BY number DESC,season DESC,attempt DESC"):
                if row["series_id"] not in marks:
                    marks[row["series_id"]] = {"serial": row["serial"], "folder": row["folder"], "state": "local",
                        "completed_count": 0, "total_count": row["episode_count"] or 0, "run_count": row["attempt"]}
            local_groups = {}
            for row in db.execute("SELECT * FROM legacy_folders WHERE number IS NOT NULL AND season IS NOT NULL ORDER BY attempt DESC"):
                local_groups.setdefault((row["family_key"], row["season"]), []).append(row)
            for key, rows in local_groups.items():
                if len({row["number"] for row in rows}) != 1:
                    continue
                row = rows[0]
                marks.local_index[key] = {"serial": row["serial"], "folder": row["folder"], "state": "local",
                    "completed_count": 0, "total_count": row["episode_count"] or 0, "run_count": row["attempt"],
                    "known_series_ids": tuple(sorted({r["series_id"] for r in rows if r["series_id"]}))}
            marks.family_keys = frozenset(key for key, season in marks.local_index)
            marks.family_aliases = _family_aliases(db)
    except (sqlite3.Error, ValueError, TypeError, OSError) as exc:
        raise LibraryError("Không đọc được DB lịch sử tải; dữ liệu cũ được giữ nguyên.") from exc
    with _CACHE_LOCK:
        _CACHE[str(root)] = (revision, marks)
    return _copy_marks(marks)


def format_remark(mark, total_count=None):
    if not isinstance(mark, dict):
        return ""
    serial = str(mark.get("serial") or "")
    suffix = " · STT " + serial if serial else ""
    done = mark.get("completed_count", 0)
    saved_total = mark.get("total_count", 0)
    total = max(saved_total if type(saved_total) is int else 0,
                total_count if type(total_count) is int else 0)
    if mark.get("state") == "local":
        return "Có trên máy" + suffix
    if type(done) is not int or done <= 0:
        return "Chưa tải" + suffix if serial else ""
    if mark.get("state") == "complete" and total > 0 and done >= total:
        return "Đã tải" + suffix
    return f"Đã tải {done}/{total or '?'} tập" + suffix
