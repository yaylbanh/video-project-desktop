from pathlib import Path
import tempfile
import unittest

from hongguo_watch import LocalLibrary, match_catalogue, normalize_title, parse_title, has_later_season_marker


def local(title, folder="folder", **extra):
    return {**parse_title(title), "folder_path": folder, "folder_name": title,
            "series_id": None, "episode_count": None, **extra}


def source(title, series_id="1234567890123456789", **extra):
    return {"title": title, "series_id": series_id, "episode_count": 200, **extra}


class TitleTests(unittest.TestCase):
    def test_project_prefix_is_not_a_season(self):
        result = parse_title("123.4基因猎食者：觉醒", folder=True)
        self.assertEqual(result["title"], "基因猎食者:觉醒")
        self.assertIsNone(result["season"])
        self.assertEqual(parse_title("126-2终局日记：我给自己写外挂第二季", folder=True)["season"], 2)
        self.assertEqual(parse_title("5,6. 种地师妹之青莲农宝第六季", folder=True)["season"], 6)

    def test_large_project_numbers_and_repeat_run_suffixes_are_only_folder_prefixes(self):
        for prefix in ("800.1-2", "1000.3", "123456789.123456789-1000000"):
            with self.subTest(prefix=prefix):
                result = parse_title(prefix + " 系统2024之末日生存第三季", folder=True)
                self.assertEqual(result["title"], "系统2024之末日生存第三季")
                self.assertEqual(result["season"], 3)
                self.assertEqual(result["base_title"], "系统2024之末日生存")
        self.assertIsNone(parse_title("800.1-2 基因猎食者：觉醒", folder=True)["season"])
        self.assertEqual(parse_title("123456789.2-3 English Adventure 2024", folder=True)["title"], "English Adventure 2024")
        self.assertEqual(parse_title("3D系统之我的世界", folder=True)["title"], "3D系统之我的世界")
        self.assertEqual(parse_title("1000.1 系统2024之末日生存")["title"], "1000.1 系统2024之末日生存")

    def test_unicode_punctuation_and_editorial_tags(self):
        left = parse_title("123.2 基因猎食者；觉醒（第二季） (es) _全集", folder=True)
        right = parse_title("基因猎食者：觉醒第２季")
        self.assertEqual((left["base_title"], left["season"]), (right["base_title"], right["season"]))
        self.assertEqual(normalize_title("ＡＢＣ ３Ｄ：系统"), normalize_title("abc 3D-系统"))
        self.assertEqual(parse_title("107 co dai 我在边关养战神", folder=True)["title"], "我在边关养战神")
        self.assertEqual(parse_title("3D系统之我的世界", folder=True)["title"], "3D系统之我的世界")

    def test_chinese_seasons_and_nonseason_digits(self):
        self.assertEqual(parse_title("凡人修仙：我靠小树苗逆仙途第十一季")["season"], 11)
        self.assertEqual(parse_title("凡人修仙：我靠小树苗逆仙途第一百零二季")["season"], 102)
        self.assertIsNone(parse_title("系统2024之末日生存")["season"])
        self.assertIsNone(parse_title("觉醒伪神：神明弃我我自为神7")["season"])

    def test_arabic_season_without_ordinal_matches_explicit_family(self):
        base = "我弃宗当散修你哭瞎眼有何用"
        for suffix in ("3季", "３季", "（3季）", " 3 季！"):
            with self.subTest(suffix=suffix):
                parsed = parse_title(base + suffix)
                self.assertEqual((parsed["base_title"], parsed["season"]), (normalize_title(base), 3))
        for title in ("四季恋歌", "恋爱四季", "系统2024之末日生存", "觉醒伪神7"):
            self.assertIsNone(parse_title(title)["season"])
            self.assertFalse(has_later_season_marker(title))

    def test_sequel_arc_label_filters_without_inventing_family_identity(self):
        title = "帝阙歌第二季伊月华篇"
        self.assertTrue(has_later_season_marker(title))
        self.assertIsNone(parse_title(title)["season"])
        self.assertEqual(parse_title(title)["base_title"], normalize_title(title))
        self.assertFalse(has_later_season_marker("帝阙歌第一季"))

    def test_explicit_season_followed_only_by_punctuation_still_matches_its_family(self):
        title = "我转生成了毒液第3季！"
        parsed = parse_title(title)
        self.assertEqual((parsed["base_title"], parsed["season"]), (normalize_title("我转生成了毒液"), 3))
        self.assertEqual(parsed["title"], "我转生成了毒液第3季!")
        result = match_catalogue([local(title)], [source("我转生成了毒液第四季")])
        self.assertTrue(result["families"][0]["matched"])
        self.assertEqual(result["families"][0]["local_max_season"], 3)
        for semantic_suffix in ("番外篇", "天墟圣殿", "之山河起甲"):
            self.assertIsNone(parse_title("我转生成了毒液第3季" + semantic_suffix)["season"])


