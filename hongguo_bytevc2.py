"""Convert local ByteVC2 input with the pinned, network-disabled media helper.

CLI behavior follows jackotom/hongguo-drama, frozen b364419c2b81da3a7e28fd637011aaff9b8acf2c,
src/native/bytevc2.js. This implementation preserves source files and publishes
only to a previously absent target. Content keys and native diagnostics are not logged.
"""
from __future__ import annotations

import hashlib
import errno
import json
import math
import os
from pathlib import Path
import queue
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid

from hongguo_download_transfer import DownloadCancelled, DownloadError, _cancelled


def _conversion_capacity() -> int:
    # Each helper has a decoder, two encoder threads and lookahead work.
    # Reserve headroom for validation, downloads and the interactive desktop.
    return min(2, max(1, (os.cpu_count() or 1) // 6))


MAX_CONVERSIONS = _conversion_capacity()
_CONVERSION_SLOTS = threading.BoundedSemaphore(MAX_CONVERSIONS)
_STALL_TIMEOUT_SECONDS = 180.0
_HARDWARE_PROBE_TIMEOUT_SECONDS = 12.0
_HARDWARE_CACHE_SECONDS = 300.0
_HARDWARE_CACHE = {}
_HARDWARE_CACHE_LOCK = threading.Lock()

# Diagnostics are classified in memory only: native messages can contain a
# content key, local paths or details of a private source.
_TERMINAL_DIAGNOSTIC = re.compile(
    r"Error opening input|Error reading input|Invalid data found|moov atom not found|"
    r"No such file|Permission denied|No space left|Read-only file system|Disk quota|"
    r"Input/output error|File too large|Cannot allocate memory|Out of memory|"
    r"Error while decoding|Error submitting packet|corrupt|decryption", re.I)
_ENCODER_DIAGNOSTIC = re.compile(
    r"Unknown encoder.*h264_nvenc|h264_nvenc[^\n]*(?:error|failed)|"
    r"Error while opening encoder|Cannot load (?:nvcuda|libcuda|nvEncodeAPI|libnvidia-encode)|"
    r"No (?:NVENC )?capable devices found|Driver does not support|"
    r"minimum required Nvidia driver|OpenEncodeSessionEx failed|InitializeEncoder failed", re.I)


class _HardwareEncoderUnavailable(Exception):
    """Private control flow; carries no native diagnostic or command line."""


def _hardware_failure(diagnostics: str) -> bool:
    return not _TERMINAL_DIAGNOSTIC.search(diagnostics) and bool(_ENCODER_DIAGNOSTIC.search(diagnostics))


def _video_encoder_args(encoder: str) -> list[str]:
    if encoder == "h264_nvenc":
        return ["-c:v", encoder, "-preset", "p4", "-rc", "vbr", "-cq", "18", "-b:v", "0",
                "-pix_fmt", "yuv420p", "-threads:v", "2"]
    return ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
            "-threads:v", "2", "-x264-params", "lookahead_threads=1"]


def _hardware_cache_key(executable: Path):
    executable = executable.resolve()
    identity = executable.stat()
    return str(executable), identity.st_size, identity.st_mtime_ns


def _remember_hardware(executable: Path, available: bool):
    with _HARDWARE_CACHE_LOCK:
        if len(_HARDWARE_CACHE) >= 16:
            _HARDWARE_CACHE.clear()
        _HARDWARE_CACHE[_hardware_cache_key(executable)] = (available, time.monotonic())


def _read_private_diagnostics(stream, diagnostics):
    try:
        while block := stream.read(4096):
            diagnostics[0] = (diagnostics[0] + block.decode("utf-8", "replace"))[-65536:]
    except (OSError, ValueError):
        pass


def _close_child(process, readers):
    if process is None:
        return
    _stop_process(process)
    for reader, stream in readers:
        if reader is not None:
            reader.join(timeout=1)
        if stream is not None and (reader is None or not reader.is_alive()):
            try:
                stream.close()
            except (OSError, ValueError):
                pass


def _nvenc_available(executable: Path, source: Path, key: str, cancel=None) -> bool:
    """Probe real local input once per helper/5 minutes, never synthetic codecs.

    Unsupported GPUs select CPU. A stalled/cancelled probe or bad input is a
    terminal failure; retrying the same decoder in software cannot repair it.
    """
    _cancelled(cancel)
    manifest = json.loads((executable.parent / "tool-manifest.json").read_text(encoding="utf-8"))
    if "h264_nvenc" not in manifest.get("capabilities", {}).get("encoders", []):
        return False
    with _HARDWARE_CACHE_LOCK:
        cached = _HARDWARE_CACHE.get(_hardware_cache_key(executable))
        if cached is not None and time.monotonic() - cached[1] < _HARDWARE_CACHE_SECONDS:
            return cached[0]
    args = [str(executable), "-hide_banner", "-nostdin", "-loglevel", "error", "-xerror",
            "-protocol_whitelist", "file,pipe", "-filter_threads", "1", "-threads:v", "1",
            *(["-decryption_key", key] if key else []), "-i", str(source),
            "-t", "1", "-frames:v", "12", "-map", "0:v:0", "-an", *_video_encoder_args("h264_nvenc"),
            "-progress", "pipe:1", "-nostats", "-f", "null", "-"]
    process = None
    readers = []
    diagnostics, progress = [""], [""]
    try:
        _cancelled(cancel)
        process = subprocess.Popen(args, shell=False, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
                                   | getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0))
        for stream, data in ((process.stdout, progress), (process.stderr, diagnostics)):
            reader = threading.Thread(target=_read_private_diagnostics, args=(stream, data), daemon=True)
            readers.append((reader, stream))
            reader.start()
        started = time.monotonic()
        while process.poll() is None:
            _cancelled(cancel)
            if time.monotonic() - started > _HARDWARE_PROBE_TIMEOUT_SECONDS:
                raise DownloadError("Kiểm tra GPU chuyển ByteVC2 quá thời gian; file nguồn được giữ để thử lại.")
            if cancel is not None:
                cancel.wait(0.05)
            else:
                time.sleep(0.05)
        for reader, _ in readers:
            reader.join(timeout=1)
        _cancelled(cancel)
        if time.monotonic() - started > _HARDWARE_PROBE_TIMEOUT_SECONDS:
            raise DownloadError("Kiểm tra GPU chuyển ByteVC2 quá thời gian; file nguồn được giữ để thử lại.")
        if _TERMINAL_DIAGNOSTIC.search(diagnostics[0]):
            raise DownloadError("Không đọc được video ByteVC2 khi kiểm tra GPU; file nguồn được giữ để thử lại.")
        if process.returncode == 0 and re.search(r"^frame=\s*[1-9]\d*\s*$", progress[0], re.M):
            _remember_hardware(executable, True)
            return True
        if _hardware_failure(diagnostics[0]):
            _remember_hardware(executable, False)
            return False
        raise DownloadError("Không hoàn tất được kiểm tra GPU ByteVC2; file nguồn được giữ để thử lại.")
    except OSError:
        raise DownloadError("Không khởi động được bộ chuyển video ByteVC2.") from None
    finally:
        _close_child(process, readers)


