from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import struct
import tempfile
import threading
import unittest
from unittest.mock import patch

from hongguo_download_transfer import DownloadCancelled, DownloadError, download_mp4, safe_filename
from hongguo_download_state import cleanup_completed, legacy_metadata_path


def box(name: bytes, data: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(data), name) + data


VIDEO = box(b"ftyp", b"isom\x00\x00\x00\x01isommp42") + box(b"mdat", b"content-" * 80000) + box(b"moov", b"")


class TransferTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                server = self.server
                server.requests.append({"path": self.path, "range": self.headers.get("Range"),
                                        "if_range": self.headers.get("If-Range"), "referer": self.headers.get("Referer")})
                data = VIDEO
                if self.path == "/html":
                    data = b"<html>Please login</html>"
                elif self.path == "/fake":
                    data = b"<!doctype html>Not a video"
                elif self.path == "/empty":
                    data = b""
                start = 0
                status = 200
                if self.headers.get("Range") and self.path not in ("/ignore", "/change"):
                    start = int(self.headers["Range"].split("=", 1)[1].split("-", 1)[0])
                    if start >= len(data):
                        self.send_response(416)
                        self.end_headers()
                        return
                    status = 206
                self.send_response(status)
                self.send_header("Content-Type", "text/html" if self.path == "/html" else "video/mp4")
                if self.path != "/no-validator":
                    self.send_header("ETag", '"version2"' if self.path == "/change" else '"version1"')
                if status == 206:
                    header_start = start + 1 if self.path == "/bad-range" else start
                    self.send_header("Content-Range", f"bytes {header_start}-{len(data) - 1}/{len(data)}")
                if self.path != "/unknown-truncated":
                    self.send_header("Content-Length", str(len(data) - start))
                self.end_headers()
                if self.path in ("/truncated", "/unknown-truncated"):
                    data = data[:len(data) // 2]
                try:
                    self.wfile.write(data[start:])
                except (BrokenPipeError, ConnectionResetError):
                    pass

        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.server.requests = []
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(2)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        storage = patch("hongguo_download_state.state_storage_root", return_value=Path(self.temp.name) / "app-data" / "download-state")
        storage.start()
        self.addCleanup(storage.stop)
        self.destination = Path(self.temp.name) / "phim 中文" / "Tập 001.mp4"
        self.server.requests.clear()

    def download(self, path="/ok", **kwargs):
        return download_mp4(self.base_url + path, self.destination, timeout=3, retries=0, **kwargs)

    def make_partial(self, path="/ok", source_id="episode-1:720:full"):
        cancel = threading.Event()

        def progress(done, total):
            if done >= 128 * 1024:
                cancel.set()

        with self.assertRaises(DownloadCancelled):
            self.download(path, cancel=cancel, progress=progress, source_id=source_id)
        self.assertFalse(self.destination.exists())
        part = self.destination.with_name(self.destination.name + ".part")
        self.assertGreater(part.stat().st_size, 0)
        self.assertLess(part.stat().st_size, len(VIDEO))
        return part

    def test_download_unicode_path_and_repeat_is_verified_without_network(self):
        updates = []
        self.assertEqual(self.download(progress=lambda done, total: updates.append((done, total)), referer="https://novelquickapp.com/"), self.destination)
        self.assertEqual(self.destination.read_bytes(), VIDEO)
        self.assertEqual(updates[-1], (len(VIDEO), len(VIDEO)))
        self.assertEqual(self.server.requests[0]["referer"], "https://novelquickapp.com/")
        self.assertEqual(len(self.server.requests), 1)
        self.download()
        self.assertEqual(len(self.server.requests), 1)

    def test_cancel_and_resume_with_range_and_validator(self):
        part = self.make_partial()
        offset = part.stat().st_size
        self.download(source_id="episode-1:720:full")
        self.assertEqual(self.destination.read_bytes(), VIDEO)
        self.assertEqual(self.server.requests[-1]["range"], f"bytes={offset}-")
        self.assertEqual(self.server.requests[-1]["if_range"], '"version1"')
        self.assertFalse(part.exists())

    def test_archived_metadata_still_skips_network_and_protects_other_source(self):
        self.download(source_id="episode-1")
        self.assertTrue(legacy_metadata_path(self.destination).exists())
        self.assertEqual(cleanup_completed(self.destination.parent, [self.destination])["archived"], 1)
        self.download("/expired", source_id="episode-1")
        self.assertEqual(len(self.server.requests), 1)
        with self.assertRaises(DownloadError):
            self.download(source_id="different-episode")
        self.assertEqual(self.destination.read_bytes(), VIDEO)

    def test_refreshed_url_with_same_identity_resumes(self):
        self.make_partial()
        self.download("/refreshed-token", source_id="episode-1:720:full")
        self.assertIsNotNone(self.server.requests[-1]["range"])
        self.assertEqual(self.destination.read_bytes(), VIDEO)

    def test_server_ignoring_range_restarts_without_duplicate_prefix(self):
        self.make_partial("/ignore")
        self.download("/ignore", source_id="episode-1:720:full")
        self.assertEqual(self.destination.read_bytes(), VIDEO)
        self.assertIsNotNone(self.server.requests[-1]["range"])

    def test_changed_validator_returning_full_body_restarts(self):
        self.make_partial()
        self.download("/change", source_id="episode-1:720:full")
        self.assertEqual(self.destination.read_bytes(), VIDEO)

    def test_no_validator_partial_restarts(self):
        self.make_partial("/no-validator")
        self.download("/no-validator", source_id="episode-1:720:full")
        self.assertIsNone(self.server.requests[-1]["range"])
        self.assertEqual(self.destination.read_bytes(), VIDEO)

    def test_malformed_range_is_not_appended(self):
        part = self.make_partial()
        before = part.read_bytes()
        with self.assertRaises(DownloadError):
            self.download("/bad-range", source_id="episode-1:720:full")
        self.assertEqual(part.read_bytes(), before)
        self.assertFalse(self.destination.exists())

    def test_truncated_known_length_never_completes(self):
        with self.assertRaises(DownloadError):
            self.download("/truncated")
        self.assertFalse(self.destination.exists())

    def test_truncated_without_length_never_completes(self):
        with self.assertRaises(DownloadError):
            self.download("/unknown-truncated")
        self.assertFalse(self.destination.exists())

    def test_html_and_empty_rejected_even_if_labeled_video(self):
        for path in ("/html", "/fake", "/empty"):
            with self.subTest(path=path), tempfile.TemporaryDirectory() as folder:
                target = Path(folder) / "video.mp4"
                with self.assertRaises(DownloadError):
                    download_mp4(self.base_url + path, target, timeout=3, retries=0)
                self.assertFalse(target.exists())

    def test_different_source_cannot_overwrite_complete_or_partial(self):
        part = self.make_partial()
        before = part.read_bytes()
        with self.assertRaises(DownloadError):
            self.download(source_id="other-episode")
        self.assertEqual(part.read_bytes(), before)
        self.download(source_id="episode-1:720:full")
        with self.assertRaises(DownloadError):
            self.download(source_id="other-episode")
        self.assertEqual(self.destination.read_bytes(), VIDEO)

    def test_existing_untracked_or_modified_file_never_overwritten(self):
        self.destination.parent.mkdir()
        self.destination.write_bytes(b"my original file")
        with self.assertRaises(DownloadError):
            self.download()
        self.assertEqual(self.destination.read_bytes(), b"my original file")
        self.destination.unlink()
        self.download()
        self.destination.write_bytes(b"changed by user")
        with self.assertRaises(DownloadError):
            self.download()
        self.assertEqual(self.destination.read_bytes(), b"changed by user")

    def test_cancel_before_request_does_not_create_files(self):
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(DownloadCancelled):
            self.download(cancel=cancel)
        self.assertFalse(self.destination.parent.exists())
        self.assertFalse(self.server.requests)

    def test_invalid_url_rejected(self):
        with self.assertRaises(DownloadError):
            download_mp4("file:///C:/example.mp4", self.destination)

    def test_safe_filename_keeps_chinese_and_prevents_windows_path_names(self):
        self.assertEqual(safe_filename("大道为巅，万鬼听令！"), "大道为巅，万鬼听令！")
        self.assertEqual(safe_filename('  ../a<>:"/\\|?*\x00. '), '_a__________')
        self.assertEqual(safe_filename("CON.mp4"), "_CON.mp4")
        self.assertEqual(safe_filename("LPT¹.txt"), "_LPT¹.txt")
        self.assertEqual(safe_filename("..."), "phim")
        self.assertEqual(len(safe_filename("a" * 150)), 120)


if __name__ == "__main__":
    unittest.main()
