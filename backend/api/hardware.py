"""
Connected hardware: device registry, heartbeats and biometric check-in.

engine/biometric.py holds the rules. This module plugs them into IronCore:

    GateDirectory port  -> SQLite (devices, biometric_enrollments, memberships)
    KV port             -> the KV store (heartbeat keys, double-tap windows)
    admit() port        -> GymServices.admit: the same check-in path as QR
                           (SQLite row, presence + occupancy in KV, then
                           member.checked_in on the broker, so SSE updates)

KV keys
    device:hb:<id>       last heartbeat time, TTL = heartbeat TTL: online while it exists
    device:state:<id>    last reported online state, for transition events
    bio:tap:<member>     double-tap window (PX)

Device transitions are published on the `device.status` topic; the live hub
turns them into `device` SSE events for staff.
"""
from __future__ import annotations

import logging
import threading
from typing import TYPE_CHECKING, Any, Mapping, Optional

from db import database as repo
from engine.biometric import (BiometricGate, GateDecision, HeartbeatMonitor, hash_secret, new_device_secret,
                              normalize_pin, template_digest)

if TYPE_CHECKING:
    from api.services import GymServices

log = logging.getLogger("ironcore.hardware")

DEVICE_TOPIC = "device.status"


class _Directory:
    """GateDirectory over SQLite."""

    def __init__(self, svc: "GymServices") -> None:
        self.svc = svc

    def device(self, device_id: int) -> Optional[Mapping[str, Any]]:
        return repo.device_credentials(self.svc.db, device_id)

    def enrollment_by_pin(self, pin: str) -> Optional[Mapping[str, Any]]:
        return repo.find_enrollment(self.svc.db, pin=pin)

    def enrollment_by_digest(self, digest: str) -> Optional[Mapping[str, Any]]:
        return repo.find_enrollment(self.svc.db, digest=digest)

    def membership(self, member_id: int) -> Optional[Mapping[str, Any]]:
        return repo.latest_membership(self.svc.db, member_id)

    def record_scan(self, device_id: int, decision: GateDecision) -> None:
        repo.record_device_scan(self.svc.db, device_id, allowed=decision.allow, at=self.svc.now())


class HardwareService:
    def __init__(self, svc: "GymServices") -> None:
        self.svc = svc
        s = svc.settings
        self.monitor = HeartbeatMonitor(svc.kv, ttl_seconds=s.device_heartbeat_ttl_seconds)
        self.gate = BiometricGate(_Directory(svc), svc.kv, admit=self._admit, today=lambda: svc.now().date(),
                                  gate_open_ms=s.gate_open_ms, dedupe_window_ms=s.tap_dedupe_ms)
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # ---- registry -------------------------------------------------------- #
    def register(self, *, name: str, branch: str, kind: str) -> dict:
        """Returns the device and its secret. The secret is shown only here."""
        secret = new_device_secret()
        device = repo.create_device(self.svc.db, name=name, branch=branch, kind=kind,
                                    secret_hash=hash_secret(secret), now=self.svc.now())
        self.svc.audit("device.registered", None, device_id=device["id"], name=name, kind=kind, branch=branch)
        return {"device": self._view(device), "secret": secret}

    def set_status(self, device_id: int, status: str) -> dict:
        device = repo.set_device_status(self.svc.db, device_id, status)
        self.svc.audit(f"device.{'enabled' if status == 'active' else 'disabled'}", None, device_id=device_id)
        return self._view(device)

    def devices(self) -> list[dict]:
        return [self._view(d) for d in repo.list_devices(self.svc.db)]

    def get(self, device_id: int) -> dict:
        return self._view(repo.get_device(self.svc.db, device_id))

    def _view(self, device: dict) -> dict:
        beat = self.monitor.last_beat(device["id"])
        return {**device, "online": beat is not None,
                # The KV value is the freshest; SQLite keeps it once the key expires.
                "last_heartbeat_at": beat or device["last_heartbeat_at"],
                "offline_in_seconds": self.monitor.expires_in(device["id"]) if beat else None}

    # ---- heartbeat & liveness ------------------------------------------- #
    def heartbeat(self, device_id: int, secret: str) -> dict:
        device = self.gate.authenticate(device_id, secret)
        now = self.svc.now()
        repo.touch_device_heartbeat(self.svc.db, device_id, now)
        if self.monitor.beat(device_id, repo.iso(now)):
            self._announce(device, True)
        return {"device_id": device_id, "online": True, "status": device["status"],
                "ttl_seconds": self.monitor.ttl_seconds, "server_time": now}

    def sweep(self) -> list[dict]:
        """Find devices that went offline (their heartbeat key expired) and
        announce them. Runs every few seconds on a thread; tests call it."""
        changes = []
        for device_id, online in self.monitor.sweep(repo.device_ids(self.svc.db)):
            try:
                device = repo.get_device(self.svc.db, device_id)
            except repo.NotFoundError:
                continue
            changes.append(self._announce(device, online))
        return changes

    def _announce(self, device: Mapping[str, Any], online: bool) -> dict:
        full = repo.get_device(self.svc.db, device["id"])
        event = {"device_id": full["id"], "name": full["name"], "branch": full["branch"], "kind": full["kind"],
                 "online": online, "last_heartbeat_at": full["last_heartbeat_at"], "at": repo.iso(self.svc.now())}
        self.svc.publish(DEVICE_TOPIC, event, key=f"device:{full['id']}")
        self.svc.audit("device.online" if online else "device.offline", None, device_id=full["id"],
                       name=full["name"])
        return event

    def start(self, interval: float) -> None:
        def run() -> None:
            while not self._stop.wait(interval):
                try:
                    self.sweep()
                except Exception:
                    log.exception("device sweep failed")
        self._thread = threading.Thread(target=run, name="device-monitor", daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)

    # ---- enrollments ---------------------------------------------------- #
    def enroll(self, *, member_id: int, finger_label: str, template_hash: str,
               device_user_pin: Optional[str] = None) -> dict:
        digest = template_digest(template_hash)          # ValueError -> 422
        pin = None if device_user_pin is None else normalize_pin(device_user_pin)
        row = repo.create_enrollment(self.svc.db, member_id=member_id, finger_label=finger_label,
                                     template_digest=digest, device_user_pin=pin, now=self.svc.now())
        self.svc.audit("biometric.enrolled", member_id, enrollment_id=row["id"], finger=finger_label,
                       device_user_pin=row["device_user_pin"])
        return row

    def unenroll(self, enrollment_id: int) -> dict:
        row = repo.delete_enrollment(self.svc.db, enrollment_id)
        self.svc.audit("biometric.unenrolled", row["member_id"], enrollment_id=enrollment_id,
                       finger=row["finger_label"])
        return row

    # ---- scans ---------------------------------------------------------- #
    def scan(self, device_id: int, secret: str, *, device_user_pin: Optional[str] = None,
             template_hash: Optional[str] = None) -> dict:
        decision = self.gate.scan(device_id, secret, device_user_pin=device_user_pin, template_hash=template_hash)
        if not decision.allow:
            self.svc.audit("biometric.denied", decision.member_id, device_id=device_id, reason=decision.reason)
        return decision.to_dict()

    def _admit(self, member_id: int, device: Mapping[str, Any]) -> dict:
        return self.svc.admit(member_id, method="biometric", device_id=int(device["id"]))
