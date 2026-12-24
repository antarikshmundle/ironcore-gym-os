"""
Demo data for local development. It runs once, on an empty database, when
IRONCORE_SEED_DEMO=1 (the default for `Settings.from_env`).

Demo logins (also printed at startup and listed in the README):

    owner    / ironcore-owner      full access
    trainer  / ironcore-trainer    staff: members, check-in kiosk, analytics, system
    member   / ironcore-member     "Demo Member": own QR code, workouts, notifications

The history comes from a seeded random generator, so every fresh database
looks the same: 90 days of check-ins with realistic morning and evening
peaks, attendance patterns that drive the churn table (regulars, members
drifting away, ghosts, new joiners, a frozen membership), memberships close
to expiry, and lift progressions for the PR tracker.
"""
from __future__ import annotations

import logging
import random
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from db import database as repo
from engine.biometric import hash_secret, new_device_secret, template_digest, template_hash_of

if TYPE_CHECKING:
    from api.services import GymServices

log = logging.getLogger("ironcore.demo")

DEMO_ACCOUNTS = (("owner", "ironcore-owner", "owner"),
                 ("trainer", "ironcore-trainer", "trainer"),
                 ("member", "ironcore-member", "member"))

# (name, pattern, plan index, days since the membership started)
MEMBERS = [
    ("Demo Member", "regular", 1, 20),
    ("Aarav Mehta", "regular", 1, 40),
    ("Priya Nair", "regular", 2, 100),
    ("Kabir Singh", "fading", 0, 26),
    ("Ananya Rao", "regular", 0, 12),
    ("Rohan Iyer", "fading", 1, 85),
    ("Meera Pillai", "weekend", 0, 18),
    ("Vikram Das", "ghost", 0, 22),
    ("Sara Thomas", "regular", 2, 200),
    ("Arjun Menon", "fading", 1, 60),
    ("Diya Kapoor", "new", 0, 6),
    ("Ishaan Gupta", "regular", 1, 30),
    ("Neha Joshi", "sporadic", 0, 25),
    ("Aditya Kulkarni", "regular", 1, 70),
    ("Tara Fernandes", "frozen", 1, 45),
    ("Kunal Shah", "fading", 0, 27),
    ("Zoya Khan", "regular", 2, 150),
    ("Dev Malhotra", "sporadic", 1, 55),
    ("Riya Banerjee", "new", 0, 3),
    ("Nikhil Reddy", "regular", 0, 9),
    ("Lena Fischer", "weekend", 1, 33),
    ("Omar Siddiqui", "fading", 1, 80),
]

PLANS = [("Basic Monthly", 199_900, 30, 7), ("Gold Quarterly", 499_900, 90, 14),
         ("Platinum Annual", 1_599_900, 365, 30)]

DEVICES = [("Front Desk Scanner", "Main", "biometric"), ("Main Turnstile", "Main", "turnstile"),
           ("Lobby QR Kiosk", "Main", "qr_kiosk")]

# (member name, finger): the Demo Member, a regular, and the frozen membership (denied at the gate)
ENROLLMENTS = [("Demo Member", "Right Thumb"), ("Aarav Mehta", "Left Index"), ("Tara Fernandes", "Right Thumb")]

LIFTS = {"bench press": 60.0, "back squat": 80.0, "deadlift": 100.0, "overhead press": 35.0}


def _visit_time(rng: random.Random, day: datetime) -> datetime:
    """Morning (06-09) and evening (17-21) peaks, a thin midday."""
    roll = rng.random()
    if roll < 0.38:
        hour = rng.choice([6, 6, 7, 7, 7, 8])
    elif roll < 0.88:
        hour = rng.choice([17, 18, 18, 18, 19, 19, 20])
    else:
        hour = rng.choice([10, 11, 12, 13, 14, 15])
    return day.replace(hour=hour, minute=rng.randrange(0, 60), second=0, microsecond=0)


def _attends(rng: random.Random, pattern: str, days_ago: int, weekday: int) -> bool:
    if pattern == "regular":
        return rng.random() < 0.55
    if pattern == "fading":
        return days_ago >= 12 + rng.randrange(0, 10) and rng.random() < 0.6
    if pattern == "weekend":
        return weekday >= 5 and rng.random() < 0.8 or rng.random() < 0.08
    if pattern == "sporadic":
        return rng.random() < 0.15
    if pattern == "new":
        return rng.random() < 0.6
    if pattern == "frozen":
        return days_ago > 8 and rng.random() < 0.5
    return False  # ghost


