import json
from pathlib import Path
import time
import unittest
from unittest.mock import patch

from hongguo_search import BrowserSearch, SearchError, _CDP, _read_debug_port, find_browser, parse_search_payload, search_query
from hongguo_watch import normalize_title, parse_title


def row(title="基因猎食者：觉醒第四季", identifier="1234567890123456789", **extra):
    return {"doc_type": 23, "video_data": {
        "series_id": identifier, "series_title": title, "episode_cnt": 149,
        "genre": "205", "series_cover": "https://example.com/cover.jpg",
        "series_intro": "简介", "category_list": [{"name": "玄幻"}], **extra}}


def payload(rows=None, page=1, more=False):
    return {"searchList": rows if rows is not None else [row()], "pageNum": page, "hasMore": more}


class PayloadTests(unittest.TestCase):
    def test_explicit_comic_badge_and_requested_types(self):
        result = parse_search_payload(payload(), ["comic-drama", "ai-drama"])
        self.assertEqual(result["movies"][0]["content_type"], "comic-drama")
        self.assertEqual(result["movies"][0]["type_evidence"], "search-label:漫剧")
        self.assertEqual(result["movies"][0]["episode_count"], 149)
        self.assertEqual(parse_search_payload(payload(), ["ai-drama"])["movies"], [])

    def test_generic_short_drama_cannot_be_assumed_real_or_ai(self):
        result = parse_search_payload(payload([row(genre="203")]), ["real-drama", "ai-drama"])
        self.assertEqual(result["movies"], [])
        self.assertIn("Chưa xác định", result["warning"])
        known = parse_search_payload(payload([row(genre="203")]), ["ai-drama"],
                                     known_content_types={"1234567890123456789": "ai-drama"})
        self.assertEqual(known["movies"][0]["type_evidence"], "category-id")

    def test_explicit_labels_are_accepted(self):
        data = payload([row(genre="203", category_list=[{"name": "AI剧"}])])
        self.assertEqual(parse_search_payload(data, ["ai-drama"])["movies"][0]["content_type"], "ai-drama")

    def test_untrusted_record_shapes_are_skipped(self):
        malformed = [row(identifier="javascript:alert(1)"), row(identifier="1&other=2"),
                     row(identifier="１２３"), row(episode_cnt=True), row(episode_cnt=-1),
                     row(episode_cnt=0), row(episode_cnt="149"), row(series_title=[]),
                     row(series_cover="javascript:alert(1)"), row(series_cover="https://["), row(series_intro={})]
        for item in malformed:
            with self.subTest(item=item):
                result = parse_search_payload(payload([item]), ["comic-drama"])
                self.assertEqual(result["movies"], [])
                self.assertTrue(result["warning"])

    def test_actors_and_duplicate_ids_are_not_movies_twice(self):
        result = parse_search_payload(payload([{"doc_type": 46}, None, row(), row()]), ["comic-drama"])
        self.assertEqual(len(result["movies"]), 1)

    def test_invalid_first_duplicate_does_not_hide_a_later_verified_record(self):
        result = parse_search_payload(payload([row(genre="203"), row(genre="205")]), ["comic-drama"])
        self.assertEqual(len(result["movies"]), 1)
        self.assertEqual(result["movies"][0]["type_evidence"], "search-label:漫剧")

    def test_unrelated_recommendations_do_not_add_format_warnings(self):
        result = parse_search_payload(payload([row(), row("另一个完全无关的故事", "2", genre="203")]),
                                      ["comic-drama"], expected_family_key=normalize_title("基因猎食者：觉醒"))
        self.assertEqual(len(result["movies"]), 1)
        self.assertEqual(len(result["raw_titles"]), 2)
        self.assertEqual(result["warning"], "")

    def test_upstream_error_is_different_from_valid_empty_search(self):
        for invalid in [{"code": "upstream_unavailable"}, None, payload(page=True), payload(more="yes")]:
            with self.assertRaises(SearchError):
                parse_search_payload(invalid, ["comic-drama"])
        self.assertEqual(parse_search_payload(payload([]), ["comic-drama"])["movies"], [])

    def test_invalid_requested_types_have_clear_error(self):
        for invalid in [[], "comic-drama", [None], [[]], ["unrecognized"]]:
            with self.assertRaises(ValueError):
                parse_search_payload(payload(), invalid)


