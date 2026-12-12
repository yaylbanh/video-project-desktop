"""Verified SDK-source updates from the maintained upstream GitHub release channel.

HTTPS and the publisher's SHA256SUMS verify the distribution path and bytes; these
SDK archives do not claim an Ed25519 signature. Local integration/runtime code
is retained. A candidate must pass offline and exact-episode checks before use.
"""
from __future__ import annotations
import ast
import email.utils
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
import uuid
import zipfile
import zlib

from hongguo_source_runtime import base_contract, is_link, read_json, update_root, version_metadata

REPOSITORY = "https://github.com/jackotom/hongguo-drama"
BASELINE_VERSION = "8.3"
BASELINE_COMMIT = "f31d87437a77e9b1b3fa8dfd81c9cecee52296eb"
BASELINE_ARCHIVE = "50ca71be695f13d7132ad6c63ebee3825d34e9330fee24fa9008a7fb164d4d79"
MAX_ARCHIVE = 64 * 1024 * 1024
ID_PATTERN = re.compile(r"[1-9][0-9]{7,23}\Z")
HEX = re.compile(r"[a-f0-9]{64}\Z")
TAG = re.compile(r"v?[0-9]+\.[0-9]+(?:\.[0-9]+)?\Z")
GITHUB_HOSTS = {"github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com"}
ASSET_DOMAINS = ("ugapk.cn", "jspcdn.cn")


class SourceUpdateError(RuntimeError):
    def __init__(self, message, code="UPDATE_FAILED", *, retry_after=0):
        super().__init__(message)
        self.code = code
        self.public_message = message
        self.retry_after = retry_after if type(retry_after) in (int, float) and math.isfinite(retry_after) and 0 <= retry_after <= 31 * 86400 else 0


class SourceUpdateCancelled(SourceUpdateError):
    def __init__(self):
        super().__init__("Đã dừng cập nhật bộ đọc nguồn; giữ nguyên bản đang dùng.", "CANCELLED")


def _check(cancel):
    if cancel is not None and cancel.is_set():
        raise SourceUpdateCancelled()


