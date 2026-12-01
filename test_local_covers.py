from pathlib import Path
import os
import tempfile
import unittest

from PIL import Image

from local_covers import find_local_cover, folder_display_name, render_local_thumbnail


class LocalCoversTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="local-covers-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def folder(self, name):
        folder = self.root / name
        folder.mkdir()
        return folder

    def image(self, folder, name="cover.jpg", color="red", size=(80, 100)):
        path = folder / name
        with Image.new("RGB", size, color) as image:
            image.save(path)
        return path

    def test_latest_chinese_season_keeps_project_number_in_display(self):
        older = self.folder("999.1 全班修仙归来，你们元婴我大乘第二季")
        newer = self.folder("441.3 全班修仙归来，你们元婴我大乘第三季")
        self.image(older)
        newest_cover = self.image(newer)
        self.assertEqual(find_local_cover([older, newer]), (newer, newest_cover))
        self.assertEqual(folder_display_name([older, newer]), newer.name)

    def test_project_suffix_does_not_invent_a_season(self):
        numbered = self.folder("999.9 全班修仙归来，你们元婴我大乘")
        explicit = self.folder("1 全班修仙归来，你们元婴我大乘第二季")
        self.image(numbered)
        cover = self.image(explicit)
        self.assertEqual(find_local_cover([numbered, explicit]), (explicit, cover))

    def test_image_priority_and_corrupt_cover_fallback(self):
        folder = self.folder("171.4 清冷师尊的白月光第四季")
        (folder / "cover.jpg").write_bytes(b"invalid image")
        poster = self.image(folder, "poster.png")
        preferred = self.image(folder, "folder.PNG")
        self.image(folder, "000-other.jpg")
        self.assertEqual(find_local_cover([folder]), (folder, preferred))
        preferred.unlink()
        self.assertEqual(find_local_cover([folder]), (folder, poster))

    def test_latest_empty_or_corrupt_folder_falls_back_to_older_season(self):
        older = self.folder("171.3 清冷师尊的白月光第三季")
        newer = self.folder("171.4 清冷师尊的白月光第四季")
        cover = self.image(older)
        (newer / "cover.jpg").write_bytes(b"corrupt")
        self.assertEqual(find_local_cover([newer, older]), (older, cover))
        self.assertEqual(folder_display_name([older, newer]), newer.name)

    def test_missing_latest_folder_does_not_hide_existing_older_folder(self):
        existing = self.folder("171.3 清冷师尊的白月光第三季")
        missing = self.root / "171.5 清冷师尊的白月光第五季"
        cover = self.image(existing)
        self.assertEqual(find_local_cover([missing, existing]), (existing, cover))
        self.assertEqual(folder_display_name([missing, existing]), existing.name)
        self.assertFalse(missing.exists())

    def test_missing_paths_remain_recognizable_and_empty_inputs_are_empty(self):
        lower = self.root / "171.3 第三季"
        higher = self.root / "171.5 第五季"
        self.assertEqual(folder_display_name([lower, higher]), higher.name)
        self.assertIsNone(find_local_cover([lower, higher]))
        for values in [None, [], ["", None]]:
            self.assertEqual(folder_display_name(values), "")
            self.assertIsNone(find_local_cover(values))

    def test_only_direct_folder_images_are_used_and_single_path_is_supported(self):
        folder = self.folder("1 Phim của tôi")
        nested = folder / "nested"
        nested.mkdir()
        self.image(nested)
        self.assertIsNone(find_local_cover(folder))
        direct = self.image(folder, "Ảnh bìa.webp")
        self.assertEqual(find_local_cover(str(folder)), (folder, direct))

    @unittest.skipUnless(os.name == "nt", "Windows separator normalization")
    def test_metadata_with_doubled_windows_separators_is_normalized(self):
        folder = self.folder("441.3 全班修仙归来第三季")
        cover = self.image(folder)
        doubled = str(folder).replace("\\", "\\\\")
        self.assertEqual(find_local_cover([doubled, folder]), (folder, cover))
        self.assertEqual(folder_display_name([doubled]), folder.name)

    def test_thumbnail_is_padded_without_distortion_and_source_handle_is_closed(self):
        folder = self.folder("ảnh kiểm tra")
        source = self.image(folder, "cover.png", size=(100, 50))
        thumbnail = render_local_thumbnail(source)
        self.addCleanup(thumbnail.close)
        self.assertEqual(thumbnail.size, (64, 84))
        self.assertEqual(thumbnail.mode, "RGB")
        self.assertEqual(thumbnail.getpixel((0, 0)), (255, 247, 237))
        self.assertEqual(thumbnail.getpixel((32, 42)), (255, 0, 0))
        renamed = source.with_name("renamed.png")
        source.rename(renamed)
        self.assertEqual(thumbnail.getpixel((32, 42)), (255, 0, 0))

    def test_transparent_image_is_composited_onto_padding_color(self):
        folder = self.folder("ảnh trong suốt")
        source = folder / "cover.png"
        with Image.new("RGBA", (10, 10), (255, 0, 0, 0)) as image:
            image.putpixel((5, 5), (0, 0, 255, 255))
            image.save(source)
        with render_local_thumbnail(source, (10, 10)) as thumbnail:
            self.assertEqual(thumbnail.getpixel((0, 0)), (255, 247, 237))
            self.assertEqual(thumbnail.getpixel((5, 5)), (0, 0, 255))

    def test_thumbnail_applies_exif_orientation(self):
        folder = self.folder("ảnh xoay")
        path = folder / "cover.jpg"
        with Image.new("RGB", (80, 40), "red") as image:
            exif = Image.Exif()
            exif[274] = 6
            image.save(path, exif=exif)
        with render_local_thumbnail(path, (40, 80)) as thumbnail:
            # After orientation, the portrait image fills the whole canvas.
            red = thumbnail.getpixel((1, 1))
            self.assertGreater(red[0], 240)
            self.assertLess(red[1], 15)

    def test_invalid_size_or_corrupt_render_raises_without_writing_files(self):
        folder = self.folder("invalid")
        path = folder / "cover.jpg"
        path.write_bytes(b"bad")
        with self.assertRaises(OSError):
            render_local_thumbnail(path)
        with self.assertRaises(ValueError):
            render_local_thumbnail(path, (0, 84))
        self.assertEqual(list(folder.iterdir()), [path])


if __name__ == "__main__":
    unittest.main()