class QueryTests(unittest.TestCase):
    def test_port_waits_for_readable_complete_valid_chrome_file(self):
        reads = [FileNotFoundError(), PermissionError(), "", "12345", "0\n/devtools/browser/id",
                 "65536\n/devtools/browser/id", "12345\nhttps://example.com", "12345\n/devtools/browser/abcd-1234"]
        with patch.object(Path, "read_text", side_effect=reads) as read, patch("hongguo_search.time.sleep"):
            self.assertEqual(_read_debug_port(Path("owned-profile"), time.monotonic() + 1), 12345)
        self.assertEqual(read.call_count, len(reads))

    def test_port_readiness_cannot_exceed_deadline(self):
        with patch("hongguo_search.time.monotonic", return_value=10), self.assertRaises(SearchError):
            _read_debug_port(Path("owned-profile"), 9)

    def test_readable_explicit_season_is_removed(self):
        self.assertEqual(search_query(parse_title("基因猎食者：觉醒【第四季】")), "基因猎食者:觉醒")
        self.assertEqual(search_query(parse_title("凡人修仙：我靠小树苗逆仙途第九季")), "凡人修仙:我靠小树苗逆仙途")
        self.assertEqual(search_query(parse_title("我转生成了毒液第3季！")), "我转生成了毒液")

    def test_trailing_digit_requires_established_local_family(self):
        title = "觉醒伪神：神明弃我我自为神7"
        self.assertEqual(search_query(parse_title(title)), title.replace("：", ":"))
        local = {**parse_title(title), "season": 7, "base_title": normalize_title(title[:-1])}
        self.assertEqual(search_query(local), title[:-1].replace("：", ":"))
        self.assertEqual(search_query(parse_title("3D系统2024之末日生存")), "3D系统2024之末日生存")

    def test_browser_not_installed_has_useful_error(self):
        with patch.dict("os.environ", {}, clear=True), self.assertRaisesRegex(SearchError, "Chrome"):
            find_browser()


class FakeSocket:
    def __init__(self, messages):
        self.messages = list(messages)
        self.sent = []

    def send(self, data):
        self.sent.append(json.loads(data))

    def recv(self, timeout):
        if not self.messages:
            raise TimeoutError("no data")
        return json.dumps(self.messages.pop(0))


class CDPTests(unittest.TestCase):
    def test_commands_keep_interleaved_network_events_and_route_ids(self):
        sock = FakeSocket([{"method": "Network.responseReceived", "params": {"requestId": "req"}},
                           {"id": 1, "result": {"body": "one"}}, {"id": 2, "result": {"body": "two"}}])
        cdp = _CDP(sock)
        first = cdp.send("Network.getResponseBody", {"requestId": "req"})
        result = cdp.command("Page.enable", {}, time.monotonic() + 1)
        self.assertEqual(result["body"], "two")
        self.assertEqual(cdp.responses[first]["result"]["body"], "one")
        self.assertEqual(cdp.event(time.monotonic() + 1)["params"]["requestId"], "req")

    def test_cdp_errors_do_not_turn_into_empty_results(self):
        cdp = _CDP(FakeSocket([{"id": 1, "error": {"message": "Target closed"}}]))
        with self.assertRaisesRegex(SearchError, "Target closed"):
            cdp.command("Page.navigate", {}, time.monotonic() + 1)


