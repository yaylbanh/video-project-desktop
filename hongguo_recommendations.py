"""Transparent recommendations from measured Hongguo observations only.

This module does not read a database, access the network, or treat a stored
series total/first-seen date as an observation. Counts from different sources
are never subtracted from each other.
"""
from __future__ import annotations

import math
import re
from copy import deepcopy
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from statistics import median

from hongguo_watch import _paired_suffixes, parse_title

MIN_SAMPLE_GAP = timedelta(minutes=20)
# Two nominal 30-minute scans may finish a few seconds early. Keep confidence
# bounded without pretending that the observed interval was a full 60 minutes.
CONFIRMATION_SPAN = timedelta(minutes=58)
TREND_WINDOW = timedelta(hours=6)
FRESH_WINDOW = timedelta(minutes=90)
RETENTION = timedelta(days=30)
TRACKING_WINDOW = timedelta(hours=48)
SOURCES = frozenset({"official-app", "hg"})
SCORE_FORMULA_VERSION = "saves-per-minute-48h-v3"
# Below this measured rate a film keeps its label but gets no early cohort slot.
PRIORITY_MIN_RATE = 10.0


def parse_timestamp(value) -> datetime | None:
    try:
        when = value if isinstance(value, datetime) else datetime.fromisoformat(value)
        if when.tzinfo is None or when.utcoffset() is None:
            return None
        when = when.astimezone(timezone.utc)
        return when if when.year >= 2000 else None
    except (TypeError, ValueError, OverflowError):
        return None


def observation_timestamp(value=None) -> str:
    when = datetime.now(timezone.utc) if value is None else parse_timestamp(value)
    if when is None:
        raise ValueError("Thời điểm ghi chỉ số phải có múi giờ.")
    return when.isoformat(timespec="microseconds")


def valid_sid(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9]{1,30}", value) is not None


def metric_values(item: dict) -> dict:
    """Accept normalized raw numbers; absence is unknown, including on retries."""
    result = {}
    for field in ("collects", "plays", "episode_count"):
        value = item.get(field)
        limit = 100000 if field == "episode_count" else 2**63 - 1
        result[field] = value if type(value) is int and 0 <= value <= limit else None
    value = item.get("score")
    result["score"] = (float(value) if type(value) in (int, float)
                       and 0 <= value <= 100 and math.isfinite(value) else None)
    return result


def _coarse_collects(value) -> bool:
    """Large counts arrive rounded to 0.1万 (1,000); smaller counts are exact."""
    return type(value) is int and value >= 10000 and value % 1000 == 0


def _number(value: float) -> str:
    return f"{value:,.1f}".rstrip("0").rstrip(".")


def _minute_number(value: float, *, signed: bool = False) -> str:
    precision = 4 if 0 < abs(value) < .01 else 2
    text = f"{value:+.{precision}f}" if signed else f"{value:.{precision}f}"
    return text.rstrip("0").rstrip(".")


def _age_group(hours: float | None) -> str:
    if hours is None:
        return "Chưa rõ tuổi phim"
    if hours < 6:
        return "0–6 giờ"
    if hours < 12:
        return "6–12 giờ"
    if hours < 24:
        return "12–24 giờ"
    return "24–48 giờ"


def _season_groups(rows, known_titles=()) -> dict[str, tuple[str, str]]:
    """Classification only: never merge SIDs or trust local season=1 defaults."""
    parsed = [{**parse_title(str(row.get("title", ""))), "series_id": row["series_id"]}
              for row in rows if valid_sid(row.get("series_id"))]
    bases = {record["base_title"] for record in parsed}
    bases.update(parse_title(title)["base_title"] for title in known_titles if isinstance(title, str))
    for item in parsed:
        item["title"] = item["title"].rstrip(" .,!?:;。…、")
        # An arc after an explicit season does not turn it into a first season.
        markers = {parse_title(item["title"][:match.end()])["season"] for match in
                   re.finditer(r"第\s*[0-9零〇一二两三四五六七八九十百]+\s*季", item["title"])}
        markers.discard(None)
        if len(markers) == 1:
            item["season"], item["season_evidence"] = markers.pop(), "explicit"
        elif len(markers) > 1:
            item["season"], item["season_evidence"] = None, "ambiguous"
    # The existing pairing rule intentionally handles one suffix digit. Do not
    # reinterpret title12 as title1 + season2, even when title1 happens to exist.
    _paired_suffixes([item for item in parsed if not re.search(r"[0-9]{2,}$", item["title"])
                      and item.get("season_evidence") != "ambiguous"], bases)
    groups = {}
    for item in parsed:
        season = item.get("season")
        if item.get("season_evidence") and type(season) is int:
            kind = "sequel" if season >= 2 else "new"
        elif (item.get("season_evidence") == "ambiguous" or not item["title"].strip()
              or re.search(r"[0-9一二三四五六七八九十]+\s*$", item["title"])):
            kind = "unknown"
        else:
            kind = "new"
        groups[item["series_id"]] = (kind, {"new": "Phần 1 / bộ chưa ghi phần",
                                             "sequel": "Phần 2 trở lên", "unknown": "Chưa rõ phần"}[kind])
    return groups


