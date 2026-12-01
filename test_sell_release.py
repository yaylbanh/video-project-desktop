from pathlib import Path
import hashlib
import json
import marshal
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
import zipfile

import sell_release as release


class SellReleaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = self.root / "runtime-source"
        self.source.mkdir()
        for name in release.RUNTIME_FILES:
            path = self.source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(("public fixture " + name).encode())
        manifest = [{"file": name, "sha256": release.sha256(self.source / name),
                     "bytes": (self.source / name).stat().st_size}
                    for name in sorted(release.MANIFEST_FILES)]
        (self.source / "source-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        self.app = self.root / release.APP_NAME
        self.app.mkdir()
        (self.app / (release.APP_NAME + ".exe")).write_bytes(b"MZ fixture")
        release.prepare_runtime(self.source, self.app / "_internal/hongguo_runtime")
        self.codec = self.root / "codec-source"
        self.codec.mkdir()
        for name in release.CODEC_FILES:
            (self.codec / name).write_bytes(("public codec fixture " + name).encode())
        corresponding = next(name for name in release.CODEC_FILES if name.endswith(".tar.gz"))
        manifest = {"executable": "librempeg.exe", "sha256": release.sha256(self.codec / "librempeg.exe"),
                    "size": (self.codec / "librempeg.exe").stat().st_size,
                    "corresponding_source": corresponding,
                    "corresponding_source_sha256": release.sha256(self.codec / corresponding)}
        (self.codec / "tool-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        self.write_codec_checksums()
        release.prepare_codec(self.codec, self.app / "_internal/bytevc2_runtime")
        for name in ("_internal/av/_core.cp312-win_amd64.pyd", "_internal/av.libs/avcodec-fixture.dll"):
            path = self.app / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"public media fixture")

    def write_codec_checksums(self):
        text = "".join(release.sha256(self.codec / name) + "  " + name + "\n"
                       for name in release.CODEC_FILES if name != "RUNTIME-SHA256SUMS.txt")
        (self.codec / "RUNTIME-SHA256SUMS.txt").write_text(text, encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def test_runtime_copies_only_allowlisted_public_files_and_retains_licenses(self):
        (self.source / "cookies.sqlite").write_bytes(b"must not ship")
        (self.source / "worker.test.cjs").write_bytes(b"test only")
        output = self.root / "second-runtime"
        fingerprints = release.prepare_runtime(self.source, output)
        self.assertEqual(set(fingerprints), set(release.RUNTIME_FILES))
        self.assertEqual({p.relative_to(output).as_posix() for p in output.rglob("*") if p.is_file()},
                         set(release.RUNTIME_FILES))
        self.assertTrue((output / "LICENSE").is_file())
        self.assertTrue((output / "NODE-LICENSE.txt").is_file())
        self.assertFalse((output / "cookies.sqlite").exists())

    def test_nested_sdk_state_is_not_staged_even_if_beside_reviewed_code(self):
        for name in ("sdk_helper/session.json", "sdk_vendor/cookies.sqlite", "sdk_helper/__pycache__/private.pyc"):
            path = self.source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"private state")
        output = self.root / "nested-runtime"
        release.prepare_runtime(self.source, output)
        self.assertTrue((output / "sdk_helper/python.exe").is_file())
        self.assertTrue((output / "sdk_helper/sdk_vendor/resolve_cli.py").is_file())
        self.assertFalse((output / "sdk_helper/session.json").exists())
        self.assertFalse((output / "sdk_helper/__pycache__").exists())

    def test_manifest_cannot_authorize_private_or_traversal_files(self):
        original = json.loads((self.source / "source-manifest.json").read_text())
        for name in ("sdk_helper/session.json", "sdk_helper/../../secret.txt", "C:/secret.txt",
                     "sdk_helper\\python.exe", "sdk_helper/python.exe:private"):
            with self.subTest(name=name):
                manifest = original + [{"file": name, "sha256": "0" * 64, "bytes": 0}]
                (self.source / "source-manifest.json").write_text(json.dumps(manifest))
                with self.assertRaisesRegex(ValueError, "Unexpected or duplicate"):
                    release.prepare_runtime(self.source, self.root / "unapproved")
                self.assertFalse((self.root / "unapproved").exists())

    def test_nested_sdk_tamper_fails_staging_and_final_audit(self):
        (self.source / "sdk_helper/python.exe").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "hash mismatch"):
            release.prepare_runtime(self.source, self.root / "tampered")
        self.assertFalse((self.root / "tampered").exists())
        runtime = self.app / "_internal/hongguo_runtime"
        (runtime / "sdk_helper/sdk_vendor/resolve_cli.py").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "hash mismatch"):
            release.audit_tree(self.app)

    def test_linked_sdk_ancestor_is_rejected_before_copy(self):
        original = release._linked
        with patch("sell_release._linked", side_effect=lambda p: p == self.source / "sdk_helper" or original(p)):
            with self.assertRaisesRegex(ValueError, "linked runtime file"):
                release.prepare_runtime(self.source, self.root / "linked")
        self.assertFalse((self.root / "linked").exists())

    def test_changed_vendor_source_and_incomplete_manifest_fail_before_copy(self):
        (self.source / "app-source.js").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "hash mismatch"):
            release.prepare_runtime(self.source, self.root / "bad-runtime")
        self.assertFalse((self.root / "bad-runtime").exists())
        manifest = json.loads((self.source / "source-manifest.json").read_text())
        manifest = [row for row in manifest if row["file"] != "app-source.js"]
        (self.source / "source-manifest.json").write_text(json.dumps(manifest))
        with self.assertRaisesRegex(ValueError, "every reviewed"):
            release.prepare_runtime(self.source, self.root / "incomplete")

    def test_personal_state_is_rejected_with_download_runtime_present(self):
        for name in ("data/settings.json", "_internal/browser-cache/profile.bin", "daily.sqlite3",
                     "app.log", "_internal/av/download-settings.json", "_internal/av.libs/cookies",
                     ".env", "_internal/source-updates/active.json"):
            with self.subTest(name=name):
                path = self.app / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"not distributable")
                with self.assertRaises(ValueError):
                    release.audit_tree(self.app)
                path.unlink()
                current = path.parent
                while current != self.app and not any(current.iterdir()):
                    current.rmdir()
                    current = current.parent

    @patch("sell_release.compiled_modules", return_value=list(release.REQUIRED_MODULES))
    def test_clean_zip_has_portable_paths_crc_hash_and_never_overwrites_release(self, modules):
        destination = self.root / "release/VideoProjectManager-fixture.zip"
        report = destination.with_suffix(".audit.json")
        result = release.package_release(self.app, destination, report)
        self.assertEqual(result["sha256"], release.sha256(destination))
        audit = json.loads(report.read_text(encoding="utf-8"))
        self.assertTrue(audit["zip_crc_verified"])
        self.assertFalse(audit["personal_data_found"])
        self.assertEqual((audit["edition"], audit["max_episode_number"]), ("sell", 3))
        self.assertEqual(set(audit["required_modules"]), set(release.REQUIRED_MODULES))
        self.assertEqual(set(audit["codec_allowlist"]), set(release.CODEC_FILES))
        with zipfile.ZipFile(destination) as archive:
            names = archive.namelist()
            self.assertIn(release.APP_NAME + "/HUONG_DAN.txt", names)
            guide = archive.read(release.APP_NAME + "/HUONG_DAN.txt").decode("utf-8")
            self.assertEqual(guide, release.GUIDE)
            for instruction in ("Giữ nguyên thư mục _internal", "Theo dõi bộ này", "STT theo dõi…",
                                "Theo dõi lại bộ này", "Giữ chương trình mở", "tải các tập 1–3"):
                self.assertIn(instruction, guide)
            self.assertIn(release.APP_NAME + "/_internal/bytevc2_runtime/LIBREMPEG-COPYING.AGPLv3", names)
            self.assertIn(release.APP_NAME + "/_internal/av.libs/avcodec-fixture.dll", names)
            self.assertTrue(all(name.startswith(release.APP_NAME + "/") and "\\" not in name for name in names))
            self.assertIsNone(archive.testzip())
        before = destination.read_bytes()
        with self.assertRaises(FileExistsError):
            release.package_release(self.app, destination, report)
        self.assertEqual(destination.read_bytes(), before)

    @patch("sell_release.compiled_modules")
    def test_full_package_has_full_guide_policy_and_same_privacy_audit(self, modules):
        modules.return_value = list(release.required_modules("full"))
        destination = self.root / "release/VideoProjectManager-Full-fixture.zip"
        report = destination.with_suffix(".audit.json")
        result = release.package_release(self.app, destination, report, edition="full")
        self.assertEqual((result["edition"], result["max_episode_number"]), ("full", None))
        modules.assert_called_once_with(self.app.resolve() / (release.APP_NAME + ".exe"), edition="full")
        audit = json.loads(report.read_text(encoding="utf-8"))
        self.assertEqual(audit["edition"], "full")
        self.assertIsNone(audit["max_episode_number"])
        self.assertIn("main_full", audit["required_modules"])
        self.assertNotIn("main_sell", audit["required_modules"])
        self.assertFalse(audit["personal_data_found"])
        self.assertTrue(audit["zip_crc_verified"])
        with zipfile.ZipFile(destination) as archive:
            guide = archive.read(release.APP_NAME + "/HUONG_DAN.txt").decode("utf-8")
            self.assertEqual(guide, release.FULL_GUIDE)
            self.assertIn("VIDEO PROJECT MANAGER FULL", guide)
            self.assertIn("tải toàn bộ phim hoặc phạm vi tập đã chọn", guide)
            self.assertNotIn("Bản Sell", guide)
            self.assertNotIn("tải các tập 1–3", guide)
            for phrase in ("Theo dõi bộ này", "STT theo dõi…", "Giữ nguyên thư mục _internal"):
                self.assertIn(phrase, guide)
        self.assertEqual(result["sha256"], release.sha256(destination))

    def test_full_package_does_not_bypass_private_data_guard_or_accept_sell_guide(self):
        guide = self.app / "HUONG_DAN.txt"
        guide.write_text(release.GUIDE, encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "existing release guide"):
            release.package_release(self.app, self.root / "full.zip", self.root / "full.json", edition="full")
        guide.unlink()
        (self.app / "data").mkdir()
        (self.app / "data/settings.json").write_text("{}")
        with self.assertRaisesRegex(ValueError, "Personal/state"):
            release.package_release(self.app, self.root / "full.zip", self.root / "full.json", edition="full")
        self.assertFalse((self.root / "full.zip").exists())

    @patch("PyInstaller.archive.readers.CArchiveReader")
    def test_archive_requires_downloader_and_sell_entrypoint(self, reader_type):
        reader = reader_type.return_value
        reader.toc = {"main_sell": (0, 1, 1, 0, "s"), "PYZ.pyz": (0, 1, 1, 0, "z")}
        reader.open_embedded_archive.return_value.toc = {"main": (), "hongguo_download_queue": ()}
        with self.assertRaisesRegex(ValueError, "modules are missing"):
            release.compiled_modules(self.app / (release.APP_NAME + ".exe"))
        reader.open_embedded_archive.return_value.toc = dict.fromkeys(release.REQUIRED_MODULES, ())
        reader.extract.return_value = marshal.dumps(compile("from main import main\nmain(sell_mode=True)", "main_sell.py", "exec"))
        self.assertIn("hongguo_download_queue", release.compiled_modules(self.app / (release.APP_NAME + ".exe")))
        for entrypoint in ("main()", "main(sell_mode=False)", "main(downloads_enabled=False)"):
            with self.subTest(entrypoint=entrypoint):
                reader.extract.return_value = marshal.dumps(compile("from main import main\n" + entrypoint, "main_sell.py", "exec"))
                with self.assertRaisesRegex(ValueError, "required application mode"):
                    release.compiled_modules(self.app / (release.APP_NAME + ".exe"))

    def test_missing_or_unexpected_runtime_file_stops_distribution(self):
        runtime = self.app / "_internal/hongguo_runtime"
        (runtime / "unexpected.json").write_text("{}")
        with self.assertRaisesRegex(ValueError, "allowlist"):
            release.audit_tree(self.app)

    @patch("PyInstaller.archive.readers.CArchiveReader")
    def test_archive_requires_following_and_serial_modules(self, reader_type):
        reader = reader_type.return_value
        reader.toc = {"main_sell": (0, 1, 1, 0, "s"), "PYZ.pyz": (0, 1, 1, 0, "z")}
        reader.extract.return_value = marshal.dumps(compile(
            "from main import main\nmain(sell_mode=True)", "main_sell.py", "exec"))
        for missing in ("hongguo_daily", "hongguo_daily_ui", "hongguo_download_library"):
            with self.subTest(missing=missing):
                reader.open_embedded_archive.return_value.toc = {
                    name: () for name in release.REQUIRED_MODULES if name != missing}
                with self.assertRaisesRegex(ValueError, missing):
                    release.compiled_modules(self.app / (release.APP_NAME + ".exe"))

    def test_codec_staging_retains_complete_source_and_licenses_but_no_unlisted_files(self):
        (self.codec / "private.json").write_text("{}")
        output = self.root / "second-codec"
        fingerprints = release.prepare_codec(self.codec, output)
        self.assertEqual(set(fingerprints), set(release.CODEC_FILES))
        self.assertEqual({p.name for p in output.iterdir()}, set(release.CODEC_FILES))
        self.assertTrue((output / "LIBREMPEG-COPYING.AGPLv3").is_file())
        self.assertTrue(any(output.glob("*corresponding-source.tar.gz")))
        self.assertFalse((output / "private.json").exists())

    def test_changed_codec_or_incomplete_checksums_fail_before_copy(self):
        (self.codec / "librempeg.exe").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "Codec hash mismatch"):
            release.prepare_codec(self.codec, self.root / "bad-codec")
        self.assertFalse((self.root / "bad-codec").exists())
        checksums = self.codec / "RUNTIME-SHA256SUMS.txt"
        checksums.write_text("", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "every runtime/license/source"):
            release.prepare_codec(self.codec, self.root / "incomplete-codec")

    def test_codec_manifest_must_match_executable_and_corresponding_source(self):
        manifest = json.loads((self.codec / "tool-manifest.json").read_text())
        manifest["corresponding_source_sha256"] = "0" * 64
        (self.codec / "tool-manifest.json").write_text(json.dumps(manifest))
        self.write_codec_checksums()
        with self.assertRaisesRegex(ValueError, "corresponding source"):
            release.prepare_codec(self.codec, self.root / "wrong-source-codec")

    def test_packaging_rejects_missing_codec_runtime_and_pyav(self):
        codec = self.app / "_internal/bytevc2_runtime"
        (codec / "LIBREMPEG-COPYING.AGPLv3").unlink()
        with self.assertRaisesRegex(ValueError, "codec runtime.*allowlist"):
            release.audit_tree(self.app)
        (codec / "LIBREMPEG-COPYING.AGPLv3").write_bytes((self.codec / "LIBREMPEG-COPYING.AGPLv3").read_bytes())
        (self.app / "_internal/av.libs/avcodec-fixture.dll").unlink()
        with self.assertRaisesRegex(ValueError, "PyAV"):
            release.audit_tree(self.app)


