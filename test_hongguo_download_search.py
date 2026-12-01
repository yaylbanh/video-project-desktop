import json
import io
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import shutil
import subprocess
import tempfile
import threading
import time
from unittest import TestCase
from unittest.mock import patch

import hongguo_download_search as search


SID = "7704985117638265918"
COVER = "https://p3-novel.byteimg.com/novel-pic/cover~tplv-shrink:640:0.image"


def item(**changes):
    result = dict(series_id=SID, series_id_str=SID, title="大道为巅，万鬼听令！",
                  episode_count=695, vertical=False, labels=["漫剧"])
    result.update(changes)
    return result


class SearchTests(TestCase):
    def test_collector_preserves_canonical_same_id_title_instead_of_short_search_title(self):
        bundled = search.PlaybackClient.runtime_dir() / "node.exe"
        node = str(bundled) if bundled.is_file() else shutil.which("node")
        if not node:
            self.skipTest("Node unavailable")
        collect = "function collect(tab) {" + search._SEARCH_JS.split("function collect(tab) {", 1)[1].split("(async () =>", 1)[0]
        script = "const fs=require('node:fs');\n" + collect + "\nprocess.stdout.write(JSON.stringify(collect(JSON.parse(fs.readFileSync(0,'utf8')))));"
        videos = [{"series_id": SID, "title": "满门炮灰，唯有小师弟是个祸害", "episode_cnt": 200,
                   "video_detail": {"series_id_str": SID, "series_title": "满门炮灰，唯有小师弟是个祸害第二季"}},
                  {"series_id": SID, "title": "Live title", "video_detail": {"series_id_str": SID, "series_title": " "}},
                  {"series_id": SID, "title": "Live title", "video_detail": {"series_id_str": "7704985117638265919", "series_title": "Wrong series"}}]
        completed = subprocess.run([node, "-e", script], input=json.dumps({"data": [{"video_data": videos}]}),
                                   text=True, encoding="utf-8", capture_output=True, timeout=5,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.assertEqual(completed.returncode, 0)
        self.assertEqual([row["title"] for row in json.loads(completed.stdout)],
                         [videos[0]["video_detail"]["series_title"], "Live title", "Live title"])

    def test_js_collector_only_reads_date_from_matching_series_detail(self):
        bundled = search.PlaybackClient.runtime_dir() / "node.exe"
        node = str(bundled) if bundled.is_file() else shutil.which("node")
        if not node:
            self.skipTest("Node is unavailable for the offline collection fixture")
        collect = "function collect(tab) {" + search._SEARCH_JS.split("function collect(tab) {", 1)[1].split("(async () =>", 1)[0]
        script = "const fs=require('node:fs');\n" + collect + "\nprocess.stdout.write(JSON.stringify(collect(JSON.parse(fs.readFileSync(0,'utf8')))));"
        stamp = 1759478950
        videos = [
            {"series_id": SID, "video_detail": {"series_id_str": SID, "first_visible_time": stamp}},
            {"series_id": SID, "video_detail": {"series_id_str": "7704985117638265919", "first_visible_time": stamp}},
            {"series_id": SID, "first_visible_time": stamp,
             "publish_time": stamp, "video_detail": {"series_id_str": SID, "publish_time": stamp}},
            {"series_id": SID, "video_detail": {"first_visible_time": stamp}},
        ]
        completed = subprocess.run([node, "-e", script],
                                   input=json.dumps({"data": [{"video_data": videos}]}),
                                   text=True, encoding="utf-8", capture_output=True, timeout=5,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.assertEqual(completed.returncode, 0)
        self.assertEqual([row["first_visible_time"] for row in json.loads(completed.stdout)],
                         [stamp, None, None, None])

    def test_series_first_visible_seconds_are_optional_and_not_scan_or_episode_time(self):
        when = datetime(2025, 10, 3, 8, 9, 10, tzinfo=timezone.utc)
        stamp = int(when.timestamp())
        for value in (stamp, str(stamp)):
            row = search.parse_candidates({"ok": True, "candidates": [item(first_visible_time=value)]})[0]
            self.assertEqual(row["source_visible_at"], "2025-10-03T08:09:10+00:00")
        for value in (None, True, 0, -1, stamp * 1000, stamp + 0.5, [], {}, "2025-10-03", "999999999999"):
            with self.subTest(value=value):
                row = search.parse_candidates({"ok": True, "candidates": [item(first_visible_time=value)]})[0]
                self.assertIsNone(row["source_visible_at"])
        row = search.parse_candidates({"ok": True, "candidates": [item(
            create_time=stamp, publish_time=stamp, first_seen=stamp, scan_time=stamp, online_time=stamp)]})[0]
        self.assertIsNone(row["source_visible_at"])

    def test_preserves_precise_id_count_and_source_rank_without_duplicates(self):
        second = item(series_id="7704709878366882841", series_id_str="7704709878366882841", title="大道为巅第一季", episode_count=210)
        rows = search.parse_candidates({"ok": True, "candidates": [item(), second, item()]})
        self.assertEqual([row["series_id"] for row in rows], [SID, second["series_id"]])
        self.assertEqual(rows[0]["episode_count"], 695)
        self.assertEqual(rows[0]["content_type"], "comic-drama")
        self.assertEqual(rows[0]["orientation"], "horizontal")

    def test_discards_rounded_conflicting_or_incomplete_records(self):
        invalid = [item(series_id=7704985117638266000, series_id_str=None),
                   item(series_id_str="7704709878366882841"), item(episode_count=True),
                   item(episode_count=0), item(title=""), {"book_id": SID, "title": "A novel"}]
        self.assertEqual(search.parse_candidates({"ok": True, "candidates": invalid}), [])

    def test_unknown_type_does_not_hide_a_valid_movie(self):
        rows = search.parse_candidates({"ok": True, "candidates": [item(labels=["3D", "玄幻"])]})
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["content_type"], "")

    def test_unverified_and_episode_durations_are_not_claimed_as_series_total(self):
        for fields in ({}, {"duration": 90743}, {"video_duration": 90.743},
                       {"total_duration": 90743}, {"duration": 90, "episode_count": 695}):
            with self.subTest(fields=fields):
                rows = search.parse_candidates({"ok": True, "candidates": [item(**fields)]})
                self.assertEqual(len(rows), 1)
                self.assertIsNone(rows[0]["total_duration_seconds"])

    def test_explicit_series_total_seconds_is_optional_and_validated(self):
        for seconds in (1, 47946, 7200.5):
            with self.subTest(seconds=seconds):
                result = search.parse_candidates({"ok": True, "candidates": [item(total_duration_seconds=seconds)]})
                self.assertEqual(result[0]["total_duration_seconds"], seconds)
        for value in (None, True, False, "47946", [], {}, 0, -1, float("inf"), float("nan"), 365*86400+1):
            with self.subTest(seconds=value):
                result = search.parse_candidates({"ok": True, "candidates": [item(total_duration_seconds=value)]})
                self.assertIsNone(result[0]["total_duration_seconds"])

    def test_cover_url_is_exposed_without_changing_movie_identity(self):
        rows = search.parse_candidates({"ok": True, "candidates": [item(cover_url=" " + COVER + " ")]})
        self.assertEqual(rows[0]["cover_url"], COVER)
        self.assertEqual(rows[0]["series_id"], SID)
        self.assertEqual(rows[0]["episode_count"], 695)
        self.assertEqual(search._cover_url("https://p6-novel.byteimg.com:443/cover.image?size=small"),
                         "https://p6-novel.byteimg.com:443/cover.image?size=small")

    def test_bad_or_missing_cover_never_hides_valid_movie(self):
        invalid = [None, {}, [], 7, "", "https://localhost/cover.jpg", "https://127.0.0.1/cover.jpg",
                   "http://p3-novel.byteimg.com/cover.jpg", "//p3-novel.byteimg.com/cover.jpg",
                   "file:///C:/cover.jpg", "javascript:alert(1)",
                   "https://byteimg.com.evil.example/cover.jpg", "https://evilbyteimg.com/cover.jpg",
                   "https://name@p3-novel.byteimg.com/cover.jpg", "https://@p3-novel.byteimg.com/cover.jpg",
                   "https://p3-novel.byteimg.com:444/cover.jpg", "https://p3-novel.byteimg.com:bad/cover.jpg",
                   "https://p3-novel.byteimg.com\\@elsewhere/cover.jpg", COVER + "\n", COVER + "\x7f",
                   "https://[invalid", COVER + "x" * 8192]
        for value in invalid:
            with self.subTest(cover=value):
                rows = search.parse_candidates({"ok": True, "candidates": [item(cover_url=value)]})
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["cover_url"], "")
        self.assertEqual(search.parse_candidates({"ok": True, "candidates": [item()]})[0]["cover_url"], "")

    def test_cover_hosts_match_supported_series_metadata_hosts(self):
        for host in ("byteimg.com", "fqnovelpic.com", "fqnovelstatic.com", "douyinpic.com", "bytecdn.cn"):
            for domain in (host, "images." + host):
                with self.subTest(host=domain):
                    url = f"https://{domain}/cover.jpg"
                    rows = search.parse_candidates({"ok": True, "candidates": [item(cover_url=url)]})
                    self.assertEqual(rows[0]["cover_url"], url)
            self.assertEqual(search._cover_url(f"https://{host}.evil.example/cover.jpg"), "")

    def test_mobile_heic_cover_uses_same_asset_jpeg_without_forwarding_query_or_fragment(self):
        asset = "/novel-pic/example_asset-123/cover_456"
        expected = "https://p3-novel.byteimg.com" + asset + "~tplv-shrink:640:0.image"
        for host in ("p3-reading-sign.fqnovelpic.com", "p6-novel.byteimg.com"):
            with self.subTest(host=host):
                raw = "https://" + host + asset + "~tplv-noop.heic?signature=PRIVATE_SENTINEL#PRIVATE_FRAGMENT"
                rows = search.parse_candidates({"ok": True, "candidates": [item(cover_url=raw)]})
                self.assertEqual(rows[0]["cover_url"], expected)
                self.assertEqual(rows[0]["series_id"], SID)
                self.assertEqual(rows[0]["episode_count"], 695)
                self.assertNotIn("PRIVATE", rows[0]["cover_url"])
                self.assertEqual(search._cover_url(rows[0]["cover_url"]), expected)

    def test_heic_normalization_does_not_guess_other_assets_hosts_or_formats(self):
        unchanged = [
            "https://p3-novel.byteimg.com/other-pic/cover~tplv-noop.heic?keep=1",
            "https://images.douyinpic.com/novel-pic/cover~tplv-noop.heic",
            "https://p3-reading-sign.fqnovelpic.com/novel-pic/cover.heic",
            "https://p3-novel.byteimg.com/novel-pic/cover~tplv-noop.webp?keep=1",
            "https://p3-novel.byteimg.com/novel-pic/cover~tplv-noop.image?keep=1",
            "https://p3-novel.byteimg.com/novel-pic/~tplv-noop.heic",
            "https://p3-novel.byteimg.com/novel-pic/../cover~tplv-noop.heic",
        ]
        for url in unchanged:
            with self.subTest(url=url):
                self.assertEqual(search._cover_url(url), url)
        for host in ("p3-reading-sign.fqnovelpic.com.evil.example", "evilfqnovelpic.com"):
            self.assertEqual(search._cover_url(f"https://{host}/novel-pic/cover~tplv-noop.heic"), "")

    def test_errors_are_distinct_from_empty_results_and_do_not_echo_secrets(self):
        self.assertEqual(search.parse_candidates({"ok": True, "candidates": []}), [])
        with self.assertRaises(search.SearchError) as failure:
            search.parse_candidates({"ok": False, "error": {"code": "BUSINESS_REJECTED", "message": "secret-url"}})
        self.assertNotIn("secret-url", str(failure.exception))

    def test_invalid_query_never_launches_provider(self):
        with patch.object(search.subprocess, "run") as run:
            for query in ["", " ", "a" * 81, "line\nname", None]:
                with self.subTest(query=query), self.assertRaises(search.SearchError):
                    search.search_movies(query)
            run.assert_not_called()

    def test_query_is_stdin_data_not_shell_code_and_bundle_is_used(self):
        runtime = Path("bundle-runtime").resolve()
        response = subprocess.CompletedProcess([], 0, json.dumps({"ok": True, "candidates": [item(cover_url=COVER)]}))
        query = "大道' ` $()\\名"
        with patch.object(search.PlaybackClient, "runtime_dir", return_value=runtime), \
                patch.object(Path, "is_file", return_value=True), \
                patch.object(search, "fetch_search_release_date", side_effect=AssertionError("No HTTP before results")), \
                patch.object(search.subprocess, "run", return_value=response) as run:
            rows = search.search_movies(query)
        self.assertEqual(rows[0]["series_id"], SID)
        self.assertEqual(rows[0]["cover_url"], COVER)
        args, kwargs = run.call_args
        self.assertEqual(args[0][0], str(runtime / "node.exe"))
        self.assertEqual(json.loads(kwargs["input"])["query"], query)
        self.assertNotIn(query, args[0])
        self.assertNotIn("shell", kwargs)


