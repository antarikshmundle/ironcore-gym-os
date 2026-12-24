"""
Biometric access engine: the rules between a fingerprint terminal and the
turnstile, with no framework and no database code (pure stdlib).

What a terminal sends
---------------------
Fingerprint readers match on the device. The reader keeps the minutiae
template in its own secure storage and, on a match, reports which enrolled
user it was: a numeric *device user PIN* (the convention of most access
controllers). Readers that can export templates send a *template identifier*
instead: the SHA-256 of the template, as 64 hex characters. IronCore never
receives a fingerprint image or a raw template, so it cannot store one.

The server stores a second digest, `template_digest(template_hash)`, not the
identifier the device sends. A copy of the database is then useless for
replaying scans, even together with a stolen device secret.

Device credentials
------------------
Each device gets a random secret once, at registration. Only its SHA-256 is
kept (`hash_secret`); the secret is long and random, so a slow password hash
would add nothing. Comparisons are constant-time.

The gate decision
-----------------
`BiometricGate.scan` checks, in order:
    device credentials        -> DeviceAuthError (an HTTP 401; not a decision)
    device enabled, a reader  -> denied: device_disabled / device_not_biometric
    known fingerprint         -> denied: unknown_fingerprint
    membership usable today   -> denied: no_membership / membership_frozen /
                                 membership_expired / membership_not_started
    a second tap within the dedupe window -> allowed, no new check-in
    otherwise                 -> the admit() port records the check-in: allowed

Liveness
--------
`HeartbeatMonitor` keeps one KV key per device, `device:hb:<id>`, set on each
heartbeat with a TTL. The key existing means "online"; when heartbeats stop the
TTL deletes it, so nothing has to mark a device offline. `sweep()` compares
the key with the last state it reported and returns the transitions. The state
change is a WATCHed transaction, so when several API processes share one
kv_server daemon only one of them reports each transition.

Storage is reached through small ports (`GateDirectory`, `KV`), so this module
is tested with fakes and wired to SQLite and the KV store in api/hardware.py.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from dataclasses import asdict, dataclass
from datetime import date
from typing import Any, Callable, Iterable, Mapping, Optional, Protocol

DEVICE_KINDS = ("biometric", "qr_kiosk", "turnstile")
DEVICE_STATUSES = ("active", "disabled")

_HEX64 = re.compile(r"[0-9a-f]{64}")
_PIN = re.compile(r"[0-9]{1,9}")
_SECRET_CONTEXT = b"ironcore-device-secret-v1\x00"
_TEMPLATE_CONTEXT = b"ironcore-template-v1\x00"


# --------------------------------------------------------------------------- #
# Decisions
# --------------------------------------------------------------------------- #
class Reason:
    GRANTED = "granted"
    DUPLICATE_TAP = "duplicate_tap"
    DEVICE_DISABLED = "device_disabled"
    NOT_A_READER = "device_not_biometric"
    UNKNOWN_FINGERPRINT = "unknown_fingerprint"
    NO_MEMBERSHIP = "no_membership"
    FROZEN = "membership_frozen"
    EXPIRED = "membership_expired"
    NOT_STARTED = "membership_not_started"


class DeviceAuthError(Exception):
    """Unknown device or wrong secret. One message for both, so a caller
    cannot probe which device ids exist."""

    def __init__(self) -> None:
        super().__init__("unknown device or wrong device secret")


@dataclass(frozen=True)
class GateDecision:
    allow: bool
    gate_open_ms: int
    reason: str
    member_id: Optional[int] = None
    member_name: Optional[str] = None
    check_in_id: Optional[int] = None
    occupancy: Optional[int] = None
    deduplicated: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


# --------------------------------------------------------------------------- #
# Credentials and identifiers
# --------------------------------------------------------------------------- #
def new_device_secret() -> str:
    return "dvs_" + secrets.token_urlsafe(32)


def hash_secret(secret: str) -> str:
    return hashlib.sha256(_SECRET_CONTEXT + secret.encode("utf-8")).hexdigest()


def verify_secret(secret: str, stored_hash: str) -> bool:
    return hmac.compare_digest(hash_secret(secret), stored_hash)


def template_hash_of(template: bytes) -> str:
    """What a reader driver sends for an exported template: its SHA-256."""
    return hashlib.sha256(template).hexdigest()


def normalize_template_hash(value: str) -> str:
    """Accept a SHA-256 identifier in any letter case; reject anything else.
    The length check also refuses an image or raw template sent by mistake."""
    v = value.strip().lower()
    if not _HEX64.fullmatch(v):
        raise ValueError("template_hash must be a SHA-256 hex digest (64 hex characters)")
    return v


def template_digest(template_hash: str) -> str:
    """What the database stores for a template identifier (see the module docstring)."""
    return hashlib.sha256(_TEMPLATE_CONTEXT + normalize_template_hash(template_hash).encode()).hexdigest()


def normalize_pin(value: str) -> str:
    v = str(value).strip()
    if not _PIN.fullmatch(v):
        raise ValueError("device_user_pin must be 1 to 9 digits")
    return v


def membership_verdict(ms: Optional[Mapping[str, Any]], today: date) -> Optional[str]:
    """None when the membership lets the member in today, else the denial reason.
    `ms` is the member's latest membership (current, or the most recent one).
    Dates are compared as ISO text, which sorts like dates."""
    if ms is None or ms.get("status") == "cancelled":
        return Reason.NO_MEMBERSHIP
    if ms.get("status") == "frozen":
        return Reason.FROZEN
    t = today.isoformat()
    if ms.get("status") == "expired" or str(ms["end_date"]) < t:
        return Reason.EXPIRED        # also before the daily job has flipped the status
    if str(ms["start_date"]) > t:
        return Reason.NOT_STARTED
    return None


# --------------------------------------------------------------------------- #
# Ports
# --------------------------------------------------------------------------- #
class KV(Protocol):
    """The subset of KVStore / KVClient this module uses."""

    def get(self, key: str) -> Optional[str]: ...
    def set(self, key: str, value, *, ex: int | None = None, px: int | None = None,
            nx: bool = False, xx: bool = False, keepttl: bool = False) -> bool: ...
    def delete(self, *keys: str) -> int: ...
    def ttl(self, key: str) -> int: ...
    def transact(self, build: Callable, watch: Iterable[str] = ()) -> list: ...


class GateDirectory(Protocol):
    def device(self, device_id: int) -> Optional[Mapping[str, Any]]:
        """{id, kind, status, secret_hash, ...} or None."""

    def enrollment_by_pin(self, pin: str) -> Optional[Mapping[str, Any]]:
        """{member_id, member_name, device_user_pin, template_hash (stored digest)} or None."""

    def enrollment_by_digest(self, digest: str) -> Optional[Mapping[str, Any]]: ...

    def membership(self, member_id: int) -> Optional[Mapping[str, Any]]:
        """The member's latest membership row, or None."""

    def record_scan(self, device_id: int, decision: GateDecision) -> None:
        """Count the scan on the device (allowed or not)."""


