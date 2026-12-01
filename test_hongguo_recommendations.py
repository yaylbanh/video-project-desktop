import json
import sqlite3
import tempfile
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from hongguo_daily import DailyStore
from hongguo_recommendations import (SCORE_FORMULA_VERSION, evaluate_recommendations,
                                     evaluate_score_updates, observation_timestamp)


NOW = datetime(2026, 11, 13, 12, tzinfo=timezone.utc)


def film(sid="1", *, premiere=None, **extra):
    return {"series_id": sid, "title": "Phim " + chr(64+int(sid)), "content_type": "comic-drama",
            "visible_at": (premiere or NOW-timedelta(hours=3)).isoformat(),
            "episode_count": 100, "collects": 1000, "tags": ["玄幻"],
            "width": 1920, "height": 1080, **extra}


def sample(sid="1", minutes=0, collects=100, source="official-app", at=None, **extra):
    return {"series_id": sid, "source": source,
            "observed_at": (at or NOW-timedelta(minutes=minutes)).isoformat(),
            "collects": collects, **extra}


class EvaluationTests(unittest.TestCase):
    def evaluate(self, samples, rows=None, **kw):
        return evaluate_recommendations(rows or [film()], samples, now=NOW, **kw)

    def test_average_order_keeps_measured_growth_and_percent_separate(self):
        rows = [film("1"), film("2"), film("3")]
        samples = [sample("1", 30, 400), sample("1", 0, 550),
                   sample("2", 30, 4000), sample("2", 0, 4020),
                   sample("3", 30, 1), sample("3", 0, 2)]
        result = self.evaluate(samples, rows)
        self.assertEqual([r["series_id"] for r in result], ["2", "1", "3"])
        subject = next(r for r in result if r["series_id"] == "1")
        self.assertEqual(subject["growth_per_hour"], 300)
        self.assertEqual(subject["growth_percent"], 37.5)
        self.assertIn("150 lượt lưu / 30 phút", subject["growth_text"])
        self.assertAlmostEqual(subject["average_collects_per_hour"], 550/3)
        self.assertEqual([r["recommendation_order"] for r in result], [1, 2, 3])

    def test_three_spaced_increases_over_hour_are_required_for_priority(self):
        result = self.evaluate([sample(minutes=60, collects=100), sample(minutes=30, collects=130), sample(collects=190)])[0]
        self.assertEqual((result["recommendation"], result["sample_count"]), ("Ưu tiên xem", 3))
        self.assertEqual(result["trend_label"], "Đang tăng")
        self.assertIn("chưa đủ nhóm", result["recommendation_detail"])

    def test_rapid_rescans_do_not_inflate_confidence(self):
        result = self.evaluate([sample(minutes=n, collects=200-n) for n in (30, 20, 10, 1, 0)])[0]
        self.assertEqual(result["sample_count"], 2)
        self.assertEqual(result["recommendation"], "Đáng theo dõi")
        short = self.evaluate([sample(minutes=10), sample(minutes=5), sample()])[0]
        self.assertEqual(short["sample_count"], 1)
        self.assertEqual(short["recommendation"], "Chưa đủ dữ liệu")

    def test_three_increases_over_less_than_hour_stay_watch(self):
        result = self.evaluate([sample(minutes=40, collects=100), sample(minutes=20, collects=130), sample(collects=190)])[0]
        self.assertEqual(result["sample_count"], 3)
        self.assertEqual(result["recommendation"], "Đáng theo dõi")

    def test_latest_flat_is_not_sustained_priority(self):
        result = self.evaluate([sample(minutes=90, collects=100), sample(minutes=60, collects=150),
                                sample(minutes=30, collects=200), sample(collects=200)])[0]
        self.assertEqual(result["recommendation"], "Đáng theo dõi")
        self.assertIn("chưa tăng tiếp", result["recommendation_reason"])

    def test_drop_resets_segment_and_never_produces_positive_old_rate(self):
        result = self.evaluate([sample(minutes=60, collects=100), sample(minutes=30, collects=200), sample(collects=50)])[0]
        self.assertIsNone(result["growth_per_hour"])
        self.assertEqual(result["sample_count"], 1)
        self.assertIn("đặt lại", result["recommendation_reason"])
        self.assertEqual(result["recommendation"], "Chưa đủ dữ liệu")

    def test_growth_can_restart_after_reset_using_only_new_segment(self):
        result = self.evaluate([sample(minutes=150, collects=900), sample(minutes=120, collects=50),
                                sample(minutes=60, collects=60), sample(collects=80)])[0]
        self.assertEqual(result["collects_growth"], 30)
        self.assertEqual(result["growth_per_hour"], 15)

    def test_sources_never_mix_latest_provider_wins_without_cherry_picking(self):
        result = self.evaluate([sample(minutes=60, collects=100, source="hg"),
                                sample(minutes=30, collects=300, source="hg"),
                                sample(collects=500, source="official-app")])[0]
        self.assertEqual(result["sample_count"], 1)
        self.assertIsNone(result["growth_per_hour"])

    def test_missing_collects_recent_plays_does_not_refresh_old_collects(self):
        result = self.evaluate([sample(minutes=150, collects=100), sample(minutes=100, collects=150),
                                sample(collects=None, plays=900)])[0]
        self.assertEqual(result["recommendation"], "Cần quét lại")
        self.assertEqual(result["latest_observed_at"], (NOW-timedelta(minutes=100)).isoformat(timespec="seconds"))
        missing = self.evaluate([sample(collects=None, plays=500)])[0]
        self.assertEqual(missing["sample_count"], 0)
        self.assertIsNone(missing["growth_per_hour"])

    def test_no_series_total_or_first_seen_can_create_history(self):
        result = self.evaluate([], [film(collects=900000, last_seen=NOW.isoformat(), first_found=(NOW-timedelta(hours=2)).isoformat())])[0]
        self.assertEqual(result["recommendation"], "Chưa đủ dữ liệu")
        self.assertEqual(result["sample_count"], 0)

    def test_zero_is_valid_no_infinite_percentage_or_false_missing_zero(self):
        result = self.evaluate([sample(minutes=30, collects=0), sample(collects=10)])[0]
        self.assertEqual(result["growth_per_hour"], 20)
        self.assertIsNone(result["growth_percent"])
        self.assertIn("mốc đầu 0", result["growth_text"])

    def test_invalid_values_time_and_future_are_not_samples(self):
        result = self.evaluate([sample(collects=True), sample(collects="123"),
                                sample(collects=-3), sample(collects=100, at=NOW+timedelta(minutes=1)),
                                {**sample(), "observed_at": "2026-11-13T12:00:00"}])[0]
        self.assertEqual(result["sample_count"], 0)

    def test_window_six_hours_and_duplicate_timestamp(self):
        row = film(premiere=NOW-timedelta(hours=20))
        result = self.evaluate([sample(minutes=400, collects=10), sample(minutes=60, collects=100),
                                sample(collects=130), sample(collects=130)], [row])[0]
        self.assertEqual(result["sample_count"], 2)
        self.assertEqual(result["growth_per_hour"], 30)

    def test_rank_move_is_same_board_timed_context_never_growth(self):
        ranks = {"1": [{"list_key": "board-a", "position": 10, "snapshot_at": NOW.isoformat(),
                        "previous_position": 15, "previous_snapshot_at": (NOW-timedelta(minutes=30)).isoformat()}]}
        result = self.evaluate([], ranks=ranks)[0]
        self.assertIn("tăng 5 bậc trong 30 phút", result["recommendation_detail"])
        self.assertIsNone(result["growth_per_hour"])
        ranks["1"][0]["previous_snapshot_at"] = (NOW-timedelta(minutes=5)).isoformat()
        self.assertNotIn("tăng 5", self.evaluate([], ranks=ranks)[0]["recommendation_detail"])

    def test_only_first48h_and_no_before_premiere_samples(self):
        premiere = NOW-timedelta(hours=2)
        result = self.evaluate([sample(minutes=180, collects=10), sample(minutes=60, collects=100), sample(collects=200)], [film(premiere=premiere)])[0]
        self.assertEqual(result["sample_count"], 2)
        self.assertEqual(result["growth_per_hour"], 100)
        unknown = self.evaluate([sample(minutes=60), sample()], [film(visible_at=None)])[0]
        self.assertEqual(unknown["sample_count"], 0)

    def test_historical_window_keeps_launch_result_and_ignores_late_total(self):
        premiere = NOW-timedelta(days=5)
        end = premiere+timedelta(hours=48)
        records = [sample(at=end-timedelta(hours=1), collects=100),
                   sample(at=end-timedelta(minutes=30), collects=150), sample(at=end, collects=220),
                   sample(collects=50000)]
        result = self.evaluate(records, [film(premiere=premiere)])[0]
        self.assertEqual(result["growth_per_hour"], 120)
        self.assertEqual(result["recommendation"], "Ưu tiên xem")
        self.assertTrue(result["tracking_finished"])
        self.assertTrue(result["tracking_complete"])
        self.assertEqual((result["age_hours"], result["age_group"]), (48, "24–48 giờ"))
        self.assertEqual(result["latest_observed_at"], end.isoformat(timespec="seconds"))

    def test_historical_missing_end_coverage_is_incomplete_not_stale_forever(self):
        premiere = NOW-timedelta(days=5)
        records = [sample(at=premiere+timedelta(hours=1), collects=100), sample(collects=50000)]
        result = self.evaluate(records, [film(premiere=premiere)])[0]
        self.assertEqual(result["recommendation"], "Chưa đủ dữ liệu")
        self.assertFalse(result["tracking_complete"])
        self.assertIn("thiếu số đo", result["recommendation_reason"])

    def test_age_buckets_and_type_cohorts_only_strong_with_enough_comparable_films(self):
        rows = [film(str(n)) for n in range(1, 5)] + [film("5", content_type="ai-drama"), film("6", premiere=NOW-timedelta(hours=8))]
        records = []
        for n in range(1, 7):
            records.extend([sample(str(n), 60, 100), sample(str(n), 30, 100+n*10), sample(str(n), 0, 100+n*20)])
        result = {r["series_id"]: r for r in self.evaluate(records, rows)}
        self.assertEqual((result["4"]["cohort_count"], result["4"]["cohort_rank"], result["4"]["trend_label"]), (4, 1, "Tăng mạnh"))
        self.assertEqual(result["3"]["trend_label"], "Đang tăng")
        self.assertEqual(result["5"]["cohort_count"], 1)
        self.assertEqual(result["6"]["age_group"], "6–12 giờ")

    def test_equal_positive_rates_do_not_claim_top_quartile_strong(self):
        rows = [film(str(n)) for n in range(1, 5)]
        records = [sample(str(n), minutes, value) for n in range(1, 5)
                   for minutes, value in ((60, 100), (30, 150), (0, 200))]
        result = self.evaluate(records, rows)
        self.assertTrue(all(row["trend_label"] == "Đang tăng" for row in result))
        self.assertTrue(all(row["cohort_rank"] == 1 for row in result))

    def test_season_cohorts_ignore_default_local_season_and_use_exact_pair(self):
        rows = [film("1", title="云端修仙第一季", season=1),
                film("2", title="云端修仙第二季", season=1),
                film("3", title="法神2", season=1),
                film("4", title="异世真仙修炼2", season=1), film("5", title="异世真仙修炼")]
        result = {r["series_id"]: r for r in self.evaluate([], rows)}
        self.assertEqual(result["1"]["season_class"], "new")
        self.assertEqual(result["2"]["season_class"], "sequel")
        self.assertEqual(result["3"]["season_class"], "unknown")
        self.assertEqual(result["4"]["season_class"], "sequel")

    def test_average_order_uses_measured_totals_without_changing_growth(self):
        rows = [film("1", title="A", collects=50000), film("2", title="B", collects=500)]
        samples = [sample("1", 30, 50000), sample("1", 0, 50100),
                   sample("2", 30, 500), sample("2", 0, 600)]
        first = self.evaluate(samples, rows)
        swapped = [sample("1", 30, 500), sample("1", 0, 600),
                   sample("2", 30, 50000), sample("2", 0, 50100)]
        second = self.evaluate(swapped, rows)
        self.assertEqual([r["series_id"] for r in first], ["1", "2"])
        self.assertEqual([r["series_id"] for r in second], ["2", "1"])
        self.assertEqual([r["growth_per_hour"] for r in first], [200, 200])

    def test_season_arc_and_multidigit_ambiguity_do_not_enter_wrong_cohorts(self):
        rows = [film("1", title="异世真仙修炼第二季·新篇章"),
                film("2", title="异世真仙修炼1"), film("3", title="异世真仙修炼12"),
                film("4", title="未知来源法神2！"),
                film("5", title="第一季与第二季故事")]
        result = {r["series_id"]: r for r in self.evaluate([], rows)}
        self.assertEqual(result["1"]["season_class"], "sequel")
        self.assertEqual(result["3"]["season_class"], "unknown")
        self.assertEqual(result["4"]["season_class"], "unknown")
        self.assertEqual(result["5"]["season_class"], "unknown")

    def test_single_new_film_scores_without_borrowing_sequel_baselines(self):
        rows = [film("1", title="新作第一季")]
        rows += [film(str(n), title=f"续作{chr(64+n)}第二季") for n in range(2, 23)]
        samples = [sample("1", 60, 100), sample("1", 30, 130), sample("1", 0, 160)]
        for n in range(2, 23):
            samples.extend([sample(str(n), 60, 50000), sample(str(n), 30, 51000), sample(str(n), 0, 52000)])
        result = self.evaluate(samples, rows, limit=None)
        self.assertEqual(result[-1]["series_id"], "1")
        self.assertAlmostEqual(result[-1]["recommendation_score"], 160/180)
        self.assertTrue(all(r["recommendation_score"] == 52000/180 for r in result[:-1]))
        alone = self.evaluate(samples[:3], rows[:1])[0]
        self.assertEqual(alone["recommendation_score"], result[-1]["recommendation_score"])
        self.assertEqual(alone["cohort_count"], 1)
        self.assertTrue(all(row["trend_label"] != "Tăng mạnh" for row in result))

    def test_rounded_large_counts_with_flat_readings_still_reach_priority(self):
        rows = [film("1", title="大作"), film("2", title="小作")]
        samples = [sample("1", m, v) for m, v in ((120, 45000), (90, 45000), (60, 46000), (30, 46000), (0, 47000))]
        samples += [sample("2", m, v) for m, v in ((120, 50), (90, 55), (60, 61), (30, 68), (0, 74))]
        result = self.evaluate(samples, rows)
        self.assertEqual([r["series_id"] for r in result], ["1", "2"])
        self.assertEqual(result[0]["recommendation"], "Ưu tiên xem")
        self.assertIn("làm tròn hàng nghìn", result[0]["recommendation_reason"])

    def test_rounded_counts_without_growth_in_last_hour_are_not_priority(self):
        samples = [sample(minutes=m, collects=v) for m, v in ((120, 45000), (90, 46000), (60, 47000), (30, 47000), (0, 47000))]
        result = self.evaluate(samples)[0]
        self.assertEqual(result["recommendation"], "Đáng theo dõi")
        self.assertFalse(result["latest_interval_increased"])

    def test_exact_small_counts_keep_strict_increase_rule(self):
        samples = [sample(minutes=m, collects=v) for m, v in ((90, 100), (60, 150), (30, 150), (0, 200))]
        self.assertEqual(self.evaluate(samples)[0]["recommendation"], "Đáng theo dõi")

    def test_scores_use_own_rate_not_type_name(self):
        rows = [film("1", title="甲"), film("2", title="乙"), film("3", title="丙"),
                film("4", title="丁", content_type="ai-drama", premiere=NOW-timedelta(hours=30)),
                film("5", title="戊", premiere=NOW-timedelta(hours=30))]
        steps = {"1": 500, "2": 400, "3": 300, "4": 1, "5": 2}
        samples = [sample(sid, 30*(3-i), 100+step*i) for sid, step in steps.items() for i in range(4)]
        result = self.evaluate(samples, rows)
        # 丁/戊 grow 2–4/hour: below the floor, after every faster film.
        self.assertEqual([r["series_id"] for r in result], ["1", "2", "3", "5", "4"])
        self.assertTrue(all(r["recommendation"] == "Ưu tiên xem" for r in result))
        self.assertTrue(all(r["recommendation_score"] == r["average_collects_per_minute"] for r in result))
        self.assertAlmostEqual(result[3]["recommendation_score"], 106/(30*60))

    def test_unscored_rows_do_not_get_cohort_interleaving_slots(self):
        rows = [film("1", title="甲"), film("2", title="乙"),
                film("3", title="丙", premiere=NOW-timedelta(hours=30))]
        steps = {"1": 500, "2": 400, "3": 6}
        samples = [sample(sid, 30*(3-i), 100+step*i) for sid, step in steps.items() for i in range(4)]
        self.assertEqual([r["series_id"] for r in self.evaluate(samples, rows)], ["1", "2", "3"])


    def test_unbounded_evaluation_keeps_over1000_and_exact_top20_prefix(self):
        rows = [film(str(n), title=f"Movie {n:04d} Alpha",
                     content_type="ai-drama" if n % 3 == 0 else "comic-drama",
                     premiere=NOW-timedelta(hours=8 if n % 2 else 3))
                for n in range(1, 1043)]
        records = [sample(str(n), minutes, 100+step*n*10)
                   for n in range(1, 31) for minutes, step in ((60, 0), (30, 1), (0, 2))]
        before_rows, before_records = [dict(r) for r in rows], [dict(r) for r in records]
        all_rows = self.evaluate(records, rows, limit=None)
        self.assertEqual(len(all_rows), 1042)
        self.assertEqual({r["series_id"] for r in all_rows}, {r["series_id"] for r in rows})
        self.assertEqual([r["recommendation_order"] for r in all_rows], list(range(1, 1043)))
        self.assertEqual(self.evaluate(records, rows), all_rows[:20])
        self.assertEqual(self.evaluate(records, rows, limit=1001), all_rows[:1001])
        self.assertEqual(rows, before_rows)
        self.assertEqual(records, before_records)

    def test_confirmation_tolerates_scan_jitter_for_exact_and_rounded_counts(self):
        for values in ((100, 200, 300), (48000, 51000, 53000)):
            with self.subTest(values=values):
                records = [sample(at=NOW-timedelta(seconds=seconds), collects=value)
                           for seconds, value in zip((3592.25, 1853.556, 0), values)]
                row = self.evaluate(records)[0]
                self.assertEqual(row["recommendation"], "Ưu tiên xem")
                self.assertTrue(row["latest_interval_increased"])
                self.assertIn("ít nhất 58 phút", row["recommendation_reason"])
                self.assertAlmostEqual(row["growth_per_hour"], (values[-1]-values[0])*3600/3592.25)
                self.assertEqual(row["confidence_label"], row["recommendation"])
                self.assertEqual(row["production_action"], "Có thể thử")  # only one peer

    def test_confirmation_does_not_accept_57m59_or_three_samples_in40min(self):
        for span in (3479, 2400):
            for values in ((100, 200, 300), (48000, 51000, 53000)):
                with self.subTest(span=span, values=values):
                    records = [sample(at=NOW-timedelta(seconds=seconds), collects=value)
                               for seconds, value in zip((span, span/2, 0), values)]
                    row = self.evaluate(records)[0]
                    self.assertEqual(row["recommendation"], "Đáng theo dõi")
                    self.assertEqual(row["production_action"], "Có thể thử")
                    self.assertNotIn("chưa tăng tiếp", row["recommendation_reason"])

    def test_two_high_samples_can_trial_but_never_production_priority(self):
        row = self.evaluate([sample(minutes=30, collects=5000), sample(collects=8000)])[0]
        self.assertEqual(row["production_action"], "Có thể thử")
        self.assertEqual(row["confidence_label"], "Đáng theo dõi")
        self.assertIn("chưa đủ xác nhận", row["production_reason"])

    def test_exact_slow_or_flat_is_low_only_after_enough_fresh_confirmation(self):
        for values in ((100, 101, 102), (100, 100, 100), (100, 500, 500)):
            row = self.evaluate([sample(minutes=m, collects=v) for m, v in zip((60, 30, 0), values)])[0]
            self.assertEqual(row["production_action"], "Chưa ưu tiên")
        row = self.evaluate([sample(minutes=30, collects=100), sample(collects=101)])[0]
        self.assertEqual(row["production_action"], "Chờ thêm")

    def test_rounded_flat_or_old_spike_waits_not_trial_or_low(self):
        flat = self.evaluate([sample(minutes=m, collects=15000) for m in (60, 30, 0)])[0]
        self.assertEqual(flat["production_action"], "Chờ thêm")
        self.assertIn("làm tròn", flat["production_reason"])
        records = [sample(minutes=m, collects=v) for m, v in ((120, 45000), (90, 46000), (60, 47000), (30, 47000), (0, 47000))]
        self.assertEqual(self.evaluate(records)[0]["production_action"], "Chờ thêm")

    def test_production_priority_requires_strong_known_season_cohort(self):
        rows = [film(str(n)) for n in range(1, 5)]
        records = [sample(str(n), m, 100+step*n*100) for n in range(1, 5)
                   for m, step in ((60, 0), (30, 1), (0, 2))]
        result = {r["series_id"]: r for r in self.evaluate(records, rows)}
        self.assertEqual(result["4"]["production_action"], "Ưu tiên làm")
        self.assertEqual(result["3"]["production_action"], "Có thể thử")
        self.assertEqual(result["4"]["cohort_count"], 4)
        small_group = self.evaluate(records, rows[:3])
        self.assertTrue(all(r["production_action"] == "Có thể thử" for r in small_group))
        unknown_rows = [film(str(n), title=f"作品{chr(64+n)}2") for n in range(1, 5)]
        self.assertTrue(all(r["production_action"] != "Ưu tiên làm" for r in self.evaluate(records, unknown_rows)))

    def test_stale_reset_and_incomplete_history_cannot_produce_actionable_claim(self):
        stale = [sample(minutes=150, collects=100), sample(minutes=120, collects=300), sample(minutes=100, collects=500)]
        self.assertEqual(self.evaluate(stale)[0]["production_action"], "Chờ thêm")
        reset = [sample(minutes=60, collects=1000), sample(minutes=30, collects=100), sample(collects=300)]
        row = self.evaluate(reset)[0]
        self.assertEqual(row["production_action"], "Chờ thêm")
        self.assertIn("đặt lại", row["production_reason"])
        old = film(premiere=NOW-timedelta(days=5))
        historical = self.evaluate([sample(collects=90000)], [old])[0]
        self.assertEqual(historical["production_action"], "Chờ thêm")
        self.assertIn("không phải xu hướng hiện tại", historical["production_reason"])

    def test_reset_recovers_after_three_clean_spaced_samples_over58min(self):
        records = [sample(minutes=90, collects=9000), sample(minutes=60, collects=100),
                   sample(minutes=30, collects=1100), sample(collects=2100)]
        row = self.evaluate(records)[0]
        self.assertEqual(row["production_action"], "Có thể thử")
        rows = [film(str(n)) for n in range(1, 5)]
        records += [sample(str(n), minutes, 100+step*n*10) for n in range(2, 5)
                    for minutes, step in ((60, 0), (30, 1), (0, 2))]
        top = self.evaluate(records, rows)[0]
        self.assertEqual(top["series_id"], "1")
        self.assertEqual(top["production_action"], "Ưu tiên làm")

    def test_low_action_reason_names_slow_or_flat_condition_precisely(self):
        slow = self.evaluate([sample(minutes=m, collects=v) for m, v in ((60, 100), (30, 101), (0, 102))])[0]
        self.assertIn("chỉ tăng 2 lượt lưu/giờ", slow["production_reason"])
        flat = self.evaluate([sample(minutes=m, collects=v) for m, v in ((60, 100), (30, 500), (0, 500))])[0]
        self.assertIn("hai lần đo chính xác gần nhất bằng nhau", flat["production_reason"])
        self.assertNotIn("hoặc", flat["production_reason"])

    def test_scores_override_action_order_without_erasing_evidence(self):
        rows = [film(str(n)) for n in range(1, 7)]
        records = [sample(str(n), m, 100+step*n*100) for n in range(1, 5)
                   for m, step in ((60, 0), (30, 1), (0, 2))]
        records += [sample("5", m, 100) for m in (60, 30, 0)]  # exact flat, low
        records += [sample("6", 0, 100)]  # one measurement, wait
        result = self.evaluate(records, rows)
        actions = [r["production_action"] for r in result]
        self.assertEqual(actions[0], "Ưu tiên làm")
        self.assertEqual(actions[-2:], ["Chưa ưu tiên", "Chờ thêm"])
        self.assertAlmostEqual(result[-2]["recommendation_score"], 100/180)
        self.assertEqual(result[-1]["recommendation_score"], result[-2]["recommendation_score"])
        self.assertTrue(result[-1]["score_provisional"])
        self.assertTrue(all(r["confidence_label"] == r["recommendation"] for r in result))


