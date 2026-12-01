"""Catalogue fallback must retain exact film/chapter identities and order."""
import copy
import json
from unittest import TestCase
from unittest.mock import patch

import hongguo_download_source as source


SID = "7704985117638265918"
OTHER_SID = "7704985117638265919"
TITLE = "毒帝无双3D版第九季"
COVER = "https://p3-novel.byteimg.com/novel-pic/cover~tplv-shrink:640:0.image"


def payload(count=3):
    return {
        "code": 0,
        "data": {
            "video_data": {
                "series_id": SID,
                "series_title": TITLE,
                "episode_cnt": count,
                "series_cover": COVER,
                "series_intro": "第九季简介。\n保留来源介绍。",
                "video_list": [
                    {"vid": str(7704985125125098520 + index),
                     "vid_index": index, "title": f"第{index}集"}
                    for index in range(1, count + 1)
                ],
            },
        },
    }


def web_page(count=3, *, opaque=False):
    detail = payload(count)["data"]["video_data"]
    ids = [row["vid"] for row in detail["video_list"]]
    if opaque:
        ids = ["v1_" + value for value in ids[:10]]
    data = {"loaderData": {"player_(series_id)/page": {
        "isSuccess": True,
        "seriesDetail": {
            "series_id": SID, "series_name": TITLE,
            "episode_cnt": count, "vid_list": ids,
        },
    }}}
    return "<script>window._ROUTER_DATA = " + json.dumps(data) + ";</script>"


class AppCatalogueTests(TestCase):
    def test_sorts_explicit_chapter_numbers_without_changing_ids_or_metadata(self):
        data = payload()
        detail = data["data"]["video_data"]
        detail.update(tags=["玄幻", "异界", "玄幻"],
                      first_visible_time="1794240241",
                      record_number="来源备案号",
                      series_episode_info={"episode_total_cnt": 3, "series_status": 1})
        expected = copy.deepcopy(detail["video_list"])
        detail["video_list"] = [expected[2], expected[0], expected[1]]
        original = copy.deepcopy(data)

        series = source.parse_app_series(data, SID)

        self.assertEqual(series.series_id, SID)
        self.assertEqual(series.title, TITLE)
        self.assertEqual(series.episode_count, 3)
        self.assertEqual([episode.number for episode in series.episodes], [1, 2, 3])
        self.assertEqual([episode.video_id for episode in series.episodes],
                         [row["vid"] for row in expected])
        self.assertEqual(series.episodes[0].title, "第1集")
        self.assertTrue(all(episode.available for episode in series.episodes))
        self.assertEqual(series.cover_url, COVER)
        self.assertEqual(series.description, detail["series_intro"])
        self.assertEqual(series.tags, ["玄幻", "异界"])
        self.assertEqual(series.metadata["first_visible_time"], 1794240241)
        self.assertEqual(series.metadata["record_number"], "来源备案号")
        self.assertEqual(series.metadata["episode_total_count"], 3)
        self.assertEqual(data, original, "Parsing must not reorder/mutate the response")

    def test_full_183_episode_season_keeps_last_chapter_and_exact_numbers(self):
        data = payload(183)
        expected_ids = [row["vid"] for row in data["data"]["video_data"]["video_list"]]
        data["data"]["video_data"]["video_list"].reverse()

        series = source.parse_app_series(data, SID)

        self.assertEqual(series.episode_count, 183)
        self.assertEqual(len(series.episodes), 183)
        self.assertEqual([episode.number for episode in series.episodes], list(range(1, 184)))
        self.assertEqual([episode.video_id for episode in series.episodes], expected_ids)

    def test_disabled_chapter_stays_at_its_index_and_cannot_be_resolved(self):
        data = payload()
        detail = data["data"]["video_data"]
        detail["video_list"][1]["disable_play"] = True
        detail["video_list"][0]["disable_play"] = False
        detail["video_list"][2]["series_id"] = SID

        series = source.parse_app_series(data, SID)

        self.assertEqual(len(series.episodes), 3)
        self.assertEqual([episode.available for episode in series.episodes], [True, False, True])
        self.assertEqual(series.episodes[1].number, 2)
        self.assertEqual(series.episodes[2].number, 3)
        with patch.object(source._client, "resolve") as resolve:
            with self.assertRaises(source.SourceError):
                source.resolve_episode(series, series.episodes[1])
            resolve.assert_not_called()

    def test_rejects_wrong_series_and_foreign_chapter(self):
        for variant in ("series", "chapter"):
            data = payload()
            detail = data["data"]["video_data"]
            if variant == "series":
                detail["series_id"] = OTHER_SID
            else:
                detail["video_list"][1]["series_id"] = OTHER_SID
            with self.subTest(variant=variant), self.assertRaises(source.SourceError):
                source.parse_app_series(data, SID)

    def test_rejects_missing_duplicate_or_noncontiguous_chapters(self):
        for variant in ("missing", "extra", "duplicate_vid", "duplicate_index", "gap",
                        "zero_index", "negative_index", "missing_index", "missing_vid"):
            data = payload()
            rows = data["data"]["video_data"]["video_list"]
            if variant == "missing":
                rows.pop()
            elif variant == "extra":
                rows.append({"vid": "7704985125125098999", "vid_index": 4})
            elif variant == "duplicate_vid":
                rows[1]["vid"] = rows[0]["vid"]
            elif variant == "duplicate_index":
                rows[1]["vid_index"] = rows[0]["vid_index"]
            elif variant == "gap":
                rows[1]["vid_index"] = 4
            elif variant == "zero_index":
                rows[0]["vid_index"] = 0
            elif variant == "negative_index":
                rows[0]["vid_index"] = -1
            elif variant == "missing_index":
                del rows[0]["vid_index"]
            else:
                del rows[0]["vid"]
            with self.subTest(variant=variant), self.assertRaises(source.SourceError):
                source.parse_app_series(data, SID)

    def test_rejects_invalid_count_id_title_and_list_types(self):
        changes = [
            ("episode_cnt", value) for value in (0, -1, 10001, True, "3", 3.0, None)
        ] + [
            ("series_id", value) for value in (None, True, int(SID), "invalid")
        ] + [
            ("series_title", value) for value in ("", "  ", None, [], 3)
        ] + [
            ("video_list", value) for value in (None, {}, "123", [], [None, None, None])
        ]
        for field, value in changes:
            data = payload()
            data["data"]["video_data"][field] = value
            with self.subTest(field=field, value=value), self.assertRaises(source.SourceError):
                source.parse_app_series(data, SID)

    def test_rejects_invalid_chapter_field_types(self):
        changes = [
            ("vid", value) for value in (None, True, 7704985125125098521, "v1_abc", "1234567", "1" * 25)
        ] + [
            ("vid_index", value) for value in (True, "1", 1.0, None)
        ] + [
            ("series_id", value) for value in (None, True, int(SID), "")
        ] + [
            ("disable_play", value) for value in ("false", "true", 0, 1, None)
        ]
        for field, value in changes:
            data = payload()
            data["data"]["video_data"]["video_list"][0][field] = value
            with self.subTest(field=field, value=value), self.assertRaises(source.SourceError):
                source.parse_app_series(data, SID)

    def test_rejects_nonzero_code_or_malformed_nested_payload(self):
        for value in (None, [], {}, {"code": 0}, {"code": 0, "data": None},
                      {"code": 0, "data": []}, {"code": 0, "data": {}},
                      {"code": 0, "data": {"video_data": None}},
                      {"code": 0, "data": {"video_data": []}}):
            with self.subTest(payload=value), self.assertRaises(source.SourceError):
                source.parse_app_series(value, SID)
        for value in (1, -1, 403, "0", False, None):
            data = payload()
            data["code"] = value
            with self.subTest(code=value), self.assertRaises(source.SourceError):
                source.parse_app_series(data, SID)