def _rank_context(records, now: datetime) -> tuple[list[str], int]:
    notes = []
    best = 10**6
    for rank in sorted(records or (), key=lambda r: str(r.get("list_key", ""))):
        position = rank.get("position")
        stamp = parse_timestamp(rank.get("snapshot_at"))
        if type(position) is not int or not 1 <= position <= 50 or stamp is None or stamp > now:
            continue
        board = str(rank.get("list_label") or rank.get("list_key", ""))
        age = now - stamp
        note = f"Top {position} · {board}"
        if age <= FRESH_WINDOW:
            best = min(best, position)
            previous = rank.get("previous_position")
            before = parse_timestamp(rank.get("previous_snapshot_at"))
            if (type(previous) is int and previous > 0 and before is not None
                    and MIN_SAMPLE_GAP <= stamp - before <= TREND_WINDOW):
                change = previous - position
                direction = f"tăng {change}" if change > 0 else f"giảm {-change}" if change < 0 else "giữ nguyên"
                note += f" ({direction} bậc trong {_number((stamp-before).total_seconds()/60)} phút)"
        else:
            note += " (bảng cũ, cần quét lại)"
        notes.append(note)
    return notes, best


def _production_decision(row: dict, evidence: dict) -> tuple[str, str]:
    """A practical action, separate from the compatibility evidence label."""
    rate = row["growth_per_hour"]
    if evidence["reset"] and not (row["sample_count"] >= 3 and evidence["confirmed_span"]):
        return "Chờ thêm", "Nguồn vừa giảm/đặt lại lượt lưu; cần thêm số đo ổn định trước khi quyết định làm."
    if evidence["incomplete"]:
        return "Chờ thêm", "Thiếu số đo gần cuối 48 giờ đầu; không lấy tổng lượt lưu hiện tại để bù."
    if not evidence["fresh"]:
        return "Chờ thêm", "Chưa có số đo lượt lưu còn mới; cần quét lại hoặc chờ mẫu đầu tiên."
    if (row["recommendation"] == "Ưu tiên xem" and rate is not None
            and rate >= PRIORITY_MIN_RATE and row["trend_label"] == "Tăng mạnh"):
        return "Ưu tiên làm", (f"Tăng {_number(rate)} lượt lưu/giờ, đủ mẫu gần 1 giờ và nổi bật trong "
                               f"{row['cohort_count']} phim cùng loại, tuổi và nhóm phần. Ưu tiên cân nhắc làm trước.")
    actual_recent_increase = evidence["strict_rising"] or (evidence["coarse"] and evidence["recent_rising"])
    if (row["sample_count"] >= 2 and rate is not None and rate >= PRIORITY_MIN_RATE
            and actual_recent_increase):
        reason = f"Đã đo được tăng {_number(rate)} lượt lưu/giờ và vẫn có tăng gần đây. "
        if row["recommendation"] != "Ưu tiên xem":
            reason += "Có thể thử, nhưng chưa đủ xác nhận tăng ổn định qua ít nhất 3 mẫu trong 58 phút."
        elif row["season_class"] == "unknown":
            reason += "Có thể thử; chưa rõ phần phim nên chưa xếp vào nhóm ưu tiên làm."
        elif row["cohort_count"] < 4:
            reason += "Có thể thử; còn ít phim cùng nhóm để kết luận nổi bật."
        else:
            reason += "Có thể thử; chưa nằm trong nhóm tăng nổi bật nhất so với các phim tương đương."
        return "Có thể thử", reason
    if (not evidence["coarse"] and row["sample_count"] >= 3 and evidence["confirmed_span"]
            and rate is not None and (rate < PRIORITY_MIN_RATE or not evidence["strict_rising"])):
        reason = (f"Đủ mẫu gần 1 giờ nhưng chỉ tăng {_number(rate)} lượt lưu/giờ, dưới ngưỡng "
                  f"{_number(PRIORITY_MIN_RATE)}; ưu tiên phim khác trước." if rate < PRIORITY_MIN_RATE else
                  "Đủ mẫu gần 1 giờ nhưng hai lần đo chính xác gần nhất bằng nhau; ưu tiên phim đang tăng tiếp.")
        return "Chưa ưu tiên", reason
    if evidence["coarse"] and not actual_recent_increase:
        return "Chờ thêm", "Nguồn làm tròn lượt lưu; số bằng nhau chưa chứng minh ngừng tăng. Chờ thêm mẫu có thay đổi."
    return "Chờ thêm", "Chưa đủ số mẫu, khoảng cách đo hoặc mức tăng để đưa ra lựa chọn làm phim."


