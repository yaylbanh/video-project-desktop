import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import hongguo_daily
import hongguo_hg_bridge as hg
from hongguo_daily import DailyStore


def _sid(when: datetime, low: int = 1) -> str:
    return str((int(when.timestamp()) << 32) + low)


def _item(sid: str, title: str, when: datetime, orientation: str = "horizontal", **extra) -> dict:
    item = {"series_id": sid, "title": title, "first_online_time": str(int(when.timestamp())),
            "orientation": orientation}
    item.update(extra)
    return item


def _rows(raw: list[dict], content_type: str = "comic-drama", type_sure: bool = True) -> list[dict]:
    return [row for row in (hg.normalise(x, content_type, type_sure) for x in raw) if row]


class NormaliseTests(unittest.TestCase):
    def test_counts_and_portrait_and_live(self):
        self.assertEqual(hg.parse_count("987.5万"), 9_875_000)
        self.assertEqual(hg.parse_count("1.2亿"), 120_000_000)
        self.assertEqual(hg.parse_count("1234"), 1234)
        self.assertIsNone(hg.parse_count("abc"))
        now = datetime.now(timezone.utc)
        land = hg.normalise(_item("11", "A", now, episodes="80", category="玄幻/穿越", plays="1.5万",
                                  collects="300", score="9.1", tag="新剧"), "ai-drama")
        self.assertEqual((land["width"], land["height"], land["episode_count"], land["plays"]), (16, 9, 80, 15000))
        self.assertEqual(land["tags"], ["玄幻", "穿越"])
        self.assertEqual(land["badge"], "新剧")
        self.assertEqual(hg.normalise({"series_id": "12", "title": "B", "orientation": "vertical"}, "ai-drama"),
                         {"series_id": "12", "title": "B", "portrait": True})
        self.assertIsNone(hg.normalise(_item("13", "Live", now, live=True), "ai-drama"))
        self.assertIsNone(hg.normalise({"series_id": "", "title": "x"}, "ai-drama"))


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.store = DailyStore(self.dir)

    def tearDown(self):
        self.tmp.cleanup()

    def test_stats_refresh_uses_selected_content_types_and_release_day(self):
        now = datetime.now(timezone.utc)
        today = now.astimezone().date()
        comic, ai, old = _sid(now, 1), _sid(now, 2), _sid(now - timedelta(days=2), 3)
        self.store.save_hg(_rows([_item(comic, "Comic", now),
                                  _item(old, "Old comic", now - timedelta(days=2))]))
        self.store.save_hg(_rows([_item(ai, "AI", now)], "ai-drama"))
        self.assertEqual(set(self.store.stats_refresh_ids(today, today)), {comic, ai})
        self.assertEqual(self.store.stats_refresh_ids(today, today, content_types=["comic-drama"]), [comic])
        self.assertEqual(self.store.stats_refresh_ids(today, today, content_types=["ai-drama"]), [ai])
        self.assertEqual(self.store.stats_refresh_ids(today, today, content_types=[]), [])
        self.assertEqual(self.store.stats_refresh_ids(today, today, content_types=["invalid"]), [])
        self.assertEqual(set(self.store.scan_filter_cache(today, today, content_types=["comic-drama"])), {comic})

    def test_stats_refresh_applies_metadata_filters_but_rechecks_stale_counts(self):
        now = datetime.now(timezone.utc)
        today = now.astimezone().date()
        rows = _rows([_item(_sid(now, n), title, now) for n, title in
                      ((1, "仙途第二季"), (2, "恋爱"), (3, "仙途短篇"))])
        for row, tags, episodes, saves in zip(rows, [["修仙"], ["修仙", "爱情"], ["修仙"]],
                                               [100, 120, 20], [200, 300, 50]):
            row.update(tags=tags, episode_count=episodes, collects=saves)
        self.store.save_hg(rows)
        filters = dict(content_types=["comic-drama"], query="tu tien", genre="修仙",
                       excluded_genres=["爱情"], over_80_episodes=True, over_100_collects=True)
        self.assertEqual(set(self.store.stats_refresh_ids(today, today, **filters)),
                         {rows[0]["series_id"], rows[2]["series_id"]})
        self.assertEqual(set(self.store.stats_refresh_ids(today, today)), {r["series_id"] for r in rows})
        cached = self.store.scan_filter_cache(today, today, content_types=["comic-drama"])
        self.assertEqual(set(cached[rows[1]["series_id"]]["tags"]), {"修仙", "爱情"})
        self.assertNotIn("collects", cached[rows[1]["series_id"]])

    def test_portraits_only_go_to_exclusion_and_count_as_known(self):
        now = datetime.now(timezone.utc)
        land, port = _sid(now, 1), _sid(now, 2)
        added = self.store.save_hg(_rows([_item(land, "Ngang", now), _item(port, "Doc", now, "vertical")]))
        self.assertEqual(added, 1)
        self.assertEqual([r["title"] for r in self.store.list_titles(None, None)], ["Ngang"])
        self.assertEqual(self.store.excluded_counts(), {"portrait": 1})
        self.assertEqual(self.store.known_ids(), {land, port})
        db = sqlite3.connect(self.dir / "daily.sqlite3")
        try:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM series").fetchone()[0], 1)
        finally:
            db.close()

    def test_filter_facts_expire_without_polluting_catalogue_or_extending_age(self):
        now = datetime.now(timezone.utc)
        fact = {"tags": ["爱情"], "preview_signature": "card-one", "content_type": "comic-drama",
                "visible_at": now.isoformat(), "observed_at": (now - timedelta(minutes=30)).isoformat(),
                "collects": 99, "episode_count": 10}
        expired = {**fact, "observed_at": (now - timedelta(hours=3)).isoformat()}
        future = {**fact, "observed_at": (now + timedelta(minutes=10)).isoformat()}
        self.store.cache_filter_facts({"1": fact, "2": expired, "3": future, "bad": fact})
        stored = self.store.filter_facts()
        self.assertEqual(set(stored), {"1"})
        self.assertNotIn("collects", stored["1"])
        self.assertNotIn("episode_count", stored["1"])
        self.assertEqual(stored["1"]["observed_at"], fact["observed_at"])
        self.assertEqual(self.store.known_ids(), set())
        self.assertEqual(self.store.list_titles(None, None), [])
        self.store.cache_filter_facts({"1": {**fact, "tags": ["修仙"],
                                            "observed_at": (now - timedelta(hours=1)).isoformat()}})
        self.assertEqual(self.store.filter_facts(), stored)
        self.store.set_meta("app_filter_facts", {"1": expired})
        self.assertEqual(self.store.filter_facts(), {})
        self.store.cache_filter_facts({})
        self.assertEqual(self.store.get_meta("app_filter_facts"), {})

    def test_filter_facts_bound_size_and_keep_newest_evidence(self):
        now = datetime.now(timezone.utc)
        facts = {str(n): {"tags": ["爱情"], "preview_signature": str(n), "content_type": "comic-drama",
                         "visible_at": now.isoformat(), "observed_at": (now - timedelta(minutes=n)).isoformat()}
                 for n in range(1, 5)}
        with mock.patch.object(hongguo_daily, "FILTER_FACT_LIMIT", 2):
            self.store.cache_filter_facts(facts)
            self.assertEqual(set(self.store.filter_facts()), {"1", "2"})
            self.store.cache_filter_facts({"3": {**facts["3"], "observed_at": now.isoformat(), "tags": ["修仙"]}})
            self.assertEqual(set(self.store.filter_facts()), {"1", "3"})
            self.assertEqual(self.store.filter_facts()["3"]["tags"], ["修仙"])

    def test_day_filter_types_and_typed_lists_win(self):
        now = datetime.now(timezone.utc)
        today = datetime.now().astimezone().date()
        a, b, old = _sid(now, 1), _sid(now, 2), _sid(now - timedelta(days=5), 3)
        self.store.save_hg(_rows([_item(a, "Cal", now)], "comic-drama", type_sure=False))
        self.store.save_hg(_rows([_item(a, "Cal", now)], "ai-drama"))   # the AI feed knows better
        self.store.save_hg(_rows([_item(b, "Comic", now)], "comic-drama"))
        self.store.save_hg(_rows([_item(old, "Old", now - timedelta(days=5))], "comic-drama"))
        self.store.save_hg(_rows([_item(a, "Cal", now)], "comic-drama", type_sure=False))  # does not undo it
        rows = {r["title"]: r for r in self.store.list_titles(today, today)}
        self.assertEqual(set(rows), {"Cal", "Comic"})
        self.assertEqual(rows["Cal"]["content_type"], "ai-drama")
        self.assertEqual([r["title"] for r in self.store.list_titles(today, today, ["ai-drama"])], ["Cal"])
        self.assertEqual(len(self.store.list_titles(today - timedelta(days=6), today)), 3)
        self.assertEqual([r["title"] for r in self.store.list_titles(None, None, query="Old")], ["Old"])
        self.assertEqual(dict(self.store.day_counts(7))[today], 2)

    def test_manual_exclusion_is_reversible(self):
        now = datetime.now(timezone.utc)
        sid = _sid(now)
        self.store.save_hg(_rows([_item(sid, "Không thích", now)]))
        self.assertEqual(self.store.exclude([sid]), 1)
        self.assertEqual(self.store.list_titles(None, None), [])
        self.assertEqual(len(self.store.list_titles(None, None, only_excluded=True)), 1)
        self.assertEqual(self.store.unexclude([sid]), 1)
        self.assertEqual(len(self.store.list_titles(None, None)), 1)

    def test_rankings_keep_positions_and_show_daily_moves(self):
        now = datetime.now(timezone.utc)
        a, b, c, p = (_sid(now, n) for n in (1, 2, 3, 4))
        day1 = _rows([_item(a, "A", now), _item(p, "P", now, "vertical"), _item(b, "B", now)])
        yesterday = datetime.now(timezone.utc) - timedelta(days=1)
        with mock.patch.object(hongguo_daily, "_now", return_value=yesterday.isoformat(timespec="seconds")):
            self.store.save_hg(day1)
            self.store.save_ranks({"comic_hot_play": [{"series_id": row["series_id"]} for row in day1]})
        self.assertTrue(self.store.ranks_due(["comic_hot_play"]))
        day2 = _rows([_item(b, "B", now), _item(c, "C", now), _item(a, "A", now)])
        self.store.save_hg(day2)
        self.store.save_ranks({"comic_hot_play": day2, "ai_new": []})
        self.assertFalse(self.store.ranks_due(["comic_hot_play"]))
        self.assertTrue(self.store.ranks_due(["comic_hot_play", "ai_new"]))
        rows = self.store.rank_rows("comic_hot_play")
        self.assertEqual([(r["title"], r["position"], r["rank_change"]) for r in rows],
                         [("B", 1, 2), ("C", 2, "new"), ("A", 3, -2)])
        self.assertEqual(self.store.rank_rows("ai_new"), [])

    def test_rank_badges_list_every_fresh_board_with_daily_move(self):
        now = datetime.now(timezone.utc)
        a, b, c, d = (_sid(now, n) for n in (1, 2, 3, 4))
        yesterday = now - timedelta(days=1)
        with mock.patch.object(hongguo_daily, "_now", return_value=yesterday.isoformat(timespec="seconds")):
            self.store.save_ranks({"comic_series_hot_play": [{"series_id": a}, {"series_id": c}]})
        self.store.save_ranks({"comic_series_hot_play": [{"series_id": c}, {"series_id": b}, {"series_id": a}],
                               "comic_series_new_rank": [{"series_id": a}]})
        old = now - timedelta(days=3)
        with mock.patch.object(hongguo_daily, "_now", return_value=old.isoformat(timespec="seconds")):
            self.store.save_ranks({"ai_playlet_hot_play": [{"series_id": d}]})
        badges = self.store.rank_badges([a, b, d, "999"])
        self.assertEqual([(x["board"], x["position"], x["change"]) for x in badges[a]],
                         [("新剧榜", 1, None), ("热播榜", 3, -2)])
        self.assertEqual([(x["label"], x["position"], x["change"]) for x in badges[b]],
                         [("Hoạt hình · 热播榜", 2, "new")])
        # A board not read for days no longer marks a film as ranked.
        self.assertNotIn(d, badges)
        self.assertEqual(self.store.rank_badges([]), {})
        self.assertEqual(self.store.rank_badges([a], top=0), {})

    def test_premiere_cache_validates_dates_and_does_not_scan_or_add_library_rows(self):
        now = datetime.now(timezone.utc)
        existing = _sid(now, 1)
        unknown = _sid(now, 2)
        self.store.save_hg(_rows([_item(existing, "Known", now), _item(unknown, "Unknown", now)]))
        with self.store._connection() as db:
            db.execute("UPDATE series SET visible_at=NULL WHERE series_id=?", (unknown,))
        before = self.store.known_ids()
        dates = {"31": "2026-10-02T09:00:00+07:00", "32": "bad", "33": "2026-10-02T09:00:00",
                 "34": "1990-01-01T00:00:00+00:00", "35": True, "bad-id": now.isoformat(),
                 "36": (now + timedelta(days=30)).isoformat()}
        self.store.cache_premiere_dates(dates)
        self.store.cache_premiere_dates({"37": "2026-10-03T00:00:00Z"})
        self.store.cache_premiere_dates(["invalid-root"])
        with mock.patch.object(self.store, "local_series", side_effect=AssertionError("must not scan folders")):
            cached = self.store.confirmed_premiere_dates()
        self.assertEqual(cached, {existing: now.isoformat(timespec="seconds"),
                                  "31": "2026-10-02T02:00:00+00:00", "37": "2026-10-03T00:00:00+00:00"})
        self.assertNotIn(unknown, cached)  # The ID/first-found timestamp cannot stand in for a premiere.
        self.assertEqual(self.store.known_ids(), before)
        self.assertEqual(DailyStore(self.dir).confirmed_premiere_dates(), cached)

    def test_top50_snapshot_retains_old_rank_history_and_all_movie_records(self):
        now = datetime.now(timezone.utc)
        rows = _rows([_item(_sid(now, n), f"Movie {n}", now) for n in range(1, 101)])
        self.store.save_hg(rows)
        yesterday = (now - timedelta(days=1)).isoformat(timespec="seconds")
        with mock.patch.object(hongguo_daily, "_now", return_value=yesterday):
            self.store.save_ranks({"comic_hot_play": rows})
        self.store.save_ranks({"comic_hot_play": rows[:50]})
        ranked = self.store.rank_rows("comic_hot_play")
        self.assertEqual([r["position"] for r in ranked], list(range(1, 51)))
        self.assertEqual(len(self.store.known_ids()), 100)
        with self.store._connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM hg_rank WHERE snapshot_at=?", (yesterday,)).fetchone()[0], 100)
            self.assertEqual(db.execute("SELECT count(*) FROM hg_rank").fetchone()[0], 150)

    def test_older_large_snapshot_is_capped_by_source_position_before_local_filters(self):
        now = datetime.now(timezone.utc)
        rows = _rows([_item(_sid(now, n), f"Movie {n}", now) for n in range(1, 101)])
        for number in (20, 60):
            rows[number-1]["tags"] = ["仙侠"]
        self.store.save_hg(rows)
        self.store.save_ranks({"old_board": rows})
        self.store.exclude([rows[9]["series_id"]])
        ranked = self.store.rank_rows("old_board")
        self.assertEqual([row["position"] for row in ranked], [n for n in range(1, 51) if n != 10])
        self.assertEqual([row["position"] for row in self.store.rank_rows("old_board", genre="仙侠")], [20])
        self.assertEqual(self.store.rank_rows("old_board", query="Movie 60"), [])
        with self.store._connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM hg_rank WHERE list_key='old_board'").fetchone()[0], 100)
            self.assertEqual(db.execute("SELECT count(*) FROM series").fetchone()[0], 100)

    def test_vietnamese_genre_aliases_search_daily_and_rank_without_changing_tags(self):
        now = datetime.now(timezone.utc)
        rows = _rows([_item(_sid(now, n), title, now) for n, title in
                      ((1, "修行甲"), (2, "修行乙"), (3, "修行丙"), (4, "乡间故事"))])
        tags = [["仙侠/3D/传承觉醒"], ["玄幻仙侠"], ["仙侠爱情"], ["种田"]]
        for row, value in zip(rows, tags):
            row["tags"] = value
        self.store.save_hg(rows)
        self.store.save_ranks({"comic_hot_play": rows})
        with self.store._connection() as db:
            original = db.execute("SELECT series_id,title,tags_json FROM series ORDER BY series_id").fetchall()
        expected = {row["series_id"] for row in rows[:3]}
        for query in ("tiên hiệp", "tien hiep", "TIÊN HIỆP", "  TIEN   HIEP  "):
            with self.subTest(query=query):
                self.assertEqual({row["series_id"] for row in self.store.list_titles(query=query)}, expected)
                ranked = self.store.rank_rows("comic_hot_play", query=query)
                self.assertEqual({row["series_id"] for row in ranked}, expected)
                self.assertEqual([row["position"] for row in ranked], [1, 2, 3])
        # Original Chinese title/genre queries continue to work.
        self.assertEqual([row["title"] for row in self.store.list_titles(query="修行乙")], ["修行乙"])
        self.assertEqual([row["title"] for row in self.store.rank_rows("comic_hot_play", query="种田")], ["乡间故事"])
        with self.store._connection() as db:
            self.assertEqual(db.execute("SELECT series_id,title,tags_json FROM series ORDER BY series_id").fetchall(), original)

    def test_exact_atomic_genre_filter_combines_with_query_and_preserves_rank_positions(self):
        now = datetime.now(timezone.utc)
        rows = _rows([_item(_sid(now, n), title, now) for n, title in
                      ((1, "电影甲"), (2, "电影乙"), (3, "电影丙"), (4, "电影丁"))])
        tags = [["玄幻仙侠"], ["玄幻/仙侠/3D"], [" 仙侠、传承觉醒，未知标签 "], ["仙侠爱情"]]
        for row, value in zip(rows, tags):
            row["tags"] = value
        self.store.save_hg(rows)
        self.store.save_ranks({"comic_hot_play": rows})
        expected = {rows[1]["series_id"], rows[2]["series_id"]}
        self.assertEqual({row["series_id"] for row in self.store.list_titles(genre="仙侠")}, expected)
        ranked = self.store.rank_rows("comic_hot_play", genre="仙侠")
        self.assertEqual([row["position"] for row in ranked], [2, 3])
        self.assertEqual([row["title"] for row in self.store.list_titles(query="丙", genre="仙侠")], ["电影丙"])
        self.assertEqual(self.store.rank_rows("comic_hot_play", query="甲", genre="仙侠"), [])
        self.assertEqual([row["title"] for row in self.store.list_titles(genre="未知标签")], ["电影丙"])
        self.assertEqual(set(self.store.genre_options()),
                         {"玄幻仙侠", "玄幻", "仙侠", "3D", "传承觉醒", "未知标签", "仙侠爱情"})

    def test_alias_search_uses_word_boundaries_and_bound_sql_parameters(self):
        now = datetime.now(timezone.utc)
        rows = _rows([_item(_sid(now, 1), "道途", now), _item(_sid(now, 2), "南山", now)])
        rows[0]["tags"] = ["修真", "仙侠"]
        rows[1]["tags"] = ["乡村", "都市"]
        self.store.save_hg(rows)
        self.store.save_ranks({"comic_hot_play": rows})
        for query in ("tu", "tien", "ien hiep", "' OR 1=1 --"):
            with self.subTest(query=query):
                self.assertEqual(self.store.list_titles(query=query), [])
                self.assertEqual(self.store.rank_rows("comic_hot_play", query=query), [])
        self.assertEqual(self.store.list_titles(genre="仙侠' OR 1=1 --"), [])
        self.assertEqual(self.store.rank_rows("comic_hot_play", genre="仙侠' OR 1=1 --"), [])
        self.assertEqual([row["title"] for row in self.store.list_titles(query="TU CHÂN")], ["道途"])
        for query in ("Đô thị", "DO THI"):
            self.assertEqual([row["title"] for row in self.store.rank_rows("comic_hot_play", query=query)], ["南山"])
        self.assertEqual(len(self.store.list_titles()), 2)

    def test_hidden_genres_match_any_atomic_tag_without_changing_records_or_ranks(self):
        now = datetime.now(timezone.utc)
        rows = _rows([_item(_sid(now, n), title, now) for n, title in
                      ((1, "甲"), (2, "乙"), (3, "丙仙"), (4, "丁"), (5, "戊"))])
        for row, tags in zip(rows, [["玄幻/爱情"], ["都市、家庭"], ["仙侠"], [], ["都市爱情"]]):
            row["tags"] = tags
        self.store.save_hg(rows)
        self.store.save_ranks({"hidden_genre_board": rows})
        with self.store._connection() as db:
            before = [tuple(row) for row in db.execute("SELECT * FROM series ORDER BY series_id")]
            ranks_before = [tuple(row) for row in db.execute("SELECT * FROM hg_rank")]
        hidden = ["爱情", " 家庭 ", "爱情", "", None]
        expected = {row["series_id"] for row in rows[2:]}
        self.assertEqual({row["series_id"] for row in self.store.list_titles(excluded_genres=hidden)}, expected)
        ranked = self.store.rank_rows("hidden_genre_board", excluded_genres=hidden)
        self.assertEqual([row["position"] for row in ranked], [3, 4, 5])
        self.assertEqual([row["title"] for row in self.store.list_titles(
            query="丙", genre="仙侠", excluded_genres=hidden)], ["丙仙"])
        self.assertEqual(self.store.list_titles(genre="爱情", excluded_genres=["爱情"]), [])
        self.assertEqual(len(self.store.list_titles(excluded_genres=[])), 5)
        self.assertEqual(len(self.store.list_titles(excluded_genres=["' OR 1=1 --"])), 5)
        with self.store._connection() as db:
            self.assertEqual([tuple(row) for row in db.execute("SELECT * FROM series ORDER BY series_id")], before)
            self.assertEqual([tuple(row) for row in db.execute("SELECT * FROM hg_rank")], ranks_before)
        self.assertEqual(self.store.excluded_counts(), {})

    def test_hidden_genres_also_filter_day_counts_and_the_manually_excluded_view(self):
        now = datetime.now(timezone.utc)
        today = now.astimezone().date()
        rows = _rows([_item(_sid(now, n), str(n), now) for n in range(1, 5)])
        for row, tags in zip(rows, [["爱情"], ["都市/家庭"], ["仙侠"], []]):
            row["tags"] = tags
        self.store.save_hg(rows)
        self.store.exclude([rows[1]["series_id"]])
        self.assertEqual(dict(self.store.day_counts())[today], 3)
        self.assertEqual(dict(self.store.day_counts(excluded_genres=["爱情"]))[today], 2)
        self.assertEqual(dict(self.store.day_counts(excluded_genres=["仙侠"]))[today], 2)
        self.assertEqual(len(self.store.list_titles(only_excluded=True)), 1)
        self.assertEqual(self.store.list_titles(only_excluded=True, excluded_genres=["家庭"]), [])
        self.assertEqual(self.store.excluded_counts(), {"manual": 1})

    def test_local_update_query_applies_hidden_genres_without_suppressing_stored_updates(self):
        now = datetime.now(timezone.utc)
        rows = _rows([_item(_sid(now, 1), "恋爱第二季", now),
                      _item(_sid(now, 2), "修仙第二季", now)])
        rows[0]["tags"], rows[1]["tags"] = ["爱情"], ["仙侠"]
        self.store.save_hg(rows)
        def marked(row, _local):
            row["update_kind"] = "new_season"
        with mock.patch.object(self.store, "_mark_local", side_effect=marked):
            self.assertEqual([row["title"] for row in self.store.new_seasons(excluded_genres=["爱情"])], ["修仙第二季"])
            self.assertEqual(len(self.store.new_seasons()), 2)


