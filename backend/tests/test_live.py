"""Live events: the LiveHub (unit level, deterministic) and GET /events/stream
(end to end, over a real uvicorn server and socket)."""
from __future__ import annotations

import asyncio
import http.client
import json
import threading
import time
from datetime import datetime, timedelta

import httpx
import pytest
import uvicorn

from api.auth import Principal
from api.main import create_app
from api.services import GymServices, Settings, SimulatedGateway
from db import database as repo
from engine.event_broker import RetryPolicy
from engine.kv_server import FSYNC_NO, KVServer, KVStore

START = datetime(2026, 12, 23, 9, 0, 0)
OWNER = Principal(1, "boss", "owner", None)


class Clock:
    def __init__(self) -> None:
        self.t = START

    def __call__(self) -> datetime:
        return self.t

    def advance(self, **kw) -> None:
        self.t += timedelta(**kw)


# --------------------------------------------------------------------------- #
# Hub unit tests: services without HTTP, workers off, fake clock
# --------------------------------------------------------------------------- #
@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def svc(tmp_path, clock):
    s = GymServices(Settings(data_dir=str(tmp_path / "data"), run_workers=False, run_scheduler=False,
                             fsync=FSYNC_NO, clock=clock, gateway=SimulatedGateway(), password_cost=2 ** 8,
                             billing_retry=RetryPolicy(max_retries=2, base_delay=30, factor=2, max_delay=600)))
    yield s
    s.close()


@pytest.fixture
def loop():
    lp = asyncio.new_event_loop()
    yield lp
    lp.close()


def drain_events(loop, sub) -> list:
    """Everything pushed so far (pushes are queued on the loop, then pulled)."""
    return loop.run_until_complete(sub.get(timeout=0))


def drain_broker(svc, clock) -> None:
    while True:
        r = svc.broker.run_until_idle()
        if r.next_retry_in is None:
            return
        clock.advance(seconds=r.next_retry_in)


def enrolled_member(svc, name: str) -> int:
    m = svc.create_member(full_name=name, email=f"{name.split()[0].lower()}@ironcore.test", phone=None, joined_on=None)
    plans = repo.list_plans(svc.db)
    plan = plans[0] if plans else svc.create_plan(name="Gold", price_cents=499_900, duration_days=30, max_freeze_days=14)
    svc.create_membership(member_id=m["id"], plan_id=plan["id"], start_date=None)
    return m["id"]


def types(events) -> list[str]:
    return [e.type for e in events]


def test_checkin_reaches_staff_and_that_member_only(svc, loop):
    alice, bob = enrolled_member(svc, "Alice A"), enrolled_member(svc, "Bob B")
    staff, _ = svc.live.subscribe(OWNER, loop)
    as_alice, _ = svc.live.subscribe(Principal(2, "alice", "member", alice), loop)
    as_bob, _ = svc.live.subscribe(Principal(3, "bob", "member", bob), loop)
    svc.live.pump()                                  # the boot-time occupancy reconcile
    for sub in (staff, as_alice, as_bob):
        drain_events(loop, sub)

    svc.scan(svc.issue_qr(alice)["token"])
    svc.live.pump()

    got = drain_events(loop, staff)
    assert types(got)[:2] == ["checkin", "occupancy"]
    assert got[0].data["member_name"] == "Alice A" and got[1].data["occupancy"] == 1
    assert types(drain_events(loop, as_alice))[:2] == ["checkin", "occupancy"]
    assert types(drain_events(loop, as_bob)) == ["occupancy"]          # Bob sees the count, not Alice


def test_checkout_and_reconcile_publish_occupancy(svc, loop, clock):
    alice = enrolled_member(svc, "Alice A")
    staff, _ = svc.live.subscribe(OWNER, loop)
    svc.live.pump()
    drain_events(loop, staff)
    svc.scan(svc.issue_qr(alice)["token"])
    svc.checkout(alice)
    svc.live.pump()
    got = [e for e in drain_events(loop, staff) if e.type in ("checkin", "checkout", "occupancy")]
    assert [(e.type, e.data.get("occupancy")) for e in got] == [
        ("checkin", None), ("occupancy", 1), ("checkout", None), ("occupancy", 0)]

    # Drift: someone walked out without checking out and the counter is wrong.
    svc.kv.set("floor:occupancy", 7)
    svc.reconcile_occupancy()
    svc.live.pump()
    assert [e.data["occupancy"] for e in drain_events(loop, staff) if e.type == "occupancy"] == [0]
    svc.reconcile_occupancy()                       # no change: no event
    svc.live.pump()
    assert not [e for e in drain_events(loop, staff) if e.type == "occupancy"]


