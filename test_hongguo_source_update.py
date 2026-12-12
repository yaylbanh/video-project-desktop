import hashlib
import io
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import zipfile

import hongguo_source_runtime as selector
import hongguo_source_update as update


def digest(data):
    return hashlib.sha256(data).hexdigest()


class UpdateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.base = self.root / "runtime"
        self.data = self.root / "data" / "hongguo"
        self.calls = []
        self.probes = []
        self.offline = []
        self.image, self.config = b"sdk-image", b"cfg"
        constants = {
            "APK": "https://lf9-apk.ugapk.cn/package/test.apk", "APK_SIZE": 1000,
            "CONFIG_OFFSET": 0, "IMAGE_NAME": "libmetasec_ml.so", "CONFIG_NAME": "sdk-app-config.encoded",
            "FILES": {"libmetasec_ml.so": (len(self.image), digest(self.image)),
                      "sdk-app-config.encoded": (len(self.config), digest(self.config))},
            "PARTS": {name: (0, 1, "0" * 64, size) for name, size in
                      (("libmetasec_ml.so", len(self.image)), ("sdk-app-config.encoded", len(self.config)))}
        }
        self.assets_source = "\n".join(f"{key} = {value!r}" for key, value in constants.items()).encode()
        for name, data in {
            "worker.cjs": b"local batch wrapper", "sdk-playback.cjs": b"local cancellation adapter",
            "sdk_playback_helper.py": b"# local batching wrapper\n",
            "sdk_helper/sdk_playback_helper.py": b"# local batching wrapper\n",
            "sdk_helper/python.exe": b"trusted Python binary", "sdk_helper/site-packages/pinned.py": b"pinned = 1\n",
            "sdk_helper/PROVENANCE.json": json.dumps({"upstream_commit": update.BASELINE_COMMIT}).encode(),
            "sdk_vendor/resolve_cli.py": b"SDK_VERSION = 'old'\n",
            "sdk_vendor/vendor/phone_account/phone_sdk_assets_v5.py": self.assets_source,
            "sdk_helper/sdk_vendor/resolve_cli.py": b"SDK_VERSION = 'old'\n",
            "sdk_helper/sdk_vendor/vendor/phone_account/phone_sdk_assets_v5.py": self.assets_source,
            "sdk_assets/libmetasec_ml.so": self.image, "sdk_assets/sdk-app-config.encoded": self.config,
            "sdk_helper/sdk_assets/libmetasec_ml.so": self.image, "sdk_helper/sdk_assets/sdk-app-config.encoded": self.config,
            "sdk_licenses/LICENSE.txt": b"existing licenses",
        }.items():
            path = self.base / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        manifest = [{"file": path.relative_to(self.base).as_posix(), "bytes": path.stat().st_size,
                     "sha256": digest(path.read_bytes())} for path in self.base.rglob("*") if path.is_file()]
        (self.base / "source-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        self.archive = self.make_archive()
        self.release = update._release_from_checksums("v8.4", f"{digest(self.archive)}  hongguo-drama-8.4-source.zip".encode())
        self.updater = update.SourceUpdater(self.data, self.base, fetch=self.fetch,
                                           offline_test=self.check_offline, probe=self.check_probe)

    def make_archive(self, extra=None):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            entries = {"LICENSE": b"GPL source license", "scripts/sdk-playback/resolve_cli.py": b"SDK_VERSION = 'new'\n",
                       "scripts/sdk-playback/vendor/phone_account/phone_sdk_assets_v5.py": self.assets_source}
            entries.update(extra or {})
            for name, data in entries.items():
                archive.writestr("upstream-release/" + name, data)
        return buffer.getvalue()

    def fetch(self, url, **kwargs):
        self.calls.append((url, kwargs))
        update._check(kwargs.get("cancel"))
        if url.endswith("/latest"):
            return {"url": update.REPOSITORY + "/releases/tag/" + self.release["tag"]}
        if url.endswith("/SHA256SUMS.txt"):
            return {"body": f"{self.release['archive_sha256']}  {self.release['archive_name']}".encode()}
        return {"body": self.archive, "url": url, "headers": {}, "status": 200}

    def check_offline(self, runtime, cancel):
        self.offline.append(runtime)
        self.assertEqual((runtime / "sdk_helper/python.exe").read_bytes(), b"trusted Python binary")

    def check_probe(self, runtime, vid, cancel):
        self.probes.append(vid)
        self.assertEqual(selector.selected_runtime(self.base, self.data), self.base)
        return {"video_id": vid, "quality": "1080p", "verified_at": 12345,
                "url": "sensitive URL must not persist", "key": "private key"}

    def prepare(self):
        return self.updater.prepare(self.release, probe_vid="7710253370904169534")

    def test_current_release_is_truthfully_current(self):
        self.release = update._release_from_checksums("8.3", f"{update.BASELINE_ARCHIVE}  hongguo-drama-8.3-source.zip".encode())
        result = self.updater.check()
        self.assertFalse(result["available"])
        self.assertEqual(self.updater.status()["version"], "8.3")
        self.assertEqual(len(self.calls), 2)
        self.assertFalse(self.updater.due())
        self.assertTrue(self.updater.status()["auto_enabled"])

    def test_real_stage_preserves_wrappers_and_pins_and_activates_only_after_probe(self):
        candidate = self.prepare()
        runtime = Path(candidate["runtime"])
        self.assertEqual(selector.selected_runtime(self.base, self.data), self.base)
        self.assertEqual((runtime / "sdk_vendor/resolve_cli.py").read_text(), "SDK_VERSION = 'new'\n")
        self.assertEqual((runtime / "worker.cjs").read_bytes(), b"local batch wrapper")
        self.assertEqual((runtime / "sdk_helper/site-packages/pinned.py").read_bytes(), b"pinned = 1\n")
        self.assertEqual(len(self.calls), 1)  # Cached verified assets, no hidden network or installers.
        self.assertEqual(self.probes, ["7710253370904169534"])
        metadata_text = (runtime.parent / "update.json").read_text()
        self.assertNotIn("sensitive", metadata_text)
        self.assertNotIn("private key", metadata_text)
        state = self.updater.activate(candidate)
        self.assertEqual(state["version"], "8.4")
        self.assertEqual(state["previous_version"], "8.3")
        self.assertEqual(selector.selected_runtime(self.base, self.data), runtime)

    def test_rollback_suppresses_automatic_reapply_but_manual_can_retry(self):
        self.updater.activate(self.prepare())
        self.updater.rollback()
        self.assertEqual(selector.selected_runtime(self.base, self.data), self.base)
        self.assertFalse(self.updater.check()["available"])
        self.assertTrue(self.updater.check(force=True)["available"])

    def test_unknown_probe_cannot_stage_or_execute(self):
        with self.assertRaises(update.SourceUpdateError) as error:
            self.updater.prepare(self.release)
        self.assertEqual(error.exception.code, "PROBE_REQUIRED")
        self.assertEqual(self.calls, [])

    def test_wrong_archive_hash_does_not_execute_or_activate(self):
        self.archive += b"corrupt"
        with self.assertRaises(update.SourceUpdateError) as error:
            self.prepare()
        self.assertEqual(error.exception.code, "ARCHIVE_INTEGRITY")
        self.assertEqual(self.offline, [])
        self.assertEqual(self.probes, [])
        self.assertEqual(selector.selected_runtime(self.base, self.data), self.base)

    def test_offline_failure_does_not_probe_or_activate(self):
        self.updater._offline_test = lambda *args: (_ for _ in ()).throw(update.SourceUpdateError("SDK không tương thích", "INCOMPATIBLE"))
        with self.assertRaises(update.SourceUpdateError):
            self.prepare()
        self.assertEqual(self.probes, [])
        self.assertEqual(list((self.updater.root / "versions").iterdir()), [])

    def test_probe_failure_keeps_old_runtime_and_sanitizes_exception(self):
        self.updater._probe = lambda *args: (_ for _ in ()).throw(RuntimeError("token=secret"))
        with self.assertRaises(update.SourceUpdateError) as error:
            self.prepare()
        self.assertNotIn("secret", error.exception.public_message)
        self.assertEqual(selector.selected_runtime(self.base, self.data), self.base)
        self.assertEqual(list((self.updater.root / "versions").iterdir()), [])

    def test_cancel_before_network_and_after_offline_never_activates(self):
        cancel = threading.Event(); cancel.set()
        with self.assertRaises(update.SourceUpdateCancelled):
            self.updater.prepare(self.release, probe_vid="7710253370904169534", cancel=cancel)
        self.assertEqual(self.calls, [])
        cancel.clear()
        self.updater._offline_test = lambda *args: cancel.set()
        with self.assertRaises(update.SourceUpdateCancelled):
            self.updater.prepare(self.release, probe_vid="7710253370904169534", cancel=cancel)
        self.assertEqual(self.probes, [])

    def test_changed_base_wrapper_invalidates_staged_and_active_candidates(self):
        candidate = self.prepare()
        self.updater.activate(candidate)
        (self.base / "worker.cjs").write_bytes(b"new local batch wrapper")
        self.assertEqual(selector.selected_runtime(self.base, self.data), self.base)
        with self.assertRaises(update.SourceUpdateError):
            self.updater.activate(candidate)

    def test_tampered_candidate_asset_rejected_before_pointer_change(self):
        candidate = self.prepare()
        (Path(candidate["runtime"]) / "sdk_helper/python.exe").write_bytes(b"wrong binary")
        with self.assertRaises(update.SourceUpdateError) as error:
            self.updater.activate(candidate)
        self.assertEqual(error.exception.code, "RUNTIME_INTEGRITY")
        self.assertEqual(selector.selected_runtime(self.base, self.data), self.base)

    def test_tampered_manifest_or_wrapper_is_never_selected(self):
        candidate = self.prepare()
        self.updater.activate(candidate)
        runtime = Path(candidate["runtime"])
        (runtime / "worker.cjs").write_bytes(b"unreviewed wrapper")
        self.assertEqual(selector.selected_runtime(self.base, self.data), self.base)
        (runtime / "worker.cjs").write_bytes(b"local batch wrapper")
        (runtime / "source-manifest.json").write_text("[]")
        self.assertEqual(selector.selected_runtime(self.base, self.data), self.base)

    def test_archive_path_escape_symlink_and_duplicate_root_rejected(self):
        for name in ("../escape", "/escape", "C:/escape"):
            with self.subTest(name=name), self.assertRaises(update.SourceUpdateError):
                update._archive_files(self.make_archive({name: b"bad"}))
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            info = zipfile.ZipInfo("root/symlink"); info.external_attr = 0o120777 << 16
            archive.writestr(info, "outside")
        with self.assertRaises(update.SourceUpdateError):
            update._archive_files(buffer.getvalue())

    def test_pointer_cannot_escape_versions_root(self):
        self.updater.root.mkdir(parents=True)
        (self.updater.root / "active.json").write_text(json.dumps({"schema": 1, "active": "../../outside"}))
        self.assertEqual(selector.selected_runtime(self.base, self.data), self.base)

    def test_replaced_release_url_is_rejected_before_network(self):
        release = {**self.release, "archive_url": "https://github.com/stranger/source.zip"}
        with self.assertRaises(update.SourceUpdateError):
            self.updater.prepare(release, probe_vid="7710253370904169534")
        self.assertEqual(self.calls, [])

    def test_asset_constants_are_parsed_without_executing_code(self):
        source = self.assets_source + b"\nraise RuntimeError('should never execute')\n"
        result = update._asset_constants(source)
        self.assertEqual(result["FILES"]["libmetasec_ml.so"][0], len(self.image))
        with self.assertRaises(update.SourceUpdateError):
            update._asset_constants(self.assets_source.replace(b"https://lf9-apk.ugapk.cn", b"https://attacker.invalid"))

    def test_asset_hash_mismatch_fails_closed(self):
        constants = update._asset_constants(self.assets_source)
        (self.base / "sdk_assets/libmetasec_ml.so").write_bytes(b"bad")
        with self.assertRaises(update.SourceUpdateError) as error:
            update._update_assets(self.base, constants, self.fetch, None)
        self.assertEqual(error.exception.code, "ASSET_INTEGRITY")

    def test_update_error_has_only_safe_public_message(self):
        error = update.SourceUpdateError("Nguồn chưa tương thích.", "INCOMPATIBLE")
        self.assertEqual(error.public_message, str(error))

    def test_cancel_between_probe_check_and_worker_start_still_closes_new_worker(self):
        cancel = threading.Event()
        started = threading.Event()
        stopped = threading.Event()
        class DelayedClient:
            def __init__(self, **kwargs):
                assert kwargs.get("provider") == "sdk"
                self.running = False
            def resolve(self, *args, **kwargs):
                cancel.set()
                time.sleep(.22)  # Watcher first closes before a process exists.
                self.running = True
                started.set()
                if not stopped.wait(1):
                    raise AssertionError("Cancellation watcher exited before worker startup")
                raise RuntimeError("closed")
            def close(self):
                if self.running:
                    stopped.set()
        with patch("hongguo_download_source.PlaybackClient", DelayedClient):
            with self.assertRaises(update.SourceUpdateCancelled):
                update._probe(self.base, "7710253370904169534", cancel)
        self.assertTrue(started.is_set())
        self.assertTrue(stopped.is_set())

    def test_cancel_just_before_activation_retains_current_pointer(self):
        candidate = self.prepare()
        cancel = threading.Event(); cancel.set()
        with self.assertRaises(update.SourceUpdateCancelled):
            self.updater.activate(candidate, cancel=cancel)
        self.assertEqual(selector.selected_runtime(self.base, self.data), self.base)

    def test_failed_check_is_throttled_to_six_hours_and_can_disable_auto(self):
        self.updater._fetch = lambda *args, **kwargs: (_ for _ in ()).throw(update.SourceUpdateError("Chờ máy chủ", "SERVER_WAIT"))
        with self.assertRaises(update.SourceUpdateError):
            self.updater.check()
        self.assertFalse(self.updater.due())
        self.updater.set_auto_enabled(False)
        self.assertFalse(self.updater.status()["auto_enabled"])

    def test_server_cooldown_blocks_manual_force_and_direct_prepare(self):
        self.updater._probe = lambda *args: (_ for _ in ()).throw(update.SourceUpdateError("Máy chủ yêu cầu chờ", "PROBE_FAILED", retry_after=90000))
        with self.assertRaises(update.SourceUpdateError):
            self.prepare()
        calls = len(self.calls)
        for action in (lambda: self.updater.check(force=True), self.prepare):
            with self.assertRaises(update.SourceUpdateError) as error:
                action()
            self.assertEqual(error.exception.code, "SERVER_WAIT")
        self.assertEqual(len(self.calls), calls)
        self.assertFalse(self.updater.due())

    def test_queue_becoming_ineligible_during_offline_check_prevents_probe(self):
        allowed = [True]
        self.updater._offline_test = lambda *args: allowed.__setitem__(0, False)
        with self.assertRaises(update.SourceUpdateError) as error:
            self.updater.prepare(self.release, probe_vid="7710253370904169534", can_probe=lambda: allowed[0])
        self.assertEqual(error.exception.code, "PROBE_DEFERRED")
        self.assertEqual(self.probes, [])
        self.assertEqual(selector.selected_runtime(self.base, self.data), self.base)

    def test_stage_directory_collision_never_deletes_existing_contents(self):
        marker = type("FixedUuid", (), {"hex": "1" * 32})()
        existing = self.updater.root / "versions" / f"v8.4-{self.release['archive_sha256'][:12]}-{marker.hex}"
        existing.mkdir(parents=True)
        (existing / "keep.txt").write_text("existing candidate")
        with patch.object(update.uuid, "uuid4", return_value=marker):
            with self.assertRaises(update.SourceUpdateError):
                self.prepare()
        self.assertEqual((existing / "keep.txt").read_text(), "existing candidate")


if __name__ == "__main__":
    unittest.main()
