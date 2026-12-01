import copy
from datetime import date, datetime, timedelta, timezone
import io
import json
import queue
import threading
import time
import unittest
from urllib.error import HTTPError
from unittest.mock import patch
from types import SimpleNamespace

import hongguo_app_discovery as app

SID = "7704892301352373310"
SID2 = "7705369438823926846"
SID3 = "7703554781251390488"
RANK = "comic_series_new_rank"


def row(sid=SID, **changes):
    value = {"series_id": sid, "title": "测试剧第二季", "content_type": 1004, "episode_cnt": 161,
             "vertical": False, "cover": "https://p3-reading-sign.fqnovelpic.com/novel-pic/abc~tplv-heic:400:0.heic?token=old",
             "video_desc": "故事简介", "labels": ["372万", "脑洞", "今日上新"], "badge": "新剧"}
    value.update(changes)
    return value


def page(rows=(), more=False, offset=0, session="", rank=False):
    return {"ok": True, "rows": list(rows), "more": more, "next_offset": offset, "session_id": session,
            "selected": "comic_series_rank" if rank else "", "sub_selected": RANK if rank else ""}


class FakeSession:
    def __init__(self, responses, cancel=None):
        self.responses, self.calls, self.closed = responses, [], False
        self.cancel = cancel

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.closed = True

    def page(self, kind, key, number, offset, session_id, seen):
        self.calls.append((kind, key, number, offset, session_id, set(seen)))
        response = self.responses.get((kind, key, number), page())
        if isinstance(response, BaseException):
            raise response
        if self.cancel:
            self.cancel.set()
        return copy.deepcopy(response)


