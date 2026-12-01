from fractions import Fraction
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import threading
import unittest
from unittest.mock import patch

import av

import hongguo_download_media as media_module
from hongguo_download_media import _cache_binding, _remux, download_episode, verify_playable
from hongguo_download_transfer import DownloadCancelled, DownloadError, _file_lock
from hongguo_download_state import cleanup_completed, legacy_metadata_path, read_metadata


KEY = "0123456789abcdef0123456789abcdef"


def make_video(path, encrypted=False, dimensions=(64, 48)):
    options = ({"encryption_scheme": "cenc-aes-ctr", "encryption_key": KEY,
                "encryption_kid": "fedcba9876543210fedcba9876543210"} if encrypted else {})
    with av.open(str(path), "w", format="mp4", options=options) as out:
        video = out.add_stream("libx264", rate=10)
        video.width, video.height, video.pix_fmt = *dimensions, "yuv420p"
        audio = out.add_stream("aac", rate=48000)
        audio.layout = "mono"
        for index in range(10):
            frame = av.VideoFrame(*dimensions, "yuv420p")
            for plane in frame.planes:
                plane.update(bytes([100 + index]) * plane.buffer_size)
            frame.pts, frame.time_base = index, Fraction(1, 10)
            for packet in video.encode(frame):
                out.mux(packet)
        for packet in video.encode():
            out.mux(packet)
        for index in range(47):
            frame = av.AudioFrame("fltp", layout="mono", samples=1024)
            frame.planes[0].update(bytes(frame.planes[0].buffer_size))
            frame.sample_rate = 48000
            frame.pts, frame.time_base = index * 1024, Fraction(1, 48000)
            for packet in audio.encode(frame):
                out.mux(packet)
        for packet in audio.encode():
            out.mux(packet)


class MediaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixtures = tempfile.TemporaryDirectory()
        cls.clear = Path(cls.fixtures.name) / "clear.mp4"
        cls.encrypted = Path(cls.fixtures.name) / "encrypted.mp4"
        cls.hd = Path(cls.fixtures.name) / "720.mp4"
        cls.full_hd = Path(cls.fixtures.name) / "1080.mp4"
        cls.native_low = Path(cls.fixtures.name) / "480.mp4"
        make_video(cls.clear)
        make_video(cls.encrypted, encrypted=True)
        make_video(cls.hd, dimensions=(1280, 720))
        make_video(cls.full_hd, dimensions=(1920, 1080))
        make_video(cls.native_low, dimensions=(854, 480))

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                cls.requests += 1
                data = {"/encrypted": cls.encrypted, "/720": cls.hd,
                        "/1080": cls.full_hd, "/480": cls.native_low}.get(self.path, cls.clear).read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("ETag", '"fixture-1"')
                self.end_headers()
                self.wfile.write(data)

        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"
        cls.requests = 0

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(2)
        cls.fixtures.cleanup()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        storage = patch("hongguo_download_state.state_storage_root", return_value=Path(self.temp.name) / "app-data" / "download-state")
        storage.start()
        self.addCleanup(storage.stop)
        self.addCleanup(self.temp.cleanup)
        self.target = Path(self.temp.name) / "Tập 12 中文.mp4"

    def spec(self, key=KEY):
        return {"url": self.base + "/encrypted", "contentKey": key, "quality": "1080p"}

    def test_encrypted_source_becomes_decodable_video_and_audio(self):
        download_episode(self.spec(), self.target, source_id="episode12:1080p")
        info = verify_playable(self.target, full_decode=True)
        self.assertEqual(info["video_frames"], 10)
        self.assertGreater(info["audio_frames"], 0)
        self.assertEqual((info["width"], info["height"]), (64, 48))
        metadata = self.target.with_name(self.target.name + ".download.json").read_text()
        self.assertNotIn(KEY, metadata)
        self.assertNotIn(self.base, metadata)
        self.assertFalse(list(self.target.parent.glob(".hongguo-cache/*.source.mp4")))

    def test_clear_source_is_also_verified(self):
        stages = []
        download_episode({"url": self.base + "/clear"}, self.target, source_id="clear12", stage=stages.append)
        self.assertEqual(stages, ["download", "validation"])
        self.assertEqual(verify_playable(self.target, full_decode=True)["video_frames"], 10)

    def strict_spec(self, **changes):
        return {"url": self.base + "/1080", "quality": "1080p", "required_quality": "1080p",
                "width": 1920, "height": 1080, **changes}

    def test_strict1080_requires_known_supported_quality_before_transfer(self):
        cases = ({"required_quality": "720p"}, {"required_quality": True}, {"quality": "720p"},
                 {"width": None}, {"width": 1280, "height": 720}, {"width": True}, {"width": 10**400})
        with patch("hongguo_download_media.download_mp4") as transfer:
            for changes in cases:
                with self.subTest(changes=changes), self.assertRaises(DownloadError):
                    download_episode(self.strict_spec(**changes), self.target, source_id="strict1080")
        transfer.assert_not_called()
        self.assertFalse(self.target.exists())

    def test_strict1080_rejects_mislabeled720_and_cached_retry_before_publication(self):
        media = self.strict_spec(url=self.base + "/720")
        with self.assertRaisesRegex(DownloadError, "không đúng 1080p"):
            download_episode(media, self.target, source_id="strict1080")
        count = self.requests
        cache = next(self.target.parent.glob(".hongguo-cache/*.source.mp4"))
        original_cache = cache.read_bytes()
        with self.assertRaisesRegex(DownloadError, "không đúng 1080p"):
            download_episode(media, self.target, source_id="strict1080")
        self.assertEqual(self.requests, count, "a cached lower-resolution source must also be checked")
        self.assertEqual(cache.read_bytes(), original_cache)
        self.assertFalse(self.target.exists())
        self.assertFalse(legacy_metadata_path(self.target).exists())
        self.assertFalse(list(self.target.parent.glob(".hongguo-cache/*.clear.mp4")))

    def test_strict1080_publishes_verified_dimensions_and_reuses_bound_final(self):
        download_episode(self.strict_spec(), self.target, source_id="strict1080")
        info = read_metadata(self.target)["verification"]
        self.assertEqual((info["width"], info["height"]), (1920, 1080))
        self.assertGreater(info["video_frames"], 0)
        count = self.requests
        before = self.target.read_bytes()
        download_episode(self.strict_spec(url="https://invalid.invalid/expired"),
                         self.target, source_id="strict1080")
        self.assertEqual(self.requests, count)
        self.assertEqual(self.target.read_bytes(), before)

    def test_strict1080_rejects_existing_lower_or_unproven_final_without_changes(self):
        for proof in ("720", "missing"):
            with self.subTest(proof=proof):
                self.target = Path(self.temp.name) / (proof + ".mp4")
                download_episode({"url": self.base + "/720", "quality": "1080p"},
                                 self.target, source_id="strict1080")
                path = legacy_metadata_path(self.target)
                if proof == "missing":
                    data = read_metadata(self.target)
                    data.pop("verification")
                    path.write_text(json.dumps(data), encoding="utf-8")
                video_before, metadata_before = self.target.read_bytes(), path.read_bytes()
                count = self.requests
                with self.assertRaisesRegex(DownloadError, "File có sẵn.*1080p"):
                    download_episode(self.strict_spec(), self.target, source_id="strict1080")
                self.assertEqual(self.requests, count)
                self.assertEqual(self.target.read_bytes(), video_before)
                self.assertEqual(path.read_bytes(), metadata_before)

    def test_strict1080_rejects_different_declared_frame_size_before_publish(self):
        with self.assertRaisesRegex(DownloadError, "không khớp nguồn"):
            download_episode(self.strict_spec(width=1440), self.target, source_id="strict1080")
        self.assertFalse(self.target.exists())
        self.assertFalse(legacy_metadata_path(self.target).exists())

    def native_spec(self, **changes):
        return {"url":self.base+"/480","quality":"480p","required_quality":"native",
                "width":854,"height":480,"codec":"h264","vid":"7706427350488992792",**changes}

    def test_native480_is_preserved_without_upscale_and_records_actual_provenance(self):
        download_episode(self.native_spec(),self.target,source_id="episode269:480p")
        info=verify_playable(self.target,full_decode=True)
        self.assertEqual((info["width"],info["height"],info["video_frames"]),(854,480,10))
        metadata=read_metadata(self.target)
        self.assertEqual(metadata["quality"],"480p")
        self.assertEqual(metadata["source_id"],"episode269:480p")
        self.assertEqual((metadata["verification"]["width"],metadata["verification"]["height"]),(854,480))
        before=self.target.read_bytes()
        count=self.requests
        download_episode(self.native_spec(url="https://invalid.invalid/expired"),self.target,source_id="episode269:480p")
        self.assertEqual(self.requests,count)
        self.assertEqual(self.target.read_bytes(),before)

    def test_native_requires_consistent_known_actual_dimensions_before_transfer(self):
        with patch("hongguo_download_media.download_mp4") as transfer:
            for changes in ({"width":None},{"height":True},{"height":480.5},{"quality":"1080p"}):
                with self.subTest(changes=changes),self.assertRaises(DownloadError):
                    download_episode(self.native_spec(**changes),self.target,source_id="native-bad")
        transfer.assert_not_called()
        self.assertFalse(self.target.exists())

    def test_native_decoded_dimensions_must_match_even_with_same_shortedge(self):
        with self.assertRaisesRegex(DownloadError,"không khớp nguồn"):
            download_episode(self.native_spec(width=800),self.target,source_id="native-mismatch")
        self.assertFalse(self.target.exists())
        self.assertFalse(legacy_metadata_path(self.target).exists())
        self.assertTrue(list(self.target.parent.glob(".hongguo-cache/*.source.mp4")))

    def test_native_existing_proof_cannot_be_relabeled_or_change_dimensions(self):
        download_episode(self.native_spec(),self.target,source_id="native-existing")
        before=self.target.read_bytes()
        for changes in ({"width":800},{"width":1280,"height":720,"quality":"720p"}):
            with self.subTest(changes=changes),self.assertRaisesRegex(DownloadError,"File có sẵn"):
                download_episode(self.native_spec(**changes),self.target,source_id="native-existing")
        self.assertEqual(self.target.read_bytes(),before)

    def test_real_transfer_preserves_cache_ownership_and_completion_retires_failed_rendition(self):
        source_id = "episode12:1080p"
        first = {**self.spec(), "codec": "hevc", "renditionId": "a" * 64}
        with patch("hongguo_download_media._remux", side_effect=DownloadError("conversion failed")):
            with self.assertRaises(DownloadError):
                download_episode(first, self.target, source_id=source_id)
        cache = next(self.target.parent.glob(".hongguo-cache/*.source.mp4"))
        record = read_metadata(cache)
        self.assertEqual(record["parent_source"], hashlib.sha256(source_id.encode()).hexdigest())
        self.assertEqual(record["cache_rendition"], {"codec": "hevc", "id": "a" * 64})
        self.assertEqual(record["state"], "complete")
        raw = legacy_metadata_path(cache).read_text(encoding="utf-8")
        self.assertNotIn(KEY, raw)
        self.assertNotIn(self.base, raw)
        download_episode({"url": self.base + "/clear", "codec": "h264", "renditionId": "b" * 64},
                         self.target, source_id=source_id)
        self.assertTrue(cache.exists(), "successful publication waits for completion cleanup of older renditions")
        report = cleanup_completed(self.target.parent, [self.target])
        self.assertFalse(report["errors"])
        self.assertFalse((self.target.parent / ".hongguo-cache").exists())
        self.assertGreater(verify_playable(self.target)["video_frames"], 0)

    def test_bytevc2_conversion_keeps_dimensions_and_verifies_before_publish(self):
        stages = []
        media = {**self.spec(), "codec": "bytevc2", "width": 64, "height": 48, "duration": 1.0}

        def convert(source, target, key, cancel, expected_duration, *, progress):
            self.assertEqual(source.read_bytes(), self.encrypted.read_bytes())
            self.assertEqual(key, KEY)
            self.assertFalse(self.target.exists())
            progress(0, expected_duration)
            target.write_bytes(self.clear.read_bytes())
            return 1.0

        with patch("hongguo_bytevc2.convert_bytevc2", side_effect=convert) as converted, \
                patch("hongguo_download_media._remux") as remux:
            download_episode(media, self.target, source_id="episode12:1080p", stage=stages.append)
        converted.assert_called_once()
        remux.assert_not_called()
        self.assertIn("conversion_wait", stages)
        self.assertIn("conversion", stages)
        self.assertEqual(stages[-1], "validation")
        info = read_metadata(self.target)["verification"]
        self.assertEqual((info["width"], info["height"]), (64, 48))
        self.assertEqual(info["conversion"], "bytevc2-to-h264")
        self.assertEqual(verify_playable(self.target, full_decode=True)["video_frames"], 10)

    def test_bytevc2_wrong_output_dimensions_never_publish(self):
        media = {**self.spec(), "codec": "bytevc2", "width": 128, "height": 96, "duration": 1.0}

        def convert(source, target, *args, **kwargs):
            target.write_bytes(self.clear.read_bytes())
            return 1.0

        with patch("hongguo_bytevc2.convert_bytevc2", side_effect=convert):
            with self.assertRaisesRegex(DownloadError, "Kích thước video"):
                download_episode(media, self.target, source_id="episode12:1080p")
        self.assertFalse(self.target.exists())
        self.assertTrue(list(self.target.parent.glob(".hongguo-cache/*.source.mp4")))
        self.assertFalse(list(self.target.parent.glob(".hongguo-cache/*.clear.mp4")))

    def test_wrong_key_never_publishes_finished_file_and_retry_can_use_cache(self):
        with av.logging.Capture():
            with self.assertRaises(DownloadError):
                download_episode(self.spec("0" * 32), self.target, source_id="episode12")
        self.assertFalse(self.target.exists())
        requests = self.requests
        download_episode(self.spec(), self.target, source_id="episode12")
        self.assertEqual(self.requests, requests)
        self.assertEqual(verify_playable(self.target)["video_codec"], "h264")

    def test_missing_key_for_encrypted_source_does_not_publish(self):
        with av.logging.Capture():
            with self.assertRaises(DownloadError):
                download_episode(self.spec(""), self.target, source_id="episode12")
        self.assertFalse(self.target.exists())

    def test_cancel_never_publishes(self):
        cancel = threading.Event()

        def progress(done, total):
            if done:
                cancel.set()

        with self.assertRaises(DownloadCancelled):
            download_episode(self.spec(), self.target, source_id="episode12", cancel=cancel, progress=progress)
        self.assertFalse(self.target.exists())

    def test_completed_identity_can_skip_even_with_expired_url(self):
        download_episode(self.spec(), self.target, source_id="episode12")
        count = self.requests
        download_episode({"url": "https://invalid.invalid/expired", "contentKey": KEY}, self.target,
                         source_id="episode12")
        self.assertEqual(self.requests, count)

    def test_archived_completed_identity_skips_network_and_missing_video_can_download_again(self):
        download_episode(self.spec(), self.target, source_id="episode12")
        self.assertTrue(legacy_metadata_path(self.target).exists())
        self.assertEqual(cleanup_completed(self.target.parent, [self.target])["archived"], 1)
        count = self.requests
        download_episode({"url": "https://invalid.invalid/expired", "contentKey": KEY}, self.target,
                         source_id="episode12")
        self.assertEqual(self.requests, count)
        self.assertTrue(read_metadata(self.target)["playable"])
        self.target.unlink()
        download_episode(self.spec(), self.target, source_id="episode12")
        self.assertEqual(self.requests, count + 1)
        self.assertTrue(legacy_metadata_path(self.target).exists())
        self.assertEqual(verify_playable(self.target)["video_frames"], 3)

    def test_conflicting_file_is_kept(self):
        self.target.write_bytes(b"important local file")
        with self.assertRaises(DownloadError):
            download_episode(self.spec(), self.target, source_id="episode12")
        self.assertEqual(self.target.read_bytes(), b"important local file")


