from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from hongguo_monitor import MovieStore, genres_match
from hongguo_rank import RankError, fetch_ranking, parse_count, parse_player_size, parse_rank_page
import hongguo_windows as windows


def setUpModule():
    # Refreshes check screen orientation; tests never reach the network.
    patcher = patch("hongguo_rank.fetch_player_size", return_value=(640, 360))
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


def item_html(series_id, title, heat="6897万", stats=("评分9.2", "70.2万收藏", "159.7万点赞"), tags=("玄幻", "205", "异界")):
    lis = "".join(f"<li class='x'>{value}</li>" for value in stats)
    spans = "".join(f"<span>{tag}</span><svg><use href='#d'></use></svg>" for tag in tags)
    return (f'<a><picture><img class="c" src="https://p6.example/{series_id}.image" alt="{title}封面" width="160"/></picture>'
            f'<span><span>9</span></span></a><div><div><a href="/detail?series_id={series_id}">'
            f'<h2 id="rank-title-{series_id}" class="t">{title}</h2></a><p><span><svg></svg>{heat}热度</span></p></div>'
            f'<ul class="u" aria-label="作品互动数据">{lis}</ul><p class="g">{spans}</p><p>简介</p></div>')


def page_html(items, pages=1, path="hot-comic-drama", updated="10月28日已更新 · 基于红果内观看"):
    links = "".join(f'<a href="/rank/{path}?page={number}">{number}</a>' for number in range(2, pages + 1))
    router = json.dumps({"loaderData": {"rank_layout": None, "rank_hot/page": {"updatedText": updated}}}, ensure_ascii=False)
    return f"<html><body>{''.join(items)}{links}<script>window._ROUTER_DATA = {router};</script></body></html>"


def ranked(series_id, title, heat, tags=("玄幻", "异界"), new=False, position=1):
    return {"series_id": series_id, "title": title, "content_type": "comic-drama", "position": position,
            "heat": heat, "score": 9.0, "collects": 1000, "likes": 2000, "is_new_badge": new,
            "tags": list(tags), "cover_url": "", "url": ""}


class ParserTests(unittest.TestCase):
    def test_counts_use_chinese_units(self):
        self.assertEqual(parse_count("8686万"), 86_860_000)
        self.assertEqual(parse_count("1.2亿"), 120_000_000)
        self.assertEqual(parse_count("360.1万"), 3_601_000)
        self.assertEqual(parse_count("512"), 512)
        with self.assertRaises(RankError):
            parse_count("很多")

    def test_page_entries_stats_tags_badge_and_cover(self):
        parsed = parse_rank_page(page_html([
            item_html("101", "和离后我带女儿横扫魔域", stats=("评分9.0", "360.1万收藏", "1172.3万点赞")),
            item_html("102", "后妈只想苟第二季", stats=("新剧", "评分9.2", "70.2万收藏", "159.7万点赞"), tags=("恋爱",)),
        ], pages=5), "comic-drama")
        first, second = parsed["items"]
        self.assertEqual((first["series_id"], first["position"], first["heat"]), ("101", 1, 68_970_000))
        self.assertEqual((first["score"], first["collects"], first["likes"]), (9.0, 3_601_000, 11_723_000))
        self.assertEqual(first["tags"], ["玄幻", "异界"])  # numeric format ids are dropped
        self.assertFalse(first["is_new_badge"])
        self.assertTrue(second["is_new_badge"])
        self.assertEqual(second["position"], 2)
        self.assertEqual(first["cover_url"], "https://p6.example/101.image")
        self.assertEqual(parsed["last_page"], 5)
        self.assertTrue(parsed["updated_text"].startswith("10月28日已更新"))

    def test_stray_characters_in_the_stats_label_are_tolerated(self):
        # Seen on the AI list, 01/11: one entry's label read "作品互动数\x00\x00据".
        html = item_html("103", "带娃摆摊").replace('aria-label="作品互动数据"', 'aria-label="作品互动数\x00\x00据"')
        html = html.replace("热度", "热\x00度")
        entry = parse_rank_page(page_html([html]), "comic-drama")["items"][0]
        self.assertEqual((entry["score"], entry["likes"]), (9.2, 1_597_000))

    def test_spaced_units_are_accepted(self):
        parsed = parse_rank_page(page_html([item_html("101", "新娘", heat="5265 万", stats=("评分8.0", "12.4 万收藏", "34万点赞"))]),
                                 "ai-drama")
        self.assertEqual((parsed["items"][0]["heat"], parsed["items"][0]["collects"]), (52_650_000, 124_000))

    def test_control_characters_are_removed_from_titles(self):
        parsed = parse_rank_page(page_html([item_html("101", "假世子靠\x00\x00科举")]), "comic-drama")
        self.assertEqual(parsed["items"][0]["title"], "假世子靠科举")
        self.assertEqual(parsed["items"][0]["cover_url"], "https://p6.example/101.image")

    def test_structure_change_raises_instead_of_guessing(self):
        broken = item_html("101", "某剧").replace("热度", "人气")
        with self.assertRaises(RankError):
            parse_rank_page(page_html([broken]), "comic-drama")

    def test_fetch_reads_all_pages_and_retries_a_partial_page_once(self):
        pages = {
            "https://hongguoduanju.com/rank/hot-comic-drama": [page_html([item_html("1", "甲")], pages=2)],
            "https://hongguoduanju.com/rank/hot-comic-drama?page=2": [
                page_html([item_html("2", "乙").replace("热度", "")]), page_html([item_html("2", "乙")])],
        }
        result = fetch_ranking("comic-drama", fetch=lambda url: pages[url].pop(0))
        self.assertEqual([(item["series_id"], item["position"]) for item in result["items"]], [("1", 1), ("2", 2)])

    def test_fetch_fails_when_the_first_page_is_missing(self):
        with self.assertRaises(RankError):
            fetch_ranking("ai-drama", fetch=lambda url: None)


class StoreRankTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = MovieStore(Path(self.temp.name))
        self.store.save_rank_genres(["玄幻", "异界"])

    def refresh(self, comic, ai=(), day="2026-10-27", dates=None):
        lists = {"comic-drama": comic if isinstance(comic, Exception) else list(comic), "ai-drama": list(ai)}

        def fetch(content_type):
            if isinstance(lists[content_type], Exception):
                raise lists[content_type]
            return {"items": lists[content_type], "updated_text": "已更新"}
        with patch("hongguo_monitor.datetime") as clock:
            from datetime import datetime as real
            clock.now.return_value = real.fromisoformat(day + "T09:00:00+07:00")
            clock.fromisoformat = real.fromisoformat
            return self.store.refresh_rankings(fetch_ranking=fetch, fetch_date=lambda series_id: (dates or {}).get(series_id))

    def test_first_reading_is_silent_then_new_genre_entries_notify(self):
        self.refresh([ranked("1", "旧剧", 100)])
        self.assertEqual(self.store.pending_notifications(), [])
        status = self.refresh([ranked("1", "旧剧", 150), ranked("2", "新玄幻", 90, position=2),
                               ranked("3", "都市恋爱", 80, tags=("都市",), position=3)], day="2026-10-28")
        self.assertEqual(status["new_entries"], 1)
        pending = self.store.pending_notifications()
        self.assertEqual([(item["kind"], item["series_id"], item["heat"]) for item in pending], [("hot_rank", "2", 90)])
        self.store.mark_notified([pending[0]["notification_key"]])
        self.assertEqual(self.store.pending_notifications(), [])

    def test_portrait_titles_are_not_alerted(self):
        self.refresh([ranked("1", "旧剧", 100)])
        with patch("hongguo_rank.fetch_player_size", side_effect=lambda series_id: (360, 640) if series_id == "2" else (640, 360)):
            self.refresh([ranked("1", "旧剧", 150), ranked("2", "竖屏玄幻", 90, position=2),
                          ranked("3", "横屏玄幻", 80, position=3)], day="2026-10-28")
        self.assertEqual([item["series_id"] for item in self.store.pending_notifications()], ["3"])

    def test_list_reports_change_since_previous_day_and_filters(self):
        self.refresh([ranked("1", "旧剧", 100, position=1), ranked("2", "掉榜剧", 50, position=2)])
        self.refresh([ranked("2", "掉榜剧", 80, position=1), ranked("1", "旧剧", 70, position=2),
                      ranked("3", "都市恋爱", 60, tags=("都市",), position=3)], day="2026-10-28")
        rows = {row["series_id"]: row for row in self.store.list_rankings()}
        self.assertEqual((rows["2"]["heat_change"], rows["2"]["position_change"]), (30, 1))
        self.assertEqual((rows["1"]["heat_change"], rows["1"]["position_change"]), (-30, -1))
        self.assertTrue(rows["3"]["new_in_rank"])
        self.assertEqual({row["series_id"] for row in self.store.list_rankings(only_mine=True)}, {"1", "2"})
        self.assertEqual([row["series_id"] for row in self.store.list_rankings(query="都市")], ["3"])

    def test_same_day_refresh_replaces_that_days_numbers(self):
        self.refresh([ranked("1", "旧剧", 100)])
        self.refresh([ranked("1", "旧剧", 120)])
        rows = self.store.list_rankings()
        self.assertEqual((len(rows), rows[0]["heat"], rows[0]["heat_change"]), (1, 120, None))

    def test_recent_flag_uses_badge_or_source_date_and_local_library(self):
        recent = datetime_iso(days_ago=3)
        old = datetime_iso(days_ago=90)
        self.refresh([ranked("1", "近期剧", 10), ranked("2", "老剧第二季", 20, position=2),
                      ranked("3", "徽章剧", 30, new=True, position=3)], dates={"1": recent, "2": old})
        with closing(sqlite3.connect(self.store.db_path)) as db, db:
            db.execute("INSERT INTO meta(key,value) VALUES ('watch_entries',?)",
                       (json.dumps([{"base_title": "老剧"}], ensure_ascii=False),))
        rows = {row["series_id"]: row for row in self.store.list_rankings()}
        self.assertTrue(rows["1"]["is_recent"])
        self.assertFalse(rows["2"]["is_recent"])
        self.assertTrue(rows["3"]["is_recent"])
        self.assertTrue(rows["2"]["on_local"])
        self.assertEqual({row["series_id"] for row in self.store.list_rankings(only_new=True)}, {"1", "3"})

    def test_release_date_bounds_use_local_day_and_hide_undated(self):
        from datetime import date
        self.refresh([ranked("1", "早", 10), ranked("2", "中", 20, position=2), ranked("3", "晚", 30, position=3),
                      ranked("4", "无日期", 40, position=4)],
                     # Midday UTC stays on the same calendar day in any nearby local zone.
                     dates={"1": "2026-10-20T10:00:00+00:00", "2": "2026-10-26T10:00:00+00:00",
                            "3": "2026-10-27T10:00:00+00:00"})

        def ids(**bounds):
            return [row["series_id"] for row in self.store.list_rankings(**bounds)]
        self.assertEqual(ids(), ["1", "2", "3", "4"])
        self.assertEqual(ids(visible_from=date(2026, 10, 26)), ["2", "3"])
        self.assertEqual(ids(visible_from=date(2026, 10, 21), visible_to=date(2026, 10, 26)), ["2"])
        self.assertEqual(ids(visible_to=date(2026, 10, 20)), ["1"])

    def test_failed_list_keeps_previous_snapshot_and_reports_warning(self):
        self.refresh([ranked("1", "旧剧", 100)])
        status = self.refresh(RankError("HTTP 502"), day="2026-10-28")
        self.assertIn("giữ số liệu lần trước", status["warnings"][0])
        self.assertEqual([row["heat"] for row in self.store.list_rankings()], [100])

    def test_default_genres_come_from_matched_local_titles(self):
        with closing(sqlite3.connect(self.store.db_path)) as db, db:
            db.execute("DELETE FROM meta WHERE key='rank_genres'")
            for number, tags in enumerate((["玄幻", "异界"], ["玄幻"], ["都市"])):
                db.execute("INSERT INTO movies(series_id,title,cover_url,intro,tags_json,episode_count,first_seen,last_seen,content_type)"
                           " VALUES (?,?,?,?,?,?,?,?,?)", (str(number), "t", "", "", json.dumps(tags), 1, "x", "x", "comic-drama"))
                db.execute("INSERT INTO watch_episode_state VALUES (?,1,1,1,'x')", (str(number),))
        self.assertEqual(self.store.rank_genres(), ["玄幻", "异界", "都市"])

    def test_excluded_genres_hide_matching_titles(self):
        self.store.save_rank_genres(["玄幻", "- 古代", "-古代", "穿越"])
        self.assertEqual(self.store.rank_genres(), ["玄幻", "-古代", "穿越"])
        self.assertTrue(genres_match(self.store.rank_genres(), ["穿越", "脑洞"]))
        self.assertFalse(genres_match(self.store.rank_genres(), ["穿越", "古代"]))
        self.assertFalse(genres_match(self.store.rank_genres(), ["都市"]))