def seed_demo(svc: "GymServices") -> bool:
    """Fill an empty database with demo data. Returns False if it already has users."""
    db = svc.db
    if repo.count_users(db) > 0:
        return False
    rng = random.Random(42)
    now = svc.now().replace(microsecond=0)
    today = now.date()

    plans = [repo.create_plan(db, name=n, price_cents=c, duration_days=d, max_freeze_days=f)
             for n, c, d, f in PLANS]

    member_ids: list[int] = []
    for i, (name, pattern, plan_idx, started_ago) in enumerate(MEMBERS):
        email = name.lower().replace(" ", ".") + "@ironcore.demo"
        joined = today - timedelta(days=max(started_ago, 90 if pattern not in ("new",) else started_ago))
        m = repo.create_member(db, full_name=name, email=email, phone=None, joined_on=joined, now=now)
        member_ids.append(m["id"])

        ms, inv = repo.create_membership(db, member_id=m["id"], plan_id=plans[plan_idx]["id"],
                                         start_date=today - timedelta(days=started_ago), now=now)
        if i % 7 != 3:     # most invoices are paid; a few stay pending for the billing demo
            repo.record_payment_attempt(db, inv["id"], success=True, now=now)

        horizon = min(90, (today - joined).days)
        for d in range(horizon, -1, -1):
            day = datetime.combine(today - timedelta(days=d), datetime.min.time())
            if d == 0 and pattern != "regular":
                continue
            if not _attends(rng, pattern, d, day.weekday()):
                continue
            t_in = _visit_time(rng, day)
            if t_in >= now:
                continue
            t_out = t_in + timedelta(minutes=rng.randrange(40, 105))
            repo.record_check_in(db, member_id=m["id"], at=t_in, method="manual",
                                 checked_out_at=None if t_out > now else t_out)

        if pattern == "frozen":
            repo.freeze_membership(db, ms["id"], days=10, today=today - timedelta(days=2))

    # Lift progressions for a few members (the Demo Member first)
    for member_id in member_ids[:6]:
        base = {lift: w * rng.uniform(0.8, 1.3) for lift, w in LIFTS.items()}
        for week in range(10, 0, -1):
            day = now - timedelta(days=week * 7 - rng.randrange(0, 3))
            for lift in rng.sample(list(LIFTS), 2):
                weight = round((base[lift] * (1 + (10 - week) * 0.015) + rng.uniform(-2, 2)) / 2.5) * 2.5
                repo.log_workout(db, member_id=member_id, performed_at=day.replace(hour=18), kind="lift",
                                 exercise=lift, weight_kg=weight, reps=rng.choice([3, 5, 5, 8]))
            if week % 2 == 0:
                repo.log_workout(db, member_id=member_id, performed_at=day.replace(hour=7),
                                 kind="bodyweight", body_weight_kg=round(78 - (10 - week) * 0.25, 1))

    # Hardware: registered terminals (offline until something sends heartbeats;
    # their secrets are thrown away) and enrolled fingers. Register your own
    # terminal from /checkin -> Biometric to get a secret and simulate scans.
    for name, branch, kind in DEVICES:
        repo.create_device(db, name=name, branch=branch, kind=kind,
                           secret_hash=hash_secret(new_device_secret()), now=now)
    by_name = {name: member_ids[i] for i, (name, *_) in enumerate(MEMBERS)}
    for name, finger in ENROLLMENTS:
        template = template_hash_of(f"demo-template:{by_name[name]}:{finger}".encode())
        repo.create_enrollment(db, member_id=by_name[name], finger_label=finger,
                               template_digest=template_digest(template), device_user_pin=None, now=now)

    for username, password, role in DEMO_ACCOUNTS:
        svc.auth.create_user(username=username, password=password, role=role,
                             member_id=member_ids[0] if role == "member" else None)

    svc.audit("demo.seeded", None, members=len(member_ids), plans=len(plans))
    log.warning("Demo data seeded. Logins: %s",
                ", ".join(f"{u} / {p} ({r})" for u, p, r in DEMO_ACCOUNTS))
    return True