def runtime_dir() -> Path:
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)) / "bytevc2_runtime"


def _verified_executable(cancel=None) -> Path:
    root = runtime_dir().resolve()
    try:
        manifest_path = root / "tool-manifest.json"
        if manifest_path.stat().st_size > 65536:
            raise ValueError()
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        name, expected = manifest.get("executable"), manifest.get("sha256")
        if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", name)
                or Path(name).name != name or name in (".", "..")
                or not isinstance(expected, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", expected)):
            raise ValueError()
        executable = (root / name).resolve()
        if executable.parent != root or not executable.is_file():
            raise ValueError()
        digest = hashlib.sha256()
        with executable.open("rb") as stream:
            while block := stream.read(1024 * 1024):
                _cancelled(cancel)
                digest.update(block)
        if digest.hexdigest() != expected.lower():
            raise ValueError()
        return executable
    except DownloadCancelled:
        raise
    except (OSError, ValueError, TypeError, AttributeError):
        raise DownloadError("Bộ chuyển video ByteVC2 bị thiếu hoặc không đúng bản đã kiểm tra; hãy dùng bản app đầy đủ.") from None


def _timeout_for_duration(duration: float) -> float:
    # CPU sharing changes wall time substantially. Advancing conversions retain
    # a generous total budget; a separate watchdog catches a stuck decoder.
    return min(7200.0, max(600.0, duration * 30.0))


def _stop_process(process):
    """Stop only the child we created; never include its private argv in errors."""
    try:
        if process.poll() is not None:
            return
        process.terminate()
        try:
            process.wait(timeout=2)
            return
        except subprocess.TimeoutExpired:
            pass
        process.kill()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
    except OSError:
        try:
            process.kill()
        except OSError:
            pass


def _cleanup_owned_output(work_dir: Path, output: Path, directory_identity) -> bool:
    """Retry transient Windows sharing locks, without touching foreign files.

    This best-effort cleanup never changes the conversion/cancellation outcome.
    A replaced directory, replaced output or nonempty directory is retained.
    """
    if output.parent != work_dir or output.name != "output.mp4" or not work_dir.name.startswith(".bytevc2-"):
        return False
    deadline = time.monotonic() + 3.0
    delay = 0.05
    output_identity = None
    inspected_output = removed_output = False
    while True:
        try:
            current = work_dir.lstat()
            if (not stat.S_ISDIR(current.st_mode)
                    or (current.st_dev, current.st_ino) != (directory_identity.st_dev, directory_identity.st_ino)):
                return False
            try:
                current_output = output.lstat()
            except FileNotFoundError:
                current_output = None
            if current_output is not None:
                identity = (current_output.st_dev, current_output.st_ino)
                if (not stat.S_ISREG(current_output.st_mode) or removed_output
                        or (inspected_output and identity != output_identity)):
                    return False
                output_identity = identity
                inspected_output = True
                try:
                    output.unlink()
                except FileNotFoundError:
                    pass
                removed_output = True
            inspected_output = True
            work_dir.rmdir()  # An extra/foreign file prevents removal; never recurse.
            return True
        except FileNotFoundError:
            return True
        except OSError as error:
            if error.errno in (errno.ENOTEMPTY, errno.EEXIST):
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(delay, remaining))
            if time.monotonic() >= deadline:
                return False
            delay = min(0.8, delay * 2)