class NumericScoreTests(unittest.TestCase):
    @staticmethod
    def records(rates):
        return [sample(str(n), minutes, 1000+int(rate*step/2))
                for n, rate in enumerate(rates, 1) for minutes, step in ((60, 0), (30, 1), (0, 2))]

    def evaluate(self, rates, rows=None, extra=()):
        rows = rows or [film(str(n)) for n in range(1, len(rates)+1)]
        return evaluate_recommendations(rows, self.records(rates)+list(extra), now=NOW, limit=None)

    def test_exact_per_minute_formula_and_missing_last(self):
        rows = [film(str(n)) for n in range(1, 7)]
        result = self.evaluate([0, 20, 30, 40, 60], rows, [sample("6", collects=None)])
        self.assertEqual([r["series_id"] for r in result], ["5", "4", "3", "2", "1", "6"])
        for row, count in zip(result[:-1], (1060, 1040, 1030, 1020, 1000)):
            self.assertAlmostEqual(row["recommendation_score"], count/180)
            self.assertIsNone(row["score_baseline"])
            self.assertEqual(row["score_peer_count"], 0)
            self.assertEqual(row["score_rate"], row["average_collects_per_minute"])
            self.assertEqual(row["score_metric"], "average-collects-per-minute")
            self.assertEqual(row["score_collects"], count)
            self.assertEqual(row["age_minutes"], 180)
        self.assertIsNone(result[-1]["recommendation_score"])
        self.assertTrue(all(type(r["recommendation_score"]) is float for r in result[:-1]))
        self.assertTrue(all(not r["score_approximate"] for r in result[:-1]))

    def test_25minute_example_and_fractional_minutes_do_not_round_age(self):
        for seconds, count, expected in ((25*60, 250, 10), (30, 5, 10), (90, 3, 2), (25*60, 0, 0)):
            with self.subTest(seconds=seconds, count=count):
                row = evaluate_recommendations([film(premiere=NOW-timedelta(seconds=seconds))],
                    [sample(collects=count)], now=NOW)[0]
                self.assertEqual(row["recommendation_score"], expected)
                self.assertEqual(row["average_collects_per_minute"], expected)
                self.assertEqual(row["age_minutes"], seconds/60)
                self.assertEqual(row["score_collects"], count)
                self.assertIsNone(row["growth_per_hour"])

    def test_first_snapshot_scores_without_manufacturing_measured_growth(self):
        rows = [film(str(n), premiere=NOW-timedelta(hours=1)) for n in range(1, 5)]
        records = [sample(str(n), collects=value) for n, value in enumerate((0, 60, 120, 240), 1)]
        result = {r["series_id"]: r for r in evaluate_recommendations(rows, records, now=NOW, limit=None)}
        for n, value in enumerate((0, 60, 120, 240), 1):
            row = result[str(n)]
            self.assertEqual(row["average_collects_per_hour"], value)
            self.assertEqual(row["recommendation_score"], value/60)
            self.assertEqual(row["sample_count"], 1)
            self.assertTrue(row["score_provisional"])
            self.assertIsNone(row["growth_per_hour"])
            self.assertIsNone(row["collects_growth"])
            self.assertEqual(row["production_action"], "Chờ thêm")

    def test_age_is_anchored_to_collects_measurement_not_repaint_or_plays(self):
        rows = [film(str(n), premiere=NOW-timedelta(hours=6, minutes=10)) for n in range(1, 5)]
        records = [sample(str(n), minutes=30, collects=n*170) for n in range(1, 5)]
        records += [sample(str(n), collects=None, plays=10000) for n in range(1, 5)]
        result = evaluate_recommendations(rows, records, now=NOW, limit=None)
        for row in result:
            self.assertAlmostEqual(row["age_hours"], 17/3)
            self.assertAlmostEqual(row["age_minutes"], 340)
            self.assertEqual(row["age_group"], "0–6 giờ")
            self.assertAlmostEqual(row["recommendation_score"], int(row["series_id"])/2)
            self.assertAlmostEqual(row["average_collects_per_hour"], int(row["series_id"])*30)
        later = evaluate_recommendations(rows, records, now=NOW+timedelta(minutes=20), limit=None)
        for key in ("recommendation_score", "age_minutes", "score_collects"):
            self.assertEqual([r[key] for r in result], [r[key] for r in later])

    def test_nonpositive_unknown_or_future_age_cannot_create_average(self):
        for premiere in (NOW, NOW+timedelta(seconds=1), None):
            rows = [film(str(n), visible_at=premiere.isoformat() if premiere else None) for n in range(1, 5)]
            records = [sample(str(n), collects=100) for n in range(1, 5)]
            with self.subTest(premiere=premiere):
                result = evaluate_recommendations(rows, records, now=NOW, limit=None)
                self.assertTrue(all(r["average_collects_per_minute"] is None for r in result))
                self.assertTrue(all(r["recommendation_score"] is None for r in result))
        missing = evaluate_recommendations([film()], [sample(collects=None, plays=500)], now=NOW)[0]
        self.assertIsNone(missing["recommendation_score"])

    def test_short_history_or_unknown_season_scores_but_stale_reading_does_not(self):
        rows = [film(str(n)) for n in range(1, 10)]
        rows[6]["title"] = "未知作品2"
        extra = [sample("5", 30, 100), sample("5", 0, 90000),
                 sample("6", 160, 100), sample("6", 130, 200), sample("6", 100, 300)]
        extra += [sample("7", m, v) for m, v in ((60, 100), (30, 200), (0, 300))]
        extra += [sample("8", m, v) for m, v in ((40, 100), (20, 200), (0, 300))]
        extra += [sample("9", 60, 100, source="hg"), sample("9", 30, 200), sample("9", 0, 300)]
        result = {r["series_id"]: r for r in self.evaluate([0, 20, 40, 60], rows, extra)}
        for sid in ("5", "7", "8", "9"):
            self.assertIsNotNone(result[sid]["recommendation_score"])
        self.assertEqual(result["7"]["season_class"], "unknown")
        self.assertAlmostEqual(result["7"]["recommendation_score"], 300/180)
        self.assertIsNone(result["6"]["recommendation_score"])
        for sid in ("5", "8", "9"):
            self.assertTrue(result[sid]["score_provisional"])
        self.assertEqual(result["9"]["score_source"], "official-app")
        self.assertEqual(result["9"]["average_collects_per_hour"], 100)

    def test_three_samples58min_confirms_history_without_gating_score(self):
        rows = [film(str(n)) for n in range(1, 5)]
        for span, provisional in ((3480, False), (3479, True)):
            records = [sample(str(n), at=NOW-timedelta(seconds=seconds), collects=value)
                       for n in range(1, 5) for seconds, value in ((span, 100), (span/2, 200), (0, 300))]
            result = evaluate_recommendations(rows, records, now=NOW, limit=None)
            self.assertTrue(all(r["recommendation_score"] == 300/180 for r in result))
            self.assertTrue(all(r["score_provisional"] == provisional for r in result))
        result = self.evaluate([0, 20, 40])
        self.assertTrue(all(r["recommendation_score"] is not None and r["score_peer_count"] == 0 for r in result))

    def test_exact_ties_use_sid_and_do_not_interleave_cohorts(self):
        rows = [film(str(n), premiere=NOW-timedelta(hours=3 if n <= 4 else 8)) for n in range(1, 9)]
        result = self.evaluate([10, 20, 30, 40, 110, 120, 130, 140], rows)
        self.assertEqual([r["series_id"] for r in result], ["4", "3", "2", "1", "8", "7", "6", "5"])
        tied = self.evaluate([0, 20, 40, 40, 60])
        self.assertEqual([r["series_id"] for r in tied if r["score_collects"] == 1040], ["3", "4"])

    def test_only_own_coarse_count_marks_score_approximate(self):
        rows = [film(str(n)) for n in range(1, 5)]
        records = self.records([100, 200, 300])
        records += [sample("4", m, v) for m, v in ((60, 10000), (30, 11000), (0, 12000))]
        result = {r["series_id"]: r for r in evaluate_recommendations(rows, records, now=NOW, limit=None)}
        self.assertTrue(result["4"]["score_approximate"])
        self.assertIn("xấp xỉ", result["4"]["score_reason"])
        self.assertIn("≈", result["4"]["score_reason"])
        self.assertTrue(all(not result[sid]["score_approximate"] for sid in ("1", "2", "3")))

    def test_other_films_and_age_groups_cannot_change_own_score(self):
        own = film(premiere=NOW-timedelta(minutes=25), title="未知作品2")
        first = evaluate_recommendations([own], [sample(collects=250)], now=NOW)[0]
        others = [film(str(n), premiere=NOW-timedelta(hours=n), title=f"故事{chr(64+n)}第二季") for n in range(2, 9)]
        records = [sample(collects=250)] + [sample(str(n), collects=n*10000) for n in range(2, 9)]
        combined = next(r for r in evaluate_recommendations([own]+others, records, now=NOW, limit=None) if r["series_id"] == "1")
        self.assertEqual(first["recommendation_score"], 10)
        for key in ("recommendation_score", "score_rate", "score_approximate", "score_peer_count", "score_baseline"):
            self.assertEqual(first[key], combined[key])

    def test_reset_keeps_current_average_but_never_reuses_old_growth(self):
        rows = [film(str(n)) for n in range(1, 6)]
        records = self.records([0, 20, 40, 60])
        records += [sample("5", 60, 10000), sample("5", 30, 100), sample("5", 0, 200)]
        result = {r["series_id"]: r for r in evaluate_recommendations(rows, records, now=NOW, limit=None)}
        self.assertAlmostEqual(result["5"]["recommendation_score"], 200/180)
        self.assertAlmostEqual(result["5"]["average_collects_per_hour"], 200/3)
        self.assertEqual(result["5"]["growth_per_hour"], 200)
        self.assertTrue(result["5"]["score_provisional"])