def datetime_iso(days_ago):
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()


class ScanIsolationTests(unittest.TestCase):
    def test_catalogue_failure_still_saves_rankings(self):
        with tempfile.TemporaryDirectory() as temp:
            store = MovieStore(Path(temp))
            store.save_settings({"content_types": ["comic-drama"]})
            rankings = {"comic-drama": {"items": [ranked("1", "旧剧", 100)], "updated_text": ""},
                        "ai-drama": {"items": [], "updated_text": ""}}
            with patch("hongguo_rank.fetch_ranking", side_effect=lambda kind: rankings[kind]), \
                    patch("hongguo_monitor.fetch_source_visible_at", return_value=None), \
                    patch("hongguo_monitor.crawl_catalogue", side_effect=RuntimeError("catalogue down")):
                with self.assertRaises(RuntimeError):
                    store.scan()
            self.assertEqual([row["series_id"] for row in store.list_rankings()], ["1"])


class HotPanelTests(unittest.TestCase):
    def test_panel_lists_filters_and_reveals_notified_titles(self):
        import tkinter as tk
        from types import SimpleNamespace
        from hongguo_hot_ui import HongguoHotPanel
        with tempfile.TemporaryDirectory() as temp:
            store = MovieStore(Path(temp))
            store.save_rank_genres(["玄幻"])
            store.refresh_rankings(fetch_ranking=lambda kind: {"items": [
                ranked("1", "玄幻剧", 100), ranked("2", "都市剧", 90, tags=("都市",), position=2)] if kind == "comic-drama" else [],
                "updated_text": "10月28日已更新 · x"}, fetch_date=lambda series_id: None)
            root = tk.Tk()
            root.withdraw()
            try:
                panel = HongguoHotPanel(root, SimpleNamespace(store=store))
                self.assertEqual([panel.records[key]["series_id"] for key in panel.tree.get_children()], ["1"])
                self.assertIn("10月28日已更新", panel.status_var.get())
                self.assertTrue(panel.show_notification(["2"]))
                self.assertFalse(panel.mine_var.get())
                self.assertEqual([panel.records[key]["series_id"] for key in panel.tree.selection()], ["2"])
                panel.sort_by("heat")
                self.assertEqual([panel.records[key]["series_id"] for key in panel.tree.get_children()], ["1", "2"])
                panel.date_preset_var.set("7 ngày gần đây")
                panel.apply_date_preset()
                self.assertEqual(panel.tree.get_children(), ())
                self.assertIn("ẩn 2 phim chưa rõ ngày", panel.status_var.get())
                panel.date_from_var.set("31/02")
                panel._custom_dates()
                self.assertEqual(panel.date_preset_var.get(), "Tự chọn ngày")
                self.assertIn("Bộ lọc ngày chưa dùng được", panel.status_var.get())
            finally:
                root.destroy()