def _cleanup_publish_staging(path: Path, identity) -> None:
    """Remove only the file created by this publisher, despite temporary locks."""
    deadline = time.monotonic() + 3.0
    delay = 0.05
    while True:
        try:
            current = path.lstat()
            if (not stat.S_ISREG(current.st_mode)
                    or (current.st_dev, current.st_ino) != (identity.st_dev, identity.st_ino)):
                return
            path.unlink()
            return
        except FileNotFoundError:
            return
        except OSError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(delay, remaining))
            if time.monotonic() >= deadline:
                return
            delay = min(0.8, delay * 2)


def _publish_output(output: Path, target: Path, cancel=None) -> None:
    """Publish without replacing another file or carrying a private Windows ACL.

    Python's private temporary directory has a restrictive Windows DACL. A
    same-volume rename retains that DACL, so copying *bytes* into a freshly
    created sibling is necessary for normal target-parent ACL inheritance.
    This also works over SMB with create/delete rights but no WRITE_DAC.
    """
    _cancelled(cancel)
    if os.name != "nt":
        os.link(output, target)
        output.unlink()
        return

    staging = target.parent / (".bytevc2-publish-" + uuid.uuid4().hex + ".tmp")
    identity = None
    try:
        # Normal exclusive file creation inherits the parent ACL. Do not use
        # copy2/CopyFile or change permissions on the private original output.
        with staging.open("xb") as destination:
            identity = os.fstat(destination.fileno())
            with output.open("rb") as source:
                source_identity = os.fstat(source.fileno())
                copied = 0
                while block := source.read(1024 * 1024):
                    _cancelled(cancel)
                    destination.write(block)
                    copied += len(block)
                if copied != source_identity.st_size or os.fstat(source.fileno()).st_size != copied:
                    raise OSError("Converted output changed during publication")
            _cancelled(cancel)
            destination.flush()
            os.fsync(destination.fileno())
        _cancelled(cancel)
        current = staging.lstat()
        if (not stat.S_ISREG(current.st_mode)
                or (current.st_dev, current.st_ino) != (identity.st_dev, identity.st_ino)):
            raise OSError("Publication staging file was replaced")
        # Windows rename is atomic and refuses an existing destination. The new
        # file keeps the inherited ACL from its final parent, not the workdir.
        os.rename(staging, target)
    finally:
        if identity is not None:
            _cleanup_publish_staging(staging, identity)


