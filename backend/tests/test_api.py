"""Integration tests: FastAPI + SQLite + KVStore + EventBroker, wired together.

Worker threads are off (run_workers=False). Tests drain the broker by hand
with a fake clock, so retries and backoff run deterministically and without
sleeping.

Every test runs twice: with the embedded KVStore, and with a kv_server daemon
reached over TCP through engine.kv_client (IRONCORE_KV_URL mode). The daemon
runs in-process on a free port and shares the fake clock, so TTL behaviour is
identical in both modes.
"""
from __future__ import annotations

import threading
from contextlib import ExitStack
from datetime import date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from api.main import create_app
from api.services import GymServices, PaymentDeclined, Settings, SimulatedGateway, TokenRejected
from db import database as repo
from engine.event_broker import RetryPolicy
from engine.kv_server import FSYNC_NO, KVServer, KVStore

START = datetime(2026, 12, 23, 9, 0, 0)   # a Wednesday morning


class Clock:
    def __init__(self, start: datetime = START) -> None:
        self.t = start

    def __call__(self) -> datetime:
        return self.t

    def advance(self, **kw) -> None:
        self.t += timedelta(**kw)


def sign_in(client: TestClient, svc: GymServices, username: str = "boss", role: str = "owner",
            member_id: int | None = None) -> str:
    """Create an account if it is missing, start a session and use it as the
    client's default Authorization header. Skips the HTTP login so tests do
    not spend rate-limit budget on it."""
    user = repo.find_user(svc.db, username)
    if user is None:
        svc.auth.create_user(username=username, password="password-123", role=role, member_id=member_id)
        user = repo.find_user(svc.db, username)
    token = svc.auth.issue_session(user)["access_token"]
    client.headers["Authorization"] = f"Bearer {token}"
    return token


class Harness:
    """One running app, signed in as an owner, plus helpers for common setup steps."""

    def __init__(self, client: TestClient, svc: GymServices, clock: Clock, gateway: SimulatedGateway) -> None:
        self.client, self.svc, self.clock, self.gateway = client, svc, clock, gateway
        self.token = sign_in(client, svc)

    def relogin(self) -> None:
        self.token = sign_in(self.client, self.svc)

    # HTTP shortcuts that also check the status code
    def post(self, url: str, json: dict | None = None, expect: int = 200):
        r = self.client.post(url, json=json or {})
        assert r.status_code == expect, r.text
        return r.json()

    def get(self, url: str, expect: int = 200):
        r = self.client.get(url)
        assert r.status_code == expect, r.text
        return r.json()

    def member(self, name: str = "Asha K", email: str | None = None, joined_on: date | None = None) -> int:
        body = {"full_name": name, "email": email or f"{name.split()[0].lower()}@ironcore.test"}
        if joined_on:
            body["joined_on"] = joined_on.isoformat()
        return self.post("/members", body, expect=201)["id"]

    def plan(self, name: str = "Gold", days: int = 30, freeze: int = 14, price: int = 499_900) -> int:
        return self.post("/plans", {"name": name, "price_cents": price, "duration_days": days,
                                    "max_freeze_days": freeze}, expect=201)["id"]

    def enroll(self, member_id: int, plan_id: int, start: date | None = None) -> dict:
        body = {"member_id": member_id, "plan_id": plan_id}
        if start:
            body["start_date"] = start.isoformat()
        return self.post("/memberships", body, expect=201)

    def qr(self, member_id: int) -> str:
        return self.post("/checkin/qr", {"member_id": member_id}, expect=201)["token"]

    def check_in(self, member_id: int) -> dict:
        return self.post("/checkin/scan", {"token": self.qr(member_id)})

    def drain(self) -> int:
        """Run every handler until nothing is due, moving the clock forward to each retry."""
        steps = 0
        while True:
            r = self.svc.broker.run_until_idle()
            steps += r.steps
            if r.next_retry_in is None:
                return steps
            self.clock.advance(seconds=r.next_retry_in)

    def seed_visits(self, member_id: int, days_ago: list[int], hour: int = 18) -> None:
        for d in days_ago:
            at = (self.clock() - timedelta(days=d)).replace(hour=hour, minute=0, second=0)
            repo.record_check_in(self.svc.db, member_id=member_id, at=at, method="manual")


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture(params=["embedded", "remote"])
def kv_url(request, tmp_path, clock):
    """None (embedded KVStore) or the URL of a running kv_server daemon."""
    if request.param == "embedded":
        yield None
        return
    store = KVStore(str(tmp_path / "kvd" / "kv.wal"), fsync=FSYNC_NO,
                    clock=lambda: clock().timestamp(), background=False)
    server = KVServer(store, "127.0.0.1", 0)
    host, port = server.start()
    yield f"kv://{host}:{port}"
    server.stop()
    store.close()


@pytest.fixture
def start_app(tmp_path, clock, kv_url):
    stack = ExitStack()
    gateway = SimulatedGateway()

    def start(**overrides) -> Harness:
        settings = Settings(
            data_dir=str(tmp_path / "data"), run_workers=False, run_scheduler=False, fsync=FSYNC_NO,
            clock=clock, gateway=gateway, rate_limit=100_000, password_cost=2 ** 8,
            billing_retry=RetryPolicy(max_retries=3, base_delay=30, factor=2, max_delay=600),
            kv_url=kv_url,
        )
        for k, v in overrides.items():
            setattr(settings, k, v)
        app = create_app(settings)
        client = stack.enter_context(TestClient(app))
        return Harness(client, app.state.services, clock, gateway)

    yield start
    stack.close()