def test_billing_retry_transitions_and_dlq_alert(svc, loop, clock):
    alice = enrolled_member(svc, "Alice A")
    inv = repo.list_invoices(svc.db, alice)[0]
    staff, _ = svc.live.subscribe(OWNER, loop)
    member, _ = svc.live.subscribe(Principal(2, "alice", "member", alice), loop)

    # Two timeouts, then the charge goes through.
    svc.script_gateway(inv["id"], transient_failures=2, decline=False)
    svc.report_payment_failure(inv["id"], reason="card expired")
    drain_broker(svc, clock)
    billing = [e.data for e in drain_events(loop, staff) if e.type == "billing"]
    assert [(b["state"], b["attempt"]) for b in billing] == [("retrying", 1), ("retrying", 2), ("settled", 3)]
    assert billing[0]["retry_in"] == 30 and billing[1]["retry_in"] == 60
    assert "TimeoutError" in billing[0]["error"]
    assert [e.data["state"] for e in drain_events(loop, member) if e.type == "billing"] == \
        ["retrying", "retrying", "settled"]          # the member sees their own invoice

    # A decline is permanent: straight to the DLQ, and staff get an alert.
    bob = enrolled_member(svc, "Bob B")
    inv2 = repo.list_invoices(svc.db, bob)[0]
    svc.script_gateway(inv2["id"], transient_failures=0, decline=True)
    svc.report_payment_failure(inv2["id"], reason="card stolen")
    drain_broker(svc, clock)
    svc.live.pump()
    got = drain_events(loop, staff)
    assert [e.data["state"] for e in got if e.type == "billing"] == ["dead_lettered"]
    dlq = [e.data for e in got if e.type == "dlq"]
    assert len(dlq) == 1 and dlq[0]["topic"] == "payment.failed.dlq"
    assert dlq[0]["headers"]["dlq.error_type"] == "PermanentError"
    assert not [e for e in drain_events(loop, member) if e.type in ("dlq",) or
                (e.type == "billing" and e.data["member_id"] != alice)]


def test_audit_event_after_row_is_written(svc, loop, clock):
    staff, _ = svc.live.subscribe(OWNER, loop)
    enrolled_member(svc, "Alice A")
    drain_broker(svc, clock)
    actions = [e.data["action"] for e in drain_events(loop, staff) if e.type == "audit"]
    assert actions[:2] == ["member.created", "plan.created"]
    assert len(repo.list_audit(svc.db, limit=100)) == len(actions)   # every event matches a stored row


def test_resume_with_last_event_id(svc, loop):
    alice = enrolled_member(svc, "Alice A")
    first, _ = svc.live.subscribe(OWNER, loop)
    svc.scan(svc.issue_qr(alice)["token"])
    svc.live.pump()
    seen = [e for e in drain_events(loop, first) if e.id]   # like a browser: id-less events keep the old id
    last_id = seen[-1].id
    svc.live.unsubscribe(first)

    svc.checkout(alice)                      # happens while the client is away
    svc.live.pump()

    again, resync = svc.live.subscribe(OWNER, loop, last_event_id=last_id)
    replayed = [e for e in drain_events(loop, again) if e.type != "stats"]
    assert not resync
    assert types(replayed) == ["checkout", "occupancy"]
    assert replayed[0].seq == seen[-1].seq + 1                      # no gap, no duplicate

    _, resync = svc.live.subscribe(OWNER, loop, last_event_id="deadbeef-3")       # another process run
    assert resync
    _, resync = svc.live.subscribe(OWNER, loop, last_event_id=f"{svc.live.boot}-999999")
    assert resync
    _, resync = svc.live.subscribe(OWNER, loop, last_event_id="garbage")
    assert resync


