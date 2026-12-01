import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import queue
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from types import SimpleNamespace

import hongguo_bytevc2 as converter
from hongguo_download_transfer import DownloadCancelled, DownloadError


def windows_dacl(path, sddl=None):
    """Inspect/configure only an isolated test fixture's DACL using Win32."""
    import ctypes
    from ctypes import wintypes
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    free = kernel.LocalFree
    free.argtypes, free.restype = [ctypes.c_void_p], ctypes.c_void_p
    if sddl is not None:
        convert = advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW
        convert.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
        convert.restype = wintypes.BOOL
        descriptor = ctypes.c_void_p()
        if not convert(sddl, 1, ctypes.byref(descriptor), None):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            set_security = advapi.SetFileSecurityW
            set_security.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p]
            set_security.restype = wintypes.BOOL
            if not set_security(str(path), 4 | 0x80000000, descriptor):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            free(descriptor)
    get_security = advapi.GetFileSecurityW
    get_security.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p,
                            wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    get_security.restype = wintypes.BOOL
    size = wintypes.DWORD()
    get_security(str(path), 4, None, 0, ctypes.byref(size))
    descriptor = ctypes.create_string_buffer(size.value)
    if not get_security(str(path), 4, descriptor, size.value, ctypes.byref(size)):
        raise ctypes.WinError(ctypes.get_last_error())
    control, revision = wintypes.WORD(), wintypes.DWORD()
    get_control = advapi.GetSecurityDescriptorControl
    get_control.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.WORD), ctypes.POINTER(wintypes.DWORD)]
    get_control.restype = wintypes.BOOL
    if not get_control(descriptor, ctypes.byref(control), ctypes.byref(revision)):
        raise ctypes.WinError(ctypes.get_last_error())
    stringify = advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW
    stringify.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                          ctypes.POINTER(wintypes.LPWSTR), ctypes.c_void_p]
    stringify.restype = wintypes.BOOL
    result = wintypes.LPWSTR()
    if not stringify(descriptor, 1, 4, ctypes.byref(result), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return bool(control.value & 0x1000), result.value
    finally:
        free(result)


class FakeProcess:
    def __init__(self, args, *, gate=None, code=0, seconds=60, ignore_terminate=False, on_start=None, diagnostics=b""):
        self.args, self.gate, self.code = args, gate, code
        self.returncode = None if gate is not None else code
        self.ignore_terminate = ignore_terminate
        self.terminated = self.killed = 0
        self.stdout = io.BytesIO(f"private diagnostics discarded\nout_time_us={int(seconds * 1000000)}\nprogress=end\n".encode())
        self.stderr = io.BytesIO(diagnostics)
        Path(args[-1]).write_bytes(b"mock converted media; caller verifies real output")
        if on_start:
            on_start(self)

    def poll(self):
        if self.returncode is None and self.gate is not None and self.gate.is_set():
            self.returncode = self.code
        return self.returncode

    def terminate(self):
        self.terminated += 1
        if not self.ignore_terminate:
            self.returncode = -15

    def kill(self):
        self.killed += 1
        self.returncode = -9

    def wait(self, timeout=None):
        if self.poll() is None:
            raise subprocess.TimeoutExpired(self.args, timeout)
        return self.returncode


class FakeProbeProcess(FakeProcess):
    def __init__(self, args, *, code=0, frames=12, diagnostics=b"", gate=None, ignore_terminate=False):
        self.args, self.code, self.gate = args, code, gate
        self.returncode = None if gate is not None else code
        self.ignore_terminate = ignore_terminate
        self.terminated = self.killed = 0
        self.stdout = io.BytesIO(f"frame={frames}\nprogress=end\n".encode())
        self.stderr = io.BytesIO(diagnostics)


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, _seconds):
        self.now += 60


class TimedProgress:
    """Deterministic native progress events without waiting real minutes."""
    def __init__(self, clock, events):
        self.clock, self.events = clock, list(events)

    def get_nowait(self):
        if self.events and self.events[0][0] <= self.clock.now:
            return self.events.pop(0)[1]
        raise queue.Empty


class TimedProcess(FakeProcess):
    def __init__(self, args, clock, finish_at):
        super().__init__(args, gate=threading.Event())
        self.clock, self.finish_at = clock, finish_at
        # Progress comes through TimedProgress; the native-reader path is covered
        # by the regular success test, including numeric out_time_us parsing.
        self.stdout = io.BytesIO()

    def poll(self):
        if self.returncode is None and self.clock.now >= self.finish_at:
            self.returncode = 0
        return self.returncode