def _atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with temporary.open("x", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.flush(); os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _allowed_url(url, *, assets=False):
    try:
        value = urlsplit(url)
        host = value.hostname or ""
        allowed = any(host == item or host.endswith("." + item) for item in ASSET_DOMAINS) if assets else host in GITHUB_HOSTS
        if (value.scheme != "https" or value.username or value.password or value.fragment or
                value.port not in ((None, 443, 20443) if assets else (None, 443)) or not allowed or
                any(ord(char) < 33 or ord(char) == 127 for char in url)):
            raise ValueError()
    except (TypeError, ValueError):
        raise SourceUpdateError("Địa chỉ gói cập nhật không thuộc nguồn được hỗ trợ.", "UNTRUSTED_URL") from None
    return url


def _retry_after(value):
    try:
        seconds = float(value)
    except (ValueError, TypeError):
        try:
            seconds = email.utils.parsedate_to_datetime(value).timestamp() - time.time()
        except (ValueError, TypeError, OverflowError):
            seconds = 6 * 3600
    return max(1, min(31 * 86400, seconds)) if math.isfinite(seconds) else 6 * 3600


def _fetch(url, *, maximum, cancel=None, method="GET", headers=None, assets=False):
    class Redirect(HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, response_headers, newurl):
            _allowed_url(newurl, assets=assets)
            return super().redirect_request(req, fp, code, msg, response_headers, newurl)
    _check(cancel)
    request = Request(_allowed_url(url, assets=assets), method=method, headers={
        "User-Agent": "VideoProjectManager-source-updater/1", "Accept-Encoding": "identity", **(headers or {})})
    started = time.monotonic()
    try:
        with build_opener(Redirect()).open(request, timeout=30) as response:
            final_url = _allowed_url(response.url, assets=assets)
            if response.headers.get("Retry-After"):
                raise SourceUpdateError("Máy chủ cập nhật yêu cầu chờ; hãy thử lại sau.", "SERVER_WAIT",
                                        retry_after=_retry_after(response.headers["Retry-After"]))
            data = bytearray()
            if method != "HEAD":
                while True:
                    _check(cancel)
                    if time.monotonic() - started > 180:
                        raise SourceUpdateError("Tải gói cập nhật quá thời gian chờ.", "UPDATE_TIMEOUT")
                    part = response.read(min(65536, maximum + 1 - len(data)))
                    if not part:
                        break
                    data.extend(part)
                    if len(data) > maximum:
                        raise SourceUpdateError("Gói cập nhật vượt giới hạn kích thước.", "UPDATE_LIMIT")
            return {"body": bytes(data), "url": final_url, "status": response.status,
                    "headers": {key.lower(): value for key, value in response.headers.items()}}
    except HTTPError as error:
        if error.code in (403, 429, 503):
            raise SourceUpdateError("Máy chủ cập nhật đang từ chối hoặc yêu cầu chờ; giữ bản hiện tại.", "SERVER_WAIT",
                                    retry_after=_retry_after(error.headers.get("Retry-After"))) from None
        raise SourceUpdateError("Chưa tải được bản phát hành chính thức; giữ bản hiện tại.", "UPDATE_HTTP") from None
    except (URLError, OSError, TimeoutError):
        raise SourceUpdateError("Không kết nối được kênh cập nhật chính thức; giữ bản hiện tại.", "UPDATE_NETWORK") from None


def _version_tuple(value):
    return tuple(int(part) for part in value.lstrip("v").split(".")) + (0,) * (3 - len(value.lstrip("v").split(".")))


def _release_from_checksums(tag, body):
    if len(tag) > 32 or not TAG.fullmatch(tag):
        raise SourceUpdateError("Phiên bản nguồn mới chưa tương thích với trình cập nhật.", "INCOMPATIBLE")
    entries = {}
    for line in body.decode("utf-8-sig").splitlines():
        match = re.fullmatch(r"([a-fA-F0-9]{64})\s+\*?([^/\\\r\n]+)", line.strip())
        if match:
            name = match[2]
            if name in entries:
                raise SourceUpdateError("Danh sách kiểm tra gói cập nhật bị trùng.", "INVALID_RELEASE")
            entries[name] = match[1].lower()
    matches = [(name, digest) for name, digest in entries.items()
               if (found := re.fullmatch(r"hongguo-drama-([0-9]+\.[0-9]+(?:\.[0-9]+)?)-source\.zip", name))
               and _version_tuple(found[1]) == _version_tuple(tag)]
    if len(matches) != 1:
        raise SourceUpdateError("Bản phát hành chưa có gói SDK nguồn tương thích kèm SHA256.", "INCOMPATIBLE")
    name, digest = matches[0]
    return {"version": tag.lstrip("v"), "tag": tag, "archive_name": name,
            "archive_url": f"{REPOSITORY}/releases/download/{tag}/{name}", "archive_sha256": digest,
            "release_url": f"{REPOSITORY}/releases/tag/{tag}", "integrity": "HTTPS + SHA256 do nhà phát hành công bố"}


def _archive_files(data):
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
        infos = archive.infolist()
        if len(infos) > 15000 or sum(info.file_size for info in infos) > 256 * 1024 * 1024:
            raise ValueError()
        files = {}
        roots = set()
        for info in infos:
            path = Path(info.filename.replace("\\", "/"))
            if (info.filename.startswith(("/", "\\")) or "//" in info.filename or "\\" in info.filename
                    or path.is_absolute() or ".." in path.parts or ":" in info.filename
                    or (info.external_attr >> 16) & 0o170000 == 0o120000):
                raise ValueError()
            if info.is_dir():
                continue
            if len(path.parts) < 2:
                raise ValueError()
            roots.add(path.parts[0])
            name = "/".join(path.parts[1:])
            if name in files:
                raise ValueError()
            files[name] = info
        if len(roots) != 1:
            raise ValueError()
        return archive, files
    except (ValueError, zipfile.BadZipFile):
        raise SourceUpdateError("Gói nguồn cập nhật không hợp lệ hoặc chứa đường dẫn không an toàn.", "INVALID_ARCHIVE") from None


def _asset_constants(source):
    constants = {}
    names = {"APK", "APK_SIZE", "CONFIG_OFFSET", "IMAGE_NAME", "CONFIG_NAME", "FILES", "PARTS"}
    class ReplaceNames(ast.NodeTransformer):
        def visit_Name(self, node):
            return ast.copy_location(ast.Constant(constants[node.id]), node) if node.id in constants else node
    try:
        for statement in ast.parse(source).body:
            if isinstance(statement, ast.Assign) and len(statement.targets) == 1 and isinstance(statement.targets[0], ast.Name):
                name = statement.targets[0].id
                if name in names:
                    constants[name] = ast.literal_eval(ReplaceNames().visit(statement.value))
        if set(constants) != names or set(constants["FILES"]) != {"libmetasec_ml.so", "sdk-app-config.encoded"}:
            raise ValueError()
        _allowed_url(constants["APK"], assets=True)
        if type(constants["APK_SIZE"]) is not int or not 1 <= constants["APK_SIZE"] <= 1024 ** 3:
            raise ValueError()
        for name, pair in constants["FILES"].items():
            size, digest = pair
            start, packed_size, packed_digest, unpacked = constants["PARTS"][name]
            if (type(size) is not int or not 1 <= size <= 16 * 1024 * 1024 or not HEX.fullmatch(digest) or
                    any(type(item) is not int for item in (start, packed_size, unpacked)) or
                    not 0 <= start < constants["APK_SIZE"] or not 1 <= packed_size <= 16 * 1024 * 1024 or
                    start + packed_size > constants["APK_SIZE"] or not 1 <= unpacked <= 32 * 1024 * 1024 or not HEX.fullmatch(packed_digest)):
                raise ValueError()
        if type(constants["CONFIG_OFFSET"]) is not int or constants["CONFIG_OFFSET"] < 0:
            raise ValueError()
    except (SyntaxError, ValueError, TypeError, KeyError, RecursionError):
        raise SourceUpdateError("SDK mới đã đổi định dạng tài nguyên; cần bản ứng dụng tương thích.", "INCOMPATIBLE") from None
    return constants


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _verify_runtime(runtime, cancel=None):
    try:
        records = json.loads((runtime / "source-manifest.json").read_text(encoding="utf-8-sig"))
        if not isinstance(records, list) or len(records) > 10000:
            raise ValueError()
        seen = set()
        for record in records:
            _check(cancel)
            name = record["file"]
            relative = Path(name)
            if (not isinstance(name, str) or name in seen or relative.is_absolute() or ".." in relative.parts
                    or ":" in name or not relative.parts):
                raise ValueError()
            seen.add(name)
            path = runtime / relative
            if any(part.is_symlink() for part in (path, *path.parents) if part != runtime.parent):
                raise ValueError()
            if (not path.resolve().is_relative_to(runtime.resolve()) or not path.is_file()
                    or path.stat().st_size != record["bytes"] or _digest(path.read_bytes()) != record["sha256"]):
                raise ValueError()
        actual_helper = set()
        for path in (runtime / "sdk_helper").rglob("*"):
            if path.is_symlink():
                raise ValueError()
            if path.is_file():
                actual_helper.add(path.relative_to(runtime).as_posix())
        if actual_helper != {name for name in seen if name.startswith("sdk_helper/")}:
            raise ValueError()
    except (OSError, ValueError, KeyError, TypeError):
        raise SourceUpdateError("Bộ nguồn đã thay đổi hoặc thiếu tệp kiểm tra toàn vẹn; không áp dụng.", "RUNTIME_INTEGRITY") from None


def _manifest(runtime):
    path = runtime / "source-manifest.json"
    records = json.loads(path.read_text(encoding="utf-8-sig"))
    mapped = {record["file"]: record for record in records}
    if len(mapped) != len(records):
        raise SourceUpdateError("Bộ nguồn nền có manifest trùng lặp.", "BASE_INTEGRITY")
    prefixes = ("sdk_helper/", "sdk_vendor/", "sdk_assets/", "sdk_licenses/")
    for name in list(mapped):
        if name.startswith(prefixes):
            del mapped[name]
    for prefix in prefixes:
        for file in sorted((runtime / prefix).rglob("*")):
            if file.is_symlink():
                raise SourceUpdateError("Bộ nguồn chứa liên kết không được hỗ trợ.", "BASE_INTEGRITY")
            if file.is_file():
                name = file.relative_to(runtime).as_posix()
                data = file.read_bytes()
                mapped[name] = {"file": name, "sha256": _digest(data), "bytes": len(data), "url": "verified-upstream-sdk-release"}
    path.write_text(json.dumps(list(mapped.values()), ensure_ascii=False, indent=2)+"\n", encoding="utf-8")
    return _digest(path.read_bytes())


def _run_offline(runtime, cancel=None):
    # Validate the local 8+2 batch integration as well as the real SDK digest.
    # run_path imports only this application's unchanged helper; upstream code
    # has already passed the official archive and per-file integrity checks.
    contract = ("import runpy,sys; n=runpy.run_path(sys.argv[1]); u=n['upstream']; "
                "ids=[str(7710253370904169534+i) for i in range(8)]; "
                "assert u.normalize_videos(ids)==ids; "
                "assert callable(u.prepare_playback_batch_v5) and callable(u.prepare_bootstrap); "
                "n['offline_test']()")
    process = subprocess.Popen([str(runtime / "sdk_helper/python.exe"), "-I", "-B", "-c", contract,
        str(runtime / "sdk_helper/sdk_playback_helper.py")], cwd=runtime,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    output = bytearray(); oversized = threading.Event()
    def read():
        for chunk in iter(lambda: process.stdout.read(1024), b""):
            output.extend(chunk)
            if len(output) > 65536:
                oversized.set(); process.terminate(); break
    reader = threading.Thread(target=read, daemon=True); reader.start()
    try:
        end = time.monotonic() + 35
        while process.poll() is None:
            _check(cancel)
            if time.monotonic() > end:
                raise SourceUpdateError("SDK mới không hoàn tất kiểm tra ngoại tuyến.", "OFFLINE_FAILED")
            threading.Event().wait(.05)
        reader.join(1)
        try:
            value = json.loads(output)
        except (ValueError, UnicodeError):
            value = {}
        if process.returncode != 0 or oversized.is_set() or value.get("ok") is not True or value.get("offline") is not True:
            raise SourceUpdateError("SDK mới chưa vượt qua kiểm tra ngoại tuyến; giữ bản cũ.", "OFFLINE_FAILED")
    finally:
        if process.poll() is None:
            process.terminate()
            try: process.wait(timeout=3)
            except subprocess.TimeoutExpired: process.kill(); process.wait(timeout=3)
        process.stdout.close()


def _probe(runtime, video_id, cancel=None):
    from hongguo_download_source import PlaybackClient
    # Test the SDK being updated, never qualify it using another provider.
    client = PlaybackClient(runtime_override=runtime, provider="sdk")
    finished = threading.Event()
    def watch():
        while not finished.wait(.1):
            if cancel is not None and cancel.is_set():
                client.close()
    thread = threading.Thread(target=watch, daemon=True); thread.start()
    try:
        _check(cancel)
        media = client.resolve(video_id, quality="prefer1080")
        _check(cancel)
        if not isinstance(media, dict) or media.get("vid") != video_id or media.get("source") != "app":
            raise SourceUpdateError("SDK mới chưa trả đúng tập phim kiểm tra.", "PROBE_FAILED")
        # No media URL, content key, device identifier or upstream exception is saved.
        return {"video_id": video_id, "quality": media.get("quality", ""), "verified_at": time.time()}
    except SourceUpdateCancelled:
        raise
    except Exception as error:
        _check(cancel)
        delay = getattr(error, "retry_after", 0)
        if not delay and (getattr(error, "retry_after_present", False)
                          or getattr(error, "status", None) in (401, 403, 429, 503)
                          or getattr(error, "code", "") in ("SECURITY_BLOCKED", "BUSINESS_REJECTED")):
            delay = 6 * 3600
        raise SourceUpdateError("SDK mới chưa đọc được tập phim kiểm tra; giữ nguyên bộ nguồn đang dùng.",
                                "PROBE_FAILED", retry_after=delay) from None
    finally:
        finished.set(); client.close(); thread.join(1)


def _copy_runtime(base, destination, cancel):
    for source in base.rglob("*"):
        _check(cancel)
        if source.is_symlink():
            raise SourceUpdateError("Bộ nguồn nền chứa liên kết không được hỗ trợ.", "BASE_INTEGRITY")
        relative = source.relative_to(base)
        if "__pycache__" in relative.parts or source.suffix == ".pyc":
            continue
        target = destination / relative
        if source.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        elif source.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)


def _update_assets(runtime, constants, fetch, cancel):
    for name, (size, digest) in constants["FILES"].items():
        _check(cancel)
        target = runtime / "sdk_assets" / name
        data = target.read_bytes() if target.exists() else b""
        if len(data) != size or _digest(data) != digest:
            start, packed_size, packed_digest, unpacked = constants["PARTS"][name]
            end = start + packed_size - 1
            result = fetch(constants["APK"], maximum=packed_size, cancel=cancel, assets=True,
                           headers={"Range": f"bytes={start}-{end}"})
            packed, headers = result["body"], result["headers"]
            if (result["status"] != 206 or headers.get("content-range") != f"bytes {start}-{end}/{constants['APK_SIZE']}"
                    or headers.get("content-encoding", "identity") != "identity"
                    or len(packed) != packed_size or _digest(packed) != packed_digest):
                raise SourceUpdateError("Tài nguyên SDK không khớp kiểm tra toàn vẹn.", "ASSET_INTEGRITY")
            decoder = zlib.decompressobj(-15)
            try:
                expanded = decoder.decompress(packed, unpacked + 1)
            except zlib.error:
                raise SourceUpdateError("Tài nguyên SDK có định dạng không hợp lệ.", "ASSET_INTEGRITY") from None
            if (len(expanded) != unpacked or not decoder.eof or decoder.unused_data or decoder.unconsumed_tail):
                raise SourceUpdateError("Tài nguyên SDK vượt giới hạn hoặc thiếu dữ liệu.", "ASSET_INTEGRITY")
            offset = constants["CONFIG_OFFSET"] if name == constants["CONFIG_NAME"] else 0
            data = expanded[offset:offset + size]
            if len(data) != size or _digest(data) != digest:
                raise SourceUpdateError("Tài nguyên SDK không khớp SHA256 đã công bố.", "ASSET_INTEGRITY")
        for prefix in ("sdk_assets", "sdk_helper/sdk_assets"):
            path = runtime / prefix / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)