class SearchSeasonCacheTests(TestCase):
    title = "满门炮灰，唯有小师弟是个祸害"
    ids = ("7700946373402692633", "7704256748630068249", "7706858130390387736")

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / "daily.sqlite3"
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE series(series_id TEXT PRIMARY KEY,title TEXT,episode_count INTEGER,content_type TEXT,cover_url TEXT,visible_at TEXT)")
            db.executemany("INSERT INTO series VALUES(?,?,?,'comic-drama',?,'2026-11-01T12:00:00Z')",
                           [(sid, self.title + suffix, count, COVER) for sid, suffix, count in
                            zip(self.ids, ("第一季", "第二季", "第三季"), (275, 200, 248))])
            db.execute("INSERT INTO series(series_id,title,episode_count) VALUES(?,?,?)",
                       ("7700559853172837401", "满门炮灰，团宠师妹一剑祭长生第二季", 162))

    def live(self):
        return [{"series_id": sid, "title": self.title, "episode_count": count,
                 "discovery_source": "official-app-name-search"}
                for sid, count in zip(self.ids[1:], (200, 248))]

    def test_restores_two_exact_ids_and_includes_missing_first_season_in_order(self):
        rows = self.live()
        rows.append(item(title="Unrelated result"))
        result = search.enrich_search_seasons(rows, self.title, self.root)
        self.assertEqual([row["series_id"] for row in result], [*self.ids, SID])
        self.assertEqual([row["episode_count"] for row in result[:3]], [275, 200, 248])
        self.assertEqual([search.parse_title(row["title"])["season"] for row in result[:3]], [1, 2, 3])
        self.assertEqual(result[0]["discovery_source"], "local-catalogue-season")
        self.assertEqual(result[1]["discovery_source"], "official-app-name-search")
        self.assertEqual(result[-1], rows[-1])
        self.assertEqual(rows[0]["title"], self.title)

    def test_short_queries_only_restore_exact_ids_without_expanding_families(self):
        rows = search.enrich_search_seasons(self.live(), "满门炮灰", self.root)
        self.assertEqual([row["series_id"] for row in rows], list(self.ids[1:]))
        self.assertEqual([search.parse_title(row["title"])["season"] for row in rows], [2, 3])

    def test_complete_family_is_sorted_without_losing_unrelated_ranking(self):
        rows = [item(title="Earlier result"), self.live()[1], item(series_id="7700000000000000002", title="Later result"),
                self.live()[0], {"series_id": self.ids[0], "title": self.title + "第一季", "episode_count": 275}]
        result = search.enrich_search_seasons(rows, self.title, self.root)
        self.assertEqual([row["series_id"] for row in result], [SID, *self.ids, "7700000000000000002"])

    def test_exact_first_season_query_can_find_catalogue_entry_with_empty_live_results(self):
        rows = search.enrich_search_seasons([], self.title + "第一季", self.root)
        self.assertEqual([row["series_id"] for row in rows], [self.ids[0]])
        self.assertEqual(rows[0]["episode_count"], 275)

    def test_live_explicit_season_and_count_win_and_unrelated_title_is_not_rewritten(self):
        rows = self.live()
        rows[0].update(title=self.title + "第四季", episode_count=201)
        rows[1]["title"] = "A different live title"
        result = search.enrich_search_seasons(rows, "short", self.root)
        self.assertEqual(result, rows)

    def test_no_part_inference_from_project_numbers_or_episode_counts(self):
        unknown = item(series_id="7700000000000000001", title=self.title, episode_count=275, remark="STT 840.1")
        result = search.enrich_search_seasons([unknown], "short", self.root)
        self.assertEqual(result, [unknown])
        self.assertIsNone(search.parse_title(result[0]["title"])["season"])

    def test_missing_or_incompatible_catalogue_is_optional_and_never_created(self):
        absent = self.root / "missing"
        rows = self.live()
        self.assertEqual(search.enrich_search_seasons(rows, self.title, absent), rows)
        self.assertFalse(absent.exists())
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DROP TABLE series")
        self.assertEqual(search.enrich_search_seasons(rows, self.title, self.root), rows)


