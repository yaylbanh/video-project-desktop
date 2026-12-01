"""Completion cleanup preserves resumability and never touches active files."""
import hashlib
import json
import os
from pathlib import Path
import tempfile
import subprocess
import sys
import threading
from contextlib import contextmanager
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from hongguo_download_state import (
    _raw_file_lock, archived_metadata_path, cleanup_completed, legacy_metadata_path,
    local_archived_metadata_path, read_metadata, read_metadata_path, series_manifest_path,
    record_cache_owner,
)
from hongguo_download_transfer import DownloadError, _file_lock


class DownloadStateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        storage = patch("hongguo_download_state.state_storage_root", return_value=Path(self.temp.name) / "app-data" / "download-state")
        storage.start()
        self.addCleanup(storage.stop)
        self.folder = Path(self.temp.name) / "电影"
        self.folder.mkdir()
        self.video = self.folder / "01.mp4"
        self.video.write_bytes(b"verified movie fixture")
        self.metadata = {
            "version": 1, "source": hashlib.sha256(b"series:episode:quality").hexdigest(),
            "state": "complete", "size": self.video.stat().st_size,
            "sha256": hashlib.sha256(self.video.read_bytes()).hexdigest(),
            "source_id": "series:episode:quality", "quality": "1080p", "playable": True,
            "verification": {"video_frames": 3, "audio_frames": 4},
        }
        self.legacy = legacy_metadata_path(self.video)
        self.legacy.write_text(json.dumps(self.metadata, ensure_ascii=False), encoding="utf-8")
        self.lock = self.video.with_name(self.video.name + ".download.lock")
        self.lock.write_bytes(b"0")

    def cleanup(self, paths=None):
        return cleanup_completed(self.folder, paths if paths is not None else [self.video])

    def test_completion_archives_exact_provenance_and_removes_only_released_sidecars(self):
        raw = self.legacy.read_bytes()
        before = self.video.read_bytes()
        report = self.cleanup()
        self.assertEqual(report, {"archived": 1, "locks_removed": 1, "skipped": 0, "errors": []})
        self.assertFalse(self.legacy.exists())
        self.assertFalse(self.lock.exists())
        self.assertEqual(archived_metadata_path(self.video).read_bytes(), raw)
        self.assertEqual(read_metadata(self.video), self.metadata)
        self.assertEqual(read_metadata_path(self.video), archived_metadata_path(self.video))
        self.assertEqual(self.video.read_bytes(), before)
        self.assertEqual(self.cleanup()["archived"], 0)
        self.assertEqual(read_metadata(self.video), self.metadata)

    def test_archive_is_outside_movie_and_released_local_state_is_absent(self):
        self.cleanup()
        self.assertNotIn(self.folder, archived_metadata_path(self.video).parents)
        self.assertEqual([path.name for path in self.folder.iterdir()], ["01.mp4"])

    def test_retained_clean_episode_needs_no_reopening_metadata_or_writer_lock(self):
        self.cleanup()
        with patch("hongguo_download_state._archive_metadata", side_effect=AssertionError("unnecessary archive")), \
             patch("hongguo_download_state.read_metadata", side_effect=AssertionError("unnecessary metadata read")), \
             patch("hongguo_download_state._lock_pair", side_effect=AssertionError("unnecessary writer lock")):
            report = cleanup_completed(self.folder, [self.video], retained_paths=[self.video])
        self.assertEqual(report, {"archived": 0, "locks_removed": 0, "skipped": 0, "errors": []})
        self.assertTrue(self.video.exists())

    def test_retained_episode_still_archives_local_sidecars(self):
        report = cleanup_completed(self.folder, [self.video], retained_paths=[self.video])
        self.assertEqual(report["archived"], 1)
        self.assertFalse(self.legacy.exists())
        self.assertFalse(self.lock.exists())
        self.assertEqual(read_metadata(self.video), self.metadata)

    def test_retained_episode_still_honors_busy_legacy_guard(self):
        local = local_archived_metadata_path(self.video)
        local.parent.mkdir()
        self.legacy.replace(local)
        guard = local.parent / (self.lock.name + ".guard")
        with _raw_file_lock(guard):
            report = cleanup_completed(self.folder, [self.video], retained_paths=[self.video])
        self.assertEqual(report["skipped"], 1)
        self.assertTrue(local.exists())

    def test_retained_episode_never_bypasses_hash_before_owned_cache_deletion(self):
        self.cleanup()
        cache = self.source_cache("partial")
        self.video.write_bytes(b"x" * self.video.stat().st_size)
        report = cleanup_completed(self.folder, [self.video], retained_paths=[self.video])
        self.assertTrue(report["errors"])
        self.assertTrue(cache.with_name(cache.name + ".part").exists())

    def test_retained_source_map_keeps_unrelated_cache_without_reopening_clean_episode(self):
        self.cleanup()
        cache = self.source_cache("partial", source_id="other-series:other-episode:1080p")
        with patch("hongguo_download_state._archive_metadata", side_effect=AssertionError("unrelated episode")), \
             patch("hongguo_download_state._retire_episode_caches", side_effect=AssertionError("unrelated episode")):
            report = cleanup_completed(self.folder, [self.video],
                                       retained_paths={self.video: self.metadata["source_id"]})
        self.assertFalse(report["errors"])
        self.assertTrue(cache.with_name(cache.name + ".part").exists())

    def test_retained_source_map_does_not_skip_own_cache_final_hash(self):
        self.cleanup()
        cache = self.source_cache("partial")
        self.video.write_bytes(b"x" * self.video.stat().st_size)
        report = cleanup_completed(self.folder, [self.video],
                                   retained_paths={self.video: self.metadata["source_id"]})
        self.assertTrue(report["errors"])
        self.assertTrue(cache.with_name(cache.name + ".part").exists())

    def test_retained_hint_does_not_hide_missing_or_external_file(self):
        self.cleanup()
        outside = self.folder.parent / "outside.mp4"
        outside.write_bytes(b"untouched")
        paths = [outside, self.folder / "missing.mp4"]
        report = cleanup_completed(self.folder, paths, retained_paths=paths)
        self.assertEqual(report["skipped"], 2)
        self.assertEqual(outside.read_bytes(), b"untouched")

    def test_twenty_thousand_retained_clean_files_use_one_inventory_no_episode_reads(self):
        paths = [self.folder / f"{number:05d}.mp4" for number in range(10000, 30000)]
        entries = [SimpleNamespace(name=path.name, is_symlink=lambda: False,
                                   is_file=lambda **kwargs: True) for path in paths]
        with patch("hongguo_download_state.os.scandir") as scan, \
             patch("hongguo_download_state.read_metadata", side_effect=AssertionError("per-episode read")), \
             patch("hongguo_download_state._lock_pair", side_effect=AssertionError("per-episode lock")), \
             patch("hongguo_download_state._archive_metadata", side_effect=AssertionError("per-episode archive")):
            scan.return_value.__enter__.return_value = iter(entries)
            report = cleanup_completed(self.folder, paths, retained_paths=paths)
        self.assertEqual(scan.call_count, 1)
        self.assertFalse(report["errors"])
        self.assertEqual(report["skipped"], 0)

    def test_active_current_writer_is_skipped_without_moving_anything(self):
        with _file_lock(self.lock):
            report = self.cleanup()
            self.assertEqual(report["skipped"], 1)
            self.assertTrue(self.legacy.exists())
            self.assertTrue(self.lock.exists())
            with self.assertRaises(DownloadError):
                with _file_lock(self.lock):
                    self.fail("duplicate lock acquired")
        self.assertEqual(self.cleanup()["archived"], 1)

    def test_active_legacy_writer_is_also_skipped(self):
        with _raw_file_lock(self.lock):
            report = self.cleanup()
            self.assertEqual(report["skipped"], 1)
            self.assertTrue(self.legacy.exists())
            self.assertFalse(archived_metadata_path(self.video).exists())

    def test_partial_and_unselected_sidecars_are_untouched(self):
        self.metadata["state"] = "partial"
        self.legacy.write_text(json.dumps(self.metadata), encoding="utf-8")
        other = self.folder / "02.mp4.download.json"
        other.write_bytes(b"unselected")
        report = self.cleanup()
        self.assertEqual(report["archived"], 0)
        self.assertTrue(report["errors"])
        self.assertTrue(self.legacy.exists())
        self.assertTrue(self.lock.exists())
        self.assertEqual(other.read_bytes(), b"unselected")

    def test_outside_folder_and_missing_files_are_retained(self):
        outside = self.folder.parent / "outside.mp4"
        outside.write_bytes(b"other")
        sidecar = legacy_metadata_path(outside)
        sidecar.write_bytes(b"unrelated")
        report = self.cleanup([outside, self.folder / "missing.mp4"])
        self.assertEqual(report["skipped"], 2)
        self.assertEqual(sidecar.read_bytes(), b"unrelated")
        self.assertEqual(outside.read_bytes(), b"other")

    def test_archive_failure_keeps_original_metadata_and_video(self):
        with patch("hongguo_download_state.os.replace", side_effect=OSError("disk full")):
            report = self.cleanup()
        self.assertTrue(report["errors"])
        self.assertEqual(read_metadata(self.video), self.metadata)
        self.assertTrue(self.legacy.exists())
        self.assertTrue(self.video.exists())
        self.assertFalse(list((self.folder / ".hongguo-state").glob("*.tmp-*")))

    def test_conflicting_archive_is_not_overwritten_or_used_for_bad_legacy(self):
        archive = archived_metadata_path(self.video)
        archive.parent.mkdir(parents=True)
        old = dict(self.metadata, source="f" * 64)
        archive.write_text(json.dumps(old), encoding="utf-8")
        report = self.cleanup()
        self.assertTrue(report["errors"])
        self.assertEqual(json.loads(archive.read_text()), old)
        self.assertEqual(read_metadata(self.video), self.metadata)
        self.legacy.write_bytes(b"broken json")
        with self.assertRaises(ValueError):
            read_metadata(self.video)

    def test_size_mismatch_never_archived(self):
        self.video.write_bytes(b"modified")
        report = self.cleanup()
        self.assertTrue(report["errors"])
        self.assertTrue(self.legacy.exists())
        self.assertFalse(archived_metadata_path(self.video).exists())

    def test_missing_records_are_untracked_and_duplicate_paths_clean_only_once(self):
        report = self.cleanup([self.video, self.video])
        self.assertEqual(report["archived"], 1)
        unknown = self.folder / "02.mp4"
        unknown.write_bytes(b"local user video")
        self.assertEqual(read_metadata(unknown), {})
        self.assertEqual(self.cleanup([unknown])["skipped"], 1)
        self.assertEqual(unknown.read_bytes(), b"local user video")

    def test_episode_cleanup_overlaps_four_files_with_serial_monotonic_progress(self):
        import hongguo_download_state as state
        paths = [self.video]
        for number in range(2, 9):
            path = self.folder / f"{number:02d}.mp4"
            path.write_bytes(self.video.read_bytes())
            legacy_metadata_path(path).write_text(json.dumps(self.metadata), encoding="utf-8")
            paths.append(path)
        barrier = threading.Barrier(4, timeout=10)
        guard = threading.Lock()
        active = peak = 0
        archive = state._archive_metadata
        callbacks = []
        coordinator = threading.get_ident()

        def overlapping_archive(path):
            nonlocal active, peak
            with guard:
                active += 1
                peak = max(peak, active)
            try:
                barrier.wait()
                return archive(path)
            finally:
                with guard:
                    active -= 1

        with patch("hongguo_download_state._archive_metadata", side_effect=overlapping_archive):
            report = cleanup_completed(self.folder, paths + [self.video],
                progress=lambda done, total: callbacks.append((done, total, threading.get_ident())))
        self.assertEqual(peak, 4)
        self.assertEqual(report, {"archived": 8, "locks_removed": 8, "skipped": 0, "errors": []})
        self.assertEqual(callbacks, [(done, 8, coordinator) for done in range(9)])
        for path in paths:
            self.assertEqual(path.read_bytes(), b"verified movie fixture")
            self.assertEqual(read_metadata(path), self.metadata)
            self.assertFalse(legacy_metadata_path(path).exists())

    def test_parallel_episodes_preserve_busy_and_changed_files_and_clean_other_files(self):
        paths = [self.video]
        for number in range(2, 7):
            path = self.folder / f"{number:02d}.mp4"
            path.write_bytes(self.video.read_bytes())
            legacy_metadata_path(path).write_text(json.dumps(self.metadata), encoding="utf-8")
            paths.append(path)
        paths[1].write_bytes(b"modified user video")
        with _raw_file_lock(self.lock):
            report = self.cleanup(paths)
        self.assertEqual(report["archived"], 4)
        self.assertEqual(report["skipped"], 2)
        self.assertEqual(len(report["errors"]), 1)
        self.assertTrue(self.legacy.exists())
        self.assertTrue(legacy_metadata_path(paths[1]).exists())
        self.assertEqual(paths[1].read_bytes(), b"modified user video")
        self.assertTrue(all(not legacy_metadata_path(path).exists() for path in paths[2:]))

    def test_empty_cache_locks_retire_in_parallel_without_touching_payloads(self):
        import hongguo_download_state as state
        cache = self.folder / ".hongguo-cache"
        cache.mkdir()
        locks = [cache / (f"{number:024x}" + ".source.mp4.download.lock") for number in range(8)]
        lock_names = {path.name for path in locks}
        for lock in locks:
            lock.write_bytes(b"0")
        payload = cache / ("f" * 24 + ".source.mp4")
        payload.write_bytes(b"keep unknown download")
        payload_lock = payload.with_name(payload.name + ".download.lock")
        payload_lock.write_bytes(b"0")
        lock_pair = state._lock_pair
        barrier = threading.Barrier(4, timeout=10)
        guard = threading.Lock()
        active = peak = 0

        @contextmanager
        def overlapping_lock(path, **kwargs):
            nonlocal active, peak
            with lock_pair(path, **kwargs):
                if path.name not in lock_names:
                    yield
                    return
                with guard:
                    active += 1
                    peak = max(peak, active)
                try:
                    barrier.wait()
                    yield
                finally:
                    with guard:
                        active -= 1

        with patch("hongguo_download_state._lock_pair", side_effect=overlapping_lock):
            report = self.cleanup()
        self.assertEqual(peak, 4)
        self.assertEqual(report, {"archived": 1, "locks_removed": 9, "skipped": 0, "errors": []})
        self.assertTrue(all(not lock.exists() for lock in locks))
        self.assertEqual(payload.read_bytes(), b"keep unknown download")
        self.assertTrue(payload_lock.exists())

    def test_legacy_hidden_folder_migrates_identity_and_guards_leaving_only_media_assets(self):
        local = local_archived_metadata_path(self.video)
        local.parent.mkdir()
        self.legacy.replace(local)
        (local.parent / (self.lock.name + ".guard")).write_bytes(b"0")
        manifest = {"version": 1, "series_id": "7704985117638265918", "title": "电影",
                    "managed_assets": {}, "preserved_assets": [], "video_files_adopted": False}
        (self.folder / ".hongguo-series.json").write_text(json.dumps(manifest), encoding="utf-8")
        (self.folder / ".hongguo-series.lock").write_bytes(b"0")
        (local.parent / ".hongguo-series.lock.guard").write_bytes(b"0")
        (self.folder / "cover.jpg").write_bytes(b"cover fixture")
        (self.folder / "简介.txt").write_bytes(b"description fixture")
        cache = self.folder / ".hongguo-cache"
        (cache / ".hongguo-state").mkdir(parents=True)
        cache_lock = cache / ("a" * 24 + ".source.mp4.download.lock")
        cache_lock.write_bytes(b"0")
        (cache / ".hongguo-state" / (cache_lock.name + ".guard")).write_bytes(b"0")
        before = self.video.read_bytes()
        self.assertEqual(read_metadata(self.video), self.metadata)
        self.assertTrue(local.exists(), "reading alone must not migrate files")
        result = self.cleanup()
        self.assertFalse(result["errors"])
        self.assertEqual({path.name for path in self.folder.iterdir()}, {"01.mp4", "cover.jpg", "简介.txt"})
        self.assertEqual(read_metadata(self.video), self.metadata)
        self.assertEqual(json.loads(series_manifest_path(self.folder).read_text(encoding="utf-8")), manifest)
        self.assertEqual(self.video.read_bytes(), before)

    def test_central_records_are_readable_after_process_restart(self):
        self.cleanup()
        data_root = Path(self.temp.name) / "app-data"
        script = ("import json,sys; from hongguo_download_state import configure_state_root,read_metadata; "
                  "configure_state_root(sys.argv[1]); print(json.dumps(read_metadata(sys.argv[2])))")
        run = subprocess.run([sys.executable, "-c", script, str(data_root), str(self.video)],
                             cwd=Path(__file__).parent, capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(run.stdout), self.metadata)

    def test_active_old_guard_preserves_local_archive(self):
        local = local_archived_metadata_path(self.video)
        local.parent.mkdir()
        self.legacy.replace(local)
        guard = local.parent / (self.lock.name + ".guard")
        with _raw_file_lock(guard):
            result = self.cleanup()
            self.assertEqual(result["skipped"], 1)
            self.assertTrue(local.exists())
            self.assertFalse(archived_metadata_path(self.video).exists())
        self.assertEqual(self.cleanup()["archived"], 1)
        self.assertFalse(local.parent.exists())

    def test_partial_active_and_unknown_cache_files_are_preserved(self):
        cache = self.folder / ".hongguo-cache"
        cache.mkdir()
        payload = cache / ("a" * 24 + ".source.mp4")
        part = payload.with_name(payload.name + ".part")
        part.write_bytes(b"unfinished source")
        lock = payload.with_name(payload.name + ".download.lock")
        lock.write_bytes(b"0")
        self.cleanup()
        self.assertEqual(part.read_bytes(), b"unfinished source")
        self.assertTrue(lock.exists())
        part.unlink()
        with _file_lock(lock):
            result = self.cleanup()
            self.assertGreaterEqual(result["skipped"], 1)
            self.assertTrue(cache.is_dir())
        (cache / "unrecognized.bin").write_bytes(b"keep")
        self.cleanup()
        self.assertEqual((cache / "unrecognized.bin").read_bytes(), b"keep")
        self.assertFalse(lock.exists())

    def test_same_named_movies_in_different_folders_have_distinct_provenance(self):
        self.cleanup()
        other = self.folder.parent / "other" / self.folder.name / self.video.name
        other.parent.mkdir(parents=True)
        other.write_bytes(self.video.read_bytes())
        self.assertNotEqual(archived_metadata_path(self.video), archived_metadata_path(other))
        self.assertEqual(read_metadata(other), {})

    def source_cache(self, kind="complete", *, rendition="a" * 64, source_id=None, tracked=True):
        source_id = source_id or self.metadata["source_id"]
        binding = source_id + (":rendition:bytevc2:" + rendition if rendition else "")
        cache = self.folder / ".hongguo-cache" / (hashlib.sha256(binding.encode()).hexdigest()[:24] + ".source.mp4")
        cache.parent.mkdir(exist_ok=True)
        cache_source_id = "hongguo-source:" + binding
        if tracked:
            record_cache_owner(cache, source_id, cache_source_id)
        data = read_metadata(cache) or {"version": 1, "source": hashlib.sha256(("id:" + cache_source_id).encode()).hexdigest()}
        if kind == "complete":
            cache.write_bytes(b"completed raw source fixture")
            data.update(state="complete", size=cache.stat().st_size, sha256=hashlib.sha256(cache.read_bytes()).hexdigest())
        elif kind == "partial":
            cache.with_name(cache.name + ".part").write_bytes(b"unfinished source bytes")
            data.update(state="partial", total=1000)
        else:
            data.update(state="partial", total=1000)
        legacy_metadata_path(cache).write_text(json.dumps(data), encoding="utf-8")
        cache.with_name(cache.name + ".download.lock").touch(exist_ok=True)
        return cache

    def cache_stage(self, *, suffix=".tmp", only=False, kind="orphan"):
        cache = self.source_cache(kind)
        metadata = legacy_metadata_path(cache)
        stage = metadata.with_name(metadata.name + suffix)
        stage.write_bytes(metadata.read_bytes())
        if only:
            metadata.unlink()
        return cache, stage

    def test_owned_metadata_temporary_and_uuid_stage_are_removed_after_verified_final(self):
        for suffix in (".tmp", ".tmp-" + "a" * 32):
            with self.subTest(suffix=suffix):
                cache, stage = self.cache_stage(suffix=suffix, kind="complete")
                original = self.video.read_bytes()
                report = self.cleanup()
                self.assertFalse(report["errors"])
                self.assertFalse(stage.exists())
                self.assertFalse(cache.parent.exists())
                self.assertEqual(self.video.read_bytes(), original)

    def test_tmp_only_record_is_discovered_without_becoming_canonical_metadata(self):
        self.cleanup()
        cache, stage = self.cache_stage(only=True)
        self.assertEqual(read_metadata(cache), {})
        report = cleanup_completed(self.folder, [self.video],
            retained_paths={self.video: self.metadata["source_id"]})
        self.assertFalse(report["errors"])
        self.assertFalse(stage.exists())
        self.assertFalse(cache.parent.exists())
        self.assertEqual(read_metadata(cache), {})
        self.assertEqual(read_metadata(self.video), self.metadata)

    def test_tmp_only_must_not_authorize_payload_or_part_deletion(self):
        for kind in ("complete", "partial"):
            with self.subTest(kind=kind):
                cache, stage = self.cache_stage(only=True, kind=kind)
                report = self.cleanup()
                self.assertTrue(report["errors"])
                self.assertTrue(stage.exists())
                payload = cache if kind == "complete" else cache.with_name(cache.name + ".part")
                self.assertTrue(payload.exists())
                # Remove only test-owned fixtures between the two cases.
                payload.unlink()
                stage.unlink()

    def test_malformed_foreign_oversized_and_unrecognized_stages_are_preserved(self):
        cache, stage = self.cache_stage()
        for raw in (b'{"version":1,', b'{' + b'x' * 65536,
                    b'[' * 2000 + b']' * 2000,
                    json.dumps({"version": 1, "source": "f" * 64,
                        "parent_source": "f" * 64, "cache_rendition": {"codec": [], "id": "a" * 64}}).encode(),
                    json.dumps({"version": 1, "source": "f" * 64}).encode()):
            with self.subTest(raw_length=len(raw)):
                stage.write_bytes(raw)
                report = self.cleanup()
                self.assertTrue(report["errors"])
                self.assertEqual(stage.read_bytes(), raw)
        stage.unlink()
        unknown = stage.with_name(stage.name + "-not-a-uuid")
        unknown.write_bytes(b"do not delete by prefix")
        report = self.cleanup()
        self.assertTrue(unknown.exists())
        from hongguo_download_pending import has_cleanup_artifacts
        self.assertTrue(has_cleanup_artifacts(self.folder))

    def test_busy_cache_writer_preserves_tmp_only_and_final_hash_failure_also_preserves_it(self):
        cache, stage = self.cache_stage(only=True)
        lock = cache.with_name(cache.name + ".download.lock")
        with _file_lock(lock):
            report = self.cleanup()
            self.assertGreater(report["skipped"], 0)
            self.assertTrue(stage.exists())
        self.video.write_bytes(b"x" * self.video.stat().st_size)
        report = self.cleanup()
        self.assertTrue(report["errors"])
        self.assertTrue(stage.exists())

    def test_replaced_stage_is_not_deleted_after_ownership_read(self):
        import hongguo_download_state as state
        cache, stage = self.cache_stage(only=True)
        original = state._read_cache_temp
        calls = 0
        def read(path):
            nonlocal calls
            calls += 1
            if calls == 3:  # Final locked recheck immediately before unlink.
                replacement = path.with_name(path.name + ".replacement")
                replacement.write_bytes(path.read_bytes())
                os.replace(replacement, path)
            return original(path)
        with patch("hongguo_download_state._read_cache_temp", side_effect=read):
            report = self.cleanup()
        self.assertGreaterEqual(calls, 3)
        self.assertTrue(report["errors"])
        self.assertTrue(stage.exists())

    def test_temp_only_other_episode_is_never_used_to_delete_selected_movie_cache(self):
        self.cleanup()
        cache = self.source_cache("orphan", source_id="another-series:episode:1080p")
        canonical = legacy_metadata_path(cache)
        stage = canonical.with_name(canonical.name + ".tmp")
        canonical.replace(stage)
        with patch("hongguo_download_state._sha256_file", side_effect=AssertionError("unrelated final hashed")):
            report = cleanup_completed(self.folder, [self.video],
                retained_paths={self.video: self.metadata["source_id"]})
        self.assertFalse(report["errors"])
        self.assertTrue(stage.exists())

    def test_verified_final_retires_owned_old_renditions_partial_and_orphan_records(self):
        caches = [self.source_cache("complete", rendition="a" * 64),
                  self.source_cache("partial", rendition="b" * 64),
                  self.source_cache("orphan", rendition="c" * 64)]
        pending = self.folder / ".hongguo-download.pending"
        pending.write_bytes(b"pending claim remains the queue's responsibility")
        before = self.video.read_bytes()
        report = self.cleanup()
        self.assertFalse(report["errors"])
        self.assertEqual(report["skipped"], 0)
        self.assertFalse((self.folder / ".hongguo-cache").exists())
        self.assertEqual(self.video.read_bytes(), before)
        self.assertEqual(read_metadata(self.video), self.metadata)
        self.assertEqual(pending.read_bytes(), b"pending claim remains the queue's responsibility")
        self.assertTrue(all(not path.exists() for path in caches))

    def test_legacy_identity_proves_abandoned_partial_but_unknown_rendition_stays(self):
        legacy = self.source_cache("partial", rendition=None, tracked=False)
        unknown = self.source_cache("partial", rendition="d" * 64, tracked=False)
        before = unknown.with_name(unknown.name + ".part").read_bytes()
        report = self.cleanup()
        self.assertFalse(report["errors"])
        self.assertFalse(legacy_metadata_path(legacy).exists())
        self.assertFalse(legacy.with_name(legacy.name + ".part").exists())
        self.assertEqual(unknown.with_name(unknown.name + ".part").read_bytes(), before)
        self.assertTrue(legacy_metadata_path(unknown).exists())

    def test_foreign_or_unselected_episode_cache_is_never_retired(self):
        foreign = self.source_cache("partial", source_id="another-series:another-episode:1080p")
        before = legacy_metadata_path(foreign).read_bytes()
        self.cleanup()
        self.assertEqual(legacy_metadata_path(foreign).read_bytes(), before)
        self.assertTrue(foreign.with_name(foreign.name + ".part").exists())

    def test_busy_owned_partial_keeps_cache_and_pending_barrier(self):
        cache = self.source_cache("partial")
        lock = cache.with_name(cache.name + ".download.lock")
        before = legacy_metadata_path(cache).read_bytes()
        with _file_lock(lock):
            report = self.cleanup()
            self.assertGreaterEqual(report["skipped"], 1)
            self.assertEqual(legacy_metadata_path(cache).read_bytes(), before)
            self.assertTrue(cache.with_name(cache.name + ".part").exists())
        self.assertFalse(self.cleanup()["errors"])
        self.assertFalse(cache.parent.exists())

    def test_same_size_changed_final_prevents_cache_retirement(self):
        cache = self.source_cache("partial")
        self.video.write_bytes(b"x" * self.video.stat().st_size)
        report = self.cleanup()
        self.assertTrue(report["errors"])
        self.assertTrue(cache.with_name(cache.name + ".part").exists())
        self.assertTrue(self.legacy.exists())

    def test_modified_complete_cache_and_invalid_partial_length_are_preserved(self):
        cache = self.source_cache("complete")
        cache.write_bytes(b"x" * cache.stat().st_size)
        partial = self.source_cache("partial", rendition="b" * 64)
        data = read_metadata(partial)
        data["total"] = 1
        legacy_metadata_path(partial).write_text(json.dumps(data), encoding="utf-8")
        report = self.cleanup()
        self.assertTrue(report["errors"])
        self.assertTrue(cache.exists())
        self.assertTrue(partial.with_name(partial.name + ".part").exists())

    def test_conflicting_cache_archive_preserves_every_record_and_bytes(self):
        cache = self.source_cache("partial")
        archive = archived_metadata_path(cache)
        archive.parent.mkdir(parents=True, exist_ok=True)
        conflict = dict(read_metadata(cache), source="f" * 64)
        archive.write_text(json.dumps(conflict), encoding="utf-8")
        report = self.cleanup()
        self.assertTrue(report["errors"])
        self.assertTrue(legacy_metadata_path(cache).exists())
        self.assertEqual(json.loads(archive.read_text()), conflict)
        self.assertTrue(cache.with_name(cache.name + ".part").exists())

    def test_record_owner_does_not_adopt_unknown_or_wrong_source_bytes(self):
        source_id = self.metadata["source_id"]
        binding = source_id + ":rendition:hevc:" + "e" * 64
        cache = self.folder / ".hongguo-cache" / (hashlib.sha256(binding.encode()).hexdigest()[:24] + ".source.mp4")
        cache.parent.mkdir()
        part = cache.with_name(cache.name + ".part")
        part.write_bytes(b"unknown existing bytes")
        with self.assertRaises(ValueError):
            record_cache_owner(cache, source_id, "hongguo-source:" + binding)
        self.assertEqual(part.read_bytes(), b"unknown existing bytes")
        conflicting = {"version": 1, "source": hashlib.sha256(("id:hongguo-source:" + binding).encode()).hexdigest(),
                       "parent_source": hashlib.sha256(source_id.encode()).hexdigest(),
                       "cache_rendition": {"codec": "hevc", "id": "f" * 64}}
        legacy_metadata_path(cache).write_text(json.dumps(conflicting), encoding="utf-8")
        with self.assertRaises(ValueError):
            record_cache_owner(cache, source_id, "hongguo-source:" + binding)
        self.assertEqual(read_metadata(cache), conflicting)
        legacy_metadata_path(cache).write_text(json.dumps({"version": 1, "source": "f" * 64}), encoding="utf-8")
        with self.assertRaises(ValueError):
            record_cache_owner(cache, source_id, "hongguo-source:" + binding)
        self.assertEqual(part.read_bytes(), b"unknown existing bytes")

    def test_conflicting_central_series_identity_never_replaces_local_identity(self):
        manifest = self.folder / ".hongguo-series.json"
        old = {"version": 1, "series_id": "7704985117638265918"}
        manifest.write_text(json.dumps(old), encoding="utf-8")
        self.cleanup()
        central = series_manifest_path(self.folder)
        new = {"version": 1, "series_id": "7704985117638265919"}
        manifest.write_text(json.dumps(new), encoding="utf-8")
        result = self.cleanup()
        self.assertTrue(result["errors"])
        self.assertEqual(json.loads(central.read_text()), old)
        self.assertEqual(json.loads(manifest.read_text()), new)

    def test_broken_local_manifest_is_not_silently_hidden_by_central_identity(self):
        manifest = self.folder / ".hongguo-series.json"
        manifest.write_text(json.dumps({"version": 1, "series_id": "7704985117638265918"}), encoding="utf-8")
        self.cleanup()
        try:
            manifest.symlink_to(self.folder / "missing-identity.json")
        except OSError:
            self.skipTest("Symlink creation unavailable")
        self.assertEqual(series_manifest_path(self.folder), manifest)
        self.assertTrue(self.cleanup()["errors"])

    @unittest.skipUnless(os.name == "nt", "Windows junction regression")
    def test_legacy_cache_state_junction_is_not_traversed(self):
        cache = self.folder / ".hongguo-cache"
        cache.mkdir()
        outside = self.folder.parent / "unrelated"
        outside.mkdir()
        name = "a" * 24 + ".source.mp4.download.lock.guard"
        outside_guard = outside / name
        outside_guard.write_bytes(b"outside must remain")
        junction = cache / ".hongguo-state"
        run = subprocess.run(["cmd", "/c", "mklink", "/J", str(junction), str(outside)], capture_output=True)
        if run.returncode:
            self.skipTest("Junction creation unavailable")
        try:
            report = self.cleanup()
            self.assertTrue(report["errors"])
            self.assertEqual(outside_guard.read_bytes(), b"outside must remain")
            self.assertTrue(junction.is_junction())
        finally:
            junction.rmdir()


if __name__ == "__main__":
    unittest.main()
