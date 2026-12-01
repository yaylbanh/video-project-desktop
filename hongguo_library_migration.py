"""Explicit, journalled library renames. Dry-run by default; never moves videos individually."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import uuid

from hongguo_download_library import DownloadLibrary, DATABASE, MARKER, folder_serial
from hongguo_download_transfer import safe_filename


class MigrationError(RuntimeError):
    pass


DB_FILES = ("hongguo/hongguo.sqlite3", "projects.db", "hongguo/daily.sqlite3", "hongguo/"+DATABASE)
STATE_FILES = ("settings.json", "hongguo/download-settings.json", "hongguo/download-queue.json", "hongguo/"+MARKER)


def _key(path):
    return os.path.normcase(str(Path(path).resolve()))


def _identity(path):
    value = Path(path).lstat()
    if not stat.S_ISDIR(value.st_mode) or Path(path).is_symlink() or Path(path).is_junction():
        raise MigrationError("Thư mục phim không được là liên kết hoặc điểm nối.")
    return [value.st_dev, value.st_ino]


def _root(path):
    value = Path(path)
    if not value.is_absolute() or not value.is_dir():
        raise MigrationError("Cần đường dẫn gốc tuyệt đối đang tồn tại.")
    _identity(value)
    return value.resolve()


def _inside(path, root, *, immediate=False):
    value = Path(path)
    if not value.is_absolute() or value.is_symlink() or value.is_junction():
        raise MigrationError("Đường dẫn không hợp lệ hoặc là liên kết.")
    resolved = value.resolve()
    if (resolved.parent != root if immediate else root not in resolved.parents):
        raise MigrationError("Đường dẫn nằm ngoài đúng thư mục gốc đã chọn.")
    for parent in (value, *value.parents):
        if parent.is_symlink() or parent.is_junction():
            raise MigrationError("Đường dẫn đi qua liên kết hoặc điểm nối.")
        if parent.resolve() == root:
            break
    return resolved


def _atomic_json(path, value):
    path = Path(path)
    temporary = path.with_name(path.name+".tmp-"+uuid.uuid4().hex)
    try:
        with temporary.open("x", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def _digest(path):
    result = hashlib.sha256()
    with Path(path).open("rb") as stream:
        while block := stream.read(1024*1024):
            result.update(block)
    return result.hexdigest()


def _path_text(value, mapping):
    # Replace an entire path or a path prefix, never a title/prose substring.
    normalized = value.replace("/", "\\").casefold()
    for old, new in sorted(mapping, key=lambda pair: len(str(pair[0])), reverse=True):
        key = str(old).replace("/", "\\").rstrip("\\").casefold()
        if normalized == key or normalized.startswith(key+"\\"):
            return str(new)+value[len(str(old)):]
    return value


def _transform(value, mapping):
    if isinstance(value, str):
        rewritten = _path_text(value, mapping)
        if rewritten != value:
            return rewritten
        if value.lstrip().startswith(("{", "[")):
            try:
                parsed = json.loads(value)
            except ValueError:
                return value
            changed = _transform(parsed, mapping)
            if changed != parsed:
                return json.dumps(changed, ensure_ascii=False)
        return value
    if isinstance(value, list):
        return [_transform(item, mapping) for item in value]
    if isinstance(value, dict):
        rewritten = {}
        for key, item in value.items():
            new_key = _path_text(key, mapping) if isinstance(key, str) else key
            if new_key in rewritten:
                raise MigrationError("Hai khóa đường dẫn sẽ trùng nhau trong dữ liệu; chưa chuyển.")
            rewritten[new_key] = _transform(item, mapping)
        if isinstance(value.get("folder_path"), str) and rewritten.get("folder_path") != value["folder_path"] and "folder_name" in value:
            rewritten["folder_name"] = Path(rewritten["folder_path"]).name
        labels = {Path(old).name: Path(new).name for old, new in mapping}
        for key in ("folder_name", "local_folder", "local_title", "local_titles", "local_folders"):
            item = rewritten.get(key)
            if isinstance(item, str):
                rewritten[key] = labels.get(item, item)
            elif isinstance(item, list):
                rewritten[key] = [labels.get(text, text) if isinstance(text, str) else text for text in item]
        return rewritten
    return value


def _quote(value):
    return '"'+value.replace('"', '""')+'"'


def _rewrite_db(path, mapping):
    """Rewrite typed paths/JSON in all ordinary tables, retaining every row."""
    changed = 0
    with closing(sqlite3.connect(path, timeout=10)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE")
        db.execute("PRAGMA defer_foreign_keys=ON")
        tables = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        for table in tables:
            columns = [row[1] for row in db.execute("PRAGMA table_info("+_quote(table)+")")]
            try:
                rows = db.execute("SELECT rowid,"+",".join(map(_quote, columns))+" FROM "+_quote(table)).fetchall()
            except sqlite3.DatabaseError as exc:
                raise MigrationError("Bảng dữ liệu không hỗ trợ đổi đường dẫn an toàn.") from exc
            for row in rows:
                values = dict(zip(columns, row[1:]))
                updated = {key: _transform(value, mapping) for key, value in values.items()}
                if (isinstance(values.get("folder_path"), str) and updated.get("folder_path") != values["folder_path"]
                        and "folder_name" in values):
                    updated["folder_name"] = Path(updated["folder_path"]).name
                updates = {key: value for key, value in updated.items() if value != values[key]}
                if updates:
                    db.execute("UPDATE "+_quote(table)+" SET "+",".join(_quote(key)+"=?" for key in updates)+" WHERE rowid=?",
                               (*updates.values(), row[0]))
                    changed += 1
        if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise MigrationError("Cơ sở dữ liệu chưa vượt qua kiểm tra toàn vẹn.")
        if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise MigrationError("Liên kết giữa các bảng dữ liệu không còn toàn vẹn.")
    return changed


def _rewrite_databases(data_dir, moves):
    # Two path phases also permit primary-key swaps without replacing rows.
    first = [(move["old"], move["temp"]) for move in moves]
    second = [(move["temp"], move["new"]) for move in moves]
    changes = {}
    for relative in DB_FILES[:-1]:
        path = data_dir / relative
        if path.exists():
            changes[relative] = _rewrite_db(path, first)+_rewrite_db(path, second)
    for relative in STATE_FILES[:-1]:
        path = data_dir / relative
        if path.exists():
            original = json.loads(path.read_text(encoding="utf-8-sig"))
            updated = _transform(original, [(move["old"], move["new"]) for move in moves])
            if updated != original:
                _atomic_json(path, updated)
                changes[relative] = 1
    return changes


def _relocate_registry(data_dir, moves, migration_id):
    path = data_dir / "hongguo" / DATABASE
    with closing(sqlite3.connect(path, timeout=10)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS folder_renames(batch_id TEXT NOT NULL,old_folder TEXT NOT NULL,new_folder TEXT NOT NULL,old_serial TEXT NOT NULL,new_serial TEXT NOT NULL,applied_at TEXT NOT NULL,PRIMARY KEY(batch_id,old_folder))")
        for table in ("runs", "legacy_folders"):
            for move in moves:
                db.execute("UPDATE "+table+" SET folder=?,folder_key=? WHERE folder_key=?",
                           (move["temp"], _key(move["temp"]), _key(move["old"])))
            for move in moves:
                db.execute("UPDATE "+table+" SET folder=?,folder_key=?,serial=? WHERE folder_key=?",
                           (move["new"], _key(move["new"]), folder_serial(Path(move["new"]).name), _key(move["temp"])))
        for move in moves:
            db.execute("INSERT INTO folder_renames(batch_id,old_folder,new_folder,old_serial,new_serial,applied_at) VALUES (?,?,?,?,?,?)",
                (migration_id, move["old"], move["new"], folder_serial(Path(move["old"]).name),
                 folder_serial(Path(move["new"]).name), datetime.now(timezone.utc).isoformat()))


def _backup(data_dir, journal_dir):
    files = []
    for relative in (*DB_FILES, *STATE_FILES):
        source = data_dir / relative
        record = {"relative": relative, "existed": source.exists()}
        if source.exists():
            _inside(source, data_dir)
            if not source.is_file():
                raise MigrationError("Đường dẫn dữ liệu app không phải file thường.")
            destination = journal_dir / "backup" / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            if relative in DB_FILES:
                with closing(sqlite3.connect(source.as_uri()+"?mode=ro", uri=True, timeout=10)) as src, closing(sqlite3.connect(destination)) as dst:
                    src.backup(dst)
            else:
                shutil.copy2(source, destination)
            record["sha256"] = _digest(destination)
        files.append(record)
    return files


def _restore_files(journal, journal_dir):
    data_dir = Path(journal["data_dir"])
    for record in journal["files"]:
        relative = record["relative"]
        if relative not in (*DB_FILES, *STATE_FILES):
            raise MigrationError("Nhật ký chứa file ngoài phạm vi dữ liệu app.")
        destination = _inside(data_dir / relative, data_dir)
        if record["existed"]:
            backup = _inside(journal_dir / "backup" / relative, journal_dir)
            if _digest(backup) != record["sha256"]:
                raise MigrationError("Bản sao lưu đã thay đổi; không tự khôi phục.")
            destination.parent.mkdir(parents=True, exist_ok=True)
            stage = destination.with_name(destination.name+".migration-restore")
            if stage.exists():
                raise MigrationError("File khôi phục tạm đã tồn tại.")
            shutil.copy2(backup, stage)
            os.replace(stage, destination)
        elif destination.exists():
            destination.unlink()
        if relative in DB_FILES:
            for suffix in ("-wal", "-shm", "-journal"):
                sidecar = _inside(Path(str(destination)+suffix), data_dir)
                if sidecar.exists():
                    sidecar.unlink()


def _rename(source, destination, identity):
    source, destination = Path(source), Path(destination)
    if _identity(source) != identity or destination.exists() or destination.is_symlink() or destination.is_junction():
        raise MigrationError("Thư mục đã thay đổi hoặc đích đã có dữ liệu; không ghi đè.")
    source.rename(destination)
    if _identity(destination) != identity:
        raise MigrationError("Danh tính thư mục thay đổi sau khi chuyển.")


def _rollback(journal, journal_path):
    journal["state"] = "rolling-back"
    _atomic_json(journal_path, journal)
    # Locate by identity, including the rename-before-journal-write crash gap.
    for move in journal["moves"]:
        matches = []
        for name in dict.fromkeys((move["old"], move["temp"], move["new"])):
            candidate = Path(name)
            if candidate.exists() and _identity(candidate) == move["identity"]:
                matches.append(candidate)
        if len(matches) != 1:
            raise MigrationError("Không xác định chắc thư mục để hoàn tác; giữ nguyên nhật ký và các file.")
        location = matches[0]
        if location == Path(move["old"]):
            # An untouched/previously restored folder may be precisely the
            # locked path that caused the failure. It needs no rollback move.
            move["phase"] = "original"
            _atomic_json(journal_path, journal)
            continue
        if location != Path(move["temp"]):
            journal["intent"] = {"from": str(location), "to": move["temp"]}
            _atomic_json(journal_path, journal)
            _rename(location, move["temp"], move["identity"])
        move["phase"] = "temp"
        _atomic_json(journal_path, journal)
    for move in journal["moves"]:
        if move["phase"] == "original":
            continue
        journal["intent"] = {"from": move["temp"], "to": move["old"]}
        _atomic_json(journal_path, journal)
        _rename(move["temp"], move["old"], move["identity"])
        move["phase"] = "original"
        _atomic_json(journal_path, journal)
    _restore_files(journal, journal_path.parent)
    journal.update(state="rolled-back", intent=None)
    _atomic_json(journal_path, journal)


def _preflight(plan, data_dir, approved_mapping, inventory_records, migration_id):
    root, data_dir = _root(plan["root"]), _root(data_dir)
    if data_dir == root or root in data_dir.parents:
        raise MigrationError("Dữ liệu app phải nằm ngoài thư mục phim được chuyển.")
    moves, old_keys, new_keys = [], set(), set()
    for index, item in enumerate(approved_mapping):
        old = _inside(item["old_path"], root)
        new = _inside(item["new_path"], root)
        if old.parent != new.parent:
            raise MigrationError("Chỉ đổi tên trong cùng thư mục cha; không chuyển phim sang container khác.")
        identity = _identity(old)
        if (item.get("directory_identity") != identity
                or (item.get("directory_mtime_ns") is not None and item["directory_mtime_ns"] != old.stat().st_mtime_ns)):
            raise MigrationError("Thư mục khác bản đã duyệt; cần kiểm tra lại trước khi chuyển.")
        if _key(old) == _key(new):
            continue
        if _key(old) in old_keys or _key(new) in new_keys:
            raise MigrationError("Danh sách đổi tên có nguồn/đích trùng nhau.")
        old_keys.add(_key(old)); new_keys.add(_key(new))
        temporary = old.parent / f".hongguo-migrate-{migration_id}-{index:04d}"
        if temporary.exists():
            raise MigrationError("Thư mục chuyển tạm đã tồn tại.")
        moves.append({"old": str(old), "new": str(new), "temp": str(temporary), "identity": identity, "phase": "original"})
    for move in moves:
        if Path(move["new"]).exists() and _key(move["new"]) not in old_keys:
            raise MigrationError("Thư mục đích đã có dữ liệu không thuộc lượt chuyển; không ghép/ghi đè.")
    for left in moves:
        for right in moves:
            if left is not right and (Path(left["old"]) in Path(right["old"]).parents
                                      or Path(left["old"]) in Path(right["new"]).parents):
                raise MigrationError("Không đổi tên đồng thời thư mục cha và thư mục con trong cùng lượt.")
    mapping = [(move["old"], move["new"]) for move in moves]
    inventory, inventory_keys = [], set()
    for record in inventory_records:
        folder = _inside(record["folder"], root)
        if _key(folder) in inventory_keys:
            raise MigrationError("Danh mục nhập có hai hồ sơ cho cùng một thư mục.")
        inventory_keys.add(_key(folder))
        if (not isinstance(record.get("title"), str) or not record["title"].strip()
                or (record.get("number") is not None and (type(record["number"]) is not int or record["number"] < 1))):
            raise MigrationError("Tên hoặc số trong danh mục nhập chưa hợp lệ.")
        if record.get("planned_path") and _key(record["planned_path"]) != _key(_path_text(str(folder), mapping)):
            raise MigrationError("Đích danh mục nhập khác danh sách đổi tên được duyệt.")
        identity = _identity(folder)
        if record.get("directory_identity", identity) != identity:
            raise MigrationError("Thư mục trong danh mục nhập đã thay đổi.")
        inventory.append({**record, "folder": str(folder), "directory_identity": identity})
    queue_path = data_dir / "hongguo/download-queue.json"
    if queue_path.exists():
        _inside(queue_path, data_dir)
        value = json.loads(queue_path.read_text(encoding="utf-8-sig"))
        if _transform(value, mapping) != value:
            raise MigrationError("Hàng đợi còn tham chiếu thư mục sắp đổi tên; chưa hỗ trợ chuyển tác vụ này.")
        for task in value.get("tasks", []) if isinstance(value, dict) else ():
            if not isinstance(task, dict):
                raise MigrationError("Hàng đợi không hợp lệ; chưa chuyển thư mục.")
            destination = task.get("target_folder") or task.get("allocated_folder")
            if not destination and task.get("base") and isinstance(task.get("series"), dict):
                destination = str(Path(task["base"]) / safe_filename(task["series"].get("title", "")))
            if isinstance(destination, str) and _path_text(destination, mapping) != destination:
                raise MigrationError("Hàng đợi mặc định còn dùng thư mục sắp đổi tên; chưa chuyển.")
    state_root = _inside(data_dir / "hongguo/download-state", data_dir)
    state_keys = {path.name for path in state_root.iterdir()} if state_root.is_dir() else set()
    if state_keys:
        for move in moves:
            for current, children, _files in os.walk(move["old"], followlinks=False):
                children[:] = [name for name in children if not (Path(current)/name).is_symlink() and not (Path(current)/name).is_junction()]
                if hashlib.sha256(_key(current).encode("utf-8")).hexdigest() in state_keys:
                    raise MigrationError("Có thông tin xác minh tập phụ thuộc đường dẫn cũ; chưa hỗ trợ chuyển thư mục này.")
    for relative in (*DB_FILES, *STATE_FILES):
        _inside(data_dir / relative, data_dir)
    return root, data_dir, moves, inventory


def migrate_library(plan, data_dir, *, approved_mapping, inventory_records=(), journal_dir,
                    apply=False, app_closed=False):
    """Apply only the caller's explicit approved mapping; default is read-only.

    ``data_dir`` is the portable app's ``data`` directory. ``journal_dir`` is a
    fresh directory for this migration's backup/journal, outside the film root.
    Inventory records use DownloadLibrary.import_legacy's fields; unknown
    containers use ``number=None`` and are never assigned a family number.
    """
    migration_id = uuid.uuid4().hex
    root, data_dir, moves, inventory = _preflight(plan, data_dir, approved_mapping, inventory_records, migration_id)
    report = {"applied": False, "rename_count": len(moves), "inventory_count": len(inventory), "root": str(root)}
    if not apply:
        return report
    if app_closed is not True:
        raise MigrationError("Chỉ áp dụng sau khi app và tác vụ nền đã đóng.")
    journal_dir = Path(journal_dir)
    if not journal_dir.is_absolute() or journal_dir.exists() or journal_dir.is_symlink() or journal_dir.is_junction():
        raise MigrationError("Cần thư mục nhật ký mới, tuyệt đối, chưa tồn tại.")
    journal_dir = journal_dir.resolve()
    if journal_dir == root or root in journal_dir.parents:
        raise MigrationError("Nhật ký phải nằm ngoài thư mục phim được chuyển.")
    journal_dir.mkdir(parents=True)
    journal_path = journal_dir / "journal.json"
    journal = {"version": 1, "migration_id": migration_id, "root": str(root), "data_dir": str(data_dir),
               "state": "backing-up", "moves": moves, "files": [], "intent": None}
    _atomic_json(journal_path, journal)
    journal["files"] = _backup(data_dir, journal_dir)
    journal["state"] = "prepared"
    _atomic_json(journal_path, journal)
    try:
        for target, phase in (("temp", "staging"), ("new", "finalizing")):
            journal["state"] = phase
            for move in moves:
                source = move["old"] if target == "temp" else move["temp"]
                journal["intent"] = {"from": source, "to": move[target]}
                _atomic_json(journal_path, journal)
                _rename(source, move[target], move["identity"])
                move["phase"] = target
                _atomic_json(journal_path, journal)
        journal.update(state="updating-data", intent=None)
        _atomic_json(journal_path, journal)
        changes = _rewrite_databases(data_dir, moves)
        library = DownloadLibrary(data_dir / "hongguo")
        _relocate_registry(data_dir, moves, migration_id)
        mapping = [(move["old"], move["new"]) for move in moves]
        imported = []
        for record in inventory:
            destination = Path(_path_text(record["folder"], mapping))
            if _identity(destination) != record["directory_identity"]:
                raise MigrationError("Danh tính danh mục nhập không còn khớp.")
            imported.append({**record, "folder": str(destination), "serial": folder_serial(destination.name)})
        library.import_legacy(imported)
        journal.update(state="applied", database_changes=changes)
        _atomic_json(journal_path, journal)
        return {**report, "applied": True, "journal": str(journal_path), "database_changes": changes}
    except Exception as exc:
        try:
            _rollback(journal, journal_path)
        except Exception as rollback_error:
            journal["state"] = "rollback-failed"
            try:
                _atomic_json(journal_path, journal)
            except Exception:
                pass
            raise MigrationError(f"Chuyển chưa xong; hoàn tác cần kiểm tra. Giữ nguyên dữ liệu và nhật ký: {journal_path}") from rollback_error
        raise MigrationError(f"Chuyển chưa thành công; đã hoàn tác thư mục và dữ liệu app. Nhật ký: {journal_path}") from exc


def recover_migration(journal_path, *, root, data_dir, app_closed=False):
    """Rollback an interrupted run, using folder identities rather than phase guesses."""
    if app_closed is not True:
        raise MigrationError("Chỉ hoàn tác sau khi app đã đóng.")
    journal_path = Path(journal_path).resolve()
    journal = json.loads(journal_path.read_text(encoding="utf-8"))
    root, data_dir = _root(root), _root(data_dir)
    if journal.get("version") != 1 or _key(journal.get("root", "")) != _key(root) or _key(journal.get("data_dir", "")) != _key(data_dir):
        raise MigrationError("Nhật ký không thuộc đúng thư mục phim/dữ liệu đã chọn.")
    if journal.get("state") in ("applied", "rolled-back"):
        raise MigrationError("Lượt chuyển đã kết thúc; không tự hoàn tác lại.")
    if journal.get("state") == "backing-up":
        raise MigrationError("Chưa chuyển thư mục; bản sao lưu chưa hoàn chỉnh.")
    for move in journal["moves"]:
        for key in ("old", "new", "temp"):
            _inside(move[key], root)
        if len({Path(move[key]).parent for key in ("old", "new", "temp")}) != 1:
            raise MigrationError("Nhật ký đổi tên không cùng thư mục cha.")
        if not Path(move["temp"]).name.startswith(".hongguo-migrate-"+journal["migration_id"]+"-"):
            raise MigrationError("Đường dẫn tạm trong nhật ký không hợp lệ.")
    _rollback(journal, journal_path)
    return {"rolled_back": True, "journal": str(journal_path)}