class SearchTests(unittest.TestCase):
    def browser(self):
        browser = BrowserSearch(Path.cwd())
        browser.start = lambda: None
        browser.close = lambda: None
        return browser

    def test_mixed_short_page_does_not_hide_a_later_exact_season(self):
        browser = self.browser()
        pages = [payload([row(), row("另一个完全无关的故事", "2")], more=True),
                 payload([row("基因猎食者：觉醒第五季", "5")], page=2)]
        with patch.object(browser, "_page", side_effect=pages) as read:
            result = browser.search("基因猎食者：觉醒", ["comic-drama"], expected_family_key=normalize_title("基因猎食者：觉醒"))
        self.assertEqual(read.call_count, 2)
        self.assertEqual({movie["series_id"] for movie in result["movies"]}, {"1234567890123456789", "5"})
        self.assertFalse(result["has_more"])
        self.assertEqual(result["warning"], "")

    def test_more_pages_are_bounded_even_when_every_page_is_short(self):
        browser = self.browser()
        pages = [payload([row(f"基因猎食者：觉醒第{n}季", str(n))], page=n, more=True) for n in range(1, 4)]
        with patch.object(browser, "_page", side_effect=pages) as read:
            result = browser.search("基因猎食者：觉醒", ["comic-drama"], expected_family_key=normalize_title("基因猎食者：觉醒"))
        self.assertEqual(read.call_count, 3)
        self.assertEqual(result["pages_checked"], 3)
        self.assertEqual(len(result["movies"]), 3)
        self.assertTrue(result["has_more"])
        self.assertIn("giới hạn 3", result["coverage_reason"])
        self.assertIn("chưa thể khẳng định", result["warning"])
        self.assertFalse(result["source_error"])

    def test_page_without_family_titles_ends_search_as_complete(self):
        browser = self.browser()
        pages = [payload([row("基因猎食者：觉醒第2季", "2")], more=True),
                 payload([row("另一个完全无关的故事", "9")], page=2, more=True)]
        with patch.object(browser, "_page", side_effect=pages) as read:
            result = browser.search("基因猎食者：觉醒", ["comic-drama"], expected_family_key=normalize_title("基因猎食者：觉醒"))
        self.assertEqual(read.call_count, 2)
        self.assertEqual(result["pages_checked"], 2)
        self.assertEqual({movie["series_id"] for movie in result["movies"]}, {"2"})
        self.assertFalse(result["has_more"])
        self.assertEqual(result["coverage_reason"], "")
        self.assertEqual(result["warning"], "")

    def test_full_exact_page_can_find_seasons_on_next_page(self):
        browser = self.browser()
        full = [row(f"基因猎食者：觉醒第{number}季", str(number)) for number in range(1, 11)]
        with patch.object(browser, "_page", side_effect=[payload(full, more=True), payload([row("基因猎食者：觉醒第11季", "11")], page=2)]) as read:
            result = browser.search("基因猎食者：觉醒", ["comic-drama"], expected_family_key=normalize_title("基因猎食者：觉醒"))
        self.assertEqual(read.call_count, 2)
        self.assertEqual(len(result["movies"]), 11)
        self.assertFalse(result["has_more"])

    def test_first_page_source_error_raises_but_later_error_preserves_partial(self):
        browser = self.browser()
        with patch.object(browser, "_page", return_value={"code": "upstream_unavailable"}), self.assertRaises(SearchError):
            browser.search("基因猎食者", ["comic-drama"])
        full = [row(f"基因猎食者：觉醒第{number}季", str(number)) for number in range(1, 11)]
        with patch.object(browser, "_page", side_effect=[payload(full, more=True), TimeoutError("source timeout")]):
            result = browser.search("基因猎食者：觉醒", ["comic-drama"], expected_family_key=normalize_title("基因猎食者：觉醒"))
        self.assertEqual(len(result["movies"]), 10)
        self.assertTrue(result["has_more"])
        self.assertIn("Chỉ lấy được một phần", result["warning"])
        self.assertEqual(result["source_error"], "source timeout")

    def test_known_map_is_passed_and_valid_empty_is_success(self):
        browser = self.browser()
        with patch.object(browser, "_page", return_value=payload([row(genre="203")])):
            result = browser.search("基因猎食者", ["ai-drama"], known_type_map={"1234567890123456789": "ai-drama"})
        self.assertEqual(result["movies"][0]["content_type"], "ai-drama")
        with patch.object(browser, "_page", return_value=payload([])):
            self.assertEqual(browser.search("基因猎食者", ["ai-drama"])["movies"], [])

    def test_wrong_returned_page_fails(self):
        browser = self.browser()
        with patch.object(browser, "_page", return_value=payload(page=2)), self.assertRaises(SearchError):
            browser.search("基因猎食者", ["comic-drama"])


if __name__ == "__main__":
    unittest.main()