class LocalSeasonTests(unittest.TestCase):
    def test_new_seasons_of_local_series_are_flagged(self):
        now = datetime.now(timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            main = sqlite3.connect(Path(tmp) / "hongguo.sqlite3")
            main.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
            entries = [{"base_title": "万妖图录传", "season": 13, "folder_name": "88 万妖图录传第十三季"},
                       {"base_title": "万妖图录传", "season": 12, "folder_name": "87 万妖图录传第十二季"},
                       {"base_title": "别逼我修炼", "season": None, "folder_name": "90 别逼我修炼"}]
            main.execute("INSERT INTO meta VALUES ('watch_entries', ?)", (json.dumps(entries, ensure_ascii=False),))
            main.commit()
            main.close()
            before_bytes = (Path(tmp) / "hongguo.sqlite3").read_bytes()
            store = DailyStore(Path(tmp))
            before = datetime.now().astimezone() - timedelta(seconds=1)
            titles = {"万妖图录传第十四季": 1, "万妖图录传第十三季": 2, "别逼我修炼第二季": 3, "无关的新剧": 4}
            store.save_hg(_rows([_item(_sid(now, low), title, now) for title, low in titles.items()]))
            rows = {row["title"]: row for row in store.list_titles(None, None)}
            self.assertTrue(rows["万妖图录传第十四季"]["new_season"])
            self.assertEqual(rows["万妖图录传第十四季"]["local_season"], 13)
            self.assertTrue(rows["万妖图录传第十三季"]["on_local"])
            self.assertTrue(rows["别逼我修炼第二季"]["new_season"])
            self.assertFalse(rows["无关的新剧"]["new_season"] or rows["无关的新剧"]["on_local"])
            self.assertEqual({row["title"] for row in store.new_seasons(since=before)},
                             {"万妖图录传第十四季", "别逼我修炼第二季"})
            self.assertEqual(store.new_seasons(since=datetime.now().astimezone() + timedelta(minutes=1)), [])
            self.assertEqual(len(store.list_titles(None, None, only_new_seasons=True)), 2)
            self.assertEqual((Path(tmp) / "hongguo.sqlite3").read_bytes(), before_bytes)


class FakePage:
    """Plays the HG page: feed pages, 日历 pages and ranking pages."""

    def __init__(self, feeds: dict, calendar: list, ranks: dict) -> None:
        self.feeds, self.calendar, self.ranks = feeds, calendar, ranks
        self.calls: list[str] = []

    async def evaluate(self, expression, timeout=60):
        return True

    async def call(self, expression: str) -> dict:
        self.calls.append(expression)
        args = json.loads("[" + expression[expression.index("(") + 1:expression.rindex(")")].replace("'", '"') + "]")
        if expression.startswith("window.__vpmPage('calendar'"):
            pages, number = self.feeds[args[1]], args[2]
        elif expression.startswith("window.__vpmPage('ranking'"):
            pages, number = self.calendar, args[2]
        else:
            pages, number = self.ranks[args[1]], args[2]
        items = pages[number - 1] if number <= len(pages) else []
        return {"items": items, "more": number < len(pages), "filterIds": "f"}


class ReadHgTests(unittest.TestCase):
    def test_board_positions_count_titles_that_are_not_kept(self):
        now = datetime.now(timezone.utc)
        page = FakePage({"comic": [[]], "ai": [[]]}, [[]],
                        {"ranklist_hot_play_sc": [[_item("1", "Live", now, live=True), _item("2", "Doc", now, "vertical"),
                                                   _item("3", "Ngang", now)]]})
        result = self._run(page, set(), ["ranklist_hot_play_sc"])
        self.assertEqual([r["series_id"] for r in result["ranks"]["ranklist_hot_play_sc"]], ["1", "2", "3"])
        kept = {item["series_id"]: item for item in result["items"]}
        self.assertNotIn("1", kept)
        self.assertTrue(kept["2"]["portrait"])
        self.assertFalse(kept["3"]["type_sure"])   # "Tất cả" boards do not say comic or AI

    def test_one_failing_list_does_not_lose_the_others(self):
        now = datetime.now(timezone.utc)

        class Broken(FakePage):
            async def call(self, expression):
                if "__vpmRank" in expression:
                    return {"error": "HG báo lỗi"}
                return await super().call(expression)
        page = Broken({"comic": [[_item("5", "A", now)]], "ai": [[]]}, [[]], {})
        result = self._run(page, set(), ["comic_series_hot_play"])
        self.assertEqual([item["series_id"] for item in result["items"]], ["5"])
        self.assertEqual(len(result["errors"]), 1)

    def _run(self, page: FakePage, known: set[str], ranks):
        async def fake_with_page(work):
            return await work(page)
        with mock.patch.object(hg, "_with_page", fake_with_page):
            return hg.read_hg(known, ranks=ranks)

    def test_feed_paging_stops_at_known_titles_and_ranks_are_optional(self):
        now = datetime.now(timezone.utc)
        comic = [[_item(str(100 + n * 10 + k), f"C{n}{k}", now) for k in range(3)] for n in range(4)]
        known = {"120", "121", "122"}          # page 3 was read before
        ai = [[_item("900", "Doc AI", now, "vertical")]]
        page = FakePage({"comic": comic, "ai": ai}, [[_item("500", "Cal", now, live=True)]],
                        {sub: [[_item("700", "R1", now)], [_item("701", "R2", now)]]
                         for _, sub, _, _ in hg.RANKS.values()})
        result = self._run(page, known, ranks=())
        self.assertEqual(len([c for c in page.calls if "'calendar', \"comic\"" in c]), 3)
        self.assertFalse([c for c in page.calls if "__vpmRank" in c])
        ids = {item["series_id"]: item for item in result["items"]}
        self.assertTrue(ids["900"]["portrait"])
        self.assertNotIn("500", ids)           # live-action from 日历 is dropped
        result = self._run(page, known, ranks=list(hg.DEFAULT_RANKS) + ["unknown_board"])
        self.assertEqual(set(result["ranks"]), set(hg.DEFAULT_RANKS))
        self.assertEqual([r["series_id"] for r in result["ranks"]["comic_series_new_rank"]], ["700", "701"])
        self.assertEqual(result["errors"], [])


class SeenAndFolderTests(unittest.TestCase):
    def test_seen_seasons_hide_and_come_back(self):
        now = datetime.now(timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "PHIM"
            (root / "12 万妖图录传第十三季").mkdir(parents=True)
            (root / "13 别逼我修炼").mkdir()
            store = DailyStore(Path(tmp) / "data", library_root=lambda: root)
            a, b = _sid(now, 1), _sid(now, 2)
            store.save_hg(_rows([_item(a, "万妖图录传第十四季", now), _item(b, "别逼我修炼第二季", now)]))
            self.assertEqual(len(store.list_titles(None, None, only_new_seasons=True)), 2)
            self.assertEqual(store.mark_seen([a]), 1)
            self.assertEqual([r["series_id"] for r in store.list_titles(None, None, only_new_seasons=True)], [b])
            shown = store.list_titles(None, None, only_new_seasons=True, include_seen=True)
            self.assertEqual({r["series_id"]: r["seen"] for r in shown}, {a: True, b: False})
            self.assertEqual([r["series_id"] for r in store.new_seasons()], [b])
            self.assertEqual(store.unmark_seen([a]), 1)
            self.assertEqual(len(store.list_titles(None, None, only_new_seasons=True)), 2)
            # A new folder for season 14 on disk: it is no longer a new season.
            (root / "14 万妖图录传第十四季").mkdir()
            store.forget_local()
            self.assertEqual([r["series_id"] for r in store.list_titles(None, None, only_new_seasons=True)], [b])

if __name__ == "__main__":
    unittest.main()