@pytest.fixture
def api(start_app) -> Harness:
    return start_app()


@pytest.fixture
def enrolled(api) -> tuple[Harness, int]:
    member_id = api.member()
    api.enroll(member_id, api.plan())
    return api, member_id


def notifications(api: Harness, member_id: int, kind: str | None = None) -> list[dict]:
    rows = api.get(f"/members/{member_id}/notifications")
    return [r for r in rows if kind is None or r["kind"] == kind]


# --------------------------------------------------------------------------- #
# The headline flow
# --------------------------------------------------------------------------- #
def test_end_to_end_qr_checkin_flow(api):
    member_id = api.member("Ravi S")
    plan_id = api.plan("Gold")
    created = api.enroll(member_id, plan_id)
    assert created["membership"]["status"] == "active"
    assert created["invoice"]["status"] == "pending"

    # 1. The member's app asks for a rotating, short-lived QR token
    qr = api.post("/checkin/qr", {"member_id": member_id}, expect=201)
    assert qr["expires_in"] == 30 and qr["qr_payload"].endswith(qr["token"])
    assert api.svc.kv.get(f"qr:{qr['token']}") is None           # only the hash is stored

    # 2. The front-desk scanner consumes it: works once
    scan = api.post("/checkin/scan", {"token": qr["token"]})
    assert scan["member_id"] == member_id and scan["member_name"] == "Ravi S"
    assert scan["occupancy"] == 1

    # 3. Replaying the same code (a screenshot) is rejected
    replay = api.client.post("/checkin/scan", json={"token": qr["token"]})
    assert replay.status_code == 410

    # 4. Live occupancy reflects the check-in
    live = api.get("/analytics/occupancy/live")
    assert live["occupancy"] == 1 and live["capacity"] == 80 and live["utilization_pct"] == 1.2

    # 5. Events were published; draining the broker runs the handlers
    assert api.svc.broker.topic("member.checked_in").end_offset == 1
    assert api.drain() > 0
    (milestone,) = notifications(api, member_id, "milestone")
    assert milestone["payload"]["title"] == "Milestone: first visit!"
    actions = {a["action"] for a in api.get(f"/admin/audit?member_id={member_id}")}
    assert {"member.created", "membership.created", "member.checked_in"} <= actions

    # 6. Churn: a new member who just visited and has a fresh membership is low risk
    churn = api.get(f"/members/{member_id}/churn")
    assert churn["level"] == "low" and 0 <= churn["score"] < 35
    assert churn["features"]["days_since_last_visit"] == 0

    # 7. Every consumer has caught up
    status = api.get("/admin/broker")
    assert all(s["lag"] == 0 for s in status["subscriptions"])


