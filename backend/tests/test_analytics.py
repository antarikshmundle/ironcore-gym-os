"""Tests for engine.analytics: churn features, churn score, occupancy heatmap."""
from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest

from engine.analytics import (
    ChurnWeights,
    extract_features,
    occupancy_heatmap,
    score_churn,
)

TODAY = date(2026, 12, 23)          # a Wednesday
JOINED_LONG_AGO = TODAY - timedelta(days=365)


def days_ago(*offsets: int) -> list[date]:
    return [TODAY - timedelta(days=d) for d in offsets]


def every(step: int, start: int, stop: int) -> list[date]:
    """A visit every `step` days, from `start` days ago back to `stop` days ago."""
    return days_ago(*range(start, stop, step))


# --------------------------------------------------------------------------- #
# Features
# --------------------------------------------------------------------------- #
class TestFeatures:
    def test_basic_counts_and_gaps(self):
        f = extract_features(every(2, 1, 60), TODAY, joined_on=JOINED_LONG_AGO,
                             membership_end=TODAY + timedelta(days=40))
        assert f.days_since_last_visit == 1
        assert f.typical_gap_days == 2.0 and f.gap_stdev_days == 0.0
        assert f.visits_last_28d == 14
        assert f.recent_weekly_rate == 3.5
        assert f.days_remaining == 40
        assert f.total_visits == 30

    def test_same_day_visits_count_once_and_future_ignored(self):
        visits = [datetime(2026, 12, 22, 7), datetime(2026, 12, 22, 19), datetime(2026, 12, 30, 9)]
        f = extract_features(visits, TODAY, joined_on=JOINED_LONG_AGO)
        assert f.total_visits == 1 and f.days_since_last_visit == 1

    def test_no_baseline_for_new_members(self):
        f = extract_features(days_ago(1, 3), TODAY, joined_on=TODAY - timedelta(days=20))
        assert f.baseline_weekly_rate is None
        assert f.typical_gap_days is None            # fewer than 3 gaps

    def test_baseline_uses_available_history(self):
        # 6 weeks of history: 2 weeks of baseline before the 4-week recent window
        f = extract_features(every(7, 29, 43), TODAY, joined_on=TODAY - timedelta(days=42))
        assert f.baseline_weekly_rate == 1.0

    def test_weekly_streak_with_grace_week(self):
        # weekly visits 8..63 days ago: week 0 is empty (grace), weeks 1-8 have visits
        f = extract_features(every(7, 8, 64), TODAY, joined_on=JOINED_LONG_AGO)
        assert f.current_streak_weeks == 8
        assert f.best_streak_weeks == 8
        # two empty weeks break the streak
        g = extract_features(every(7, 15, 64), TODAY, joined_on=JOINED_LONG_AGO)
        assert g.current_streak_weeks == 0 and g.best_streak_weeks == 7

    def test_never_visited(self):
        f = extract_features([], TODAY, joined_on=TODAY - timedelta(days=10))
        assert f.days_since_last_visit is None and f.total_visits == 0 and f.tenure_days == 10


# --------------------------------------------------------------------------- #
# Score
# --------------------------------------------------------------------------- #
class TestChurnScore:
    def test_loyal_regular_is_low_risk(self):
        s = score_churn(every(2, 0, 120), TODAY, joined_on=JOINED_LONG_AGO,
                        membership_end=TODAY + timedelta(days=90))
        assert s.score <= 5 and s.level == "low"
        assert s.reasons == []

    def test_disappearing_regular_is_high_risk(self):
        s = score_churn(every(2, 14, 120), TODAY, joined_on=JOINED_LONG_AGO,
                        membership_end=TODAY + timedelta(days=5))
        assert s.level == "high" and s.score >= 65
        assert s.components["recency"] == 35.0                # far beyond the member's normal 2-day gap
        assert s.reasons[0].startswith("No visit in 14 days (usually every 2.0 days)")
        assert any("Membership ends in 5 days" in r for r in s.reasons)
        assert any("streak fell" in r for r in s.reasons)

    def test_personal_baseline_matters(self):
        """Gone 8 days: alarming for an every-2-days member, normal for a weekly one."""
        frequent = score_churn(every(2, 8, 120), TODAY, joined_on=JOINED_LONG_AGO,
                               membership_end=TODAY + timedelta(days=90))
        weekly = score_churn(every(7, 8, 120), TODAY, joined_on=JOINED_LONG_AGO,
                             membership_end=TODAY + timedelta(days=90))
        assert frequent.components["recency"] > weekly.components["recency"] * 2

    def test_declining_frequency(self):
        # 4/week in the baseline weeks, 1/week recently, last visit yesterday
        visits = days_ago(1, 8, 15, 22) + [TODAY - timedelta(days=d) for d in range(29, 85) if d % 7 in (0, 2, 4, 6)]
        s = score_churn(visits, TODAY, joined_on=JOINED_LONG_AGO, membership_end=TODAY + timedelta(days=90))
        assert s.features.baseline_weekly_rate == pytest.approx(4.0, abs=0.2)
        assert s.components["frequency"] > 15
        assert any("Visits down" in r for r in s.reasons)

    def test_renewal_component(self):
        visits = every(2, 0, 120)
        def renewal(end):
            return score_churn(visits, TODAY, joined_on=JOINED_LONG_AGO, membership_end=end).components["renewal"]
        assert renewal(TODAY + timedelta(days=60)) == 0
        assert renewal(TODAY + timedelta(days=15)) == pytest.approx(12.5)
        assert renewal(TODAY) == 25
        assert renewal(None) == 25                         # no membership at all

    def test_frozen_membership_dampens_attendance_risk(self):
        visits = every(2, 20, 120)
        active = score_churn(visits, TODAY, joined_on=JOINED_LONG_AGO, membership_end=TODAY + timedelta(days=90))
        frozen = score_churn(visits, TODAY, joined_on=JOINED_LONG_AGO, membership_end=TODAY + timedelta(days=90),
                             frozen=True)
        assert frozen.score < active.score / 2
        assert frozen.reasons[-1].startswith("Membership is frozen")

    def test_new_member_who_never_came(self):
        fresh = score_churn([], TODAY, joined_on=TODAY - timedelta(days=2), membership_end=TODAY + timedelta(days=28))
        stale = score_churn([], TODAY, joined_on=TODAY - timedelta(days=20), membership_end=TODAY + timedelta(days=10))
        assert fresh.score < stale.score
        assert stale.level == "high"

    def test_score_never_decreases_with_absence(self):
        history = every(2, 0, 120)
        scores = []
        for gone in range(0, 40, 3):
            visits = [d for d in history if (TODAY - d).days >= gone]
            scores.append(score_churn(visits, TODAY, joined_on=JOINED_LONG_AGO,
                                      membership_end=TODAY + timedelta(days=90)).score)
        assert scores == sorted(scores)
        assert all(0 <= x <= 100 for x in scores)

    def test_components_sum_to_score_and_serialise(self):
        s = score_churn(every(3, 10, 90), TODAY, joined_on=JOINED_LONG_AGO, membership_end=TODAY + timedelta(days=12))
        assert round(sum(s.components.values())) == s.score
        d = s.to_dict()
        assert set(d) == {"score", "level", "components", "reasons", "features"}
        assert d["features"]["days_since_last_visit"] == 10

    def test_custom_weights_must_sum_to_100(self):
        with pytest.raises(ValueError):
            ChurnWeights(recency=50)
        w = ChurnWeights(recency=70, frequency=10, streak=10, renewal=10)
        s = score_churn([], TODAY, joined_on=TODAY - timedelta(days=30), membership_end=TODAY + timedelta(days=90),
                        weights=w)
        assert s.components["recency"] == 70