def test_resync_when_buffer_overrun(svc, loop):
    hub = svc.live
    hub._ring = type(hub._ring)(maxlen=3)
    first = hub.publish("audit", {"action": "a"})
    for i in range(5):
        hub.publish("audit", {"action": str(i)})
    _, resync = hub.subscribe(OWNER, loop, last_event_id=first.id)
    assert resync                             # events after `first` were dropped from the ring


def test_stats_sent_on_change_only_and_to_staff_only(svc, loop):
    hub = svc.live
    hub.stats_interval = 0
    staff, _ = hub.subscribe(OWNER, loop)
    alice = enrolled_member(svc, "Alice A")
    member, _ = hub.subscribe(Principal(2, "alice", "member", alice), loop)
    hub.pump()
    stats = [e for e in drain_events(loop, staff) if e.type == "stats"]
    assert len(stats) == 1 and stats[0].id is None
    assert {"broker", "kv"} <= stats[0].data.keys() and stats[0].data["kv"]["mode"] == "embedded"
    hub.pump()
    assert not [e for e in drain_events(loop, staff) if e.type == "stats"]       # unchanged: not resent
    assert not [e for e in drain_events(loop, member) if e.type == "stats"]

    late, _ = hub.subscribe(OWNER, loop)      # a new staff stream gets the latest snapshot at once
    assert types(drain_events(loop, late)) == ["stats"]


def test_slow_subscriber_is_cut_off(svc, loop):
    hub = svc.live
    sub, _ = hub.subscribe(OWNER, loop)
    sub.max_pending = 5
    for i in range(10):
        hub.publish("audit", {"action": str(i)})
    assert sub.overflowed and len(sub.pending) == 5
    hub.unsubscribe(sub)
    assert hub.stats["dropped_slow"] == 1 and hub.subscriber_count == 0


def test_listener_failure_cannot_break_delivery(svc, clock):
    def bad(_event):
        raise RuntimeError("listener bug")
    svc.broker.add_listener(bad)
    enrolled_member(svc, "Alice A")
    drain_broker(svc, clock)
    assert svc.broker.lag("auditor", "audit.log") == 0