class DiscoveryTests(unittest.TestCase):
    def scan(self, responses, *, details=None, **kwargs):
        session = FakeSession(responses)
        def detail(sid, _cancel, _deadline):
            stamp = app._confirmed_date(kwargs.get("cached_dates", {}).get(sid))
            stamp = stamp or datetime(2026, 11, 10, 16, 8, 2, tzinfo=timezone.utc)
            return {"series_id": sid, "episode_count": 166, "visible_at": stamp.isoformat(),
                    "first_visible_time": int(stamp.timestamp()), "collects": 150}
        with patch.object(app, "_CatalogSession", return_value=session), \
                patch.object(app, "_detail_metadata", side_effect=details or detail), \
                patch.object(app, "DETAIL_INTERVAL", 0), patch.object(app, "CATALOG_RETRY_DELAYS", (0, 0)):
            kwargs.setdefault("today", date(2026, 11, 10))
            result = app.read_app(kwargs.pop("known_ids", set()), **kwargs)
        self.assertTrue(session.closed)
        return result, session

    def test_normalise_preserves_precise_ids_and_real_orientation_not_poster(self):
        item = app.normalise(row(), "comic-drama")
        self.assertEqual((item["series_id"], item["width"], item["height"]), (SID, 16, 9))
        self.assertEqual(item["tags"], ["脑洞"])
        self.assertIsNone(item["visible_at"])
        self.assertEqual(item["cover_url"], "https://p3-novel.byteimg.com/novel-pic/abc~tplv-shrink:640:0.image")
        self.assertEqual(item["source"], "official-app")
        self.assertIsNone(app.normalise(row(series_id=int(SID)), "comic-drama"))
        self.assertIsNone(app.normalise(row(content_type=1), "comic-drama"))
        self.assertTrue(app.normalise(row(vertical=True), "comic-drama")["portrait"])
        unknown = app.normalise(row(vertical=None, labels=None), "comic-drama")
        self.assertIsNone(unknown["width"])
        self.assertEqual(unknown["orientation"], "unknown")

    def test_normalise_accepts_real_decimal_text_ratings_without_changing_views(self):
        for value, expected in (("8.4", 8.4), (" 9.2 ", 9.2), (8.4, 8.4),
                                (0, 0.0), ("0", 0.0), ("0.0", 0.0), (10, 10.0), ("10.00", 10.0)):
            with self.subTest(value=value):
                item = app.normalise(row(score=value, play_cnt="1234", heat=999999), "comic-drama")
                self.assertEqual(item["score"], expected)
                self.assertEqual(item["plays"], 1234)
        item = app.normalise(row(score="8.4", play_cnt=0, heat=999999), "comic-drama")
        self.assertEqual(item["plays"], 0)
        self.assertIsNone(app.normalise(row(score="8.4", play_cnt=None, heat=999999), "comic-drama")["plays"])

    def test_normalise_rejects_invalid_ratings_without_losing_valid_movie_metrics(self):
        for value in (None, "", " ", True, False, -1, 10.01, "-1", "10.01", "8,4", "8.4分",
                      "8e0", "nan", "inf", float("nan"), float("inf"), float("-inf"), [], {}):
            with self.subTest(value=value):
                item = app.normalise(row(score=value, play_cnt=1234), "comic-drama")
                self.assertIsNone(item["score"])
                self.assertEqual(item["series_id"], SID)
                self.assertEqual(item["plays"], 1234)

    def test_cursor_is_server_offset_not_visible_count_and_pages_deduplicate(self):
        responses = {("feed", "comic-drama", 1): page([row()], True, 50, "opaque-session"),
                     ("feed", "comic-drama", 2): page([row(), row(SID2)])}
        result, session = self.scan(responses)
        self.assertEqual({x["series_id"] for x in result["items"]}, {SID, SID2})
        second = session.calls[1]
        self.assertEqual(second[3:5], (50, "opaque-session"))
        self.assertEqual(second[5], {SID})
        self.assertEqual(result["pages"], 3)
        self.assertFalse(result["partial"])
        self.assertEqual(result["items"][0]["visible_at"], "2026-11-10T16:08:02+00:00")

    def test_partial_rank_never_replaces_snapshot_but_keeps_discovered_titles(self):
        responses = {("rank", RANK, 1): page([row()], True, 10, "rank-session", True),
                     ("rank", RANK, 2): app.DiscoveryError("network failure")}
        result, _ = self.scan(responses, ranks=[RANK])
        self.assertEqual(result["ranks"], {})
        self.assertEqual(len(result["items"]), 1)
        self.assertTrue(result["partial"])
        self.assertEqual(result["pages"], 3)

    def test_complete_rank_preserves_positions_of_portrait_and_unstored_titles(self):
        responses = {("rank", RANK, 1): page([row(), row(SID2, vertical=True), row(SID3, content_type=1)], rank=True)}
        result, _ = self.scan(responses, ranks=[RANK])
        self.assertEqual(result["ranks"][RANK], [{"series_id": sid} for sid in [SID, SID2, SID3]])
        self.assertEqual({x["series_id"] for x in result["items"]}, {SID, SID2})

    def test_wrong_rank_is_rejected_even_with_valid_videos(self):
        wrong = page([row()], rank=True)
        wrong["sub_selected"] = "comic_series_hot_play"
        result, _ = self.scan({("feed", "comic-drama", 1): page([row(SID2)]),
                               ("rank", RANK, 1): wrong}, ranks=[RANK])
        self.assertNotIn(RANK, result["ranks"])
        self.assertEqual([x["series_id"] for x in result["items"]], [SID2])
        self.assertTrue(result["errors"])

    def test_page_cap_or_stuck_cursor_reports_incomplete_not_exhausted(self):
        for response in [page([row()], True, 50, "cursor"), page([row()], True, 0, "cursor")]:
            with self.subTest(response=response):
                result, session = self.scan({("feed", "comic-drama", 1): response}, max_feed_pages=1)
                self.assertEqual(len(result["items"]), 1)
                self.assertTrue(result["partial"])
                self.assertEqual(len(session.calls), 2)

    def test_date_failure_remains_unknown_and_error_does_not_echo_secret(self):
        def failure(*_):
            raise RuntimeError("https://secret.invalid/?key=private")
        result, _ = self.scan({("feed", "comic-drama", 1): page([row()])}, details=failure)
        self.assertIsNone(result["items"][0]["visible_at"])
        self.assertNotIn("private", json.dumps(result))
        self.assertTrue(result["partial"])

    def test_unrelated_local_ids_never_trigger_details(self):
        result, _ = self.scan({}, known_ids=[SID], refresh_ids=[SID2, SID2, "bad"])
        self.assertEqual(result["items"], [])
        self.assertEqual(result["updates"], [])
        self.assertEqual(result["detail_requests"], 0)

    def test_rank_prefix_is_complete_at_50_source_positions_with_one_stats_lookup_per_supported_film(self):
        ids = [str(int(SID)+i) for i in range(60)]
        responses = {("rank", RANK, n+1): page(
            [row(sid, vertical=(i % 7 == 0), content_type=1 if i % 11 == 0 else 1004)
             for i, sid in enumerate(ids[n*20:(n+1)*20], n*20)],
            True, (n+1)*20, "cursor", True) for n in range(3)}
        result, session = self.scan(responses, ranks=[RANK])
        self.assertEqual(result["ranks"][RANK], [{"series_id": sid} for sid in ids[:50]])
        self.assertEqual(result["rank_scope"], {RANK: 50})
        self.assertFalse(result["partial"])
        supported = [sid for i, sid in enumerate(ids[:50]) if i % 7 != 0 and i % 11 != 0]
        self.assertEqual(result["detail_requests"], len(supported))
        self.assertEqual(result["catalog_requests"], 5)
        self.assertTrue({x["series_id"] for x in result["items"]}.issubset(ids[:50]))
        self.assertEqual(len(session.calls), 5)

    def test_cached_feed_dates_stop_at_observed_boundary_and_exclude_old_rows(self):
        dates = {SID: "2026-11-10T01:00:00+00:00", SID2: "2026-11-08T01:00:00+00:00"}
        responses = {("feed", "comic-drama", 1): page([row(), row(SID2)], True, 50, "cursor")}
        result, session = self.scan(responses, cached_dates=dates, refresh_ids=[SID, SID2, SID3], known_ids=[SID])
        self.assertEqual([x["series_id"] for x in result["items"]], [SID])
        self.assertEqual([x["series_id"] for x in result["updates"]], [SID])
        self.assertEqual(result["updates"][0]["episode_count"], 166)
        self.assertEqual(result["premiere_dates"], dates)
        self.assertEqual((result["detail_requests"], result["cache_date_hits"]), (1, 2))
        self.assertEqual(result["feed_scope"]["comic-drama"]["stop"], "verified-page-boundary")
        self.assertFalse(result["feed_scope"]["comic-drama"]["history_complete"])
        self.assertIn("chưa kiểm tra", result["coverage_note"])
        self.assertEqual(len(session.calls), 2)

    def test_known_rank_stats_are_refreshed_without_a_duplicate_selected_range_request(self):
        result, _ = self.scan({("rank", RANK, 1): page([row()], rank=True)}, ranks=[RANK],
                              refresh_ids=[SID], known_ids=[SID])
        self.assertEqual(result["detail_requests"], 1)
        self.assertEqual(result["items"][0]["collects"], 150)
        self.assertEqual(result["updates"][0]["episode_count"], 166)

    def test_today_feed_continues_beyond_two_pages_before_observed_old_boundary(self):
        ids = [str(int(SID)+i) for i in range(4)]
        dates = {sid: "2026-11-10T01:00:00+00:00" for sid in ids[:3]}
        dates[ids[3]] = "2026-11-08T01:00:00+00:00"
        responses = {("feed", "comic-drama", n+1): page([row(sid)], True, (n+1)*50, "cursor")
                     for n, sid in enumerate(ids)}
        result, session = self.scan(responses, cached_dates=dates)
        self.assertEqual([x["series_id"] for x in result["items"]], ids[:3])
        self.assertEqual(result["feed_scope"]["comic-drama"]["pages"], 4)
        self.assertEqual(result["feed_scope"]["comic-drama"]["stop"], "verified-page-boundary")
        self.assertFalse(result["partial"])
        self.assertEqual(result["detail_requests"], 3)
        self.assertEqual(len(session.calls), 5)

    def test_cached_and_new_feed_stats_are_requested_once_and_shared_with_ranking(self):
        calls = []
        def detail(sid, *_):
            calls.append(sid)
            return {"series_id": sid, "visible_at": "2026-11-10T02:00:00+00:00", "episode_count": 175}
        result, _ = self.scan({("feed", "comic-drama", 1): page([row(), row(SID2)]),
            ("feed", "ai-drama", 1): page([row(SID2)]),
            ("rank", RANK, 1): page([row(SID2)], rank=True)}, ranks=[RANK],
            cached_dates={SID: "2026-11-10T01:00:00+00:00"}, details=detail)
        self.assertCountEqual(calls, [SID, SID2])
        self.assertEqual(result["detail_requests"], 2)
        self.assertEqual(result["cache_date_hits"], 1)
        item = next(x for x in result["items"] if x["series_id"] == SID2)
        self.assertEqual(item["visible_at"], "2026-11-10T02:00:00+00:00")
        self.assertEqual(item["episode_count"], 175)

    def test_invalid_or_naive_date_cache_does_not_suppress_verification(self):
        for value in ["今日上新", "2026-11-10", "2026-11-10T01:00:00", "1999-01-01T00:00:00Z", True]:
            with self.subTest(value=value):
                result, _ = self.scan({("feed", "comic-drama", 1): page([row()])}, cached_dates={SID: value})
                self.assertEqual(result["detail_requests"], 1)
                self.assertEqual(result["cache_date_hits"], 0)

    def test_unknown_dates_or_order_reversal_cannot_claim_date_boundary(self):
        for dates in [{SID: "2026-11-08T01:00:00Z"},
                      {SID: "2026-11-08T01:00:00Z", SID2: "2026-11-10T01:00:00Z"}]:
            with self.subTest(dates=dates):
                result, session = self.scan({("feed", "comic-drama", 1): page([row(), row(SID2)], True, 50, "cursor")},
                    cached_dates=dates, details=lambda *_: (_ for _ in ()).throw(ValueError()))
                self.assertEqual(len(session.calls), 3)
                self.assertEqual(result["feed_scope"]["comic-drama"]["stop"], "exhausted")

    def test_date_filter_uses_local_calendar_day_not_utc_prefix(self):
        local = datetime(2026, 11, 10, 0, 5).astimezone()
        result, _ = self.scan({("feed", "comic-drama", 1): page([row()])},
            cached_dates={SID: local.astimezone(timezone.utc).isoformat()})
        self.assertEqual(len(result["items"]), 1)
        self.assertEqual(result["release_day"], "2026-11-10")

    def test_old_feed_title_is_still_kept_when_in_requested_ranking(self):
        result, _ = self.scan({("feed", "comic-drama", 1): page([row()]),
            ("rank", RANK, 1): page([row()], rank=True)}, ranks=[RANK],
            cached_dates={SID: "2026-11-08T01:00:00Z"})
        self.assertEqual([x["series_id"] for x in result["items"]], [SID])
        self.assertEqual(result["detail_requests"], 1)

    def test_fresh_feed_count_with_cached_date_is_not_lowered_by_later_rank(self):
        result, _ = self.scan({("feed", "comic-drama", 1): page([row(episode_cnt=180)]),
            ("rank", RANK, 1): page([row(episode_cnt=161)], rank=True)}, ranks=[RANK],
            cached_dates={SID: "2026-11-10T01:00:00Z"})
        self.assertEqual(result["items"][0]["episode_count"], 180)
        self.assertEqual(result["detail_requests"], 1)

    def test_cached_premiere_does_not_freeze_collects_at_first_scan(self):
        count = [80]
        calls = []
        def detail(sid, *_):
            calls.append(sid)
            return {"series_id": sid, "collects": count[0], "visible_at": None, "episode_count": 150}
        dates = {SID: "2026-11-10T01:00:00Z"}
        responses = {("feed", "comic-drama", 1): page([row(episode_cnt=180, play_cnt=900, score=8.8)]),
                     ("rank", RANK, 1): page([row(episode_cnt=161, play_cnt=500, score=7.1)], rank=True)}
        first, _ = self.scan(responses, details=detail, cached_dates=dates, ranks=[RANK])
        count[0] = 150
        second, _ = self.scan(responses, details=detail, cached_dates=dates, ranks=[RANK])
        self.assertEqual([first["items"][0]["collects"], second["items"][0]["collects"]], [80, 150])
        self.assertEqual(calls, [SID, SID])
        self.assertEqual(second["items"][0]["episode_count"], 180)
        self.assertEqual(second["items"][0]["plays"], 900)
        self.assertEqual(second["items"][0]["score"], 8.8)
        self.assertEqual(second["items"][0]["visible_at"], "2026-11-10T01:00:00+00:00")
        self.assertEqual((second["stats_refreshed"], second["collects_refreshed"], second["stats_failed"]), (1, 1, 0))
        self.assertFalse(second["partial"])

    def test_feed_rating_text_survives_missing_detail_rating_and_later_rank(self):
        responses = {("feed", "comic-drama", 1): page([row(score="8.4", play_cnt=900)]),
                     ("rank", RANK, 1): page([row(score="7.1", play_cnt=500)], rank=True)}
        for detail_score, expected in ((None, 8.4), (9.1, 9.1)):
            with self.subTest(detail_score=detail_score):
                result, _ = self.scan(responses, known_ids={SID}, refresh_ids=[SID], ranks=[RANK],
                    cached_dates={SID: "2026-11-10T01:00:00Z"},
                    details=lambda sid, *_: {"series_id": sid, "score": detail_score, "collects": 150,
                                             "likes": 0, "rating_count": 12, "heat": 987654})
                for item in (result["items"][0], result["updates"][0]):
                    self.assertEqual(item["score"], expected)
                    self.assertEqual(item["plays"], 900)
                    self.assertEqual((item["likes"], item["rating_count"], item["heat"]), (0, 12, 987654))

    def test_likes_only_detail_is_reported_as_refreshed_without_inventing_collects(self):
        result, _ = self.scan({("feed", "comic-drama", 1): page([row(score="8.4")])},
            cached_dates={SID: "2026-11-10T01:00:00Z"},
            details=lambda sid, *_: {"series_id": sid, "likes": 0})
        self.assertEqual(result["items"][0]["likes"], 0)
        self.assertIsNone(result["items"][0]["collects"])
        self.assertEqual((result["stats_refreshed"], result["stats_failed"], result["collects_missing"]), (1, 0, 1))

    def test_absent_known_selected_day_is_refreshed_after_catalogue_without_creating_an_item(self):
        order = []
        session = FakeSession({})
        original_page = session.page
        def catalogue(*args):
            order.append(args[:2])
            return original_page(*args)
        session.page = catalogue
        def detail(sid, *_):
            order.append(sid)
            return {"series_id": sid, "collects": 150, "visible_at": None}
        started = datetime.now(timezone.utc)
        with patch.object(app, "_CatalogSession", return_value=session), \
                patch.object(app, "_detail_metadata", side_effect=detail), patch.object(app, "DETAIL_INTERVAL", 0):
            result = app.read_app({SID}, refresh_ids=[SID, SID, SID2],
                                  today=date(2026, 11, 13), day_from=date(2026, 11, 8), day_to=date(2026, 11, 8),
                                  cached_dates={SID: "2026-11-08T01:00:00Z"})
        self.assertEqual(result["items"], [])
        observed = result["updates"][0]["metric_observed_at"]
        self.assertLessEqual(started, datetime.fromisoformat(observed))
        self.assertLessEqual(datetime.fromisoformat(observed), datetime.now(timezone.utc))
        self.assertEqual(result["updates"], [{"series_id": SID, "collects": 150,
            "visible_at": "2026-11-08T01:00:00+00:00", "metric_observed_at": observed}])
        self.assertEqual((result["detail_requests"], result["stats_refreshed"]), (1, 1))
        self.assertEqual(result["release_day"], "2026-11-08")
        self.assertEqual(order, [("feed", "comic-drama"), ("feed", "ai-drama"), SID])
        self.assertTrue(session.closed)

    def test_explicit_refresh_cannot_lower_newer_list_count_when_updates_are_saved_last(self):
        result, _ = self.scan({("feed", "comic-drama", 1): page([row(episode_cnt=180, play_cnt=900, score=8.8)])},
                              known_ids=[SID], refresh_ids=[SID], cached_dates={SID: "2026-11-10T01:00:00Z"},
                              details=lambda sid, *_: {"series_id": sid, "episode_count": 130,
                                                       "collects": 150, "visible_at": None})
        self.assertEqual(result["detail_requests"], 1)
        self.assertEqual(result["items"][0]["episode_count"], 180)
        self.assertEqual(result["updates"][0]["episode_count"], 180)
        self.assertEqual(result["updates"][0]["collects"], 150)
        self.assertEqual(result["updates"][0]["plays"], 900)
        saved = {"episode_count": 120, "collects": 80}
        for record in result["items"] + result["updates"]:
            saved.update({k: v for k, v in record.items() if v is not None})
        self.assertEqual((saved["episode_count"], saved["collects"]), (180, 150))

    def test_historical_inclusive_range_walks_until_day_from_and_refreshes_only_its_cached_feed_rows(self):
        ids = [str(int(SID)+i) for i in range(5)]
        days = [13, 9, 8, 6, 5]
        dates = {sid: f"2026-11-{day:02d}T01:00:00Z" for sid, day in zip(ids, days)}
        responses = {("feed", "comic-drama", n+1): page([row(sid)], True, (n+1)*50, "cursor")
                     for n, sid in enumerate(ids)}
        result, session = self.scan(responses, cached_dates=dates, today=date(2026, 11, 13),
                                    day_from=date(2026, 11, 8), day_to=date(2026, 11, 9))
        self.assertEqual([item["series_id"] for item in result["items"]], ids[1:3])
        self.assertEqual(result["detail_requests"], 2)
        self.assertEqual(result["feed_scope"]["comic-drama"]["pages"], 4)
        self.assertNotIn(("feed", "comic-drama", 5), [call[:3] for call in session.calls])
        self.assertEqual((result["release_day_from"], result["release_day_to"]), ("2026-11-08", "2026-11-09"))
        self.assertIn("chưa kiểm tra", result["coverage_note"])

    def test_detail_failure_preserves_cached_date_and_new_list_metrics_without_exposing_error_text(self):
        result, _ = self.scan({("feed", "comic-drama", 1): page([row(episode_cnt=180, play_cnt=1000)])},
                              cached_dates={SID: "2026-11-10T01:00:00Z"},
                              details=lambda *_: (_ for _ in ()).throw(RuntimeError("PRIVATE_SOURCE_URL")))
        self.assertEqual(result["items"][0]["visible_at"], "2026-11-10T01:00:00+00:00")
        self.assertEqual(result["items"][0]["episode_count"], 180)
        self.assertEqual(result["items"][0]["plays"], 1000)
        self.assertIsNone(result["items"][0]["collects"])
        self.assertEqual((result["stats_refreshed"], result["stats_failed"], result["collects_missing"]), (0, 1, 1))
        self.assertTrue(result["partial"])
        self.assertNotIn("PRIVATE_SOURCE_URL", json.dumps(result))

    def test_valid_stats_without_premiere_are_retained_and_unknown_date_reported(self):
        result, _ = self.scan({("feed", "comic-drama", 1): page([row()])},
                              details=lambda sid, *_: {"series_id": sid, "collects": 150, "visible_at": None})
        self.assertEqual(result["items"][0]["collects"], 150)
        self.assertIsNone(result["items"][0]["visible_at"])
        self.assertEqual(result["stats_refreshed"], 1)
        self.assertEqual(result["stats_failed"], 0)
        self.assertTrue(result["partial"])

    def test_metric_observation_is_local_utc_and_ignores_supplied_timestamp(self):
        observed = datetime(2026, 11, 25, 3, 4, 5, 123456, tzinfo=timezone.utc)
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return observed.astimezone(tz) if tz else observed.replace(tzinfo=None)
        supplied = {"series_id": SID, "score": 8.4, "collects": 150,
                    "visible_at": "2026-11-10T01:00:00Z",
                    "metric_observed_at": "2099-01-01T00:00:00Z"}
        published = []
        with patch.object(app, "datetime", Clock):
            result, _ = self.scan({("feed", "comic-drama", 1): page([row()])},
                content_types=["comic-drama"], details=lambda *_: supplied,
                on_items=lambda items: published.extend(items))
        expected = observed.isoformat(timespec="microseconds")
        self.assertEqual(result["items"][0]["metric_observed_at"], expected)
        self.assertEqual(published[0]["metric_observed_at"], expected)
        self.assertEqual(datetime.fromisoformat(expected).utcoffset(), timedelta(0))
        self.assertEqual(supplied["metric_observed_at"], "2099-01-01T00:00:00Z")

    def test_metric_observation_survives_later_rank_merge_and_long_old_refresh(self):
        first = datetime(2026, 11, 25, 3, 4, 5, 123456, tzinfo=timezone.utc)
        later = first + timedelta(minutes=90)
        current = [first]
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return current[0].astimezone(tz) if tz else current[0].replace(tzinfo=None)
        published = []
        def receive(items):
            published.extend(items)
            current[0] = later
        def detail(sid, *_):
            return {"series_id": sid, "visible_at": "2026-11-10T01:00:00Z",
                    "score": 8.4, "collects": 150}
        with patch.object(app, "datetime", Clock):
            result, _ = self.scan({
                ("feed", "comic-drama", 1): page([row(score="8.1")]),
                ("rank", RANK, 1): page([row(score="7.2",
                    metric_observed_at="2099-01-01T00:00:00Z")], rank=True)},
                content_types=["comic-drama"], ranks=[RANK], known_ids=[SID2],
                refresh_ids=[SID2], cached_dates={SID2: "2026-11-10T01:00:00Z"},
                details=detail, on_items=receive)
        fresh = result["items"][0]
        self.assertEqual(fresh["score"], 8.4)
        self.assertEqual(fresh["metric_observed_at"], first.isoformat(timespec="microseconds"))
        self.assertTrue(published)
        self.assertTrue(all(item["metric_observed_at"] == fresh["metric_observed_at"]
                            for item in published if item["series_id"] == SID))
        saved = next(item for item in result["updates"] if item["series_id"] == SID2)
        self.assertEqual(saved["metric_observed_at"], later.isoformat(timespec="microseconds"))
        self.assertEqual(result["detail_requests"], 2)

    def test_failed_detail_does_not_stamp_unverified_list_metrics(self):
        result, _ = self.scan({("feed", "comic-drama", 1): page([
            row(score="8.1", metric_observed_at="2099-01-01T00:00:00Z")])},
            content_types=["comic-drama"], cached_dates={SID: "2026-11-10T01:00:00Z"},
            details=lambda *_: {"series_id": SID2, "score": 8.4,
                                "metric_observed_at": "2099-01-01T00:00:00Z"})
        self.assertNotIn("metric_observed_at", result["items"][0])
        self.assertEqual(result["items"][0]["score"], 8.1)
        self.assertEqual(result["stats_failed"], 1)

    def test_wrong_detail_sid_does_not_update_existing_or_create_foreign_row(self):
        result, _ = self.scan({("feed", "comic-drama", 1): page([row()])}, known_ids=[SID], refresh_ids=[SID],
                              cached_dates={SID: "2026-11-10T01:00:00Z"},
                              details=lambda *_: {"series_id": SID2, "collects": 999, "episode_count": 999})
        self.assertEqual(result["updates"], [])
        self.assertEqual([item["series_id"] for item in result["items"]], [SID])
        self.assertIsNone(result["items"][0]["collects"])
        self.assertEqual(result["stats_failed"], 1)

    def test_detail_provider_rate_limit_stops_more_requests_and_rank_work(self):
        ids = [str(int(SID)+i) for i in range(8)]
        dates = {sid: "2026-11-10T01:00:00Z" for sid in ids}
        for status in (429, 503):
            calls = []
            def detail(sid, *_):
                calls.append(sid)
                raise HTTPError("https://private.invalid/?token=SECRET", status, "rate limited", {}, None)
            with self.subTest(status=status):
                result, session = self.scan({("feed", "comic-drama", 1): page([row(sid) for sid in ids]),
                                            ("rank", RANK, 1): page([row()], rank=True)},
                                           cached_dates=dates, details=detail, ranks=[RANK])
                self.assertLessEqual(len(calls), 3)
                self.assertEqual(result["ranks"], {})
                self.assertTrue(all(call[0] != "rank" for call in session.calls))
                self.assertEqual(result["stats_failed"], len(calls))
                self.assertEqual(result["stats_deferred"], len(ids)-len(calls))
                self.assertEqual(result["provider_stop_reason"], "rate-limit")
                self.assertFalse(result["deadline_exceeded"])
                self.assertNotIn("SECRET", json.dumps(result))
                self.assertTrue(result["partial"])

    def test_cancel_during_detail_refresh_closes_session_and_returns_no_partial_result(self):
        cancel = threading.Event()
        session = FakeSession({("feed", "comic-drama", 1): page([row(), row(SID2)])})
        def detail(_sid, signal, _deadline):
            cancel.set()
            self.assertTrue(signal.is_set())
            raise app.DiscoveryCancelled("stopped")
        with patch.object(app, "_CatalogSession", return_value=session), patch.object(app, "_detail_metadata", side_effect=detail), \
                patch.object(app, "DETAIL_INTERVAL", 0), self.assertRaises(app.DiscoveryCancelled):
            app.read_app(set(), cancel=cancel, today=date(2026, 11, 10))
        self.assertTrue(session.closed)

    def test_feed_and_rank_publish_new_films_before_slow_saved_refresh(self):
        old_started, release_old = threading.Event(), threading.Event()
        published, results, failures, order = [], [], [], []
        session = FakeSession({("feed", "comic-drama", 1): page([row(), row(SID2)]),
                               ("rank", RANK, 1): page([row(SID3)], rank=True)})
        def detail(sid, *_):
            order.append(sid)
            if sid == SID:
                old_started.set()
                release_old.wait(2)
            return {"series_id": sid, "visible_at": "2026-11-10T01:00:00Z", "collects": 150}
        def scan():
            try:
                results.append(app.read_app({SID}, refresh_ids=[SID], ranks=[RANK],
                    cached_dates={SID: "2026-11-10T01:00:00Z"}, today=date(2026, 11, 10),
                    on_items=lambda rows: published.extend(rows)))
            except BaseException as exc:
                failures.append(exc)
        with patch.object(app, "_CatalogSession", return_value=session), \
                patch.object(app, "_detail_metadata", side_effect=detail), patch.object(app, "DETAIL_INTERVAL", 0):
            thread = threading.Thread(target=scan)
            thread.start()
            try:
                self.assertTrue(old_started.wait(2))
                self.assertEqual({item["series_id"] for item in published}, {SID, SID2, SID3})
                self.assertEqual(order, [SID2, SID3, SID])
                self.assertEqual([call[:2] for call in session.calls],
                    [("feed", "comic-drama"), ("feed", "ai-drama"), ("rank", RANK)])
            finally:
                release_old.set()
                thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(failures, [])
        self.assertEqual(results[0]["updates"][0]["collects"], 150)

    def test_incremental_feed_copies_only_scoped_nonportrait_rows(self):
        unknown = "7709999999999999999"
        batches = []
        def receive(rows):
            batches.append(copy.deepcopy(rows))
            for item in rows:
                item["title"] = "MUTATED"
                item["tags"].append("MUTATED")
        def detail(sid, *_):
            if sid == unknown:
                raise ValueError("no premiere")
            return {"series_id": sid, "collects": 150}
        result, _ = self.scan({("feed", "comic-drama", 1): page([
            row(), row(SID2), row(SID3, vertical=True), row(unknown)])},
            known_ids=[SID, SID2], cached_dates={SID: "2026-11-10T01:00:00Z", SID2: "2026-11-08T01:00:00Z"},
            details=detail, on_items=receive)
        self.assertEqual(len(batches), 1)
        self.assertEqual({item["series_id"] for item in batches[0]}, {SID, unknown})
        self.assertIsNone(next(item for item in batches[0] if item["series_id"] == unknown)["visible_at"])
        self.assertEqual(next(item for item in batches[0] if item["series_id"] == SID)["visible_at"],
                         "2026-11-10T01:00:00+00:00")
        self.assertNotIn("MUTATED", json.dumps(result))

    def test_incremental_save_errors_propagate_instead_of_becoming_source_warnings(self):
        for error in (RuntimeError("save failed"), app.DiscoveryCancelled("save cancelled")):
            for ranking in (False, True):
                responses = ({("rank", RANK, 1): page([row()], rank=True)} if ranking
                             else {("feed", "comic-drama", 1): page([row()])})
                with self.subTest(error=type(error).__name__, ranking=ranking):
                    with self.assertRaises(type(error)) as caught:
                        self.scan(responses, ranks=[RANK] if ranking else [],
                                  on_items=lambda _rows: (_ for _ in ()).throw(error))
                    self.assertIs(caught.exception, error)

    def test_cancel_from_incremental_callback_prevents_later_source_and_old_refresh(self):
        cancel = threading.Event()
        details, batches = [], []
        def receive(rows):
            batches.append(rows)
            cancel.set()
        def detail(sid, *_):
            details.append(sid)
            return {"series_id": sid, "visible_at": "2026-11-10T01:00:00Z", "collects": 150}
        session = FakeSession({("feed", "comic-drama", 1): page([row(SID2)], True, 50, "cursor")})
        with patch.object(app, "_CatalogSession", return_value=session), \
                patch.object(app, "_detail_metadata", side_effect=detail), patch.object(app, "DETAIL_INTERVAL", 0):
            with self.assertRaises(app.DiscoveryCancelled):
                app.read_app({SID}, refresh_ids=[SID], ranks=[RANK], cancel=cancel,
                    cached_dates={SID: "2026-11-10T01:00:00Z"}, today=date(2026, 11, 10), on_items=receive)
        self.assertEqual(details, [SID2])
        self.assertEqual(len(batches), 1)
        self.assertEqual(len(session.calls), 1)
        self.assertTrue(session.closed)

    def test_deadline_defers_unattempted_old_stats_without_claiming_provider_limit(self):
        old_ids = [str(int(SID)+i) for i in range(8)]
        clock, published = [0.0], []
        def detail(sid, *_):
            if sid in old_ids:
                clock[0] = 2.0
            return {"series_id": sid, "visible_at": "2026-11-10T01:00:00Z", "collects": 150}
        with patch.object(app.time, "monotonic", side_effect=lambda: clock[0]):
            result, _ = self.scan({("feed", "comic-drama", 1): page([row(SID2)])},
                known_ids=old_ids, refresh_ids=old_ids, timeout=1, details=detail,
                cached_dates={sid: "2026-11-10T01:00:00Z" for sid in old_ids},
                on_items=lambda rows: published.extend(rows))
        self.assertEqual([item["series_id"] for item in published], [SID2])
        self.assertEqual(result["stats_failed"], 0)
        self.assertEqual(result["stats_deferred"], 7)
        self.assertEqual(result["detail_requests"], 2)
        self.assertTrue(result["deadline_exceeded"])
        self.assertEqual(result["provider_stop_reason"], "")
        self.assertNotIn("yêu cầu chờ", " ".join(result["errors"]))
        self.assertTrue(result["partial"])

    def test_day_scan_skips_known_old_ranking_metrics_but_checks_unknown_premieres(self):
        calls = []
        def detail(sid, *_):
            calls.append(sid)
            return {"series_id": sid, "visible_at": "2026-11-08T01:00:00Z", "collects": 150}
        result, _ = self.scan({("rank", RANK, 1): page([row(), row(SID2)], rank=True)},
            ranks=[RANK], known_ids=[SID], cached_dates={SID: "2026-11-08T01:00:00Z"},
            details=detail, refresh_rank_stats=False)
        self.assertEqual(calls, [SID2])
        self.assertEqual(result["stats_deferred"], 0)
        self.assertEqual({item["series_id"] for item in result["items"]}, {SID, SID2})
        self.assertIsNone(next(item for item in result["items"] if item["series_id"] == SID)["collects"])

    def test_selected_content_types_limit_both_feeds_and_ranking_requests(self):
        ai_rank = "ai_playlet_new_rank"
        ai_page = page([row(SID2)], rank=True)
        ai_page.update(selected="ai_playlet", sub_selected=ai_rank)
        responses = {("feed", "comic-drama", 1): page([row()]),
                     ("feed", "ai-drama", 1): page([row(SID2)]),
                     ("rank", RANK, 1): page([row()], rank=True),
                     ("rank", ai_rank, 1): ai_page}
        for content_type, rank, sid in (("comic-drama", RANK, SID), ("ai-drama", ai_rank, SID2)):
            with self.subTest(content_type=content_type):
                result, session = self.scan(responses, ranks=[RANK, ai_rank], content_types=[content_type])
                self.assertEqual([call[:2] for call in session.calls], [("feed", content_type), ("rank", rank)])
                self.assertEqual(set(result["ranks"]), {rank})
                self.assertEqual([item["series_id"] for item in result["items"]], [sid])
                self.assertEqual(result["items"][0]["content_type"], content_type)
                self.assertFalse(result["partial"])

    def test_invalid_content_scope_does_not_start_a_catalogue_session(self):
        for content_types in ([], (), "comic-drama", ["unknown"], ["comic-drama", None]):
            with self.subTest(content_types=content_types), patch.object(app, "_CatalogSession") as session:
                with self.assertRaises(ValueError):
                    app.read_app(set(), content_types=content_types)
                session.assert_not_called()

    def test_partial_feed_reports_safe_timeout_and_page_counts(self):
        responses = {("feed", "comic-drama", 1): page([row()], True, 50, "cursor"),
                     ("feed", "comic-drama", 2): app.DiscoveryError("PRIVATE_SOURCE_URL", reason="timeout")}
        result, _ = self.scan(responses)
        self.assertEqual(result["feed_scope"]["comic-drama"],
                         {"stop": "partial", "reason": "timeout", "pages": 1, "history_complete": False})
        self.assertIn("nguồn phản hồi quá chậm", " ".join(result["errors"]))
        self.assertNotIn("PRIVATE_SOURCE_URL", json.dumps(result))

    def test_partial_feed_distinguishes_page_limit_from_unknown_source_errors(self):
        result, _ = self.scan({("feed", "comic-drama", 1): page([row()], True, 50, "cursor"),
                               ("feed", "ai-drama", 1): RuntimeError("PRIVATE_SOURCE_URL")}, max_feed_pages=1)
        self.assertEqual(result["feed_scope"]["comic-drama"]["reason"], "page-limit")
        self.assertEqual(result["feed_scope"]["comic-drama"]["pages"], 1)
        self.assertEqual(result["feed_scope"]["ai-drama"]["reason"], "source-error")
        self.assertEqual(result["feed_scope"]["ai-drama"]["pages"], 0)
        self.assertNotIn("PRIVATE_SOURCE_URL", json.dumps(result))

    def test_filtered_unknown_rows_skip_details_without_hiding_later_matching_page(self):
        calls, published = [], []
        old = str(int(SID)+99)
        def detail(sid, *_):
            calls.append(sid)
            return {"series_id": sid, "visible_at": "2026-11-10T01:00:00Z", "collects": 150}
        result, session = self.scan({
            ("feed", "comic-drama", 1): page([row(labels=["甜宠"]), row(SID3, episode_cnt=80), row(old)], True, 50, "cursor"),
            ("feed", "comic-drama", 2): page([row(SID2, episode_cnt=100)])},
            content_types=["comic-drama"], excluded_genres=["甜宠"], over_80_episodes=True,
            known_ids=[old], cached_dates={old: "2026-11-08T01:00:00Z"},
            details=detail, on_items=lambda rows: published.extend(rows))
        self.assertEqual(calls, [SID2])
        self.assertEqual([call[2] for call in session.calls], [1, 2])
        self.assertEqual([item["series_id"] for item in published], [SID2])
        self.assertEqual([item["series_id"] for item in result["items"]], [SID2])
        self.assertEqual((result["stats_failed"], result["stats_deferred"]), (0, 0))
        self.assertFalse(result["partial"])

    def test_filtered_cached_rows_still_prove_source_date_boundary(self):
        calls = []
        def detail(sid, *_):
            calls.append(sid)
            return {"series_id": sid, "collects": 150}
        result, session = self.scan({("feed", "comic-drama", 1):
            page([row(SID2), row(labels=["甜宠"])], True, 50, "cursor")},
            content_types=["comic-drama"], excluded_genres=["甜宠"], known_ids=[SID, SID2],
            cached_dates={SID: "2026-11-08T01:00:00Z", SID2: "2026-11-10T01:00:00Z"}, details=detail)
        self.assertEqual(calls, [SID2])
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(result["feed_scope"]["comic-drama"]["stop"], "verified-page-boundary")
        self.assertEqual([item["series_id"] for item in result["items"]], [SID2])

    def test_unknown_preview_filters_are_verified_before_publishing_matching_full_metadata(self):
        calls, published = [], []
        def detail(sid, *_):
            calls.append(sid)
            return {"series_id": sid, "title": "Needle hero", "tags": ["玄幻"], "episode_count": 100,
                    "collects": 150 if sid == SID else 50, "visible_at": "2026-11-10T01:00:00Z"}
        result, _ = self.scan({("feed", "comic-drama", 1):
            page([row(labels=[], episode_cnt=None), row(SID2, labels=[], episode_cnt=None)])},
            content_types=["comic-drama"], query="Needle", genre="玄幻", over_80_episodes=True,
            over_100_collects=True, details=detail, on_items=lambda rows: published.extend(rows))
        self.assertCountEqual(calls, [SID, SID2])
        self.assertEqual([item["series_id"] for item in result["items"]], [SID])
        self.assertEqual([item["series_id"] for item in published], [SID])
        self.assertEqual(published[0]["collects"], 150)

    def test_rank_filters_skip_details_without_changing_source_rank_positions(self):
        calls = []
        def detail(sid, *_):
            calls.append(sid)
            return {"series_id": sid, "collects": 150, "visible_at": "2026-11-10T01:00:00Z"}
        result, _ = self.scan({("rank", RANK, 1): page([row(labels=["甜宠"]), row(SID2)], rank=True)},
            ranks=[RANK], excluded_genres=["甜宠"], details=detail)
        self.assertEqual(calls, [SID2])
        self.assertEqual(result["ranks"][RANK], [{"series_id": SID}, {"series_id": SID2}])
        self.assertEqual([item["series_id"] for item in result["items"]], [SID2])
        self.assertEqual((result["stats_failed"], result["stats_deferred"]), (0, 0))

    def test_fresh_preview_exclusion_prevents_stale_explicit_refresh(self):
        result, _ = self.scan({("feed", "comic-drama", 1): page([row(labels=["甜宠"])])},
            known_ids=[SID], refresh_ids=[SID], cached_dates={SID: "2026-11-10T01:00:00Z"},
            excluded_genres=["甜宠"], details=lambda *_: self.fail("Excluded film must not request details"))
        self.assertEqual(result["detail_requests"], 0)
        self.assertEqual((result["stats_failed"], result["stats_deferred"]), (0, 0))
        self.assertEqual(result["items"], [])
        self.assertEqual(result["updates"], [])

    def test_saved_hidden_genre_skips_known_card_missing_that_preview_label(self):
        result, _ = self.scan({("feed", "comic-drama", 1): page([row(labels=["脑洞"])])},
            known_ids=[SID], refresh_ids=[SID], cached_dates={SID: "2026-11-10T01:00:00Z"},
            excluded_genres=["甜宠"], cached_items={SID: {"title": "saved title", "tags": ["甜宠"]}},
            details=lambda *_: self.fail("Saved hidden genre must prevent a repeated detail request"))
        self.assertEqual(result["detail_requests"], 0)
        self.assertEqual((result["stats_failed"], result["stats_deferred"]), (0, 0))
        self.assertEqual(result["items"], [])

    def test_saved_count_does_not_hide_current_unknown_count_and_new_ids_ignore_cache(self):
        calls = []
        def detail(sid, *_):
            calls.append(sid)
            return {"series_id": sid, "collects": 200, "episode_count": 100,
                    "tags": ["脑洞"], "visible_at": "2026-11-10T01:00:00Z"}
        result, _ = self.scan({("feed", "comic-drama", 1):
            page([row(labels=[], episode_cnt=None), row(SID2, labels=[], episode_cnt=None)])},
            known_ids=[SID], cached_dates={SID: "2026-11-10T01:00:00Z"},
            cached_items={SID: {"tags": [], "episode_count": 5, "collects": 1},
                          SID2: {"tags": ["甜宠"]}}, excluded_genres=["甜宠"],
            over_80_episodes=True, over_100_collects=True, details=detail)
        self.assertCountEqual(calls, [SID, SID2])
        self.assertEqual({item["series_id"] for item in result["items"]}, {SID, SID2})

    def test_ranking_only_scope_does_not_open_or_read_feed_session(self):
        session = FakeSession({("rank", RANK, 1): page([row()], rank=True)})
        with patch.object(app, "_CatalogSession", return_value=session) as factory, \
                patch.object(app, "_detail_metadata", return_value={"series_id": SID, "collects": 150}), \
                patch.object(app, "DETAIL_INTERVAL", 0):
            result = app.read_app(set(), ranks=[RANK], include_feeds=False, content_types=["comic-drama"])
        self.assertEqual(factory.call_count, 1)
        self.assertEqual([call[:2] for call in session.calls], [("rank", RANK)])
        self.assertEqual(result["feed_scope"], {})
        self.assertEqual(set(result["ranks"]), {RANK})

    def test_rejected_new_detail_facts_skip_repeat_request_and_preserve_date_evidence(self):
        raw = row(labels=["脑洞"])
        known = set()
        result, _ = self.scan({("feed", "comic-drama", 1): page([raw])}, known_ids=known,
            content_types=["comic-drama"], excluded_genres=["甜宠"],
            details=lambda sid, *_: {"series_id": sid, "title": "Full title", "tags": ["甜宠"],
                "collects": 250, "score": 9.2, "episode_count": 200, "visible_at": "2026-11-10T01:00:00Z"})
        self.assertEqual(result["items"], [])
        fact = result["filter_facts"][SID]
        self.assertEqual(set(fact), {"tags", "preview_signature", "visible_at", "content_type", "observed_at"})
        self.assertEqual(fact["preview_signature"], app._preview_signature(app.normalise(raw, "comic-drama")))
        cached = copy.deepcopy(result["filter_facts"])
        second, session = self.scan({("feed", "comic-drama", 1):
            page([raw, row(SID2)], True, 50, "cursor")}, known_ids=[SID2],
            cached_dates={SID2: "2026-11-08T01:00:00Z"}, content_types=["comic-drama"],
            excluded_genres=["甜宠"], cached_filter_facts=cached,
            details=lambda *_: self.fail("Unchanged excluded new film must reuse its recent genre facts"))
        self.assertEqual(second["detail_requests"], 0)
        self.assertEqual((second["stats_failed"], second["stats_deferred"]), (0, 0))
        self.assertEqual(second["premiere_dates"][SID], fact["visible_at"])
        self.assertEqual(second["feed_scope"]["comic-drama"]["stop"], "verified-page-boundary")
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(second["filter_facts"], {})
        self.assertEqual(cached, result["filter_facts"])
        self.assertEqual(known, set())

    def test_cached_facts_never_reject_required_genre_query_or_unknown_current_counts(self):
        raw = row(labels=[], episode_cnt=None)
        fact = {"tags": ["甜宠"], "preview_signature": app._preview_signature(app.normalise(raw, "comic-drama")),
                "visible_at": "2026-11-10T01:00:00Z", "content_type": "comic-drama",
                "observed_at": datetime.now(timezone.utc).isoformat(), "collects": 1, "episode_count": 1}
        calls = []
        def detail(sid, *_):
            calls.append(sid)
            return {"series_id": sid, "title": "Needle hero", "tags": ["玄幻"], "collects": 200,
                    "episode_count": 100, "visible_at": "2026-11-10T01:00:00Z"}
        result, _ = self.scan({("feed", "comic-drama", 1): page([raw])},
            content_types=["comic-drama"], cached_filter_facts={SID: fact}, query="Needle", genre="玄幻",
            over_80_episodes=True, over_100_collects=True, details=detail)
        self.assertEqual(calls, [SID])
        self.assertEqual([item["series_id"] for item in result["items"]], [SID])
        self.assertEqual(result["items"][0]["collects"], 200)
        self.assertEqual(result["filter_facts"][SID]["tags"], ["玄幻"])
        self.assertNotIn("collects", result["filter_facts"][SID])

    def test_stale_changed_or_out_of_scope_filter_facts_cannot_skip_new_detail(self):
        raw = row(labels=["脑洞"])
        fact = {"tags": ["甜宠"], "preview_signature": app._preview_signature(app.normalise(raw, "comic-drama")),
                "visible_at": "2026-11-10T01:00:00Z", "content_type": "comic-drama",
                "observed_at": datetime.now(timezone.utc).isoformat()}
        invalid = [{"observed_at": (datetime.now(timezone.utc)-timedelta(hours=2)).isoformat()},
                   {"observed_at": (datetime.now(timezone.utc)+timedelta(minutes=1)).isoformat()},
                   {"observed_at": "2026-11-25T00:00:00"}, {"preview_signature": "changed"},
                   {"content_type": "ai-drama"}, {"visible_at": "2026-11-09T01:00:00Z"},
                   {"tags": "甜宠"}]
        for changed in invalid:
            calls = []
            def detail(sid, *_):
                calls.append(sid)
                return {"series_id": sid, "tags": ["脑洞"], "collects": 150,
                        "visible_at": "2026-11-10T01:00:00Z"}
            with self.subTest(changed=changed):
                result, _ = self.scan({("feed", "comic-drama", 1): page([raw])},
                    content_types=["comic-drama"], excluded_genres=["甜宠"],
                    cached_filter_facts={SID: {**fact, **changed}}, details=detail)
                self.assertEqual(calls, [SID])
                self.assertEqual([item["series_id"] for item in result["items"]], [SID])

    def test_changed_preview_cannot_reuse_excluded_genre_facts(self):
        original = row(labels=["脑洞"])
        fact = {"tags": ["甜宠"], "preview_signature": app._preview_signature(app.normalise(original, "comic-drama")),
                "visible_at": "2026-11-10T01:00:00Z", "content_type": "comic-drama",
                "observed_at": datetime.now(timezone.utc).isoformat()}
        result, _ = self.scan({("feed", "comic-drama", 1): page([row(title="New preview", labels=["玄幻"])])},
            content_types=["comic-drama"], excluded_genres=["甜宠"], cached_filter_facts={SID: fact},
            details=lambda sid, *_: {"series_id": sid, "tags": ["玄幻"], "collects": 150,
                                     "visible_at": "2026-11-10T01:00:00Z"})
        self.assertEqual(result["detail_requests"], 1)
        self.assertEqual([item["series_id"] for item in result["items"]], [SID])

    def test_full_scan_passes_twenty_pages_ten_minutes_and_sampled_old_date_boundary(self):
        ids = [str(int(SID)+i) for i in range(22)]
        dates = {sid: "2026-11-08T01:00:00Z" for sid in ids[:-1]}
        dates[ids[-1]] = "2026-11-10T01:00:00Z"
        responses = {("feed", "comic-drama", i+1):
            page([row(sid)], i < len(ids)-1, (i+1)*100001, "cursor") for i, sid in enumerate(ids)}
        clock = [0.0]
        def progress(_text):
            clock[0] += 40
        with patch.object(app.time, "monotonic", side_effect=lambda: clock[0]):
            result, session = self.scan(responses, known_ids=ids[:-1], cached_dates=dates,
                content_types=["comic-drama"], max_feed_pages=None, timeout=None, progress=progress)
        self.assertEqual(len(session.calls), 22)
        self.assertGreater(session.calls[-1][3], 100000)
        self.assertEqual([item["series_id"] for item in result["items"]], [ids[-1]])
        self.assertEqual(result["feed_scope"]["comic-drama"]["stop"], "exhausted")
        self.assertGreater(result["seconds"], 600)
        self.assertFalse(result["deadline_exceeded"])
        self.assertFalse(result["partial"])

    def test_unrecoverable_catalogue_timeout_stays_partial_after_three_same_page_attempts(self):
        result, session = self.scan({("feed", "comic-drama", 1): page([row()], True, 50, "cursor"),
            ("feed", "comic-drama", 2): app.DiscoveryError("PRIVATE_URL", reason="timeout")},
            content_types=["comic-drama"], max_feed_pages=None, timeout=None)
        self.assertEqual([call[2] for call in session.calls], [1, 2, 2, 2])
        self.assertTrue(all(call[3:6] == (50, "cursor", {SID}) for call in session.calls[1:]))
        self.assertEqual(result["pages"], 1)
        self.assertEqual(result["catalog_requests"], 4)
        self.assertTrue(result["partial"])
        self.assertEqual(result["feed_scope"]["comic-drama"]["reason"], "timeout")
        self.assertNotIn("PRIVATE_URL", json.dumps(result))

    def test_invalid_date_range_is_rejected_before_any_source_session(self):
        with patch.object(app, "_CatalogSession") as session:
            for start, end in ((date(2026, 11, 10), date(2026, 11, 9)), ("2026-11-09", date(2026, 11, 10))):
                with self.subTest(start=start, end=end), self.assertRaises(ValueError):
                    app.read_app(set(), day_from=start, day_to=end)
            session.assert_not_called()

    def test_historical_refresh_reports_recent_catalogue_limit_even_when_feed_is_exhausted(self):
        result, _ = self.scan({}, known_ids=[SID], refresh_ids=[SID], today=date(2026, 11, 13),
                              day_from=date(2026, 10, 1), day_to=date(2026, 10, 1),
                              cached_dates={SID: "2026-10-01T01:00:00Z"},
                              details=lambda sid, *_: {"series_id": sid, "collects": 150})
        self.assertEqual(result["updates"][0]["collects"], 150)
        self.assertEqual(result["updates"][0]["visible_at"], "2026-10-01T01:00:00+00:00")
        self.assertTrue(result["partial"])
        self.assertIn("7 ngày", result["coverage_note"])
        self.assertIn("chưa bảo đảm", result["coverage_note"])

    def test_all_provider_failures_raise_and_do_not_return_false_empty_success(self):
        with self.assertRaises(app.DiscoveryError):
            self.scan({("feed", key, 1): app.DiscoveryError("provider down") for key in app.FEEDS})

    def test_cancel_closes_owned_session_and_discards_partial_result(self):
        cancel = threading.Event()
        session = FakeSession({("feed", "comic-drama", 1): page([row()])}, cancel)
        with patch.object(app, "_CatalogSession", return_value=session), self.assertRaises(app.DiscoveryCancelled):
            app.read_app(set(), cancel=cancel)
        self.assertTrue(session.closed)

    def test_detail_uses_exact_series_premiere_and_latest_count(self):
        body = {"loaderData": {"detail_page": {"seriesDetail": {"series_id": SID,
            "series_name": "测试剧", "first_visible_time": "1700000000", "episode_cnt": 177,
            "series_cover": "https://p3-novel.byteimg.com/cover.image", "series_intro": "简介", "tags": ["玄幻"]},
            "seriesSocialInfo": {"series_favorite_count": 123, "rating": "8.4", "series_like_count": "0",
                                 "rating_count": "27", "hot_score_data": {"score": 987654}}}}}
        raw = ("window._ROUTER_DATA = " + json.dumps(body, ensure_ascii=False) + ";").encode()
        class Opener:
            def open(self, *_args, **_kwargs):
                return io.BytesIO(raw)
        with patch.object(app, "build_opener", return_value=Opener()):
            result = app._detail_metadata(SID, threading.Event(), time.monotonic()+10)
            self.assertEqual(result["episode_count"], 177)
            self.assertEqual(result["first_visible_time"], 1700000000)
            self.assertEqual(result["visible_at"], "2023-11-14T22:13:20+00:00")
            self.assertEqual(result["collects"], 123)
            self.assertEqual((result["score"], result["likes"], result["rating_count"], result["heat"]),
                             (8.4, 0, 27, 987654))
            with self.assertRaises(Exception):
                app._detail_metadata(SID2, threading.Event(), time.monotonic()+10)


