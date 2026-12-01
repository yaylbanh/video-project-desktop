"""Temporary folder-local barrier for tools waiting for download cleanup.

Consumers block on presence, including malformed or empty files. Task UUID
claims keep an abandoned/removed task from being cleared by another task.
No media metadata, URLs or keys are stored here.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import threading
import uuid

PENDING_NAME = ".hongguo-download.pending"
_LOCK = threading.RLock()
_MAX_BYTES = 1024 * 1024


def _read(path: Path) -> dict:
    if path.is_symlink() or path.is_junction() or not path.is_file() or path.stat().st_size > _MAX_BYTES:
        raise OSError("Dấu chờ dọn phim không hợp lệ; giữ nguyên để kiểm tra.")
    try:
        with path.open("rb") as stream:
            raw = stream.read(_MAX_BYTES + 1)
        if len(raw) > _MAX_BYTES:
            raise ValueError("oversized marker")
        value = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise OSError("Dấu chờ dọn phim không hợp lệ; giữ nguyên để kiểm tra.") from exc
    claims = value.get("tasks") if isinstance(value, dict) else None
    if (not isinstance(value, dict) or type(value.get("version")) is not int
            or value.get("version") != 1 or not isinstance(claims, dict)
            or not claims or len(claims) > 10000
            or any(not isinstance(key, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", key)
                   or type(done) is not bool for key, done in claims.items())):
        raise OSError("Dấu chờ dọn phim không hợp lệ; giữ nguyên để kiểm tra.")
    return value


def owned_pending(path: Path) -> bool:
    try:
        _read(path)
        return True
    except (OSError, ValueError, TypeError):
        return False


def _write(path: Path, value: dict) -> None:
    stage = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with stage.open("xb") as stream:
            stream.write(json.dumps(value, separators=(",", ":")).encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(stage, path)
    finally:
        stage.unlink(missing_ok=True)


def mark_pending(folder: Path | str, task_id: str) -> None:
    """Persist a pending claim before accepting or preparing this task."""
    if not isinstance(task_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", task_id):
        raise ValueError("Mã tác vụ tải không hợp lệ.")
    folder = Path(folder)
    with _LOCK:
        if folder.is_symlink() or folder.is_junction():
            raise OSError("Thư mục tải không được là liên kết.")
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / PENDING_NAME
        value = _read(path) if path.exists() or path.is_symlink() else {"version": 1, "tasks": {}}
        if value["tasks"].get(task_id) is False:
            return
        value["tasks"][task_id] = False
        _write(path, value)


def finish_pending(folder: Path | str, task_ids, *, allow_remove: bool) -> bool:
    """Mark cleaned claims; remove only when every recorded claim is clean.

    Caller serializes same-folder queue changes and verifies local cleanup.
    Unknown/abandoned claims remain pending, even after their card is removed.
    """
    folder = Path(folder)
    with _LOCK:
        if folder.is_symlink() or folder.is_junction():
            raise OSError("Thư mục tải không được là liên kết.")
        path = folder / PENDING_NAME
        value = _read(path)
        for identifier in task_ids:
            if identifier in value["tasks"]:
                value["tasks"][identifier] = True
        if allow_remove and all(value["tasks"].values()):
            path.unlink()
            return True
        _write(path, value)
        return False


def has_cleanup_artifacts(folder: Path | str) -> bool:
    """Inspect direct children only; cache directories block even when empty."""
    with os.scandir(folder) as entries:
        for entry in entries:
            name = entry.name.lower()
            if name == PENDING_NAME:
                continue
            if (name in {".hongguo-cache", ".hongguo-state", ".hongguo-series.json", ".hongguo-series.lock"}
                    or name.startswith(PENDING_NAME + ".")
                    or name.endswith((".download.json", ".download.lock", ".part", ".state", ".tmp",
                                      ".crdownload", ".downloading"))):
                return True
    return False