class SearchDateCacheTests(TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / "daily.sqlite3"

    def cache(self, dates=(), meta=None):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE series(series_id TEXT PRIMARY KEY,visible_at TEXT)")
            db.execute("CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT NOT NULL)")
            db.executemany("INSERT INTO series VALUES(?,?)", dates)
            if meta is not None:
                db.execute("INSERT INTO meta VALUES('app_premiere_dates',?)", (json.dumps(meta),))

    def test_exact_id_cache_fills_copy_and_never_uses_title_or_scan_time(self):
        self.cache([(SID, "2025-10-03T15:09:10+07:00")])
        rows = [item(), item(series_id="7704985117638265919", first_seen="2025-10-03T08:09:10Z")]
        result = search.enrich_search_release_dates(rows, self.root)
        self.assertEqual(result[0]["source_visible_at"], "2025-10-03T08:09:10+00:00")
        self.assertIsNone(result[1]["source_visible_at"])
        self.assertNotIn("source_visible_at", rows[0])
        self.assertIsNot(result[0], rows[0])

    def test_valid_live_source_wins_and_invalid_source_can_use_cache(self):
        self.cache([(SID, "2025-10-03T08:09:10Z")])
        rows = [item(source_visible_at="2025-11-04T09:10:11+00:00"),
                item(source_visible_at="2025-11-04T09:10:11")]
        result = search.enrich_search_release_dates(rows, self.root)
        self.assertEqual(result[0]["source_visible_at"], "2025-11-04T09:10:11+00:00")
        self.assertEqual(result[1]["source_visible_at"], "2025-10-03T08:09:10+00:00")

    def test_verified_metadata_cache_fills_missing_but_series_date_wins(self):
        other = "7704985117638265919"
        self.cache([(SID, "2025-10-03T08:09:10Z")], {
            SID: "2025-10-02T01:00:00Z", other: "2025-10-04T03:00:00+07:00"})
        rows = search.enrich_search_release_dates([item(), item(series_id=other)], self.root)
        self.assertEqual(rows[0]["source_visible_at"], "2025-10-03T08:09:10+00:00")
        self.assertEqual(rows[1]["source_visible_at"], "2025-10-03T20:00:00+00:00")

    def test_invalid_cached_dates_are_not_guessed(self):
        self.cache([(SID, "2025-10-03T08:09:10")], {SID: "2025-10-03"})
        self.assertIsNone(search.enrich_search_release_dates([item()], self.root)[0]["source_visible_at"])

    def test_missing_database_or_directory_is_never_created(self):
        missing = self.root / "not-created"
        for directory in (self.root, missing):
            self.assertIsNone(search.enrich_search_release_dates([item()], directory)[0]["source_visible_at"])
        self.assertFalse(missing.exists())
        self.assertFalse(self.path.exists())

    def test_missing_schema_or_locked_cache_never_discards_results(self):
        self.path.write_bytes(b"not a sqlite database")
        rows = search.enrich_search_release_dates([item()], self.root)
        self.assertEqual(rows[0]["title"], item()["title"])
        self.assertIsNone(rows[0]["source_visible_at"])
        self.path.unlink()
        self.cache([(SID, "2025-10-03T08:09:10Z")])
        with closing(sqlite3.connect(self.path)) as writer, writer:
            writer.execute("BEGIN EXCLUSIVE")
            rows = search.enrich_search_release_dates([item()], self.root)
            self.assertIsNone(rows[0]["source_visible_at"])
            writer.rollback()

    def test_missing_tables_and_oversized_metadata_are_optional(self):
        with closing(sqlite3.connect(self.path)):
            pass
        self.assertIsNone(search.enrich_search_release_dates([item()], self.root)[0]["source_visible_at"])
        self.path.unlink()
        self.cache(meta={SID: "2025-10-03T08:09:10Z", "padding": "x" * (2 * 1024 * 1024)})
        self.assertIsNone(search.enrich_search_release_dates([item()], self.root)[0]["source_visible_at"])

    def test_cache_is_read_only_and_uses_one_id_query_not_one_query_per_row(self):
        self.cache([(SID, "2025-10-03T08:09:10Z")])
        before = self.path.read_bytes()
        statements = []
        connect = sqlite3.connect

        def observe(*args, **kwargs):
            self.assertIn("?mode=ro", args[0])
            self.assertTrue(kwargs["uri"])
            db = connect(*args, **kwargs)
            db.set_trace_callback(statements.append)
            return db

        with patch.object(search.sqlite3, "connect", side_effect=observe):
            result = search.enrich_search_release_dates([item()] * 100, self.root)
        self.assertEqual(sum("FROM series" in sql for sql in statements), 1)
        self.assertEqual(len(result), 100)
        self.assertEqual(before, self.path.read_bytes())

    def test_positive_search_cache_persists_without_daily_database_and_never_erases_on_failure(self):
        stamp = "2025-10-03T15:09:10+07:00"
        self.assertEqual(search.cache_search_release_dates(self.root, {SID: stamp}), 1)
        self.assertFalse(self.path.exists())
        expected = "2025-10-03T08:09:10+00:00"
        self.assertEqual(search.enrich_search_release_dates([item()], self.root)[0]["source_visible_at"], expected)
        self.assertEqual(search.cache_search_release_dates(self.root, {SID: None, "bad": stamp}), 0)
        self.assertEqual(search.enrich_search_release_dates([item()], self.root)[0]["source_visible_at"], expected)

    def test_live_and_daily_verified_dates_take_priority_over_optional_search_cache(self):
        self.cache([(SID, "2025-10-03T08:09:10Z")])
        search.cache_search_release_dates(self.root, {SID: "2025-10-01T00:00:00Z"})
        rows = [item(), item(source_visible_at="2025-10-05T00:00:00Z")]
        result = search.enrich_search_release_dates(rows, self.root)
        self.assertEqual(result[0]["source_visible_at"], "2025-10-03T08:09:10+00:00")
        self.assertEqual(result[1]["source_visible_at"], "2025-10-05T00:00:00+00:00")

    def test_three_concurrent_positive_writers_keep_all_exact_ids(self):
        ids = [str(int(SID)+i) for i in range(3)]
        barrier = threading.Barrier(3)
        def write(sid):
            barrier.wait(timeout=3)
            return search.cache_search_release_dates(self.root, {sid: "2025-10-03T08:09:10Z"})
        with ThreadPoolExecutor(max_workers=3) as pool:
            self.assertEqual(list(pool.map(write, ids)), [1, 1, 1])
        result = search.enrich_search_release_dates([item(series_id=sid) for sid in ids], self.root)
        self.assertEqual([row["source_visible_at"] for row in result], ["2025-10-03T08:09:10+00:00"]*3)
        self.assertFalse(self.path.exists())

    def test_invalid_only_cache_write_creates_nothing_and_read_never_fetches(self):
        missing = self.root / "not-created"
        self.assertEqual(search.cache_search_release_dates(missing, {SID: None, "bad": "2025-10-03T08:09:10Z"}), 0)
        with patch.object(search, "build_opener", side_effect=AssertionError("No HTTP in cache read")):
            self.assertIsNone(search.enrich_search_release_dates([item()], missing)[0]["source_visible_at"])
        self.assertFalse(missing.exists())

    def test_unavailable_cache_write_or_corrupt_read_is_optional_and_never_recreates_daily_db(self):
        with patch.object(search.sqlite3, "connect", side_effect=sqlite3.OperationalError("busy")):
            self.assertEqual(search.cache_search_release_dates(self.root, {SID: "2025-10-03T08:09:10Z"}), 0)
        cache = self.root / search.SEARCH_DATE_CACHE
        cache.write_bytes(b"corrupt-cache-preserved")
        result = search.enrich_search_release_dates([item()], self.root)
        self.assertIsNone(result[0]["source_visible_at"])
        self.assertEqual(cache.read_bytes(), b"corrupt-cache-preserved")
        self.assertFalse(self.path.exists())


class SearchReleaseFetchTests(TestCase):
    class Response(io.BytesIO):
        status = 200
        def __init__(self, body, url=None):
            super().__init__(body)
            self.url = url or "https://hongguoduanju.com/detail?series_id="+SID
            self.bytes_read = 0
        def geturl(self):
            return self.url
        def read1(self, size):
            data = super().read1(size)
            self.bytes_read += len(data)
            return data

    def fetch(self, detail, *, sid=SID, url=None):
        body = {"loaderData": {"detail_page": {"seriesDetail": detail}}}
        response = self.Response(("window._ROUTER_DATA = " + json.dumps(body) + ";").encode(), url)
        with patch.object(search, "build_opener") as build:
            build.return_value.open.return_value = response
            result = search.fetch_search_release_date(sid)
            self.assertEqual(build.return_value.open.call_count, 1)
            self.assertEqual(build.return_value.open.call_args.kwargs["timeout"], 8)
        self.assertTrue(response.closed)
        return result

    def test_exact_series_first_visible_time_becomes_utc_date(self):
        self.assertEqual(self.fetch({"series_id": SID, "first_visible_time": "1759478950"}),
                         "2025-10-03T08:09:10+00:00")

    def test_invalid_sid_never_requests_metadata(self):
        with patch.object(search, "build_opener") as build:
            for value in (None, True, 1234, "", "bad", SID + "?other=1"):
                self.assertIsNone(search.fetch_search_release_date(value))
            build.assert_not_called()

    def test_missing_wrong_or_rounded_detail_id_is_never_adopted(self):
        for value in (None, str(int(SID)+1), int(SID)):
            with self.subTest(value=value):
                self.assertIsNone(self.fetch({"series_id": value, "first_visible_time": 1759478950}))

    def test_missing_or_invalid_first_visible_does_not_use_creation_episode_or_other_season_date(self):
        for value in (None, 0, True, "2025-10-03", 1759478950000, 999999999999):
            with self.subTest(value=value):
                detail = {"series_id": SID, "first_visible_time": value, "publish_time": 1759478950,
                          "create_time": 1759478950, "video_detail": {"first_visible_time": 1759478950}}
                self.assertIsNone(self.fetch(detail))

    def test_timeout_malformed_and_oversized_metadata_fail_without_retry(self):
        with patch.object(search, "build_opener") as build:
            build.return_value.open.side_effect = TimeoutError("PRIVATE_URL")
            self.assertIsNone(search.fetch_search_release_date(SID))
            self.assertEqual(build.return_value.open.call_count, 1)
        for body in (b"not JSON", b"\xff\xfe", b"[" * 3000):
            response = self.Response(body)
            with patch.object(search, "build_opener") as build:
                build.return_value.open.return_value = response
                self.assertIsNone(search.fetch_search_release_date(SID))
        response = self.Response(b"x" * 10000)
        with patch.object(search, "build_opener") as build, patch.object(search, "_MAX_DETAIL_BYTES", 1024):
            build.return_value.open.return_value = response
            self.assertIsNone(search.fetch_search_release_date(SID))
        self.assertLessEqual(response.bytes_read, 1025)

    def test_changed_origin_or_sid_is_rejected_before_reading_body(self):
        for url in ("https://evil.example/detail?series_id="+SID,
                    "https://hongguoduanju.com/detail?series_id="+str(int(SID)+1)):
            with self.subTest(url=url):
                self.assertIsNone(self.fetch({"series_id": SID, "first_visible_time": 1759478950}, url=url))

    def test_redirect_handler_rejects_foreign_host_or_other_series(self):
        handler = search._SearchReleaseRedirect(SID, time.monotonic()+8)
        request = search.Request("https://hongguoduanju.com/detail?series_id="+SID)
        for url in ("https://evil.example/detail?series_id="+SID,
                    "https://hongguoduanju.com/detail?series_id="+str(int(SID)+1),
                    "https://hongguoduanju.com/player/"+SID):
            with self.subTest(url=url), self.assertRaises(search.SourceError):
                handler.redirect_request(request, None, 302, "redirect", {}, url)
