"""Edition download boundaries through queue, restore and missing-only paths."""
import json
from pathlib import Path
import threading
import time
import unittest
from unittest.mock import patch

from hongguo_download_queue import DownloadQueue, UNAVAILABLE_EPISODE_MESSAGE
from hongguo_download_transfer import DownloadError
import test_hongguo_download_queue as queue_fixtures

series = queue_fixtures.series


class EpisodeLimitTests(unittest.TestCase):
    def setUp(self):
        self.fixture = queue_fixtures.QueueTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.addCleanup(self.fixture.tearDown)
        self.base = self.fixture.base

    def queue(self, maximum=3, directory="limited"):
        queue = DownloadQueue(self.base / directory, max_workers=3, max_episode_number=maximum)
        self.fixture.queues.append(queue)
        return queue

    def assert_blocked(self, queue, identifier, numbers):
        detail = queue.details(identifier)
        rows = {row["number"]: row for row in detail["episodes"]}
        for number in numbers:
            row = rows[number]
            self.assertEqual((row["state"], row["stage"], row["error"]),
                             ("failed", "failed", "Empty source từ Hongguo"))
            self.assertEqual(row.get("retry_at", 0), 0)
            self.assertFalse(row.get("source_wide_wait"))
            self.assertEqual(row.get("source_code", ""), "")
        self.assertEqual(queue._source_failures, 0)
        self.assertEqual(queue._empty_response_ids, set())

    def test_mixed_selection_downloads_only_absolute_first_three(self):
        queue = self.queue()
        model = series(count=6)
        identifier = queue.add(model, self.base / "movies", list(range(1, 7)))
        self.fixture.finished(queue, identifier)
        self.assertEqual(sorted(number for _, number in self.fixture.resolved), [1, 2, 3])
        self.assertEqual(sorted(self.fixture.downloaded), [1, 2, 3])
        detail = queue.details(identifier)
        self.assertEqual((detail["state"], detail["completed"], detail["failed"]), ("failed", 3, 3))
        self.assertEqual((detail["episode_count"], detail["selected_count"]), (6, 6))
        self.assert_blocked(queue, identifier, [4, 5, 6])
        self.assertFalse((Path(detail["destination"]) / "04.mp4").exists())
        self.assertEqual(queue._source_retry_until, 0)
        self.assertNotIn("max_episode_number", json.loads(queue.path.read_text(encoding="utf-8")))

    def test_range_starting_at_four_never_requests_sources_or_assets(self):
        queue = self.queue()
        with patch("hongguo_download_queue.prepare_series_folder") as prepare:
            identifier = queue.add(series(count=8), self.base / "movies", [4, 5, 6])
            self.fixture.finished(queue, identifier)
            for _ in range(3):
                queue.retry_missing(identifier)
                self.fixture.finished(queue, identifier)
            prepare.assert_not_called()
        self.assertEqual(self.fixture.resolved, [])
        self.assertEqual(self.fixture.downloaded, [])
        self.assert_blocked(queue, identifier, [4, 5, 6])
        self.assertEqual(queue.details(identifier)["error"], UNAVAILABLE_EPISODE_MESSAGE)

    def test_missing_retry_keeps_cap_and_only_redownloads_allowed_missing_file(self):
        queue = self.queue()
        identifier = queue.add(series(count=5), self.base / "movies", [1, 2, 3, 4, 5])
        self.fixture.finished(queue, identifier)
        self.fixture.resolved.clear()
        self.fixture.downloaded.clear()
        queue.retry_missing(identifier)
        self.fixture.finished(queue, identifier)
        self.assertEqual(self.fixture.resolved, [])
        self.assertEqual(self.fixture.downloaded, [])
        self.assert_blocked(queue, identifier, [4, 5])
        (Path(queue.details(identifier)["destination"]) / "02.mp4").unlink()
        queue.retry_missing(identifier)
        self.fixture.finished(queue, identifier)
        self.assertEqual([number for _, number in self.fixture.resolved], [2])
        self.assertEqual(self.fixture.downloaded, [2])
        self.assert_blocked(queue, identifier, [4, 5])

    def test_retry_after_real_allowed_episode_failure_still_blocks_later_episodes(self):
        queue = self.queue()
        self.fixture.failures.add(2)
        identifier = queue.add(series(count=5), self.base / "movies", [1, 2, 3, 4, 5])
        self.fixture.finished(queue, identifier)
        self.assertEqual(sorted(self.fixture.downloaded), [1, 3])
        self.fixture.failures.clear()
        self.fixture.resolved.clear()
        self.fixture.downloaded.clear()
        queue.retry_missing(identifier)
        self.fixture.finished(queue, identifier)
        self.assertEqual([number for _, number in self.fixture.resolved], [2])
        self.assertEqual(self.fixture.downloaded, [2])
        self.assert_blocked(queue, identifier, [4, 5])

    def test_existing_folder_missing_selection_cannot_bypass_cap(self):
        queue = self.queue()
        folder = self.base / "existing"
        folder.mkdir()
        identifier = queue.add(series(count=7), folder.parent, [2, 4, 7], target_folder=folder)
        self.fixture.finished(queue, identifier)
        self.assertEqual([number for _, number in self.fixture.resolved], [2])
        self.assertEqual(self.fixture.downloaded, [2])
        self.assert_blocked(queue, identifier, [4, 7])
        self.assertFalse((folder / "04.mp4").exists())

    def test_restore_resume_and_saved_override_cannot_unlock_later_episodes(self):
        original = self.queue(maximum=None, directory="restored")
        original.pause()
        identifier = original.add(series(count=5), self.base / "movies", [1, 2, 3, 4, 5])
        original.close()
        saved = json.loads(original.path.read_text(encoding="utf-8"))
        saved["max_episode_number"] = 99999
        saved["tasks"][0]["episodes"]["4"].update(
            state="completed", stage="completed", retry_at=time.time() + 3600,
            source_code="EMPTY_RESPONSE", source_wide_wait=True)
        original.path.write_text(json.dumps(saved), encoding="utf-8")
        restored = self.queue(directory="restored")
        self.assertTrue(restored.paused)
        self.assert_blocked(restored, identifier, [4, 5])
        self.assertEqual(self.fixture.resolved, [])
        restored.resume_task(identifier)
        restored.start()
        self.fixture.finished(restored, identifier)
        self.assertEqual(sorted(number for _, number in self.fixture.resolved), [1, 2, 3])
        self.assert_blocked(restored, identifier, [4, 5])
        self.assertNotIn("max_episode_number", json.loads(restored.path.read_text(encoding="utf-8")))
        self.fixture.resolved.clear()
        restored.retry_missing(identifier)
        self.fixture.finished(restored, identifier)
        self.assertEqual(self.fixture.resolved, [])
        self.assert_blocked(restored, identifier, [4, 5])

    def test_worker_and_resolver_reject_out_of_range_before_file_or_source_access(self):
        queue = self.queue()
        model = series(count=5)
        identifier = queue.add(model, self.base / "movies", [4])
        task = queue._find(identifier)
        with patch("hongguo_download_queue._verified_file") as verify, \
                patch("hongguo_download_queue.resolve_episode") as resolve:
            queue._run_episode(task, model, 4, Path(task["allocated_folder"]), threading.Event())
            with self.assertRaisesRegex(DownloadError, "^Empty source từ Hongguo$"):
                queue._resolve_media_with_recovery(task, model, 4, threading.Event())
            verify.assert_not_called()
            resolve.assert_not_called()
        self.assert_blocked(queue, identifier, [4])

    def test_full_edition_still_downloads_later_episode_range(self):
        queue = self.queue(maximum=None)
        identifier = queue.add(series(count=5), self.base / "movies", [4, 5])
        self.fixture.finished(queue, identifier)
        self.assertEqual(sorted(number for _, number in self.fixture.resolved), [4, 5])
        self.assertEqual(sorted(self.fixture.downloaded), [4, 5])
        self.assertEqual(queue.details(identifier)["state"], "completed")

    def test_short_series_completes_and_bad_cap_is_rejected(self):
        queue = self.queue()
        identifier = queue.add(series(count=2), self.base / "movies", [1, 2])
        self.fixture.finished(queue, identifier)
        self.assertEqual(queue.details(identifier)["state"], "completed")
        for maximum in (False, True, 0, -1, 3.0, "3"):
            with self.subTest(maximum=maximum), self.assertRaises(ValueError):
                DownloadQueue(self.base / "invalid", max_episode_number=maximum)


if __name__ == "__main__":
    unittest.main()