class FullCatalogueWalkTests(unittest.TestCase):
    class Cancel:
        def __init__(self, cancel_on_wait=False):
            self.waits, self.stopped, self.cancel_on_wait = [], False, cancel_on_wait

        def is_set(self):
            return self.stopped

        def wait(self, delay):
            self.waits.append(delay)
            self.stopped = self.cancel_on_wait
            return self.stopped

    def read(self, session, cancel=None):
        return app._read_list(session, "feed", "comic-drama", None, lambda _: None, lambda _: None,
                              cancel or self.Cancel(), float("inf"))

    def test_recent_server_exclusions_stay_bounded_while_global_deduplication_remembers_older_ids(self):
        ids = [str(int(SID)+i) for i in range(2201)]
        calls = []
        def response(kind, key, number, offset, session_id, seen):
            calls.append((number, offset, set(seen)))
            if number <= 22:
                return page([row(sid) for sid in ids[(number-1)*100:number*100]], True, number*100001, "cursor")
            return page([row(ids[0]), row(ids[-1])])
        ordered, pages, stop = self.read(SimpleNamespace(page=response))
        self.assertEqual((pages, stop), (23, "exhausted"))
        self.assertEqual([item["series_id"] for item in ordered], ids)
        self.assertEqual(calls[-1][2], set(ids[200:2200]))
        self.assertNotIn(ids[0], calls[-1][2])
        self.assertTrue(all(len(seen) <= app.MAX_RECENT_CATALOG_IDS for _, _, seen in calls))

    def test_transient_errors_retry_same_cursor_with_cancellable_backoff(self):
        for reason in ("timeout", "network", "empty-response"):
            calls, cancel = [], self.Cancel()
            def response(*args):
                calls.append(args)
                if len(calls) < 3:
                    raise app.DiscoveryError("temporary failure", reason=reason)
                return page([row()])
            with self.subTest(reason=reason):
                ordered, pages, stop = self.read(SimpleNamespace(page=response), cancel)
                self.assertEqual(calls, [calls[0]]*3)
                self.assertEqual(cancel.waits, list(app.CATALOG_RETRY_DELAYS))
                self.assertEqual((pages, stop), (1, "exhausted"))
                self.assertEqual(ordered, [{"series_id": SID}])

    def test_cancel_during_retry_backoff_does_not_make_another_request(self):
        calls, cancel = [], self.Cancel(cancel_on_wait=True)
        def response(*args):
            calls.append(args)
            raise app.DiscoveryError("temporary failure", reason="timeout")
        with self.assertRaises(app.DiscoveryCancelled):
            self.read(SimpleNamespace(page=response), cancel)
        self.assertEqual(len(calls), 1)

    def test_rate_limit_and_schema_errors_are_not_retried(self):
        for error in (app.DiscoveryRateLimited("wait"), app.DiscoveryError("schema", reason="schema")):
            calls, cancel = [], self.Cancel()
            def response(*args):
                calls.append(args)
                raise error
            with self.subTest(error=type(error).__name__), self.assertRaises(type(error)):
                self.read(SimpleNamespace(page=response), cancel)
            self.assertEqual(len(calls), 1)
            self.assertEqual(cancel.waits, [])

    def test_unlimited_walk_still_stops_stuck_cursor_as_failure(self):
        with self.assertRaises(app.DiscoveryError) as caught:
            self.read(SimpleNamespace(page=lambda *_: page([row()], True, 0, "cursor")))
        self.assertEqual(caught.exception.reason, "cursor")