class MatchTests(unittest.TestCase):
    def test_exact_season_match_and_higher_season_family(self):
        entries = [local("基因猎食者：觉醒第四季", episode_count=149)]
        result = match_catalogue(entries, [source("基因猎食者；觉醒第四季"), source("基因猎食者：觉醒第五季", "2222222222222222222")])
        self.assertEqual(len(result["confirmed"]), 1)
        self.assertEqual(result["confirmed"][0]["local_episode_count"], 149)
        self.assertEqual(result["families"][0]["local_max_season"], 4)
        self.assertEqual([movie["source_season"] for movie in result["families"][0]["source_movies"]], [4, 5])
        self.assertTrue(result["families"][0]["matched"])

    def test_higher_season_without_local_season_in_catalogue(self):
        result = match_catalogue([local("凡人修仙：我靠小树苗逆仙途第九季")],
                                 [source("凡人修仙：我靠小树苗逆仙途第十季")])
        self.assertFalse(result["confirmed"])
        self.assertTrue(result["families"][0]["matched"])
        self.assertEqual(result["families"][0]["local_max_season"], 9)
        self.assertFalse(result["unmatched"])

    def test_same_season_remakes_are_ambiguous(self):
        result = match_catalogue([local("基因猎食者：觉醒第二季")],
                                 [source("基因猎食者：觉醒第二季", "1111111111111111111"),
                                  source("基因猎食者：觉醒第二季", "2222222222222222222")])
        self.assertFalse(result["confirmed"])
        self.assertFalse(result["families"][0]["matched"])
        self.assertEqual(len(result["ambiguous"]), 1)
        self.assertEqual(len(result["unmatched"]), 1)

    def test_duplicate_unnumbered_versions_do_not_hide_unique_season_seven(self):
        base = "天赋万古无双，只手横推三千帝！"
        entries = [local(base, "season-one", episode_count=175),
                   local(base + "第七季", "season-seven-old", episode_count=533),
                   local(base + "第七季", "season-seven-current", episode_count=680)]
        movies = [source(base, "7675752785907829785", episode_count=175),
                  source(base, "7688958786349829144", episode_count=69),
                  source(base.rstrip("！"), "7691247147810819134", episode_count=100),
                  source(base + "第七季", "7693801445111385112", episode_count=1000)]
        result = match_catalogue(entries, movies)
        self.assertEqual({match["folder_path"] for match in result["confirmed"]},
                         {"season-seven-old", "season-seven-current"})
        self.assertEqual({match["series_id"] for match in result["confirmed"]}, {"7693801445111385112"})
        self.assertEqual(max(match["local_episode_count"] for match in result["confirmed"]), 680)
        self.assertEqual(result["ambiguous"][0]["local_folders"], ["season-one"])
        self.assertEqual([entry["folder_path"] for entry in result["unmatched"]], ["season-one"])
        # The result establishes the same season, not a safe remake lineage.
        self.assertFalse(result["families"][0]["matched"])

    def test_duplicate_future_season_does_not_block_current_season_match_or_become_safe(self):
        base = "天赋万古无双，只手横推三千帝！"
        result = match_catalogue([local(base + "第七季", episode_count=680)], [
            source(base + "第七季", "7693801445111385112", episode_count=1000),
            source(base + "第八季", "1111111111111111111"),
            source(base + "第八季", "2222222222222222222"),
        ])
        self.assertEqual(result["confirmed"][0]["series_id"], "7693801445111385112")
        self.assertFalse(result["families"][0]["matched"])
        self.assertFalse(result["unmatched"])
        self.assertEqual(result["ambiguous"][0]["local_folders"], [])
        self.assertEqual(set(result["ambiguous"][0]["conflicting_seasons"]), {8})

    def test_duplicate_current_season_in_other_format_still_needs_an_exact_id(self):
        title = "天赋万古无双，只手横推三千帝！第七季"
        movies = [source(title, "1111111111111111111", content_type="comic-drama"),
                  source(title, "2222222222222222222", content_type="ai-drama")]
        result = match_catalogue([local(title, "unknown-version")], movies)
        self.assertFalse(result["confirmed"])
        self.assertFalse(result["families"][0]["matched"])
        self.assertEqual(result["ambiguous"][0]["local_folders"], ["unknown-version"])
        explicit = match_catalogue([local(title, "known-version", series_id="2222222222222222222")], movies)
        self.assertEqual(explicit["confirmed"][0]["series_id"], "2222222222222222222")
        self.assertEqual(explicit["confirmed"][0]["match_kind"], "id")
        self.assertFalse(explicit["unmatched"])
        self.assertFalse(explicit["families"][0]["matched"])
        self.assertEqual(explicit["ambiguous"][0]["local_folders"], [])

    def test_same_id_repeated_in_categories_is_not_ambiguous(self):
        item = source("基因猎食者：觉醒第二季")
        result = match_catalogue([local("基因猎食者：觉醒第二季")], [item, dict(item)])
        self.assertEqual(len(result["confirmed"]), 1)
        self.assertFalse(result["ambiguous"])

    def test_exact_id_wins_even_for_short_or_renamed_title(self):
        result = match_catalogue([local("改名了", series_id="1234567890123456789")], [source("原本的长名字第二季")])
        self.assertEqual(result["confirmed"][0]["match_kind"], "id")
        self.assertFalse(result["unmatched"])

    def test_short_titles_and_unrelated_suffix_are_not_automatched(self):
        result = match_catalogue([local("一剑惊仙", "a"), local("基因猎食者：觉醒", "b")],
                                 [source("一剑惊仙"), source("基因猎食者：觉醒番外篇", "2222222222222222222")])
        self.assertFalse(result["confirmed"])
        self.assertEqual(len(result["unmatched"]), 2)

    def test_numbered_season_one_can_establish_unnumbered_local(self):
        result = match_catalogue([local("基因猎食者：觉醒")], [source("基因猎食者：觉醒第一季")])
        self.assertEqual(result["confirmed"][0]["source_season"], 1)
        self.assertEqual(result["families"][0]["local_max_season"], 1)

    def test_plain_numeric_suffix_requires_exact_family_evidence(self):
        result = match_catalogue([local("觉醒伪神：神明弃我我自为神第六季")],
                                 [source("觉醒伪神：神明弃我我自为神7"), source("觉醒伪神：神明弃我我自为神2024", "2222222222222222222")])
        family = result["families"][0]
        self.assertEqual([movie["source_season"] for movie in family["source_movies"]], [7])
        self.assertEqual(family["local_max_season"], 6)
        unknown = match_catalogue([local("觉醒伪神：神明弃我我自为神7")], [source("觉醒伪神：神明弃我我自为神7")])
        self.assertIsNone(unknown["confirmed"][0]["source_season"])
        self.assertEqual(unknown["families"][0]["local_max_season"], 0)


