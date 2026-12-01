import io
import json
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PIL import Image

from hongguo_download_assets import (
    MAX_COVER_BYTES, _CoverRedirect, fetch_cover_jpeg,
    format_description, prepare_series_folder,
)
from hongguo_download_transfer import DownloadCancelled, DownloadError
from hongguo_download_state import cleanup_completed, series_manifest_path
from hongguo_download_pending import PENDING_NAME, mark_pending


def series(**changes):
    result = dict(series_id="7704985117638265918", title="大道为巅，万鬼听令！", episode_count=695,
                  cover_url="https://p3-novel.byteimg.com/novel-pic/cover.image",
                  description="第一行真实简介。\n第二行内容。", tags=["玄幻", "异界"],
                  metadata={"first_visible_time": 1794240241,
                            "record_number": "（番茄）微短剧备字（2026）第299743号"})
    result.update(changes)
    return SimpleNamespace(**result)


def image_bytes(format="PNG"):
    output = io.BytesIO()
    Image.new("RGBA", (40, 60), (20, 40, 60, 160)).save(output, format=format)
    return output.getvalue()


class Response(io.BytesIO):
    def __init__(self, content, headers=None):
        super().__init__(content)
        self.headers = {"Content-Length": str(len(content))} if headers is None else headers

    def geturl(self):
        return "https://p3-novel.byteimg.com/novel-pic/cover.image"


class AssetTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        storage = patch("hongguo_download_state.state_storage_root", return_value=self.base / "app-data" / "download-state")
        storage.start()
        self.addCleanup(storage.stop)

    def create(self, model=None):
        opener = Mock()
        opener.open.return_value = Response(image_bytes())
        with patch("hongguo_download_assets.build_opener", return_value=opener):
            return prepare_series_folder(model or series(), self.base)

    def test_allocated_folder_accepts_owned_pending_only_but_never_foreign_video(self):
        folder = self.base / "800.1 title"
        mark_pending(folder, "task")
        with patch("hongguo_download_assets.fetch_cover_jpeg", return_value=image_bytes()):
            self.assertEqual(prepare_series_folder(series(), self.base, allocated_folder=folder), folder.resolve())
        other = self.base / "801.1 foreign"
        mark_pending(other, "other")
        original = other / "01.mp4"
        original.write_bytes(b"foreign untouched")
        with self.assertRaises(DownloadError):
            prepare_series_folder(series(), self.base, allocated_folder=other)
        self.assertEqual(original.read_bytes(), b"foreign untouched")
        malformed = self.base / "802.1 unknown"
        malformed.mkdir()
        (malformed / PENDING_NAME).write_bytes(b"")
        with self.assertRaises(DownloadError):
            prepare_series_folder(series(), self.base, allocated_folder=malformed)

    def test_cleaned_folder_reuses_central_identity_without_overwriting_assets(self):
        folder = self.create()
        cover, intro = (folder / "cover.jpg").read_bytes(), (folder / "简介.txt").read_bytes()
        self.assertFalse(cleanup_completed(folder, [])["errors"])
        manifest = series_manifest_path(folder)
        self.assertNotEqual(manifest.parent, folder)
        with patch("hongguo_download_assets.fetch_cover_jpeg") as fetch:
            self.assertEqual(prepare_series_folder(series(), self.base), folder)
            fetch.assert_not_called()
        self.assertFalse((folder / ".hongguo-series.json").exists())
        self.assertEqual((folder / "cover.jpg").read_bytes(), cover)
        self.assertEqual((folder / "简介.txt").read_bytes(), intro)
        with self.assertRaises(DownloadError):
            prepare_series_folder(series(series_id="7704985117638265919"), self.base)
        self.assertEqual(json.loads(manifest.read_text(encoding="utf-8"))["series_id"], series().series_id)
        self.assertFalse(cleanup_completed(folder, [])["errors"])
        self.assertEqual({path.name for path in folder.iterdir()}, {"cover.jpg", "简介.txt"})

    def test_reserved_numbered_folder_can_be_created_and_resumed_after_asset_failure(self):
        folder = self.base / "800.1 大道为巅，万鬼听令！"
        with patch("hongguo_download_assets.fetch_cover_jpeg", side_effect=DownloadError("offline")):
            with self.assertRaises(DownloadError):
                prepare_series_folder(series(), self.base, allocated_folder=folder)
        self.assertEqual(json.loads(series_manifest_path(folder).read_text(encoding="utf-8"))["series_id"], series().series_id)
        with patch("hongguo_download_assets.fetch_cover_jpeg", return_value=image_bytes()):
            self.assertEqual(prepare_series_folder(series(), self.base, allocated_folder=folder), folder.resolve())
        self.assertTrue((folder / "简介.txt").is_file())
        with patch("hongguo_download_assets.fetch_cover_jpeg") as fetch:
            self.assertEqual(prepare_series_folder(series(), self.base, allocated_folder=folder), folder.resolve())
            fetch.assert_not_called()

    def test_reserved_folder_rejects_unowned_data_and_foreign_identity(self):
        folder = self.base / "800.1 foreign"
        folder.mkdir()
        (folder / "01.mp4").write_bytes(b"foreign original")
        before = {p.name: p.read_bytes() for p in folder.iterdir()}
        with self.assertRaises(DownloadError):
            prepare_series_folder(series(), self.base, allocated_folder=folder)
        self.assertEqual({p.name: p.read_bytes() for p in folder.iterdir()}, before)
        owned = self.create()
        with self.assertRaises(DownloadError):
            prepare_series_folder(series(series_id="7704985117638265919"), self.base, allocated_folder=owned)

    def test_reserved_folder_rejects_escape_file_and_conflicting_target(self):
        ordinary_file = self.base / "ordinary-file"
        ordinary_file.write_text("user data")
        for folder in [Path("relative"), self.base / "sub" / "nested", self.base.parent / "outside", ordinary_file]:
            with self.subTest(folder=folder), self.assertRaises(DownloadError):
                prepare_series_folder(series(), self.base, allocated_folder=folder)
        target = self.base / "existing"
        target.mkdir()
        with self.assertRaises(DownloadError):
            prepare_series_folder(series(), self.base, target_folder=target, allocated_folder=self.base / "new")

    def test_reserved_folder_accepts_cleaned_central_identity(self):
        folder = self.base / "800.1 title"
        with patch("hongguo_download_assets.fetch_cover_jpeg", return_value=image_bytes()):
            prepare_series_folder(series(), self.base, allocated_folder=folder)
        self.assertFalse(cleanup_completed(folder, [])["errors"])
        with patch("hongguo_download_assets.fetch_cover_jpeg") as fetch:
            self.assertEqual(prepare_series_folder(series(), self.base, allocated_folder=folder), folder.resolve())
            fetch.assert_not_called()

    def test_exact_chinese_folder_cover_jpeg_and_utf8_description(self):
        folder = self.create()
        self.assertEqual(folder.name, "大道为巅，万鬼听令！")
        self.assertNotIn("770498", folder.name)
        with Image.open(folder / "cover.jpg") as image:
            self.assertEqual((image.format, image.mode, image.size), ("JPEG", "RGB", (40, 60)))
            image.verify()
        text = (folder / "简介.txt").read_text(encoding="utf-8")
        self.assertIn("剧名：大道为巅，万鬼听令！\n类型：玄幻/异界\n", text)
        self.assertIn("总集数：695", text)
        self.assertIn("简介：\n第一行真实简介。\n第二行内容。", text)
        self.assertNotIn("作者", text)
        self.assertNotIn("演员", text)
        self.assertNotIn("未知", text)
        manifest = json.loads((folder / ".hongguo-series.json").read_text(encoding="utf-8"))
        self.assertEqual(set(manifest["managed_assets"]), {"cover.jpg", "简介.txt"})
        self.assertFalse(manifest["video_files_adopted"])

    def test_existing_managed_assets_make_retry_independent_of_expired_source(self):
        folder = self.create()
        cover, intro = (folder / "cover.jpg").read_bytes(), (folder / "简介.txt").read_bytes()
        with patch("hongguo_download_assets.fetch_cover_jpeg") as fetch:
            self.assertEqual(prepare_series_folder(series(cover_url="", description=""), self.base), folder)
            fetch.assert_not_called()
        self.assertEqual((folder / "cover.jpg").read_bytes(), cover)
        self.assertEqual((folder / "简介.txt").read_bytes(), intro)

    def test_same_title_different_series_rejected_without_mutating_assets(self):
        folder = self.create()
        before = (folder / ".hongguo-series.json").read_bytes()
        with self.assertRaises(DownloadError):
            prepare_series_folder(series(series_id="7704985117638265919"), self.base)
        self.assertEqual((folder / ".hongguo-series.json").read_bytes(), before)

    def test_untracked_user_assets_and_mp4_are_preserved_and_missing_text_added(self):
        folder = self.base / series().title
        folder.mkdir()
        (folder / "cover.jpg").write_bytes(b"user cover, do not overwrite")
        (folder / "01.mp4").write_bytes(b"user video, do not adopt")
        with patch("hongguo_download_assets.fetch_cover_jpeg") as fetch:
            prepare_series_folder(series(), self.base)
            fetch.assert_not_called()
        self.assertEqual((folder / "cover.jpg").read_bytes(), b"user cover, do not overwrite")
        self.assertEqual((folder / "01.mp4").read_bytes(), b"user video, do not adopt")
        self.assertTrue((folder / "简介.txt").is_file())
        manifest = json.loads((folder / ".hongguo-series.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["preserved_assets"], ["cover.jpg"])
        self.assertNotIn("cover.jpg", manifest["managed_assets"])
        self.assertFalse(manifest["video_files_adopted"])

    def test_user_edits_to_managed_assets_are_not_overwritten(self):
        folder = self.create()
        (folder / "简介.txt").write_text("我的修改", encoding="utf-8")
        (folder / "cover.jpg").write_bytes(b"edited cover")
        with patch("hongguo_download_assets.fetch_cover_jpeg") as fetch:
            prepare_series_folder(series(description="new source description"), self.base)
            fetch.assert_not_called()
        self.assertEqual((folder / "简介.txt").read_text(encoding="utf-8"), "我的修改")
        self.assertEqual((folder / "cover.jpg").read_bytes(), b"edited cover")
        manifest = json.loads((folder / ".hongguo-series.json").read_text(encoding="utf-8"))
        self.assertEqual(set(manifest["preserved_assets"]), {"cover.jpg", "简介.txt"})

    def test_missing_description_fails_before_cover_request(self):
        with patch("hongguo_download_assets.fetch_cover_jpeg") as fetch:
            with self.assertRaises(DownloadError):
                prepare_series_folder(series(description=""), self.base)
            fetch.assert_not_called()
        self.assertFalse((self.base / series().title / "简介.txt").exists())

    def test_invalid_image_cannot_create_fake_cover(self):
        opener = Mock()
        opener.open.return_value = Response(b"<html>error</html>")
        with patch("hongguo_download_assets.build_opener", return_value=opener):
            with self.assertRaises(DownloadError):
                prepare_series_folder(series(), self.base)
        self.assertFalse((self.base / series().title / "cover.jpg").exists())

    def test_cover_size_limit_and_truncation_checked(self):
        for response in (Response(b"", {"Content-Length": str(MAX_COVER_BYTES + 1)}),
                         Response(image_bytes(), {"Content-Length": "999999"})):
            opener = Mock()
            opener.open.return_value = response
            with self.subTest(headers=response.headers), patch("hongguo_download_assets.build_opener", return_value=opener):
                with self.assertRaises(DownloadError):
                    fetch_cover_jpeg(series().cover_url)

    def test_cover_urls_and_redirects_stay_on_official_https_image_hosts(self):
        for url in ("http://p3-novel.byteimg.com/image", "https://byteimg.com.evil.test/x",
                    "https://localhost/x", "file:///C:/private", "https://user:pass@p3.byteimg.com/x"):
            with self.subTest(url=url), self.assertRaises(DownloadError):
                fetch_cover_jpeg(url)
            with self.subTest(redirect=url), self.assertRaises(DownloadError):
                _CoverRedirect().redirect_request(None, None, 302, "", {}, url)

    def test_cancel_before_start_leaves_no_folder(self):
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(DownloadCancelled):
            prepare_series_folder(series(), self.base, cancel)
        self.assertEqual(list(self.base.iterdir()), [])

    def test_known_authors_actors_are_written_unknown_fields_omitted(self):
        text = format_description(series(metadata={"author": "作者甲", "actors": ["演员乙", "演员丙"]}))
        self.assertIn("作者：作者甲", text)
        self.assertIn("演员：演员乙 / 演员丙", text)
        self.assertNotIn("上线时间", text)
        self.assertNotIn("备案号", text)

    def test_missing_download_can_reuse_exact_renamed_movie_folder(self):
        folder = self.base / "001 renamed movie"
        folder.mkdir()
        (folder / "cover.jpg").write_bytes(b"existing cover")
        (folder / "简介.txt").write_text("existing description", encoding="utf-8")
        (folder / "01.mp4").write_bytes(b"existing video")
        with patch("hongguo_download_assets.fetch_cover_jpeg") as fetch:
            result = prepare_series_folder(series(), self.base, target_folder=folder)
        fetch.assert_not_called()
        self.assertEqual(result, folder.resolve())
        self.assertEqual((folder / "01.mp4").read_bytes(), b"existing video")
        self.assertFalse((self.base / series().title).exists())

    def test_channel_named_folder_keeps_source_metadata_and_exact_missing_target(self):
        from hongguo_missing import plan_missing_episodes
        from hongguo_watch import _metadata
        model = series(title="云端仙途第二季", episode_count=3)
        folder = self.base / "803.2 云端仙途第二季 - Cáo riêng"
        with patch("hongguo_download_assets.fetch_cover_jpeg", return_value=image_bytes()):
            result = prepare_series_folder(model, self.base, allocated_folder=folder)
        self.assertEqual(result, folder.resolve())
        metadata = _metadata(folder / "简介.txt")
        self.assertEqual(metadata["title"], model.title)
        self.assertEqual(metadata["episode_count"], 3)
        self.assertNotIn("Cáo", (folder / "简介.txt").read_text(encoding="utf-8"))
        (folder / "01.mp4").write_bytes(b"existing complete episode fixture")
        original = (folder / "01.mp4").read_bytes()
        plan = plan_missing_episodes(model, folder, library_root=self.base)
        self.assertEqual(plan["numbers"], [2, 3])
        self.assertEqual(plan["target_folder"], str(folder.resolve()))
        self.assertFalse(cleanup_completed(folder, [])["errors"])
        with patch("hongguo_download_assets.fetch_cover_jpeg") as fetch:
            self.assertEqual(prepare_series_folder(model, self.base, allocated_folder=folder), folder.resolve())
            self.assertEqual(prepare_series_folder(model, self.base, target_folder=plan["target_folder"]), folder.resolve())
            fetch.assert_not_called()
        self.assertEqual((folder / "01.mp4").read_bytes(), original)
        self.assertFalse((self.base / model.title).exists())

    def test_explicit_target_must_exist_under_exact_parent(self):
        folder = self.base / "missing"
        with self.assertRaises(DownloadError):
            prepare_series_folder(series(), self.base, target_folder=folder)
        folder.mkdir()
        with self.assertRaises(DownloadError):
            prepare_series_folder(series(), self.base / "different", target_folder=folder)


if __name__ == "__main__":
    unittest.main()
