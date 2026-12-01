import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from hongguo_download_catalogue import MAX_OUTPUT, fetch_app_catalogue
from hongguo_download_source import SourceError


SID = "7709356655997111320"


class CatalogueTransportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.runtime = Path(self.temp.name)
        (self.runtime / "node.exe").touch()
        (self.runtime / "worker.cjs").touch()
        runtime = patch("hongguo_download_catalogue.PlaybackClient.runtime_dir", return_value=self.runtime)
        runtime.start()
        self.addCleanup(runtime.stop)
        run = patch("hongguo_download_catalogue.subprocess.run")
        self.run = run.start()
        self.addCleanup(run.stop)

    def result(self, value=None, *, raw=None, returncode=0):
        self.run.return_value = SimpleNamespace(
            returncode=returncode, stdout=raw if raw is not None else json.dumps(value).encode("utf-8"))

    def test_invalid_ids_never_start_process(self):
        for sid in (None, True, 12345678, "", "1", "1" * 25, SID + "\n", SID + "&anything"):
            with self.subTest(sid=sid), self.assertRaises(SourceError):
                fetch_app_catalogue(sid)
        self.run.assert_not_called()

    def test_missing_runtime_never_starts_process(self):
        (self.runtime / "worker.cjs").unlink()
        with self.assertRaises(SourceError) as caught:
            fetch_app_catalogue(SID)
        self.assertEqual(caught.exception.code, "SOURCE_INTEGRITY")
        self.run.assert_not_called()

    def test_timeout_hides_partial_output(self):
        self.run.side_effect = subprocess.TimeoutExpired("ignored", 40, output=b"private-token")
        with self.assertRaises(SourceError) as caught:
            fetch_app_catalogue(SID)
        self.assertEqual(caught.exception.code, "ETIMEDOUT")
        self.assertTrue(caught.exception.retryable)
        self.assertNotIn("private-token", str(caught.exception))

    def test_process_start_error_is_sanitized(self):
        self.run.side_effect = OSError("private-token")
        with self.assertRaises(SourceError) as caught:
            fetch_app_catalogue(SID)
        self.assertEqual(caught.exception.code, "PROVIDER_UNAVAILABLE")
        self.assertNotIn("private-token", str(caught.exception))

    def test_failed_exit_is_not_accepted_as_success(self):
        self.result({"ok": True, "payload": {"code": 0}}, returncode=7)
        with self.assertRaises(SourceError) as caught:
            fetch_app_catalogue(SID)
        self.assertEqual(caught.exception.code, "PROVIDER_UNAVAILABLE")

    def test_malformed_outputs_are_sanitized(self):
        for raw in (b"private-token", b"\xff", b"null", b"[]", b'{"ok":true,"payload":[]}', b'{"ok":1}'):
            with self.subTest(raw=raw):
                self.result(raw=raw)
                with self.assertRaises(SourceError) as caught:
                    fetch_app_catalogue(SID)
                self.assertNotIn("private-token", str(caught.exception))

    def test_oversized_output_is_rejected_before_json_decode(self):
        self.result(raw=b" " * (MAX_OUTPUT + 1))
        with self.assertRaises(SourceError) as caught:
            fetch_app_catalogue(SID)
        self.assertEqual(caught.exception.code, "RESPONSE_TOO_LARGE")

    def test_unknown_source_error_never_leaks_upstream_text(self):
        self.result({"ok": False, "error": {"code": "private-token", "message": "https://example.test/?token=private-token"}})
        with self.assertRaises(SourceError) as caught:
            fetch_app_catalogue(SID)
        self.assertEqual(caught.exception.code, "RUNTIME_ERROR")
        self.assertNotIn("private-token", str(caught.exception))

    def test_source_denial_retains_sanitized_status(self):
        self.result({"ok": False, "error": {"code": "BUSINESS_REJECTED", "status": 403, "message": "private-token"}})
        with self.assertRaises(SourceError) as caught:
            fetch_app_catalogue(SID)
        self.assertEqual(caught.exception.status, 403)
        self.assertFalse(caught.exception.retryable)
        self.assertNotIn("private-token", str(caught.exception))

    def test_success_preserves_raw_types_for_catalogue_validation(self):
        payload = {"code": 0, "data": {"video_data": {"series_id": SID, "episode_cnt": 1,
            "video_list": [{"vid": "7709356663349726232", "vid_index": 1, "disable_play": True}]}}}
        self.result({"ok": True, "payload": payload})
        self.assertEqual(fetch_app_catalogue(SID), payload)
        args, kwargs = self.run.call_args
        self.assertEqual(args[0][0], str(self.runtime / "node.exe"))
        self.assertEqual(json.loads(kwargs["input"]), {"series_id": SID})
        self.assertEqual(kwargs["timeout"], 40)
        self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)


if __name__ == "__main__":
    unittest.main()
