import json
from pathlib import Path
import tempfile
import unittest

from hongguo_download_pending import (
    PENDING_NAME, mark_pending, finish_pending, owned_pending, has_cleanup_artifacts,
)


class PendingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name) / "film"
        self.path = self.folder / PENDING_NAME

    def test_claims_keep_shared_folder_blocked_until_every_task_is_clean(self):
        mark_pending(self.folder, "first")
        mark_pending(self.folder, "second")
        self.assertTrue(owned_pending(self.path))
        self.assertFalse(finish_pending(self.folder, ["first"], allow_remove=True))
        self.assertEqual(json.loads(self.path.read_text())["tasks"], {"first": True, "second": False})
        self.assertTrue(finish_pending(self.folder, ["second"], allow_remove=True))
        self.assertFalse(self.path.exists())

    def test_removed_unfinished_claim_cannot_be_cleared_by_later_movie(self):
        mark_pending(self.folder, "removed-card")
        mark_pending(self.folder, "finished-card")
        self.assertFalse(finish_pending(self.folder, ["finished-card"], allow_remove=True))
        self.assertTrue(self.path.exists())
        mark_pending(self.folder, "finished-card")
        self.assertFalse(json.loads(self.path.read_text())["tasks"]["finished-card"])

    def test_allow_remove_false_preserves_clean_marker_until_queue_drains(self):
        mark_pending(self.folder, "first")
        self.assertFalse(finish_pending(self.folder, ["first"], allow_remove=False))
        self.assertTrue(self.path.exists())
        self.assertTrue(finish_pending(self.folder, ["first"], allow_remove=True))

    def test_unknown_marker_is_preserved_even_when_empty(self):
        self.folder.mkdir()
        for content in (b"", b"foreign", b'{"version":1,"tasks":{}}',
                        b'{"version":true,"tasks":{"task":false}}', b"\xff\xfe",
                        b"[" * 2000 + b"0" + b"]" * 2000):
            with self.subTest(content=content):
                self.path.write_bytes(content)
                self.assertFalse(owned_pending(self.path))
                with self.assertRaises((OSError, ValueError)):
                    mark_pending(self.folder, "task")
                with self.assertRaises((OSError, ValueError)):
                    finish_pending(self.folder, ["task"], allow_remove=True)
                self.assertEqual(self.path.read_bytes(), content)

    def test_auxiliary_gate_is_direct_and_does_not_confuse_final_videos(self):
        mark_pending(self.folder, "task")
        (self.folder / "01.mp4").write_bytes(b"final")
        self.assertFalse(has_cleanup_artifacts(self.folder))
        for name in (".hongguo-cache", ".hongguo-state", ".hongguo-series.json", ".hongguo-series.lock",
                     "01.mp4.download.json", "01.mp4.download.lock", "01.mp4.part", "left.tmp",
                     ".hongguo-download.pending.staging.tmp"):
            with self.subTest(name=name):
                artifact = self.folder / name
                artifact.mkdir()
                self.assertTrue(has_cleanup_artifacts(self.folder))
                artifact.rmdir()