class CacheBindingTests(unittest.TestCase):
    """Offline fixtures: no server and no requests to a media source."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.fixture = self.root / "fixture.mp4"
        make_video(self.fixture)
        self.target = self.root / "movie" / "03.mp4"
        self.source_id = "hongguo:7703919594703948825:7703919594703948826:1080p"
        self.transfers = []
        self.attempt_paths = []
        storage = patch("hongguo_download_state.state_storage_root", return_value=self.root / "app-data")
        storage.start()
        self.addCleanup(storage.stop)
        transfer = patch("hongguo_download_media.download_mp4", side_effect=self.transfer)
        transfer.start()
        self.addCleanup(transfer.stop)

    def transfer(self, url, path, *, source_id, **kwargs):
        path = Path(path)
        self.attempt_paths.append(path)
        expected = hashlib.sha256(("id:" + source_id).encode()).hexdigest()
        if path.exists():
            metadata = read_metadata(path)
            self.assertEqual(metadata["source"], expected)
            self.assertEqual(metadata["sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
            return path
        self.transfers.append(path)
        path.write_bytes(self.fixture.read_bytes())
        self.write_record(path, source_id)
        return path

    @staticmethod
    def write_record(path, source_id, **changes):
        data = {"version": 1, "state": "complete", "source": hashlib.sha256(("id:" + source_id).encode()).hexdigest(),
                "size": path.stat().st_size, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
        data.update(changes)
        legacy_metadata_path(path).write_text(json.dumps(data), encoding="utf-8")

    def legacy_cache(self, **changes):
        cache = self.target.parent / ".hongguo-cache" / (hashlib.sha256(self.source_id.encode()).hexdigest()[:24] + ".source.mp4")
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_bytes(b"legacy bytevc2 source fixture")
        self.write_record(cache, "hongguo-source:" + self.source_id, **changes)
        return cache

    def spec(self, **changes):
        value = {"url": "https://cdn.invalid/rendition-v1.mp4?expires=old", "codec": "hevc",
                 "quality": "1080p", "vid": "7703919594703948826"}
        value.update(changes)
        return value

    def run_download(self, media=None):
        return download_episode(media or self.spec(), self.target, source_id=self.source_id)

    def test_new_hevc_rendition_does_not_reuse_legacy_bytevc2_cache(self):
        legacy = self.legacy_cache()
        before = legacy.read_bytes()
        with patch("hongguo_download_media._remux", side_effect=DownloadError("fixture mux failure")):
            with self.assertRaises(DownloadError):
                self.run_download()
        self.assertFalse(self.target.exists())
        self.assertEqual(legacy.read_bytes(), before, "failed conversion cannot retire old source")
        self.assertEqual(len(self.transfers), 1)
        self.assertNotEqual(self.transfers[0], legacy)
        self.run_download()
        self.assertEqual(len(self.transfers), 1, "same rendition retry must reuse its new cache")
        self.assertFalse(legacy.exists())
        self.assertFalse(legacy_metadata_path(legacy).exists())
        self.assertEqual(read_metadata(self.target)["source_id"], self.source_id)
        self.assertEqual(read_metadata(self.target)["source"], hashlib.sha256(self.source_id.encode()).hexdigest())
        self.assertGreater(verify_playable(self.target)["video_frames"], 0)

    def test_signed_query_and_host_rotation_keep_same_codec_cache(self):
        with patch("hongguo_download_media._remux", side_effect=DownloadError("fixture mux failure")):
            with self.assertRaises(DownloadError):
                self.run_download(self.spec(codec="hvc1"))
        self.run_download(self.spec(codec="h265", url="https://backup.invalid/rendition-v1.mp4?expires=new"))
        self.assertEqual(len(self.transfers), 1)
        self.assertEqual(self.attempt_paths[0], self.attempt_paths[1])

    def test_corrected_key_reuses_known_codec_cache_without_persisting_key(self):
        make_video(self.fixture, encrypted=True)
        with av.logging.Capture(), self.assertRaises(DownloadError):
            self.run_download(self.spec(codec="h264", contentKey="0" * 32))
        self.assertFalse(self.target.exists())
        self.run_download(self.spec(codec="h264", contentKey=KEY))
        self.assertEqual(len(self.transfers), 1)
        self.assertEqual(verify_playable(self.target, full_decode=True)["video_frames"], 10)
        self.assertNotIn(KEY, legacy_metadata_path(self.target).read_text(encoding="utf-8"))

    def test_different_same_quality_renditions_have_separate_cache(self):
        with patch("hongguo_download_media._remux", side_effect=DownloadError("fixture mux failure")):
            with self.assertRaises(DownloadError):
                self.run_download(self.spec(renditionId="a" * 64))
        self.run_download(self.spec(renditionId="b" * 64))
        self.assertEqual(len(self.transfers), 2)
        self.assertNotEqual(self.attempt_paths[0], self.attempt_paths[1])
        self.assertTrue(self.attempt_paths[0].is_file(), "another failed bound rendition remains available")

    def test_stable_rendition_id_ignores_tokenized_path_and_normalizes_codec_alias(self):
        with patch("hongguo_download_media._remux", side_effect=DownloadError("fixture mux failure")):
            with self.assertRaises(DownloadError):
                self.run_download(self.spec(codec="AVC1", renditionId="A" * 64))
        self.run_download(self.spec(codec="h264", renditionId="a" * 64,
                                    url="https://other.invalid/rotated-path.mp4?token=new"))
        self.assertEqual(len(self.transfers), 1)

    def test_bad_rendition_id_is_rejected_before_transfer(self):
        for value in ("short", "x" * 64, 123, "f" * 10000):
            with self.subTest(value_type=type(value).__name__), self.assertRaises(DownloadError):
                self.run_download(self.spec(renditionId=value))
        self.assertFalse(self.attempt_paths)
        self.assertFalse(self.target.exists())

    def test_absent_or_unknown_codec_keeps_legacy_cache_binding(self):
        expected = (hashlib.sha256(self.source_id.encode()).hexdigest(), "hongguo-source:" + self.source_id)
        self.assertEqual(_cache_binding({"url": "https://cdn.invalid/a"}, self.source_id), expected)
        self.assertEqual(_cache_binding({"url": "https://cdn.invalid/b", "codec": "unknown"}, self.source_id), expected)
        self.assertNotEqual(_cache_binding(self.spec(codec="bvc2"), self.source_id), expected)
        self.assertEqual(_cache_binding(self.spec(codec="bvc2"), self.source_id),
                         _cache_binding(self.spec(codec="bytevc2"), self.source_id))

    def test_busy_legacy_cache_stays_intact_after_success(self):
        legacy = self.legacy_cache()
        before = legacy.read_bytes()
        with _file_lock(legacy.with_name(legacy.name + ".download.lock")):
            self.run_download()
        self.assertEqual(legacy.read_bytes(), before)
        self.assertTrue(legacy_metadata_path(legacy).exists())
        self.assertTrue(self.target.is_file())

    def test_unknown_partial_modified_or_inconsistent_legacy_cache_stays_intact(self):
        for index, mode in enumerate(("unknown", "partial", "modified", "part")):
            with self.subTest(mode=mode):
                self.target = self.root / ("movie-" + str(index)) / "03.mp4"
                legacy = self.legacy_cache()
                record = legacy_metadata_path(legacy)
                if mode == "unknown":
                    self.write_record(legacy, "a different source")
                elif mode == "partial":
                    self.write_record(legacy, "hongguo-source:" + self.source_id, state="partial")
                elif mode == "modified":
                    legacy.write_bytes(b"changed after verified transfer")
                else:
                    legacy.with_name(legacy.name + ".part").write_bytes(b"partial source")
                before, record_before = legacy.read_bytes(), record.read_bytes()
                self.run_download()
                self.assertEqual(legacy.read_bytes(), before)
                self.assertEqual(record.read_bytes(), record_before)

    def test_unrecognized_input_codec_has_precise_error_and_no_output(self):
        inp = SimpleNamespace(duration=1, streams=SimpleNamespace(video=[SimpleNamespace(codec_context=None)]))
        opener = unittest.mock.MagicMock()
        opener.return_value.__enter__.return_value = inp
        fake_av = SimpleNamespace(open=opener, time_base=1)
        with patch("hongguo_download_media._av", return_value=fake_av):
            with self.assertRaisesRegex(DownloadError, "codec video"):
                _remux(self.fixture, self.target, "", None)
        self.assertEqual(opener.call_count, 1, "unsupported input must fail before creating output")
        self.assertFalse(self.target.exists())

    def test_remux_diagnostic_never_copies_raw_exception_options(self):
        fake_av = SimpleNamespace(open=unittest.mock.Mock(side_effect=OSError(28, "https://secret.invalid/?key=" + KEY)))
        with patch("hongguo_download_media._av", return_value=fake_av):
            with self.assertRaises(DownloadError) as caught:
                _remux(self.fixture, self.target, KEY, None)
        self.assertIn("mở nguồn", str(caught.exception))
        self.assertIn("28", str(caught.exception))
        self.assertNotIn(KEY, str(caught.exception))
        self.assertNotIn("https://", str(caught.exception))


class VerificationSchedulingTests(unittest.TestCase):
    def test_parallel_verification_is_bounded_cancellable_and_returns_failed_slots(self):
        slots = threading.BoundedSemaphore(2)
        release = threading.Event()
        both_started = threading.Event()
        waiting_started = threading.Event()
        cancel = threading.Event()
        lock = threading.Lock()
        calls, errors, results = [], [], []
        active = peak = 0

        class ObservedSlots:
            def acquire(self, **kwargs):
                if threading.current_thread() is waiting:
                    waiting_started.set()
                return slots.acquire(**kwargs)
            def release(self):
                slots.release()

        def verify(path, **kwargs):
            nonlocal active, peak
            with lock:
                calls.append(path)
                active += 1
                peak = max(peak, active)
                if active == 2:
                    both_started.set()
            try:
                if not release.wait(3):
                    raise AssertionError("fixture verification was not released")
                if path == "failure":
                    raise DownloadError("fixture decode failure")
                return {"video_frames": 3}
            finally:
                with lock:
                    active -= 1

        def run(path, cancellation=None):
            try:
                results.append(verify_playable(path, cancel=cancellation))
            except Exception as error:
                errors.append((path, type(error)))

        with patch.object(media_module, "_VERIFICATION_SLOTS", ObservedSlots()), \
                patch.object(media_module, "_verify_playable", side_effect=verify):
            threads = [threading.Thread(target=run, args=(path,)) for path in ("failure", "success")]
            waiting = threading.Thread(target=run, args=("cancelled", cancel))
            try:
                for thread in threads:
                    thread.start()
                self.assertTrue(both_started.wait(2))
                waiting.start()
                self.assertTrue(waiting_started.wait(1))
                cancel.set()
                waiting.join(2)
                self.assertFalse(waiting.is_alive(), "waiting verification must cancel promptly")
                self.assertNotIn("cancelled", calls, "cancelled waiter must not open a decoder")
                release.set()
                for thread in threads:
                    thread.join(2)
                    self.assertFalse(thread.is_alive())
                self.assertCountEqual(errors, [("cancelled", DownloadCancelled), ("failure", DownloadError)])
                self.assertEqual(peak, 2)
                self.assertEqual(verify_playable("next"), {"video_frames": 3})
                acquired = [slots.acquire(blocking=False) for _ in range(3)]
                for held in acquired:
                    if held:
                        slots.release()
                self.assertEqual(acquired, [True, True, False], "exactly two slots must survive errors and cancellation")
            finally:
                cancel.set()
                release.set()
                for thread in [*threads, waiting]:
                    if thread.ident is not None:
                        thread.join(3)

    def test_cancel_after_acquiring_slot_releases_it_without_opening_decoder(self):
        slots = threading.BoundedSemaphore(1)
        cancel = threading.Event()
        class CancelAfterAcquire:
            def acquire(self, **kwargs):
                acquired = slots.acquire(**kwargs)
                cancel.set()
                return acquired
            def release(self):
                slots.release()
        with patch.object(media_module, "_VERIFICATION_SLOTS", CancelAfterAcquire()), \
                patch.object(media_module, "_verify_playable") as verify:
            with self.assertRaises(DownloadCancelled):
                verify_playable("unused.mp4", cancel=cancel)
        verify.assert_not_called()
        available = slots.acquire(blocking=False)
        self.assertTrue(available)
        if available:
            slots.release()


if __name__ == "__main__":
    unittest.main()
