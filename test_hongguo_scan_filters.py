import unittest

from hongguo_scan_filters import matches_scan_filters


class ScanFilterTests(unittest.TestCase):
    def test_hidden_atomic_tag_rejects_even_an_incomplete_preview(self):
        self.assertFalse(matches_scan_filters({"tags": ["玄幻/爱情"]}, excluded_genres=["爱情"]))
        self.assertTrue(matches_scan_filters({"tags": ["都市爱情"]}, excluded_genres=["爱情"]))

    def test_missing_preview_genre_and_save_count_need_detail_verification(self):
        card = {"title": "甲", "tags": ["玄幻"], "collects": None}
        self.assertTrue(matches_scan_filters(card, genre="仙侠", over_100_collects=True))
        self.assertFalse(matches_scan_filters(card, genre="仙侠", over_100_collects=True, complete=True))
        card.update(tags=["仙侠"], collects=101)
        self.assertTrue(matches_scan_filters(card, genre="仙侠", over_100_collects=True, complete=True))

    def test_current_known_counts_reject_before_detail_lookup(self):
        self.assertFalse(matches_scan_filters({"episode_count": 80}, over_80_episodes=True))
        self.assertTrue(matches_scan_filters({"episode_count": 81}, over_80_episodes=True))
        self.assertFalse(matches_scan_filters({"collects": 100}, over_100_collects=True))
        self.assertTrue(matches_scan_filters({"collects": 101}, over_100_collects=True))

    def test_full_records_match_title_genre_and_vietnamese_alias(self):
        item = {"title": "仙途第二季", "tags": ["修仙"], "collects": 200}
        self.assertTrue(matches_scan_filters(item, query="第二季", complete=True))
        self.assertTrue(matches_scan_filters(item, query="tu tien", complete=True))
        self.assertFalse(matches_scan_filters(item, query="不存在", complete=True))
        self.assertFalse(matches_scan_filters(item, genre="爱情", complete=True))
        self.assertTrue(matches_scan_filters(item, query="仙途%季", complete=True))


if __name__ == "__main__":
    unittest.main()