def _run_conversion_attempt(executable, source, output, key, duration, cancel, progress, encoder):
    process = reader = error_reader = None
    diagnostics = [""]
    try:
        # The pinned Windows BVC2 decoder can stall on real full-episode input
        # with its task executor enabled. One decoder thread selects its normal
        # synchronous executor; x264 still receives two encoding threads below.
        args = [str(executable), "-n", "-hide_banner", "-loglevel", "error", "-xerror",
                "-protocol_whitelist", "file,pipe", "-filter_threads", "1", "-threads:v", "1",
                *(["-decryption_key", key] if key else []), "-i", str(source),
                "-map", "0:v:0", "-map", "0:a?", *_video_encoder_args(encoder),
                "-c:a", "copy", "-movflags", "+faststart",
                "-progress", "pipe:1", "-nostats", "-f", "mp4", str(output)]
        _cancelled(cancel)
        try:
            process = subprocess.Popen(args, shell=False, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE if encoder == "h264_nvenc" else subprocess.DEVNULL,
                                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
                                       | getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0))
        except OSError:
            raise DownloadError("Không khởi động được bộ chuyển video ByteVC2.") from None
        if encoder == "h264_nvenc":
            error_reader = threading.Thread(target=_read_private_diagnostics,
                                            args=(process.stderr, diagnostics), daemon=True)
            error_reader.start()
        updates = queue.Queue(maxsize=32)

        def read_progress():
            try:
                while raw := process.stdout.readline(4096):
                    match = re.fullmatch(rb"out_time_us=(-?\d{1,18})\s*", raw)
                    if not match:
                        continue
                    seconds = int(match[1]) / 1_000_000
                    if not 0 <= seconds <= max(duration + 60, duration * 1.1):
                        continue
                    try:
                        updates.put_nowait(seconds)
                    except queue.Full:
                        try:
                            updates.get_nowait()
                        except queue.Empty:
                            pass
                        try:
                            updates.put_nowait(seconds)
                        except queue.Full:
                            pass
            except (OSError, ValueError):
                pass

        reader = threading.Thread(target=read_progress, name="ByteVC2Progress", daemon=True)
        reader.start()
        started = time.monotonic()
        last_progress = started
        timeout = _timeout_for_duration(duration)
        seconds = 0.0

        def drain_progress():
            nonlocal seconds, last_progress
            changed = False
            while True:
                try:
                    current = updates.get_nowait()
                except queue.Empty:
                    break
                if current > seconds:
                    seconds = current
                    changed = True
            if changed:
                last_progress = time.monotonic()
            if changed and progress is not None:
                progress(min(seconds, duration), duration)

        while process.poll() is None:
            _cancelled(cancel)
            drain_progress()
            if time.monotonic() - started > timeout:
                raise DownloadError("Chuyển video ByteVC2 vượt giới hạn thời gian tối đa; file nguồn được giữ để thử lại.")
            if time.monotonic() - last_progress > _STALL_TIMEOUT_SECONDS:
                raise DownloadError("Chuyển video ByteVC2 không tiến triển trong 180 giây; file nguồn được giữ để thử lại.")
            if cancel is not None:
                cancel.wait(0.05)
            else:
                time.sleep(0.05)
        reader.join(timeout=1)
        if error_reader is not None:
            error_reader.join(timeout=1)
        drain_progress()
        _cancelled(cancel)
        if time.monotonic() - started > timeout:
            raise DownloadError("Chuyển video ByteVC2 vượt giới hạn thời gian tối đa; file nguồn được giữ để thử lại.")
        if process.returncode != 0:
            if encoder == "h264_nvenc" and _hardware_failure(diagnostics[0]):
                raise _HardwareEncoderUnavailable()
            raise DownloadError("Không chuyển được video ByteVC2; file nguồn được giữ để thử lại.")
        if not output.is_file() or not output.stat().st_size or seconds < duration - 1:
            raise DownloadError("Video ByteVC2 chuyển chưa đủ thời lượng; chưa đánh dấu tải xong.")
        return seconds
    finally:
        if process is not None:
            _close_child(process, [(reader, process.stdout),
                                   (error_reader, getattr(process, "stderr", None))])


