"""Select a verified, compatible source runtime only when a new worker starts."""
from __future__ import annotations
import hashlib
import json
from pathlib import Path
import re
import sys

from app_paths import resolve_app_dir

VERSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}\Z")


def is_link(path):
    return path.is_symlink() or getattr(path, "is_junction", lambda: False)()


def update_root(data_dir=None):
    if data_dir is None:
        app = resolve_app_dir(Path(__file__).resolve().parent,
                              frozen=bool(getattr(sys, "frozen", False)), executable=Path(sys.executable))
        data_dir = app / "data" / "hongguo"
    return Path(data_dir).resolve() / "source-updates"


def read_json(path, limit=65536):
    if is_link(path) or path.stat().st_size > limit:
        raise ValueError("Invalid source-update metadata")
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError("Invalid source-update metadata")
    return value


def wrapper_files(base):
    files = [path.relative_to(base).as_posix() for path in base.iterdir()
             if path.is_file() and path.suffix in (".js", ".cjs") and ".test." not in path.name]
    return sorted(files + ["sdk_playback_helper.py", "sdk_helper/sdk_playback_helper.py"])


def base_contract(base_runtime):
    base = Path(base_runtime).resolve()
    digest = hashlib.sha256((base / "source-manifest.json").read_bytes())
    for name in wrapper_files(base):
        digest.update(name.encode()); digest.update((base / name).read_bytes())
    return digest.hexdigest()


def version_metadata(root, version_id, base_runtime):
    if not isinstance(version_id, str) or not VERSION_ID.fullmatch(version_id) or ".." in version_id:
        raise ValueError("Invalid source-update version")
    if is_link(Path(root)):
        raise ValueError("Invalid source-update location")
    root, base = Path(root).resolve(), Path(base_runtime).resolve()
    folder = root / "versions" / version_id
    runtime = folder / "runtime"
    for path in (root / "versions", folder, runtime):
        if is_link(path) or not path.resolve().is_relative_to(root):
            raise ValueError("Invalid source-update location")
    metadata = read_json(folder / "update.json")
    if metadata.get("schema") != 1 or metadata.get("validated") is not True:
        raise ValueError("Source update has not passed validation")
    if metadata.get("base_contract") != base_contract(base):
        raise ValueError("Source update belongs to a different application build")
    manifest = runtime / "source-manifest.json"
    if manifest.is_symlink() or manifest.stat().st_size > 4 * 1024 * 1024:
        raise ValueError("Invalid source-update manifest")
    if hashlib.sha256(manifest.read_bytes()).hexdigest() != metadata.get("manifest_sha256"):
        raise ValueError("Source-update manifest changed")
    # Publisher updates may change only the SDK vendor/data. Keep local batching,
    # cancellation, parser and quality behavior identical to this application.
    for name in wrapper_files(base):
        target = runtime / name
        if (any(is_link(part) for part in (target, *target.parents) if part.is_relative_to(runtime))
                or target.read_bytes() != (base / name).read_bytes()):
            raise ValueError("Source update replaced the local integration")
    return runtime, metadata


def selected_runtime(base_runtime, data_dir=None):
    base = Path(base_runtime).resolve()
    try:
        root = update_root(data_dir)
        pointer = read_json(root / "active.json")
        if pointer.get("schema") != 1 or not pointer.get("active"):
            return base
        runtime, metadata = version_metadata(root, pointer["active"], base)
        if pointer.get("manifest_sha256") != metadata.get("manifest_sha256"):
            return base
        return runtime
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return base