class CatalogSessionTimeoutTests(unittest.TestCase):
    def session(self, *, deadline=100):
        session = app._CatalogSession(threading.Event(), deadline)
        session.process = SimpleNamespace(stdin=io.StringIO())
        return session

    def test_response_after_old_thirteen_second_limit_is_accepted(self):
        clock = [0.0]
        session = self.session()
        def receive(timeout):
            if clock[0] == 0:
                clock[0] = 14.0
                raise queue.Empty()
            return json.dumps({"request_id": 1, **page([row()])})
        session.responses = SimpleNamespace(get=receive)
        with patch.object(app.time, "monotonic", side_effect=lambda: clock[0]):
            result = session.page("feed", "comic-drama", 1, 0, "", [])
        self.assertEqual(result["rows"][0]["series_id"], SID)

    def test_catalogue_wait_still_obeys_overall_deadline_and_user_cancel(self):
        for cancel in (False, True):
            clock = [0.0]
            session = self.session(deadline=5)
            def receive(timeout):
                clock[0] = 6.0
                if cancel:
                    session.cancel.set()
                return json.dumps({"request_id": 1, **page([row()])})
            session.responses = SimpleNamespace(get=receive)
            with self.subTest(cancel=cancel), patch.object(app.time, "monotonic", side_effect=lambda: clock[0]):
                with self.assertRaises(app.DiscoveryCancelled if cancel else app.DiscoveryError) as caught:
                    session.page("feed", "comic-drama", 1, 0, "", [])
            if not cancel:
                self.assertEqual(caught.exception.reason, "deadline")

    def test_parent_wait_has_three_second_grace_then_reports_timeout(self):
        clock = [0.0]
        session = self.session()
        def receive(timeout):
            clock[0] = app.CATALOG_REQUEST_TIMEOUT_MS / 1000 + 3.01
            raise queue.Empty()
        session.responses = SimpleNamespace(get=receive)
        with patch.object(app.time, "monotonic", side_effect=lambda: clock[0]):
            with self.assertRaises(app.DiscoveryError) as caught:
                session.page("feed", "comic-drama", 1, 0, "", [])
        self.assertEqual(caught.exception.reason, "timeout")

    def test_transport_timeout_is_safe_and_not_classified_as_user_cancel(self):
        session = self.session(deadline=time.monotonic()+40)
        session.responses.put(json.dumps({"request_id": 1, "ok": False,
            "error": {"code": "ETIMEDOUT", "message": "PRIVATE_SOURCE_URL"}}))
        with self.assertRaises(app.DiscoveryError) as caught:
            session.page("feed", "comic-drama", 1, 0, "", [])
        self.assertNotIsInstance(caught.exception, app.DiscoveryCancelled)
        self.assertEqual(caught.exception.reason, "timeout")
        self.assertNotIn("PRIVATE_SOURCE_URL", str(caught.exception))

    def test_large_walk_request_keeps_recent_ids_within_worker_line_budget(self):
        session = self.session(deadline=time.monotonic()+40)
        ids = [str(10**23+i) for i in range(5000)]
        session.responses.put(json.dumps({"request_id": 1, **page()}))
        session.page("feed", "comic-drama", 5000, 500001, "s"*4096, ids)
        line = session.process.stdin.getvalue()
        request = json.loads(line)
        self.assertEqual(request["seen"], ids[-app.MAX_RECENT_CATALOG_IDS:])
        self.assertLessEqual(len(line.encode("utf-8")), 65536)

    def test_empty_response_with_provider_wait_is_not_a_retryable_transient(self):
        session = self.session(deadline=time.monotonic()+40)
        session.responses.put(json.dumps({"request_id": 1, "ok": False,
            "error": {"code": "EMPTY_RESPONSE", "status": 200, "retry_after_present": True, "retry_after": 60}}))
        with self.assertRaises(app.DiscoveryRateLimited):
            session.page("feed", "comic-drama", 1, 0, "", [])

    def test_temporary_http_errors_retry_same_page_cursor_before_successful_exhaustion(self):
        for status in (500, 502, 504):
            session = self.session(deadline=time.monotonic()+40)
            for response in (
                {"request_id": 1, **page([row()], True, 50, "server-cursor")},
                {"request_id": 2, "ok": False, "error": {"code": "RUNTIME_ERROR", "status": status}},
                {"request_id": 3, **page([row(SID2)])},
            ):
                session.responses.put(json.dumps(response))
            with self.subTest(status=status), patch.object(app, "CATALOG_INTERVAL", 0), \
                    patch.object(app, "CATALOG_RETRY_DELAYS", (0, 0)):
                ordered, pages, stop = app._read_list(session, "feed", "comic-drama", None,
                    lambda _: None, lambda _: None, session.cancel, session.deadline)
            requests = [json.loads(line) for line in session.process.stdin.getvalue().splitlines()]
            self.assertEqual([request["page"] for request in requests], [1, 2, 2])
            for request in requests[1:]:
                self.assertEqual((request["offset"], request["session_id"], request["seen"]),
                                 (50, "server-cursor", [SID]))
            self.assertEqual((pages, stop), (2, "exhausted"))
            self.assertEqual(ordered, [{"series_id": SID}, {"series_id": SID2}])

    def test_repeated_http_502_is_failure_after_three_attempts_not_exhaustion(self):
        session = self.session(deadline=time.monotonic()+40)
        for number in range(1, 4):
            session.responses.put(json.dumps({"request_id": number, "ok": False,
                "error": {"code": "RUNTIME_ERROR", "status": 502, "message": "PRIVATE_SOURCE_URL"}}))
        with patch.object(app, "CATALOG_INTERVAL", 0), patch.object(app, "CATALOG_RETRY_DELAYS", (0, 0)):
            with self.assertRaises(app.DiscoveryError) as caught:
                app._read_list(session, "feed", "comic-drama", None, lambda _: None, lambda _: None,
                               session.cancel, session.deadline)
        self.assertEqual(caught.exception.reason, "network")
        self.assertNotIn("PRIVATE_SOURCE_URL", str(caught.exception))
        requests = [json.loads(line) for line in session.process.stdin.getvalue().splitlines()]
        self.assertEqual(len(requests), 3)
        self.assertTrue(all((request["page"], request["offset"], request["session_id"]) == (1, 0, "")
                            for request in requests))

    def test_http_refusals_and_business_schema_errors_do_not_retry(self):
        for error in ({"code": "RUNTIME_ERROR", "status": 403},
                      {"code": "RUNTIME_ERROR", "status": 429},
                      {"code": "RUNTIME_ERROR", "status": 503},
                      {"code": "BUSINESS_REJECTED"}, {"code": "INVALID_RESPONSE"}):
            session = self.session(deadline=time.monotonic()+40)
            session.responses.put(json.dumps({"request_id": 1, "ok": False, "error": error}))
            with self.subTest(error=error), patch.object(app, "CATALOG_INTERVAL", 0), \
                    patch.object(app, "CATALOG_RETRY_DELAYS", (0, 0)):
                with self.assertRaises(app.DiscoveryError) as caught:
                    app._read_list(session, "feed", "comic-drama", None, lambda _: None, lambda _: None,
                                   session.cancel, session.deadline)
            self.assertEqual(len(session.process.stdin.getvalue().splitlines()), 1)
            self.assertEqual(isinstance(caught.exception, app.DiscoveryRateLimited),
                             error.get("status") in (429, 503))