class LibraryTests(unittest.TestCase):
    def test_channel_suffix_does_not_change_metadata_title_or_season_matching(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            title = "凡人修仙：云端仙途第二季"
            sid = "7999999999999999901"
            folder = root / ("803.2-2 " + title + " - Cáo riêng")
            folder.mkdir()
            (folder / "简介.txt").write_text(f"剧名：{title}\n总集数：3\n剧集ID：{sid}\n简介：\n真实简介。", encoding="utf-8")
            entry = LocalLibrary(root).snapshot()[0]
            self.assertEqual(entry["title"], parse_title(title)["title"])
            self.assertEqual(entry["season"], 2)
            self.assertEqual(entry["folder_name"], folder.name)
            self.assertEqual(entry["series_id"], sid)
            result = match_catalogue([entry], [source(title, sid),
                source("凡人修仙：云端仙途第三季", "7999999999999999902")])
            self.assertEqual(result["confirmed"][0]["folder_path"], str(folder.resolve()))
            self.assertTrue(result["families"][0]["matched"])
            self.assertEqual(result["families"][0]["local_max_season"], 2)
            # A bare custom suffix has no provenance; never strip arbitrary
            # title text and claim a season based on a naming guess alone.
            bare = parse_title("803.2 真实电影 - Cáo", folder=True)
            self.assertEqual(bare["title"], "真实电影 - Cáo")

    def test_trusted_metadata_not_video_count_and_bounded_nested_lookup(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "123.4 基因猎食者：觉醒第四季"
            first.mkdir()
            (first / "简介.txt").write_text("剧名：基因猎食者：觉醒第四季\n总集数：149\n作者：可乐动漫\n上线时间：2026-08-07 19:06\n简介：\n作者9999999999999999999", encoding="utf-8")
            second = root / "150.1爹娘双尊我躺赢"
            nested = second / "su 150.1"
            nested.mkdir(parents=True)
            (nested / "简介.txt").write_text("剧名：爹娘双尊我躺赢\n总集数：112\nseries_id：1234567890123456789\n简介：正文", encoding="utf-8")
            third = root / "200.1无敌领域一厘米"
            third.mkdir()
            for index in range(3):
                (third / f"{index}.mp4").touch()
            (root / "92").mkdir()
            result = LocalLibrary(root).snapshot()
            self.assertEqual(len(result), 3)
            indexed = {entry["folder_name"]: entry for entry in result}
            self.assertEqual(indexed[first.name]["episode_count"], 149)
            self.assertIsNone(indexed[first.name]["series_id"])
            self.assertEqual(indexed[second.name]["series_id"], "1234567890123456789")
            self.assertEqual(indexed[second.name]["episode_count"], 112)
            self.assertIsNone(indexed[third.name]["episode_count"])
            self.assertIsNone(indexed[third.name]["season"])

    def test_unrelated_nested_metadata_is_ignored(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder = root / "123.4 基因猎食者：觉醒第四季"
            nested = folder / "unrelated"
            nested.mkdir(parents=True)
            (nested / "简介.txt").write_text("剧名：完全不同的另外一个故事\n总集数：500", encoding="utf-8")
            entry = LocalLibrary(root).snapshot()[0]
            self.assertEqual(entry["season"], 4)
            self.assertIsNone(entry["episode_count"])


if __name__ == "__main__":
    unittest.main()
