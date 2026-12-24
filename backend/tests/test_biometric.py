"""Biometric access: engine rules (stdlib only) and the HTTP integration.

The engine tests need nothing but the standard library. The integration
tests reuse the harness from test_api.py, so they run against both the
embedded KVStore and a kv_server daemon over TCP.
"""
from __future__ import annotations

import sqlite3
import threading
import time
from datetime import date, datetime, timedelta

import pytest

from engine.biometric import (BiometricGate, DeviceAuthError, GateDecision, HeartbeatMonitor, Reason,
                              hash_secret, membership_verdict, new_device_secret, normalize_pin,
                              normalize_template_hash, template_digest, template_hash_of, verify_secret)
from engine.kv_server import FSYNC_NO, KVStore

try:
    from test_api import Harness, api, clock, enrolled, kv_url, sign_in, start_app   # noqa: F401 (fixtures)
    from db import database as repo
    HAVE_API = True
except ImportError:          # FastAPI not installed: the engine tests still run
    HAVE_API = False

needs_api = pytest.mark.skipif(not HAVE_API, reason="FastAPI not installed (stdlib-only run)")

TODAY = date(2026, 12, 23)
ACTIVE = {"status": "active", "start_date": "2026-12-01", "end_date": "2027-01-30"}


# --------------------------------------------------------------------------- #
# Engine: identifiers and credentials
# --------------------------------------------------------------------------- #
def test_device_secret_is_random_and_only_its_hash_verifies():
    a, b = new_device_secret(), new_device_secret()
    assert a != b and a.startswith("dvs_") and len(a) > 40
    stored = hash_secret(a)
    assert len(stored) == 64 and a not in stored
    assert verify_secret(a, stored)
    assert not verify_secret(b, stored)
    assert not verify_secret("", stored)