Admit = Callable[[int, Mapping[str, Any]], Mapping[str, Any]]
"""admit(member_id, device) records the check-in and returns
{check_in_id, member_name, occupancy}."""


# --------------------------------------------------------------------------- #
# Liveness
# --------------------------------------------------------------------------- #
class HeartbeatMonitor:
    BEAT = "device:hb:"
    STATE = "device:state:"     # last reported state, "1" online / "0" offline

    def __init__(self, kv: KV, *, ttl_seconds: int) -> None:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        self.kv = kv
        self.ttl_seconds = ttl_seconds

    def beat(self, device_id: int, at: str) -> bool:
        """Record a heartbeat. Returns True if this brought the device online."""
        self.kv.set(f"{self.BEAT}{device_id}", at, ex=self.ttl_seconds)
        return self._report(device_id, True)

    def last_beat(self, device_id: int) -> Optional[str]:
        """The time of the last heartbeat, while the device counts as online."""
        return self.kv.get(f"{self.BEAT}{device_id}")

    def is_online(self, device_id: int) -> bool:
        return self.last_beat(device_id) is not None

    def expires_in(self, device_id: int) -> Optional[int]:
        t = self.kv.ttl(f"{self.BEAT}{device_id}")
        return t if t >= 0 else None

    def sweep(self, device_ids: Iterable[int]) -> list[tuple[int, bool]]:
        """Report devices whose online state changed since the last report:
        [(device_id, online)]. A device never seen online is not reported."""
        changes = []
        for device_id in device_ids:
            online = self.is_online(device_id)
            if self._report(device_id, online):
                changes.append((device_id, online))
        return changes

    def forget(self, device_id: int) -> None:
        self.kv.delete(f"{self.BEAT}{device_id}", f"{self.STATE}{device_id}")

    def _report(self, device_id: int, online: bool) -> bool:
        key = f"{self.STATE}{device_id}"
        want = "1" if online else "0"

        def build(r) -> list:
            have = r.get(key)
            if have == want or (have is None and not online):
                return []           # no change, or offline and never seen online
            return [("SET", key, want)]
        return bool(self.kv.transact(build, watch=[key]))


