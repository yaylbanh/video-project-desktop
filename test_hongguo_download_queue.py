import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch

from hongguo_download_queue import DownloadQueue, EpisodeDeferred
from hongguo_download_source import Episode, Series, SourceError
from hongguo_download_transfer import DownloadCancelled
from hongguo_download_state import archived_metadata_path, read_metadata
from hongguo_download_pending import PENDING_NAME


def series(identifier="7704985117638265918", title="测试剧集", count=15):
    return Series(identifier, title, count,
                  [Episode(n, str(7704985120000000000 + n), f"第{n}集") for n in range(1, count + 1)],
                  "https://hongguoduanju.com/player/" + identifier)


def tracked_file(path, source_id, vid, quality="1080p"):
    path.parent.mkdir(parents=True, exist_ok=True)
    data = (source_id + " verified fixture bytes").encode()
    path.write_bytes(data)
    metadata = {"version": 1, "source": hashlib.sha256(source_id.encode()).hexdigest(),
                "source_id": source_id, "quality": quality, "vid": vid,
                "playable": True, "state": "complete", "size": len(data),
                "verification": {"width": int(quality[:-1]) * 16 // 9,
                                 "height": int(quality[:-1])},
                "sha256": hashlib.sha256(data).hexdigest()}
    path.with_name(path.name + ".download.json").write_text(json.dumps(metadata))