def test_template_hash_must_be_a_sha256_hex_digest():
    h = template_hash_of(b"minutiae")
    assert normalize_template_hash(h.upper()) == h
    assert normalize_template_hash(f"  {h} ") == h
    for bad in ["", "abc", h[:-1], h + "0", "g" * 64,
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="]:
        with pytest.raises(ValueError):
            normalize_template_hash(bad)


def test_stored_digest_is_not_what_the_device_sends():
    h = template_hash_of(b"minutiae")
    d = template_digest(h)
    assert d != h and len(d) == 64
    assert template_digest(h.upper()) == d            # deterministic, case-insensitive
    assert template_digest(template_hash_of(b"other")) != d


@pytest.mark.parametrize("pin, ok", [("1", True), ("1001", True), ("123456789", True),
                                     ("", False), ("1234567890", False), ("12a", False), ("-1", False)])
def test_pin_format(pin, ok):
    if ok:
        assert normalize_pin(pin) == pin
    else:
        with pytest.raises(ValueError):
            normalize_pin(pin)


@pytest.mark.parametrize("ms, reason", [
    (None, Reason.NO_MEMBERSHIP),
    ({**ACTIVE, "status": "cancelled"}, Reason.NO_MEMBERSHIP),
    ({**ACTIVE, "status": "frozen"}, Reason.FROZEN),
    ({**ACTIVE, "status": "expired"}, Reason.EXPIRED),
    ({**ACTIVE, "end_date": "2026-12-22"}, Reason.EXPIRED),        # the daily job has not run yet
    ({**ACTIVE, "start_date": "2026-12-24"}, Reason.NOT_STARTED),
    ({**ACTIVE, "end_date": "2026-12-23"}, None),                  # the last day still counts
    (ACTIVE, None),
])
def test_membership_verdict(ms, reason):
    assert membership_verdict(ms, TODAY) == reason


# --------------------------------------------------------------------------- #
# Engine: the gate, with a fake directory and a real KVStore
# --------------------------------------------------------------------------- #
class FakeDirectory:
    def __init__(self) -> None:
        self.secret = new_device_secret()
        self.devices = {
            1: {"id": 1, "kind": "biometric", "status": "active", "secret_hash": hash_secret(self.secret)},
            2: {"id": 2, "kind": "turnstile", "status": "active", "secret_hash": hash_secret(self.secret)},
            3: {"id": 3, "kind": "biometric", "status": "disabled", "secret_hash": hash_secret(self.secret)},
        }
        self.enrollments: dict[str, dict] = {}
        self.memberships: dict[int, dict] = {}
        self.scans: list[tuple[int, GateDecision]] = []

    def enroll(self, member_id: int, pin: str, raw: bytes, name: str = "Asha K") -> str:
        h = template_hash_of(raw)
        self.enrollments[pin] = {"member_id": member_id, "member_name": name, "device_user_pin": pin,
                                 "template_hash": template_digest(h)}
        self.memberships.setdefault(member_id, dict(ACTIVE))
        return h

    def device(self, device_id):
        return self.devices.get(device_id)

    def enrollment_by_pin(self, pin):
        return self.enrollments.get(pin)

    def enrollment_by_digest(self, digest):
        return next((e for e in self.enrollments.values() if e["template_hash"] == digest), None)

    def membership(self, member_id):
        return self.memberships.get(member_id)

    def record_scan(self, device_id, decision):
        self.scans.append((device_id, decision))


class Rig:
    def __init__(self, tmp_path, admit_delay: float = 0.0) -> None:
        self.t = 1_800_000_000.0
        self.kv = KVStore(str(tmp_path / "kv.wal"), fsync=FSYNC_NO, clock=lambda: self.t, background=False)
        self.dir = FakeDirectory()
        self.admitted: list[int] = []
        self.fail_next = False
        self.admit_delay = admit_delay
        self.gate = BiometricGate(self.dir, self.kv, admit=self.admit, today=lambda: TODAY,
                                  gate_open_ms=3000, dedupe_window_ms=4000)

    def admit(self, member_id, device):
        if self.admit_delay:
            time.sleep(self.admit_delay)
        if self.fail_next:
            self.fail_next = False
            raise RuntimeError("database is locked")
        self.admitted.append(member_id)
        return {"check_in_id": len(self.admitted), "occupancy": len(set(self.admitted))}

    def scan(self, device_id: int = 1, **kw) -> GateDecision:
        return self.gate.scan(device_id, self.dir.secret, **kw)


@pytest.fixture
def rig(tmp_path):
    r = Rig(tmp_path)
    yield r
    r.kv.close()


def test_valid_scan_by_template_and_by_pin(rig):
    h = rig.dir.enroll(7, "1001", b"thumb")
    d = rig.scan(template_hash=h)
    assert (d.allow, d.reason, d.gate_open_ms, d.member_id, d.member_name) == (True, "granted", 3000, 7, "Asha K")
    assert d.check_in_id == 1 and d.occupancy == 1

    rig.t += 10
    d = rig.scan(device_user_pin="1001")
    assert d.allow and d.reason == Reason.GRANTED
    assert rig.admitted == [7, 7]


def test_unknown_fingerprint_is_denied_and_counted(rig):
    rig.dir.enroll(7, "1001", b"thumb")
    for kw in ({"template_hash": template_hash_of(b"a stranger")}, {"device_user_pin": "4242"}):
        d = rig.scan(**kw)
        assert (d.allow, d.gate_open_ms, d.reason, d.member_id) == (False, 0, Reason.UNKNOWN_FINGERPRINT, None)
    assert rig.admitted == []
    assert [s[1].reason for s in rig.dir.scans] == [Reason.UNKNOWN_FINGERPRINT] * 2


def test_pin_and_template_of_different_fingers_are_denied(rig):
    rig.dir.enroll(7, "1001", b"thumb")
    other = rig.dir.enroll(8, "1002", b"index", name="Ravi S")
    d = rig.scan(device_user_pin="1001", template_hash=other)
    assert not d.allow and d.reason == Reason.UNKNOWN_FINGERPRINT


def test_wrong_secret_and_unknown_device_raise_the_same_error(rig):
    rig.dir.enroll(7, "1001", b"thumb")
    with pytest.raises(DeviceAuthError) as wrong:
        rig.gate.scan(1, "dvs_wrong", device_user_pin="1001")
    with pytest.raises(DeviceAuthError) as unknown:
        rig.gate.scan(99, rig.dir.secret, device_user_pin="1001")
    assert str(wrong.value) == str(unknown.value)
    assert rig.dir.scans == [] and rig.admitted == []     # not counted on any device


def test_device_must_be_an_active_reader(rig):
    rig.dir.enroll(7, "1001", b"thumb")
    assert rig.scan(2, device_user_pin="1001").reason == Reason.NOT_A_READER
    assert rig.scan(3, device_user_pin="1001").reason == Reason.DEVICE_DISABLED
    assert rig.admitted == []


@pytest.mark.parametrize("change, reason", [
    ({"status": "frozen"}, Reason.FROZEN),
    ({"status": "expired"}, Reason.EXPIRED),
    ({"end_date": "2026-12-01", "start_date": "2026-11-01"}, Reason.EXPIRED),
])
def test_frozen_or_expired_membership_is_denied(rig, change, reason):
    rig.dir.enroll(7, "1001", b"thumb")
    rig.dir.memberships[7].update(change)
    d = rig.scan(device_user_pin="1001")
    assert (d.allow, d.reason, d.member_id, d.member_name) == (False, reason, 7, "Asha K")
    assert rig.admitted == []


def test_double_tap_counts_once_until_the_window_ends(rig):
    h = rig.dir.enroll(7, "1001", b"thumb")
    first = rig.scan(template_hash=h)
    rig.t += 1.5
    second = rig.scan(device_user_pin="1001")            # same finger, the other identifier
    assert first.reason == Reason.GRANTED and first.check_in_id == 1
    assert second.allow and second.reason == Reason.DUPLICATE_TAP and second.deduplicated
    assert second.check_in_id is None and rig.admitted == [7]

    rig.t += 3                                           # 4.5 s after the first tap: a new visit
    assert rig.scan(template_hash=h).reason == Reason.GRANTED
    assert rig.admitted == [7, 7]


def test_dedupe_is_per_member(rig):
    a = rig.dir.enroll(7, "1001", b"thumb")
    b = rig.dir.enroll(8, "1002", b"index", name="Ravi S")
    assert rig.scan(template_hash=a).reason == Reason.GRANTED
    assert rig.scan(template_hash=b).reason == Reason.GRANTED
    assert rig.admitted == [7, 8]


def test_simultaneous_taps_admit_once(tmp_path):
    rig = Rig(tmp_path, admit_delay=0.05)
    try:
        h = rig.dir.enroll(7, "1001", b"thumb")
        results: list[GateDecision] = []
        threads = [threading.Thread(target=lambda: results.append(rig.scan(template_hash=h))) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert sorted(r.reason for r in results) == [Reason.DUPLICATE_TAP] * 5 + [Reason.GRANTED]
        assert rig.admitted == [7]
    finally:
        rig.kv.close()


def test_failed_admission_does_not_swallow_the_next_tap(rig):
    h = rig.dir.enroll(7, "1001", b"thumb")
    rig.fail_next = True
    with pytest.raises(RuntimeError):
        rig.scan(template_hash=h)
    assert rig.scan(template_hash=h).reason == Reason.GRANTED     # not a "duplicate"
    assert rig.admitted == [7]


def test_scan_needs_an_identifier(rig):
    with pytest.raises(ValueError):
        rig.scan()
    with pytest.raises(ValueError):
        rig.scan(template_hash="not-a-hash")


# --------------------------------------------------------------------------- #
# Engine: heartbeat liveness
# --------------------------------------------------------------------------- #
def test_heartbeat_ttl_marks_devices_offline_by_itself(rig):
    mon = HeartbeatMonitor(rig.kv, ttl_seconds=30)
    assert not mon.is_online(1)
    assert mon.sweep([1, 2]) == []                       # never seen online: nothing to report
    assert mon.beat(1, "2026-12-23T09:00:00") is True     # came online
    assert mon.beat(1, "2026-12-23T09:00:10") is False    # still online: no transition
    assert mon.is_online(1) and mon.last_beat(1) == "2026-12-23T09:00:10"
    assert mon.expires_in(1) == 30

    rig.t += 29
    assert mon.sweep([1, 2]) == []
    rig.t += 2                                           # 31 s without a heartbeat
    assert not mon.is_online(1) and mon.last_beat(1) is None
    assert mon.sweep([1, 2]) == [(1, False)]
    assert mon.sweep([1, 2]) == []                       # reported once
    assert mon.beat(1, "2026-12-23T09:01:00") is True     # and back


def test_two_monitors_on_one_store_report_each_transition_once(rig):
    """Two API processes sharing a kv_server: only one announces a change."""
    a, b = HeartbeatMonitor(rig.kv, ttl_seconds=5), HeartbeatMonitor(rig.kv, ttl_seconds=5)
    assert a.beat(1, "t0") is True
    assert b.beat(1, "t1") is False
    rig.t += 6
    assert a.sweep([1]) == [(1, False)]
    assert b.sweep([1]) == []


def test_ttl_must_be_positive(rig):
    with pytest.raises(ValueError):
        HeartbeatMonitor(rig.kv, ttl_seconds=0)


# --------------------------------------------------------------------------- #
# Integration: HTTP + SQLite + KV + broker
# --------------------------------------------------------------------------- #
FINGER = template_hash_of(b"asha right thumb")


class Hw:
    """A registered biometric terminal on top of a test app."""

    def __init__(self, api: "Harness", kind: str = "biometric", name: str = "Front Desk") -> None:
        self.api = api
        reg = api.post("/devices/register", {"name": name, "branch": "Main", "kind": kind}, expect=201)
        self.id, self.secret = reg["device"]["id"], reg["secret"]

    def beat(self, expect: int = 200):
        return self.api.post("/devices/heartbeat", {"device_id": self.id, "secret": self.secret}, expect=expect)

    def scan(self, expect: int = 200, **kw):
        return self.api.post("/checkin/biometric", {"device_id": self.id, "secret": self.secret, **kw},
                             expect=expect)

    def view(self) -> dict:
        return next(d for d in self.api.get("/devices") if d["id"] == self.id)


def enroll_finger(api: "Harness", member_id: int, finger: str = "Right Thumb", template: str = FINGER,
                  expect: int = 201, **kw):
    return api.post("/biometric/enrollments", {"member_id": member_id, "finger_label": finger,
                                               "template_hash": template, **kw}, expect=expect)


@pytest.fixture
def scanner(api):
    member_id = api.member("Asha K")
    api.enroll(member_id, api.plan())
    enrollment = enroll_finger(api, member_id)
    return api, Hw(api), member_id, enrollment


@needs_api
def test_register_device_is_owner_only_and_the_secret_is_shown_once(api):
    reg = api.post("/devices/register", {"name": "Front Desk", "kind": "biometric"}, expect=201)
    assert reg["secret"].startswith("dvs_")
    assert reg["device"]["branch"] == "Main" and reg["device"]["online"] is False
    row = api.svc.db.query_one("SELECT secret_hash FROM devices WHERE id = ?", (reg["device"]["id"],))
    assert row["secret_hash"] == hash_secret(reg["secret"]) and reg["secret"] not in row["secret_hash"]

    listed = api.get("/devices")
    assert [d["id"] for d in listed] == [reg["device"]["id"]]
    assert "secret" not in listed[0] and "secret_hash" not in listed[0]

    api.post("/devices/register", {"name": "X", "kind": "fax"}, expect=422)

    sign_in(api.client, api.svc, "coach", "trainer")
    api.post("/devices/register", {"name": "X", "kind": "turnstile"}, expect=403)
    assert len(api.get("/devices")) == 1                 # staff may list

    m = api.svc.create_member(full_name="Mo", email="mo@ironcore.test", phone=None, joined_on=None)
    sign_in(api.client, api.svc, "mo-member", "member", member_id=m["id"])
    api.get("/devices", expect=403)


@needs_api
def test_heartbeat_puts_the_device_online_until_its_ttl_runs_out(api):
    hw = Hw(api)
    hw.api.client.headers.pop("Authorization")           # devices have no user session
    api.post("/devices/heartbeat", {"device_id": hw.id, "secret": "dvs_wrong"}, expect=401)
    api.post("/devices/heartbeat", {"device_id": 999, "secret": hw.secret}, expect=401)
    beat = hw.beat()
    assert beat["online"] is True and beat["ttl_seconds"] == 30
    assert api.svc.kv.ttl(f"device:hb:{hw.id}") == 30
    api.relogin()

    view = hw.view()
    assert view["online"] is True and view["offline_in_seconds"] == 30
    assert view["last_heartbeat_at"].startswith("2026-12-23T09:00:00")

    api.clock.advance(seconds=20)
    hw.beat()                                            # heartbeats keep it online
    api.clock.advance(seconds=25)
    assert hw.view()["online"] is True
    assert api.svc.hardware.sweep() == []

    api.clock.advance(seconds=10)                        # 35 s since the last heartbeat
    view = hw.view()
    assert view["online"] is False and view["offline_in_seconds"] is None
    assert view["last_heartbeat_at"].startswith("2026-12-23T09:00:20")   # SQLite still knows when

    changes = api.svc.hardware.sweep()
    assert [(c["device_id"], c["online"]) for c in changes] == [(hw.id, False)]
    assert api.svc.hardware.sweep() == []                # announced once

    api.drain()
    actions = [a["action"] for a in api.get("/admin/audit")]
    assert actions.count("device.online") == 1 and actions.count("device.offline") == 1
    statuses = [m.value["online"] for m in api.svc.broker.topic("device.status").read(0, 10)]
    assert statuses == [True, False]


@needs_api
def test_enrollment_stores_only_a_digest_and_assigns_pins(api):
    a, b = api.member("Asha K"), api.member("Ravi S")
    e1 = enroll_finger(api, a)
    assert e1["device_user_pin"] == "1001" and e1["finger_label"] == "Right Thumb" and e1["member_name"] == "Asha K"
    assert "template_hash" not in e1
    e2 = enroll_finger(api, a, "Left Index", template_hash_of(b"asha index"))
    assert e2["device_user_pin"] == "1002"
    e3 = enroll_finger(api, b, template=template_hash_of(b"ravi"), device_user_pin="77")
    assert e3["device_user_pin"] == "77"
    assert enroll_finger(api, b, "Left Thumb", template_hash_of(b"ravi 2"))["device_user_pin"] == "1003"

    stored = {r["template_hash"] for r in api.svc.db.query("SELECT template_hash FROM biometric_enrollments")}
    assert FINGER not in stored and template_digest(FINGER) in stored

    enroll_finger(api, b, "Right Index", FINGER, expect=409)            # same fingerprint twice
    enroll_finger(api, a, "Right Thumb", template_hash_of(b"x"), expect=409)   # finger label taken
    enroll_finger(api, b, "Pinky", template_hash_of(b"y"), device_user_pin="77", expect=409)
    enroll_finger(api, 999, "Thumb", template_hash_of(b"z"), expect=404)
    enroll_finger(api, a, "Thumb", "data:image/png;base64,iVBORw0KGgo", expect=422)   # never an image
    enroll_finger(api, a, "Thumb", "ab" * 31, expect=422)

    assert [e["device_user_pin"] for e in api.get(f"/biometric/enrollments?member_id={a}")] == ["1001", "1002"]
    api.client.delete(f"/biometric/enrollments/{e2['id']}").raise_for_status()
    assert len(api.get(f"/biometric/enrollments?member_id={a}")) == 1
    assert api.client.delete(f"/biometric/enrollments/{e2['id']}").status_code == 404

    sign_in(api.client, api.svc, "asha", "member", member_id=a)
    enroll_finger(api, a, "Thumb 2", template_hash_of(b"self"), expect=403)


@needs_api
def test_valid_scan_admits_the_member_end_to_end(scanner):
    api, hw, member_id, enrollment = scanner
    api.client.headers.pop("Authorization")
    d = hw.scan(template_hash=FINGER.upper())
    assert d == {"allow": True, "gate_open_ms": 3000, "reason": "granted", "member_id": member_id,
                 "member_name": "Asha K", "check_in_id": d["check_in_id"], "occupancy": 1, "deduplicated": False}
    api.relogin()

    row = api.svc.db.query_one("SELECT * FROM check_ins WHERE id = ?", (d["check_in_id"],))
    assert row["method"] == "biometric" and row["device_id"] == hw.id and row["token_hash"] is None
    assert api.get("/analytics/occupancy/live")["occupancy"] == 1
    assert api.svc.kv.exists(f"presence:{member_id}")

    event = api.svc.broker.topic("member.checked_in").read(0, 10)[-1].value
    assert event["method"] == "biometric" and event["device_id"] == hw.id and event["occupancy"] == 1

    view = hw.view()
    assert view["scans_total"] == 1 and view["scans_denied"] == 0 and view["last_scan_at"]

    api.drain()                                          # the handlers treat it like any visit
    audit = [a for a in api.get("/admin/audit") if a["action"] == "member.checked_in"]
    assert audit and audit[0]["details"]["method"] == "biometric"

    api.clock.advance(seconds=10)
    assert hw.scan(device_user_pin=enrollment["device_user_pin"])["reason"] == "granted"
    assert api.get("/analytics/occupancy/live")["occupancy"] == 1     # already on the floor


@needs_api
def test_unknown_fingerprint_is_denied(scanner):
    api, hw, member_id, _ = scanner
    d = hw.scan(template_hash=template_hash_of(b"someone else"))
    assert d["allow"] is False and d["gate_open_ms"] == 0 and d["reason"] == "unknown_fingerprint"
    assert d["member_id"] is None and d["member_name"] is None
    assert hw.scan(device_user_pin="9999")["reason"] == "unknown_fingerprint"
    assert api.svc.db.query_one("SELECT COUNT(*) AS n FROM check_ins")["n"] == 0
    view = hw.view()
    assert view["scans_total"] == 2 and view["scans_denied"] == 2
    api.drain()
    assert [a["details"]["reason"] for a in api.get("/admin/audit") if a["action"] == "biometric.denied"] == \
        ["unknown_fingerprint"] * 2


@needs_api
def test_frozen_membership_is_denied(scanner):
    api, hw, member_id, _ = scanner
    ms = repo.current_membership(api.svc.db, member_id)
    api.post(f"/memberships/{ms['id']}/freeze", {"days": 7})
    d = hw.scan(template_hash=FINGER)
    assert (d["allow"], d["reason"], d["member_name"]) == (False, "membership_frozen", "Asha K")
    assert api.get("/analytics/occupancy/live")["occupancy"] == 0


@needs_api
def test_expired_membership_is_denied_before_and_after_the_daily_job(scanner):
    api, hw, member_id, _ = scanner
    api.clock.advance(days=31)                           # the 30-day plan has ended
    assert hw.scan(template_hash=FINGER)["reason"] == "membership_expired"
    api.relogin()                                        # the staff session expired meanwhile
    api.post("/admin/jobs/daily")
    assert repo.latest_membership(api.svc.db, member_id)["status"] == "expired"
    assert hw.scan(template_hash=FINGER)["reason"] == "membership_expired"


@needs_api
def test_member_without_a_membership_is_denied(api):
    member_id = api.member("Walk In")
    enroll_finger(api, member_id)
    assert Hw(api).scan(template_hash=FINGER)["reason"] == "no_membership"


@needs_api
def test_double_tap_is_deduplicated(scanner):
    api, hw, member_id, _ = scanner
    first = hw.scan(template_hash=FINGER)
    api.clock.advance(seconds=1)
    second = hw.scan(template_hash=FINGER)
    assert first["reason"] == "granted" and first["check_in_id"]
    assert second["allow"] is True and second["reason"] == "duplicate_tap" and second["deduplicated"] is True
    assert second["check_in_id"] is None
    assert api.svc.db.query_one("SELECT COUNT(*) AS n FROM check_ins")["n"] == 1
    assert len(api.svc.broker.topic("member.checked_in").read(0, 10)) == 1

    api.clock.advance(seconds=5)                         # past the 4 s window: a new visit
    assert hw.scan(template_hash=FINGER)["reason"] == "granted"
    assert api.svc.db.query_one("SELECT COUNT(*) AS n FROM check_ins")["n"] == 2
    assert hw.view()["scans_total"] == 3


@needs_api
def test_offline_device_detection_while_scanning(scanner):
    """A reader that stops sending heartbeats shows offline, and comes back
    online with its next heartbeat; scanning does not depend on liveness."""
    api, hw, _, _ = scanner
    hw.beat()
    api.clock.advance(seconds=31)
    assert hw.view()["online"] is False
    assert [c["online"] for c in api.svc.hardware.sweep()] == [False]
    hw.beat()
    assert hw.view()["online"] is True
    assert api.svc.hardware.sweep() == []
    assert [m.value["online"] for m in api.svc.broker.topic("device.status").read(0, 10)] == [True, False, True]


@needs_api
def test_device_credentials_kind_and_status(scanner):
    api, hw, _, enrollment = scanner
    pin = enrollment["device_user_pin"]
    api.post("/checkin/biometric", {"device_id": hw.id, "secret": "dvs_nope", "device_user_pin": pin}, expect=401)
    api.post("/checkin/biometric", {"device_id": hw.id, "secret": hw.secret}, expect=422)        # no identifier
    api.post("/checkin/biometric", {"device_id": hw.id, "secret": hw.secret, "template_hash": "zz"}, expect=422)

    turnstile = Hw(api, "turnstile", "Gate 2")
    assert turnstile.scan(device_user_pin=pin)["reason"] == "device_not_biometric"

    sign_in(api.client, api.svc, "coach", "trainer")
    api.post(f"/devices/{hw.id}/status", {"status": "disabled"}, expect=403)
    api.relogin()
    assert api.post(f"/devices/{hw.id}/status", {"status": "disabled"})["status"] == "disabled"
    assert hw.scan(device_user_pin=pin)["reason"] == "device_disabled"
    api.post(f"/devices/{hw.id}/status", {"status": "active"})
    assert hw.scan(device_user_pin=pin)["reason"] == "granted"


@needs_api
def test_qr_check_in_events_carry_their_method(enrolled):
    api, member_id = enrolled
    assert api.check_in(member_id)["method"] == "qr"
    event = api.svc.broker.topic("member.checked_in").read(0, 10)[-1].value
    assert event["method"] == "qr" and event["device_id"] is None


@needs_api
def test_live_stream_gets_biometric_check_ins_and_device_status(scanner):
    api, hw, member_id, _ = scanner
    hub = api.svc.live
    hw.beat()
    hw.scan(template_hash=FINGER)
    hub.pump()
    events = {e.type: e for e in hub._ring}
    assert events["checkin"].data["method"] == "biometric" and events["checkin"].data["device_id"] == hw.id
    assert events["occupancy"].data["occupancy"] == 1
    assert events["device"].data["online"] is True and events["device"].audience == "staff"


@needs_api
def test_demo_seed_registers_devices_and_enrollments(start_app):
    api = start_app(seed_demo=True)
    kinds = sorted(d["kind"] for d in api.get("/devices"))
    assert kinds == ["biometric", "qr_kiosk", "turnstile"]
    enrollments = api.get("/biometric/enrollments")
    assert [e["device_user_pin"] for e in enrollments] == ["1001", "1002", "1003"]
    assert [e["member_name"] for e in enrollments] == ["Demo Member", "Aarav Mehta", "Tara Fernandes"]
    assert repo.latest_membership(api.svc.db, enrollments[2]["member_id"])["status"] == "frozen"


@needs_api
def test_migration_keeps_existing_check_ins(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    for i, script in enumerate(repo.MIGRATIONS[:2], start=1):     # a database from before Phase 6
        conn.executescript(f"{script}\nPRAGMA user_version = {i};")
    conn.execute("INSERT INTO members (id, full_name, email, joined_on, created_at) "
                 "VALUES (1, 'Old Timer', 'old@ironcore.test', '2026-01-01', '2026-01-01T00:00:00')")
    conn.execute("INSERT INTO check_ins (member_id, checked_in_at, method, token_hash) "
                 "VALUES (1, '2026-06-01T18:00:00', 'qr', 'abc')")
    conn.commit()
    conn.close()

    db = repo.Database(path)
    try:
        assert db.query_one("PRAGMA user_version")["user_version"] == len(repo.MIGRATIONS)
        rows = db.query("SELECT member_id, method, token_hash, device_id FROM check_ins")
        assert rows == [{"member_id": 1, "method": "qr", "token_hash": "abc", "device_id": None}]
        repo.record_check_in(db, member_id=1, at=datetime(2026, 12, 23, 9), method="biometric")
        with pytest.raises(sqlite3.IntegrityError):
            repo.record_check_in(db, member_id=1, at=datetime(2026, 12, 23, 10), method="telepathy")
        names = {r["name"] for r in db.query("SELECT name FROM sqlite_master WHERE type = 'index'")}
        assert {"ix_check_ins_member", "ix_check_ins_time"} <= names
    finally:
        db.close()