class CatalogueFallbackTests(TestCase):
    def test_truncated_opaque_web_list_uses_complete_numbered_app_catalogue(self):
        data = payload(183)
        # The app endpoint can omit the season suffix; keep the verified web title.
        data["data"]["video_data"]["series_title"] = "毒帝无双3D版"
        expected_ids = [row["vid"] for row in data["data"]["video_data"]["video_list"]]
        data["data"]["video_data"]["video_list"].reverse()
        with patch.object(source, "_fetch_page", return_value=(source.BASE, web_page(183, opaque=True))), \
                patch("hongguo_download_catalogue.fetch_app_catalogue", return_value=data) as fetch:
            series = source.resolve_series(SID)
        fetch.assert_called_once_with(SID)
        self.assertEqual(series.title, TITLE)
        self.assertEqual(series.episode_count, 183)
        self.assertEqual([episode.number for episode in series.episodes], list(range(1, 184)))
        self.assertEqual([episode.video_id for episode in series.episodes], expected_ids)

    def test_valid_complete_web_catalogue_does_not_call_fallback(self):
        with patch.object(source, "_fetch_page", return_value=(source.BASE, web_page())), \
                patch("hongguo_download_catalogue.fetch_app_catalogue") as fetch:
            series = source.resolve_series(SID)
        fetch.assert_not_called()
        self.assertEqual(series.episode_count, 3)

    def test_fallback_never_accepts_foreign_or_incomplete_app_catalogue(self):
        for variant in ("foreign", "incomplete"):
            data = payload(183)
            if variant == "foreign":
                data["data"]["video_data"]["series_id"] = OTHER_SID
            else:
                data["data"]["video_data"]["video_list"].pop()
            with self.subTest(variant=variant), \
                    patch.object(source, "_fetch_page", return_value=(source.BASE, web_page(183, opaque=True))), \
                    patch("hongguo_download_catalogue.fetch_app_catalogue", return_value=data), \
                    self.assertRaises(source.SourceError):
                source.resolve_series(SID)

    def test_fallback_rejects_complete_app_list_smaller_than_web_total(self):
        with patch.object(source, "_fetch_page", return_value=(source.BASE, web_page(183, opaque=True))), \
                patch("hongguo_download_catalogue.fetch_app_catalogue", return_value=payload(3)), \
                self.assertRaises(source.SourceError):
            source.resolve_series(SID)

    def test_wrong_web_identity_never_triggers_fallback(self):
        wrong_page = web_page(183, opaque=True).replace(SID, OTHER_SID)
        with patch.object(source, "_fetch_page", return_value=(source.BASE, wrong_page)), \
                patch("hongguo_download_catalogue.fetch_app_catalogue") as fetch, \
                self.assertRaises(source.SourceError):
            source.resolve_series(SID)
        fetch.assert_not_called()

    def test_fallback_failure_does_not_return_partial_web_chapters(self):
        with patch.object(source, "_fetch_page", return_value=(source.BASE, web_page(183, opaque=True))), \
                patch("hongguo_download_catalogue.fetch_app_catalogue", side_effect=source.SourceError("catalogue unavailable")), \
                self.assertRaises(source.SourceError):
            source.resolve_series(SID)