class ScoreDeltaTests(unittest.TestCase):
    @staticmethod
    def fixture(values=None, premiere=None):
        rows = [film(str(n), premiere=premiere or NOW-timedelta(hours=3)) for n in range(1, 5)]
        values = values or ([100, 130, 160, 250], [100, 110, 120, 130],
                            [100, 120, 140, 160], [100, 140, 180, 220])
        records = [sample(str(n), minutes, value) for n, readings in enumerate(values, 1)
                   for minutes, value in zip((90, 60, 30, 0), readings)]
        return rows, records

    def evaluate(self, rows, records, now=NOW):
        return {r["series_id"]: r for r in evaluate_score_updates(rows, records, now=now, limit=None)}

    def test_actual_delta_decomposition_and_two_saved_times(self):
        rows, records = self.fixture()
        row = self.evaluate(rows, records)["1"]
        self.assertAlmostEqual(row["score_previous"], 160/150)
        self.assertAlmostEqual(row["recommendation_score"], 250/180)
        self.assertAlmostEqual(row["score_delta"], 250/180-160/150)
        self.assertAlmostEqual(row["score_delta_rate"], 250/180-160/150)
        self.assertIsNone(row["score_delta_baseline"])
        self.assertEqual(row["score_current_at"], observation_timestamp(NOW))
        self.assertEqual(row["score_previous_at"], observation_timestamp(NOW-timedelta(minutes=30)))
        self.assertEqual(row["score_source"], row["score_previous_source"])
        self.assertIn("Tính lại cùng thông tin phim hiện có", row["score_delta_reason"])

    def test_actual_zero_and_first_snapshot_unknown_delta_are_distinct(self):
        rows, records = self.fixture(tuple([30*n, 40*n, 50*n, 60*n] for n in range(1, 5)))
        self.assertTrue(all(r["score_delta"] == 0.0 for r in self.evaluate(rows, records).values()))
        first = [r for r in records if r["observed_at"] == NOW.isoformat()]
        result = self.evaluate(rows, first)
        self.assertTrue(all(r["recommendation_score"] is not None for r in result.values()))
        self.assertTrue(all(r["score_delta"] is None and r["score_previous"] is None for r in result.values()))

    def test_second_snapshot_compares_same_average_formula_before_trend_confirmation(self):
        rows, records = self.fixture()
        records = [r for r in records if r["observed_at"] in
                   {NOW.isoformat(), (NOW-timedelta(minutes=30)).isoformat()}]
        result = self.evaluate(rows, records)
        self.assertAlmostEqual(result["1"]["recommendation_score"], 250/180)
        self.assertAlmostEqual(result["1"]["score_delta"], 250/180-160/150)
        self.assertTrue(all(r["score_provisional"] for r in result.values()))
        self.assertTrue(all(r["sample_count"] == 2 for r in result.values()))

    def test_missing_batch_uses_last_two_own_readings_but_source_switch_and_reset_do_not_fake_jump(self):
        rows, records = self.fixture()
        for missing_at, own_current, own_previous, current_rate, previous_rate in (
                (NOW, NOW-timedelta(minutes=30), NOW-timedelta(minutes=60), 160/150, 130/120),
                (NOW-timedelta(minutes=30), NOW, NOW-timedelta(minutes=60), 250/180, 130/120)):
            changed = [{**r, "collects": None, "plays": 10000} if r["series_id"] == "1" and
                       r["observed_at"] == missing_at.isoformat() else r for r in records]
            row = self.evaluate(rows, changed)["1"]
            self.assertAlmostEqual(row["recommendation_score"], current_rate)
            self.assertAlmostEqual(row["score_previous"], previous_rate)
            self.assertAlmostEqual(row["score_delta"], current_rate-previous_rate)
            self.assertEqual(row["score_current_at"], observation_timestamp(own_current))
            self.assertEqual(row["score_previous_at"], observation_timestamp(own_previous))
        switched = [{**r, "source": "hg"} if r["series_id"] == "1" and r["observed_at"] == NOW.isoformat()
                    else r for r in records]
        row = self.evaluate(rows, switched)["1"]
        self.assertIsNone(row["score_delta"])
        self.assertIn("Nguồn đo thay đổi", row["score_delta_reason"])
        reset = [{**r, "collects": 1} if r["series_id"] == "1" and r["observed_at"] == NOW.isoformat()
                 else r for r in records]
        row = self.evaluate(rows, reset)["1"]
        self.assertIsNone(row["score_delta"])
        self.assertIn("đặt lại", row["score_delta_reason"])

    def test_age_bucket_crossing_keeps_valid_per_minute_delta(self):
        rows, records = self.fixture(premiere=NOW-timedelta(hours=6, minutes=10))
        row = self.evaluate(rows, records)["1"]
        self.assertAlmostEqual(row["recommendation_score"], 250/370)
        self.assertAlmostEqual(row["score_previous"], 160/340)
        self.assertAlmostEqual(row["score_delta"], 250/370-160/340)
        self.assertIsNone(row["score_delta_baseline"])

    def test_other_films_movement_cannot_change_own_delta(self):
        rows, records = self.fixture(([100, 150, 200, 240], [100, 200, 300, 325],
                                      [100, 250, 400, 400], [100, 300, 500, 500]))
        row = self.evaluate(rows, records)["1"]
        self.assertEqual(row["score_delta"], 0)
        self.assertEqual(row["score_delta_rate"], 0)
        self.assertIsNone(row["score_delta_baseline"])
        alone = self.evaluate(rows[:1], [r for r in records if r["series_id"] == "1"])["1"]
        self.assertEqual(alone["score_delta"], row["score_delta"])
        self.assertEqual(alone["recommendation_score"], row["recommendation_score"])

    def test_repaint_keeps_epoch_age_and_points_but_wall_staleness_masks(self):
        rows, records = self.fixture(premiere=NOW-timedelta(hours=5, minutes=50))
        first = self.evaluate(rows, records)["1"]
        later = self.evaluate(rows, records, now=NOW+timedelta(minutes=30))["1"]
        for name in ("recommendation_score", "score_delta", "score_current_at", "score_previous_at", "age_hours", "age_group"):
            self.assertEqual(first[name], later[name])
        stale = self.evaluate(rows, records, now=NOW+timedelta(minutes=91))["1"]
        self.assertIsNone(stale["recommendation_score"])
        self.assertIsNone(stale["score_delta"])
        self.assertEqual(stale["score_current_at"], first["score_current_at"])

    def test_old_film_27hour_last_epoch_does_not_hide_missing48hour_coverage(self):
        premiere = NOW-timedelta(hours=50)
        rows = [film(str(n), premiere=premiere) for n in range(1, 5)]
        records = [sample(str(n), at=premiere+timedelta(hours=26+step/2), collects=100+step*n*10)
                   for n in range(1, 5) for step in range(3)]
        result = self.evaluate(rows, records)
        self.assertTrue(all(r["tracking_finished"] and not r["tracking_complete"] for r in result.values()))
        self.assertTrue(all(r["recommendation_score"] is None and r["score_delta"] is None for r in result.values()))

    def test_post48hour_refresh_and_outside_reference_sid_cannot_advance_epochs(self):
        premiere = NOW-timedelta(hours=55)
        end = premiere+timedelta(hours=48)
        rows, original = self.fixture(premiere=premiere)
        records = [{**r, "observed_at": (parse_time-timedelta(hours=7)).isoformat()}
                   for r in original for parse_time in [datetime.fromisoformat(r["observed_at"])]]
        records += [sample(str(n), collects=99999) for n in range(1, 5)]
        records += [sample("999", collects=99999)]
        result = self.evaluate(rows, records)
        self.assertTrue(all(r["score_current_at"] == observation_timestamp(end) for r in result.values()))
        self.assertTrue(all(r["tracking_finished"] and r["tracking_complete"] for r in result.values()))
        self.assertTrue(all("không phải xu hướng hiện tại" in r["score_reason"] for r in result.values()))


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name)
        self.store = DailyStore(self.path)
        self.now = datetime.now(timezone.utc).replace(microsecond=0)
        self.today = self.now.astimezone().date()

    def tearDown(self):
        self.tmp.cleanup()

    def save(self, sid="1", **extra):
        row = film(sid, premiere=self.now-timedelta(minutes=90), **extra)
        self.store.save_app([row])
        return row

    def observations(self):
        with self.store._connection() as db:
            return [dict(r) for r in db.execute("SELECT * FROM metric_observations ORDER BY observed_at,series_id")]

    def test_per_item_times_share_one_transaction_and_retries_are_idempotent(self):
        self.save("1")
        self.save("2")
        measured = self.now-timedelta(minutes=30)
        rows = [{"series_id": "1", "collects": 600}, {"series_id": "1", "plays": 900},
                {"series_id": "2", "collects": 300}]
        statements = []
        connection = self.store._connection
        @contextmanager
        def traced():
            with connection() as db:
                db.set_trace_callback(statements.append)
                yield db
        with mock.patch.object(self.store, "_connection", side_effect=traced):
            self.assertEqual(self.store.record_metric_observations(rows, observed_at=self.now,
                observation_times={"1": measured.isoformat()}), 2)
        self.assertEqual(sum(sql.startswith("BEGIN IMMEDIATE") for sql in statements), 1)
        self.assertEqual(sum(sql.startswith("DELETE FROM metric_observations") for sql in statements), 1)
        self.store.record_metric_observations(rows, observed_at=self.now,
            observation_times={"1": measured.astimezone(timezone(timedelta(hours=7))).isoformat()})
        actual = {row["series_id"]: row for row in self.observations()}
        self.assertEqual(len(self.observations()), 2)
        self.assertEqual(actual["1"]["observed_at"], observation_timestamp(measured))
        self.assertEqual((actual["1"]["collects"], actual["1"]["plays"]), (600, 900))
        self.assertEqual(actual["2"]["observed_at"], observation_timestamp(self.now))

    def test_invalid_item_time_rejects_whole_batch_before_writing(self):
        self.save("1")
        self.save("2")
        for invalid in (None, "bad", self.now.replace(tzinfo=None), self.now+timedelta(minutes=2)):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.store.record_metric_observations(
                    [{"series_id": "1", "collects": 100}, {"series_id": "2", "collects": 200}],
                    observed_at=self.now, observation_times={"2": invalid})
            self.assertEqual(self.observations(), [])

    def test_long_scan_uses_measurement_age_and_keeps_reading_before_48hour_boundary(self):
        early = self.now-timedelta(minutes=30)
        premieres = {"1": self.now-timedelta(minutes=90),
                     "2": self.now-timedelta(hours=48, minutes=15)}
        self.store.save_app([film(sid, premiere=at) for sid, at in premieres.items()])
        self.store.record_metric_observations([{"series_id": sid, "collects": 600} for sid in premieres],
            observed_at=self.now, observation_times={sid: early for sid in premieres})
        first_day = min(premieres.values()).astimezone().date()
        actual = {row["series_id"]: row for row in self.store.recommendation_rows(first_day, self.today, limit=None)}
        self.assertAlmostEqual(actual["1"]["recommendation_score"], 10)
        self.assertEqual(actual["1"]["age_minutes"], 60)
        self.assertAlmostEqual(actual["2"]["recommendation_score"], 600/(47*60+45))
        self.assertTrue(actual["2"]["tracking_finished"])
        self.assertTrue(actual["2"]["tracking_complete"])
        self.assertTrue(all(row["score_current_at"] == observation_timestamp(early) for row in actual.values()))

    def test_different_measurement_times_finish_in_bounded_passes_without_losing_films(self):
        import hongguo_daily as daily
        premiere = self.now-timedelta(hours=3)
        ids = [str(n) for n in range(1, 29)]
        self.store.save_app([film(sid, premiere=premiere) for sid in ids])
        measured = {sid: self.now-timedelta(seconds=int(sid)) for sid in ids}
        self.store.record_metric_observations([{"series_id": sid, "collects": int(sid)*100} for sid in ids],
            observed_at=self.now, observation_times=measured)
        day = premiere.astimezone().date()
        for complete in (12, 24, 28):
            with mock.patch("hongguo_daily.evaluate_score_updates", wraps=daily.evaluate_score_updates) as evaluate:
                rows = self.store.recommendation_rows(day, day, limit=None)
                self.assertLessEqual(evaluate.call_count, 13)  # Current view plus at most12 epochs.
            self.assertEqual({row["series_id"] for row in rows}, set(ids))
            self.assertEqual(sum(row["recommendation_score"] is not None for row in rows), complete)
            self.assertEqual(self.store.recommendation_backfill_pending(day, day), complete < 28)
        for row in rows:
            sid = row["series_id"]
            self.assertEqual(row["score_current_at"], observation_timestamp(measured[sid]))
            self.assertAlmostEqual(row["recommendation_score"], int(sid)*100/(180-int(sid)/60))

    def test_raw_observations_never_copy_coalesced_series_totals(self):
        self.save(collects=800)
        first = self.now-timedelta(minutes=30)
        self.store.record_metric_observations([{"series_id": "1", "collects": 800}], observed_at=first)
        self.store.save_app_updates([{"series_id": "1", "plays": 1200, "collects": None}])
        self.store.record_metric_observations([{"series_id": "1", "plays": 1200, "collects": None}], observed_at=self.now)
        records = self.observations()
        self.assertEqual([r["collects"] for r in records], [800, None])
        self.assertEqual(records[1]["plays"], 1200)
        result = self.store.recommendation_rows(self.today-timedelta(days=1), self.today)[0]
        self.assertEqual(result["sample_count"], 1)

    def test_same_timestamp_dedup_upsert_timezone_normalization_and_restart(self):
        self.save()
        stamp = self.now-timedelta(minutes=10)
        self.store.record_metric_observations([{"series_id": "1", "collects": 0}, {"series_id": "1", "plays": 50}], observed_at=stamp)
        offset = stamp.astimezone(timezone(timedelta(hours=7))).isoformat()
        self.store.record_metric_observations([{"series_id": "1", "score": 9.1, "collects": None}], observed_at=offset)
        self.store = DailyStore(self.path)
        records = self.observations()
        self.assertEqual(len(records), 1)
        self.assertEqual((records[0]["collects"], records[0]["plays"], records[0]["score"]), (0, 50, 9.1))

    def test_invalid_metrics_unknown_sid_all_missing_do_not_create_history(self):
        self.save()
        count = self.store.record_metric_observations([
            {"series_id": "1", "collects": True, "plays": -1, "score": float("nan")},
            {"series_id": "999", "collects": 100}, {"series_id": "1", "collects": None},
            {"series_id": 1, "collects": 20}, {"series_id": "x", "collects": 20}], observed_at=self.now)
        self.assertEqual(count, 0)
        self.assertEqual(self.observations(), [])
        with self.assertRaises(ValueError):
            self.store.record_metric_observations([], observed_at=self.now.replace(tzinfo=None))
        with self.assertRaises(ValueError):
            self.store.record_metric_observations([], source="mixed")

    def test_first48h_retained_beyond30days_other_old_metrics_pruned(self):
        premiere = self.now-timedelta(days=45)
        self.store.save_app([film("1", premiere=premiere)])
        first = premiere+timedelta(hours=1)
        self.assertEqual(self.store.record_metric_observations([{"series_id": "1", "collects": 100}], observed_at=first), 1)
        with self.store._connection() as db:
            db.execute("INSERT INTO metric_observations(series_id,source,observed_at,collects) VALUES (?,?,?,?)",
                       ("1", "official-app", observation_timestamp(premiere+timedelta(days=3)), 1000))
        self.store.record_metric_observations([], observed_at=self.now)
        self.assertEqual(len(self.observations()), 1)
        self.assertEqual(self.observations()[0]["collects"], 100)

    def test_historical_store_fetches_window_not_newest_current_totals(self):
        premiere = self.now-timedelta(days=40)
        end = premiere+timedelta(hours=48)
        self.store.save_app([film("1", premiere=premiere)])
        for minutes, count in ((60, 100), (30, 150), (0, 200)):
            self.store.record_metric_observations([{"series_id": "1", "collects": count}], observed_at=end-timedelta(minutes=minutes))
        self.store.record_metric_observations([{"series_id": "1", "collects": 100000}], observed_at=self.now)
        day = premiere.astimezone().date()
        row = self.store.recommendation_rows(day, day)[0]
        self.assertEqual(row["growth_per_hour"], 100)
        self.assertTrue(row["tracking_complete"])

    def test_tracking_ids_use_exact48h_manual_and_genre_filters_not_old_count_gates(self):
        for sid, age in (("1", 1), ("2", 47.99), ("3", 48.01), ("4", -1)):
            self.store.save_app([film(sid, premiere=self.now-timedelta(hours=age))])
        self.store.exclude(["1"])
        self.assertEqual(set(self.store.tracking_refresh_ids(self.now)), {"2"})
        self.store.save_app([film("5", premiere=self.now-timedelta(hours=2), collects=2, episode_count=5),
                             film("6", premiere=self.now-timedelta(hours=2), content_type="ai-drama"),
                             film("7", premiere=self.now-timedelta(hours=2), tags=["穿越"]),
                             film("8", premiere=self.now-timedelta(hours=2), width=9, height=16)])
        self.assertEqual(set(self.store.tracking_refresh_ids(self.now, content_types=["comic-drama"], excluded_genres=["穿越"])), {"2", "5"})
        self.assertEqual(self.store.tracking_refresh_ids(self.now, content_types=[]), [])

    def test_filters_and_date_range_strict_rank_only_context_no_outside_union(self):
        rows = [film("1", premiere=self.now, title="Wanted", collects=150),
                film("2", premiere=self.now-timedelta(days=5), title="Outside", collects=150),
                film("3", premiere=self.now, title="Hidden", tags=["穿越"]),
                film("4", premiere=self.now, title="Manual"),
                film("5", premiere=self.now, title="Vertical", width=9, height=16),
                film("6", premiere=self.now, title="Unknown", visible_at=None),
                film("7", premiere=self.now, title="Small", episode_count=50, collects=50),
                film("8", premiere=self.now, title="AI", content_type="ai-drama")]
        self.store.save_app(rows)
        self.store.exclude(["4"])
        with self.store._connection() as db:
            stamp = observation_timestamp(self.now-timedelta(minutes=1))
            db.executemany("INSERT INTO hg_rank VALUES (?,?,?,?)", [(stamp, "board", n, sid) for n, sid in enumerate(("2", "6", "1"), 1)])
        result = self.store.recommendation_rows(self.today, self.today, ["comic-drama"],
                    excluded_genres=["穿越"], over_80_episodes=True, over_100_collects=True, list_keys=["board"])
        self.assertEqual([r["series_id"] for r in result], ["1"])
        self.assertIn("Top 3 · board", result[0]["recommendation_detail"])
        self.assertEqual(self.store.recommendation_rows(self.today, self.today, query="Wanted")[0]["series_id"], "1")

    def test_top50_positions_only_and_limit_is_deterministic(self):
        self.save("1")
        self.save("2")
        with self.store._connection() as db:
            stamp = observation_timestamp(self.now-timedelta(minutes=1))
            db.executemany("INSERT INTO hg_rank VALUES (?,?,?,?)", [(stamp, "board", 51, "1"), (stamp, "board", 50, "2")])
        rows = self.store.recommendation_rows(self.today-timedelta(days=1), self.today, list_keys=["board"])
        by_id = {r["series_id"]: r for r in rows}
        self.assertNotIn("Top 51", by_id["1"]["recommendation_detail"])
        self.assertIn("Top 50", by_id["2"]["recommendation_detail"])
        limited = self.store.recommendation_rows(self.today-timedelta(days=1), self.today, list_keys=["board"], limit=1)
        self.assertEqual(limited[0]["series_id"], rows[0]["series_id"])
        self.assertEqual(limited[0]["recommendation_order"], 1)

    def test_known_exact_base_outside_selected_day_is_classification_only(self):
        self.store.save_app([film("1", premiere=self.now-timedelta(days=5), title="异世真仙修炼"),
                             film("2", premiere=self.now, title="异世真仙修炼2")])
        rows = self.store.recommendation_rows(self.today, self.today)
        self.assertEqual([r["series_id"] for r in rows], ["2"])
        self.assertEqual(rows[0]["season_class"], "sequel")

    def test_unbounded_daily_table_matches_filtered_titles_and_never_writes_history(self):
        premiere = self.now-timedelta(hours=2)
        items = [film(str(n), premiere=premiere, title=f"Daily {n:04d} Alpha")
                 for n in range(1, 1006)]
        items += [film("1006", premiere=premiere, title="Hidden genre", tags=["穿越"]),
                  film("1007", premiere=premiere, title="Manual"),
                  film("1008", premiere=premiere, title="Portrait", portrait=True),
                  film("1009", premiere=premiere, title="Unknown date", visible_at=None),
                  film("1010", premiere=premiere-timedelta(days=5), title="Old"),
                  film("1011", premiere=premiere, title="Few episodes", episode_count=10)]
        self.store.save_app(items)
        self.store.exclude(["1007"])
        for minutes, value in ((60, 100), (30, 200), (0, 300)):
            self.store.record_metric_observations([{"series_id": "1", "collects": value}],
                                                 observed_at=self.now-timedelta(minutes=minutes))
        day = premiere.astimezone().date()
        filters = {"content_types": ["comic-drama"], "excluded_genres": ["穿越"],
                   "over_80_episodes": True, "over_100_collects": True}
        expected = self.store.list_titles(day, day, **filters)
        with self.store._connection() as db:
            before = list(db.iterdump())
        with mock.patch("hongguo_daily.datetime", wraps=datetime) as clock:
            clock.now.return_value = self.now
            with mock.patch.object(self.store, "record_metric_observations", side_effect=AssertionError("query must not record")):
                all_rows = self.store.recommendation_rows(day, day, **filters, limit=None)
                top20 = self.store.recommendation_rows(day, day, **filters)
        self.assertEqual(len(all_rows), 1005)
        self.assertEqual({r["series_id"] for r in all_rows}, {r["series_id"] for r in expected})
        self.assertEqual([r["recommendation_order"] for r in all_rows], list(range(1, 1006)))
        self.assertEqual(top20, all_rows[:20])
        with self.store._connection() as db:
            self.assertEqual([line for line in db.iterdump() if not line.startswith('INSERT INTO "recommendation_')], before)

    def test_own_scores_are_independent_of_other_days_and_display_filters(self):
        day = self.today-timedelta(days=5)
        local_noon = datetime.combine(day, datetime.min.time()).astimezone()+timedelta(hours=12)
        specs = [
            ("1", 0, 0, {"tags": ["穿越"], "episode_count": 10, "collects": 50}),
            ("2", 0, 20, {}),
            ("3", 0, 40, {"tags": ["穿越"]}),
            ("4", 0, 60, {"title": "Target", "tags": ["玄幻"]}),
            ("5", -1, 1000, {"tags": ["穿越"]}),
            ("6", -2, 100000, {}),
            ("7", 1, 100000, {}),
        ]
        for sid, offset, rate, extra in specs:
            premiere = (local_noon+timedelta(days=offset)).astimezone(timezone.utc)
            self.store.save_app([film(sid, premiere=premiere, **extra)])
            end = premiere+timedelta(hours=48)
            for minutes, step in ((60, 0), (30, 1), (0, 2)):
                self.store.record_metric_observations([{"series_id": sid, "collects": 1000+int(rate*step/2)}],
                                                     observed_at=end-timedelta(minutes=minutes))
        self.store.exclude(["2"])
        filters = [{}, {"query": "Target"}, {"genre": "玄幻"}, {"excluded_genres": ["穿越"]},
                   {"over_80_episodes": True}, {"over_100_collects": True},
                   {"query": "Target", "genre": "玄幻", "excluded_genres": ["穿越"],
                    "over_80_episodes": True, "over_100_collects": True}]
        for selected in filters:
            with self.subTest(selected=selected):
                rows = self.store.recommendation_rows(day, day, limit=None, **selected)
                target = next(r for r in rows if r["series_id"] == "4")
                self.assertEqual(target["score_peer_count"], 0)
                self.assertIsNone(target["score_baseline"])
                self.assertAlmostEqual(target["recommendation_score"], 1060/(48*60))
                self.assertIn("không phải xu hướng hiện tại", target["score_reason"])
                self.assertNotIn("2", [r["series_id"] for r in rows])  # manually hidden display, stable peer
                self.assertFalse({"5", "6", "7"}.intersection(r["series_id"] for r in rows))
                if "excluded_genres" in selected:
                    self.assertEqual([r["series_id"] for r in rows], ["4"])
        full = self.store.recommendation_rows(day, day, limit=None)
        self.assertEqual(self.store.recommendation_rows(day, day, limit=1), full[:1])

    def test_delta_loader_reaches6hours_before_previous_epoch_and_reopen_is_readonly(self):
        premiere = self.now-timedelta(hours=14)
        self.store.save_app([film(str(n), premiere=premiere, title="Target" if n == 1 else f"Peer {chr(64+n)}")
                             for n in range(1, 5)])
        for minutes, subject in ((390, 0), (300, 100), (60, 200), (30, 250), (0, 300)):
            self.store.record_metric_observations(
                [{"series_id": str(n), "collects": subject if n == 1 else 100} for n in range(1, 5)],
                observed_at=self.now-timedelta(minutes=minutes))
        day = premiere.astimezone().date()
        with self.store._connection() as db:
            before = list(db.iterdump())
        row = next(r for r in self.store.recommendation_rows(day, day, limit=None) if r["series_id"] == "1")
        self.assertAlmostEqual(row["recommendation_score"], 300/(14*60))
        self.assertAlmostEqual(row["score_previous"], 250/(13.5*60))
        self.assertAlmostEqual(row["score_delta"], 300/(14*60)-250/(13.5*60))
        reopened = DailyStore(self.path).recommendation_rows(day, day, query="Target", limit=None)[0]
        for name in ("score_current_at", "score_previous_at", "recommendation_score", "score_previous", "score_delta"):
            self.assertEqual(row[name], reopened[name])
        with self.store._connection() as db:
            self.assertEqual([line for line in db.iterdump() if not line.startswith('INSERT INTO "recommendation_')], before)

    def saved_points(self):
        with self.store._connection() as db:
            return [dict(row) for row in db.execute("SELECT * FROM recommendation_points ORDER BY context_key,series_id")]

    def seed_score_points(self, *, age=3, ago=0):
        anchor=self.now-timedelta(minutes=ago)
        premiere=anchor-timedelta(hours=age)
        self.store.save_app([film(str(n),premiere=premiere,title="Target" if n==1 else f"Peer {chr(64+n)}") for n in range(1,5)])
        values=([100,130,160,250],[100,110,120,130],[100,120,140,160],[100,140,180,220])
        for index,minutes in enumerate((90,60,30,0)):
            self.store.record_metric_observations([{"series_id":str(n),"collects":counts[index]} for n,counts in enumerate(values,1)],
                                                  observed_at=anchor-timedelta(minutes=minutes))
        return premiere.astimezone().date(),anchor

    def test_first_snapshot_is_saved_and_second_snapshot_adds_delta_without_history_gate(self):
        premiere = self.now-timedelta(hours=1)
        self.store.save_app([film(str(n), premiere=premiere, collects=900000) for n in range(1, 5)])
        self.store.record_metric_observations(
            [{"series_id": str(n), "collects": count} for n, count in enumerate((61, 70, 80, 100), 1)],
            observed_at=self.now)
        day = premiere.astimezone().date()
        before = self.observations()
        first = {r["series_id"]: r for r in self.store.recommendation_rows(day, day, limit=None)}
        row = first["1"]
        self.assertEqual(row["average_collects_per_hour"], 61)
        self.assertIsNone(row["score_baseline"])
        self.assertAlmostEqual(row["recommendation_score"], 61/60)
        self.assertTrue(row["score_provisional"])
        self.assertIsNone(row["score_delta"])
        self.assertIsNone(row["growth_per_hour"])
        self.assertEqual(len(self.saved_points()), 4)
        self.assertEqual(self.observations(), before)
        reopened = next(r for r in DailyStore(self.path).recommendation_rows(day, day, limit=None)
                        if r["series_id"] == "1")
        self.assertEqual(reopened["average_collects_per_hour"], 61)
        self.assertAlmostEqual(reopened["average_collects_per_minute"], 61/60)
        self.assertEqual(reopened["score_collects"], 61)
        self.assertEqual(reopened["age_minutes"], 60)
        persisted = json.loads(next(p["payload"] for p in self.saved_points() if p["series_id"] == "1"))
        for field in ("average_collects_per_minute", "score_collects", "age_minutes", "recommendation_score"):
            self.assertEqual(persisted[field], reopened[field])
        self.assertEqual(reopened["score_formula_version"], SCORE_FORMULA_VERSION)
        self.assertIsNone(reopened["score_delta"])
        later = self.now+timedelta(minutes=30)
        with mock.patch("hongguo_daily.datetime", wraps=datetime) as clock:
            clock.now.return_value = later
            self.store.record_metric_observations(
                [{"series_id": str(n), "collects": count} for n, count in enumerate((120, 90, 120, 150), 1)],
                observed_at=later)
            second = next(r for r in self.store.recommendation_rows(day, day, limit=None)
                          if r["series_id"] == "1")
        self.assertEqual(second["average_collects_per_hour"], 80)
        self.assertAlmostEqual(second["recommendation_score"], 120/90)
        self.assertAlmostEqual(second["score_previous"], 61/60)
        self.assertAlmostEqual(second["score_delta"], 120/90-61/60)
        self.assertTrue(second["score_provisional"])
        self.assertEqual(second["sample_count"], 2)

    def test_formula_upgrade_recomputes_minutes_without_mixing_saved_v2_scores(self):
        day, anchor = self.seed_score_points()
        self.store.recommendation_rows(day, day, limit=None)
        points = self.saved_points()
        with self.store._connection() as db:
            for point in points:
                context = json.loads(point["context_key"])
                context[0] = "excess-average-48h-v2"
                payload = json.loads(point["payload"])
                payload["recommendation_score"] = 999999
                payload["score_delta"] = 888888
                payload["score_formula_version"] = "excess-average-48h-v2"
                payload.pop("average_collects_per_minute", None)
                old_context = json.dumps(context, separators=(",", ":"))
                db.execute("UPDATE recommendation_points SET context_key=?,payload=? WHERE context_key=? AND series_id=?",
                           (old_context, json.dumps(payload), point["context_key"], point["series_id"]))
            db.execute("DELETE FROM recommendation_point_contexts")
        row = next(r for r in self.store.recommendation_rows(day, day, limit=None) if r["series_id"] == "1")
        self.assertEqual(row["score_formula_version"], "saves-per-minute-48h-v3")
        self.assertAlmostEqual(row["recommendation_score"], 250/180)
        self.assertAlmostEqual(row["score_delta"], 250/180-160/150)
        saved = self.saved_points()
        self.assertEqual(len(saved), 8)
        legacy = [p for p in saved if json.loads(p["context_key"])[0] == "excess-average-48h-v2"]
        self.assertEqual(len(legacy), 4)
        self.assertTrue(all(json.loads(p["payload"])["recommendation_score"] == 999999 for p in legacy))

    def test_cold_upgrade_retains_stale_score_and_delta_then_reopen_does_not_rewrite(self):
        day,anchor=self.seed_score_points(ago=108)
        result={row["series_id"]:row for row in self.store.recommendation_rows(day,day,limit=None)}
        row=result["1"]
        self.assertAlmostEqual(row["recommendation_score"],250/180)
        self.assertAlmostEqual(row["score_delta"],250/180-160/150)
        self.assertTrue(row["score_retained"] and row["score_stale"] and row["delta_retained"])
        self.assertEqual(row["score_as_of"],observation_timestamp(anchor))
        self.assertEqual(len(self.saved_points()),4)
        saved=self.saved_points()
        raw=self.observations()
        reopened=DailyStore(self.path).recommendation_rows(day,day,query="Target",limit=None)[0]
        self.assertAlmostEqual(reopened["recommendation_score"],250/180)
        self.assertAlmostEqual(reopened["score_delta"],250/180-160/150)
        self.assertEqual(self.saved_points(),saved)
        self.assertEqual(self.observations(),raw)

    def test_partial_new_scan_preserves_absent_films_coherent_saved_tuple(self):
        day,anchor=self.seed_score_points(ago=30)
        first={row["series_id"]:row for row in self.store.recommendation_rows(day,day,limit=None)}["1"]
        # A later source response has no collects for the target and cannot
        # turn peer-only movement into a replacement score or erase its delta.
        later=anchor+timedelta(minutes=30)
        self.store.record_metric_observations([{"series_id":"1","plays":777},
            {"series_id":"2","collects":150}],observed_at=later)
        with mock.patch("hongguo_daily.datetime",wraps=datetime) as clock:
            clock.now.return_value=later
            result=self.store.recommendation_rows(day,day,query="Target",limit=None)[0]
        for key in ("recommendation_score","score_delta","growth_per_hour","average_collects_per_hour","score_rate","score_baseline","age_hours",
                    "score_current_at","score_previous_at","score_source","cohort_group"):
            self.assertEqual(result[key],first[key],key)
        self.assertTrue(result["score_retained"] and result["delta_retained"])
        self.assertEqual(result["score_latest_attempt_at"],observation_timestamp(later))

    def test_cold_backfill_finds_valid_point_before_new_incomplete_epoch(self):
        day,anchor=self.seed_score_points(ago=240)
        self.store.record_metric_observations([{"series_id":"2","collects":1}],observed_at=self.now)
        row=self.store.recommendation_rows(day,day,query="Target",limit=None)[0]
        self.assertAlmostEqual(row["recommendation_score"],250/180)
        self.assertAlmostEqual(row["score_delta"],250/180-160/150)
        self.assertEqual(row["score_current_at"],observation_timestamp(anchor))
        self.assertTrue(row["score_retained"])

    def test_saved_point_does_not_replace_current_metadata_or_rewrite_same_epoch(self):
        day,anchor=self.seed_score_points()
        self.store.recommendation_rows(day,day,limit=None)
        saved=self.saved_points()
        self.store.save_app_updates([{"series_id":"1","episode_count":321}])
        self.store.record_metric_observations([{"series_id":"1","collects":9999}],observed_at=anchor)
        row=self.store.recommendation_rows(day,day,query="Target",limit=None)[0]
        self.assertEqual(row["episode_count"],321)
        self.assertAlmostEqual(row["recommendation_score"],250/180)
        self.assertAlmostEqual(row["score_delta"],250/180-160/150)
        self.assertEqual(self.saved_points(),saved)

    def test_retained_27hour_point_is_not_a_completed48hour_result(self):
        day,anchor=self.seed_score_points(age=27,ago=24*60)
        row=self.store.recommendation_rows(day,day,query="Target",limit=None)[0]
        self.assertAlmostEqual(row["recommendation_score"],250/(27*60))
        self.assertAlmostEqual(row["score_delta"],250/(27*60)-160/(26.5*60))
        self.assertTrue(row["tracking_finished"])
        self.assertFalse(row["tracking_complete"])
        self.assertTrue(row["score_retained"])
        self.assertIn("chưa phải kết quả đầy đủ 48",row["score_retention_reason"])

    def test_new_point_crossing_age_bucket_uses_recomputed_minute_delta(self):
        day,anchor=self.seed_score_points(ago=30)
        self.store.recommendation_rows(day,day,limit=None)
        with self.store._connection() as db:
            db.execute("UPDATE series SET visible_at=?",(observation_timestamp(anchor-timedelta(hours=5,minutes=50)),))
        later=anchor+timedelta(minutes=30)
        self.store.record_metric_observations([{"series_id":str(n),"collects":300+n*100} for n in range(1,5)],observed_at=later)
        with mock.patch("hongguo_daily.datetime",wraps=datetime) as clock:
            clock.now.return_value=later
            row=self.store.recommendation_rows(day,day,query="Target",limit=None)[0]
        self.assertEqual(row["score_current_at"],observation_timestamp(later))
        self.assertAlmostEqual(row["recommendation_score"],400/380)
        self.assertAlmostEqual(row["score_previous"],250/350)
        self.assertAlmostEqual(row["score_delta"],400/380-250/350)
        self.assertFalse(row["delta_retained"])

    def test_context_types_are_canonical_and_display_filters_do_not_create_snapshots(self):
        day,_=self.seed_score_points()
        self.store.recommendation_rows(day,day,content_types=["ai-drama","comic-drama"],limit=None)
        saved=self.saved_points()
        self.store.recommendation_rows(day,day,content_types=["comic-drama","ai-drama","comic-drama"],query="Target",limit=None)
        self.assertEqual(self.saved_points(),saved)
        self.assertEqual(self.store.recommendation_rows(day,day,content_types=[],limit=None),[])

    def test_unknown_season_has_saved_score_before_known_base_appears(self):
        day,anchor=self.seed_score_points(ago=108)
        bases=["云海问道传奇","天河仙境修炼","九州神域风云","万界星空之路"]
        with self.store._connection() as db:
            db.executemany("UPDATE series SET title=? WHERE series_id=?",[(base+"2",str(n)) for n,base in enumerate(bases,1)])
        before=self.store.recommendation_rows(day,day,limit=None)
        self.assertTrue(all(row["season_class"] == "unknown" and row["recommendation_score"] is not None for row in before))
        self.assertEqual(len(self.saved_points()),4)
        self.store.save_app([film(str(10+n),premiere=anchor-timedelta(days=10),title=base) for n,base in enumerate(bases,1)])
        after=self.store.recommendation_rows(day,day,limit=None)
        self.assertEqual(len(self.saved_points()),4)
        self.assertEqual({r["series_id"]:r["recommendation_score"] for r in before},
                         {r["series_id"]:r["recommendation_score"] for r in after})

    def test_single_own_measurement_is_saved_without_waiting_for_other_films(self):
        premiere=self.now-timedelta(hours=3)
        self.store.save_app([film(str(n),premiere=premiere) for n in range(1,5)])
        for n in range(1,5):
            for minutes,value in (((80,180),) if n==1 else ((60,100),(30,130),(0,160+n*20))):
                self.store.record_metric_observations([{"series_id":str(n),"collects":value}],
                                                      observed_at=self.now-timedelta(minutes=minutes))
        day=premiere.astimezone().date()
        first={r["series_id"]:r for r in self.store.recommendation_rows(day,day,limit=None)}
        self.assertAlmostEqual(first["1"]["recommendation_score"],180/100)
        self.assertEqual(first["1"]["score_current_at"],observation_timestamp(self.now-timedelta(minutes=80)))
        self.assertIsNone(first["1"]["score_delta"])
        saved_ids={point["series_id"] for point in self.saved_points()}
        self.assertEqual(saved_ids,{"1","2","3","4"})
        with mock.patch("hongguo_daily.datetime",wraps=datetime) as clock:
            clock.now.return_value=self.now+timedelta(hours=2)
            later={r["series_id"]:r for r in self.store.recommendation_rows(day,day,limit=None)}
        for sid in saved_ids:
            self.assertEqual(later[sid]["recommendation_score"],first[sid]["recommendation_score"])
            self.assertTrue(later[sid]["score_retained"])


    def test_epoch_cache_reuses_filtered_reference_but_not_mutable_rows_or_wall_freshness(self):
        import hongguo_recommendations as model
        for n in range(1, 5):
            self.save(str(n), title=f"缓存故事{chr(64+n)}第一季")
            for i, minutes in enumerate((90, 60, 30, 0)):
                self.store.record_metric_observations([{"series_id": str(n), "collects": 100+n*20*i}],
                    observed_at=self.now-timedelta(minutes=minutes))
        before = self.observations()
        with mock.patch("hongguo_recommendations.evaluate_recommendations", wraps=model.evaluate_recommendations) as evaluate:
            rows = self.store.recommendation_rows(self.today-timedelta(days=1), self.today, limit=None)
            calls = evaluate.call_count
            saved = self.saved_points()
            self.assertGreaterEqual(calls, 1)
            point = next(row for row in rows if row["series_id"] == "1")
            point["tags"].append("caller mutation")
            filtered = self.store.recommendation_rows(self.today-timedelta(days=1), self.today, query="缓存故事A", limit=None)
            self.assertEqual(evaluate.call_count, calls)
            self.assertEqual(len(filtered), 1)
            self.assertNotIn("caller mutation", filtered[0]["tags"])
            self.assertEqual(filtered[0]["recommendation_score"], point["recommendation_score"])
            with mock.patch("hongguo_daily.datetime", wraps=datetime) as clock:
                clock.now.return_value = self.now + timedelta(hours=2)
                stale = self.store.recommendation_rows(self.today-timedelta(days=1), self.today, query="缓存故事A", limit=None)[0]
            self.assertEqual(evaluate.call_count, calls)
            self.assertTrue(stale["score_stale"] and stale["score_retained"])
            self.assertEqual(stale["score_delta"], point["score_delta"])
            self.assertEqual(self.saved_points(), saved)
            self.assertEqual(self.observations(), before)
            self.store.record_metric_observations([{"series_id":"1", "collects": 190}], observed_at=self.now+timedelta(minutes=1))
            with mock.patch("hongguo_daily.datetime", wraps=datetime) as clock:
                clock.now.return_value = self.now + timedelta(minutes=2)
                self.store.recommendation_rows(self.today-timedelta(days=1), self.today, limit=None)
            self.assertGreater(evaluate.call_count, calls)

    def test_epoch_cache_invalidates_actual_title_and_rank_context_changes(self):
        import hongguo_recommendations as model
        for n in range(1,5):
            self.save(str(n))
            for i, minutes in enumerate((60,30,0)):
                self.store.record_metric_observations([{"series_id":str(n),"collects":100+n*20*i}],
                    observed_at=self.now-timedelta(minutes=minutes))
        with mock.patch("hongguo_recommendations.evaluate_recommendations", wraps=model.evaluate_recommendations) as evaluate:
            self.store.recommendation_rows(self.today-timedelta(days=1),self.today,list_keys=["comic_series_hot_play"],limit=None)
            count=evaluate.call_count
            self.store.save_app_updates([{"series_id":"1","episode_count":222}])
            self.store.save_ranks({"comic_series_hot_play":[{"series_id":"1"}]})
            rows=self.store.recommendation_rows(self.today-timedelta(days=1),self.today,list_keys=["comic_series_hot_play"],limit=None)
            self.assertGreater(evaluate.call_count,count)
            self.assertEqual(next(r for r in rows if r["series_id"]=="1")["episode_count"],222)


if __name__ == "__main__":
    unittest.main()