class ParallelRankTests(unittest.TestCase):
    keys = ["comic_series_hot_play", "comic_series_new_rank", "comic_series_hot_search", "comic_series_hot_rank"]

    def setUp(self):
        self.sessions = []
        self.lock = threading.Lock()
        self.active = self.peak = 0
        self.active_boards = set()
        self.calls = []
        self.cancel = threading.Event()
        self.closed_boards = {key: threading.Event() for key in self.keys}

    def factory(self, callback):
        owner = self
        class Session:
            def __init__(self, cancel, _deadline):
                self.cancel, self.closed = cancel, False
                with owner.lock:
                    owner.sessions.append(self)

            def __enter__(self):
                return self

            def __exit__(self, *_):
                self.closed = True
                if hasattr(self, "key"):
                    owner.closed_boards[self.key].set()

            def page(self, kind, key, number, offset, session_id, seen):
                if kind == "feed":
                    return page()
                self.key = key
                with owner.lock:
                    owner.assertNotIn(key, owner.active_boards)
                    owner.active_boards.add(key)
                    owner.active += 1
                    owner.peak = max(owner.peak, owner.active)
                    owner.calls.append((key, number, offset, session_id, set(seen)))
                try:
                    result = callback(self, key, number, offset, session_id, seen)
                    if result.get("ok"):
                        result["selected"], result["sub_selected"] = app.SUPPORTED_RANKS[key][:2]
                    return result
                finally:
                    with owner.lock:
                        owner.active -= 1
                        owner.active_boards.remove(key)
        return Session

    def scan(self, callback, *, keys=None, progress=None):
        with patch.object(app, "_CatalogSession", self.factory(callback)), \
                patch.object(app, "_detail_metadata", side_effect=lambda sid, *_: {"series_id": sid, "collects": 150}), \
                patch.object(app, "DETAIL_INTERVAL", 0):
            return app.read_app(set(), ranks=self.keys if keys is None else keys, cancel=self.cancel,
                                today=date(2026, 11, 10), progress=progress)

    def test_three_boards_overlap_but_each_cursor_is_sequential_and_sessions_close(self):
        barrier = threading.Barrier(3)
        progress_threads = []
        parent_thread = threading.get_ident()
        def response(_session, key, number, offset, session_id, seen):
            sid = str(int(SID)+self.keys.index(key)*10)
            if number == 1:
                barrier.wait(timeout=2)
                return page([row(sid)], True, 10, "cursor-"+key, True)
            self.assertEqual((number, offset, session_id, seen), (2, 10, "cursor-"+key, {sid}))
            return page([row(str(int(sid)+1))], rank=True)
        result = self.scan(response, keys=self.keys[:3], progress=lambda _: progress_threads.append(threading.get_ident()))
        self.assertEqual(self.peak, 3)
        self.assertEqual(len(self.sessions), 4)  # closed feed session + 3 rank sessions
        self.assertTrue(all(session.closed for session in self.sessions))
        self.assertEqual(set(result["ranks"]), set(self.keys[:3]))
        self.assertTrue(all(len(rows) == 2 for rows in result["ranks"].values()))
        self.assertEqual(result["catalog_requests"], 8)
        self.assertEqual(set(progress_threads), {parent_thread})

    def test_cancellation_closes_every_inflight_session_and_discards_result(self):
        barrier = threading.Barrier(4)
        outcome = []
        def response(session, *_args):
            barrier.wait(timeout=2)
            self.assertTrue(session.cancel.wait(2))
            raise app.DiscoveryCancelled("cancelled")
        def run():
            try:
                self.scan(response)
            except Exception as error:
                outcome.append(error)
        thread = threading.Thread(target=run)
        thread.start()
        try:
            barrier.wait(timeout=2)
            self.cancel.set()
        finally:
            self.cancel.set()
            thread.join(timeout=3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(outcome), 1)
        self.assertIsInstance(outcome[0], app.DiscoveryCancelled)
        self.assertEqual(len(self.sessions), 4)
        self.assertTrue(all(session.closed for session in self.sessions))
        self.assertEqual({call[0] for call in self.calls}, set(self.keys[:3]))

    def test_rate_limit_stops_other_inflight_boards_and_never_schedules_fourth(self):
        barrier = threading.Barrier(3)
        def response(session, key, *_args):
            barrier.wait(timeout=2)
            if key == self.keys[0]:
                raise app.DiscoveryRateLimited("429")
            self.assertTrue(session.cancel.wait(2))
            raise app.DiscoveryCancelled("shared stop")
        with self.assertRaises(app.DiscoveryError):
            self.scan(response)
        self.assertFalse(self.cancel.is_set())
        self.assertEqual(len(self.sessions), 4)
        self.assertTrue(all(session.closed for session in self.sessions))
        self.assertEqual({call[0] for call in self.calls}, set(self.keys[:3]))
        self.assertEqual(self.peak, 3)

    def test_failed_board_preserves_completed_other_boards_and_its_discovered_rows(self):
        def response(_session, key, number, *_args):
            sid = str(int(SID)+self.keys.index(key))
            if key == self.keys[0]:
                if number == 1:
                    return page([row(sid)], True, 10, "cursor", True)
                raise app.DiscoveryError("network failure")
            return page([row(sid)], rank=True)
        result = self.scan(response)
        self.assertEqual(set(result["ranks"]), set(self.keys[1:]))
        self.assertEqual(len(result["items"]), 4)
        self.assertTrue(result["partial"])
        self.assertTrue(all(session.closed for session in self.sessions))
        self.assertLessEqual(self.peak, 3)

    def test_completed_board_survives_later_rate_limit_as_partial_not_user_cancel(self):
        def response(_session, key, *_args):
            if key == self.keys[0]:
                return page([row()], rank=True)
            self.assertTrue(self.closed_boards[self.keys[0]].wait(2))
            raise app.DiscoveryRateLimited("503")
        result = self.scan(response, keys=self.keys[:2])
        self.assertEqual(set(result["ranks"]), {self.keys[0]})
        self.assertTrue(result["partial"])
        self.assertFalse(self.cancel.is_set())
        self.assertTrue(all(session.closed for session in self.sessions))

    def test_rank_merge_uses_requested_order_even_when_first_board_finishes_last(self):
        last_done = threading.Event()
        def response(_session, key, *_args):
            index = self.keys.index(key)
            if index == 0:
                self.assertTrue(last_done.wait(2))
            else:
                last_done.set()
            return page([row(episode_cnt=100+index)], rank=True)
        result = self.scan(response, keys=self.keys[:2])
        self.assertEqual(result["items"][0]["episode_count"], 101)

    def test_transport_429_and_503_are_classified_as_batch_stop(self):
        for status in (429, 503):
            with self.subTest(status=status):
                session = app._CatalogSession(threading.Event(), time.monotonic()+2)
                session.process = SimpleNamespace(stdin=io.StringIO())
                session.responses.put(json.dumps({"request_id": 1, "ok": False,
                    "error": {"status": status, "code": "HTTP_ERROR"}}))
                with self.assertRaises(app.DiscoveryRateLimited):
                    session.page("rank", RANK, 1, 0, "", [])


if __name__ == "__main__":
    unittest.main()