def convert_bytevc2(source, target, key, cancel=None, expected_duration=0, *, progress=None) -> float:
    """Return measured output seconds; the caller must verify the resulting MP4.

    ``progress(done_seconds, expected_duration)`` is conversion time, never
    network bytes. One to two converters share a CPU-based process limit. Cancellation
    stops the owned child and retains input for a later retry.
    """
    _cancelled(cancel)
    if key is None:
        key = ""
    if not isinstance(key, str) or (key and not re.fullmatch(r"[a-fA-F0-9]{32}", key)):
        raise DownloadError("Khóa phát ByteVC2 chưa hợp lệ.")
    if (not isinstance(expected_duration, (int, float)) or isinstance(expected_duration, bool)
            or not math.isfinite(expected_duration) or not 0 < expected_duration <= 86400):
        raise DownloadError("Thiếu thời lượng hợp lệ để kiểm tra video ByteVC2.")
    duration = float(expected_duration)
    source, target = Path(source).resolve(), Path(target).resolve()
    if not source.is_file() or source == target or not target.parent.is_dir():
        raise DownloadError("Đường dẫn video ByteVC2 chưa hợp lệ.")
    if target.exists():
        raise DownloadError("File đích đã có sẵn; app giữ nguyên và không ghi đè.")

    while not _CONVERSION_SLOTS.acquire(timeout=0.1):
        _cancelled(cancel)
    work_dir = output = directory_identity = None
    try:
        _cancelled(cancel)
        executable = _verified_executable(cancel)
        # The helper writes -n into a fresh private directory. Final publication
        # is atomic and refuses a target that appeared while conversion ran.
        work_dir = Path(tempfile.mkdtemp(prefix=".bytevc2-", dir=target.parent))
        directory_identity = work_dir.stat()
        output = work_dir / "output.mp4"
        encoder = "h264_nvenc" if _nvenc_available(executable, source, key, cancel) else "libx264"
        try:
            seconds = _run_conversion_attempt(executable, source, output, key, duration, cancel, progress, encoder)
        except _HardwareEncoderUnavailable:
            # Only a classified encoder failure can retry, at most once. Never
            # publish or reuse a failed GPU attempt, and retain unknown files.
            _cancelled(cancel)
            _remember_hardware(executable, False)
            if not _cleanup_owned_output(work_dir, output, directory_identity):
                raise DownloadError("Không dọn được file chuyển GPU tạm; file nguồn được giữ để thử lại.")
            work_dir = Path(tempfile.mkdtemp(prefix=".bytevc2-", dir=target.parent))
            directory_identity = work_dir.stat()
            output = work_dir / "output.mp4"
            if progress is not None:
                progress(0, duration)
            seconds = _run_conversion_attempt(executable, source, output, key, duration, cancel, progress, "libx264")
        _cancelled(cancel)
        try:
            _publish_output(output, target, cancel)
        except FileExistsError:
            raise DownloadError("File đích vừa xuất hiện; app giữ nguyên và không ghi đè.") from None
        return seconds
    except (DownloadError, DownloadCancelled):
        raise
    except Exception:
        # Native/subprocess exceptions may contain a content key in argv.
        raise DownloadError("Không hoàn tất được chuyển video ByteVC2; file nguồn vẫn được giữ.") from None
    finally:
        if work_dir is not None and directory_identity is not None and output is not None:
            _cleanup_owned_output(work_dir, output, directory_identity)
        _CONVERSION_SLOTS.release()
