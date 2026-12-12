"""Release filtering keeps first seasons independent of download/follow history."""
from datetime import datetime, timedelta, timezone
import gc
from pathlib import Path
import tempfile
import tkinter as tk
import unittest
from unittest.mock import patch

from hongguo_daily import DailyStore
from hongguo_daily_ui import (
    HongguoDailyPanel, MODE_DAY, MODE_RANK, matches_new_or_updated,
)
from hongguo_download_library import (
    DownloadLibrary, follow_movie, set_movie_channel, set_movie_season_following,
)
from test_hongguo_daily_ui import wait_daily_view
from test_hongguo_download_library import series


class FilmFixtures:
    def save(self, sid, title, *, count=2, tags=None):
        movie = {
            "series_id": sid, "title": title, "content_type": "comic-drama",
            "type_sure": True, "episode_count": count,
            "visible_at": self.now.isoformat(), "tags": tags or ["玄幻"],
            "width": 16, "height": 9, "collects": 300,
        }
        self.store.save_app([movie])
        return movie

    def folder(self, title, count=2):
        folder = self.films / title
        folder.mkdir()
        for number in range(1, count + 1):
            (folder / f"{number:02d}.mp4").write_bytes(b"existing-video-fixture")
        self.store.forget_local()
        return folder

    def rows(self):
        return {row["series_id"]: row for row in self.store.list_titles(include_unknown=True)}

    def shown(self):
        return {sid for sid, row in self.rows().items() if matches_new_or_updated(row)}


class NewFilmFilterTests(FilmFixtures, unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name) / "data"
        self.films = Path(self.temp.name) / "films"
        self.films.mkdir()
        self.store = DailyStore(self.data, lambda: self.films)
        self.now = datetime.now(timezone.utc) - timedelta(minutes=5)

    def test_unworked_sequels_from_report_are_hidden_but_new_first_seasons_remain(self):
        sequels = (
            "末世求生指南：结伴同行第十季",
            "超市通万界，我给祖国进货第三季",
            "我巨弃宗当散修你哭瞎眼有何用3季",
            "唐末：建山寨造火铳镇乱世第三季",
            "帝阙歌第二季伊月华篇",
        )
        for offset, title in enumerate(sequels, 1):
            self.save(f"12345678900{offset}", title)
        first_seasons = ("全新独立故事", "新故事第一季", "另一新故事第1季", "四季恋歌", "恋爱四季")
        first_ids = {f"123456789{offset:03d}" for offset in range(6, 11)}
        for offset, title in enumerate(first_seasons, 6):
            self.save(f"123456789{offset:03d}", title)
        rows = self.rows()
        self.assertFalse(any(row["on_local"] or row["tracked_season"] for row in rows.values()))
        self.assertEqual(self.shown(), first_ids)

    def test_reported_sequels_remain_once_an_earlier_season_was_worked(self):
        seasons = (
            ("末世求生指南：结伴同行第九季", "末世求生指南：结伴同行第十季"),
            ("超市通万界，我给祖国进货第二季", "超市通万界，我给祖国进货第三季"),
            ("我巨弃宗当散修你哭瞎眼有何用第2季", "我巨弃宗当散修你哭瞎眼有何用3季"),
            ("唐末：建山寨造火铳镇乱世第二季", "唐末：建山寨造火铳镇乱世第三季"),
        )
        for offset, (worked, sequel) in enumerate(seasons, 1):
            self.save(f"12345679010{offset}", sequel)
            set_movie_channel(self.data, "Cáo", series_id=f"12345679000{offset}", title=worked)
        rows = self.rows()
        self.assertEqual({row["update_kind"] for row in rows.values()}, {"new_season"})
        self.assertEqual(self.shown(), {f"12345679010{offset}" for offset in range(1, 5)})

    def test_local_first_season_and_real_updates_survive_but_old_middle_season_does_not(self):
        self.folder("本地仙途第1季")
        self.folder("本地仙途第3季")
        self.save("123456781001", "本地仙途第1季")
        self.save("123456781002", "本地仙途第2季")
        self.save("123456781003", "本地仙途第3季", count=3)
        self.save("123456781004", "本地仙途第4季")
        self.save("123456781005", "全新独立故事")
        rows = self.rows()
        self.assertFalse(rows["123456781002"]["on_local"])
        self.assertEqual(rows["123456781002"]["local_season"], 3)
        self.assertEqual(rows["123456781003"]["update_kind"], "more_episodes")
        self.assertEqual(rows["123456781004"]["update_kind"], "new_season")
        self.assertEqual(self.shown(), {"123456781001", "123456781003", "123456781004", "123456781005"})

    def test_channel_history_keeps_first_season_and_sequel_updates_after_restart(self):
        set_movie_channel(self.data, "Cáo", series_id="123456782002", title="已做仙途第2季")
        for season in (1, 2, 3):
            self.save(f"12345678200{season}", f"已做仙途第{season}季")
        self.store = DailyStore(self.data, lambda: self.films)
        self.assertFalse(any(row["on_local"] for row in self.rows().values()))
        self.assertEqual(self.shown(), {"123456782001", "123456782003"})

    def test_seen_acknowledgement_does_not_mean_movie_was_worked(self):
        self.folder("持续更新第1季")
        self.save("123456783001", "持续更新第1季", count=3)
        self.save("123456783002", "持续更新第2季")
        self.store.mark_seen(["123456783001", "123456783002"])
        self.assertTrue(all(row["seen"] for row in self.rows().values()))
        self.assertEqual(self.store.new_seasons(), [])
        self.assertEqual(self.shown(), {"123456783001", "123456783002"})

    def test_manual_tracking_and_optout_do_not_hide_first_season(self):
        follow_movie(self.data, series_id="123456784001", title="手动仙途第1季", serial="908.1")
        self.save("123456784001", "手动仙途第1季")
        self.save("123456784002", "手动仙途第2季")
        self.assertEqual(self.shown(), {"123456784001", "123456784002"})
        set_movie_season_following(self.data, series_id="123456784001",
                                   title="手动仙途第1季", following=False)
        self.assertFalse(any(row["season_following"] for row in self.rows().values()))
        self.assertEqual(self.shown(), {"123456784001"})

    def test_ambiguous_catalogue_versions_do_not_become_confirmed_sequels(self):
        self.folder("重名仙途第1季")
        set_movie_channel(self.data, "Cáo", series_id="123456785001", title="重名仙途第1季")
        self.save("123456785002", "重名仙途第2季")
        self.save("123456785003", "重名仙途第2季", tags=["爱情"])
        # Filtering one version away must not turn the other into a sequel.
        rows = self.store.list_titles(include_unknown=True, genre="玄幻")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["update_kind"], "")
        self.assertFalse(matches_new_or_updated(rows[0]))