# --------------------------------------------------------------------------- #
# Heatmap
# --------------------------------------------------------------------------- #
MON = date(2026, 12, 21)


def at(d: date, hh: int, mm: int = 0) -> datetime:
    return datetime(d.year, d.month, d.day, hh, mm)


class TestHeatmap:
    def test_visit_is_split_across_hours(self):
        hm = occupancy_heatmap([(at(MON, 18, 30), at(MON, 19, 30))], MON, MON)
        assert hm.matrix[0][18] == pytest.approx(0.5)
        assert hm.matrix[0][19] == pytest.approx(0.5)
        assert sum(map(sum, hm.matrix)) == pytest.approx(1.0)

    def test_average_over_observed_weekdays(self):
        start, end = MON, MON + timedelta(days=13)          # two Mondays
        visits = [(at(MON, 7), at(MON, 8)), (at(MON, 7), at(MON, 8)),          # 2 people one Monday
                  (at(MON + timedelta(days=7), 7), at(MON + timedelta(days=7), 8))]  # 1 the next
        hm = occupancy_heatmap(visits, start, end)
        assert hm.days_observed == [2] * 7
        assert hm.matrix[0][7] == pytest.approx(1.5)
        assert hm.peak == ("Mon", 7, pytest.approx(1.5))

    def test_missing_checkout_uses_default_and_long_visits_are_capped(self):
        hm = occupancy_heatmap([(at(MON, 10), None)], MON, MON, default_visit_minutes=45)
        assert hm.matrix[0][10] == pytest.approx(0.75)
        capped = occupancy_heatmap([(at(MON, 6), at(MON, 23))], MON, MON, max_visit_minutes=120)
        assert sum(map(sum, capped.matrix)) == pytest.approx(2.0)

    def test_visit_crossing_midnight_lands_on_both_days(self):
        sun = MON - timedelta(days=1)
        hm = occupancy_heatmap([(at(sun, 23, 30), at(MON, 0, 30))], sun, MON)
        assert hm.matrix[6][23] == pytest.approx(0.5)       # Sunday 23:00
        assert hm.matrix[0][0] == pytest.approx(0.5)        # Monday 00:00

    def test_visits_outside_window_are_clipped(self):
        hm = occupancy_heatmap([(at(MON - timedelta(days=3), 9), at(MON - timedelta(days=3), 10)),
                                (at(MON, 23, 30), at(MON + timedelta(days=1), 0, 30))], MON, MON)
        assert sum(map(sum, hm.matrix)) == pytest.approx(0.5)

    def test_busiest_and_to_dict(self):
        visits = [(at(MON, 18), at(MON, 19))] * 3 + [(at(MON, 7), at(MON, 8))]
        hm = occupancy_heatmap(visits, MON, MON + timedelta(days=6))
        assert [(d, h) for d, h, _ in hm.busiest(2)] == [("Mon", 18), ("Mon", 7)]
        d = hm.to_dict()
        assert len(d["matrix"]) == 7 and all(len(r) == 24 for r in d["matrix"])
        assert d["peak"] == {"day": "Mon", "hour": 18, "avg_occupancy": 3.0}
        assert d["days"][0] == "Mon" and d["hours"][-1] == 23

    def test_empty_and_invalid(self):
        hm = occupancy_heatmap([], MON, MON)
        assert hm.peak is None and hm.to_dict()["peak"] is None
        with pytest.raises(ValueError):
            occupancy_heatmap([], MON, MON - timedelta(days=1))