class SourceUpdater:
    """Stage official SDK vendor changes; retain the application's tested wrapper."""
    def __init__(self, data_dir, base_runtime, *, fetch=None, offline_test=None, probe=None):
        self.root = update_root(data_dir)
        if is_link(self.root):
            raise SourceUpdateError("Thư mục cập nhật nguồn không hợp lệ.", "INVALID_LOCATION")
        self.base_runtime = Path(base_runtime).resolve()
        self._fetch = fetch or _fetch
        self._offline_test = offline_test or _run_offline
        self._probe = probe or _probe
        self._lock = threading.RLock()

    def _settings(self):
        try:
            return read_json(self.root / "settings.json")
        except (OSError, ValueError, TypeError):
            return {}

    def _save_settings(self, **changes):
        state = self._settings()
        state.update(changes)
        _atomic_json(self.root / "settings.json", state)

    def _check_cooldown(self):
        try:
            remaining = float(self._settings().get("server_wait_until", 0)) - time.time()
        except (ValueError, TypeError):
            remaining = 0
        if remaining > 0:
            raise SourceUpdateError("Máy chủ đã yêu cầu chờ; bộ nguồn hiện tại vẫn được giữ nguyên.",
                                    "SERVER_WAIT", retry_after=min(remaining, 31 * 86400))

    def _remember_error(self, error):
        changes = {"message": error.public_message}
        if error.retry_after:
            changes["server_wait_until"] = time.time() + error.retry_after
        self._save_settings(**changes)

    def _base_version(self):
        try:
            provenance = read_json(self.base_runtime / "sdk_helper/PROVENANCE.json")
            if provenance.get("upstream_commit") == BASELINE_COMMIT:
                return {"version": BASELINE_VERSION, "archive_sha256": BASELINE_ARCHIVE}
        except (OSError, ValueError, TypeError):
            pass
        return {"version": "đi kèm ứng dụng", "archive_sha256": ""}

    def _active(self):
        try:
            pointer = read_json(self.root / "active.json")
            runtime, metadata = version_metadata(self.root, pointer.get("active"), self.base_runtime)
            if pointer.get("schema") != 1 or pointer.get("manifest_sha256") != metadata["manifest_sha256"]:
                raise ValueError()
            return pointer, metadata
        except (OSError, ValueError, KeyError, TypeError):
            return {}, self._base_version()

    def status(self):
        with self._lock:
            settings = self._settings()
            pointer, metadata = self._active()
            previous = pointer.get("previous")
            previous_version = None
            if previous == "bundled":
                previous_version = self._base_version()["version"]
            elif previous:
                try:
                    _, previous_metadata = version_metadata(self.root, previous, self.base_runtime)
                    previous_version = previous_metadata["version"]
                except (OSError, ValueError, KeyError, TypeError):
                    pass
            return {"version": metadata["version"], "auto_enabled": settings.get("auto_enabled", True) is True,
                    "previous_version": previous_version, "last_check": settings.get("last_check", 0),
                    "available_version": settings.get("available_version"),
                    "message": settings.get("message") or f"Nguồn đang dùng: {metadata['version']}"}

    def set_auto_enabled(self, enabled):
        with self._lock:
            self._save_settings(auto_enabled=bool(enabled))
        return self.status()

    def due(self, interval_hours=6):
        state = self.status()
        try:
            self._check_cooldown()
            elapsed = time.time() - float(state["last_check"])
            return state["auto_enabled"] and elapsed >= max(1, float(interval_hours)) * 3600
        except (ValueError, TypeError):
            return state["auto_enabled"]
        except SourceUpdateError:
            return False

    def check(self, *, force=False, cancel=None, progress=None):
        with self._lock:
            self._check_cooldown()
            self._save_settings(last_check=time.time())
            if progress:
                progress("Đang kiểm tra bản phát hành nguồn chính thức…")
            try:
                result = self._fetch(REPOSITORY + "/releases/latest", maximum=0, method="HEAD", cancel=cancel)
                prefix = REPOSITORY + "/releases/tag/"
                if not result["url"].startswith(prefix):
                    raise SourceUpdateError("Kênh phát hành không trả về phiên bản được hỗ trợ.", "INVALID_RELEASE")
                tag = result["url"][len(prefix):]
                if not TAG.fullmatch(tag):
                    raise SourceUpdateError("Phiên bản nguồn mới chưa được hỗ trợ.", "INCOMPATIBLE")
                checksums = self._fetch(f"{REPOSITORY}/releases/download/{tag}/SHA256SUMS.txt", maximum=128 * 1024, cancel=cancel)
                release = _release_from_checksums(tag, checksums["body"])
                _, current = self._active()
                available = release["archive_sha256"] != current.get("archive_sha256")
                if TAG.fullmatch(current["version"]) and _version_tuple(release["version"]) < _version_tuple(current["version"]):
                    available = False
                suppressed = not force and release["archive_sha256"] == self._settings().get("suppressed_archive")
                if suppressed:
                    available = False
                message = ("Bản nguồn này đã được quay lại; tự cập nhật sẽ chờ bản mới hơn." if suppressed else
                           f"Có bộ nguồn {release['version']} mới; cần thử trên một tập phim trước khi áp dụng." if available else
                           f"Đang dùng bộ nguồn mới nhất ({current['version']}); chưa có bản mới để áp dụng.")
                release.update(available=available, message=message, suppressed=suppressed)
                self._save_settings(available_version=release["version"] if available else None, message=message)
                return release
            except SourceUpdateError as error:
                self._remember_error(error)
                raise

    @staticmethod
    def _validate_release(release):
        tag = release.get("tag", "")
        if not isinstance(tag, str) or not TAG.fullmatch(tag):
            raise SourceUpdateError("Thông tin bản phát hành không hợp lệ.", "INVALID_RELEASE")
        name, digest = release.get("archive_name", ""), release.get("archive_sha256", "")
        expected = _release_from_checksums(tag, f"{digest}  {name}".encode())
        if (release.get("archive_url") != expected["archive_url"] or release.get("version") != expected["version"]
                or release.get("release_url") != expected["release_url"]):
            raise SourceUpdateError("Gói cập nhật không thuộc bản phát hành chính thức.", "INVALID_RELEASE")
        return expected

    def prepare(self, release, *, probe_vid=None, cancel=None, progress=None, can_probe=None):
        with self._lock:
            self._check_cooldown()
            if not isinstance(probe_vid, str) or not ID_PATTERN.fullmatch(probe_vid):
                raise SourceUpdateError("Cần một tập phim trong hàng đợi để thử nguồn trước khi áp dụng.", "PROBE_REQUIRED")
            release = self._validate_release(release)
            _check(cancel)
            version_id = f"v{release['version']}-{release['archive_sha256'][:12]}-{uuid.uuid4().hex}"
            # Windows may lock a newly copied executable while scanning it. A
            # version is staged at its final unique path, without update.json;
            # only the small validated metadata and active pointer are published.
            stage = self.root / "versions" / version_id
            prepared = False
            owned = False
            try:
                if progress:
                    progress("Đang tải và đối chiếu SHA256 gói SDK chính thức…")
                response = self._fetch(release["archive_url"], maximum=MAX_ARCHIVE, cancel=cancel)
                data = response["body"]
                if _digest(data) != release["archive_sha256"]:
                    raise SourceUpdateError("Gói SDK không khớp SHA256 của nhà phát hành; không áp dụng.", "ARCHIVE_INTEGRITY")
                archive, files = _archive_files(data)
                contract = base_contract(self.base_runtime)
                versions = self.root / "versions"
                if is_link(self.root) or is_link(versions) or not versions.resolve().is_relative_to(self.root.resolve()):
                    raise SourceUpdateError("Thư mục cập nhật nguồn không hợp lệ.", "INVALID_LOCATION")
                versions.mkdir(parents=True, exist_ok=True)
                stage.mkdir(exist_ok=False)
                owned = True
                runtime = stage / "runtime"
                runtime.mkdir()
                _copy_runtime(self.base_runtime, runtime, cancel)
                with archive:
                    for source in sorted((self.base_runtime / "sdk_vendor").rglob("*")):
                        if not source.is_file() or source.suffix not in (".py", ".json") or "__pycache__" in source.parts:
                            continue
                        relative = source.relative_to(self.base_runtime / "sdk_vendor").as_posix()
                        info = files.get("scripts/sdk-playback/" + relative)
                        if info is None or info.file_size > 2 * 1024 * 1024:
                            raise SourceUpdateError("SDK mới đã đổi cấu trúc; cần bản ứng dụng tương thích.", "INCOMPATIBLE")
                        contents = archive.read(info)
                        if source.suffix == ".py":
                            try:
                                ast.parse(contents)
                            except (SyntaxError, ValueError):
                                raise SourceUpdateError("Mã SDK mới chưa tương thích với ứng dụng.", "INCOMPATIBLE") from None
                        for prefix in ("sdk_vendor", "sdk_helper/sdk_vendor"):
                            (runtime / prefix / relative).write_bytes(contents)
                    license_info = files.get("LICENSE")
                    if license_info is None or license_info.file_size > 1024 * 1024:
                        raise SourceUpdateError("Gói nguồn thiếu giấy phép phân phối.", "INVALID_ARCHIVE")
                    (runtime / "sdk_licenses/UPDATED-UPSTREAM-LICENSE.txt").write_bytes(archive.read(license_info))
                constants = _asset_constants((runtime / "sdk_vendor/vendor/phone_account/phone_sdk_assets_v5.py").read_bytes())
                _update_assets(runtime, constants, self._fetch, cancel)
                source_notice = (f"Source: {release['archive_url']}\nSHA256: {release['archive_sha256']}\n"
                                 "Verified by HTTPS and publisher SHA256SUMS, not a signed SDK update.\n"
                                 "Local wrappers, embedded Python and dependencies retained.\n")
                (runtime / "sdk_vendor/SOURCE.md").write_text(source_notice, encoding="utf-8")
                (runtime / "sdk_helper/sdk_vendor/SOURCE.md").write_text(source_notice, encoding="utf-8")
                (stage / release["archive_name"]).write_bytes(data)
                manifest = _manifest(runtime)
                _verify_runtime(runtime, cancel)
                if progress:
                    progress("Đang kiểm tra SDK ngoại tuyến và khả năng tương thích…")
                self._offline_test(runtime, cancel)
                _check(cancel)
                if progress:
                    progress("Đang thử đúng một tập phim trong hàng đợi bằng SDK mới…")
                if can_probe is not None:
                    try:
                        allowed = bool(can_probe())
                    except Exception:
                        allowed = False
                    if not allowed:
                        raise SourceUpdateError("Hàng đợi đang chờ máy chủ hoặc bị từ chối truy cập; chưa thử hay áp dụng nguồn mới.", "PROBE_DEFERRED")
                _check(cancel)
                probe = self._probe(runtime, probe_vid, cancel)
                _check(cancel)
                if (not isinstance(probe, dict) or probe.get("video_id") != probe_vid or not probe.get("verified_at")):
                    raise SourceUpdateError("SDK mới chưa xác nhận đúng tập phim kiểm tra.", "PROBE_FAILED")
                if base_contract(self.base_runtime) != contract:
                    raise SourceUpdateError("Ứng dụng nền vừa thay đổi; hãy kiểm tra cập nhật nguồn lại.", "BASE_CHANGED")
                _verify_runtime(runtime, cancel)
                metadata = {**release, "schema": 1, "validated": True, "base_contract": contract,
                            "manifest_sha256": manifest, "prepared_at": time.time(),
                            "probe": {"video_id": probe_vid, "quality": str(probe.get("quality", ""))[:32],
                                      "verified_at": probe["verified_at"]}}
                _atomic_json(stage / "update.json", metadata)
                prepared = True
                return {"version_id": version_id, "version": release["version"], "manifest_sha256": manifest,
                        "base_contract": contract, "validated": True, "runtime": str(stage / "runtime")}
            except SourceUpdateError as error:
                self._remember_error(error)
                raise
            except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile, RuntimeError):
                _check(cancel)
                raise SourceUpdateError("Chưa tạo được bộ nguồn tương thích; giữ nguyên bản đang dùng.", "PREPARE_FAILED") from None
            finally:
                if owned and not prepared and stage.exists():
                    if stage.resolve().is_relative_to((self.root / "versions").resolve()):
                        # Cleanup cannot turn the original safe error into a
                        # raw Windows path/permission exception. No validation
                        # metadata or active pointer exists for this directory.
                        shutil.rmtree(stage, ignore_errors=True)

    def activate(self, candidate, *, cancel=None):
        with self._lock:
            _check(cancel)
            try:
                version_id = candidate["version_id"]
                runtime, metadata = version_metadata(self.root, version_id, self.base_runtime)
                _verify_runtime(runtime, cancel)
                if (candidate.get("manifest_sha256") != metadata["manifest_sha256"]
                        or not metadata.get("probe", {}).get("verified_at")):
                    raise ValueError()
                old, current = self._active()
                if TAG.fullmatch(current["version"]) and _version_tuple(metadata["version"]) < _version_tuple(current["version"]):
                    raise ValueError()
                _check(cancel)
                _atomic_json(self.root / "active.json", {"schema": 1, "active": version_id,
                    "manifest_sha256": metadata["manifest_sha256"], "previous": old.get("active") or "bundled"})
                self._save_settings(message=f"Đã áp dụng bộ nguồn {metadata['version']}; dùng từ lượt lấy nguồn tiếp theo.",
                                    available_version=None, suppressed_archive=None)
                return self.status()
            except (OSError, ValueError, KeyError, TypeError):
                raise SourceUpdateError("Bộ nguồn chưa được kiểm tra hoặc không còn tương thích; không áp dụng.", "INVALID_CANDIDATE") from None

    def rollback(self):
        with self._lock:
            pointer, current = self._active()
            previous = pointer.get("previous")
            if not previous:
                raise SourceUpdateError("Chưa có bộ nguồn trước để quay lại.", "NO_PREVIOUS")
            try:
                if previous == "bundled":
                    value = {"schema": 1, "active": None, "previous": None}
                else:
                    runtime, metadata = version_metadata(self.root, previous, self.base_runtime)
                    _verify_runtime(runtime)
                    value = {"schema": 1, "active": previous, "manifest_sha256": metadata["manifest_sha256"], "previous": None}
                _atomic_json(self.root / "active.json", value)
                self._save_settings(suppressed_archive=current["archive_sha256"], available_version=None,
                                    message="Đã quay lại bộ nguồn trước; tự cập nhật sẽ chờ bản mới hơn.")
                return self.status()
            except (OSError, ValueError, KeyError, TypeError):
                raise SourceUpdateError("Không mở được bộ nguồn trước; vẫn giữ bản hiện tại.", "ROLLBACK_FAILED") from None