class ByteVC2Tests(unittest.TestCase):
    def setUp(self):
        converter._HARDWARE_CACHE.clear()
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.bundle = self.root / "runtime"
        self.bundle.mkdir()
        self.exe = self.bundle / "librempeg.exe"
        self.exe.write_bytes(b"trusted fixture helper; never executed")
        (self.bundle / "tool-manifest.json").write_text(json.dumps({"executable":self.exe.name,
            "sha256":hashlib.sha256(self.exe.read_bytes()).hexdigest()}))
        self.source = self.root / "encrypted.source.mp4"
        self.source.write_bytes(b"original cache bytes")
        self.target = self.root / "clear.mp4"
        self.runtime = patch.object(converter, "runtime_dir", return_value=self.bundle)
        self.runtime.start()
        self.addCleanup(self.runtime.stop)
        self.addCleanup(self.temp.cleanup)

    def run_conversion(self, **kwargs):
        return converter.convert_bytevc2(self.source, self.target, "01" * 16, expected_duration=60, **kwargs)

    def enable_nvenc(self):
        manifest = self.bundle / "tool-manifest.json"
        data = json.loads(manifest.read_text())
        data["capabilities"] = {"encoders": ["libx264", "h264_nvenc"]}
        manifest.write_text(json.dumps(data))

    def test_gpu_success_uses_real_bounded_probe_and_caches_for_later_episode(self):
        self.enable_nvenc()
        calls = []
        def spawn(args, **kwargs):
            calls.append(args)
            return FakeProbeProcess(args) if args[-1] == "-" else FakeProcess(args)
        with patch.object(converter.subprocess, "Popen", side_effect=spawn):
            self.assertEqual(self.run_conversion(), 60)
            self.target = self.root / "second.mp4"
            self.assertEqual(self.run_conversion(), 60)
        self.assertEqual(len(calls), 3)
        probe, first, second = calls
        self.assertEqual(probe[probe.index("-frames:v") + 1], "12")
        self.assertEqual(probe[probe.index("-i") + 1], str(self.source.resolve()))
        self.assertEqual(probe[probe.index("-threads:v") + 1], "1")
        for args in (first, second):
            self.assertEqual(args[args.index("-c:v") + 1], "h264_nvenc")
            self.assertEqual(args[args.index("-cq") + 1], "18")
            self.assertEqual(args[args.index("-preset") + 1], "p4")
            self.assertEqual(args[args.index("-threads:v") + 1], "1")
            self.assertNotIn("-vf", args)
            self.assertNotIn("-r", args)
        self.assertFalse(list(self.root.glob(".bytevc2-*")))

    def test_unsupported_gpu_uses_cpu_and_negative_cache_expires(self):
        self.enable_nvenc()
        probes, encoders = [], []
        def spawn(args, **kwargs):
            if args[-1] == "-":
                probes.append(args)
                return FakeProbeProcess(args, code=1, frames=0, diagnostics=b"Cannot load nvcuda.dll")
            encoders.append(args[args.index("-c:v") + 1])
            self.assertEqual(args[args.index("-crf") + 1], "18")
            return FakeProcess(args)
        with patch.object(converter.subprocess, "Popen", side_effect=spawn):
            self.run_conversion()
            self.target = self.root / "second.mp4"
            self.run_conversion()
            self.assertEqual(len(probes), 1)
            cache_key = converter._hardware_cache_key(self.exe)
            converter._HARDWARE_CACHE[cache_key] = (False, time.monotonic() - 301)
            self.target = self.root / "third.mp4"
            self.run_conversion()
        self.assertEqual(len(probes), 2)
        self.assertEqual(encoders, ["libx264"] * 3)

    def test_bad_or_unrecognized_probe_input_never_retries_cpu(self):
        self.enable_nvenc()
        for diagnostics in (b"decryption failed PRIVATE_KEY_SENTINEL; h264_nvenc failed",
                            b"Error reading input; Cannot load nvcuda.dll",
                            b"unrecognized PRIVATE_KEY_SENTINEL failure"):
            with self.subTest(diagnostics=diagnostics[:10]), \
                    patch.object(converter.subprocess, "Popen", side_effect=lambda args, **kw:
                                 FakeProbeProcess(args, code=1, frames=0, diagnostics=diagnostics)) as spawn:
                with self.assertRaises(DownloadError) as error:
                    self.run_conversion()
                self.assertNotIn("PRIVATE", str(error.exception))
                self.assertEqual(spawn.call_count, 1)
                self.assertFalse(self.target.exists())
                self.assertFalse(converter._HARDWARE_CACHE)
                self.assertFalse(list(self.root.glob(".bytevc2-*")))

    def test_probe_cancel_or_timeout_stops_child_and_releases_slot_without_fallback(self):
        self.enable_nvenc()
        for cancelled in (False, True):
            cancel = threading.Event()
            children = []
            slots = threading.BoundedSemaphore(1)
            def spawn(args, **kwargs):
                child = FakeProbeProcess(args, gate=threading.Event(), ignore_terminate=True)
                children.append(child)
                if cancelled:
                    cancel.set()
                return child
            with patch.object(converter, "_CONVERSION_SLOTS", slots), \
                    patch.object(converter, "_HARDWARE_PROBE_TIMEOUT_SECONDS", 0.01), \
                    patch.object(converter.subprocess, "Popen", side_effect=spawn):
                with self.assertRaises(DownloadCancelled if cancelled else DownloadError):
                    self.run_conversion(cancel=cancel)
            self.assertEqual(len(children), 1)
            self.assertEqual((children[0].terminated, children[0].killed), (1, 1))
            self.assertTrue(slots.acquire(blocking=False))
            self.assertFalse(self.target.exists())
            self.assertFalse(converter._HARDWARE_CACHE)
            self.assertFalse(list(self.root.glob(".bytevc2-*")))

    def test_failed_gpu_conversion_removes_partial_output_and_falls_back_once(self):
        self.enable_nvenc()
        calls, gpu_outputs = [], []
        def spawn(args, **kwargs):
            calls.append(args)
            if args[-1] == "-":
                return FakeProbeProcess(args)
            if args[args.index("-c:v") + 1] == "h264_nvenc":
                gpu_outputs.append(Path(args[-1]))
                return FakeProcess(args, code=1, seconds=3,
                                   diagnostics=b"[h264_nvenc] OpenEncodeSessionEx failed PRIVATE_KEY_SENTINEL")
            self.assertFalse(gpu_outputs[0].exists())
            self.assertFalse(gpu_outputs[0].parent.exists())
            self.assertNotEqual(Path(args[-1]).parent, gpu_outputs[0].parent)
            self.assertFalse(self.target.exists())
            return FakeProcess(args)
        with patch.object(converter.subprocess, "Popen", side_effect=spawn):
            self.run_conversion()
        self.assertEqual(len(calls), 3)
        self.assertTrue(self.target.is_file())
        self.assertFalse(converter._HARDWARE_CACHE[converter._hardware_cache_key(self.exe)][0])
        self.assertFalse(list(self.root.glob(".bytevc2-*")))

    def test_gpu_input_disk_unknown_failure_and_incomplete_output_never_fall_back(self):
        self.enable_nvenc()
        for code, seconds, diagnostic in ((1, 3, b"corrupt; h264_nvenc failed"),
                                          (1, 3, b"No space left; Error while opening encoder"),
                                          (1, 3, b"PRIVATE_KEY_SENTINEL unexpected error"),
                                          (0, 3, b"")):
            converter._HARDWARE_CACHE.clear()
            def spawn(args, **kwargs):
                return FakeProbeProcess(args) if args[-1] == "-" else FakeProcess(
                    args, code=code, seconds=seconds, diagnostics=diagnostic)
            with patch.object(converter.subprocess, "Popen", side_effect=spawn) as started:
                with self.assertRaises(DownloadError) as error:
                    self.run_conversion()
            self.assertNotIn("PRIVATE", str(error.exception))
            self.assertEqual(started.call_count, 2)
            self.assertFalse(self.target.exists())
            self.assertFalse(list(self.root.glob(".bytevc2-*")))

    def test_gpu_conversion_cancel_or_timeout_never_falls_back(self):
        self.enable_nvenc()
        for cancelled in (False, True):
            converter._HARDWARE_CACHE.clear()
            children = []
            cancel = threading.Event()
            def spawn(args, **kwargs):
                if args[-1] == "-":
                    return FakeProbeProcess(args)
                child = FakeProcess(args, gate=threading.Event(), diagnostics=b"h264_nvenc failed")
                children.append(child)
                if cancelled:
                    cancel.set()
                return child
            with patch.object(converter.subprocess, "Popen", side_effect=spawn), \
                    patch.object(converter, "_timeout_for_duration", return_value=0.01):
                with self.assertRaises(DownloadCancelled if cancelled else DownloadError):
                    self.run_conversion(cancel=cancel)
            self.assertEqual(len(children), 1)
            self.assertEqual(children[0].terminated, 1)
            self.assertFalse(self.target.exists())
            self.assertFalse(list(self.root.glob(".bytevc2-*")))

    def test_probe_exit_zero_requires_actual_encoded_frames(self):
        self.enable_nvenc()
        with patch.object(converter.subprocess, "Popen", side_effect=lambda args, **kw:
                          FakeProbeProcess(args, code=0, frames=0)) as spawn:
            with self.assertRaises(DownloadError):
                self.run_conversion()
        self.assertEqual(spawn.call_count, 1)
        self.assertFalse(self.target.exists())
        self.assertFalse(converter._HARDWARE_CACHE)

    def test_gpu_failure_then_cpu_failure_never_attempts_a_third_conversion(self):
        self.enable_nvenc()
        calls = []
        def spawn(args, **kwargs):
            calls.append(args)
            if args[-1] == "-":
                return FakeProbeProcess(args)
            return FakeProcess(args, code=1, diagnostics=b"h264_nvenc failed PRIVATE_KEY_SENTINEL")
        with patch.object(converter.subprocess, "Popen", side_effect=spawn):
            with self.assertRaises(DownloadError) as error:
                self.run_conversion()
        self.assertNotIn("PRIVATE", str(error.exception))
        self.assertEqual(len(calls), 3)  # One probe, one GPU attempt, one CPU attempt.
        self.assertFalse(self.target.exists())
        self.assertFalse(list(self.root.glob(".bytevc2-*")))

    def test_changed_helper_identity_invalidates_hardware_cache(self):
        self.enable_nvenc()
        calls = []
        def spawn(args, **kwargs):
            calls.append(args)
            return FakeProbeProcess(args) if args[-1] == "-" else FakeProcess(args)
        with patch.object(converter.subprocess, "Popen", side_effect=spawn):
            self.run_conversion()
            stamp = self.exe.stat()
            os.utime(self.exe, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 1_000_000_000))
            self.target = self.root / "second.mp4"
            self.run_conversion()
        self.assertEqual(sum(args[-1] == "-" for args in calls), 2)

    def test_success_preserves_input_and_uses_private_no_overwrite_bounded_cli(self):
        seen = []
        def spawn(args, **kwargs):
            seen.append((args, kwargs))
            return FakeProcess(args)
        updates = []
        with patch.object(converter.subprocess, "Popen", side_effect=spawn):
            self.assertEqual(self.run_conversion(progress=lambda done,total:updates.append((done,total))),60)
        args, options = seen[0]
        self.assertEqual(self.source.read_bytes(), b"original cache bytes")
        self.assertTrue(self.target.is_file())
        self.assertEqual(options["stderr"],subprocess.DEVNULL)
        self.assertFalse(options["shell"])
        self.assertEqual(options["creationflags"],getattr(subprocess,"CREATE_NO_WINDOW",0)
                         | getattr(subprocess,"BELOW_NORMAL_PRIORITY_CLASS",0))
        self.assertIn("-n",args)
        self.assertNotIn("-y",args)
        self.assertNotIn("-vf",args)
        self.assertNotIn("-r",args)
        self.assertEqual(args[args.index("-crf")+1],"18")
        self.assertEqual(args[args.index("-c:a")+1],"copy")
        self.assertEqual(args[args.index("-protocol_whitelist")+1],"file,pipe")
        self.assertEqual(args.count("-threads:v"),2)
        decoder_threads=args.index("-threads:v")
        encoder_threads=len(args)-1-args[::-1].index("-threads:v")
        self.assertLess(decoder_threads,args.index("-i"))
        self.assertEqual(args[decoder_threads+1],"1")
        self.assertGreater(encoder_threads,args.index("-i"))
        self.assertEqual(args[encoder_threads+1],"2")
        self.assertEqual(updates[-1],(60,60))
        self.assertFalse(list(self.root.glob(".bytevc2-*")))

    def test_bad_tool_hash_is_rejected_before_spawn(self):
        self.exe.write_bytes(b"changed tool")
        with patch.object(converter.subprocess,"Popen") as spawn:
            with self.assertRaises(DownloadError):self.run_conversion()
        spawn.assert_not_called()
        self.assertFalse(self.target.exists())

    def test_existing_target_and_late_collision_are_never_overwritten(self):
        self.target.write_bytes(b"user file")
        with patch.object(converter.subprocess,"Popen") as spawn:
            with self.assertRaises(DownloadError):self.run_conversion()
        spawn.assert_not_called()
        self.assertEqual(self.target.read_bytes(),b"user file")
        self.target.unlink()
        def spawn_late(args,**kwargs):
            self.target.write_bytes(b"arrived while running")
            return FakeProcess(args)
        with patch.object(converter.subprocess,"Popen",side_effect=spawn_late):
            with self.assertRaises(DownloadError):self.run_conversion()
        self.assertEqual(self.target.read_bytes(),b"arrived while running")
        self.assertFalse(list(self.root.glob(".bytevc2-*")))

    @unittest.skipUnless(os.name == "nt", "Windows ACL inheritance")
    def test_publication_inherits_parent_acl_without_changing_private_output(self):
        parent = self.root / "shared-output"
        parent.mkdir()
        # Known read access for local Users on this fixture only. Production
        # does not call a security API or change any parent/user permission.
        windows_dacl(parent, "D:P(A;OICI;FA;;;OW)(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;GRGX;;;BU)")
        reference = parent / "ordinary.mp4"
        reference.write_bytes(b"ordinary inherited file")
        expected_acl = windows_dacl(reference)
        self.assertFalse(expected_acl[0])
        self.assertIn(";;;BU)", expected_acl[1])
        private_dir = Path(tempfile.mkdtemp(prefix=".bytevc2-", dir=parent))
        private_output = private_dir / "output.mp4"
        content = b"decoded fixture bytes" * 100000
        private_output.write_bytes(content)
        windows_dacl(private_output, "D:P(A;;FA;;;OW)(A;;FA;;;SY)(A;;FA;;;BA)")
        private_acl = windows_dacl(private_output)
        self.assertTrue(private_acl[0])
        final = parent / "03.mp4"
        converter._publish_output(private_output, final)
        self.assertEqual(final.read_bytes(), content)
        self.assertEqual(windows_dacl(final), expected_acl)
        self.assertEqual(windows_dacl(private_output), private_acl)
        self.assertEqual(private_output.read_bytes(), content)
        self.assertFalse(list(parent.glob(".bytevc2-publish-*")))

    @unittest.skipUnless(os.name == "nt", "Windows staging publication")
    def test_cancel_during_publication_copy_cleans_staging_and_keeps_input(self):
        self.source.write_bytes(b"x" * (3 * 1024 * 1024))
        cancel = threading.Event()
        checked = [0]
        def check(event):
            checked[0] += 1
            if checked[0] == 3:
                event.set()
            if event.is_set():
                raise DownloadCancelled()
        with patch.object(converter, "_cancelled", side_effect=check):
            with self.assertRaises(DownloadCancelled):
                converter._publish_output(self.source, self.target, cancel)
        self.assertFalse(self.target.exists())
        self.assertEqual(self.source.stat().st_size, 3 * 1024 * 1024)
        self.assertFalse(list(self.root.glob(".bytevc2-publish-*")))

    @unittest.skipUnless(os.name == "nt", "Windows staging publication")
    def test_publication_copy_failure_is_redacted_and_never_publishes(self):
        with patch.object(converter.subprocess, "Popen", side_effect=lambda args, **kw: FakeProcess(args)), \
                patch.object(converter.os, "fsync", side_effect=PermissionError("PRIVATE_KEY_SENTINEL")):
            with self.assertRaises(DownloadError) as error:
                self.run_conversion()
        self.assertNotIn("PRIVATE", str(error.exception))
        self.assertFalse(self.target.exists())
        self.assertEqual(self.source.read_bytes(), b"original cache bytes")
        self.assertFalse(list(self.root.glob(".bytevc2-*")))

    @unittest.skipUnless(os.name == "nt", "Windows staging publication")
    def test_publication_collision_after_copy_preserves_existing_destination(self):
        fsync = os.fsync
        def create_collision(fd):
            fsync(fd)
            self.target.write_bytes(b"other publisher")
        with patch.object(converter.os, "fsync", side_effect=create_collision):
            with self.assertRaises(FileExistsError):
                converter._publish_output(self.source, self.target)
        self.assertEqual(self.target.read_bytes(), b"other publisher")
        self.assertEqual(self.source.read_bytes(), b"original cache bytes")
        self.assertFalse(list(self.root.glob(".bytevc2-publish-*")))

    @unittest.skipUnless(os.name == "nt", "Windows staging publication")
    def test_publication_replaced_staging_is_not_published_or_deleted(self):
        original_lstat = Path.lstat
        replaced = []
        def replace_before_check(path):
            if path.name.startswith(".bytevc2-publish-") and not replaced:
                path.rename(self.root / "retained-original.tmp")
                path.write_bytes(b"foreign replacement")
                replaced.append(path)
            return original_lstat(path)
        with patch.object(Path, "lstat", replace_before_check):
            with self.assertRaises(OSError):
                converter._publish_output(self.source, self.target)
        self.assertFalse(self.target.exists())
        self.assertEqual(replaced[0].read_bytes(), b"foreign replacement")
        self.assertEqual((self.root / "retained-original.tmp").read_bytes(), b"original cache bytes")

    def test_failed_process_and_spawn_errors_redact_secrets_and_clean_only_owned_output(self):
        for behavior in (lambda args,**kw:FakeProcess(args,code=7), OSError("PRIVATE_KEY_SENTINEL")):
            with self.subTest(behavior=type(behavior).__name__), patch.object(converter.subprocess,"Popen",side_effect=behavior):
                with self.assertRaises(DownloadError) as error:self.run_conversion()
                self.assertNotIn("PRIVATE",str(error.exception))
                self.assertNotIn("01"*16,str(error.exception))
            self.assertFalse(self.target.exists())
            self.assertEqual(self.source.read_bytes(),b"original cache bytes")
            self.assertFalse(list(self.root.glob(".bytevc2-*")))

    def test_incomplete_progress_is_not_published(self):
        with patch.object(converter.subprocess,"Popen",side_effect=lambda args,**kw:FakeProcess(args,seconds=12)):
            with self.assertRaises(DownloadError):self.run_conversion()
        self.assertFalse(self.target.exists())

    def test_cancellation_terminates_then_kills_only_owned_process_and_preserves_input(self):
        cancel = threading.Event()
        child = []
        def spawn(args,**kwargs):
            process=FakeProcess(args,gate=threading.Event(),ignore_terminate=True)
            child.append(process)
            cancel.set()
            return process
        with patch.object(converter.subprocess,"Popen",side_effect=spawn):
            with self.assertRaises(DownloadCancelled):self.run_conversion(cancel=cancel)
        self.assertEqual((child[0].terminated,child[0].killed),(1,1))
        self.assertFalse(self.target.exists())
        self.assertTrue(self.source.exists())
        self.assertFalse(list(self.root.glob(".bytevc2-*")))

    def test_timeout_stops_owned_child_without_private_argv_in_error(self):
        child=[]
        def spawn(args,**kwargs):
            p=FakeProcess(args,gate=threading.Event());child.append(p);return p
        with patch.object(converter.subprocess,"Popen",side_effect=spawn),patch.object(converter,"_timeout_for_duration",return_value=0.01):
            with self.assertRaises(DownloadError) as error:self.run_conversion()
        self.assertNotIn("01"*16,str(error.exception))
        self.assertEqual(child[0].terminated,1)
        self.assertFalse(self.target.exists())

    def timed_conversion(self, events, finish_at, expected_duration=60):
        clock = FakeClock()
        updates = TimedProgress(clock, events)
        children = []
        def spawn(args, **kwargs):
            child = TimedProcess(args, clock, finish_at)
            children.append(child)
            return child
        return clock, children, (
            patch.object(converter.subprocess, "Popen", side_effect=spawn),
            patch.object(converter.time, "monotonic", side_effect=clock.monotonic),
            patch.object(converter.time, "sleep", side_effect=clock.sleep),
            patch.object(converter.queue, "Queue", return_value=updates),
        )

    def test_advancing_progress_can_finish_beyond_the_old_six_times_limit(self):
        clock, children, patches = self.timed_conversion([(t, t / 10) for t in range(60, 601, 60)],600)
        with patches[0], patches[1], patches[2], patches[3]:
            self.assertEqual(self.run_conversion(),60)
        self.assertEqual(clock.now,600)
        self.assertGreater(clock.now,60*6)
        self.assertEqual(children[0].terminated,0)
        self.assertTrue(self.target.is_file())

    def test_initial_stall_and_repeated_timestamps_are_stopped_and_keep_input(self):
        for events in ([],[(60,10),(120,10),(180,10),(240,10),(300,10)]):
            with self.subTest(events=bool(events)):
                clock, children, patches = self.timed_conversion(events,900)
                with patches[0], patches[1], patches[2], patches[3]:
                    with self.assertRaisesRegex(DownloadError,"không tiến triển"):
                        self.run_conversion()
                self.assertEqual(children[0].terminated,1)
                self.assertLessEqual(clock.now,300)
                self.assertFalse(self.target.exists())
                self.assertEqual(self.source.read_bytes(),b"original cache bytes")
                self.assertFalse(list(self.root.glob(".bytevc2-*")))

    def test_hard_total_limit_still_stops_a_continuously_advancing_process(self):
        for duration, expected in [(1,600),(20,600),(60,1800),(240,7200),(86400,7200)]:
            self.assertEqual(converter._timeout_for_duration(duration),expected)
        clock, children, patches = self.timed_conversion([(t,t/1000) for t in range(60,901,60)],900)
        with patches[0], patches[1], patches[2], patches[3]:
            with self.assertRaisesRegex(DownloadError,"giới hạn thời gian tối đa"):
                converter.convert_bytevc2(self.source,self.target,"",expected_duration=20)
        self.assertEqual(clock.now,660)
        self.assertEqual(children[0].terminated,1)
        self.assertFalse(self.target.exists())

    def test_adaptive_capacity_remains_cancellable_while_extra_conversion_waits(self):
        for count,expected in [(None,1),(1,1),(4,1),(6,1),(8,1),(9,1),(12,2),(64,2)]:
            with patch.object(converter.os,"cpu_count",return_value=count):
                self.assertEqual(converter._conversion_capacity(),expected)
        capacity=converter.MAX_CONVERSIONS
        release=threading.Event(); started=[]; errors=[]
        def spawn(args,**kwargs):
            p=FakeProcess(args,gate=release);started.append(p);return p
        def run(index,cancel=None):
            try:converter.convert_bytevc2(self.source,self.root/f"out-{index}.mp4","",cancel,60)
            except Exception as exc:errors.append((index,type(exc)))
        with patch.object(converter.subprocess,"Popen",side_effect=spawn):
            first=[threading.Thread(target=run,args=(i,)) for i in range(capacity)]
            cancel=threading.Event();third=None
            try:
                for thread in first:thread.start()
                deadline=time.monotonic()+2
                while len(started)<capacity and time.monotonic()<deadline:time.sleep(0.01)
                self.assertEqual(len(started),capacity)
                third=threading.Thread(target=run,args=(capacity,cancel));third.start()
                time.sleep(0.05);cancel.set();third.join(2)
                self.assertFalse(third.is_alive())
                self.assertEqual(len(started),capacity)
                release.set()
                for thread in first:thread.join(2)
                self.assertEqual(errors,[(capacity,DownloadCancelled)])
            finally:
                cancel.set();release.set()
                for thread in first:
                    if thread.ident is not None:thread.join(2)
                if third is not None:third.join(2)
        for index in range(capacity):
            self.assertTrue((self.root/f'out-{index}.mp4').is_file())

    def test_invalid_key_duration_or_cancel_never_starts_a_process(self):
        with patch.object(converter.subprocess,"Popen") as spawn:
            for duration in (0,-1,float('nan'),float('inf'),True,86401):
                with self.assertRaises(DownloadError):converter.convert_bytevc2(self.source,self.target,"",expected_duration=duration)
            with self.assertRaises(DownloadError):converter.convert_bytevc2(self.source,self.target,"bad",expected_duration=60)
            cancel=threading.Event();cancel.set()
            with self.assertRaises(DownloadCancelled):self.run_conversion(cancel=cancel)
        spawn.assert_not_called()

    def test_start_failure_releases_conversion_slot_for_the_next_episode(self):
        slots = threading.BoundedSemaphore(1)
        calls = []
        def spawn(args, **kwargs):
            calls.append(args)
            if len(calls) == 1:
                raise OSError("fixture helper startup failure")
            return FakeProcess(args)
        with patch.object(converter, "_CONVERSION_SLOTS", slots), \
                patch.object(converter.subprocess, "Popen", side_effect=spawn):
            with self.assertRaises(DownloadError):
                self.run_conversion()
            available = slots.acquire(blocking=False)
            self.assertTrue(available, "failed helpers must return their slot")
            if available:
                slots.release()
            self.assertEqual(self.run_conversion(), 60)
            available = slots.acquire(blocking=False)
            self.assertTrue(available, "successful helpers must return their slot")
            if available:
                slots.release()
        self.assertTrue(self.target.is_file())

    def cleanup_fixture(self):
        directory=self.root/'.bytevc2-cleanup'
        directory.mkdir()
        output=directory/'output.mp4'
        output.write_bytes(b'owned incomplete output')
        return directory,output,directory.stat()

    def test_cleanup_retries_transient_output_and_directory_sharing_locks(self):
        directory,output,identity=self.cleanup_fixture()
        unlink,rmdir=Path.unlink,Path.rmdir
        attempts={'unlink':0,'rmdir':0}
        def guarded_unlink(path,*args,**kwargs):
            if path==output:
                attempts['unlink']+=1
                if attempts['unlink']<3:raise PermissionError('temporary sharing lock')
            return unlink(path,*args,**kwargs)
        def guarded_rmdir(path,*args,**kwargs):
            if path==directory:
                attempts['rmdir']+=1
                if attempts['rmdir']==1:raise PermissionError('delayed directory release')
            return rmdir(path,*args,**kwargs)
        clock=[0.0]
        with patch.object(Path,'unlink',guarded_unlink),patch.object(Path,'rmdir',guarded_rmdir),\
             patch.object(converter.time,'monotonic',side_effect=lambda:clock[0]),\
             patch.object(converter.time,'sleep',side_effect=lambda seconds:clock.__setitem__(0,clock[0]+seconds)):
            self.assertTrue(converter._cleanup_owned_output(directory,output,identity))
        self.assertEqual(attempts,{'unlink':3,'rmdir':2})
        self.assertLessEqual(clock[0],3)
        self.assertFalse(directory.exists())

    def test_cleanup_retains_permanently_busy_output_within_three_seconds(self):
        directory,output,identity=self.cleanup_fixture()
        unlink=Path.unlink
        clock=[0.0]
        def busy(path,*args,**kwargs):
            if path==output:raise PermissionError('still busy')
            return unlink(path,*args,**kwargs)
        with patch.object(Path,'unlink',busy),patch.object(converter.time,'monotonic',side_effect=lambda:clock[0]),\
             patch.object(converter.time,'sleep',side_effect=lambda seconds:clock.__setitem__(0,clock[0]+seconds)):
            self.assertFalse(converter._cleanup_owned_output(directory,output,identity))
        self.assertEqual(clock[0],3)
        self.assertEqual(output.read_bytes(),b'owned incomplete output')

    def test_cleanup_identity_mismatch_and_foreign_files_are_retained(self):
        directory,output,identity=self.cleanup_fixture()
        wrong=SimpleNamespace(st_dev=identity.st_dev,st_ino=identity.st_ino+1)
        self.assertFalse(converter._cleanup_owned_output(directory,output,wrong))
        self.assertTrue(output.is_file())
        foreign=directory/'keep.txt'
        foreign.write_bytes(b'foreign file')
        clock=[0.0]
        with patch.object(converter.time,'monotonic',side_effect=lambda:clock[0]),\
             patch.object(converter.time,'sleep',side_effect=lambda seconds:clock.__setitem__(0,clock[0]+seconds)):
            self.assertFalse(converter._cleanup_owned_output(directory,output,identity))
        self.assertFalse(output.exists())
        self.assertEqual(foreign.read_bytes(),b'foreign file')
        self.assertTrue(directory.is_dir())

    def test_cleanup_keeps_output_replaced_between_retries(self):
        directory,output,identity=self.cleanup_fixture()
        original=directory/'original.saved'
        unlink=Path.unlink
        def replace_on_unlink(path,*args,**kwargs):
            if path==output:
                path.rename(original)
                path.write_bytes(b'foreign replacement')
                raise PermissionError('sharing lock')
            return unlink(path,*args,**kwargs)
        with patch.object(Path,'unlink',replace_on_unlink),patch.object(converter.time,'sleep'):
            self.assertFalse(converter._cleanup_owned_output(directory,output,identity))
        self.assertEqual(output.read_bytes(),b'foreign replacement')
        self.assertEqual(original.read_bytes(),b'owned incomplete output')

    def test_cleanup_retention_does_not_mask_original_failure_or_cancel(self):
        with patch.object(converter.subprocess,'Popen',side_effect=lambda args,**kw:FakeProcess(args,code=7)),\
             patch.object(converter,'_cleanup_owned_output',return_value=False):
            with self.assertRaisesRegex(DownloadError,'Không chuyển được video ByteVC2'):
                self.run_conversion()
        cancel=threading.Event()
        def spawn_cancel(args,**kwargs):
            child=FakeProcess(args,gate=threading.Event());cancel.set();return child
        with patch.object(converter.subprocess,'Popen',side_effect=spawn_cancel),\
             patch.object(converter,'_cleanup_owned_output',return_value=False):
            with self.assertRaises(DownloadCancelled):self.run_conversion(cancel=cancel)


if __name__ == '__main__':
    unittest.main()