# --------------------------------------------------------------------------- #
# QR tokens
# --------------------------------------------------------------------------- #
class TestQRTokens:
    def test_token_expires(self, enrolled):
        api, member_id = enrolled
        token = api.qr(member_id)
        api.clock.advance(seconds=31)
        assert api.client.post("/checkin/scan", json={"token": token}).status_code == 410

    def test_new_token_cancels_previous(self, enrolled):
        api, member_id = enrolled
        first, second = api.qr(member_id), api.qr(member_id)
        assert api.client.post("/checkin/scan", json={"token": first}).status_code == 410
        assert api.client.post("/checkin/scan", json={"token": second}).status_code == 200

    def test_unknown_and_malformed_tokens(self, api):
        assert api.client.post("/checkin/scan", json={"token": "x" * 32}).status_code == 410
        assert api.client.post("/checkin/scan", json={"token": "short"}).status_code == 422

    def test_requires_active_membership(self, api):
        member_id = api.member()
        r = api.client.post("/checkin/qr", json={"member_id": member_id})
        assert r.status_code == 422 and "no active membership" in r.json()["detail"]
        assert api.client.post("/checkin/qr", json={"member_id": 999}).status_code == 404

    def test_concurrent_scans_of_one_token_admit_exactly_one(self, enrolled):
        api, member_id = enrolled
        token = api.qr(member_id)
        results: list[str] = []
        barrier = threading.Barrier(16)

        def scan():
            barrier.wait()
            try:
                api.svc.scan(token)
                results.append("ok")
            except TokenRejected:
                results.append("rejected")

        threads = [threading.Thread(target=scan) for _ in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert results.count("ok") == 1 and results.count("rejected") == 15
        assert len(repo.check_in_times(api.svc.db, member_id, since=START - timedelta(days=1))) == 1


# --------------------------------------------------------------------------- #
# Occupancy
# --------------------------------------------------------------------------- #
class TestOccupancy:
    def test_check_in_and_out(self, api):
        plan = api.plan()
        a, b = api.member("Asha K"), api.member("Ben T")
        api.enroll(a, plan)
        api.enroll(b, plan)
        api.check_in(a)
        assert api.check_in(b)["occupancy"] == 2
        assert api.check_in(a)["occupancy"] == 2        # already on the floor: counted once
        out = api.post("/checkin/checkout", {"member_id": a})
        assert out["occupancy"] == 1 and out["checked_out_at"] is not None
        assert api.post("/checkin/checkout", {"member_id": a})["occupancy"] == 1   # a second checkout changes nothing
        assert api.get("/analytics/occupancy/live")["occupancy"] == 1

    def test_forgotten_checkouts_are_reconciled(self, enrolled):
        api, member_id = enrolled
        api.check_in(member_id)
        api.clock.advance(hours=3, minutes=1)            # past the auto check-out window
        assert api.get("/analytics/occupancy/live")["occupancy"] == 1      # the counter has drifted
        assert api.post("/admin/jobs/daily")["occupancy"] == 0
        assert api.get("/analytics/occupancy/live")["occupancy"] == 0


# --------------------------------------------------------------------------- #
# Members, plans, memberships
# --------------------------------------------------------------------------- #
class TestMembers:
    def test_create_list_get(self, api):
        a = api.member("Asha Kapoor", "asha@ironcore.test")
        api.member("Ben Thomas", "ben@ironcore.test")
        assert api.get(f"/members/{a}")["full_name"] == "Asha Kapoor"
        assert [m["full_name"] for m in api.get("/members?q=kap")] == ["Asha Kapoor"]
        assert len(api.get("/members?limit=1")) == 1
        assert api.get("/members?q=100%")== []           # LIKE wildcards are escaped
        api.get("/members/999", expect=404)

    def test_validation_and_conflicts(self, api):
        api.member("Asha K", "asha@ironcore.test")
        dup = api.client.post("/members", json={"full_name": "Other", "email": "ASHA@ironcore.test"})
        assert dup.status_code == 409
        assert api.client.post("/members", json={"full_name": "X", "email": "not-an-email"}).status_code == 422
        assert api.client.post("/members", json={"full_name": "", "email": "a@b.co"}).status_code == 422
        assert api.client.post("/members", json={"full_name": "X", "email": "a@b.co", "role": "admin"}).status_code == 422

    def test_membership_rules(self, api):
        member_id, plan_id = api.member(), api.plan(days=30)
        created = api.enroll(member_id, plan_id, start=date(2026, 12, 23))
        assert created["membership"]["end_date"] == "2027-01-22"
        assert created["invoice"]["amount_cents"] == 499_900
        assert api.client.post("/memberships", json={"member_id": member_id, "plan_id": plan_id}).status_code == 409
        assert api.client.post("/memberships", json={"member_id": 999, "plan_id": plan_id}).status_code == 404
        assert api.client.post("/plans", json={"name": "gold", "price_cents": 1, "duration_days": 1}).status_code == 409

    def test_freeze_lifecycle(self, enrolled):
        api, member_id = enrolled
        ms_id = api.svc.db.query_one("SELECT id FROM memberships WHERE member_id = ?", (member_id,))["id"]
        frozen = api.post(f"/memberships/{ms_id}/freeze", {"days": 10})
        assert frozen["status"] == "frozen" and frozen["freeze_days_used"] == 10
        assert frozen["end_date"] == "2027-02-01"                         # pushed out by 10 days
        assert api.client.post("/checkin/qr", json={"member_id": member_id}).status_code == 422
        assert api.client.post(f"/memberships/{ms_id}/freeze", json={"days": 1}).status_code == 422

        api.clock.advance(days=10)
        api.relogin()                                                     # the 12 h session has expired by now
        assert api.post("/admin/jobs/daily")["unfrozen"] == 1
        assert api.get(f"/memberships/{ms_id}")["status"] == "active"
        api.check_in(member_id)
        over = api.client.post(f"/memberships/{ms_id}/freeze", json={"days": 5})   # only 4 of 14 left
        assert over.status_code == 422 and "4 more freeze day" in over.json()["detail"]

    def test_scan_rejected_if_frozen_after_token_issued(self, enrolled):
        api, member_id = enrolled
        token = api.qr(member_id)
        ms_id = api.svc.db.query_one("SELECT id FROM memberships WHERE member_id = ?", (member_id,))["id"]
        api.post(f"/memberships/{ms_id}/freeze", {"days": 3})
        assert api.client.post("/checkin/scan", json={"token": token}).status_code == 422
        assert api.client.post("/checkin/scan", json={"token": token}).status_code == 410   # and it is used up


# --------------------------------------------------------------------------- #
# Idempotent event handlers
# --------------------------------------------------------------------------- #
class TestIdempotentHandlers:
    def test_expiry_notice_published_and_notified_once(self, api):
        member_id = api.member()
        api.enroll(member_id, api.plan(days=30), start=START.date() - timedelta(days=25))   # ends in 5 days
        assert api.post("/admin/jobs/daily")["expiring_published"] == 1
        assert api.post("/admin/jobs/daily")["expiring_published"] == 0  # the KV notice marker stops a repeat
        api.drain()
        (n,) = notifications(api, member_id, "membership_expiring")
        assert "5 days left" in n["payload"]["body"]

    def test_redelivered_event_is_skipped(self, api):
        member_id = api.member()
        api.enroll(member_id, api.plan())
        payload = {"membership_id": 1, "member_id": member_id, "member_name": "Asha K", "plan": "Gold",
                   "end_date": "2027-01-22", "days_left": 30}
        api.svc.publish("membership.expiring", payload, event_id="evt-1")
        api.svc.publish("membership.expiring", payload, event_id="evt-1")    # broker redelivery
        api.svc.publish("membership.expiring", payload, event_id="evt-2")    # same fact, published again
        api.drain()
        assert len(notifications(api, member_id, "membership_expiring")) == 1
        claimed = api.svc.db.query("SELECT event_id FROM processed_events WHERE consumer = 'notifications'")
        assert sorted(r["event_id"] for r in claimed) == ["evt-1", "evt-2"]

    def test_handler_failure_rolls_back_claim_and_retries(self, api, monkeypatch):
        member_id = api.member()
        api.enroll(member_id, api.plan())
        calls = {"n": 0}
        real = repo.add_notification

        def flaky(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("smtp outage")
            return real(*args, **kwargs)

        monkeypatch.setattr(repo, "add_notification", flaky)
        api.check_in(member_id)
        api.drain()
        assert calls["n"] == 2                                   # retried after backoff, not skipped as a duplicate
        assert len(notifications(api, member_id, "milestone")) == 1

    def test_inactivity_nudge_includes_churn(self, api):
        plan = api.plan()
        away = api.member("Away M", joined_on=START.date() - timedelta(days=200))
        here = api.member("Here N", joined_on=START.date() - timedelta(days=200))
        for m in (away, here):
            api.enroll(m, plan)
        api.seed_visits(away, [6, 8, 10, 12])
        api.seed_visits(here, [1, 3, 5])
        assert api.post("/admin/jobs/daily")["inactive_published"] == 1
        api.drain()
        (nudge,) = notifications(api, away, "inactivity_nudge")
        assert nudge["payload"]["churn_score"] > 0
        assert notifications(api, here, "inactivity_nudge") == []


# --------------------------------------------------------------------------- #
# Billing: retries, backoff, DLQ
# --------------------------------------------------------------------------- #
class TestBilling:
    def _invoice(self, api: Harness) -> int:
        member_id = api.member()
        return api.enroll(member_id, api.plan())["invoice"]["id"]

    def test_transient_failures_are_retried_until_paid(self, api):
        inv = self._invoice(api)
        api.gateway.script(f"invoice-{inv}", [TimeoutError("gateway timeout"), TimeoutError("gateway timeout")])
        failed = api.post(f"/invoices/{inv}/payment-failed", {"reason": "insufficient funds"}, expect=202)
        assert failed["status"] == "failed" and failed["attempts"] == 1

        t0 = api.clock()
        api.drain()
        assert api.clock() - t0 == timedelta(seconds=30 + 60)          # backoff 30 s, then 60 s
        paid = api.get(f"/invoices/{inv}")
        assert paid["status"] == "paid" and paid["attempts"] == 4 and paid["failure_reason"] is None
        assert list(api.gateway.charges) == [f"invoice-{inv}"]          # charged exactly once
        assert "payment.recovered" in {a["action"] for a in api.get("/admin/audit")}

        # A failure reported again for a paid invoice is refused...
        assert api.client.post(f"/invoices/{inv}/payment-failed", json={"reason": "x"}).status_code == 422
        # ...and a redelivered event does not call the gateway again
        calls = len(api.gateway.calls)
        api.svc.publish("payment.failed", {"invoice_id": inv, "member_id": 1, "amount_cents": 1, "reason": "dup"})
        api.drain()
        assert len(api.gateway.calls) == calls

    def test_exhausted_retries_go_to_dlq(self, api):
        inv = self._invoice(api)
        api.gateway.script(f"invoice-{inv}", [ConnectionError("bank unreachable")] * 10)
        api.post(f"/invoices/{inv}/payment-failed", {"reason": "bank unreachable"}, expect=202)
        api.drain()
        (dead,) = api.svc.broker.topic("payment.failed.dlq").read(0)
        assert dead.value["invoice_id"] == inv
        assert dead.headers["dlq.attempts"] == 4 and dead.headers["dlq.error_type"] == "ConnectionError"
        inv_row = api.get(f"/invoices/{inv}")
        assert inv_row["status"] == "failed" and inv_row["failure_reason"] == "bank unreachable"

    def test_permanent_decline_skips_retries(self, api):
        inv = self._invoice(api)
        api.gateway.script(f"invoice-{inv}", [PaymentDeclined("card reported stolen")])
        api.post(f"/invoices/{inv}/payment-failed", {"reason": "declined"}, expect=202)
        t0 = api.clock()
        api.drain()
        assert api.clock() == t0                                       # no backoff waits
        (dead,) = api.svc.broker.topic("payment.failed.dlq").read(0)
        assert dead.headers["dlq.permanent"] is True and dead.headers["dlq.attempts"] == 1


# --------------------------------------------------------------------------- #
# Analytics endpoints
# --------------------------------------------------------------------------- #
class TestAnalyticsEndpoints:
    def test_churn_separates_regulars_from_leavers(self, api):
        plan = api.plan(days=30)
        joined = START.date() - timedelta(days=200)
        regular = api.member("Reg U", joined_on=joined)
        leaver = api.member("Lea V", joined_on=joined)
        api.enroll(regular, plan, start=START.date() - timedelta(days=2))
        api.enroll(leaver, plan, start=START.date() - timedelta(days=26))       # 4 days left
        api.seed_visits(regular, list(range(0, 120, 2)))
        api.seed_visits(leaver, list(range(15, 120, 2)))

        low = api.get(f"/members/{regular}/churn")
        high = api.get(f"/members/{leaver}/churn")
        assert low["level"] == "low" and high["level"] == "high"
        assert high["score"] - low["score"] >= 50
        assert high["reasons"][0].startswith("No visit in 15 days")
        assert any("Membership ends in 4 days" in r for r in high["reasons"])
        api.get("/members/999/churn", expect=404)

    def test_heatmap(self, api):
        plan = api.plan()
        for i in range(3):
            m = api.member(f"P{i} X", f"p{i}@ironcore.test")
            api.enroll(m, plan)
            at = datetime(2026, 12, 21, 18, 0)                      # Monday 18:00 - 19:00
            ci = repo.record_check_in(api.svc.db, member_id=m, at=at, method="manual")
            api.svc.db.conn.execute("UPDATE check_ins SET checked_out_at = ? WHERE id = ?",
                                    ("2026-12-21T19:00:00", ci["id"]))
        hm = api.get("/analytics/heatmap?days=7")
        assert hm["peak"] == {"day": "Mon", "hour": 18, "avg_occupancy": 3.0}
        assert len(hm["matrix"]) == 7 and len(hm["matrix"][0]) == 24
        api.get("/analytics/heatmap?days=0", expect=422)


# --------------------------------------------------------------------------- #
# Workouts
# --------------------------------------------------------------------------- #
def test_workouts_and_pr_detection(enrolled):
    api, member_id = enrolled

    def lift(w, reps):
        return api.post("/workouts", {"member_id": member_id, "kind": "lift", "exercise": "Bench Press",
                                      "weight_kg": w, "reps": reps}, expect=201)

    first = lift(100, 5)
    assert first["is_pr"] and first["previous_best_1rm_kg"] is None and first["est_1rm_kg"] == 116.67
    assert not lift(110, 1)["is_pr"]                           # 110 x 1 < estimated 116.7
    pr = lift(105, 5)
    assert pr["is_pr"] and pr["previous_best_1rm_kg"] == 116.67 and pr["exercise"] == "bench press"
    bw = api.post("/workouts", {"member_id": member_id, "kind": "bodyweight", "body_weight_kg": 81.4}, expect=201)
    assert bw["body_weight_kg"] == 81.4 and bw["is_pr"] is False

    assert api.client.post("/workouts", json={"member_id": member_id, "kind": "lift",
                                              "exercise": "squat", "weight_kg": 100}).status_code == 422
    assert api.client.post("/workouts", json={"member_id": 999, "kind": "bodyweight",
                                              "body_weight_kg": 80}).status_code == 404
    api.drain()
    prs = [a for a in api.get(f"/admin/audit?member_id={member_id}") if a["action"] == "workout.pr"]
    assert len(prs) == 1 and prs[0]["details"]["exercise"] == "bench press"


# --------------------------------------------------------------------------- #
# Rate limiting
# --------------------------------------------------------------------------- #
def test_rate_limiting(start_app):
    api = start_app(rate_limit=3, rate_window_seconds=60)
    for i in range(3):
        r = api.client.get("/plans")
        assert r.status_code == 200 and r.headers["X-RateLimit-Remaining"] == str(2 - i)
    blocked = api.client.get("/plans")
    assert blocked.status_code == 429 and blocked.headers["Retry-After"] == "60"
    assert api.client.get("/health").status_code == 200        # exempt
    api.clock.advance(seconds=61)
    assert api.client.get("/plans").status_code == 200


# --------------------------------------------------------------------------- #
# Restart and storage
# --------------------------------------------------------------------------- #
def test_state_survives_restart_without_reprocessing(tmp_path, clock):
    def settings():
        return Settings(data_dir=str(tmp_path / "data"), run_workers=False, run_scheduler=False,
                        fsync=FSYNC_NO, clock=clock, password_cost=2 ** 8)

    app1 = create_app(settings())
    with TestClient(app1) as c:
        h = Harness(c, app1.state.services, clock, SimulatedGateway())
        m = h.member()
        h.enroll(m, h.plan())
        h.check_in(m)
        h.drain()
        before = len(notifications(h, m))

    app2 = create_app(settings())
    with TestClient(app2) as c:
        h = Harness(c, app2.state.services, clock, SimulatedGateway())
        assert [x["id"] for x in h.get("/members")] == [m]
        assert h.get("/analytics/occupancy/live")["occupancy"] == 1      # rebuilt from SQLite at startup
        assert h.drain() == 0                                            # committed offsets: nothing is replayed
        assert len(notifications(h, m)) == before


def test_database_pragmas_and_constraints(api):
    db = api.svc.db
    assert db.conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert db.conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert db.conn.execute("PRAGMA user_version").fetchone()[0] == len(repo.MIGRATIONS)
    member_id = api.member()
    plan_id = api.plan()
    api.enroll(member_id, plan_id)
    import sqlite3
    with pytest.raises(sqlite3.IntegrityError):                       # one current membership, enforced by SQLite itself
        db.conn.execute("INSERT INTO memberships (member_id, plan_id, start_date, end_date, status, created_at) "
                        "VALUES (?, ?, '2026-01-01', '2026-02-01', 'active', 'x')", (member_id, plan_id))
    with pytest.raises(sqlite3.IntegrityError):                       # foreign keys are on
        db.conn.execute("INSERT INTO check_ins (member_id, checked_in_at, method) VALUES (999, 'x', 'qr')")


# --------------------------------------------------------------------------- #
# Auth: passwords, sessions, roles
# --------------------------------------------------------------------------- #
from api.auth import hash_password, verify_password  # noqa: E402


def bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def test_password_hashing():
    h1, h2 = hash_password("correct horse", n=2 ** 8), hash_password("correct horse", n=2 ** 8)
    assert h1.startswith("scrypt$256$8$1$") and h1 != h2              # a fresh salt every time
    assert verify_password("correct horse", h1) and verify_password("correct horse", h2)
    assert not verify_password("correct horsE", h1)
    assert not verify_password("correct horse", h1[:-2] + "AA")       # a tampered digest
    assert not verify_password("x", "md5$abc") and not verify_password("x", "garbage")


@pytest.fixture
def accounts(api):
    """An owner (the harness), a trainer, and two members each with their own login."""
    plan = api.plan()
    alice, bob = api.member("Alice A"), api.member("Bob B")
    for m in (alice, bob):
        api.enroll(m, plan)
    for username, role, member_id in (("coach", "trainer", None), ("alice", "member", alice),
                                      ("bob", "member", bob)):
        api.svc.auth.create_user(username=username, password="password-123", role=role, member_id=member_id)

    def login(username: str) -> str:
        r = api.client.post("/auth/login", json={"username": username, "password": "password-123"},
                            headers={"Authorization": ""})
        assert r.status_code == 200, r.text
        return r.json()["access_token"]

    return api, login, alice, bob


class TestAuth:
    def test_login_and_me(self, accounts):
        api, login, alice, _ = accounts
        r = api.client.post("/auth/login", json={"username": "ALICE", "password": "password-123"})
        assert r.status_code == 200
        body = r.json()
        assert body["token_type"] == "bearer" and body["expires_in"] == 12 * 3600
        assert body["user"] == {"user_id": body["user"]["user_id"], "username": "alice", "role": "member",
                                "member_id": alice, "member_name": "Alice A", "session_expires_in": None}
        me = api.client.get("/auth/me", headers=bearer(body["access_token"])).json()
        assert me["role"] == "member" and me["session_expires_in"] == 12 * 3600
        assert api.svc.kv.get(f"session:{body['access_token'].split('.')[0]}") is None   # only a hash is stored

    def test_bad_credentials_look_the_same(self, accounts):
        api, *_ = accounts
        wrong = api.client.post("/auth/login", json={"username": "alice", "password": "nope-nope"})
        ghost = api.client.post("/auth/login", json={"username": "nobody", "password": "nope-nope"})
        assert wrong.status_code == ghost.status_code == 401
        assert wrong.json() == ghost.json() == {"detail": "invalid username or password"}

    def test_missing_garbled_and_forged_tokens(self, accounts):
        api, login, *_ = accounts
        token = login("alice")
        api.client.cookies.clear()          # the HTTP login also set the session cookie
        no_auth = api.client.get("/auth/me", headers={"Authorization": ""})
        assert no_auth.status_code == 401 and no_auth.headers["WWW-Authenticate"] == "Bearer"
        assert api.client.get("/auth/me", headers=bearer("not-a-token")).status_code == 401
        sid, sig = token.split(".")
        forged = f"{sid}.{'A' if sig[0] != 'A' else 'B'}{sig[1:]}"
        assert api.client.get("/auth/me", headers=bearer(forged)).status_code == 401
        other_sid = f"{'x' * len(sid)}.{sig}"                            # a valid signature, but for another id
        assert api.client.get("/auth/me", headers=bearer(other_sid)).status_code == 401
        assert api.client.get("/auth/me", headers=bearer(token)).status_code == 200

    def test_logout_revokes_immediately(self, accounts):
        api, login, *_ = accounts
        token = login("alice")
        assert api.client.post("/auth/logout", headers=bearer(token)).status_code == 204
        r = api.client.get("/auth/me", headers=bearer(token))
        assert r.status_code == 401 and r.json()["detail"] == "session expired or revoked"
        assert api.client.post("/auth/logout", headers=bearer(token)).status_code == 204   # idempotent

    def test_session_expires(self, accounts):
        api, login, *_ = accounts
        token = login("alice")
        api.clock.advance(hours=11, minutes=59)
        assert api.client.get("/auth/me", headers=bearer(token)).status_code == 200
        api.clock.advance(minutes=2)
        assert api.client.get("/auth/me", headers=bearer(token)).status_code == 401

    def test_disabled_account_loses_existing_sessions(self, accounts):
        api, login, *_ = accounts
        token = login("coach")
        api.svc.db.conn.execute("UPDATE users SET active = 0 WHERE username = 'coach'")
        assert api.client.get("/auth/me", headers=bearer(token)).status_code == 401
        assert api.client.post("/auth/login", json={"username": "coach", "password": "password-123"}).status_code == 401

    def test_repeated_failures_lock_the_username(self, accounts):
        api, *_ = accounts
        for _ in range(10):
            api.client.post("/auth/login", json={"username": "alice", "password": "wrong-guess"})
        locked = api.client.post("/auth/login", json={"username": "alice", "password": "password-123"})
        assert locked.status_code == 429 and "too many failed logins" in locked.json()["detail"]
        api.clock.advance(minutes=16)
        assert api.client.post("/auth/login", json={"username": "alice", "password": "password-123"}).status_code == 200

    def test_member_role_boundaries(self, accounts):
        api, login, alice, bob = accounts
        h = bearer(login("alice"))
        get = lambda url: api.client.get(url, headers=h).status_code             # noqa: E731
        post = lambda url, body: api.client.post(url, json=body, headers=h).status_code  # noqa: E731

        # staff-only
        assert get("/members") == 403
        assert post("/members", {"full_name": "X Y", "email": "x@y.zz"}) == 403
        assert post("/plans", {"name": "Hack", "price_cents": 0, "duration_days": 1}) == 403
        for url in ("/admin/broker", "/admin/audit", "/admin/kv", "/admin/dlq", "/analytics/heatmap",
                    "/analytics/churn", f"/members/{alice}/churn"):
            assert get(url) == 403, url
        assert post("/admin/jobs/daily", {}) == 403
        assert post("/checkin/scan", {"token": "x" * 32}) == 403
        assert post("/memberships/1/freeze", {"days": 1}) == 403

        # their own data: allowed
        assert get("/plans") == 200 and get("/analytics/occupancy/live") == 200
        assert get(f"/members/{alice}") == 200 and get(f"/members/{alice}/overview") == 200
        assert get(f"/members/{alice}/notifications") == 200 and get(f"/members/{alice}/workouts") == 200
        assert post("/checkin/qr", {"member_id": alice}) == 201
        assert post("/workouts", {"member_id": alice, "kind": "bodyweight", "body_weight_kg": 60}) == 201

        # someone else's data: forbidden
        for url in (f"/members/{bob}", f"/members/{bob}/overview", f"/members/{bob}/notifications",
                    f"/members/{bob}/workouts", "/invoices/2"):
            assert get(url) == 403, url
        assert post("/checkin/qr", {"member_id": bob}) == 403
        assert post("/workouts", {"member_id": bob, "kind": "bodyweight", "body_weight_kg": 60}) == 403

    def test_trainer_and_owner_boundaries(self, accounts):
        api, login, alice, _ = accounts
        trainer = bearer(login("coach"))
        assert api.client.get("/admin/broker", headers=trainer).status_code == 200
        assert api.client.get(f"/members/{alice}/workouts", headers=trainer).status_code == 200
        created = api.client.post("/members", json={"full_name": "Carl C", "email": "carl@x.io"}, headers=trainer)
        assert created.status_code == 201
        new_login = {"username": "carl", "password": "password-123", "role": "member",
                     "member_id": created.json()["id"]}
        assert api.client.post("/auth/users", json=new_login, headers=trainer).status_code == 403
        assert api.client.get("/auth/users", headers=trainer).status_code == 403

        # the owner (the harness's default session) can create accounts
        r = api.client.post("/auth/users", json=new_login)
        assert r.status_code == 201 and r.json()["role"] == "member"
        assert api.client.post("/auth/users", json=new_login).status_code == 409
        bad = {**new_login, "username": "carl2", "member_id": None}
        assert api.client.post("/auth/users", json=bad).status_code == 422     # a member login needs a member
        assert login("carl")

    def test_qr_flow_with_real_roles(self, accounts):
        """The member shows a QR code from their phone; the kiosk (a trainer
        login) scans it."""
        api, login, alice, _ = accounts
        member, kiosk = bearer(login("alice")), bearer(login("coach"))
        token = api.client.post("/checkin/qr", json={"member_id": alice}, headers=member).json()["token"]
        scan = api.client.post("/checkin/scan", json={"token": token}, headers=kiosk)
        assert scan.status_code == 200 and scan.json()["member_name"] == "Alice A"
        assert api.client.post("/checkin/scan", json={"token": token}, headers=kiosk).status_code == 410


# --------------------------------------------------------------------------- #
# Cookie sessions, CSRF, demo-mode gate
# --------------------------------------------------------------------------- #
class TestCookieSessions:
    @pytest.fixture
    def browser(self, start_app):
        """A client that behaves like the frontend: no Authorization header,
        session in the cookie jar."""
        api = start_app()
        api.svc.auth.create_user(username="desk", password="password-123", role="trainer", member_id=None)
        api.client.headers.pop("Authorization")
        return api

    def login(self, api):
        r = api.client.post("/auth/login", json={"username": "desk", "password": "password-123"})
        assert r.status_code == 200, r.text
        return r

    def test_login_sets_httponly_samesite_cookie(self, browser):
        r = self.login(browser)
        cookie = r.headers["set-cookie"]
        assert cookie.startswith("ironcore_session=")
        attrs = {a.strip().split("=")[0].lower() for a in cookie.split(";")}
        assert {"httponly", "path", "max-age", "samesite"} <= attrs and "secure" not in attrs
        assert "samesite=lax" in cookie.lower() and "max-age=43200" in cookie.lower()
        assert browser.client.cookies["ironcore_session"] == r.json()["access_token"]   # body copy is for API clients

    def test_cookie_alone_authenticates_reads(self, browser):
        assert browser.client.get("/auth/me").status_code == 401
        self.login(browser)
        me = browser.client.get("/auth/me").json()
        assert me["username"] == "desk" and me["session_expires_in"] > 0
        assert browser.client.get("/plans").status_code == 200

    def test_cookie_writes_need_the_csrf_header(self, browser):
        self.login(browser)
        body = {"full_name": "Csrf Test", "email": "csrf@ironcore.test"}
        r = browser.client.post("/members", json=body)
        assert r.status_code == 403 and "X-IronCore-CSRF" in r.json()["detail"]
        r = browser.client.post("/members", json=body, headers={"X-IronCore-CSRF": "1"})
        assert r.status_code == 201

    def test_bearer_still_works_without_csrf_header(self, browser):
        token = self.login(browser).json()["access_token"]
        browser.client.cookies.clear()
        r = browser.client.post("/members", json={"full_name": "Api Client", "email": "api@ironcore.test"},
                                headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 201

    def test_bearer_takes_precedence_over_cookie(self, browser):
        self.login(browser)                                    # cookie: trainer "desk"
        owner = browser.svc.auth.issue_session(repo.find_user(browser.svc.db, "boss"))["access_token"]
        me = browser.client.get("/auth/me", headers={"Authorization": f"Bearer {owner}"}).json()
        assert me["username"] == "boss"

    def test_logout_clears_cookie_and_revokes_session(self, browser):
        self.login(browser)
        old = browser.client.cookies["ironcore_session"]
        r = browser.client.post("/auth/logout")                # no CSRF header needed to log out
        assert r.status_code == 204
        assert "max-age=0" in r.headers["set-cookie"].lower() or "expires=" in r.headers["set-cookie"].lower()
        assert "ironcore_session" not in browser.client.cookies
        browser.client.cookies.set("ironcore_session", old)    # replaying the old cookie...
        assert browser.client.get("/auth/me").status_code == 401   # ...fails: revoked in the KV store

    def test_secure_flag_when_configured(self, start_app):
        api = start_app(cookie_secure=True)
        api.svc.auth.create_user(username="desk", password="password-123", role="trainer", member_id=None)
        r = api.client.post("/auth/login", json={"username": "desk", "password": "password-123"})
        assert "secure" in {a.strip().lower() for a in r.headers["set-cookie"].split(";")}

    def test_cors_allows_credentials_for_known_origins_only(self, browser):
        ok = browser.client.options("/auth/me", headers={"Origin": "http://localhost:3000",
                                                          "Access-Control-Request-Method": "GET"})
        assert ok.headers["access-control-allow-origin"] == "http://localhost:3000"
        assert ok.headers["access-control-allow-credentials"] == "true"
        bad = browser.client.options("/auth/me", headers={"Origin": "http://evil.test",
                                                           "Access-Control-Request-Method": "POST",
                                                           "Access-Control-Request-Headers": "x-ironcore-csrf"})
        assert "access-control-allow-origin" not in bad.headers


def test_dev_gateway_requires_demo_mode(start_app):
    off = start_app()
    assert off.client.post("/dev/gateway/1", json={"transient_failures": 1, "decline": False}).status_code == 404
    assert off.client.get("/health").json()["demo_mode"] is False
    assert "/dev/gateway/{invoice_id}" not in off.client.get("/openapi.json").json()["paths"]


def test_dev_gateway_in_demo_mode(start_app):
    api = start_app(demo_mode=True)
    m = api.member()
    inv = api.enroll(m, api.plan())["invoice"]["id"]
    r = api.client.post(f"/dev/gateway/{inv}", json={"transient_failures": 2, "decline": True})
    assert r.status_code == 200 and r.json()["scripted"] == ["TimeoutError", "TimeoutError", "PaymentDeclined"]
    assert api.client.get("/health").json()["demo_mode"] is True


def test_cors_headers_reach_rate_limited_responses(start_app):
    api = start_app(rate_limit=1)
    origin = {"Origin": "http://localhost:3000"}
    api.client.get("/plans", headers=origin)
    r = api.client.get("/plans", headers=origin)
    assert r.status_code == 429
    assert r.headers["access-control-allow-origin"] == "http://localhost:3000"


def test_demo_seed(start_app):
    api = start_app(seed_demo=True)
    for username, password, role in (("owner", "ironcore-owner", "owner"), ("trainer", "ironcore-trainer", "trainer"),
                                     ("member", "ironcore-member", "member")):
        r = api.client.post("/auth/login", json={"username": username, "password": password})
        assert r.status_code == 200 and r.json()["user"]["role"] == role
    member = r.json()["user"]
    assert member["member_name"] == "Demo Member"
    churn = api.get("/analytics/churn")
    assert len(churn) >= 15 and {"low", "high"} <= {c["level"] for c in churn}
    assert churn[0]["score"] >= churn[-1]["score"]
    assert api.get("/analytics/heatmap")["peak"]["hour"] in (6, 7, 8, 17, 18, 19, 20)
    assert api.get(f"/members/{member['member_id']}/workouts")["personal_bests"]
    assert api.svc.run_daily_jobs()["expiring_published"] >= 1
    assert api.svc.auth and repo.count_users(api.svc.db) == 4                   # 3 demo + the harness owner


# --------------------------------------------------------------------------- #
# Deployment: CORS origins
# --------------------------------------------------------------------------- #
def test_cors_origins_from_env(monkeypatch):
    from api.services import DEFAULT_CORS_ORIGINS, parse_origins
    assert "https://ironcore-gym-os-rho.vercel.app" in DEFAULT_CORS_ORIGINS
    assert parse_origins(" https://a.example/, http://localhost:3000 ,,") == ("https://a.example", "http://localhost:3000")
    monkeypatch.setenv("IRONCORE_CORS_ORIGINS", "https://a.example, https://b.example/")
    assert Settings.from_env().cors_origins == ("https://a.example", "https://b.example")
    monkeypatch.delenv("IRONCORE_CORS_ORIGINS")
    assert Settings.from_env().cors_origins == DEFAULT_CORS_ORIGINS


def test_cors_allows_the_deployed_frontend_with_credentials(api):
    vercel = "https://ironcore-gym-os-rho.vercel.app"
    pre = api.client.options("/auth/login", headers={
        "Origin": vercel, "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "content-type,x-ironcore-csrf"})
    assert pre.status_code == 200
    assert pre.headers["access-control-allow-origin"] == vercel
    assert pre.headers["access-control-allow-credentials"] == "true"
    r = api.client.get("/health", headers={"Origin": vercel})
    assert r.headers["access-control-allow-origin"] == vercel
    other = api.client.get("/health", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in other.headers