class QueueTests(unittest.TestCase):
    def test_cleanup_progress_keeps_merge_barrier_and_reports_cleanup_not_validation(self):
        from hongguo_download_state import cleanup_completed
        entered, release, finalizing, finish = (threading.Event() for _ in range(4))

        def cleanup(folder, paths, **options):
            progress = options["progress"]
            progress(1, len(paths))
            entered.set()
            if not release.wait(5):
                raise AssertionError("Cleanup progress test did not release")
            report = cleanup_completed(folder, paths, **options)
            finalizing.set()
            if not finish.wait(5):
                raise AssertionError("Cleanup completion test did not release")
            return report

        with patch("hongguo_download_queue.cleanup_completed", side_effect=cleanup):
            queue = self.queue()
            identifier = queue.add(series(count=3), self.base / "cleanup-progress", [1, 2, 3])
            try:
                self.assertTrue(entered.wait(5))
                detail = queue.details(identifier)
                marker = Path(detail["destination"]) / PENDING_NAME
                self.assertEqual((detail["state"], detail["stage"], detail["completed"]), ("running", "cleanup", 3))
                self.assertEqual((detail["cleanup_done"], detail["cleanup_total"]), (1, 3))
                self.assertEqual(detail["active_validations"], 0)
                self.assertTrue(marker.exists())
                release.set()
                self.assertTrue(finalizing.wait(5))
                snapshot = next(row for row in queue.snapshots() if row["id"] == identifier)
                self.assertEqual((snapshot["cleanup_done"], snapshot["cleanup_total"]), (3, 3))
                self.assertEqual(snapshot["stage"], "cleanup")
                self.assertTrue(marker.exists(), "Per-episode progress must not retire the final merge barrier")
            finally:
                release.set()
                finish.set()
            self.finished(queue, identifier)
        self.assertEqual(queue.details(identifier)["stage"], "completed")
        self.assertFalse(marker.exists())

    def test_cleanup_only_retry_keeps_completed_rows_and_does_not_read_clean_payloads(self):
        # Video cleanup succeeds but retiring its pending marker is temporarily
        # blocked. Retrying this tail must never re-run source/media verification.
        with patch("hongguo_download_queue.finish_pending", side_effect=PermissionError("marker sharing violation")):
            queue = self.queue()
            identifier = queue.add(series(count=3), self.base / "cleanup-only", [1, 2, 3])
            self.finished(queue, identifier)
        task = queue._find(identifier)
        folder = Path(task["allocated_folder"])
        before = json.loads(json.dumps(task["episodes"]))
        self.assertTrue(task["cleanup_pending"])
        self.assertIn("marker sharing violation", queue.details(identifier)["cleanup_error"])
        self.assertGreater(task["cleanup_retry_at"], time.time()+25)
        self.library.record_verified.reset_mock()
        entered, release = threading.Event(), threading.Event()
        original_cleanup = queue._cleanup_only
        original_open = Path.open

        def cleanup(selected):
            entered.set()
            release.wait(3)
            return original_cleanup(selected)

        def guarded_open(path, *args, **kwargs):
            if path.suffix.lower() == ".mp4":
                self.fail("Cleanup-only read an unchanged completed payload")
            return original_open(path, *args, **kwargs)

        with patch.object(queue, "_cleanup_only", side_effect=cleanup), \
             patch.object(Path, "open", guarded_open), \
             patch("hongguo_download_queue.resolve_episode", side_effect=AssertionError("Source called")), \
             patch("hongguo_download_queue._verified_file", side_effect=AssertionError("Verifier called")), \
             patch("hongguo_download_queue.download_episode", side_effect=AssertionError("Download called")):
            queue.pause()
            queue.retry_cleanup(identifier)
            try:
                self.assertTrue(entered.wait(3))
                detail = queue.details(identifier)
                self.assertEqual((detail["state"], detail["completed"], detail["cleanup_running"]), ("completed", 3, True))
                with self.assertRaises(ValueError):
                    queue.retry_missing(identifier)
                with self.assertRaises(ValueError):
                    queue.remove(identifier)
                with self.assertRaises(ValueError):
                    queue.add(series(count=3), folder.parent, [1], target_folder=folder)
            finally:
                release.set()
            self.until(lambda: not queue.details(identifier)["cleanup_pending"])
        self.assertEqual(task["episodes"], before)
        self.assertFalse((folder / PENDING_NAME).exists())
        self.assertEqual(queue.details(identifier)["cleanup_error"], "")
        self.library.record_verified.assert_not_called()

    def test_cleanup_auto_retries_completed_startup_without_recreating_marker_or_downloading(self):
        queue = self.queue()
        identifier = queue.add(series(count=1), self.base / "cleanup-startup", [1])
        self.finished(queue, identifier)
        task = queue._find(identifier)
        folder = Path(task["allocated_folder"])
        before = dict(task["episodes"]["1"])
        with queue._condition:
            task.update(cleanup_pending=True, cleanup_error="old failure", cleanup_retry_at=time.time()+3600)
            queue._save()
        queue.close()
        with patch("hongguo_download_queue.mark_pending", side_effect=AssertionError("Recreated completed barrier")), \
             patch("hongguo_download_queue.resolve_episode", side_effect=AssertionError("Source called")):
            restored = self.queue()
            self.until(lambda: not restored.details(identifier)["cleanup_pending"])
        self.assertTrue(restored.paused)
        self.assertFalse((folder / PENDING_NAME).exists())
        self.assertEqual(restored._find(identifier)["episodes"]["1"], before)
        self.assertFalse(json.loads(restored.path.read_text(encoding="utf-8"))["tasks"][0]["cleanup_pending"])

    def test_cleanup_auto_retry_is_bounded_and_preserves_failure_reason(self):
        queue = self.queue()
        identifier = queue.add(series(count=1), self.base / "cleanup-backoff", [1])
        self.finished(queue, identifier)
        with patch.object(queue, "_cleanup_only", side_effect=PermissionError("share unavailable")) as cleanup:
            queue.retry_cleanup(identifier)
            self.until(lambda: queue.details(identifier)["cleanup_error"] == "share unavailable")
            self.assertEqual(cleanup.call_count, 1)
            self.assertGreater(queue._find(identifier)["cleanup_retry_at"], time.time()+25)
            time.sleep(0.12)
            self.assertEqual(cleanup.call_count, 1)
            with queue._condition:
                queue._find(identifier)["cleanup_retry_at"] = 0
                queue._condition.notify_all()
            self.until(lambda: cleanup.call_count == 2 and not queue.busy)
        saved = json.loads(queue.path.read_text(encoding="utf-8"))["tasks"][0]
        self.assertEqual(saved["cleanup_error"], "share unavailable")
        self.assertEqual(saved["state"], "completed")
        self.assertGreater(saved["cleanup_retry_at"], time.time()+55)

    def test_cleanup_only_never_retires_marker_when_queue_save_fails(self):
        with patch("hongguo_download_queue.finish_pending", side_effect=PermissionError("held marker")):
            queue = self.queue()
            identifier = queue.add(series(count=1), self.base / "cleanup-save", [1])
            self.finished(queue, identifier)
        folder = Path(queue._find(identifier)["allocated_folder"])
        entered, release = threading.Event(), threading.Event()
        original = queue._cleanup_only
        def cleanup(task):
            entered.set()
            release.wait(3)
            return original(task)
        with patch.object(queue, "_cleanup_only", side_effect=cleanup):
            queue.retry_cleanup(identifier)
            try:
                self.assertTrue(entered.wait(3))
                def failed_save():
                    queue.persistence_error = "queue disk full"
                    return False
                with patch.object(queue, "_save", side_effect=failed_save):
                    release.set()
                    self.until(lambda: queue.details(identifier)["cleanup_error"] == "queue disk full")
                    self.assertTrue((folder / PENDING_NAME).exists())
                    self.assertEqual(queue.details(identifier)["state"], "completed")
            finally:
                release.set()

    def test_cleanup_already_clean_directory_reconciles_after_merger_moved_inputs(self):
        queue = self.queue()
        identifier = queue.add(series(count=2), self.base / "cleanup-already-merged", [1, 2])
        self.finished(queue, identifier)
        folder = Path(queue._find(identifier)["allocated_folder"])
        before = json.loads(json.dumps(queue._find(identifier)["episodes"]))
        for path in folder.glob("*.mp4"):
            path.unlink()
        (folder / "merged-user-result.txt").write_text("kept")
        with patch.object(queue, "_cleanup_folder", side_effect=AssertionError("Clean directory reached media cleanup")), \
             patch("hongguo_download_queue.mark_pending", side_effect=AssertionError("Clean marker recreated")):
            queue.retry_cleanup(identifier)
            self.until(lambda: not queue.details(identifier)["cleanup_pending"])
        self.assertEqual(queue._find(identifier)["episodes"], before)
        self.assertEqual((folder / "merged-user-result.txt").read_text(), "kept")
        self.assertFalse((folder / PENDING_NAME).exists())

    def test_cleanup_moved_folder_is_not_recreated_but_offline_parent_stays_pending(self):
        queue = self.queue()
        identifier = queue.add(series(count=1), self.base / "cleanup-moved", [1])
        self.finished(queue, identifier)
        folder = Path(queue._find(identifier)["allocated_folder"])
        moved = folder.with_name("finished-elsewhere")
        folder.rename(moved)
        original_scandir = os.scandir
        def offline(path):
            if Path(path) == folder.parent:
                raise PermissionError("parent share offline")
            return original_scandir(path)
        with patch("hongguo_download_queue.os.scandir", side_effect=offline):
            queue.retry_cleanup(identifier)
            self.until(lambda: "parent share offline" in queue.details(identifier)["cleanup_error"])
        self.assertTrue(queue.details(identifier)["cleanup_pending"])
        queue.retry_cleanup(identifier)
        self.until(lambda: not queue.details(identifier)["cleanup_pending"])
        self.assertIn("Thư mục cũ không còn", queue.details(identifier)["status_text"])
        self.assertFalse(folder.exists())
        self.assertTrue((moved / "01.mp4").exists())

    def test_cleanup_unknown_claim_malformed_marker_and_changed_video_stay_blocked(self):
        from hongguo_download_pending import mark_pending
        queue = self.queue()
        identifier = queue.add(series(count=1), self.base / "cleanup-unknown", [1])
        self.finished(queue, identifier)
        folder = Path(queue._find(identifier)["allocated_folder"])
        marker = folder / PENDING_NAME
        mark_pending(folder, "removed-unfinished-task")
        queue.retry_cleanup(identifier)
        self.until(lambda: "bỏ khỏi hàng đợi" in queue.details(identifier)["cleanup_error"])
        self.assertFalse(json.loads(marker.read_text())["tasks"]["removed-unfinished-task"])
        marker.write_bytes(b"invalid marker")
        queue.retry_cleanup(identifier)
        self.until(lambda: "không hợp lệ" in queue.details(identifier)["cleanup_error"])
        self.assertEqual(marker.read_bytes(), b"invalid marker")
        (folder / "01.mp4").write_bytes(b"changed payload")
        with patch.object(queue, "_cleanup_folder", side_effect=AssertionError("Changed video reached cleanup")):
            queue.retry_cleanup(identifier)
            self.until(lambda: "Tập 1 không còn khớp" in queue.details(identifier)["cleanup_error"])
        self.assertEqual((folder / "01.mp4").read_bytes(), b"changed payload")
        self.assertEqual(marker.read_bytes(), b"invalid marker")

    def test_cleanup_only_waits_for_unfinished_same_folder_without_clearing_claims(self):
        queue = self.queue()
        model = series(count=2)
        first = queue.add(model, self.base / "cleanup-shared", [1])
        self.finished(queue, first)
        queue.pause()
        folder = Path(queue._find(first)["allocated_folder"])
        second = queue.add(model, folder.parent, [2], target_folder=folder)
        with patch.object(queue, "_cleanup_only", side_effect=AssertionError("Unfinished folder was cleaned")):
            queue.retry_cleanup(first)
            self.until(lambda: "lượt tải khác" in queue.details(first)["cleanup_error"])
        self.assertTrue(queue.details(first)["cleanup_pending"])
        self.assertFalse(json.loads((folder / PENDING_NAME).read_text())["tasks"][second])
        self.assertEqual(queue.details(second)["state"], "paused")

    def test_missing_only_20k_legacy_completions_do_not_read_payloads_or_repeat_history(self):
        count = 20000
        queue = self.queue()
        queue.pause()
        model = series(count=count+1)
        identifier = queue.add(model, self.base / "legacy-many", list(range(1, count+2)))
        task = queue._find(identifier)
        folder = Path(task["allocated_folder"])
        with queue._condition:
            for number in range(1, count+1):
                task["episodes"][str(number)].update(state="completed", stage="completed", quality="1080p",
                    path=str(folder / f"{number:02d}.mp4"), downloaded_bytes=10, total_bytes=10, fraction=1.0)
            task["episodes"][str(count+1)].update(state="failed")
            task.update(state="failed")
        queue.retry_missing(identifier)
        self.assertEqual(queue.details(identifier)["completed"], count)
        self.assertTrue(json.loads(queue.path.read_text(encoding="utf-8"))["tasks"][0]["retry_missing_only"])
        file_stat = SimpleNamespace(st_mode=__import__('stat').S_IFREG, st_size=10, st_mtime_ns=100)
        entries = [SimpleNamespace(name=f"{n:02d}.mp4", stat=lambda **_kw: file_stat) for n in range(1, count+1)]
        real_scan = os.scandir
        original = __import__('hongguo_download_queue')._verified_file
        checked = []

        @contextmanager
        def inventory(path):
            if Path(path) == folder:
                yield iter(entries)
            else:
                with real_scan(path) as scan:
                    yield scan

        def verify(selected, episode, *args, **kwargs):
            checked.append(episode.number)
            self.assertEqual(episode.number, count+1, "Previously completed payload was rehashed")
            return original(selected, episode, *args, **kwargs)

        with patch("hongguo_download_queue.os.scandir", side_effect=inventory), \
             patch("hongguo_download_queue._verified_file", side_effect=verify), \
             patch.object(queue, "_cleanup_folder", return_value={"errors": [], "skipped": 0, "artifacts_remain": False}) as cleanup:
            started = time.monotonic()
            queue.start()
            self.assertTrue(self.started.wait(5))
            self.finished(queue, identifier)
            elapsed = time.monotonic()-started
        result = queue.details(identifier)
        self.assertEqual((result["completed"], result["reused_completed"]), (count+1, count))
        self.assertEqual(self.downloaded, [count+1])
        self.assertEqual(set(checked), {count+1})
        self.assertEqual({n for call in self.library.record_verified.call_args_list for n in call.args[2]}, {count+1})
        self.assertEqual(len(cleanup.call_args.args[2]), count)
        self.assertEqual(cleanup.call_args.args[2][folder / "01.mp4"],
                         f"hongguo:{model.series_id}:{model.episodes[0].video_id}:1080p")
        self.assertEqual(result["selection_text"], f"Toàn bộ 1–{count+1}")
        print(f"\nMissing-only20000 fixture: {elapsed:.3f}s; completed payload reads0; downloaded1")

    def test_missing_only_changed_size_and_mtime_use_full_verifier(self):
        queue = self.queue()
        identifier = queue.add(series(count=3), self.base / "stamp-changes", [1, 2, 3])
        self.finished(queue, identifier)
        task = queue._find(identifier)
        folder = Path(task["allocated_folder"])
        old_stamp = dict(task["episodes"]["2"]["completion_stamp"])
        first, second = folder / "01.mp4", folder / "02.mp4"
        first.write_bytes(first.read_bytes()+b"changed")
        stamp = second.stat()
        os.utime(second, ns=(stamp.st_atime_ns, stamp.st_mtime_ns+2_000_000_000))
        original = __import__('hongguo_download_queue')._verified_file
        checked = []
        def verify(selected, episode, *args, **kwargs):
            checked.append(episode.number)
            return original(selected, episode, *args, **kwargs)
        self.library.record_verified.reset_mock()
        with patch("hongguo_download_queue._verified_file", side_effect=verify):
            queue.retry_missing(identifier)
            self.finished(queue, identifier)
        result = queue.details(identifier)
        self.assertEqual((result["completed"], result["failed"], result["reused_completed"]), (2, 1, 1))
        self.assertEqual(set(checked), {1, 2})
        self.assertTrue(first.read_bytes().endswith(b"changed"))
        self.assertNotEqual(task["episodes"]["2"]["completion_stamp"]["mtime_ns"], old_stamp["mtime_ns"])
        self.assertEqual({n for call in self.library.record_verified.call_args_list for n in call.args[2]}, {2})

    def test_missing_only_restart_retains_intent_and_same_catalogue(self):
        queue = self.queue()
        identifier = queue.add(series(count=2), self.base / "restart-missing", [1, 2])
        self.finished(queue, identifier)
        queue.pause()
        queue.retry_missing(identifier)
        queue.close()
        restored = self.queue()
        task = restored._find(identifier)
        self.assertTrue(task["retry_missing_only"])
        self.assertTrue(all(row["state"] == "completed" for row in task["episodes"].values()))
        self.library.record_verified.reset_mock()
        with patch("hongguo_download_queue._verified_file", side_effect=AssertionError("Unchanged completion rehashed")), \
             patch.object(restored, "_cleanup_folder", return_value={"errors": [], "skipped": 0, "artifacts_remain": False}):
            restored.start()
            self.finished(restored, identifier)
        self.assertEqual(restored.details(identifier)["reused_completed"], 2)
        self.library.record_verified.assert_not_called()
        # A mismatched saved catalogue never gets the completion shortcut.
        restored.pause()
        restored.retry_missing(identifier)
        task["retry_catalogue_key"] = "0"*64
        original = __import__('hongguo_download_queue')._verified_file
        with patch("hongguo_download_queue._verified_file", wraps=original) as verify:
            restored.start()
            self.finished(restored, identifier)
        self.assertEqual(restored.details(identifier)["reused_completed"], 0)
        self.assertEqual(verify.call_count, 2)

    def test_missing_only_does_not_trust_foreign_paths_quality_or_unverified_files(self):
        from hongguo_download_queue import _prior_completion_matches
        model = series(count=1)
        path = self.base / "scope" / "01.mp4"
        stamp = SimpleNamespace(st_mode=__import__('stat').S_IFREG, st_size=100, st_mtime_ns=123)
        row = {"state": "completed", "path": str(path), "quality": "480p", "downloaded_bytes": 100, "total_bytes": 100}
        self.assertTrue(_prior_completion_matches(row, model, 1, path, stamp))
        self.assertFalse(_prior_completion_matches(row, replace(model, quality="1080p"), 1, path, stamp))
        for changes in ({"state":"failed"}, {"path":str(path.parent / "foreign.mp4")}, {"quality":"unknown"},
                        {"total_bytes":0}, {"downloaded_bytes":True}, {"completion_stamp":{}},
                        {"completion_stamp":{"version":1,"size":100,"mtime_ns":123,"source_id":"foreign"}}):
            self.assertFalse(_prior_completion_matches(dict(row, **changes), model, 1, path, stamp), changes)
        self.assertFalse(_prior_completion_matches(row, model, 1, path,
            SimpleNamespace(st_mode=__import__('stat').S_IFLNK, st_size=100, st_mtime_ns=123)))
        self.assertFalse(_prior_completion_matches(row, model, 1, path,
            SimpleNamespace(st_mode=__import__('stat').S_IFREG, st_size=100, st_mtime_ns=123, st_file_attributes=0x400)))

    def test_missing_only_repairs_failed_prior_history_after_restart_without_rehash(self):
        self.library.record_verified.side_effect = OSError("registry unavailable")
        queue = self.queue()
        identifier = queue.add(series(count=2), self.base / "retry-history", [1, 2])
        self.finished(queue, identifier)
        self.assertTrue(queue._find(identifier)["history_error"])
        queue.close()
        self.library.record_verified.side_effect = None
        self.library.record_verified.reset_mock()
        restored = self.queue()
        self.assertEqual(restored._find(identifier)["history_pending"], [])
        with patch("hongguo_download_queue._verified_file", side_effect=AssertionError("Prior completion rehashed")):
            restored.retry_missing(identifier)
            restored.start()
            self.finished(restored, identifier)
        self.library.record_verified.assert_called_once()
        self.assertEqual(set(self.library.record_verified.call_args.args[2]), {1, 2})
        self.assertFalse(restored._find(identifier)["history_error"])
        self.assertEqual(restored.details(identifier)["reused_completed"], 2)

    def test_snapshot_cache_reuses_quiet_thousand_episode_cards_without_filesystem_reads(self):
        queue = self.queue()
        queue.pause()
        identifier = queue.add(series(count=1000), self.base / "snapshots", list(range(1, 1001)))
        with queue._condition:
            task = queue._find(identifier)
            task.update(state="completed", status_text="All verified")
            for row in task["episodes"].values():
                row.update(state="completed", fraction=1.0, downloaded_bytes=100, total_bytes=100)
        with patch.object(queue, "_summary", wraps=queue._summary) as summary:
            first = queue.snapshots()
            self.assertEqual(first[0]["completed"], 1000)
            first[0]["completed"] = -1
            with patch.object(Path, "resolve", side_effect=AssertionError("snapshot resolved disk")), \
                 patch.object(Path, "stat", side_effect=AssertionError("snapshot touched disk")):
                for _ in range(25):
                    current = queue.snapshots()
                    self.assertEqual((current[0]["completed"], current[0]["total_bytes"]), (1000, 100000))
            self.assertEqual(summary.call_count, 1)
            with queue._condition:
                task.update(status_text="Cleanup finished", priority=True)
            updated = queue.snapshots()[0]
            self.assertTrue(updated["priority"])
            self.assertEqual(updated["status_text"], "Cleanup finished")
            self.assertEqual(summary.call_count, 2)

    def test_snapshots_and_pause_display_do_not_wait_for_queue_writer(self):
        queue = self.queue()
        queue.pause()
        identifier = queue.add(series(count=1), self.base / "nonblocking", [1])
        before = queue.snapshots()
        held, release = threading.Event(), threading.Event()

        def writer():
            with queue._condition:
                queue._find(identifier)["status_text"] = "Updated while saving"
                held.set()
                release.wait(3)

        thread = threading.Thread(target=writer)
        thread.start()
        try:
            self.assertTrue(held.wait(1))
            started = time.monotonic()
            self.assertEqual(queue.snapshots(), before)
            self.assertTrue(queue.paused)
            self.assertLess(time.monotonic() - started, 0.1)
        finally:
            release.set()
            thread.join(3)
        self.assertEqual(queue.snapshots()[0]["status_text"], "Updated while saving")

    def test_live_snapshot_expiry_updates_progress_and_terminal_state_is_immediate(self):
        queue = self.queue()
        queue.pause()
        identifier = queue.add(series(count=1), self.base / "progress-cache", [1])
        with queue._condition:
            task = queue._find(identifier)
            task.update(state="running", status_text="Downloading")
            task["episodes"]["1"].update(state="running", stage="download", fraction=0.1,
                                         downloaded_bytes=10, total_bytes=100)
        first = queue.snapshots()[0]
        self.assertEqual((first["progress"], first["downloaded_bytes"]), (10, 10))
        with queue._condition:
            task["episodes"]["1"].update(fraction=0.8, downloaded_bytes=80)
            cached = queue._summary_cache[identifier]
            queue._summary_cache[identifier] = (cached[0], 0.0, cached[2])
        updated = queue.snapshots()[0]
        self.assertEqual((updated["progress"], updated["downloaded_bytes"]), (80, 80))
        with queue._condition:
            task.update(state="completed")
            task["episodes"]["1"].update(state="completed", stage="completed", fraction=1, downloaded_bytes=100)
        self.assertEqual(queue.snapshots()[0]["completed"], 1)

    def test_compact_queue_checkpoint_preserves_full_payload_and_old_file_on_write_failure(self):
        queue = self.queue()
        queue.pause()
        identifier = queue.add(series(count=4), self.base / "checkpoint", [1, 2, 4])
        with queue._condition:
            task = queue._find(identifier)
            task["episodes"]["2"].update(state="failed", error="Giữ nguyên dữ liệu", retry_at=123.5)
            self.assertTrue(queue._save())
            expected = {"version": 1, "max_workers": queue._max_workers,
                        "source_retry_until": queue._source_retry_until,
                        "source_access_denied": queue._source_access_denied, "tasks": queue._tasks}
            saved = queue.path.read_bytes()
            self.assertEqual(json.loads(saved), expected)
            self.assertNotIn(b'\n  ', saved)
            with patch.object(Path, "write_text", side_effect=OSError("disk unavailable")):
                self.assertFalse(queue._save())
            self.assertEqual(queue.path.read_bytes(), saved)
        self.assertIn("Không lưu được", queue.snapshots()[0]["error"])

    def test_idle_manager_sleeps_until_notified_and_new_task_wakes_it(self):
        queue = self.queue()
        entered = threading.Event()
        waits = []
        original_wait = queue._condition.wait

        def wait(timeout=None):
            waits.append(timeout)
            entered.set()
            return original_wait(timeout)

        with patch.object(queue._condition, "wait", side_effect=wait):
            with queue._condition:
                queue._condition.notify_all()
            self.assertTrue(entered.wait(1))
            self.assertEqual(waits, [None])
            time.sleep(0.15)
            self.assertEqual(waits, [None])
            identifier = queue.add(series(count=1), self.base / "idle-wake", [1])
            self.finished(queue, identifier)
        self.assertEqual(queue.details(identifier)["completed"], 1)

    def test_strict_1080_reuse_requires_verified_actual_dimensions(self):
        from dataclasses import replace
        from hongguo_download_queue import _verified_file
        model = replace(series(count=1), quality="1080p")
        path = self.base / 'reuse' / '01.mp4'
        source_id = f'hongguo:{model.series_id}:{model.episodes[0].video_id}:1080p'
        tracked_file(path, source_id, model.episodes[0].video_id)
        self.assertTrue(_verified_file(model, model.episodes[0], path)[0])
        original = path.read_bytes()
        meta_path = path.with_name(path.name+'.download.json')
        metadata = json.loads(meta_path.read_text())
        for proof in ({'width':1280,'height':720}, {'width':3840,'height':2160}, {}, {'width':True,'height':1080}):
            metadata['verification'] = proof
            meta_path.write_text(json.dumps(metadata))
            valid, _, error = _verified_file(model, model.episodes[0], path)
            self.assertFalse(valid)
            self.assertIn('1080p', error)
            self.assertEqual(path.read_bytes(), original)
        # Historical completed records retain their original policy until a
        # user requests another run, which _prepare_task upgrades to prefer1080.
        self.assertTrue(_verified_file(replace(model,quality='cao-nhat'),model.episodes[0],path)[0])

    def test_prefer1080_reuses_native_quality_only_when_actual_proof_matches(self):
        from hongguo_download_queue import _verified_file
        model = replace(series(count=1), quality="prefer1080")
        path = self.base / "native" / "01.mp4"
        source_id = f"hongguo:{model.series_id}:{model.episodes[0].video_id}:480p"
        tracked_file(path, source_id, model.episodes[0].video_id, quality="480p")
        proof = {}
        self.assertTrue(_verified_file(model, model.episodes[0], path, proof=proof)[0])
        self.assertEqual(proof["size"], path.stat().st_size)
        self.assertFalse(_verified_file(replace(model, quality="1080p"), model.episodes[0], path)[0])
        meta_path = path.with_name(path.name + ".download.json")
        metadata = json.loads(meta_path.read_text())
        metadata["verification"]["height"] = 720
        meta_path.write_text(json.dumps(metadata))
        self.assertFalse(_verified_file(model, model.episodes[0], path)[0])

    def test_native_fallback_is_recorded_honestly_and_wrong_dimensions_never_download(self):
        model = series(count=2)
        specs = [{"number": 1, "vid": model.episodes[0].video_id, "quality": "480p", "width": 853, "height": 480},
                 {"number": 2, "vid": model.episodes[1].video_id, "quality": "1080p", "width": 1280, "height": 720}]
        with patch("hongguo_download_queue.resolve_episode", side_effect=lambda _s, e: specs[e.number-1]), \
             patch("hongguo_download_queue.download_episode", wraps=__import__('hongguo_download_queue').download_episode) as download:
            queue = self.queue()
            identifier = queue.add(model, self.base / "movies", [1, 2])
            self.finished(queue, identifier)
        detail = queue.details(identifier)
        self.assertEqual((detail["completed"], detail["failed"]), (1, 1))
        self.assertEqual(detail["episodes"][0]["quality"], "480p")
        self.assertEqual(download.call_count, 1)
        self.assertEqual(download.call_args.args[0]["required_quality"], "native")
        self.assertTrue(download.call_args.kwargs["source_id"].endswith(":480p"))

    def test_missing_download_starts_while_four_full_hashes_wait_and_cleanup_waits_for_all(self):
        model = series(count=5)
        folder = (self.base / "movies" / model.title).resolve()
        for episode in model.episodes[:4]:
            tracked_file(folder / f"{episode.number:02d}.mp4",
                         f"hongguo:{model.series_id}:{episode.video_id}:1080p", episode.video_id)
        originals = {p.name: p.read_bytes() for p in folder.glob("*.mp4")}
        gate = threading.Event()
        entered = []
        original_open = Path.open

        @contextmanager
        def slow_open(path, *args, **kwargs):
            with original_open(path, *args, **kwargs) as stream:
                if path.parent == folder and path.name in originals and args and args[0] == "rb":
                    with self.lock:
                        entered.append(path.name)
                    gate.wait(5)
                yield stream

        from hongguo_download_queue import cleanup_completed
        with patch.object(Path, "open", slow_open), \
             patch("hongguo_download_queue.cleanup_completed", wraps=cleanup_completed) as cleanup:
            try:
                queue = self.queue()
                identifier = queue.add(model, self.base / "movies", [1, 2, 3, 4, 5])
                self.until(lambda: len(entered) == 4)
                self.assertTrue(self.started.wait(1), "Missing episode waited for all existing hashes")
                self.assertEqual(self.resolved, [(model.series_id, 5)])
                self.assertEqual(queue.details(identifier)["state"], "running")
                self.assertIn("kiểm tra 0/4 tập", queue.details(identifier)["status_text"])
                self.assertTrue((folder / PENDING_NAME).exists())
                cleanup.assert_not_called()
            finally:
                gate.set()
            self.finished(queue, identifier)
            self.assertEqual(queue.details(identifier)["completed"], 5)
            cleanup.assert_called_once()
        self.assertEqual({p.name: p.read_bytes() for p in folder.glob("*.mp4") if p.name in originals}, originals)
        self.assertEqual({n for call in self.library.record_verified.call_args_list for n in call.args[2]}, {1, 2, 3, 4, 5})
        self.assertEqual(queue.details(identifier)["total_bytes"], sum(p.stat().st_size for p in folder.glob("*.mp4")))

    def test_four_shared_verifiers_are_fair_and_cancel_does_not_start_pending_files(self):
        models = [series(title="核验甲", count=12), series(identifier="7704985117638265919", title="核验乙", count=12)]
        for model in models:
            for episode in model.episodes:
                tracked_file(self.base / "movies" / model.title / f"{episode.number:02d}.mp4",
                             f"hongguo:{model.series_id}:{episode.video_id}:1080p", episode.video_id)
        entered, active, peak = [], 0, 0
        barrier = threading.Barrier(2)
        fake_assets = __import__('hongguo_download_queue').prepare_series_folder.side_effect

        def assets(*args, **kwargs):
            folder = fake_assets(*args, **kwargs)
            barrier.wait(timeout=2)
            return folder

        def blocked_verify(model, number, folder, quality, cancel):
            nonlocal active, peak
            with self.lock:
                entered.append((model.series_id, number))
                active += 1
                peak = max(peak, active)
            try:
                cancel.wait(3)
                raise DownloadCancelled("paused")
            finally:
                with self.lock:
                    active -= 1

        with patch("hongguo_download_queue.prepare_series_folder", side_effect=assets), \
             patch.object(DownloadQueue, "_verify_existing", side_effect=blocked_verify), \
             patch("hongguo_download_queue.cleanup_completed") as cleanup:
            queue = self.queue()
            queue.pause()
            identifiers = [queue.add(m, self.base / "movies", list(range(1, 13))) for m in models]
            queue.start()
            self.until(lambda: len(entered) == 4)
            self.assertEqual({sid for sid, _n in entered}, {m.series_id for m in models})
            self.assertEqual(peak, 4)
            queue.pause()
            self.until(lambda: not queue.busy)
            self.assertEqual(len(entered), 4)
            self.assertEqual(self.resolved, [])
            self.assertTrue(all(queue.details(i)["state"] == "paused" for i in identifiers))
            self.assertTrue(all(queue.details(i)["completed"] == 0 for i in identifiers))
            cleanup.assert_not_called()

    def test_file_appearing_after_inventory_is_verified_before_any_source_request(self):
        model = series(count=1)
        original_run = DownloadQueue._run_episode
        for tracked in (False, True):
            with self.subTest(tracked=tracked):
                directory = self.base / ("tracked" if tracked else "untracked")

                def appear(queue, task, selected, number, folder, cancel):
                    path = folder / "01.mp4"
                    if tracked:
                        tracked_file(path, f"hongguo:{selected.series_id}:{selected.episodes[0].video_id}:1080p",
                                     selected.episodes[0].video_id)
                    else:
                        path.write_bytes(b"externally created; do not overwrite")
                    return original_run(queue, task, selected, number, folder, cancel)

                with patch.object(DownloadQueue, "_run_episode", appear):
                    queue = self.queue(directory="data-" + str(tracked))
                    identifier = queue.add(model, directory, [1])
                    self.finished(queue, identifier)
                detail = queue.details(identifier)
                self.assertEqual(detail["completed"], int(tracked))
                self.assertEqual(detail["failed"], int(not tracked))
                self.assertEqual(self.resolved, [])
                if not tracked:
                    self.assertEqual((Path(detail["destination"]) / "01.mp4").read_bytes(), b"externally created; do not overwrite")

    def test_full_hash_rejects_same_size_changes_and_file_identity_races(self):
        from hongguo_download_queue import _verified_file
        model = replace(series(count=1), quality="prefer1080")
        path = self.base / "race" / "01.mp4"
        source_id = f"hongguo:{model.series_id}:{model.episodes[0].video_id}:1080p"
        tracked_file(path, source_id, model.episodes[0].video_id)
        old = path.stat()
        data = path.read_bytes()
        path.write_bytes(b"X" + data[1:])
        os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
        self.assertFalse(_verified_file(model, model.episodes[0], path)[0])
        tracked_file(path, source_id, model.episodes[0].video_id)
        original_stat = Path.stat
        calls = 0

        def replaced_stat(selected, *args, **kwargs):
            nonlocal calls
            info = original_stat(selected, *args, **kwargs)
            if selected == path and kwargs.get("follow_symlinks") is False:
                calls += 1
                if calls == 3:
                    return SimpleNamespace(st_dev=info.st_dev, st_ino=info.st_ino + 1,
                        st_size=info.st_size, st_mtime_ns=info.st_mtime_ns, st_ctime_ns=info.st_ctime_ns)
            return info

        with patch.object(Path, "stat", replaced_stat):
            self.assertFalse(_verified_file(model, model.episodes[0], path)[0])
        self.assertEqual(path.read_bytes(), data)

    def test_thousand_episode_verification_starts_missing_early_and_checkpoints_are_bounded(self):
        model = series(count=1000)
        folder = self.base / "movies" / model.title
        for episode in model.episodes[:-1]:
            tracked_file(folder / f"{episode.number:02d}.mp4",
                         f"hongguo:{model.series_id}:{episode.video_id}:1080p", episode.video_id)
        started_at = []
        original_resolve = __import__('hongguo_download_queue').resolve_episode.side_effect

        def resolve(*args):
            started_at.append(time.monotonic())
            return original_resolve(*args)

        queue = self.queue()
        queue.pause()
        identifier = queue.add(model, self.base / "movies", list(range(1, 1001)))
        with patch.object(queue, "_save", wraps=queue._save) as save, \
             patch("hongguo_download_queue.resolve_episode", side_effect=resolve), \
             patch.object(queue, "_cleanup_folder", return_value={"errors": [], "skipped": 0, "artifacts_remain": True}):
            start = time.monotonic()
            queue.start()
            self.until(lambda: bool(started_at), timeout=3)
            self.until(lambda: not queue.busy, timeout=25)
            elapsed = time.monotonic() - start
            self.assertLess(started_at[0] - start, 3)
            self.assertEqual(self.resolved, [(model.series_id, 1000)])
            self.assertEqual(queue.details(identifier)["completed"], 1000)
            # Start/preparation, download/history, terminal saves plus one
            # verification-only checkpoint per two seconds, never per4files.
            self.assertLessEqual(save.call_count, 12 + int(elapsed / 2))
            self.assertLess(save.call_count, 40)
            print(f"\n1000-episode fixture: missing starts {started_at[0]-start:.3f}s; "
                  f"verified/finished {elapsed:.3f}s; queue saves {save.call_count}")

    def setUp(self):
        self.state_root_patch = patch("hongguo_download_state._configured_root", None)
        self.state_root_patch.start()
        self.addCleanup(self.state_root_patch.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.queues = []
        self.resolved = []
        self.downloaded = []
        self.gate = None
        self.started = threading.Event()
        self.lock = threading.Lock()
        self.active = self.peak = 0
        self.failures = set()
        self.assets_failure = False
        # Existing scheduling/transfer fixtures keep their established paths;
        # allocation-specific tests below exercise numbered destinations.
        self.library = Mock()
        self.library.reserve.side_effect = lambda model, base, request_id: {
            "serial": "800.1", "folder": Path(base).resolve() / model.title, "run_id": request_id}

        def assets(model, base, cancel=None, *, target_folder=None, allocated_folder=None):
            if self.assets_failure:
                raise RuntimeError("Không tải được ảnh bìa.")
            folder = Path(target_folder or allocated_folder) if target_folder is not None or allocated_folder is not None else Path(base) / model.title
            folder.mkdir(parents=True, exist_ok=True)
            return folder

        def resolve(model, episode):
            self.resolved.append((model.series_id, episode.number))
            return {"quality": "1080p", "width": 1920, "height": 1080, "vid": episode.video_id, "number": episode.number,
                    "url": "https://example.invalid/ephemeral-secret", "contentKey": "secret-key-not-persisted"}

        def download(media, path, source_id, cancel=None, progress=None, stage=None):
            number = media["number"]
            with self.lock:
                self.active += 1
                self.peak = max(self.peak, self.active)
            self.started.set()
            try:
                if stage:
                    stage("download")
                if self.gate is not None:
                    while not self.gate.wait(0.01):
                        if cancel and cancel.is_set():
                            raise DownloadCancelled("paused")
                if cancel and cancel.is_set():
                    raise DownloadCancelled("paused")
                if number in self.failures:
                    raise RuntimeError("test episode failure")
                if progress:
                    progress(50, 100)
                    progress(100, 100)
                if stage:
                    stage("validation")
                tracked_file(Path(path), source_id, media["vid"], quality=media["quality"])
                self.downloaded.append(number)
                return Path(path)
            finally:
                with self.lock:
                    self.active -= 1

        self.patchers = [patch("hongguo_download_queue.DownloadLibrary", return_value=self.library),
                         # Legacy recovery fixtures exercise one source outcome
                         # at a time. Dedicated batch tests below enable10.
                         patch("hongguo_download_queue.SOURCE_BATCH_SIZE", 1),
                         patch("hongguo_download_queue.prepare_series_folder", side_effect=assets),
                         patch("hongguo_download_queue.resolve_episode", side_effect=resolve),
                         patch("hongguo_download_queue.download_episode", side_effect=download),
                         patch("hongguo_download_queue.close_playback_client")]
        for patcher in self.patchers:
            patcher.start()

    def tearDown(self):
        if self.gate:
            self.gate.set()
        for queue in self.queues:
            queue.close()
        for patcher in reversed(self.patchers):
            patcher.stop()
        self.temp.cleanup()

    def queue(self, workers=10, directory="data"):
        queue = DownloadQueue(self.base / directory, max_workers=workers)
        self.queues.append(queue)
        return queue

    def until(self, predicate, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.01)
        self.fail("Timed out waiting for queue")

    def finished(self, queue, identifier):
        self.until(lambda: not queue.busy and queue.details(identifier)["state"] in ("completed", "failed", "paused"))

    def test_pending_exists_before_queued_add_and_survives_pause_card_removal(self):
        queue = self.queue()
        queue.pause()
        identifier = queue.add(series(count=2), self.base / "movies", [1, 2])
        marker = Path(queue.details(identifier)["destination"]) / PENDING_NAME
        self.assertTrue(marker.exists())
        self.assertEqual(self.resolved, [])
        queue.remove(identifier)
        self.assertTrue(marker.exists())

    def test_completed_cleanup_removes_pending_and_queued_retry_recreates_it(self):
        queue = self.queue()
        identifier = queue.add(series(count=2), self.base / "movies", [1, 2])
        self.finished(queue, identifier)
        folder = Path(queue.details(identifier)["destination"])
        self.assertFalse((folder / PENDING_NAME).exists())
        self.assertFalse(any(path.name.endswith(".download.json") for path in folder.iterdir()))
        queue.pause()
        queue.retry_missing(identifier)
        self.assertTrue((folder / PENDING_NAME).exists())
        self.assertEqual(queue.details(identifier)["state"], "paused")
        before = list(self.downloaded)
        queue.start()
        self.finished(queue, identifier)
        self.assertFalse((folder / PENDING_NAME).exists())
        self.assertEqual(self.downloaded, before)

    def test_failed_cleanup_keeps_pending_even_with_every_selected_episode_complete(self):
        with patch("hongguo_download_queue.cleanup_completed", return_value={"errors": ["busy"], "skipped": 0}):
            queue = self.queue()
            identifier = queue.add(series(count=1), self.base / "movies", [1])
            self.finished(queue, identifier)
        self.assertEqual(queue.details(identifier)["state"], "completed")
        self.assertTrue((Path(queue.details(identifier)["destination"]) / PENDING_NAME).exists())
        self.assertIn("chờ dọn", queue.details(identifier)["status_text"])

    def test_remaining_auxiliary_keeps_pending_despite_successful_cleanup_report(self):
        from hongguo_download_state import cleanup_completed

        def cleanup(folder, paths, **options):
            report = cleanup_completed(folder, paths, **options)
            (folder / "held.mp4.part").write_bytes(b"still pending")
            return report

        with patch("hongguo_download_queue.cleanup_completed", side_effect=cleanup):
            queue = self.queue()
            identifier = queue.add(series(count=1), self.base / "movies", [1])
            self.finished(queue, identifier)
        self.assertTrue((Path(queue.details(identifier)["destination"]) / PENDING_NAME).exists())
        self.assertIn("chờ dọn", queue.details(identifier)["status_text"])

    def test_startup_backfills_old_unfinished_existing_folder_without_starting_network(self):
        queue = self.queue()
        queue.pause()
        identifier = queue.add(series(count=1), self.base / "movies", [1])
        folder = Path(queue.details(identifier)["destination"])
        queue.close()
        (folder / PENDING_NAME).unlink()
        saved = json.loads(queue.path.read_text(encoding="utf-8"))
        saved["tasks"][0].pop("cleanup_pending", None)
        queue.path.write_text(json.dumps(saved), encoding="utf-8")
        restored = self.queue()
        self.assertTrue((folder / PENDING_NAME).exists())
        self.assertEqual(restored.details(identifier)["state"], "paused")
        self.assertEqual(self.resolved, [])

    def test_pending_write_failure_rejects_add_before_scheduling(self):
        queue = self.queue()
        with patch("hongguo_download_queue.mark_pending", side_effect=PermissionError("marker blocked")):
            with self.assertRaises(PermissionError):
                queue.add(series(count=1), self.base / "movies", [1])
        self.assertEqual(queue._tasks, [])
        self.assertEqual(self.resolved, [])

    def test_malformed_startup_pending_blocks_download_without_crashing_manager(self):
        queue = self.queue()
        queue.pause()
        identifier = queue.add(series(count=1), self.base / "movies", [1])
        folder = Path(queue.details(identifier)["destination"])
        queue.close()
        malformed = b"[" * 2000 + b"0" + b"]" * 2000
        (folder / PENDING_NAME).write_bytes(malformed)
        restored = self.queue()
        self.assertEqual(restored.details(identifier)["state"], "failed")
        self.assertTrue(restored._manager.is_alive())
        self.assertEqual((folder / PENDING_NAME).read_bytes(), malformed)
        self.assertEqual(self.resolved, [])

    def test_same_folder_source_wait_keeps_pending_after_other_task_cleans(self):
        waiting, release = threading.Event(), threading.Event()

        def resolve(model, episode):
            if episode.number == 2:
                waiting.set()
                if not release.wait(4):
                    raise RuntimeError("fixture source wait exceeded")
            return {"quality": "1080p", "width": 1920, "height": 1080, "vid": episode.video_id, "number": episode.number}

        with patch("hongguo_download_queue.resolve_episode", side_effect=resolve):
            queue = self.queue(2)
            queue.pause()
            first = queue.add(series(count=2), self.base / "movies", [1])
            second = queue.add(series(count=2), self.base / "movies", [2])
            folder = Path(queue.details(first)["destination"])
            queue.start()
            try:
                self.assertTrue(waiting.wait(3))
                self.until(lambda: queue.details(first)["state"] == "completed")
                self.assertTrue((folder / PENDING_NAME).exists())
                self.assertFalse((folder / "01.mp4.download.json").exists())
            finally:
                release.set()
            self.finished(queue, second)
            self.assertFalse((folder / PENDING_NAME).exists())

    def test_removed_incomplete_cofolder_claim_survives_other_completion(self):
        queue = self.queue()
        queue.pause()
        removed = queue.add(series(count=2), self.base / "movies", [2])
        completed = queue.add(series(count=2), self.base / "movies", [1])
        folder = Path(queue.details(completed)["destination"])
        queue.remove(removed)
        queue.start()
        self.finished(queue, completed)
        self.assertTrue((folder / PENDING_NAME).exists())
        self.assertFalse(json.loads((folder / PENDING_NAME).read_text())["tasks"][removed])

    def test_ten_per_film_allows_another_film_while_first_ten_are_busy(self):
        self.gate = threading.Event()
        queue = self.queue()
        first = queue.add(series(), self.base / "movies", list(range(1, 16)))
        self.until(lambda: self.peak == 10)
        second = queue.add(series("7704985117638265919", "另一部", 3), self.base / "movies", [1, 2, 3])
        self.until(lambda: self.active == 13)
        self.assertEqual(queue.details(second)["state"], "running")
        self.assertEqual(len(self.resolved), 13)
        self.gate.set()
        self.finished(queue, second)
        self.assertEqual(queue.details(first)["completed"], 15)
        self.assertEqual(queue.details(second)["completed"], 3)
        self.assertLessEqual(self.peak, 20)
        self.assertTrue((self.base / "movies" / "测试剧集" / "01.mp4").exists())
        self.assertTrue((self.base / "movies" / "测试剧集" / "15.mp4").exists())

    @staticmethod
    def batch_media(model, episodes):
        return {episode.video_id: {"quality": "1080p", "width": 1920, "height": 1080,
            "vid": episode.video_id, "number": episode.number,
            "url": "https://example.invalid/ephemeral-secret", "contentKey": None} for episode in episodes}

    def test_disabled_catalogue_chapter_does_not_fail_available_batch_neighbors(self):
        import hongguo_download_source as source
        model = series(count=3)
        model = replace(model, episodes=[model.episodes[0],
            replace(model.episodes[1], available=False), model.episodes[2]])
        media = self.batch_media(model, model.episodes)
        requested = []

        def resolve_many(video_ids, **options):
            requested.extend(video_ids)
            return {vid: media[vid] for vid in video_ids}

        def resolve_one(video_id, **options):
            requested.append(video_id)
            return media[video_id]

        with patch("hongguo_download_queue.SOURCE_BATCH_SIZE", 10), \
             patch("hongguo_download_queue.resolve_episodes", side_effect=source.resolve_episodes), \
             patch("hongguo_download_queue.resolve_episode", side_effect=source.resolve_episode), \
             patch.object(source._client, "resolve_many", side_effect=resolve_many), \
             patch.object(source._client, "resolve", side_effect=resolve_one):
            queue = self.queue()
            identifier = queue.add(model, self.base / "movies", [1, 2, 3])
            self.finished(queue, identifier)
        self.assertCountEqual(requested, [model.episodes[0].video_id, model.episodes[2].video_id])
        self.assertCountEqual(self.downloaded, [1, 3])
        detail = queue.details(identifier)
        self.assertEqual((detail["state"], detail["completed"]), ("failed", 2))
        rows = {row["number"]: row for row in detail["episodes"]}
        self.assertEqual([rows[n]["state"] for n in (1, 2, 3)], ["completed", "failed", "completed"])
        self.assertIn("chưa cho phát", rows[2]["error"])

    def test_disabled_catalogue_chapter_never_enters_a_pending_source_batch(self):
        model = series(count=3)
        model = replace(model, episodes=[model.episodes[0],
            replace(model.episodes[1], available=False), model.episodes[2]])
        queue = self.queue()
        queue.pause()
        identifier = queue.add(model, self.base / "movies", [1, 2, 3])
        task = queue._find(identifier)
        for row in task["episodes"].values():
            row.update(state="running", stage="source_wait")
        cancel = threading.Event()
        with patch("hongguo_download_queue.SOURCE_BATCH_SIZE", 10), \
             patch("hongguo_download_queue.resolve_episodes", side_effect=self.batch_media) as batch, \
             patch("hongguo_download_queue.resolve_episode") as single:
            with self.assertRaises(SourceError):
                queue._resolve_media_with_recovery(task, model, 2, cancel)
            batch.assert_not_called()
            single.assert_not_called()
            first = queue._resolve_media_with_recovery(task, model, 1, cancel)
            third = queue._resolve_media_with_recovery(task, model, 3, cancel)
            self.assertEqual([first["number"], third["number"]], [1, 3])
            self.assertEqual([episode.number for episode in batch.call_args.args[1]], [1, 3])
            self.assertEqual(batch.call_count, 1)
            single.assert_not_called()

    def test_real_transfer_slots_reach_ten_per_film_and_twenty_shared_after_two_batches(self):
        self.gate = threading.Event()
        source_gate, entered = threading.Event(), threading.Event()
        batches = []
        def resolve_batch(model, episodes):
            batches.append((model.series_id, [episode.number for episode in episodes]))
            entered.set()
            self.assertTrue(source_gate.wait(4))
            return self.batch_media(model, episodes)
        with patch("hongguo_download_queue.SOURCE_BATCH_SIZE", 10), \
             patch("hongguo_download_queue.resolve_episodes", side_effect=resolve_batch):
            queue = self.queue()
            first = queue.add(series(count=10), self.base / "movies", list(range(1, 11)))
            try:
                self.assertTrue(entered.wait(2))
                self.assertEqual(queue.details(first)["active_downloads"], 0)
                self.assertEqual(queue.details(first)["active_source_requests"], 10)
            finally:
                source_gate.set()
            self.until(lambda: self.active == 10)
            self.assertEqual(queue.details(first)["active_downloads"], 10)
            second = queue.add(series("7704985117638265919", "第二部", 10), self.base / "movies", list(range(1, 11)))
            self.until(lambda: self.active == 20)
            self.assertEqual([len(numbers) for _, numbers in batches], [10, 10])
            self.assertEqual(queue.details(second)["active_downloads"], 10)
            self.assertEqual(queue.details(first)["completed"], 0)
            self.assertEqual(queue.details(second)["completed"], 0)
            self.assertEqual(self.resolved, [])  # No per-episode source requests.
            self.gate.set()
            self.finished(queue, first)
            self.finished(queue, second)
        self.assertLessEqual(self.peak, 20)
        self.assertNotIn("ephemeral-secret", queue.path.read_text(encoding="utf-8"))

    def test_three_films_share_twenty_without_starving_or_exceeding_ten_each(self):
        self.gate = threading.Event()
        with patch("hongguo_download_queue.SOURCE_BATCH_SIZE", 10), \
             patch("hongguo_download_queue.resolve_episodes", side_effect=self.batch_media):
            queue = self.queue()
            queue.pause()
            ids = [queue.add(series(str(7704985117638265918+n), f"批量电影{n}", 15),
                             self.base / "movies", list(range(1, 16))) for n in range(3)]
            queue.start()
            self.until(lambda: self.active == 20)
            slots = [queue.details(identifier)["active_downloads"] for identifier in ids]
            self.assertEqual(sum(slots), 20)
            self.assertTrue(all(1 <= value <= 10 for value in slots), slots)
            self.gate.set()
            for identifier in ids:
                self.finished(queue, identifier)
        self.assertLessEqual(self.peak, 20)

    def test_ready_ten_cdn_results_do_not_wait_for_another_films_blocked_source_call(self):
        self.gate = threading.Event()
        release_cached, second_source, release_source = threading.Event(), threading.Event(), threading.Event()
        queue = self.queue()
        queue.pause()
        first_model = series(count=10)
        second_model = series("7704985117638265919", "第二部", 10)
        first = queue.add(first_model, self.base / "movies", list(range(1, 11)))
        source_turn = queue._source_turn
        @contextmanager
        def delayed_cached_turn(cancel, cache_key=None):
            if cache_key is not None and cache_key[0] == first and cache_key[2] != 1:
                self.assertTrue(release_cached.wait(4))
            with source_turn(cancel, cache_key):
                yield
        def resolve_batch(model, episodes):
            if model.series_id == second_model.series_id:
                second_source.set()
                self.assertTrue(release_source.wait(4))
            return self.batch_media(model, episodes)
        with patch("hongguo_download_queue.SOURCE_BATCH_SIZE", 10), \
             patch("hongguo_download_queue.resolve_episodes", side_effect=resolve_batch), \
             patch.object(queue, "_source_turn", side_effect=delayed_cached_turn):
            try:
                queue.start()
                self.until(lambda: self.active == 1)
                second = queue.add(second_model, self.base / "movies", list(range(1, 11)))
                self.assertTrue(second_source.wait(2))
                release_cached.set()
                self.until(lambda: queue.details(first)["active_downloads"] == 10, timeout=2)
                self.assertEqual(queue.details(second)["active_downloads"], 0)
                self.assertEqual(self.active, 10)
            finally:
                release_cached.set()
                release_source.set()
                self.gate.set()
            self.finished(queue, first)
            self.finished(queue, second)

    def test_partial_batch_success_keeps_cdn_slots_running_without_clearing_provider_wait(self):
        self.gate = threading.Event()
        def resolve_batch(model, episodes):
            media = self.batch_media(model, episodes)
            media[episodes[-1].video_id] = SourceError("provider wait", code="RUNTIME_ERROR",
                retryable=True, source_wide=True, status=429, retry_after=60, retry_after_present=True)
            return media
        with patch("hongguo_download_queue.SOURCE_BATCH_SIZE", 10), \
             patch("hongguo_download_queue.resolve_episodes", side_effect=resolve_batch) as batch:
            queue = self.queue()
            identifier = queue.add(series(count=10), self.base / "movies", list(range(1, 11)))
            self.until(lambda: self.active == 9)
            self.assertEqual(batch.call_count, 1)
            self.assertEqual(queue.details(identifier)["active_downloads"], 9)
            self.assertGreater(queue._source_retry_until, time.time()+50)
            self.assertEqual(queue._source_failures, 1)
            self.assertEqual(len(self.resolved), 0)
            queue.pause()
            self.until(lambda: not queue.busy)
            self.assertEqual(queue._source_results, {})

    def test_failed_batch_uses_one_shared_backoff_and_records_all_episode_attempts_once(self):
        failure = SourceError("provider wait", code="ERR_NETWORK", retryable=True,
                              source_wide=True, retry_after=60)
        with patch("hongguo_download_queue.SOURCE_BATCH_SIZE", 10), \
             patch("hongguo_download_queue.resolve_episodes", side_effect=failure) as batch:
            queue = self.queue()
            identifier = queue.add(series(count=10), self.base / "movies", list(range(1, 11)))
            self.until(lambda: all(row.get("source_attempts", 0) == 1 for row in queue.details(identifier)["episodes"]))
            self.assertEqual(batch.call_count, 1)
            self.assertEqual(queue._source_failures, 1)
            rows = queue.details(identifier)["episodes"]
            self.assertTrue(all(row["episode_attempts"] == 0 for row in rows))
            self.assertLess(max(row["retry_at"] for row in rows)-min(row["retry_at"] for row in rows), .1)
            self.assertEqual(self.peak, 0)
            queue.pause()
            self.until(lambda: not queue.busy)
            self.assertEqual(queue._source_results, {})

    def test_partial_batch_missing_retries_only_missing_episode(self):
        def resolve_batch(model, episodes):
            media = self.batch_media(model, episodes)
            media[episodes[-1].video_id] = SourceError("one missing model", code="MISSING_MODEL", retryable=True)
            return media
        with patch("hongguo_download_queue.SOURCE_BATCH_SIZE", 10), \
             patch("hongguo_download_queue.SOURCE_RETRY_DELAYS", (.01, .01, .01)), \
             patch("hongguo_download_queue.resolve_episodes", side_effect=resolve_batch) as batch:
            queue = self.queue()
            identifier = queue.add(series(count=10), self.base / "movies", list(range(1, 11)))
            self.finished(queue, identifier)
            self.assertEqual(batch.call_count, 1)
            self.assertEqual(self.resolved, [(series().series_id, 10)])
            self.assertEqual(sorted(self.downloaded), list(range(1, 11)))

    def test_pause_during_batch_discards_old_media_and_resume_requests_fresh_batch(self):
        entered, release = threading.Event(), threading.Event()
        batches, transferred = [], []
        download = __import__('hongguo_download_queue').download_episode.side_effect
        def resolve_batch(model, episodes):
            batches.append([episode.number for episode in episodes])
            generation = len(batches)
            if generation == 1:
                entered.set()
                self.assertTrue(release.wait(4))
            return {vid: {**media, "generation": generation} for vid, media in self.batch_media(model, episodes).items()}
        def transfer(media, *args, **kwargs):
            transferred.append(media.get("generation"))
            return download(media, *args, **kwargs)
        with patch("hongguo_download_queue.SOURCE_BATCH_SIZE", 10), \
             patch("hongguo_download_queue.resolve_episodes", side_effect=resolve_batch), \
             patch("hongguo_download_queue.download_episode", side_effect=transfer):
            queue = self.queue()
            identifier = queue.add(series(count=10), self.base / "movies", list(range(1, 11)))
            try:
                self.assertTrue(entered.wait(2))
                queue.pause()
                queue.start()
            finally:
                release.set()
            self.finished(queue, identifier)
            self.assertEqual(len(batches), 2)
            self.assertEqual(transferred, [2]*10)
            self.assertEqual(queue._source_results, {})

    def test_probe_prefers_selected_unfinished_episode_then_recent_saved_film(self):
        queue = self.queue()
        queue.pause()
        self.assertTrue(queue.can_probe_source())  # An ordinary user pause is not a provider denial.
        first_model, later_model = series(count=3), series("7704985117638265919", "另一部", 4)
        first = queue.add(first_model, self.base / "movies", [1, 2])
        later = queue.add(later_model, self.base / "movies", [3, 4])
        self.assertEqual(queue.probe_episode_id(), later_model.episodes[2].video_id)
        with queue._condition:
            task = queue._find(first)
            task["state"] = "running"
            task["episodes"]["1"]["state"] = "completed"
        self.assertEqual(queue.probe_episode_id(), first_model.episodes[1].video_id)
        with queue._condition:
            task["state"] = "completed"
        self.assertEqual(queue.probe_episode_id(), later_model.episodes[2].video_id)

    def test_probe_respects_either_provider_deadline_and_allows_after_both_expire(self):
        queue = self.queue()
        queue.pause()
        model = series(count=1)
        queue.add(model, self.base / "movies", [1])
        queue._source_wait_until = time.monotonic() + 60
        self.assertFalse(queue.can_probe_source())
        self.assertIsNone(queue.probe_episode_id())
        queue._source_wait_until = time.monotonic() - 1
        queue._source_retry_until = time.time() + 60
        self.assertFalse(queue.can_probe_source())
        self.assertIsNone(queue.probe_episode_id())
        queue._source_retry_until = time.time() - 1
        self.assertTrue(queue.can_probe_source())
        self.assertEqual(queue.probe_episode_id(), model.episodes[0].video_id)
        queue.close()
        self.assertFalse(queue.can_probe_source())
        self.assertIsNone(queue.probe_episode_id())

    def test_probe_denial_survives_restart_until_normal_download_source_recovers(self):
        queue = self.queue(1)
        queue.pause()
        model = series(count=1)
        identifier = queue.add(model, self.base / "movies", [1])
        with patch("hongguo_download_queue.resolve_episode", side_effect=SourceError(
                "Source refused", code="DEVICE_REGISTRATION_FAILED", source_wide=True,
                retryable=False, status=403)):
            with self.assertRaises(DownloadCancelled):
                queue._resolve_media_with_recovery(queue._find(identifier), model, 1, threading.Event())
        self.assertFalse(queue.can_probe_source())
        self.assertIsNone(queue.probe_episode_id())
        self.assertIs(json.loads(queue.path.read_text(encoding="utf-8"))["source_access_denied"], True)
        queue.close()
        restored = self.queue(1)
        self.assertFalse(restored.can_probe_source())
        self.assertIsNone(restored.probe_episode_id())
        entered, release = threading.Event(), threading.Event()

        def recovered(series_model, episode):
            entered.set()
            release.wait(3)
            return self.batch_media(series_model, [episode])[episode.video_id]

        with patch("hongguo_download_queue.resolve_episode", side_effect=recovered):
            restored.start()
            try:
                self.assertTrue(entered.wait(2))
                self.assertFalse(restored.can_probe_source())  # Start alone does not acknowledge recovery.
            finally:
                release.set()
            self.finished(restored, identifier)
        self.assertTrue(restored.can_probe_source())
        self.assertEqual(restored.probe_episode_id(), model.episodes[0].video_id)
        self.assertIs(json.loads(restored.path.read_text(encoding="utf-8"))["source_access_denied"], False)

    def test_pause_stops_bounded_dispatch_then_resume_completes(self):
        self.gate = threading.Event()
        queue = self.queue(2)
        identifier = queue.add(series(), self.base / "movies", [1, 2, 3, 4, 5])
        self.until(lambda: self.peak == 2)
        queue.pause()
        self.until(lambda: not queue.busy)
        self.assertTrue(queue.paused)
        self.assertEqual(queue.details(identifier)["state"], "paused")
        self.assertLessEqual(len(self.resolved), 2)
        self.gate.set()
        queue.start()
        self.finished(queue, identifier)
        self.assertEqual(queue.details(identifier)["completed"], 5)

    def test_two_movies_transfer_before_either_movie_finishes(self):
        self.gate = threading.Event()
        queue = self.queue(6)
        first = queue.add(series(count=3), self.base / "movies", [1, 2, 3])
        self.until(lambda: self.active == 3)
        second_series = series("7704985117638265919", "另一部", 3)
        second = queue.add(second_series, self.base / "movies", [1, 2, 3])
        self.until(lambda: len({sid for sid, _ in self.resolved}) == 2 and self.active >= 4)
        self.assertEqual(queue.details(first)["completed"], 0)
        self.assertEqual(queue.details(second)["completed"], 0)
        self.assertEqual(queue.details(second)["state"], "running")
        self.assertLessEqual(self.peak, 6)
        self.gate.set()
        self.finished(queue, second)
        self.assertEqual(queue.details(first)["completed"], 3)
        self.assertEqual(queue.details(second)["completed"], 3)

    def test_waiting_episode_yields_only_slot_to_another_movie(self):
        calls = []
        first_series = series(count=1)
        second_series = series("7704985117638265919", "另一部", 1)

        def resolve(model, episode):
            calls.append(model.series_id)
            if model.series_id == first_series.series_id and calls.count(model.series_id) == 1:
                raise SourceError("episode response empty", code="EMPTY_RESPONSE", retryable=True,
                                  source_wide=False, retry_after=0.6)
            return {"number":episode.number, "quality":"1080p", "width":1920, "height":1080, "vid":episode.video_id}

        with patch("hongguo_download_queue.resolve_episode", side_effect=resolve), \
             patch("hongguo_download_queue.SOURCE_RETRY_DELAYS", (0.01, 0.01, 0.01)):
            queue = self.queue(1)
            first = queue.add(first_series, self.base / "movies", [1])
            self.until(lambda: "tự thử lại" in queue.details(first)["status_text"])
            second = queue.add(second_series, self.base / "movies", [1])
            self.until(lambda: queue.details(second)["completed"] == 1)
            self.assertEqual(queue.details(first)["completed"], 0)
            self.assertEqual(calls[:2], [first_series.series_id, second_series.series_id])
            self.finished(queue, first)
            self.assertEqual(queue.details(first)["completed"], 1)

    def test_overlapping_movie_ranges_prepare_destination_once_at_a_time(self):
        lock = threading.Lock()
        preparing = 0
        peak = 0

        def assets(model, base, cancel=None, *, target_folder=None, allocated_folder=None):
            nonlocal preparing, peak
            with lock:
                preparing += 1
                peak = max(peak, preparing)
            try:
                time.sleep(0.08)
                path = Path(target_folder or allocated_folder) if target_folder is not None or allocated_folder is not None else Path(base) / model.title
                path.mkdir(parents=True, exist_ok=True)
                return path
            finally:
                with lock:
                    preparing -= 1

        with patch("hongguo_download_queue.prepare_series_folder", side_effect=assets):
            queue = self.queue(4)
            queue.pause()
            model = series(count=3)
            first = queue.add(model, self.base / "movies", [1, 2])
            second = queue.add(model, self.base / "movies", [2, 3])
            queue.start()
            self.finished(queue, second)
            self.assertEqual(peak, 1)
            self.assertEqual(queue.details(first)["completed"], 2)
            self.assertEqual(queue.details(second)["completed"], 2)
            self.assertEqual(self.downloaded.count(2), 1)

    def test_explicit_source_wide_denial_does_not_fail_every_movie(self):
        with patch("hongguo_download_queue.resolve_episode", side_effect=SourceError(
                "Hongguo refused HTTP403", code="DEVICE_REGISTRATION_FAILED", source_wide=True,
                retryable=False, status=403)) as resolve:
            queue = self.queue(10)
            queue.pause()
            first = queue.add(series(count=3), self.base / "movies", [1, 2, 3])
            second = queue.add(series("7704985117638265919", "另一部", 3), self.base / "movies", [1, 2, 3])
            queue.start()
            self.until(lambda: resolve.call_count > 0 and not queue.busy)
            self.assertTrue(queue.paused)
            self.assertEqual(resolve.call_count, 1)
            self.assertEqual(queue.details(first)["failed"] + queue.details(second)["failed"], 0)
            self.assertIn("403", queue.details(first)["error"] + queue.details(second)["error"])
    def test_missing_retry_skips_good_files_and_fetches_deleted_one(self):
        queue = self.queue(2)
        identifier = queue.add(series(), self.base / "movies", [1, 2, 3])
        self.finished(queue, identifier)
        (self.base / "movies" / "测试剧集" / "02.mp4").unlink()
        self.resolved.clear()
        self.downloaded.clear()
        queue.retry_missing(identifier)
        self.finished(queue, identifier)
        self.assertEqual(self.downloaded, [2])
        self.assertEqual(self.resolved, [(series().series_id, 2)])
        self.assertEqual(queue.details(identifier)["completed"], 3)

    def test_sidecars_cleaned_after_complete_but_kept_for_unfinished_movie(self):
        self.failures.add(2)
        queue = self.queue(2)
        identifier = queue.add(series(), self.base / "movies", [1, 2])
        self.finished(queue, identifier)
        folder = self.base / "movies" / "测试剧集"
        self.assertTrue((folder / "01.mp4.download.json").exists())
        self.failures.clear()
        queue.retry_missing(identifier)
        self.finished(queue, identifier)
        self.assertFalse((folder / "01.mp4.download.json").exists())
        self.assertFalse((folder / "02.mp4.download.json").exists())
        archive = archived_metadata_path(folder / "01.mp4")
        self.assertTrue(archive.is_relative_to(queue.data_dir.resolve() / "download-state"))
        self.assertTrue(archive.exists())
        self.assertTrue(read_metadata(folder / "01.mp4")["playable"])
        self.assertFalse((folder / ".hongguo-state").exists())
        self.resolved.clear()
        queue.retry_missing(identifier)
        self.finished(queue, identifier)
        self.assertEqual(self.resolved, [])
        self.assertEqual(queue.details(identifier)["completed"], 2)

    def test_failed_episode_does_not_abort_others_and_retry_only_failed(self):
        self.failures = {2}
        queue = self.queue(3)
        identifier = queue.add(series(), self.base / "movies", [1, 2, 3])
        self.finished(queue, identifier)
        self.assertEqual((queue.details(identifier)["completed"], queue.details(identifier)["failed"]), (2, 1))
        self.failures.clear()
        self.resolved.clear()
        queue.retry_missing(identifier)
        self.finished(queue, identifier)
        self.assertEqual(self.resolved, [(series().series_id, 2)])

    def test_modified_and_untracked_files_are_preserved_and_not_claimed_complete(self):
        folder = self.base / "movies" / "测试剧集"
        folder.mkdir(parents=True)
        (folder / "01.mp4").write_bytes(b"user original")
        queue = self.queue(2)
        identifier = queue.add(series(), self.base / "movies", [1, 2])
        self.finished(queue, identifier)
        self.assertEqual((folder / "01.mp4").read_bytes(), b"user original")
        self.assertEqual(self.resolved, [(series().series_id, 2)])
        self.assertEqual(queue.details(identifier)["failed"], 1)
        (folder / "02.mp4").write_bytes(b"user modified")
        self.resolved.clear()
        queue.retry_missing(identifier)
        self.finished(queue, identifier)
        self.assertEqual(queue.details(identifier)["completed"], 0)
        self.assertFalse(self.resolved)
        self.assertEqual((folder / "02.mp4").read_bytes(), b"user modified")

    def test_restart_is_paused_and_persists_expected_range_without_secrets(self):
        queue = self.queue(2)
        queue.pause()
        identifier = queue.add(series(), self.base / "movies", [4, 5, 6])
        queue.close()
        restored = self.queue(2)
        self.assertTrue(restored.paused)
        self.assertEqual(restored.details(identifier)["numbers"], [4, 5, 6])
        self.assertFalse(self.resolved)
        restored.start()
        self.finished(restored, identifier)
        saved = (self.base / "data" / "download-queue.json").read_text(encoding="utf-8")
        self.assertNotIn("ephemeral-secret", saved)
        self.assertNotIn("secret-key-not-persisted", saved)
        self.assertEqual(restored.details(identifier)["completed"], 3)

    def test_completed_files_reused_without_resolving_after_restart(self):
        queue = self.queue()
        identifier = queue.add(series(), self.base / "movies", [1, 2])
        self.finished(queue, identifier)
        queue.close()
        restored = self.queue()
        self.resolved.clear()
        restored.retry_missing(identifier)
        restored.start()
        self.finished(restored, identifier)
        self.assertFalse(self.resolved)
        self.assertEqual(restored.details(identifier)["completed"], 2)

    def test_duplicate_add_is_cheap_and_remove_never_deletes_movie_files(self):
        queue = self.queue()
        identifier = queue.add(series(), self.base / "movies", [1])
        self.assertEqual(queue.add(series(), self.base / "movies", [1]), identifier)
        self.finished(queue, identifier)
        queue.remove(identifier)
        self.assertTrue((self.base / "movies" / "测试剧集" / "01.mp4").exists())
        self.assertEqual(queue.snapshots(), [])

    def test_assets_failure_prevents_any_video_resolution(self):
        self.assets_failure = True
        queue = self.queue()
        identifier = queue.add(series(), self.base / "movies", [1, 2])
        self.finished(queue, identifier)
        self.assertFalse(self.resolved)
        self.assertEqual(queue.details(identifier)["state"], "failed")
        self.assertIn("ảnh bìa", queue.details(identifier)["error"])

    def test_assets_failure_on_completed_retry_cannot_claim_deleted_file_complete(self):
        queue = self.queue()
        identifier = queue.add(series(), self.base / "movies", [1, 2])
        self.finished(queue, identifier)
        (self.base / "movies" / "测试剧集" / "02.mp4").unlink()
        self.assets_failure = True
        queue.retry_missing(identifier)
        self.finished(queue, identifier)
        result = queue.details(identifier)
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["completed"], 0)
        self.assertIn("ảnh bìa", result["error"])

    def test_persistence_failure_is_visible_and_does_not_kill_manager(self):
        queue = self.queue()
        original_replace = os.replace

        def failing_replace(source, target):
            if Path(source).name == "download-queue.json.tmp":
                raise OSError("simulated full disk")
            return original_replace(source, target)

        with patch("hongguo_download_queue.os.replace", side_effect=failing_replace):
            identifier = queue.add(series(), self.base / "movies", [1])
            self.finished(queue, identifier)
            self.assertTrue(queue._manager.is_alive())
            self.assertIn("Không lưu được hàng đợi", queue.details(identifier)["error"])
            second = queue.add(series("7704985117638265919", "Second", 1), self.base / "movies", [1])
            self.finished(queue, second)
            self.assertEqual(queue.details(second)["completed"], 1)
        queue.pause()
        self.assertEqual(queue.persistence_error, "")
        self.assertEqual(len(json.loads(queue.path.read_text(encoding="utf-8"))["tasks"]), 2)

    def test_selection_worker_bounds_and_active_remove_rejected(self):
        queue = self.queue()
        for numbers in ([], [1, 1], [0], [16], [True], ["1"]):
            with self.subTest(numbers=numbers), self.assertRaises(ValueError):
                queue.add(series(), self.base / "movies", numbers)
        for workers in (0, 11, True, 1.5):
            with self.subTest(workers=workers), self.assertRaises(ValueError):
                queue.set_workers(workers)
        self.gate = threading.Event()
        identifier = queue.add(series(), self.base / "movies", [1])
        self.assertTrue(self.started.wait(2))
        with self.assertRaises(ValueError):
            queue.remove(identifier)

    def test_source_outage_keeps_queue_active_and_probes_one_episode_until_recovery(self):
        calls = []
        call_times = []
        recover = threading.Event()

        def resolve(model, episode):
            calls.append(episode.number)
            call_times.append(time.monotonic())
            if not recover.is_set():
                raise SourceError("Phiên nguồn lỗi (DEVICE_REGISTRATION_FAILED/INVALID_RESPONSE).",
                                  code="DEVICE_REGISTRATION_FAILED", retryable=True, source_wide=True)
            return {"number": episode.number, "quality": "1080p", "width": 1920, "height": 1080, "vid": episode.video_id}

        with patch("hongguo_download_queue.resolve_episode", side_effect=resolve), \
             patch("hongguo_download_queue.SOURCE_RETRY_DELAYS", (0.01, 0.02, 0.03)):
            queue = self.queue(10)
            identifier = queue.add(series(), self.base / "movies", list(range(1, 16)))
            self.until(lambda: len(calls) >= 5)
            result = queue.details(identifier)
            self.assertTrue(queue.busy)
            self.assertFalse(queue.paused)
            self.assertEqual(result["state"], "running")
            self.assertEqual(result["failed"], 0)
            # Multiple films/episodes may take the next fair probe, but all ten
            # workers must respect the same global cooldown.
            self.assertTrue(all(b - a >= 0.009 for a, b in zip(call_times, call_times[1:])))
            self.assertIn("INVALID_RESPONSE", result["error"])
            recover.set()
            self.finished(queue, identifier)
            self.assertEqual(queue.details(identifier)["completed"], 15)
            self.assertEqual(queue.details(identifier)["error"], "")

    def test_source_cooldown_does_not_interrupt_already_started_video_transfer(self):
        self.gate = threading.Event()
        recover = threading.Event()
        failed = threading.Event()

        def resolve(model, episode):
            if episode.number != 1 and not recover.is_set():
                failed.set()
                raise SourceError("source outage", code="DEVICE_REGISTRATION_FAILED", retryable=True, source_wide=True)
            return {"number": episode.number, "quality": "1080p", "width": 1920, "height": 1080, "vid": episode.video_id}

        with patch("hongguo_download_queue.resolve_episode", side_effect=resolve), \
             patch("hongguo_download_queue.SOURCE_RETRY_DELAYS", (0.05, 0.05, 0.05)):
            queue = self.queue(3)
            identifier = queue.add(series(), self.base / "movies", [1, 2, 3])
            self.assertTrue(failed.wait(2))
            self.gate.set()
            self.until(lambda: queue.details(identifier)["completed"] == 1)
            self.assertTrue(queue.busy)
            self.assertEqual(queue.details(identifier)["failed"], 0)
            recover.set()
            self.finished(queue, identifier)
            self.assertEqual(queue.details(identifier)["completed"], 3)

    def test_user_pause_interrupts_long_source_cooldown_without_marking_failed(self):
        with patch("hongguo_download_queue.resolve_episode", side_effect=SourceError(
                "rate limited", code="DEVICE_REGISTRATION_FAILED", retryable=True, source_wide=True, retry_after=60)) as resolve:
            queue = self.queue(10)
            identifier = queue.add(series(), self.base / "movies", list(range(1, 16)))
            self.until(lambda: "tự thử lại" in queue.details(identifier)["status_text"])
            started = time.monotonic()
            queue.pause()
            self.until(lambda: not queue.busy)
            self.assertLess(time.monotonic() - started, 1)
            self.assertEqual(resolve.call_count, 1)
            self.assertEqual(queue.details(identifier)["failed"], 0)
            self.assertEqual(queue.details(identifier)["state"], "paused")

    def test_server_retry_after_is_obeyed_even_when_default_backoff_is_shorter(self):
        calls = []

        def resolve(model, episode):
            calls.append(time.monotonic())
            if len(calls) == 1:
                raise SourceError("retry later", code="ERR_NETWORK", retryable=True, source_wide=True, retry_after=0.15)
            return {"number": episode.number, "quality": "1080p", "width": 1920, "height": 1080, "vid": episode.video_id}

        with patch("hongguo_download_queue.resolve_episode", side_effect=resolve), \
             patch("hongguo_download_queue.SOURCE_RETRY_DELAYS", (0.01, 0.01, 0.01)):
            queue = self.queue()
            identifier = queue.add(series(), self.base / "movies", [1])
            self.finished(queue, identifier)
            self.assertEqual(len(calls), 2)
            self.assertGreaterEqual(calls[1] - calls[0], 0.14)

    def test_source_retry_deadline_survives_close_reload_and_explicit_resume(self):
        calls = []
        recovered = threading.Event()

        def resolve(model, episode):
            calls.append(time.monotonic())
            if not recovered.is_set():
                raise SourceError("server cooldown", code="DEVICE_REGISTRATION_FAILED", retryable=True,
                                  source_wide=True, retry_after=0.3)
            return {"number": episode.number, "quality": "1080p", "width": 1920, "height": 1080, "vid": episode.video_id}

        with patch("hongguo_download_queue.resolve_episode", side_effect=resolve), \
             patch("hongguo_download_queue.SOURCE_RETRY_DELAYS", (0.01, 0.01, 0.01)):
            queue = self.queue()
            identifier = queue.add(series(), self.base / "movies", [1])
            self.until(lambda: "tự thử lại" in queue.details(identifier)["status_text"])
            queue.close()
            saved = json.loads(queue.path.read_text(encoding="utf-8"))
            self.assertGreater(saved["source_retry_until"], time.time())
            recovered.set()
            restored = self.queue()
            self.assertTrue(restored.paused)
            restored.start()
            self.finished(restored, identifier)
            self.assertEqual(len(calls), 2)
            self.assertGreaterEqual(calls[1] - calls[0], 0.28)
            self.assertEqual(json.loads(restored.path.read_text(encoding="utf-8"))["source_retry_until"], 0)

    def test_invalid_or_unreasonable_saved_cooldown_cannot_stall_queue(self):
        queue = self.queue()
        queue.pause()
        identifier = queue.add(series(), self.base / "movies", [1])
        queue.close()
        saved = json.loads(queue.path.read_text(encoding="utf-8"))
        for bad in (True, "forever", float("inf"), time.time() + 32 * 86400, -1):
            with self.subTest(cooldown=bad):
                saved["source_retry_until"] = bad
                queue.path.write_text(json.dumps(saved), encoding="utf-8")
                restored = self.queue()
                self.assertEqual(restored._source_wait_until, 0)
                self.assertEqual(restored.details(identifier)["state"], "paused")
                restored.close()

    def test_episode_specific_transient_failure_has_bounded_retries(self):
        calls = []

        def resolve(model, episode):
            calls.append(episode.number)
            if episode.number == 1:
                raise SourceError("one unavailable episode", code="MISSING_MODEL", retryable=True, source_wide=False)
            return {"number": episode.number, "quality": "1080p", "width": 1920, "height": 1080, "vid": episode.video_id}

        with patch("hongguo_download_queue.resolve_episode", side_effect=resolve), \
             patch("hongguo_download_queue.SOURCE_RETRY_DELAYS", (0.01, 0.01, 0.01)):
            queue = self.queue(2)
            identifier = queue.add(series(), self.base / "movies", [1, 2])
            self.finished(queue, identifier)
            self.assertEqual(calls.count(1), 3)
            self.assertEqual(calls.count(2), 1)
            self.assertEqual((queue.details(identifier)["completed"], queue.details(identifier)["failed"]), (1, 1))

    def test_eight_distinct_empty_models_start_one_shared_cooldown(self):
        queue = self.queue()
        queue.pause()  # Exercise source policy without background dispatch.
        model = series()
        identifier = queue.add(model, self.base / "movies", list(range(1, 11)))
        task = queue._find(identifier)
        cancel = threading.Event()
        empty = SourceError("empty", code="EMPTY_RESPONSE", retryable=True, retry_after=40)
        with patch("hongguo_download_queue.resolve_episode", side_effect=empty) as resolve:
            for number in range(1, 8):
                with self.assertRaises(EpisodeDeferred):
                    queue._resolve_media_with_recovery(task, model, number, cancel)
                self.assertEqual(queue._source_wait_until, 0)
                self.assertFalse(task["episodes"][str(number)]["source_wide_wait"])
            with self.assertRaises(EpisodeDeferred):
                queue._resolve_media_with_recovery(task, model, 8, cancel)
            self.assertGreaterEqual(queue._source_wait_until - time.monotonic(), 39)
            self.assertTrue(task["episodes"]["8"]["source_wide_wait"])
            with self.assertRaises(EpisodeDeferred):
                queue._resolve_media_with_recovery(task, model, 9, cancel)
            self.assertEqual(resolve.call_count, 8)  # The next worker cannot bypass the shared delay.
            self.assertEqual(len(queue._empty_response_ids), 8)
            self.assertGreater(json.loads(queue.path.read_text(encoding="utf-8"))["source_retry_until"], time.time())
            cancel.set()
            with self.assertRaises(DownloadCancelled):
                queue._resolve_media_with_recovery(task, model, 10, cancel)
            self.assertEqual(resolve.call_count, 8)

    def test_empty_streak_spans_movies_and_success_resets_it(self):
        queue = self.queue()
        queue.pause()
        first, second = series(), series(identifier="7704985117638265999", title="第二部")
        a = queue._find(queue.add(first, self.base / "movies", [1, 4, 5]))
        b = queue._find(queue.add(second, self.base / "movies", [2, 3]))
        empty = SourceError("empty", code="EMPTY_RESPONSE", retryable=True)
        with patch("hongguo_download_queue.EMPTY_RESPONSE_OUTAGE_THRESHOLD", 3), \
             patch("hongguo_download_queue.resolve_episode", side_effect=empty) as resolve:
            for task, model, number in ((a, first, 1), (b, second, 2), (b, second, 3)):
                with self.assertRaises(EpisodeDeferred):
                    queue._resolve_media_with_recovery(task, model, number, threading.Event())
            self.assertGreater(queue._source_wait_until, time.monotonic())
            self.assertEqual(len(queue._empty_response_ids), 3)
            queue._source_wait_until = 0  # Simulate expiration, then one healthy probe.
            resolve.side_effect = None
            resolve.return_value = {"quality": "1080p", "width": 1920, "height": 1080, "vid": first.episodes[3].video_id}
            queue._resolve_media_with_recovery(a, first, 4, threading.Event())
            self.assertEqual(queue._empty_response_ids, set())
            self.assertEqual(queue._source_retry_until, 0)
            resolve.side_effect = empty
            with self.assertRaises(EpisodeDeferred):
                queue._resolve_media_with_recovery(a, first, 5, threading.Event())
            self.assertEqual(queue._source_wait_until, 0)

    def test_interleaved_success_or_other_error_breaks_empty_streak(self):
        queue = self.queue()
        queue.pause()
        model = series()
        task = queue._find(queue.add(model, self.base / "movies", list(range(1, 9))))
        empty = SourceError("empty", code="EMPTY_RESPONSE", retryable=True)
        missing = SourceError("missing", code="MISSING_MODEL", retryable=True)
        healthy = {"quality": "1080p", "width": 1920, "height": 1080, "vid": model.episodes[2].video_id}
        outcomes = [empty, empty, healthy, empty, empty, missing, empty, empty]
        with patch("hongguo_download_queue.EMPTY_RESPONSE_OUTAGE_THRESHOLD", 3), \
             patch("hongguo_download_queue.resolve_episode", side_effect=outcomes):
            for number, outcome in enumerate(outcomes, 1):
                if isinstance(outcome, SourceError):
                    with self.assertRaises(EpisodeDeferred):
                        queue._resolve_media_with_recovery(task, model, number, threading.Event())
                else:
                    queue._resolve_media_with_recovery(task, model, number, threading.Event())
                self.assertEqual(queue._source_wait_until, 0)

    def test_one_empty_episode_still_fails_after_three_attempts(self):
        with patch("hongguo_download_queue.resolve_episode", side_effect=SourceError(
                "empty", code="EMPTY_RESPONSE", retryable=True)) as resolve, \
             patch("hongguo_download_queue.SOURCE_RETRY_DELAYS", (0.01, 0.01, 0.01)), \
             patch("hongguo_download_queue.EMPTY_RESPONSE_OUTAGE_THRESHOLD", 3):
            queue = self.queue()
            identifier = queue.add(series(), self.base / "movies", [1])
            self.finished(queue, identifier)
            self.assertEqual(resolve.call_count, 3)
            self.assertEqual(queue.details(identifier)["failed"], 1)
            self.assertEqual(queue._source_wait_until, 0)
            self.assertEqual(len(queue._empty_response_ids), 1)

    def test_nonretryable_empty_denial_cannot_be_promoted_to_shared_retries(self):
        queue = self.queue()
        queue.pause()
        model = series()
        task = queue._find(queue.add(model, self.base / "movies", [1, 2, 3]))
        empty = SourceError("empty", code="EMPTY_RESPONSE", retryable=True)
        denial = SourceError("denied", code="EMPTY_RESPONSE", retryable=False, status=403)
        with patch("hongguo_download_queue.EMPTY_RESPONSE_OUTAGE_THRESHOLD", 3), \
             patch("hongguo_download_queue.resolve_episode", side_effect=[empty, empty, denial]):
            for number in (1, 2):
                with self.assertRaises(EpisodeDeferred):
                    queue._resolve_media_with_recovery(task, model, number, threading.Event())
            with self.assertRaises(SourceError):
                queue._resolve_media_with_recovery(task, model, 3, threading.Event())
            self.assertEqual(queue._empty_response_ids, set())
            self.assertEqual(queue._source_wait_until, 0)

    def test_restart_saved_two_attempts_are_refunded_when_eight_empties_prove_outage(self):
        queue = self.queue(2)
        queue.pause()
        identifier = queue.add(series(count=12), self.base / "restart-outage", list(range(1, 13)))
        for number in (1, 2):
            queue._find(identifier)["episodes"][str(number)].update(episode_attempts=2, source_attempts=2)
        queue.close()
        calls, seen = [], set()
        recovered = threading.Event()

        def resolve(model, episode):
            calls.append(episode.number)
            if not recovered.is_set():
                seen.add(episode.number)
                raise SourceError("shared empty", code="EMPTY_RESPONSE", retryable=True)
            return {"number": episode.number, "quality": "1080p", "width": 1920, "height": 1080, "vid": episode.video_id}

        with patch("hongguo_download_queue.resolve_episode", side_effect=resolve), \
                patch("hongguo_download_queue.SOURCE_RETRY_DELAYS", (0.15, 0.15, 0.15)):
            restored = self.queue(2)
            restored.start()
            self.until(lambda: len(seen) >= 8 and restored._source_wait_until > time.monotonic())
            self.until(lambda: all(restored._find(identifier)["episodes"][str(n)]["state"] == "waiting" for n in (1, 2)))
            self.assertEqual([restored._find(identifier)["episodes"][str(n)]["episode_attempts"] for n in (1, 2)], [2, 2])
            self.assertEqual(restored.details(identifier)["failed"], 0)
            call_count = len(calls)
            time.sleep(0.03)
            self.assertEqual(len(calls), call_count, "refunding attempts must not bypass shared cooldown")
            recovered.set()
            self.finished(restored, identifier)
        self.assertEqual(restored.details(identifier)["completed"], 12)
        self.assertEqual(sorted(self.downloaded), list(range(1, 13)), "restoring retries must not duplicate transfers")

    def test_confirmed_outage_restores_drained_context_only_for_its_empty_failure(self):
        calls, seen = [], set()
        recovered = threading.Event()

        def resolve(model, episode):
            calls.append(episode.number)
            if episode.number == 1:
                raise SourceError("one missing model", code="MISSING_MODEL", retryable=False)
            if not recovered.is_set():
                seen.add(episode.number)
                if len(seen) == 8:
                    recovered.set()
                raise SourceError("shared empty", code="EMPTY_RESPONSE", retryable=True)
            return {"number": episode.number, "quality": "1080p", "width": 1920, "height": 1080, "vid": episode.video_id}

        with patch("hongguo_download_queue.resolve_episode", side_effect=resolve), \
                patch("hongguo_download_queue.SOURCE_RETRY_DELAYS", (0.02, 0.02, 0.02)):
            queue = self.queue(1)
            queue.pause()
            first = queue.add(series(), self.base / "drained", [1, 2])
            queue._find(first)["episodes"]["2"].update(episode_attempts=2, source_attempts=2)
            with patch.object(queue, "_prepare_task", wraps=queue._prepare_task) as prepare:
                queue.start()
                self.finished(queue, first)
                self.assertEqual(queue.details(first)["failed"], 2)
                second = queue.add(series(), self.base / "other", list(range(3, 11)))
                self.finished(queue, second)
                self.assertEqual(prepare.call_count, 2, "restoring a drained context must not prepare all its failed rows again")
        self.assertEqual(calls.count(1), 1)
        self.assertEqual(calls.count(2), 2)
        self.assertEqual(queue._find(first)["episodes"]["1"]["state"], "failed")
        self.assertEqual(queue._find(first)["episodes"]["2"]["state"], "completed")
        self.assertEqual(queue._find(first)["episodes"]["2"]["episode_attempts"], 2)
        self.assertEqual(queue.details(second)["completed"], 8)

    def test_success_breaks_streak_and_keeps_earlier_exhausted_empty_failed(self):
        calls, seen = [], set()
        recovered = threading.Event()

        def resolve(model, episode):
            calls.append(episode.number)
            if episode.number == 1:
                raise SourceError("isolated empty", code="EMPTY_RESPONSE", retryable=True)
            if episode.number != 2 and not recovered.is_set():
                seen.add(episode.number)
                if len(seen) == 8:
                    recovered.set()
                raise SourceError("later shared outage", code="EMPTY_RESPONSE", retryable=True)
            return {"number": episode.number, "quality": "1080p", "width": 1920, "height": 1080, "vid": episode.video_id}

        with patch("hongguo_download_queue.resolve_episode", side_effect=resolve), \
                patch("hongguo_download_queue.SOURCE_RETRY_DELAYS", (0.02, 0.02, 0.02)):
            queue = self.queue(1)
            queue.pause()
            identifier = queue.add(series(count=11), self.base / "broken-streak", list(range(1, 12)))
            queue._find(identifier)["episodes"]["1"].update(episode_attempts=2, source_attempts=2)
            queue.start()
            self.finished(queue, identifier)
        self.assertEqual(calls.count(1), 1, "a healthy response breaks provenance for the earlier isolated failure")
        self.assertEqual(queue._find(identifier)["episodes"]["1"]["episode_attempts"], 3)
        self.assertEqual((queue.details(identifier)["completed"], queue.details(identifier)["failed"]), (10, 1))

    def test_outage_confirmation_survives_late_terminal_exception_and_later_source_success(self):
        blocked, release, healthy = (threading.Event() for _ in range(3))
        seen, calls = set(), []

        def resolve(model, episode):
            calls.append(episode.number)
            if len(seen) < 8:
                seen.add(episode.number)
                raise SourceError("shared empty", code="EMPTY_RESPONSE", retryable=True)
            healthy.set()
            return {"number": episode.number, "quality": "1080p", "width": 1920, "height": 1080, "vid": episode.video_id}

        with patch("hongguo_download_queue.resolve_episode", side_effect=resolve), \
                patch("hongguo_download_queue.SOURCE_RETRY_DELAYS", (0.02, 0.02, 0.02)):
            queue = self.queue(2)
            queue.pause()
            identifier = queue.add(series(count=10), self.base / "terminal-race", list(range(1, 11)))
            queue._find(identifier)["episodes"]["1"].update(episode_attempts=2, source_attempts=2)
            original = queue._resolve_media_with_recovery

            def delay_terminal(task, model, number, cancel):
                try:
                    return original(task, model, number, cancel)
                except SourceError:
                    if number == 1:
                        blocked.set()
                        release.wait(3)
                    raise

            with patch.object(queue, "_resolve_media_with_recovery", side_effect=delay_terminal):
                try:
                    queue.start()
                    self.assertTrue(blocked.wait(2))
                    self.assertTrue(healthy.wait(3), "other worker must prove recovery while old terminal exception is blocked")
                    self.assertEqual(queue._empty_response_candidates, {})
                    release.set()
                    self.finished(queue, identifier)
                finally:
                    release.set()
        self.assertEqual(queue.details(identifier)["completed"], 10)
        self.assertEqual(calls.count(1), 2)
        self.assertEqual(sorted(self.downloaded), list(range(1, 11)))

    def test_removed_or_individually_paused_empty_candidate_is_not_revived(self):
        for action in ("remove", "pause_task"):
            with self.subTest(action=action):
                calls, seen = [], set()
                recovered = threading.Event()

                def resolve(model, episode):
                    calls.append(episode.number)
                    if not recovered.is_set():
                        seen.add(episode.number)
                        if len(seen) == 8:
                            recovered.set()
                        raise SourceError("shared empty", code="EMPTY_RESPONSE", retryable=True)
                    return {"number": episode.number, "quality": "1080p", "width": 1920, "height": 1080, "vid": episode.video_id}

                with patch("hongguo_download_queue.resolve_episode", side_effect=resolve), \
                        patch("hongguo_download_queue.SOURCE_RETRY_DELAYS", (0.03, 0.03, 0.03)):
                    queue = self.queue(1, directory=action)
                    first = queue.add(series(), self.base / action / "first", [1])
                    if action == "remove":
                        self.finished(queue, first)
                        queue.remove(first)
                    else:
                        self.until(lambda: calls.count(1) >= 1)
                        queue.pause_task(first)
                        self.until(lambda: first not in queue._active)
                    before = calls.count(1)
                    second = queue.add(series(), self.base / action / "second", list(range(2, 10)))
                    self.finished(queue, second)
                self.assertEqual(calls.count(1), before)
                self.assertNotIn(first, queue._active)
                if action == "pause_task":
                    self.assertEqual(queue.details(first)["state"], "paused")
                queue.close()

    def test_shared_empty_cooldown_keeps_existing_transfer_and_recovers(self):
        self.gate = threading.Event()
        recover = threading.Event()
        calls = []

        def resolve(model, episode):
            calls.append(episode.number)
            if episode.number != 1 and not recover.is_set():
                raise SourceError("empty", code="EMPTY_RESPONSE", retryable=True, retry_after=1)
            return {"number": episode.number, "quality": "1080p", "width": 1920, "height": 1080, "vid": episode.video_id}

        with patch("hongguo_download_queue.resolve_episode", side_effect=resolve), \
             patch("hongguo_download_queue.EMPTY_RESPONSE_OUTAGE_THRESHOLD", 3), \
             patch("hongguo_download_queue.SOURCE_RETRY_DELAYS", (0.01, 0.01, 0.01)):
            queue = self.queue(4)
            first = queue.add(series(), self.base / "movies", [1])
            self.assertTrue(self.started.wait(2))
            identifier = queue.add(series(), self.base / "movies", [2, 3, 4, 5])
            self.until(lambda: queue._source_wait_until > time.monotonic())
            self.assertEqual(len(calls), 4)
            self.gate.set()
            self.until(lambda: queue.details(first)["completed"] == 1)
            self.assertEqual(queue.details(identifier)["failed"], 0)
            self.assertTrue(queue.busy)
            self.assertFalse(queue.paused)
            recover.set()
            self.finished(queue, identifier)
            self.assertEqual(queue.details(identifier)["completed"], 4)

    def test_shared_empty_probe_rotates_to_later_healthy_episode_after_cooldown(self):
        calls, call_times = [], []

        def resolve(model, episode):
            calls.append(episode.number)
            call_times.append(time.monotonic())
            if episode.number <= 3:
                raise SourceError("unavailable episode", code="EMPTY_RESPONSE", retryable=True, retry_after=0.15)
            return {"number": episode.number, "quality": "1080p", "width": 1920, "height": 1080, "vid": episode.video_id}

        with patch("hongguo_download_queue.resolve_episode", side_effect=resolve), \
             patch("hongguo_download_queue.EMPTY_RESPONSE_OUTAGE_THRESHOLD", 3), \
             patch("hongguo_download_queue.SOURCE_RETRY_DELAYS", (0.01, 0.01, 0.01)):
            queue = self.queue(1)
            identifier = queue.add(series(), self.base / "movies", [1, 2, 3, 4, 5])
            # Wait for queue verification to commit the completed state; the
            # transfer mock returns before that step, so pausing on its list
            # races the worker's cancellation check.
            self.until(lambda: queue.details(identifier)["completed"] >= 1)
            self.assertIn(4, self.downloaded)
            queue.pause()
            self.until(lambda: not queue.busy)
            self.assertEqual(calls[:4], [1, 2, 3, 4])
            self.assertGreaterEqual(call_times[3] - call_times[2], 0.14)
            self.assertGreaterEqual(queue.details(identifier)["completed"], 1)


    def test_due_retry_in_407_episode_movie_runs_before_the_untouched_tail(self):
        calls, call_times = [], []
        fresh_started = threading.Event()
        release_fresh = threading.Event()
        too_late = threading.Event()

        def resolve(model, episode):
            calls.append(episode.number)
            call_times.append(time.monotonic())
            if episode.number == 1 and calls.count(1) == 1:
                raise SourceError("temporary empty", code="EMPTY_RESPONSE", retryable=True)
            if episode.number == 2:
                fresh_started.set()
                release_fresh.wait(2)
            if episode.number >= 8:
                too_late.set()
            return {"number": episode.number, "quality": "1080p", "width": 1920, "height": 1080, "vid": episode.video_id}

        with patch("hongguo_download_queue.resolve_episode", side_effect=resolve), \
                patch("hongguo_download_queue.SOURCE_RETRY_DELAYS", (0.05, 0.05, 0.05)):
            queue = self.queue(1)
            identifier = queue.add(series(count=407), self.base / "long-movie", list(range(1, 408)))
            task = queue._find(identifier)
            try:
                self.assertTrue(fresh_started.wait(2))
                time.sleep(0.06)  # Retry becomes due while ordinary work owns the slot.
                release_fresh.set()
                self.until(lambda: too_late.is_set() or task["episodes"]["1"]["state"] == "completed")
                queue.pause()
                self.until(lambda: not queue.busy)
            finally:
                release_fresh.set()
            self.assertEqual(task["episodes"]["1"]["state"], "completed",
                             "an expired retry must not wait behind 400 untouched episodes")
            self.assertEqual(calls[:4], [1, 2, 3, 1])
            self.assertGreaterEqual(call_times[3] - call_times[0], 0.05)
            self.assertEqual(self.downloaded.count(1), 1, "retry must not duplicate a completed transfer")

    def test_due_isolated_bad_episode_cannot_starve_healthy_episodes(self):
        calls = []

        def resolve(model, episode):
            calls.append(episode.number)
            if episode.number == 1:
                raise SourceError("one unavailable episode", code="EMPTY_RESPONSE", retryable=True)
            time.sleep(0.015)  # Let the retry become due during real queue work.
            return {"number": episode.number, "quality": "1080p", "width": 1920, "height": 1080, "vid": episode.video_id}

        with patch("hongguo_download_queue.resolve_episode", side_effect=resolve), \
                patch("hongguo_download_queue.SOURCE_RETRY_DELAYS", (0.01, 0.01, 0.01)):
            queue = self.queue(1)
            identifier = queue.add(series(count=12), self.base / "one-bad", list(range(1, 13)))
            self.finished(queue, identifier)
        retries = [index for index, number in enumerate(calls) if number == 1]
        self.assertEqual(len(retries), 3)
        self.assertLess(retries[1], calls.index(6), "retry must be interleaved before the untouched tail")
        self.assertTrue(all(any(number != 1 for number in calls[a+1:b]) for a, b in zip(retries, retries[1:])))
        self.assertEqual(sorted(self.downloaded), list(range(2, 13)))
        self.assertEqual(queue.details(identifier)["failed"], 1)

    def test_all_empty_retries_rotate_with_fresh_probes_and_honor_shared_cooldown(self):
        calls, call_times = [], []
        recovered = threading.Event()

        def resolve(model, episode):
            calls.append(episode.number)
            call_times.append(time.monotonic())
            if episode.number == 6:
                recovered.set()
            if not recovered.is_set():
                raise SourceError("shared empty", code="EMPTY_RESPONSE", retryable=True)
            return {"number": episode.number, "quality": "1080p", "width": 1920, "height": 1080, "vid": episode.video_id}

        with patch("hongguo_download_queue.resolve_episode", side_effect=resolve), \
                patch("hongguo_download_queue.EMPTY_RESPONSE_OUTAGE_THRESHOLD", 2), \
                patch("hongguo_download_queue.SOURCE_RETRY_DELAYS", (0.03, 0.03, 0.03)):
            queue = self.queue(1)
            identifier = queue.add(series(count=10), self.base / "shared-empty", list(range(1, 11)))
            self.finished(queue, identifier)
        recovered_at = calls.index(6)
        self.assertEqual(calls[:7], [1, 2, 3, 1, 4, 2, 5], "due retries must rotate while new probes advance")
        self.assertLess(recovered_at, 10)
        self.assertTrue(all(b-a >= 0.025 for a, b in zip(call_times[1:recovered_at], call_times[2:recovered_at+1])),
                        "interleaving must never bypass the global source cooldown")
        self.assertEqual(sorted(self.downloaded), list(range(1, 11)))
        self.assertEqual(queue.details(identifier)["failed"], 0)


    def test_individual_pause_stops_only_that_movie_and_global_start_preserves_it(self):
        self.gate = threading.Event()
        queue = self.queue(6)
        first = queue.add(series(count=3), self.base / "movies", [1, 2, 3])
        self.until(lambda: self.active == 3)
        other = series("7704985117638265919", "另一部", 3)
        second = queue.add(other, self.base / "movies", [1, 2, 3])
        self.until(lambda: len({sid for sid, _ in self.resolved}) == 2)
        queue.pause_task(first)
        self.until(lambda: first not in queue._active)
        self.assertFalse(queue.paused)
        self.assertTrue(queue.details(first)["individually_paused"])
        self.assertEqual(queue.details(first)["failed"], 0)
        self.assertEqual(queue.details(second)["state"], "running")
        self.gate.set()
        self.finished(queue, second)
        queue.pause()
        queue.start()
        self.assertEqual(queue.details(first)["state"], "paused")
        queue.resume_task(first)
        self.finished(queue, first)
        self.assertEqual(queue.details(first)["completed"], 3)
        self.assertEqual(queue.details(first)["failed"], 0)

    def test_individual_pause_and_single_priority_survive_restart(self):
        queue = self.queue(2)
        queue.pause()
        first = queue.add(series(count=1), self.base / "movies", [1])
        second = queue.add(series("7704985117638265919", "另一部", 1), self.base / "movies", [1])
        queue.pause_task(first)
        queue.prioritize_task(second)
        queue.prioritize_task(first)
        queue.close()
        restored = self.queue(2)
        self.assertTrue(restored.details(first)["priority"])
        self.assertFalse(restored.details(second)["priority"])
        restored.start()
        self.finished(restored, second)
        self.assertEqual(restored.details(first)["state"], "paused")
        self.assertTrue(restored.details(first)["individually_paused"])
        restored.resume_task(first)
        self.finished(restored, first)
        self.assertEqual(restored.details(first)["completed"], 1)

    def test_resume_while_individual_cancellation_drains_uses_fresh_context(self):
        self.gate = threading.Event()
        queue = self.queue(1)
        identifier = queue.add(series(count=1), self.base / "movies", [1])
        self.until(lambda: self.active == 1)
        queue.pause_task(identifier)
        queue.resume_task(identifier)
        self.until(lambda: len(self.resolved) >= 2)
        self.gate.set()
        self.finished(queue, identifier)
        self.assertEqual(queue.details(identifier)["completed"], 1)
        self.assertEqual(queue.details(identifier)["failed"], 0)

    @patch("hongguo_download_queue.TRANSFER_WORKERS", 1)
    def test_priority_gets_bonus_turns_without_starving_other_movies(self):
        queue = self.queue(1)
        queue.pause()
        models = [series(str(7704985117638265918 + n), f"电影{n}", 10) for n in range(3)]
        tasks = [queue.add(model, self.base / "movies", list(range(1, 11))) for model in models]
        queue.prioritize_task(tasks[2])
        queue.start()
        self.finished(queue, tasks[-1])
        first_calls = [sid for sid, _ in self.resolved[:12]]
        self.assertEqual(first_calls[0], models[2].series_id)
        self.assertEqual(set(first_calls), {model.series_id for model in models})
        self.assertGreater(first_calls.count(models[2].series_id), first_calls.count(models[0].series_id))
        self.assertTrue(all(queue.details(key)["completed"] == 10 for key in tasks))
        self.assertLessEqual(self.peak, 1)

    def test_network_rate_excludes_resume_offset_and_validation_progress(self):
        network_ready, validate, validation_ready, finish = (threading.Event() for _ in range(4))

        def wait(event, cancel):
            while not event.wait(0.01):
                if cancel.is_set():
                    raise DownloadCancelled("paused")

        def download(media, path, source_id, cancel=None, progress=None, stage=None):
            stage("download")
            progress(600, 1000)  # Existing bytes resumed from disk are not network traffic.
            time.sleep(0.05)
            progress(800, 1000)
            network_ready.set()
            wait(validate, cancel)
            stage("validation")
            progress(1000, 1000)  # A verification callback must not count as network bytes.
            validation_ready.set()
            wait(finish, cancel)
            tracked_file(Path(path), source_id, media["vid"], quality=media["quality"])
            return Path(path)

        with patch("hongguo_download_queue.download_episode", side_effect=download):
            queue = self.queue(1)
            identifier = queue.add(series(count=1), self.base / "movies", [1])
            try:
                self.assertTrue(network_ready.wait(3))
                snap = queue.details(identifier)
                self.assertEqual(snap["active_downloads"], 1)
                self.assertEqual(snap["stage"], "download")
                self.assertGreater(snap["speed_bps"], 0)
                self.assertLessEqual(snap["speed_bps"], 800)  # At most 200 new bytes / 0.25s.
                self.assertEqual(snap["remaining_bytes"], 200)
                self.assertIsNotNone(snap["eta_seconds"])
                validate.set()
                self.assertTrue(validation_ready.wait(3))
                snap = queue.details(identifier)
                self.assertEqual(snap["active_downloads"], 0)
                self.assertEqual(snap["active_validations"], 1)
                self.assertEqual(snap["speed_bps"], 0)
                self.assertIsNone(snap["eta_seconds"])
                self.assertEqual(snap["stage"], "validation")
            finally:
                validate.set()
                finish.set()
            self.finished(queue, identifier)

    def _source_retry_summary_fixture(self):
        queue = DownloadQueue.__new__(DownloadQueue)
        queue._source_wait_until = 0
        queue._network_events = {"fixture": [(100, 500)]}
        queue._network_started = {"fixture": 99}
        queue.persistence_error = ""
        task = {"id": "fixture", "state": "running", "stage": "waiting",
                "series": {"series_id": "7704985117638265918", "title": "fixture", "episode_count": 3},
                "numbers": [1, 2, 3], "base": str(self.base / "movies"),
                "status_text": "Đang tải tập 2.", "error": "",
                "episodes": {
                    "1": {"state": "waiting", "stage": "source_wait", "retry_at": 990,
                          "source_code": "EMPTY_RESPONSE", "error": "EMPTY_RESPONSE",
                          "total_bytes": 1000, "downloaded_bytes": 0},
                    "2": {"state": "running", "stage": "download", "total_bytes": 1000,
                          "downloaded_bytes": 250},
                    "3": {"state": "completed", "stage": "source_wait", "retry_at": 1010,
                          "source_code": "EMPTY_RESPONSE", "error": "old completed diagnostic",
                          "total_bytes": 1000, "downloaded_bytes": 1000}}}
        return queue, task

    def test_expired_source_retry_is_queued_without_active_source_wait(self):
        queue, task = self._source_retry_summary_fixture()
        before = json.loads(json.dumps(task))
        with patch("hongguo_download_queue.time.monotonic", return_value=100), \
             patch("hongguo_download_queue.time.time", return_value=1000):
            summary = queue._summary(task)
            self.assertFalse(summary["source_wait"])
            self.assertEqual(summary["pending_source_retries"], 1)
            self.assertEqual(summary["stage"], "download")
            self.assertEqual(summary["active_downloads"], 1)
            self.assertEqual(summary["speed_bps"], 500)
            self.assertIsNone(summary["eta_seconds"], "queued source retries still make an ETA unreliable")
            self.assertEqual(task, before, "presentation must preserve detail errors and transfer state")
            task["episodes"]["2"].update(state="waiting", stage="waiting")
            idle_summary = queue._summary(task)
            self.assertEqual(idle_summary["stage"], "waiting")
            self.assertFalse(idle_summary["source_wait"])
            self.assertEqual(idle_summary["pending_source_retries"], 1)

    def test_active_source_wait_retains_cooldown_and_pending_retry_count(self):
        for cause in ("episode_deadline", "global_cooldown", "running_source_wait"):
            with self.subTest(cause=cause):
                queue, task = self._source_retry_summary_fixture()
                if cause == "episode_deadline":
                    task["episodes"]["1"]["retry_at"] = 1001
                elif cause == "global_cooldown":
                    queue._source_wait_until = 101
                else:
                    task["episodes"]["1"]["state"] = "running"
                with patch("hongguo_download_queue.time.monotonic", return_value=100), \
                     patch("hongguo_download_queue.time.time", return_value=1000):
                    summary = queue._summary(task)
                    self.assertTrue(summary["source_wait"])
                    self.assertEqual(summary["pending_source_retries"], 0 if cause == "running_source_wait" else 1)
                    self.assertEqual(summary["stage"], "download")
                    task["state"] = "paused"
                    self.assertFalse(queue._summary(task)["source_wait"])

    def test_unknown_remaining_sizes_or_source_wait_never_show_eta(self):
        self.gate = threading.Event()
        queue = self.queue(1)
        identifier = queue.add(series(count=2), self.base / "movies", [1, 2])
        self.until(lambda: self.active == 1)
        snap = queue.details(identifier)
        self.assertIsNone(snap["remaining_bytes"])
        self.assertIsNone(snap["eta_seconds"])
        queue.pause_task(identifier)
        self.until(lambda: identifier not in queue._active)
        self.assertEqual(queue.details(identifier)["speed_bps"], 0)

    def test_conversion_stage_is_not_network_or_completed_until_verified(self):
        converting, finish = threading.Event(), threading.Event()

        def download(media, path, source_id, cancel=None, progress=None, stage=None):
            stage("download")
            progress(0, 1000)
            progress(1000, 1000)
            stage("conversion_wait")
            stage("conversion")
            converting.set()
            while not finish.wait(0.01):
                if cancel.is_set():
                    raise DownloadCancelled("paused")
            stage("validation")
            tracked_file(Path(path), source_id, media["vid"], quality=media["quality"])
            return Path(path)

        with patch("hongguo_download_queue.download_episode", side_effect=download):
            queue = self.queue(1)
            identifier = queue.add(series(count=1), self.base / "movies", [1])
            try:
                self.assertTrue(converting.wait(3))
                snap = queue.details(identifier)
                self.assertEqual(snap["stage"], "conversion")
                self.assertEqual(snap["active_conversions"], 1)
                self.assertEqual(snap["completed"], 0)
                self.assertEqual(snap["active_downloads"], 0)
                self.assertEqual(snap["speed_bps"], 0)
                self.assertIsNone(snap["eta_seconds"])
            finally:
                finish.set()
            self.finished(queue, identifier)
            self.assertEqual(queue.details(identifier)["completed"], 1)

    def test_conversion_time_updates_status_without_network_completion_or_packet_saves(self):
        converting, finish = threading.Event(), threading.Event()
        callbacks = {}

        def download(media, path, source_id, cancel=None, progress=None, stage=None):
            stage("download")
            progress(0, 1000)
            progress(1000, 1000)
            stage("conversion")
            callbacks["stage"] = stage
            converting.set()
            while not finish.wait(0.01):
                if cancel.is_set():
                    raise DownloadCancelled("paused")
            tracked_file(Path(path), source_id, media["vid"], quality=media["quality"])
            return Path(path)

        with patch("hongguo_download_queue.download_episode", side_effect=download):
            queue = self.queue(1)
            identifier = queue.add(series(count=1), self.base / "movies", [1])
            try:
                self.assertTrue(converting.wait(3))
                with patch.object(queue, "_save", wraps=queue._save) as save:
                    callbacks["stage"]({"stage": "conversion", "seconds": 30.0, "duration": 120.0})
                    snap = queue.details(identifier)
                    self.assertEqual(snap["status_text"], "Đang chuyển video tập 1: 25%.")
                    self.assertEqual(snap["episodes"][0]["conversion_seconds"], 30)
                    callbacks["stage"]({"stage": "conversion", "seconds": 120, "duration": 120,
                                         "url": "secret-media-reference", "contentKey": "secret-key"})
                    for payload in (
                        {"seconds": float("nan"), "duration": 120},
                        {"seconds": 20, "duration": float("inf")},
                        {"seconds": -1, "duration": 120}, {"seconds": 121, "duration": 120},
                        {"seconds": 0, "duration": 0}, {"seconds": True, "duration": 120},
                        {"seconds": "30", "duration": 120}, {"seconds": 30, "duration": False},
                        {"seconds": 10 ** 400, "duration": 10 ** 400}, {},
                    ):
                        callbacks["stage"]({"stage": "conversion", **payload})
                    callbacks["stage"]({"stage": "secret-stage", "seconds": 1, "duration": 2})
                    save.assert_not_called()
                snap = queue.details(identifier)
                row = snap["episodes"][0]
                self.assertEqual(snap["status_text"], "Đang chuyển video tập 1: 100%.")
                self.assertEqual((row["conversion_seconds"], row["conversion_duration"]), (120.0, 120.0))
                self.assertEqual(row["state"], "running")
                self.assertEqual(snap["completed"], 0)
                self.assertEqual(snap["active_conversions"], 1)
                self.assertEqual(snap["active_downloads"], 0)
                self.assertEqual(snap["speed_bps"], 0)
                self.assertEqual(snap["downloaded_bytes"], 1000)
                self.assertLess(snap["progress"], 100)
                self.assertNotIn("secret", json.dumps(snap))
            finally:
                finish.set()
            self.finished(queue, identifier)
            self.assertEqual(queue.details(identifier)["completed"], 1)
            saved = json.loads(queue.path.read_text(encoding="utf-8"))
            stored = saved["tasks"][0]["episodes"]["1"]
            self.assertEqual((stored["conversion_seconds"], stored["conversion_duration"]), (120.0, 120.0))
            self.assertNotIn("secret", json.dumps(saved))

    def test_conversion_time_remains_in_failure_debug_state(self):
        def download(media, path, source_id, cancel=None, progress=None, stage=None):
            stage("conversion")
            stage({"stage": "conversion", "seconds": 12.5, "duration": 120})
            raise RuntimeError("conversion stopped")

        with patch("hongguo_download_queue.download_episode", side_effect=download):
            queue = self.queue(1)
            identifier = queue.add(series(count=1), self.base / "movies", [1])
            self.finished(queue, identifier)
            snapshot = queue.details(identifier)
            self.assertEqual((snapshot["completed"], snapshot["failed"]), (0, 1))
            saved = json.loads(queue.path.read_text(encoding="utf-8"))
            row = saved["tasks"][0]["episodes"]["1"]
            self.assertEqual((row["conversion_seconds"], row["conversion_duration"]), (12.5, 120.0))
            self.assertEqual(row["state"], "failed")

    def test_exact_existing_target_folder_persists_without_adopting_old_files(self):
        queue = self.queue(1)
        base = self.base / "movies"
        target = base / "Existing folder name"
        target.mkdir(parents=True)
        existing = target / "01.mp4"
        existing.write_bytes(b"unknown user-owned video")
        identifier = queue.add(series(count=2), base, [2], target_folder=target)
        self.library.reserve.assert_not_called()
        self.finished(queue, identifier)
        self.assertEqual(queue.details(identifier)["destination"], str(target.resolve()))
        self.assertEqual(existing.read_bytes(), b"unknown user-owned video")
        self.assertEqual(queue.details(identifier)["completed"], 1)
        self.assertTrue((target / "02.mp4").is_file())
        queue.close()
        restored = self.queue(1)
        self.assertEqual(restored.details(identifier)["destination"], str(target.resolve()))
        for invalid in [Path("relative"), base, self.base, base / "missing", target / "nested"]:
            with self.subTest(target=invalid), self.assertRaises(ValueError):
                restored.add(series(count=1), base, [1], target_folder=invalid)

    def test_numbered_path_is_reserved_once_and_persists_through_restart_and_retry(self):
        destination = (self.base / "movies" / "800.1 测试剧集").resolve()
        self.library.reserve.side_effect = lambda _series, _base, request_id: {
            "serial": "800.1", "folder": destination, "run_id": request_id}
        queue = self.queue(1)
        queue.pause()
        identifier = queue.add(series(count=2), self.base / "movies", [1, 2])
        self.assertEqual(queue.add(series(count=2), self.base / "movies", [1, 2]), identifier)
        self.assertEqual(self.library.reserve.call_count, 1)
        self.assertEqual(self.library.reserve.call_args.kwargs["request_id"], identifier)
        self.assertEqual(queue.details(identifier)["serial"], "800.1")
        self.assertEqual(queue.details(identifier)["destination"], str(destination))
        queue.close()
        restored = self.queue(1)
        self.assertEqual(restored.details(identifier)["destination"], str(destination))
        self.assertEqual(self.library.reserve.call_count, 1)
        restored.start()
        self.finished(restored, identifier)
        self.assertEqual(restored.details(identifier)["completed"], 2)
        restored.retry_missing(identifier)
        self.finished(restored, identifier)
        self.assertEqual(self.library.reserve.call_count, 1)
        self.assertEqual(self.downloaded, [1, 2])

    def test_fresh_add_after_completion_or_removal_allocates_new_run_without_overwrite(self):
        allocations = []
        def reserve(_model, base, request_id):
            run = len(allocations)+1
            serial = "800.1" + (f"-{run}" if run > 1 else "")
            result = {"serial": serial, "folder": Path(base) / f"{serial} 测试剧集", "run_id": request_id}
            allocations.append(result)
            return result
        self.library.reserve.side_effect = reserve
        queue = self.queue(1)
        first = queue.add(series(count=1), self.base / "movies", [1])
        self.finished(queue, first)
        original = Path(queue.details(first)["destination"]) / "01.mp4"
        before = original.read_bytes()
        second = queue.add(series(count=1), self.base / "movies", [1])
        self.assertNotEqual(second, first)
        self.finished(queue, second)
        self.assertEqual(queue.details(second)["serial"], "800.1-2")
        self.assertEqual(original.read_bytes(), before)
        queue.remove(second)
        queue.pause()
        third = queue.add(series(count=1), self.base / "movies", [1])
        self.assertEqual(queue.details(third)["serial"], "800.1-3")
        self.assertEqual(len({entry["folder"] for entry in allocations}), 3)

    def test_legacy_saved_task_keeps_its_original_folder_without_allocation(self):
        queue = self.queue(1)
        queue.pause()
        identifier = queue.add(series(count=1), self.base / "movies", [1])
        queue.close()
        saved = json.loads(queue.path.read_text(encoding="utf-8"))
        for key in ("allocated_folder", "serial", "run_id", "history_pending", "history_error"):
            saved["tasks"][0].pop(key, None)
        queue.path.write_text(json.dumps(saved, ensure_ascii=False), encoding="utf-8")
        self.library.reserve.reset_mock()
        restored = self.queue(1)
        self.assertEqual(restored.details(identifier)["destination"], str((self.base / "movies" / "测试剧集").resolve()))
        restored.start()
        self.finished(restored, identifier)
        self.library.reserve.assert_not_called()

    def test_history_records_only_verified_successes_in_selected_range(self):
        self.failures.add(2)
        queue = self.queue(3)
        identifier = queue.add(series(count=5), self.base / "movies", [1, 2, 3])
        self.finished(queue, identifier)
        verified = {number for call in self.library.record_verified.call_args_list for number in call.args[2]}
        self.assertEqual(verified, {1, 3})
        self.assertEqual(queue.details(identifier)["completed"], 2)
        self.assertEqual(queue.details(identifier)["failed"], 1)

    def test_history_existing_file_batch_excludes_unknown_file(self):
        model = series(count=2)
        folder = self.base / "movies" / "existing"
        source_id = f"hongguo:{model.series_id}:{model.episodes[0].video_id}:1080p"
        tracked_file(folder / "01.mp4", source_id, model.episodes[0].video_id)
        (folder / "02.mp4").write_bytes(b"unknown original")
        queue = self.queue(1)
        identifier = queue.add(model, folder.parent, [1, 2], target_folder=folder)
        self.finished(queue, identifier)
        self.assertEqual([call.args[2] for call in self.library.record_verified.call_args_list], [[1]])
        self.assertEqual(self.downloaded, [])
        self.assertEqual((folder / "02.mp4").read_bytes(), b"unknown original")

    def test_history_failure_keeps_verified_video_complete_and_retries_on_finish(self):
        self.library.record_verified.side_effect = OSError("database unavailable")
        queue = self.queue(1)
        identifier = queue.add(series(count=1), self.base / "movies", [1])
        self.finished(queue, identifier)
        detail = queue.details(identifier)
        self.assertEqual((detail["state"], detail["completed"], detail["failed"]), ("completed", 1, 0))
        self.assertIn("lịch sử tải", detail["error"])
        self.assertEqual(self.library.record_verified.call_count, 2)
        self.library.record_verified.side_effect = None
        queue.retry_missing(identifier)
        self.finished(queue, identifier)
        self.assertEqual(queue.details(identifier)["error"], "")
        self.assertEqual(self.downloaded, [1])

    def test_allocated_path_outside_base_is_rejected_before_scheduling(self):
        self.library.reserve.side_effect = lambda _model, base, request_id: {
            "serial": "800.1", "folder": Path(base).parent / "outside", "run_id": request_id}
        queue = self.queue(1)
        with self.assertRaises(ValueError):
            queue.add(series(count=1), self.base / "movies", [1])
        self.assertEqual(queue.snapshots(), [])

    def test_real_registry_survives_card_removal_and_restart_with_range_history(self):
        from hongguo_download_library import DownloadLibrary as RealLibrary, get_download_marks
        model = series(count=3)
        with patch("hongguo_download_queue.DownloadLibrary", RealLibrary):
            queue = self.queue(1)
            first = queue.add(model, self.base / "movies", [1])
            self.finished(queue, first)
            self.assertEqual(queue.details(first)["serial"], "800.1")
            mark = get_download_marks(self.base / "data")[model.series_id]
            self.assertEqual((mark["state"], mark["completed_count"], mark["total_count"]), ("partial", 1, 3))
            first_path = Path(queue.details(first)["destination"]) / "01.mp4"
            before = first_path.read_bytes()
            queue.remove(first)
            queue.close()
            restored = self.queue(1)
            restored.start()
            second = restored.add(model, self.base / "movies", [2, 3])
            self.finished(restored, second)
            self.assertEqual(restored.details(second)["serial"], "800.1-2")
            mark = get_download_marks(self.base / "data")[model.series_id]
            self.assertEqual((mark["state"], mark["completed_count"], mark["total_count"]), ("complete", 3, 3))
            self.assertEqual(first_path.read_bytes(), before)
            self.assertEqual(self.downloaded, [1, 2, 3])

    def test_channel_allocated_folder_survives_restart_retry_and_new_copy(self):
        from hongguo_download_library import DownloadLibrary as RealLibrary, set_movie_channel
        model = series(title="云端仙途第二季", count=2)
        data = self.base / "data"
        set_movie_channel(data, "Cáo", series_id=model.series_id, title=model.title)
        with patch("hongguo_download_queue.DownloadLibrary", RealLibrary):
            queue = self.queue(1)
            first = queue.add(model, self.base / "movies", [1, 2])
            self.finished(queue, first)
            destination = Path(queue.details(first)["destination"])
            self.assertEqual(destination.name, "800.2 云端仙途第二季 - Cáo")
            original = (destination / "01.mp4").read_bytes()
            set_movie_channel(data, "Phúc", series_id=model.series_id, title=model.title)
            queue.close()
            restored = self.queue(1)
            self.assertEqual(restored.details(first)["destination"], str(destination))
            self.assertEqual(restored.details(first)["serial"], "800.2")
            (destination / "02.mp4").unlink()
            self.downloaded.clear()
            self.resolved.clear()
            restored.start()
            restored.retry_missing(first)
            self.finished(restored, first)
            self.assertEqual(self.downloaded, [2])
            self.assertEqual(self.resolved, [(model.series_id, 2)])
            self.assertEqual((destination / "01.mp4").read_bytes(), original)
            self.assertEqual(restored.details(first)["destination"], str(destination))
            second = restored.add(model, self.base / "movies", [1, 2])
            self.finished(restored, second)
            second_path = Path(restored.details(second)["destination"])
            self.assertEqual(second_path.name, "800.2-2 云端仙途第二季 - Phúc")
            self.assertNotEqual(second_path, destination)
            self.assertEqual((destination / "01.mp4").read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