class FullEntryPointTests(unittest.TestCase):
    def reader(self, reader_type, source):
        reader = reader_type.return_value
        reader.toc = {"main_full": (0, 1, 1, 0, "s"), "PYZ.pyz": (0, 1, 1, 0, "z")}
        reader.open_embedded_archive.return_value.toc = dict.fromkeys(release.required_modules("full"), ())
        reader.extract.return_value = marshal.dumps(compile("from main import main\n" + source, "main_full.py", "exec"))
        return reader

    @patch("PyInstaller.archive.readers.CArchiveReader")
    def test_full_requires_explicit_true_downloads_and_false_sell_mode(self, reader_type):
        for entrypoint in ("main(downloads_enabled=True, sell_mode=False)",
                           "if __name__ == '__main__':\n    main(sell_mode=False, downloads_enabled=True)"):
            with self.subTest(entrypoint=entrypoint):
                reader = self.reader(reader_type, entrypoint)
                modules = release.compiled_modules("fixture.exe", edition="full")
                self.assertIn("main_full", modules)
                self.assertNotIn("main_sell", modules)
                reader.extract.assert_called_with("main_full")

    @patch("PyInstaller.archive.readers.CArchiveReader")
    def test_full_rejects_default_disabled_sell_and_decoy_calls(self, reader_type):
        for entrypoint in ("main()", "main(sell_mode=False)", "main(downloads_enabled=True)",
                           "main(downloads_enabled=False, sell_mode=False)",
                           "main(downloads_enabled=True, sell_mode=True)",
                           "main(downloads_enabled=1, sell_mode=0)",
                           "main(sell_mode=True)\nmain(downloads_enabled=True, sell_mode=False)",
                           "main(downloads_enabled=True, sell_mode=False)\nmain(downloads_enabled=False)"):
            with self.subTest(entrypoint=entrypoint):
                self.reader(reader_type, entrypoint)
                with self.assertRaisesRegex(ValueError, "required application mode"):
                    release.compiled_modules("fixture.exe", edition="full")

    @patch("PyInstaller.archive.readers.CArchiveReader")
    def test_full_entry_must_be_executed_script_and_not_coexist_with_sell_launcher(self, reader_type):
        reader = self.reader(reader_type, "main(downloads_enabled=True, sell_mode=False)")
        del reader.toc["main_full"]
        with self.assertRaisesRegex(ValueError, "entry point is missing"):
            release.compiled_modules("fixture.exe", edition="full")
        reader = self.reader(reader_type, "main(downloads_enabled=True, sell_mode=False)")
        reader.toc["main_sell"] = (0, 1, 1, 0, "s")
        with self.assertRaisesRegex(ValueError, "Sell application entry"):
            release.compiled_modules("fixture.exe", edition="full")

    @patch("sell_release.package_release", return_value={"edition": "full"})
    def test_cli_forwards_explicit_full_edition_and_rejects_unknown_edition(self, package):
        with patch.object(sys, "argv", ["sell_release.py", "package", "app", "out.zip", "audit.json", "--edition", "full"]), \
                patch("builtins.print"):
            release.main()
        package.assert_called_once_with(Path("app"), Path("out.zip"), Path("audit.json"), edition="full")
        with self.assertRaisesRegex(ValueError, "Unsupported application edition"):
            release.compiled_modules("unused.exe", edition="other")


if __name__ == "__main__":
    unittest.main()
