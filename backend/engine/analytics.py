"""
IronCore Analytics: churn risk scoring and occupancy heatmaps (stdlib only).

Everything here is a pure function of its inputs: no database, clock or I/O.
The API layer loads the rows and passes them in. That keeps the maths easy to
test and reuse (batch jobs, notebooks, the API).

Churn score (0-100)
-------------------
The score is a weighted sum of four risks, each between 0 and 1:

    recency    35  days since the last visit, judged two ways:
                     absolute - 3 days is fine, 21+ days is full risk
                     personal - a z-score against the member's own usual gap
                                between visits (mean and std. dev.). A member
                                who comes every 2 days and has been gone 9 is a
                                stronger signal than a weekly member gone 9 days.
    frequency  25  visits/week in the last 4 weeks vs the 8 weeks before that
                   (decline), plus a penalty for a low absolute rate
    streak     15  the current weekly streak against the best streak of the
                   last 26 weeks (one empty "grace" week is allowed)
    renewal    25  days left on the membership: 30+ is fine, 0 or none is
                   full risk

A frozen (paused) membership scales the attendance risks down: an absence
the member announced is not a churn signal.

    score = round(sum(weight * risk))          level: <35 low, <65 medium, else high
"""
from __future__ import annotations

import math
import statistics
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from typing import Iterable, Optional

DAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")

RECENT_DAYS = 28          # "recent" window: the last 4 weeks
BASELINE_DAYS = 56        # the 8 weeks before that
HEALTHY_WEEKLY_VISITS = 2.0
STREAK_LOOKBACK_WEEKS = 26
FROZEN_DAMPING = 0.25


def _clamp(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, x))


def _as_date(v: date | datetime) -> date:
    return v.date() if isinstance(v, datetime) else v


# --------------------------------------------------------------------------- #
# Churn: features
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class ChurnFeatures:
    total_visits: int
    visits_last_28d: int
    recent_weekly_rate: float
    baseline_weekly_rate: Optional[float]   # None if the member is too new to have one
    days_since_last_visit: Optional[int]    # None if they never visited
    typical_gap_days: Optional[float]       # None with fewer than 3 gaps
    gap_stdev_days: Optional[float]
    current_streak_weeks: int
    best_streak_weeks: int
    days_remaining: Optional[int]           # None if there is no membership
    frozen: bool
    tenure_days: int