def evaluate_recommendations(rows, observations, *, ranks=None, now=None,
                             limit: int | None = 20, known_titles=()) -> list[dict]:
    """Score saves per release minute separately from measured recent growth.

    A latest valid collects reading chooses the source; this deliberately does
    not cherry-pick the provider with the most attractive growth. Rapid rescans
    do not create confidence, and any observed decrease starts a new segment.
    """
    current = datetime.now(timezone.utc) if now is None else parse_timestamp(now)
    if current is None:
        raise ValueError("Thời điểm đánh giá phải có múi giờ.")
    rows = list(rows)
    seasons = _season_groups(rows, known_titles)
    by_sid = defaultdict(list)
    for item in observations:
        sid, source = item.get("series_id"), item.get("source")
        stamp = parse_timestamp(item.get("observed_at"))
        values = metric_values(item)
        if (valid_sid(sid) and isinstance(source, str) and source in SOURCES and stamp is not None
                and stamp <= current and any(value is not None for value in values.values())):
            by_sid[sid].append({**values, "source": source, "time": stamp})
    evaluated = []
    decisions = {}
    for original in rows:
        sid = original.get("series_id")
        if not valid_sid(sid):
            continue
        row = dict(original)
        season_class, season_group = seasons[sid]
        premiere = parse_timestamp(row.get("visible_at"))
        end = premiere + TRACKING_WINDOW if premiere else None
        as_of = min(current, end) if end else current
        historical = end is not None and current > end
        age_hours = max(0.0, (as_of-premiere).total_seconds()/3600) if premiere else None
        # A scan of an old film is not a measurement of its launch performance.
        available = ([x for x in by_sid.get(sid, []) if premiere <= x["time"] <= as_of]
                     if premiere is not None and premiere <= as_of else [])
        with_collects = [x for x in available if x["collects"] is not None]
        latest = max(with_collects or available,
                     key=lambda x: (x["time"], x["source"] == "official-app"), default=None)
        latest_time = latest["time"] if latest else None
        # A count belongs to its observation time. Repainting the table must
        # not age an unchanged count or silently move it into an older cohort.
        measured_age_hours = ((latest_time-premiere).total_seconds()/3600
                              if latest_time is not None and premiere is not None and with_collects else None)
        average_rate = (latest["collects"] / measured_age_hours
                        if measured_age_hours is not None and measured_age_hours > 0 else None)
        measured_age_minutes = measured_age_hours * 60 if measured_age_hours is not None else None
        minute_rate = (latest["collects"] / measured_age_minutes
                       if measured_age_minutes is not None and measured_age_minutes > 0 else None)
        if measured_age_hours is not None:
            age_hours = measured_age_hours
        stale = latest_time is not None and as_of - latest_time > FRESH_WINDOW
        incomplete = historical and (latest_time is None or stale or not with_collects)
        series = ([x for x in with_collects if x["source"] == latest["source"]
                   and as_of - TREND_WINDOW <= x["time"] <= latest_time] if latest else [])
        # Duplicate timestamps are one reading even when a caller bypasses SQL.
        series = sorted({x["time"]: x for x in series}.values(), key=lambda x: x["time"])
        reset_at = None
        for before, after in zip(series, series[1:]):
            if after["collects"] < before["collects"]:
                reset_at = after["time"]
        if reset_at is not None:
            series = [x for x in series if x["time"] >= reset_at]
        spaced = []
        for sample in reversed(series):
            if not spaced or spaced[-1]["time"] - sample["time"] >= MIN_SAMPLE_GAP:
                spaced.append(sample)
        spaced.reverse()
        count = len(spaced)
        delta = rate = percent = None
        span = timedelta(0)
        if count >= 2:
            span = spaced[-1]["time"] - spaced[0]["time"]
            delta = spaced[-1]["collects"] - spaced[0]["collects"]
            rate = delta / (span.total_seconds() / 3600)
            if spaced[0]["collects"] > 0:
                percent = 100 * delta / spaced[0]["collects"]
        # Hongguo shows large counts in 万 with one decimal (steps of 1,000), so
        # a fast film can repeat the same rounded value between scans. Equal
        # coarse readings are not evidence of stalling; a decrease still resets.
        coarse = any(_coarse_collects(x["collects"]) for x in spaced)
        steps = list(zip(spaced, spaced[1:]))
        strict_rising = len(series) >= 2 and series[-1]["collects"] > series[-2]["collects"]
        if coarse:
            increasing = (count >= 3 and all(a["collects"] <= b["collects"] for a, b in steps)
                          and sum(a["collects"] < b["collects"] for a, b in steps) >= 2)
            hour_ago = [x for x in series if latest_time - x["time"] >= CONFIRMATION_SPAN]
            recent_rising = (len(series) >= 2 and series[-1]["collects"] >= series[-2]["collects"]
                             and bool(hour_ago) and series[-1]["collects"] > hour_ago[-1]["collects"])
        else:
            increasing = count >= 3 and all(a["collects"] < b["collects"] for a, b in steps)
            # An unspaced final flat reading must not be described as sustained growth.
            recent_rising = strict_rising
        if incomplete:
            label, tier = "Chưa đủ dữ liệu", 2
            reason = "Đã hết 48 giờ đầu nhưng thiếu số đo lượt lưu gần cuối kỳ; không dùng tổng hiện tại để bù."
        elif stale:
            label, tier = "Cần quét lại", 3
            reason = "Lần đo lượt lưu gần nhất đã quá 90 phút." if with_collects else "Lần đo chỉ số gần nhất đã quá 90 phút."
        elif increasing and recent_rising and span >= CONFIRMATION_SPAN:
            label, tier = "Ưu tiên xem", 0
            reason = ("Lượt lưu tăng đều qua các mẫu cách nhau từ 20 phút, trải dài khoảng 1 giờ (ít nhất 58 phút); "
                      "nguồn làm tròn hàng nghìn nên chấp nhận lần đo bằng nhau, vẫn tăng trong khoảng gần nhất."
                      if coarse else
                      "Lượt lưu tăng qua ít nhất 3 mẫu cách nhau từ 20 phút, trải dài khoảng 1 giờ (ít nhất 58 phút).")
        elif count >= 2:
            label, tier = "Đáng theo dõi", 1
            reason = ("Đã đo được mức tăng; cần thêm các mẫu tăng đủ cách nhau để xác nhận."
                      if delta and delta > 0 else "Có các mẫu so sánh, nhưng chưa đo được lượt lưu tăng.")
            if not recent_rising and delta and delta > 0:
                reason = ("Lần đo gần nhất có tăng; chưa đủ mốc tham chiếu gần 1 giờ để xác nhận."
                          if coarse and strict_rising else
                          "Nguồn làm tròn lượt lưu; chưa xác nhận được mức tăng trong khoảng gần nhất."
                          if coarse else "Có tăng trong khoảng đo, nhưng lần đo gần nhất chưa tăng tiếp.")
        else:
            label, tier = "Chưa đủ dữ liệu", 2
            reason = ("Chưa có 2 mẫu lượt lưu cùng nguồn cách nhau ít nhất 20 phút."
                      if with_collects else "Chưa có số lượt lưu được đo trực tiếp; tổng đang hiển thị không tạo thành lịch sử.")
        if reset_at is not None:
            reason += " Nguồn từng giảm/đặt lại lượt lưu; chỉ so sánh các mẫu sau đó."
        growth = "—"
        if rate is not None:
            growth = f"+{_number(delta)} lượt lưu / {_number(span.total_seconds()/60)} phút · {_number(rate)}/giờ"
            growth += f" (+{_number(percent)}%)" if percent is not None else " (mốc đầu 0; không tính %)"
            if stale:
                growth += " · số đo cũ"
        notes, best_rank = _rank_context((ranks or {}).get(sid, ()), as_of)
        detail = [reason]
        if latest:
            source_label = "ứng dụng Hongguo" if latest["source"] == "official-app" else "HG"
            detail.append(f"Nguồn đo: {source_label}; {count} mẫu lượt lưu đủ khoảng cách trong 6 giờ gần nhất.")
        if rate is not None:
            detail.append(growth + ".")
        if average_rate is not None:
            detail.append(f"Điểm lưu/phút từ lúc lên phim: {_number(latest['collects'])} / "
                          f"{_minute_number(measured_age_minutes)} phút = {_minute_number(minute_rate)}. "
                          "Đây là tổng lượt lưu chia tuổi lúc đo, không phải mức tăng giữa hai lần quét.")
        if age_hours is not None:
            detail.append(f"Tuổi phim lúc đánh giá: {_number(age_hours)} giờ; nhóm {_age_group(age_hours)}. Chỉ dùng số đo trong 48 giờ đầu.")
        detail.extend(notes)
        detail.append("Điểm = tổng lượt lưu / số phút từ giờ lên phim đến lúc đo. Có thể chấm từ lần đo đầu khi biết giờ lên phim và lượt lưu. Điểm 0 nghĩa là đã đo được 0 lượt lưu; thiếu dữ liệu thì để trống. Nhãn xu hướng cho biết mức tăng giữa các lần quét.")
        row.update(recommendation=label, growth_text=growth, recommendation_reason=reason,
                   recommendation_detail="\n".join(detail), sample_count=count,
                   latest_observed_at=latest_time.isoformat(timespec="seconds") if latest_time else None,
                   score_source=latest["source"] if latest and with_collects else None,
                   score_observed_at=latest_time.isoformat(timespec="microseconds") if latest_time and with_collects else None,
                   growth_per_hour=rate, collects_growth=delta, growth_percent=percent,
                   average_collects_per_hour=average_rate, average_collects_per_minute=minute_rate,
                   score_rate=minute_rate, score_collects=latest["collects"] if latest and with_collects else None,
                   score_metric="average-collects-per-minute", score_formula_version=SCORE_FORMULA_VERSION,
                   score_provisional=count < 3 or span < CONFIRMATION_SPAN,
                   latest_interval_increased=recent_rising,
                   age_hours=age_hours, age_minutes=measured_age_minutes, age_group=_age_group(age_hours),
                   evaluated_at=as_of.isoformat(timespec="seconds"), tracking_finished=historical,
                   tracking_complete=historical and not incomplete,
                   season_class=season_class, season_group=season_group,
                   cohort_label=f"{row.get('content_type', '')} · {_age_group(age_hours)} · {season_group}",
                   cohort_group=f"{row.get('content_type', '')}|{_age_group(age_hours)}|{season_class}",
                   cohort_count=0, cohort_rank=None, trend_label="Chưa đủ dữ liệu")
        # Absolute growth comes before percent: 1→2 must not outrank 400→550
        # simply because the former has a larger percentage.
        key = (tier, -(rate or 0) if not stale else 0, -(delta or 0) if not stale else 0,
               str(row.get("content_type", "")), str(row.get("title", "")), sid)
        evaluated.append((key, row))
        decisions[sid] = {"fresh": latest_time is not None and bool(with_collects) and not stale and not incomplete,
                          "incomplete": incomplete, "reset": reset_at is not None,
                          "coarse": coarse, "strict_rising": strict_rising, "recent_rising": recent_rising,
                          "average_coarse": bool(latest and _coarse_collects(latest.get("collects"))),
                          "confirmed_span": span >= CONFIRMATION_SPAN}
    # Relative context is separate from the transparent absolute-rate order.
    # Compare only compatible content types and age buckets with fresh, measured
    # growth; absent/stale/reset-only rows do not manufacture a larger cohort.
    cohorts = defaultdict(list)
    for _, row in evaluated:
        if (row["growth_per_hour"] is not None and row["sample_count"] >= 2
                and row["recommendation"] in {"Ưu tiên xem", "Đáng theo dõi"}):
            cohorts[(row.get("content_type"), row["age_group"], row["season_class"])].append(row)
    for members in cohorts.values():
        members.sort(key=lambda r: (-r["growth_per_hour"], -r["collects_growth"], r["series_id"]))
        for row in members:
            # Equal rates share a rank; title/SID ordering never makes one of
            # identical measurements look statistically stronger than another.
            rank = 1 + sum(other["growth_per_hour"] > row["growth_per_hour"] for other in members)
            row["cohort_count"], row["cohort_rank"] = len(members), rank
            positive = row["growth_per_hour"] > 0
            at_least_as_fast = sum(other["growth_per_hour"] >= row["growth_per_hour"] for other in members)
            strong = (len(members) >= 4 and at_least_as_fast <= max(1, len(members)//4)
                      and row["growth_per_hour"] > median(other["growth_per_hour"] for other in members)
                      and row["recommendation"] == "Ưu tiên xem" and positive
                      and row["season_class"] != "unknown")
            row["trend_label"] = ("Tăng mạnh" if strong else
                                  "Đang tăng" if positive and row["latest_interval_increased"] else
                                  "Có tăng trong khoảng đo" if positive else "Chưa tăng")
            if row["season_class"] == "unknown":
                comparison = "Chưa xác định rõ phần phim; không kết luận tăng mạnh so với phim mới hoặc phần tiếp theo."
            elif len(members) < 4:
                comparison = f"Ít phim cùng nhóm: {len(members)} phim cùng loại, tuổi và nhóm phần đủ mẫu; chưa đủ nhóm so sánh để gọi là tăng mạnh."
            else:
                comparison = f"Tốc độ tăng xếp {rank}/{len(members)} phim trong nhóm đối chiếu cùng loại, nhóm tuổi và nhóm phần."
            row["recommendation_detail"] += "\n" + comparison
            if strong:
                row["recommendation_reason"] += " Tăng mạnh trong nhóm cùng loại/tuổi/phần đang so sánh (nhóm đầu 25%)."
    # The numeric score belongs only to this film's measured count and age.
    # Peer groups above describe recent growth; they cannot change this score.
    for _, row in evaluated:
        evidence = decisions[row["series_id"]]
        reason = None
        if row["age_hours"] is None:
            reason = "Chưa có giờ lên Hongguo được xác nhận để tính tuổi phim."
        elif not evidence["fresh"]:
            reason = ("Thiếu số đo gần cuối 48 giờ đầu." if evidence["incomplete"] else
                      "Số đo lượt lưu đã cũ hoặc chưa có; cần quét thêm.")
        elif row["score_rate"] is None:
            reason = "Cần số lượt lưu được đo tại thời điểm sau giờ lên phim; tuổi lúc đo phải lớn hơn 0."
        row.update(recommendation_score=None, score_baseline=None, score_peer_count=0,
                   score_reason=reason or "", score_approximate=False)
        if reason is None:
            score = float(row["score_rate"])
            approximate = evidence["average_coarse"]
            row.update(recommendation_score=score, score_approximate=approximate)
            prefix = "≈" if approximate else ""
            row["score_reason"] = (f"{_number(row['score_collects'])} lượt lưu / {_minute_number(row['age_minutes'])} phút "
                                   f"= {prefix}{_minute_number(score)} lưu/phút.")
            if row["score_provisional"]:
                row["score_reason"] += " Điểm từ số đo hiện có; chưa đủ lịch sử để xác nhận xu hướng tăng."
            if approximate:
                row["score_reason"] += " Lượt lưu của phim được nguồn làm tròn; điểm chỉ xấp xỉ."
        if row["tracking_finished"]:
            row["score_reason"] = "Dựa trên số đo 48 giờ đầu, không phải xu hướng hiện tại: " + row["score_reason"]
        row["recommendation_detail"] += "\n" + row["score_reason"]
        action, action_reason = _production_decision(row, decisions[row["series_id"]])
        if row["tracking_finished"]:
            action_reason = "Dựa trên số đo 48 giờ đầu, không phải xu hướng hiện tại: " + action_reason
        row.update(production_action=action, production_reason=action_reason,
                   confidence_label=row["recommendation"])
    ordered = sorted((row for _, row in evaluated), key=lambda row: (
        row["recommendation_score"] is None,
        -row["recommendation_score"] if row["recommendation_score"] is not None else 0,
        -row["score_rate"] if row["score_rate"] is not None else float("inf"), row["series_id"]))
    cohort_orders = defaultdict(int)
    for row in ordered:
        cohort_orders[row["cohort_group"]] += 1
        row["cohort_order"] = cohort_orders[row["cohort_group"]]
    bounded = len(ordered) if limit is None else max(0, int(limit))
    for order, row in enumerate(ordered[:bounded], 1):
        row["recommendation_order"] = order
    return ordered[:bounded]


def evaluate_score_updates(rows, observations, *, now=None, ranks=None, known_titles=(), limit=None,
                           _evaluation_cache=None) -> list[dict]:
    """Compare each film's own two latest saved counts in saves per minute.

    No snapshots or observations are written. Another film's scan cannot move
    either endpoint. Wall-time freshness masks old points without creating a
    new update baseline on repaint.
    """
    wall_now = datetime.now(timezone.utc) if now is None else parse_timestamp(now)
    if wall_now is None:
        raise ValueError("Thời điểm đánh giá phải có múi giờ.")
    rows, observations = list(rows), list(observations)
    premieres = {row["series_id"]: parse_timestamp(row.get("visible_at")) for row in rows}
    exact = {}
    for observation in observations:
        sid, source = observation.get("series_id"), observation.get("source")
        at = parse_timestamp(observation.get("observed_at"))
        premiere = premieres.get(sid)
        count = metric_values(observation)["collects"]
        if (premiere is not None and at is not None and premiere <= at <= min(wall_now, premiere+TRACKING_WINDOW)
                and isinstance(source, str) and source in SOURCES and count is not None):
            exact[(sid, at, source)] = count
    epochs = sorted({key[1] for key in exact}, reverse=True)[:2]
    latest_epoch = epochs[0] if epochs else None
    def evaluated(at):
        if _evaluation_cache is None:
            return evaluate_recommendations(rows, observations, now=at, ranks=ranks, known_titles=known_titles, limit=None)
        if at not in _evaluation_cache:
            _evaluation_cache[at] = evaluate_recommendations(rows, observations, now=at, ranks=ranks, known_titles=known_titles, limit=None)
        # Evaluation only changes top-level fields. Most values are immutable
        # text/numbers/datetimes; recursively copying those thousands of times
        # stalled every filtered repaint. Still isolate mutable catalogue data
        # so a caller cannot change cached tags/context through a returned row.
        return [{key: deepcopy(value) if isinstance(value, (list, dict, set)) else value
                 for key, value in row.items()} for row in _evaluation_cache[at]]
    current = evaluated(latest_epoch or wall_now)
    tracks = defaultdict(list)
    own_epochs = defaultdict(dict)
    for (sid, at, source), count in exact.items():
        tracks[(sid, source)].append((at, count))
        # Same-time readings are one endpoint, using the evaluator's source
        # preference rather than whichever provider has the larger count.
        saved = own_epochs[sid].get(at)
        if saved is None or source == "official-app":
            own_epochs[sid][at] = (source, count)
    for track in tracks.values():
        track.sort()
    for row in current:
        sid = row["series_id"]
        premiere = premieres.get(sid)
        observed = parse_timestamp(row.get("score_observed_at"))
        current_at = observed
        previous_at = max((at for at in own_epochs[sid] if current_at is not None and at < current_at), default=None)
        previous_source, previous_count = own_epochs[sid].get(previous_at, (None, None))
        previous_minutes = ((previous_at-premiere).total_seconds()/60
                            if previous_at is not None and premiere is not None else None)
        previous_score = (previous_count/previous_minutes
                          if previous_count is not None and previous_minutes is not None and previous_minutes > 0 else None)
        end = premiere+TRACKING_WINDOW if premiere is not None else None
        finished = end is not None and wall_now > end
        was_finished = row["tracking_finished"]
        stale = (observed is None or end is None or min(wall_now, end)-observed > FRESH_WINDOW)
        row["tracking_finished"] = finished
        row["tracking_complete"] = finished and not stale
        if stale:
            reason = ("Đã hết 48 giờ đầu nhưng thiếu số đo gần cuối kỳ." if finished else
                      "Chưa có số đo lượt lưu còn mới trong 90 phút; cần quét lại.")
            row.update(recommendation_score=None, score_reason=reason+" "+row["score_reason"],
                       recommendation="Chưa đủ dữ liệu" if finished or observed is None else "Cần quét lại",
                       recommendation_reason=reason, trend_label="Chưa đủ dữ liệu",
                       production_action="Chờ thêm", production_reason=reason)
            row["confidence_label"] = row["recommendation"]
            row["recommendation_detail"] = reason+"\n"+row["recommendation_detail"]
        if finished and not was_finished:
            history_note = "Dựa trên số đo 48 giờ đầu, không phải xu hướng hiện tại: "
            row["score_reason"] = history_note+row["score_reason"]
            row["production_reason"] = history_note+row["production_reason"]
            row["recommendation_detail"] = history_note+row["recommendation_detail"]
        row.update(score_delta=None, score_previous=previous_score,
                   score_current_at=current_at.isoformat(timespec="microseconds") if current_at else None,
                   score_previous_at=previous_at.isoformat(timespec="microseconds") if previous_at else None,
                   score_previous_source=previous_source,
                   score_previous_rate=previous_score,
                   score_previous_baseline=None,
                   score_delta_rate=None, score_delta_baseline=None, score_delta_approximate=False)
        source = row.get("score_source")
        reason = ""
        if previous_at is None:
            reason = "Chưa có lần đo trước để tính ΔĐiểm."
        elif stale:
            reason = "Số đo đã cũ hoặc thiếu dữ liệu cuối 48 giờ đầu; không tính ΔĐiểm."
        elif source is None or source != previous_source:
            reason = "Nguồn đo thay đổi hoặc chưa rõ; không so sánh điểm giữa hai nguồn."
        elif (sid, current_at, source) not in exact or (sid, previous_at, source) not in exact:
            reason = "Phim thiếu lượt lưu mới ở một trong hai lần cập nhật; không tính tăng từ số cũ."
        else:
            measured = [(at, count) for at, count in tracks[(sid, source)] if previous_at <= at <= current_at]
            reset = any(after[1] < prior[1] for prior, after in zip(measured, measured[1:]))
            if reset:
                reason = "Nguồn giảm/đặt lại lượt lưu giữa hai lần đo; không tính ΔĐiểm."
            elif row["recommendation_score"] is None or previous_score is None:
                reason = "Một trong hai lần thiếu lượt lưu hợp lệ hoặc tuổi lúc đo không lớn hơn 0; ΔĐiểm để trống."
            else:
                clean = lambda value: 0.0 if abs(value) < 1e-9 else float(value)
                delta = clean(row["recommendation_score"]-previous_score)
                approximate = bool(row["score_approximate"] or _coarse_collects(previous_count))
                row.update(score_delta=delta, score_delta_rate=delta,
                           score_delta_approximate=approximate)
                show = lambda value: ("≈" if approximate else "") + _minute_number(value, signed=True)
                reason = f"ΔĐiểm {show(delta)} lưu/phút = điểm hiện tại {_minute_number(row['recommendation_score'])} − điểm trước {_minute_number(previous_score)}."
                if approximate:
                    reason += " Nguồn có số làm tròn; chênh lệch chỉ xấp xỉ."
        context = "Tính lại cùng thông tin phim hiện có ở hai thời điểm đo đã lưu; không tạo mốc khi đổi bộ lọc hoặc mở lại bảng."
        row["score_delta_reason"] = reason+" "+context
        row["recommendation_detail"] += "\n"+row["score_delta_reason"]
    current.sort(key=lambda row: (row["recommendation_score"] is None,
                                 -row["recommendation_score"] if row["recommendation_score"] is not None else 0,
                                 -row["score_rate"] if row["score_rate"] is not None else float("inf"), row["series_id"]))
    bounded = len(current) if limit is None else max(0, int(limit))
    for order, row in enumerate(current[:bounded], 1):
        row["recommendation_order"] = order
    return current[:bounded]


def score_point_payload(row):
    """Persist measured context together; never replace current title/count metadata."""
    fields = {"sample_count", "latest_observed_at", "collects_growth", "latest_interval_increased",
              "age_hours", "age_minutes", "age_group", "evaluated_at", "tracking_finished", "tracking_complete",
              "season_class", "season_group", "trend_label", "confidence_label", "average_collects_per_hour",
              "average_collects_per_minute"}
    return {key: value for key, value in row.items()
            if key in fields or key.startswith(("score_", "recommendation", "growth_", "cohort_", "production_"))
            if key not in {"recommendation_order", "score_retained", "score_stale", "delta_retained",
                           "score_as_of", "score_retention_reason", "score_latest_attempt_at"}}


def score_backfill_epochs(rows, observations, *, now, existing=(), known_titles=(), with_owners=False):
    """Find positive-age own readings that can produce saves-per-minute points."""
    premieres = {row["series_id"]: parse_timestamp(row.get("visible_at")) for row in rows}
    saved = {sid: parse_timestamp(value.get("score_current_at")) for sid, value in dict(existing).items()}
    tracks = defaultdict(dict)
    for item in observations:
        sid, source = item.get("series_id"), item.get("source")
        stamp, premiere = parse_timestamp(item.get("observed_at")), premieres.get(sid)
        count = metric_values(item)["collects"]
        if (premiere and stamp and premiere < stamp <= min(now, premiere+TRACKING_WINDOW)
                and isinstance(source, str) and source in SOURCES and count is not None):
            tracks[(sid, source)][stamp] = count
    epochs = defaultdict(set)
    for (sid, source), values in tracks.items():
        readings = sorted(values.items())
        for at, _count in reversed(readings):
            if saved.get(sid) is not None and at <= saved[sid]:
                break
            epochs[at].add(sid)
    return dict(epochs) if with_owners else sorted(epochs, reverse=True)


def retain_score_point(current, point, *, now, latest_attempt=None):
    """Keep a saved numeric point; age/freshness warnings never erase evidence."""
    row = dict(current)
    row.update(score_retained=False, score_stale=False, score_as_of=None, score_retention_reason="",
               score_latest_attempt_at=observation_timestamp(latest_attempt) if parse_timestamp(latest_attempt) else None,
               delta_retained=False)
    stamp = parse_timestamp(point.get("score_current_at"))
    premiere = parse_timestamp(row.get("visible_at"))
    score = point.get("recommendation_score")
    if (point.get("score_formula_version") != SCORE_FORMULA_VERSION
            or type(score) not in (int,float) or not math.isfinite(score) or stamp is None
            or premiere is None or not premiere <= stamp <= min(now,premiere+TRACKING_WINDOW)):
        if type(row.get("recommendation_score")) in (int,float):
            reason = ("Thiếu số đo lượt lưu mới của chính phim tại mốc điểm đủ điều kiện; chờ lần quét tiếp theo."
                      if parse_timestamp(row.get("score_observed_at")) != parse_timestamp(row.get("score_current_at")) else
                      "Đang khôi phục mốc điểm hợp lệ từ lịch sử; chưa hiển thị điểm chưa được lưu.")
            row.update(recommendation_score=None, score_delta=None, score_reason=reason,
                       score_retention_reason=reason)
            row["recommendation_detail"] = reason+"\n"+row.get("recommendation_detail", "")
        return row
    latest_attempt = parse_timestamp(latest_attempt)
    end = premiere+TRACKING_WINDOW
    finished = now > end
    incomplete = finished and end-stamp > FRESH_WINDOW
    stale = not finished and now-stamp > FRESH_WINDOW
    newer = latest_attempt is not None and latest_attempt > stamp
    retained = stale or incomplete or newer
    row.update(point)
    if incomplete:
        reason = ("Giữ điểm đã đo trong 48 giờ đầu tại tuổi " + _number(point.get("age_hours") or 0)
                  + " giờ; thiếu số đo gần cuối kỳ, đây chưa phải kết quả đầy đủ 48 giờ.")
    elif stale:
        reason = "Giữ điểm của lần đo đã lưu; dữ liệu đã quá 90 phút, không phải tín hiệu mới."
    elif newer:
        reason = "Lần cập nhật mới chưa đủ dữ liệu hợp lệ để thay điểm; giữ nguyên điểm và ΔĐiểm đã lưu."
    elif finished:
        reason = "Điểm đã lưu của 48 giờ đầu; không phải xu hướng hiện tại."
    else:
        reason = "Điểm của lần đo hợp lệ đã lưu."
    row.update(score_retained=retained, score_stale=stale, score_as_of=point["score_current_at"],
               score_retention_reason=reason, score_latest_attempt_at=observation_timestamp(latest_attempt) if latest_attempt else None,
               delta_retained=retained and type(point.get("score_delta")) in (int,float),
               tracking_finished=finished, tracking_complete=finished and not incomplete)
    if retained:
        row.update(recommendation="Chưa đủ dữ liệu" if incomplete else "Cần quét lại",
                   confidence_label="Chưa đủ dữ liệu" if incomplete else "Cần quét lại",
                   production_action="Chờ thêm", production_reason=reason)
    note = reason+" Mốc điểm: "+point["score_current_at"]+". Điểm, ΔĐiểm và tuổi lúc đo được giữ cùng một bản ghi đã lưu."
    row["score_reason"] = note+" "+row.get("score_reason", "")
    row["recommendation_detail"] = note+"\n"+row.get("recommendation_detail", "")
    return row