# --------------------------------------------------------------------------- #
# End to end: real uvicorn, real sockets, worker threads on
# --------------------------------------------------------------------------- #
class LiveServer:
    def __init__(self, tmp_path, kv_url=None) -> None:
        self.gateway = SimulatedGateway()
        settings = Settings(
            data_dir=str(tmp_path / "data"), run_workers=True, run_scheduler=False, fsync=FSYNC_NO,
            gateway=self.gateway, rate_limit=100_000, password_cost=2 ** 8,
            billing_retry=RetryPolicy(max_retries=3, base_delay=0.1, factor=2, max_delay=1),
            live_heartbeat_seconds=0.3, live_stats_interval_seconds=0.2, kv_url=kv_url, demo_mode=True)
        self.app = create_app(settings)
        self.server = uvicorn.Server(uvicorn.Config(self.app, host="127.0.0.1", port=0, log_level="warning",
                                                    timeout_graceful_shutdown=1, lifespan="on"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        deadline = time.monotonic() + 10
        while not self.server.started:
            assert time.monotonic() < deadline, "uvicorn did not start"
            time.sleep(0.02)
        self.port = self.server.servers[0].sockets[0].getsockname()[1]
        self.svc: GymServices = self.app.state.services

    def token(self, username: str, role: str, member_id: int | None = None) -> str:
        user = repo.find_user(self.svc.db, username)
        if user is None:
            self.svc.auth.create_user(username=username, password="password-123", role=role, member_id=member_id)
            user = repo.find_user(self.svc.db, username)
        return self.svc.auth.issue_session(user)["access_token"]

    def http(self, token: str) -> httpx.Client:
        return httpx.Client(base_url=f"http://127.0.0.1:{self.port}",
                            headers={"Authorization": f"Bearer {token}"}, timeout=5)

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=10)


class SSEReader:
    """A minimal SSE client over http.client: parses `id:`, `event:`,
    `data:`, comments and the blank line that ends a message."""

    def __init__(self, port: int, token: str | None, last_event_id: str | None = None,
                 cookie: str | None = None) -> None:
        self.conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        headers = {"Accept": "text/event-stream"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if cookie:
            headers["Cookie"] = cookie
        if last_event_id:
            headers["Last-Event-ID"] = last_event_id
        self.conn.request("GET", "/events/stream", headers=headers)
        self.resp = self.conn.getresponse()
        self.status = self.resp.status
        self.headers = dict(self.resp.getheaders())
        self.comments = 0
        self.retry_ms = None

    def next(self) -> dict | None:
        """The next message ({"comment": text} for a comment line), or None
        when the server closed the stream."""
        msg: dict = {}
        while True:
            raw = self.resp.readline()
            if not raw:
                return None
            line = raw.decode("utf-8").rstrip("\r\n")
            if line == "":
                if "event" in msg or "data" in msg:
                    msg["data"] = json.loads(msg["data"]) if "data" in msg else None
                    return msg
                continue
            if line.startswith(":"):
                self.comments += 1
                return {"comment": line[1:].strip()}
            field, _, value = line.partition(":")
            value = value[1:] if value.startswith(" ") else value
            if field == "retry":
                self.retry_ms = int(value)
            elif field in ("id", "event", "data"):
                msg[field] = value

    def until(self, event_type: str, timeout: float = 5.0, where=lambda d: True) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            m = self.next()
            assert m is not None, f"stream closed while waiting for {event_type}"
            if m.get("event") == event_type and where(m["data"]):
                return m
        raise AssertionError(f"no {event_type} event within {timeout}s")

    def close(self) -> None:
        self.conn.close()


@pytest.fixture(params=["embedded", "remote"])
def live(request, tmp_path):
    kv_server = store = None
    url = None
    if request.param == "remote":
        store = KVStore(str(tmp_path / "kvd.wal"), fsync=FSYNC_NO, background=True)
        kv_server = KVServer(store, "127.0.0.1", 0)
        host, port = kv_server.start()
        url = f"kv://{host}:{port}"
    srv = LiveServer(tmp_path, kv_url=url)
    yield srv
    srv.stop()
    if kv_server is not None:
        kv_server.stop()
        store.close()


def setup_member(live: LiveServer, owner: httpx.Client, name: str) -> int:
    mid = owner.post("/members", json={"full_name": name, "email": f"{name.split()[0].lower()}@x.test"}).json()["id"]
    plans = owner.get("/plans").json()
    plan_id = plans[0]["id"] if plans else owner.post("/plans", json={
        "name": "Gold", "price_cents": 499_900, "duration_days": 30, "max_freeze_days": 14}).json()["id"]
    assert owner.post("/memberships", json={"member_id": mid, "plan_id": plan_id}).status_code == 201
    return mid


def test_stream_end_to_end(live):
    owner_token = live.token("boss", "owner")
    owner = live.http(owner_token)
    alice = setup_member(live, owner, "Alice A")
    bob = setup_member(live, owner, "Bob B")
    bob_token = live.token("bob", "member", member_id=bob)

    staff = SSEReader(live.port, owner_token)
    member = SSEReader(live.port, bob_token)
    try:
        assert staff.status == 200 and staff.headers["content-type"].startswith("text/event-stream")
        assert staff.headers["cache-control"].startswith("no-cache")
        hello = staff.next()
        assert hello["event"] == "hello" and hello["data"]["role"] == "owner" and not hello["data"]["resync"]
        assert staff.retry_ms == 3000
        assert member.next()["event"] == "hello"

        # Check-in through the API -> staff see who, Bob only sees the count.
        qr = owner.post("/checkin/qr", json={"member_id": alice}).json()["token"]
        assert owner.post("/checkin/scan", json={"token": qr}).status_code == 200
        ev = staff.until("checkin")
        assert ev["data"]["member_name"] == "Alice A" and ev["id"].startswith(live.svc.live.boot)
        assert staff.until("occupancy")["data"]["occupancy"] == 1
        assert member.until("occupancy")["data"]["occupancy"] == 1

        # Billing retries live: one gateway timeout, then the charge succeeds.
        inv = owner.get(f"/members/{alice}/overview").json()["invoices"][0]["id"]
        owner.post(f"/dev/gateway/{inv}", json={"transient_failures": 1, "decline": False})
        owner.post(f"/invoices/{inv}/payment-failed", json={"reason": "insufficient funds"})
        assert staff.until("billing")["data"]["state"] == "retrying"
        assert staff.until("billing")["data"]["state"] == "settled"

        # Stats snapshots flow while staff watch, and heartbeats keep the line open.
        stats = staff.until("stats")["data"]
        assert stats["kv"]["mode"] == ("remote" if live.svc.settings.kv_url else "embedded")
        deadline = time.monotonic() + 3
        while staff.comments == 0 and time.monotonic() < deadline:
            staff.next()                                  # stats keep flowing; comments are counted
        assert staff.comments >= 1

        # Bob never saw Alice's check-in or billing.
        seen = []
        deadline = time.monotonic() + 1.0                 # keep-alives arrive every 0.3 s
        while time.monotonic() < deadline:
            m = member.next()
            assert m is not None
            seen.append(m.get("event"))
        assert member.comments >= 1                       # members get heartbeats too
        assert "checkin" not in seen and "billing" not in seen and "stats" not in seen
    finally:
        staff.close()
        member.close()


def test_stream_requires_auth_and_ends_on_logout(live):
    r = httpx.get(f"http://127.0.0.1:{live.port}/events/stream", timeout=5)
    assert r.status_code == 401

    token = live.token("boss", "owner")
    stream = SSEReader(live.port, token)
    try:
        assert stream.next()["event"] == "hello"
        assert live.http(token).post("/auth/logout").status_code == 204
        assert stream.until("session_expired", timeout=3)
        assert stream.next() is None                     # and the server closed the stream
    finally:
        stream.close()


def test_stream_resumes_after_disconnect(live):
    token = live.token("boss", "owner")
    owner = live.http(token)
    alice = setup_member(live, owner, "Alice A")

    first = SSEReader(live.port, token)
    first.next()
    qr = owner.post("/checkin/qr", json={"member_id": alice}).json()["token"]
    owner.post("/checkin/scan", json={"token": qr})
    last_id = first.until("occupancy")["id"]
    first.close()

    owner.post("/checkin/checkout", json={"member_id": alice})     # while disconnected

    second = SSEReader(live.port, token, last_event_id=last_id)
    try:
        assert second.next()["data"]["resync"] is False
        ev = second.until("checkout", timeout=3)
        assert int(ev["id"].split("-")[1]) > int(last_id.split("-")[1])
        assert second.until("occupancy")["data"]["occupancy"] == 0
    finally:
        second.close()
    deadline = time.monotonic() + 3
    while live.svc.live.subscriber_count and time.monotonic() < deadline:
        time.sleep(0.05)
    assert live.svc.live.subscriber_count == 0          # closed sockets are unsubscribed


def test_stream_with_cookie_session_like_a_browser(live):
    """The frontend has no token to send: the HttpOnly cookie from /auth/login
    authenticates the stream, and logging out ends it."""
    live.token("boss", "owner")                                    # creates the account
    with httpx.Client(base_url=f"http://127.0.0.1:{live.port}", timeout=5) as browser:
        r = browser.post("/auth/login", json={"username": "boss", "password": "password-123"})
        assert r.status_code == 200 and "httponly" in r.headers["set-cookie"].lower()
        cookie = f"ironcore_session={browser.cookies['ironcore_session']}"
        stream = SSEReader(live.port, None, cookie=cookie)
        try:
            assert stream.status == 200
            assert stream.next()["data"]["role"] == "owner"
            assert browser.post("/auth/logout").status_code == 204    # revokes + clears the cookie
            assert stream.until("session_expired", timeout=3)
        finally:
            stream.close()
    assert SSEReader(live.port, None, cookie=cookie).status == 401  # the old cookie is dead