def extract_features(
    visits: Iterable[date | datetime],
    as_of: date,
    *,
    membership_end: Optional[date] = None,
    frozen: bool = False,
    joined_on: Optional[date] = None,
) -> ChurnFeatures:
    """Turn raw check-in times into churn features. Several visits on the
    same day count as one."""
    days = sorted({_as_date(v) for v in visits if _as_date(v) <= as_of})
    first_seen = joined_on or (days[0] if days else as_of)
    tenure = max(0, (as_of - first_seen).days)

    def visits_between(newest_ago: int, oldest_ago: int) -> int:
        """Visit days in the window (as_of - oldest_ago, as_of - newest_ago]."""
        lo, hi = as_of - timedelta(days=oldest_ago), as_of - timedelta(days=newest_ago)
        return sum(1 for d in days if lo < d <= hi)

    recent = visits_between(0, RECENT_DAYS)
    recent_rate = recent / (RECENT_DAYS / 7)

    # The baseline covers the 8 weeks before the recent window, or as much of
    # them as the member has been around for (at least 2 weeks).
    baseline_span = min(BASELINE_DAYS, tenure - RECENT_DAYS)
    baseline_rate: Optional[float] = None
    if baseline_span >= 14:
        baseline_rate = visits_between(RECENT_DAYS, RECENT_DAYS + baseline_span) / (baseline_span / 7)

    gaps = [(b - a).days for a, b in zip(days, days[1:])][-20:]   # the latest 20 gaps
    typical = sd = None
    if len(gaps) >= 3:
        typical = statistics.fmean(gaps)
        sd = statistics.pstdev(gaps)

    # Weekly streaks. Week 0 is the last 7 days, week 1 the 7 before, ...
    weeks_with_visit = {(as_of - d).days // 7 for d in days if (as_of - d).days < STREAK_LOOKBACK_WEEKS * 7}
    start = 0 if 0 in weeks_with_visit else 1   # grace: an empty current week does not break the streak yet
    current = 0
    while start + current in weeks_with_visit:
        current += 1
    best = run = 0
    for w in range(STREAK_LOOKBACK_WEEKS):
        run = run + 1 if w in weeks_with_visit else 0
        best = max(best, run)

    return ChurnFeatures(
        total_visits=len(days),
        visits_last_28d=recent,
        recent_weekly_rate=round(recent_rate, 3),
        baseline_weekly_rate=None if baseline_rate is None else round(baseline_rate, 3),
        days_since_last_visit=(as_of - days[-1]).days if days else None,
        typical_gap_days=None if typical is None else round(typical, 3),
        gap_stdev_days=None if sd is None else round(sd, 3),
        current_streak_weeks=current,
        best_streak_weeks=best,
        days_remaining=None if membership_end is None else (membership_end - as_of).days,
        frozen=frozen,
        tenure_days=tenure,
    )


# --------------------------------------------------------------------------- #
# Churn: score
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class ChurnWeights:
    recency: float = 35.0
    frequency: float = 25.0
    streak: float = 15.0
    renewal: float = 25.0

    def __post_init__(self) -> None:
        total = self.recency + self.frequency + self.streak + self.renewal
        if not math.isclose(total, 100.0):
            raise ValueError(f"churn weights must sum to 100, got {total}")


@dataclass(frozen=True)
class ChurnScore:
    score: int                      # 0-100
    level: str                      # low | medium | high
    components: dict[str, float]    # points each factor added (they sum to the score, before rounding)
    reasons: list[str]              # biggest first
    features: ChurnFeatures

    def to_dict(self) -> dict:
        return asdict(self)


def _level(score: int) -> str:
    return "low" if score < 35 else "medium" if score < 65 else "high"


def score_features(f: ChurnFeatures, weights: ChurnWeights = ChurnWeights()) -> ChurnScore:
    risks: dict[str, float] = {}
    notes: dict[str, str] = {}

    # Recency
    if f.days_since_last_visit is None:
        risks["recency"] = 1.0 if f.tenure_days >= 7 else 0.5
        notes["recency"] = f"No visits in {f.tenure_days} days since joining"
    else:
        ds = f.days_since_last_visit
        absolute = _clamp((ds - 3) / 18)
        personal = 0.0
        if f.typical_gap_days is not None:
            z = (ds - f.typical_gap_days) / max(f.gap_stdev_days or 0.0, 1.0)
            personal = _clamp((z - 1) / 3)        # starts at 1 std. dev. beyond normal; full at 4
        risks["recency"] = max(absolute, personal)
        usual = f" (usually every {f.typical_gap_days:.1f} days)" if f.typical_gap_days is not None else ""
        notes["recency"] = f"No visit in {ds} day{'s' if ds != 1 else ''}{usual}"

    # Frequency
    low = _clamp(1 - f.recent_weekly_rate / HEALTHY_WEEKLY_VISITS)
    if f.baseline_weekly_rate:
        decline = _clamp(1 - f.recent_weekly_rate / f.baseline_weekly_rate)
        risks["frequency"] = 0.6 * decline + 0.4 * low
        notes["frequency"] = (f"Visits down {decline:.0%}: {f.recent_weekly_rate:.1f}/week now vs "
                              f"{f.baseline_weekly_rate:.1f}/week before")
    else:
        risks["frequency"] = low
        notes["frequency"] = f"Low attendance: {f.recent_weekly_rate:.1f} visits/week"

    # Streak
    if f.best_streak_weeks >= 3:
        risks["streak"] = _clamp(1 - f.current_streak_weeks / f.best_streak_weeks)
        notes["streak"] = (f"Weekly streak fell from {f.best_streak_weeks} to "
                           f"{f.current_streak_weeks} week{'s' if f.current_streak_weeks != 1 else ''}")
    else:
        risks["streak"] = 0.0

    # Renewal
    if f.days_remaining is None:
        risks["renewal"] = 1.0
        notes["renewal"] = "No active membership"
    else:
        risks["renewal"] = _clamp((30 - f.days_remaining) / 30)
        notes["renewal"] = ("Membership has expired" if f.days_remaining <= 0
                            else f"Membership ends in {f.days_remaining} day{'s' if f.days_remaining != 1 else ''}")

    if f.frozen:
        for k in ("recency", "frequency", "streak"):
            risks[k] *= FROZEN_DAMPING

    components = {k: round(getattr(weights, k) * risks[k], 2) for k in ("recency", "frequency", "streak", "renewal")}
    score = int(_clamp(round(sum(components.values())), 0, 100))
    reasons = [notes[k] for k, _ in sorted(components.items(), key=lambda kv: -kv[1])
               if risks[k] >= 0.3 and k in notes]
    if f.frozen:
        reasons.append("Membership is frozen (attendance risk reduced)")
    return ChurnScore(score, _level(score), components, reasons, f)


def score_churn(
    visits: Iterable[date | datetime],
    as_of: date,
    *,
    membership_end: Optional[date] = None,
    frozen: bool = False,
    joined_on: Optional[date] = None,
    weights: ChurnWeights = ChurnWeights(),
) -> ChurnScore:
    """Extract the features and score them in one call."""
    features = extract_features(visits, as_of, membership_end=membership_end,
                                frozen=frozen, joined_on=joined_on)
    return score_features(features, weights)


# --------------------------------------------------------------------------- #
# Occupancy heatmap
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Heatmap:
    """matrix[weekday][hour] = the average number of people on the floor
    during that hour, over every such weekday in [start, end]."""
    start: date
    end: date
    matrix: list[list[float]]
    days_observed: list[int]

    def busiest(self, n: int = 3) -> list[tuple[str, int, float]]:
        cells = [(DAY_NAMES[d], h, v) for d, row in enumerate(self.matrix) for h, v in enumerate(row)]
        return sorted((c for c in cells if c[2] > 0), key=lambda c: -c[2])[:n]

    @property
    def peak(self) -> Optional[tuple[str, int, float]]:
        top = self.busiest(1)
        return top[0] if top else None

    def to_dict(self, precision: int = 2) -> dict:
        peak = self.peak
        return {
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "days": list(DAY_NAMES),
            "hours": list(range(24)),
            "matrix": [[round(v, precision) for v in row] for row in self.matrix],
            "days_observed": self.days_observed,
            "peak": None if peak is None else {"day": peak[0], "hour": peak[1], "avg_occupancy": round(peak[2], precision)},
            "busiest": [{"day": d, "hour": h, "avg_occupancy": round(v, precision)} for d, h, v in self.busiest(5)],
        }


def occupancy_heatmap(
    visits: Iterable[tuple[datetime, Optional[datetime]]],
    start: date,
    end: date,
    *,
    default_visit_minutes: int = 60,
    max_visit_minutes: int = 240,
) -> Heatmap:
    """Build a day-of-week x hour heatmap of average occupancy.

    `visits` holds (check_in, check_out) pairs. A missing check-out (people
    forget) means a visit of `default_visit_minutes`. Visits are capped at
    `max_visit_minutes` so a forgotten check-out cannot count someone as
    present all night. Each visit is split into the hours it covers, so a
    visit from 18:30 to 19:30 adds 0.5 person-hours to 18:00 and 0.5 to 19:00.
    """
    if end < start:
        raise ValueError("end must not be before start")
    window_lo = datetime.combine(start, datetime.min.time())
    window_hi = datetime.combine(end + timedelta(days=1), datetime.min.time())
    person_minutes = [[0.0] * 24 for _ in range(7)]

    for check_in, check_out in visits:
        if check_out is None or check_out <= check_in:
            check_out = check_in + timedelta(minutes=default_visit_minutes)
        check_out = min(check_out, check_in + timedelta(minutes=max_visit_minutes))
        t, stop = max(check_in, window_lo), min(check_out, window_hi)
        while t < stop:
            hour_end = t.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
            seg_end = min(hour_end, stop)
            person_minutes[t.weekday()][t.hour] += (seg_end - t).total_seconds() / 60
            t = seg_end

    days_observed = [0] * 7
    for i in range((end - start).days + 1):
        days_observed[(start + timedelta(days=i)).weekday()] += 1

    matrix = [
        [(person_minutes[d][h] / 60) / days_observed[d] if days_observed[d] else 0.0 for h in range(24)]
        for d in range(7)
    ]
    return Heatmap(start, end, matrix, days_observed)