def recent_id(days_ago, number=1):
    """A series ID whose embedded creation time is ``days_ago`` days back."""
    import time
    return str((int(time.time() - days_ago * 86400) << 32) | number)


def detail_html(series_id, visible=1792944361, heat=64080965, social=True):
    info = {"rating": 9.3, "series_like_count": "1663000", "series_favorite_count": "722000",
            "rating_count": "8435", "hot_score_data": {"score": heat, "text": "x"} if heat else None}
    page = {"seriesDetail": {"series_id": series_id, "first_visible_time": str(visible)},
            "seriesSocialInfo": info if social else None}
    return f"<script>window._ROUTER_DATA = {json.dumps({'loaderData': {'detail_page': page}})};</script>"


class DetailStatsTests(unittest.TestCase):
    def test_reads_social_numbers_and_visible_time(self):
        from hongguo_rank import parse_detail_stats
        stats = parse_detail_stats(detail_html("77"), "77")
        self.assertEqual((stats["heat"], stats["likes"], stats["collects"], stats["score"], stats["rating_count"]),
                         (64080965, 1663000, 722000, 9.3, 8435))
        self.assertEqual(stats["source_visible_at"], "2026-10-25T16:06:01+00:00")
        bare = parse_detail_stats(detail_html("77", heat=None, social=False), "77")
        self.assertEqual((bare["heat"], bare["likes"], bare["score"]), (None, None, None))
        with self.assertRaises(RankError):
            parse_detail_stats(detail_html("78"), "77")

    def test_detail_rating_accepts_decimal_text_and_rejects_invalid_values(self):
        from hongguo_rank import parse_detail_stats
        def with_rating(value):
            return detail_html("77").replace('"rating": 9.3', '"rating": ' + json.dumps(value))
        for value, expected in (("8.4", 8.4), ("10.0", 10.0), ("0", None), (0, None), (None, None), ("", None)):
            with self.subTest(value=value):
                result = parse_detail_stats(with_rating(value), "77")
                self.assertEqual(result["score"], expected)
                self.assertEqual(result["likes"], 1663000)
        for value in (True, False, -1, 10.1, "-1", "10.1", "8,4", "8.4分", "NaN", "Infinity", [], {}):
            with self.subTest(value=value), self.assertRaises(RankError):
                parse_detail_stats(with_rating(value), "77")

    def test_series_id_embeds_creation_time(self):
        from datetime import datetime, timezone
        from hongguo_rank import series_created_at
        self.assertEqual(series_created_at("7700436139546512408"),
                         datetime.fromtimestamp(7700436139546512408 >> 32, timezone.utc))
        self.assertIsNone(series_created_at("1"))


class NewReleaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = MovieStore(Path(self.temp.name))
        self.store.save_rank_genres(["玄幻"])
        self.fresh, self.second, self.old, self.real = recent_id(1, 1), recent_id(3, 2), recent_id(50, 3), recent_id(1, 4)
        self.discovered = {"comic-drama": [], "ai-drama": []}
        self.discover = lambda kind, since: {"items": self.discovered[kind], "failed_pages": 0}
        with closing(sqlite3.connect(self.store.db_path)) as db, db:
            for series_id, title, tags, kind in ((self.fresh, "新玄幻", ["玄幻"], "comic-drama"),
                                                 (self.second, "AI都市", ["都市"], "ai-drama"),
                                                 (self.old, "老剧", ["玄幻"], "comic-drama"),
                                                 (self.real, "真人剧", ["玄幻"], "real-drama")):
                db.execute("INSERT INTO movies(series_id,title,cover_url,intro,tags_json,episode_count,first_seen,last_seen,content_type)"
                           " VALUES (?,?,?,?,?,?,?,?,?)", (series_id, title, "", "", json.dumps(tags), 60, "x", "x", kind))

    def refresh(self, numbers, days_ago=0):
        from datetime import datetime as real, timedelta, timezone
        fixed = real.now(timezone.utc) - timedelta(days=days_ago)
        asked = []

        def fetch(series_id):
            asked.append(series_id)
            if isinstance(numbers.get(series_id), Exception):
                raise numbers[series_id]
            visible, heat = numbers[series_id]
            return {"series_id": series_id, "source_visible_at": visible, "heat": heat, "likes": heat // 2,
                    "collects": 5, "score": 8.5, "rating_count": 10}
        with patch("hongguo_monitor.datetime") as clock:
            clock.now.side_effect = lambda tz=None: fixed if tz else fixed.astimezone()
            clock.fromisoformat = real.fromisoformat
            status = self.store.refresh_new_releases(fetch_stats=fetch, discover=self.discover)
        return status, sorted(asked)

    def test_only_recent_comic_and_ai_titles_are_read_and_changes_tracked(self):
        today = datetime_iso(days_ago=0.5)
        status, asked = self.refresh({self.fresh: (today, 100), self.second: (today, 50)}, days_ago=1)
        self.assertEqual(asked, sorted([self.fresh, self.second]))
        self.assertEqual(status["checked"], 2)
        self.refresh({self.fresh: (today, 160), self.second: RankError("HTTP 502")})
        rows = {row["series_id"]: row for row in self.store.list_new_releases()}
        self.assertEqual(set(rows), {self.fresh, self.second})
        self.assertEqual((rows[self.fresh]["heat"], rows[self.fresh]["heat_change"]), (160, 60))
        self.assertEqual((rows[self.second]["heat"], rows[self.second]["heat_change"]), (50, None))
        self.assertIn("1/2", self.store.release_status()["warnings"][0])
        self.assertEqual([row["series_id"] for row in self.store.list_new_releases(only_mine=True)], [self.fresh])
        self.assertEqual([row["series_id"] for row in self.store.list_new_releases(content_type="ai-drama")], [self.second])

    def test_titles_visible_before_the_window_are_dropped_and_skipped(self):
        from datetime import date, timedelta
        self.refresh({self.fresh: (datetime_iso(days_ago=0.5), 10), self.second: (datetime_iso(days_ago=20), 10)})
        self.assertEqual([row["series_id"] for row in self.store.list_new_releases()], [self.fresh])
        _, asked = self.refresh({self.fresh: (datetime_iso(days_ago=0.5), 12)})
        self.assertEqual(asked, [])  # just read: skipped
        _, asked = self.refresh({self.fresh: (datetime_iso(days_ago=0.5), 12)}, days_ago=-0.2)
        self.assertEqual(asked, [self.fresh])  # the older title is not read again
        self.assertEqual(self.store.list_new_releases(visible_from=date.today() + timedelta(days=1)), [])


    def test_titles_found_only_in_genre_lists_are_kept_apart_from_the_catalogue(self):
        extra = recent_id(0.5, 9)
        self.discovered["ai-drama"] = [{"series_id": extra, "title": "类别新剧", "tags": ["玄幻"], "content_type": "ai-drama",
                                        "cover_url": "", "episode_count": 70}]
        visible = datetime_iso(days_ago=0.2)
        _, asked = self.refresh({self.fresh: (visible, 1), self.second: (visible, 2), extra: (visible, 3)})
        self.assertIn(extra, asked)
        row = {row["series_id"]: row for row in self.store.list_new_releases()}[extra]
        self.assertEqual((row["title"], row["content_type"], row["episode_count"], row["heat"]), ("类别新剧", "ai-drama", 70, 3))
        self.assertNotIn(extra, {movie["series_id"] for movie in self.store.list_movies(include_all_types=True)})

    def test_old_ids_that_go_public_late_are_found_and_probed_once(self):
        # Seen on Hongguo: ID created 15/10, first visible 31/10.
        late, stale, known_old = recent_id(16, 5), recent_id(20, 6), recent_id(25, 7)
        self.discovered["comic-drama"] = [{"series_id": series_id, "title": f"迟上线{series_id[-1]}", "tags": ["玄幻"],
                                           "content_type": "comic-drama", "cover_url": "", "episode_count": 111}
                                          for series_id in (late, stale)]
        with closing(sqlite3.connect(self.store.db_path)) as db, db:
            db.execute("INSERT INTO movies(series_id,title,cover_url,intro,tags_json,episode_count,first_seen,last_seen,"
                       "content_type,source_visible_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                       (known_old, "早上线", "", "", '["玄幻"]', 60, "x", "x", "comic-drama", datetime_iso(days_ago=20)))
        today = datetime_iso(days_ago=0.2)
        numbers = {self.fresh: (today, 1), self.second: (today, 2), late: (today, 3), stale: (datetime_iso(days_ago=15), 4)}
        _, asked = self.refresh(numbers)
        self.assertEqual(asked, sorted([self.fresh, self.second, late, stale]))  # not known_old, not 50-day-old ID
        self.assertIn(late, {row["series_id"] for row in self.store.list_new_releases()})
        self.assertNotIn(stale, {row["series_id"] for row in self.store.list_new_releases()})
        _, asked = self.refresh(numbers, days_ago=-0.2)
        self.assertEqual(asked, sorted([self.fresh, self.second, late]))  # stale is not probed again

    def test_discovery_failure_is_a_warning(self):
        self.discover = lambda kind, since: (_ for _ in ()).throw(RankError("HTTP 502"))
        status, asked = self.refresh({self.fresh: (datetime_iso(days_ago=0.5), 1), self.second: (datetime_iso(days_ago=0.5), 1)})
        self.assertEqual(len(asked), 2)
        self.assertTrue(any("Chưa dò được phim mới" in warning for warning in status["warnings"]))


class ListingTests(unittest.TestCase):
    def test_discovery_reads_genre_lists_and_keeps_recent_ids(self):
        from hongguo_rank import discover_recent
        import time
        new, old = recent_id(1, 1), recent_id(60, 2)

        def listing(items, pages=1, genres=()):
            data = {"recommendList": [{"series_id": i, "series_name": f"剧{i[-1]}", "tags": ["玄幻"], "episode_cnt": 50}
                                      for i in items],
                    "pagination": {"totalPages": pages}, "categoryRoute": {"contentType": "comic-drama"},
                    "selectorList": [{"items": [{"selector_item_id": genre} for genre in genres]}]}
            return f"<script>window._ROUTER_DATA = {json.dumps({'loaderData': {'category_$': data}})};</script>"
        base = "https://hongguoduanju.com/category/comic-drama"
        pages = {base: listing([old], pages=2, genres=("fantasy",)), base + "?page=2": listing([old]),
                 base + "/fantasy": listing([], pages=2), base + "/fantasy?page=2": listing([new])}
        result = discover_recent("comic-drama", time.time() - 15 * 86400, fetch=lambda url: pages[url])
        self.assertEqual([item["series_id"] for item in result["items"]], [new])
        self.assertEqual((result["lists"], result["failed_pages"]), (2, 0))

class NewPanelTests(unittest.TestCase):
    def test_panel_defaults_to_recent_days_sorted_by_heat(self):
        import tkinter as tk
        from types import SimpleNamespace
        from hongguo_hot_ui import HongguoNewPanel
        with tempfile.TemporaryDirectory() as temp:
            store = MovieStore(Path(temp))
            store.save_rank_genres(["玄幻"])
            ids = [recent_id(1, n) for n in (1, 2, 3)]
            with closing(sqlite3.connect(store.db_path)) as db, db:
                for series_id in ids:
                    db.execute("INSERT INTO movies(series_id,title,cover_url,intro,tags_json,episode_count,first_seen,last_seen,"
                               "content_type) VALUES (?,?,?,?,?,?,?,?,?)",
                               (series_id, f"剧{series_id[-1]}", "", "", '["玄幻"]', 80, "x", "x", "comic-drama"))
            numbers = {ids[0]: (datetime_iso(days_ago=0), 10), ids[1]: (datetime_iso(days_ago=0), 30),
                       ids[2]: (datetime_iso(days_ago=6), 99)}
            store.refresh_new_releases(discover=lambda kind, since: {"items": []}, fetch_stats=lambda series_id: {
                "series_id": series_id, "source_visible_at": numbers[series_id][0], "heat": numbers[series_id][1],
                "likes": None, "collects": None, "score": None, "rating_count": None})
            root = tk.Tk()
            root.withdraw()
            try:
                panel = HongguoNewPanel(root, SimpleNamespace(store=store))
                self.assertEqual(panel.date_preset_var.get(), "Hôm qua đến nay")
                self.assertEqual([panel.records[key]["series_id"] for key in panel.tree.get_children()], [ids[1], ids[0]])
                self.assertIn("Đang hiện 2/3 phim", panel.status_var.get())
                panel.date_preset_var.set("Mọi ngày")
                panel.apply_date_preset()
                self.assertEqual(len(panel.tree.get_children()), 3)
            finally:
                root.destroy()


class SharedScanTests(unittest.TestCase):
    def test_scan_all_button_runs_the_owner_scan_and_mirrors_its_progress(self):
        import tkinter as tk
        from types import SimpleNamespace
        from hongguo_hot_ui import HongguoHotPanel, HongguoNewPanel
        with tempfile.TemporaryDirectory() as temp:
            root = tk.Tk()
            root.withdraw()
            try:
                calls = []
                owner = SimpleNamespace(store=MovieStore(Path(temp)), busy=False,
                                        status_var=tk.StringVar(root, "Sẵn sàng."), scan_now=lambda: calls.append(1))
                hot, new = HongguoHotPanel(root, owner), HongguoNewPanel(root, owner)
                new.scan_all()
                self.assertEqual(calls, [1])
                owner.busy = True
                owner.status_var.set("Đang dò Hongguo: 3/34 trang…")
                for panel in (hot, new):
                    panel._follow_shared_scan()
                    self.assertEqual(str(panel.scan_all_button["state"]), "disabled")
                    self.assertEqual(str(panel.refresh_button["state"]), "disabled")
                    self.assertIn("3/34 trang", panel.status_var.get())
                hot.scan_all()
                hot.update_now()
                self.assertEqual((calls, hot.busy), ([1], False))  # nothing starts twice
                owner.last_scan_text = "✅ Quét xong lúc 09:45. Dò xong 1962 bộ; thêm 0 bộ trên nguồn."
                owner.busy = False
                hot._follow_shared_scan()
                self.assertEqual(str(hot.scan_all_button["state"]), "normal")
                self.assertTrue(hot.status_var.get().startswith("✅ Quét xong lúc 09:45. Dò xong 1962 bộ."))
                self.assertIn("Chưa có số liệu", hot.status_var.get())  # reloaded from the store
            finally:
                root.destroy()


class DayParserTests(unittest.TestCase):
    def test_short_and_full_dates(self):
        from datetime import date
        from hongguo_hot_ui import parse_day
        today = date(2026, 10, 28)
        self.assertIsNone(parse_day("  ", today))
        self.assertEqual(parse_day("26/10", today), date(2026, 10, 26))
        self.assertEqual(parse_day("1-9-26", today), date(2026, 9, 1))
        self.assertEqual(parse_day("05.10.2026", today), date(2026, 10, 5))
        for bad in ("hôm qua", "32/10", "10"):
            with self.assertRaises(ValueError):
                parse_day(bad, today)


class NotificationTests(unittest.TestCase):
    def test_hot_rank_alert_opens_hot_view(self):
        uri = windows.notification_activation_uri([{"kind": "hot_rank", "series_id": "123"}])
        self.assertEqual(windows.parse_notification_request([uri]),
                         {"view": "hot", "event_keys": [], "series_ids": ["123"]})
        mixed = windows.notification_activation_uri([{"kind": "hot_rank", "series_id": "1"},
                                                     {"kind": "new_movie", "series_id": "2"}])
        self.assertEqual(windows.parse_notification_request([mixed])["view"], "movies")

    def test_hot_rank_preview(self):
        self.assertEqual(windows._toast_preview({"kind": "hot_rank", "title": "某剧", "heat": 68_970_000}),
                         "Lên bảng hot · 某剧 (6,897 vạn độ hot)")



def player_html(width, height):
    router = json.dumps({"loaderData": {"player_(series_id)/page": {"publicVideoSeo": {"width": width, "height": height}}}})
    return f"<html><script>window._ROUTER_DATA = {router};</script></html>"


class OrientationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = MovieStore(Path(self.temp.name))
        self.store.save_rank_genres(["玄幻"])

    def test_player_page_gives_video_size(self):
        self.assertEqual(parse_player_size(player_html(640, 360)), (640, 360))
        for bad in ("<html></html>", player_html(0, 360), player_html("640", 360)):
            with self.assertRaises(RankError):
                parse_player_size(bad)

    def test_portrait_titles_hidden_and_sizes_kept(self):
        sizes = {"1": (640, 360), "2": (360, 640)}
        calls = []

        def fetch_size(series_id):
            calls.append(series_id)
            if series_id == "3":
                raise RankError("offline")
            return sizes[series_id]
        items = [ranked("1", "横屏", 100), ranked("2", "竖屏", 90, position=2), ranked("3", "未知", 80, position=3)]
        status = self.store.refresh_rankings(fetch_ranking=lambda kind: {"items": items if kind == "comic-drama" else []},
                                             fetch_date=lambda series_id: None, fetch_size=fetch_size)
        self.assertIn("màn ngang/dọc của 1 phim", status["warnings"][-1])
        rows = {row["series_id"]: row["orientation"] for row in self.store.list_rankings()}
        self.assertEqual(rows, {"1": "landscape", "2": "portrait", "3": None})
        # Unchecked titles stay visible; portrait ones are hidden.
        self.assertEqual([row["series_id"] for row in self.store.list_rankings(only_landscape=True)], ["1", "3"])
        calls.clear()
        self.store.fill_orientations(self.store.list_rankings(), fetch_size=fetch_size)
        self.assertEqual(calls, ["3"])

    def test_genre_titles_checked_first(self):
        calls = []
        rows = [{"series_id": "9", "tags": ["都市"]}, {"series_id": "8", "tags": ["玄幻"]}]
        with patch("hongguo_monitor.MAX_ORIENTATION_LOOKUPS", 1):
            self.store.fill_orientations(rows, fetch_size=lambda series_id: calls.append(series_id) or (640, 360))
        self.assertEqual(calls, ["8"])

if __name__ == "__main__":
    unittest.main()
