import copy
import unittest

from hongguo_seasons import collect_seasons


def movie(season, series_id=None, title=None, **extra):
    return {"series_id": series_id or str(season),
            "title": title or f"全班修仙归来，你们元婴我大乘第{season}季",
            "content_type": "comic-drama", "episode_count": 100, **extra}


class SeasonChoicesTests(unittest.TestCase):
    def test_only_real_seasons_no_range_expansion(self):
        rows = collect_seasons(movie(9), [movie(7), movie(9)])
        self.assertEqual([row["season"] for row in rows], [7, 9])
        self.assertFalse(any("selected" in row for row in rows))

    def test_exact_family_and_format(self):
        wrong_family = movie(8, "88", title="全班修仙归来，你们元婴我大乘番外第8季")
        wrong_format = movie(8, "888", content_type="real-drama")
        rows = collect_seasons(movie(9), [movie(7), movie(8), wrong_family, wrong_format])
        self.assertEqual([row["series_id"] for row in rows], ["7", "8", "9"])

    def test_unnumbered_and_plain_suffix_not_assumed_seasons(self):
        base = "全班修仙归来，你们元婴我大乘"
        rows = collect_seasons(movie(9), [movie(1, "1", title=base), movie(8, "88", title=base + "8")])
        self.assertEqual([row["season"] for row in rows], [9, None])

    def test_conflicting_ids_are_both_retained(self):
        rows = collect_seasons(movie(9), [movie(8), movie(8, "88")])
        versions = [row for row in rows if row["season"] == 8]
        self.assertEqual(len(versions), 2)
        self.assertTrue(all(row["conflict"] for row in versions))
        self.assertTrue(all(row["conflicting_ids"] == ["8", "88"] for row in versions))

    def test_duplicate_source_id_is_one_choice(self):
        rows = collect_seasons(movie(9), [movie(8), movie(8), movie(9)])
        self.assertEqual(len(rows), 2)
        self.assertFalse(any(row["conflict"] for row in rows))

    def test_local_season_not_all_local_family_folders(self):
        details = {"entries": [
            {"title": movie(7)["title"], "folder_path": r"E:\PHIM\77.7"},
            {"title": movie(8)["title"], "folder_path": r"E:\PHIM\77.8"},
        ]}
        rows = collect_seasons(movie(9, local_folders=[r"E:\PHIM\77.7", r"E:\PHIM\77.8"]),
                               [movie(7), movie(8)], details)
        self.assertEqual([row["is_local"] for row in rows], [True, True, False])
        self.assertEqual(rows[0]["local_folders"], [r"E:\PHIM\77.7"])
        self.assertEqual(rows[2]["local_folders"], [])

    def test_conflict_local_requires_exact_id(self):
        details = {"entries": [{"title": movie(8)["title"], "folder_path": "ambiguous"}],
                   "confirmed": [{"series_id": "88", "folder_path": "confirmed"}]}
        rows = collect_seasons(movie(9), [movie(8), movie(8, "88")], details)
        self.assertFalse(rows[0]["is_local"])
        self.assertEqual(rows[1]["local_folders"], ["confirmed"])

    def test_manual_id_match_with_renamed_local_title(self):
        details = {"entries": [{"title": "renamed", "series_id": "8", "folder_path": "local"}]}
        rows = collect_seasons(movie(9), [movie(8)], details)
        self.assertEqual(rows[0]["local_folders"], ["local"])

    def test_folder_project_number_is_not_season(self):
        details = {"entries": [{"folder_name": "77.8 " + movie(7)["title"], "folder_path": "local"}]}
        rows = collect_seasons(movie(9), [movie(7), movie(8)], details)
        self.assertEqual([row["is_local"] for row in rows], [True, False, False])

    def test_invalid_records_and_no_mutation(self):
        anchor = movie(9)
        catalogue = [movie(8), {"series_id": "bad", "title": movie(7)["title"]}, None]
        details = {"entries": []}
        before = copy.deepcopy((anchor, catalogue, details))
        rows = collect_seasons(anchor, catalogue, details)
        self.assertEqual(len(rows), 2)
        self.assertEqual((anchor, catalogue, details), before)
        self.assertEqual(collect_seasons({}, catalogue), [])


if __name__ == "__main__":
    unittest.main()