class NewFilmFilterUITests(FilmFixtures, unittest.TestCase):
    def setUp(self):
        gc.collect()
        self.temp = tempfile.TemporaryDirectory()
        self.data = Path(self.temp.name) / "data"
        self.films = Path(self.temp.name) / "films"
        self.films.mkdir()
        self.now = datetime.now(timezone.utc) - timedelta(minutes=5)
        self.root = tk.Tk()
        self.root.withdraw()
        self.patches = [
            patch.object(HongguoDailyPanel, "_check_hg"),
            patch.object(HongguoDailyPanel, "_schedule_auto"),
            patch.object(HongguoDailyPanel, "_fetch_cover"),
            patch("hongguo_daily_ui.hg.find_hg_exe", return_value=None),
        ]
        for item in self.patches:
            item.start()
        self.open_panel()

    def open_panel(self):
        self.panel = HongguoDailyPanel(self.root, self.data, library_root=lambda: self.films)
        self.store = self.panel.store
        wait_daily_view(self.root, self.panel)
        self.panel.day_var.set(self.now.astimezone().strftime("%d/%m/%Y"))

    def close_panel(self):
        self.panel.close()
        for name in ("_view_thread", "_library_thread"):
            worker = getattr(self.panel, name)
            if worker:
                worker.join(3)
        self.panel.destroy()

    def tearDown(self):
        self.close_panel()
        self.root.destroy()
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def refresh(self):
        self.panel.refresh()
        wait_daily_view(self.root, self.panel)
        return set(self.panel.tree.get_children())

    def test_checkbox_filters_immediately_and_persists_across_reopening(self):
        self.folder("旧电影第1季")
        self.save("123456786001", "旧电影第1季")
        self.save("123456786002", "新电影")
        self.save("123456786003", "陌生故事第三季")
        self.assertEqual(self.refresh(), {"123456786001", "123456786002", "123456786003"})
        self.panel.only_new_or_updated_check.invoke()
        wait_daily_view(self.root, self.panel)
        self.assertEqual(set(self.panel.tree.get_children()), {"123456786001", "123456786002"})
        self.assertTrue(self.store.get_meta("ui")["only_new_or_updated"])
        self.close_panel()
        self.open_panel()
        self.assertTrue(self.panel.only_new_or_updated_var.get())
        self.assertEqual(self.refresh(), {"123456786001", "123456786002"})
        self.panel.only_new_or_updated_check.invoke()
        wait_daily_view(self.root, self.panel)
        self.assertEqual(set(self.panel.tree.get_children()), {"123456786001", "123456786002", "123456786003"})

    def test_combines_with_genre_rank_and_date_views_without_mutating_saved_movies(self):
        self.folder("旧玄幻第1季")
        worked = self.save("123456787001", "旧玄幻第1季")
        fresh = self.save("123456787002", "新玄幻")
        romance = self.save("123456787003", "新爱情", tags=["爱情"])
        self.save("123456787004", "未上榜玄幻")
        self.store.save_ranks({self.panel._rank_key(): [worked, fresh, romance]})
        self.panel._saved_genre = "玄幻"
        self.panel.only_ranked_var.set(True)
        self.panel.only_new_or_updated_var.set(True)
        for mode in (MODE_DAY, MODE_RANK):
            with self.subTest(mode=mode):
                self.panel.mode_var.set(mode)
                self.assertEqual(self.refresh(), {"123456787001", "123456787002"})
        self.assertEqual(len(self.rows()), 4)

    def test_new_movie_stays_visible_after_serial_partial_and_complete_download_and_restart(self):
        sid, title = "7716869032502119448", "全民魂卡开局融合战神刑天"
        self.save(sid, title, count=119)
        self.save("123456788010", "陌生故事第三季")
        self.panel.only_new_or_updated_check.invoke()
        wait_daily_view(self.root, self.panel)
        self.assertEqual(set(self.panel.tree.get_children()), {sid})

        reservation = DownloadLibrary(self.data).reserve(
            series(sid, title, count=119), self.films, request_id="keep-new-release-0001")
        self.assertEqual(reservation["serial"], "800.1")
        self.assertFalse(Path(reservation["folder"]).exists())
        self.panel._refresh_download_remarks()
        wait_daily_view(self.root, self.panel)
        self.assertEqual(set(self.panel.tree.get_children()), {sid})
        self.assertEqual(self.panel.records[sid]["movie_serial"], "800.1")
        self.assertEqual(self.panel.records[sid]["tracking_origins"], ["download"])
        self.assertEqual(self.panel.records[sid]["update_kind"], "")

        folder = Path(reservation["folder"])
        folder.mkdir()
        for count in (53, 119):
            for number in range(1, count + 1):
                (folder / f"{number:02d}.mp4").write_bytes(b"existing-video-fixture")
            self.store.forget_local()
            self.assertEqual(self.refresh(), {sid})
            self.assertTrue(self.panel.records[sid]["on_local"])
        self.assertEqual(self.panel.records[sid]["update_kind"], "")

        self.close_panel()
        self.open_panel()
        self.assertTrue(self.panel.only_new_or_updated_var.get())
        self.assertEqual(self.refresh(), {sid})
        self.assertEqual(self.panel.records[sid]["movie_serial"], "800.1")

    def test_retaining_downloaded_first_season_does_not_expand_selected_day(self):
        today = self.now
        self.now -= timedelta(days=2)
        self.save("123456788021", "旧日首发第一季")
        DownloadLibrary(self.data).reserve(
            series("123456788021", "旧日首发第一季"), self.films,
            request_id="older-first-season-0001")
        self.now = today
        self.save("123456788022", "今日首发第一季")
        self.panel.only_new_or_updated_var.set(True)
        self.assertEqual(self.refresh(), {"123456788022"})

    def test_excluded_list_still_shows_worked_movies_for_restoring(self):
        self.folder("已排除旧片第1季")
        self.save("123456788001", "已排除旧片第1季")
        self.store.exclude(["123456788001"])
        self.panel.only_new_or_updated_var.set(True)
        self.panel.excluded_var.set(True)
        self.assertEqual(self.refresh(), {"123456788001"})


if __name__ == "__main__":
    unittest.main()