# --------------------------------------------------------------------------- #
# The gate
# --------------------------------------------------------------------------- #
class BiometricGate:
    TAP = "bio:tap:"

    def __init__(self, directory: GateDirectory, kv: KV, *, admit: Admit,
                 today: Callable[[], date], gate_open_ms: int = 3000, dedupe_window_ms: int = 4000) -> None:
        self.directory = directory
        self.kv = kv
        self.admit = admit
        self.today = today
        self.gate_open_ms = gate_open_ms
        self.dedupe_window_ms = dedupe_window_ms

    def authenticate(self, device_id: int, secret: str) -> Mapping[str, Any]:
        device = self.directory.device(device_id)
        # Hash even for unknown ids, so the response time does not tell them apart.
        stored = device["secret_hash"] if device else hash_secret("")
        if not verify_secret(secret or "", stored) or device is None:
            raise DeviceAuthError()
        return device

    def scan(self, device_id: int, secret: str, *, device_user_pin: Optional[str] = None,
             template_hash: Optional[str] = None) -> GateDecision:
        if device_user_pin is None and template_hash is None:
            raise ValueError("send device_user_pin or template_hash")
        pin = None if device_user_pin is None else normalize_pin(device_user_pin)
        digest = None if template_hash is None else template_digest(template_hash)
        device = self.authenticate(device_id, secret)
        decision = self._decide(device, pin, digest)
        self.directory.record_scan(device["id"], decision)
        return decision

    def _decide(self, device: Mapping[str, Any], pin: Optional[str], digest: Optional[str]) -> GateDecision:
        if device.get("status") != "active":
            return self._deny(Reason.DEVICE_DISABLED)
        if device.get("kind") != "biometric":
            return self._deny(Reason.NOT_A_READER)

        enrollment = None
        if pin is not None:
            enrollment = self.directory.enrollment_by_pin(pin)
            if enrollment is not None and digest is not None and \
                    not hmac.compare_digest(enrollment["template_hash"], digest):
                enrollment = None          # the PIN and the template belong to different fingers
        elif digest is not None:
            enrollment = self.directory.enrollment_by_digest(digest)
        if enrollment is None:
            return self._deny(Reason.UNKNOWN_FINGERPRINT)

        member_id = int(enrollment["member_id"])
        name = enrollment.get("member_name")
        verdict = membership_verdict(self.directory.membership(member_id), self.today())
        if verdict is not None:
            return self._deny(verdict, member_id, name)

        # Readers often send a finger twice (a second press, a bounce). Count
        # the member once: SET NX claims the window, so of two taps at the same
        # moment only one records a check-in.
        tap = f"{self.TAP}{member_id}"
        if not self.kv.set(tap, device["id"], px=self.dedupe_window_ms, nx=True):
            return GateDecision(True, self.gate_open_ms, Reason.DUPLICATE_TAP, member_id, name,
                                deduplicated=True)
        try:
            admitted = self.admit(member_id, device)
        except BaseException:
            self.kv.delete(tap)            # not admitted: the next tap must not count as a duplicate
            raise
        return GateDecision(True, self.gate_open_ms, Reason.GRANTED, member_id,
                            admitted.get("member_name", name), admitted.get("check_in_id"),
                            admitted.get("occupancy"))

    @staticmethod
    def _deny(reason: str, member_id: Optional[int] = None, name: Optional[str] = None) -> GateDecision:
        return GateDecision(False, 0, reason, member_id, name)


if __name__ == "__main__":                     # python -m engine.biometric
    import tempfile
    from datetime import datetime

    from engine.kv_server import FSYNC_NO, KVStore

    class _Dir:
        def __init__(self) -> None:
            self.secret = new_device_secret()
            self.devices = {1: {"id": 1, "kind": "biometric", "status": "active",
                                "secret_hash": hash_secret(self.secret)}}
            self.template = template_hash_of(b"<minutiae stay on the reader>")
            self.enrollments = {"1001": {"member_id": 7, "member_name": "Asha K", "device_user_pin": "1001",
                                         "template_hash": template_digest(self.template)}}
            self.scans: list[str] = []

        def device(self, i): return self.devices.get(i)
        def enrollment_by_pin(self, p): return self.enrollments.get(p)
        def enrollment_by_digest(self, d): return next((e for e in self.enrollments.values()
                                                        if e["template_hash"] == d), None)
        def membership(self, m): return {"status": "active", "start_date": "2026-01-01", "end_date": "2099-01-01"}
        def record_scan(self, i, d): self.scans.append(d.reason)

    with tempfile.TemporaryDirectory() as tmp:
        kv = KVStore(f"{tmp}/kv.wal", fsync=FSYNC_NO, background=False)
        d = _Dir()
        gate = BiometricGate(d, kv, admit=lambda m, dev: {"check_in_id": 1, "occupancy": 1},
                             today=lambda: datetime.now().date())
        print(gate.scan(1, d.secret, template_hash=d.template))
        print(gate.scan(1, d.secret, device_user_pin="1001"))
        print(gate.scan(1, d.secret, template_hash="0" * 64))
        try:
            gate.scan(1, "wrong", device_user_pin="1001")
        except DeviceAuthError as e:
            print("401:", e)
        kv.close()
