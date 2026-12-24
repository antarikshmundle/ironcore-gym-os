"""
The application core: business operations that connect KVStore, EventBroker
and SQLite. Routes in main.py only parse HTTP and call these methods.

Which store holds what
----------------------
    SQLite      the facts: members, plans, memberships, invoices, check-ins,
                workouts, notifications, audit log
    KVStore     short-lived and hot state:
                  qr:<sha256(token)>     -> member id   (TTL 30 s, read once with GETDEL)
                  qr:member:<id>         -> the member's current token hash (rotation)
                  presence:<id>          -> on the floor now (TTL = auto check-out)
                  floor:occupancy        -> live head count
                  rl:<client>            -> rate-limit window counter
                  notice:...             -> "already published" markers for jobs
                  device:hb:<id>         -> device heartbeat (TTL: online while present)
                  bio:tap:<id>           -> biometric double-tap window
    EventBroker side effects that may fail, run later or be retried:
                  notifications, payment retries, engagement, audit trail
"""
from __future__ import annotations

import hashlib
import logging
import os
import secrets
import threading
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Callable, Optional, Protocol

from api.auth import SCRYPT_N, AuthService, load_or_create_secret
from db import database as repo
from db.database import Database, NotFoundError, RuleViolation
from engine.analytics import occupancy_heatmap, score_churn
from engine.event_broker import EventBroker, RetryPolicy
from engine.kv_client import KVClient
from engine.kv_server import FSYNC_EVERYSEC, KVStore

log = logging.getLogger("ironcore.api")

OCCUPANCY_KEY = "floor:occupancy"
CHURN_LOOKBACK_DAYS = 200


class TokenRejected(Exception):
    """The QR token is unknown, expired, replaced by a newer one, or already used."""


# --------------------------------------------------------------------------- #
# Payment gateway port
# --------------------------------------------------------------------------- #
class PaymentDeclined(Exception):
    """The gateway refused for good (stolen card, closed account). Do not retry."""


class PaymentGateway(Protocol):
    def charge(self, *, idempotency_key: str, amount_cents: int) -> str:
        """Charge and return a charge id. Must be idempotent per key: a retry
        with the same key returns the first charge, it never charges twice.
        Raise PaymentDeclined for permanent refusals and any other exception
        for transient ones."""


class SimulatedGateway:
    """An in-process gateway for development and tests. Queue outcomes with
    `script(key, [TimeoutError(), ...])`; once a key's queue is empty, its
    charges succeed."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._script: dict[str, list[Exception]] = {}
        self.charges: dict[str, str] = {}     # idempotency key -> charge id
        self.calls: list[str] = []

    def script(self, key: str, outcomes: list[Exception]) -> None:
        with self._lock:
            self._script[key] = list(outcomes)

    def charge(self, *, idempotency_key: str, amount_cents: int) -> str:
        with self._lock:
            self.calls.append(idempotency_key)
            if idempotency_key in self.charges:
                return self.charges[idempotency_key]
            queue = self._script.get(idempotency_key)
            if queue:
                raise queue.pop(0)
            charge_id = f"ch_{uuid.uuid4().hex[:12]}"
            self.charges[idempotency_key] = charge_id
            return charge_id


# --------------------------------------------------------------------------- #
# Settings
# --------------------------------------------------------------------------- #
# Frontends allowed to call the API with credentials. The deployed frontend
# normally reaches the API through its own /api proxy (same origin, no CORS
# needed); listing it here also allows direct calls. Override with
# IRONCORE_CORS_ORIGINS (comma-separated), which replaces this list.
DEFAULT_CORS_ORIGINS = ("http://localhost:3000", "http://127.0.0.1:3000",
                        "https://ironcore-gym-os-rho.vercel.app")


def parse_origins(raw: str) -> tuple[str, ...]:
    """'a, b/,' -> ('a', 'b'): trimmed, without trailing slashes or empties.
    A browser's Origin header never ends in a slash, so 'https://x/' would
    never match."""
    return tuple(o.strip().rstrip("/") for o in raw.split(",") if o.strip())


def _env_int(name: str, default: int) -> int:
    return int(os.environ.get(name, default))


@dataclass
class Settings:
    data_dir: str = "data"
    qr_ttl_seconds: int = 30
    presence_ttl_seconds: int = 3 * 3600         # auto check-out after 3 h
    floor_capacity: int = 80
    rate_limit: int = 120                         # requests per window per client
    rate_window_seconds: int = 60
    expiry_notice_days: int = 7
    inactivity_days: int = 5
    fsync: str = FSYNC_EVERYSEC
    run_workers: bool = True                      # broker worker threads + KV cron
    run_scheduler: bool = True                    # periodic jobs (daily scan, occupancy fix-up)
    scheduler_interval_seconds: int = 3600
    billing_retry: RetryPolicy = field(default_factory=lambda: RetryPolicy(
        max_retries=4, base_delay=30.0, factor=2.0, max_delay=600.0, jitter=0.2))
    clock: Callable[[], datetime] = datetime.now  # gym-local wall time
    gateway: PaymentGateway = field(default_factory=SimulatedGateway)
    cors_origins: tuple[str, ...] = DEFAULT_CORS_ORIGINS
    secret_key: Optional[bytes] = None            # None: read or create <data_dir>/secret.key
    session_ttl_seconds: int = 12 * 3600
    password_cost: int = SCRYPT_N                 # scrypt N; tests lower it for speed
    seed_demo: bool = False
    kv_url: Optional[str] = None                  # kv://host:port: use an external kv_server daemon
    live_heartbeat_seconds: float = 15.0          # SSE keep-alive + session re-check interval
    live_max_stream_seconds: float = 600.0        # streams end after this; clients reconnect and resume
    live_stats_interval_seconds: float = 2.0      # broker/KV stats sampling while staff watch
    cookie_secure: bool = False                   # mark the session cookie Secure (needs HTTPS)
    demo_mode: bool = False                       # enables /dev/* routes (scripted payment gateway)
    device_heartbeat_ttl_seconds: int = 30        # a device is offline this long after its last heartbeat
    device_sweep_seconds: float = 5.0             # how often offline devices are looked for
    gate_open_ms: int = 3000                      # how long the turnstile opens on a granted scan
    tap_dedupe_ms: int = 4000                     # a second tap within this window is not a new visit

    @classmethod
    def from_env(cls) -> "Settings":
        secret = os.environ.get("IRONCORE_SECRET_KEY")
        base_delay = float(os.environ.get("IRONCORE_BILLING_RETRY_BASE", "30"))
        return cls(
            data_dir=os.environ.get("IRONCORE_DATA_DIR", "data"),
            qr_ttl_seconds=_env_int("IRONCORE_QR_TTL", 30),
            floor_capacity=_env_int("IRONCORE_FLOOR_CAPACITY", 80),
            rate_limit=_env_int("IRONCORE_RATE_LIMIT", 300),
            cors_origins=parse_origins(os.environ.get("IRONCORE_CORS_ORIGINS", ",".join(DEFAULT_CORS_ORIGINS))),
            secret_key=secret.encode("utf-8") if secret else None,
            session_ttl_seconds=_env_int("IRONCORE_SESSION_TTL", 12 * 3600),
            seed_demo=os.environ.get("IRONCORE_SEED_DEMO", "1") == "1",
            kv_url=os.environ.get("IRONCORE_KV_URL") or None,
            cookie_secure=os.environ.get("IRONCORE_COOKIE_SECURE", "0") == "1",
            demo_mode=os.environ.get("IRONCORE_DEMO_MODE", "0") == "1",
            device_heartbeat_ttl_seconds=_env_int("IRONCORE_DEVICE_HEARTBEAT_TTL", 30),
            gate_open_ms=_env_int("IRONCORE_GATE_OPEN_MS", 3000),
            billing_retry=RetryPolicy(max_retries=4, base_delay=base_delay, factor=2.0,
                                      max_delay=max(600.0, base_delay), jitter=0.2),
        )


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- #
# Services
# --------------------------------------------------------------------------- #
class GymServices:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.now = settings.clock
        self.gateway = settings.gateway

        def epoch() -> float:
            return self.now().timestamp()

        os.makedirs(settings.data_dir, exist_ok=True)
        self.db = Database(os.path.join(settings.data_dir, "gym.db"))
        # Embedded (one process, the KV lives and dies with the API) or remote
        # (a kv_server daemon that several API processes share and that
        # survives API restarts). Both have the same method set.
        self.kv: KVStore | KVClient
        if settings.kv_url:
            self.kv = KVClient.from_url(settings.kv_url)
            self.kv.ping()                        # fail fast if the daemon is not running
        else:
            self.kv = KVStore(os.path.join(settings.data_dir, "kv.wal"), fsync=settings.fsync,
                              clock=epoch, background=settings.run_workers)
        self.broker = EventBroker(os.path.join(settings.data_dir, "broker"), fsync=settings.fsync,
                                  clock=epoch)
        secret = settings.secret_key or load_or_create_secret(os.path.join(settings.data_dir, "secret.key"))
        self.auth = AuthService(self.db, self.kv, secret_key=secret, clock=self.now,
                                session_ttl_seconds=settings.session_ttl_seconds,
                                password_cost=settings.password_cost)

        from api.handlers import register_handlers   # handlers import this module
        from api.hardware import HardwareService
        from api.live import LiveHub
        from api.search import SearchIndex
        register_handlers(self)
        self.hardware = HardwareService(self)
        self.live = LiveHub(self, stats_interval=settings.live_stats_interval_seconds)
        self.search = SearchIndex(self)
        if settings.seed_demo:
            from api.demo import seed_demo
            seed_demo(self)
        self.search.rebuild()                    # from SQLite; incremental from here on

        self.reconcile_occupancy()
        self._stop = threading.Event()
        self._scheduler: Optional[threading.Thread] = None
        if settings.run_workers:
            self.broker.start()
            self.live.start()
            self.hardware.start(settings.device_sweep_seconds)
        if settings.run_scheduler:
            self._scheduler = threading.Thread(target=self._scheduler_loop, name="gym-scheduler", daemon=True)
            self._scheduler.start()

    # ---- events --------------------------------------------------------- #
    def publish(self, topic: str, payload: dict, *, key: Optional[str] = None,
                event_id: Optional[str] = None) -> str:
        """Publish with an event_id header. Handlers use the id to detect
        redelivery, so pass the same id when re-publishing the same fact."""
        event_id = event_id or uuid.uuid4().hex
        self.broker.publish(topic, payload, key=key,
                            headers={"event_id": event_id, "occurred_at": repo.iso(self.now())})
        return event_id

    def audit(self, action: str, member_id: Optional[int], **details) -> None:
        self.publish("audit.log", {"action": action, "member_id": member_id, "details": details},
                     key=None if member_id is None else f"member:{member_id}")

    # ---- members, plans, memberships ------------------------------------ #
    def create_member(self, *, full_name: str, email: str, phone: Optional[str],
                      joined_on: Optional[date]) -> dict:
        now = self.now()
        m = repo.create_member(self.db, full_name=full_name, email=email, phone=phone,
                               joined_on=joined_on or now.date(), now=now)
        self.search.index_member(m["id"])
        self.audit("member.created", m["id"], email=m["email"])
        return m

    def create_plan(self, **fields) -> dict:
        plan = repo.create_plan(self.db, **fields)
        self.audit("plan.created", None, plan_id=plan["id"], name=plan["name"])
        return plan

    def create_membership(self, *, member_id: int, plan_id: int, start_date: Optional[date]) -> tuple[dict, dict]:
        now = self.now()
        ms, inv = repo.create_membership(self.db, member_id=member_id, plan_id=plan_id,
                                         start_date=start_date or now.date(), now=now)
        self.search.index_member(member_id)
        self.audit("membership.created", member_id, membership_id=ms["id"], plan_id=plan_id,
                   invoice_id=inv["id"], end_date=ms["end_date"])
        return ms, inv

    def freeze_membership(self, membership_id: int, *, days: int) -> dict:
        ms = repo.freeze_membership(self.db, membership_id, days=days, today=self.now().date())
        self.search.index_member(ms["member_id"])
        self.audit("membership.frozen", ms["member_id"], membership_id=membership_id, days=days,
                   frozen_until=ms["frozen_until"], new_end_date=ms["end_date"])
        return ms

    def report_payment_failure(self, invoice_id: int, *, reason: str) -> dict:
        inv = repo.mark_invoice_failed(self.db, invoice_id, reason=reason)
        self.publish("payment.failed", {"invoice_id": inv["id"], "member_id": inv["member_id"],
                                        "amount_cents": inv["amount_cents"], "reason": reason},
                     key=f"member:{inv['member_id']}")
        self.audit("payment.failed", inv["member_id"], invoice_id=invoice_id, reason=reason)
        return inv

    # ---- QR check-in ---------------------------------------------------- #
    def _require_active_membership(self, member_id: int) -> dict:
        ms = repo.current_membership(self.db, member_id)
        if ms is None:
            raise RuleViolation(f"member {member_id} has no active membership")
        if ms["status"] == "frozen":
            raise RuleViolation(f"member {member_id}'s membership is frozen until {ms['frozen_until']}")
        return ms

    def issue_qr(self, member_id: int) -> dict:
        """Issue a short-lived, single-use check-in token. Issuing a new one
        cancels the member's previous token at once (rotation), so a screenshot
        of an older code is useless even before it expires. The KV store keeps
        only the token's SHA-256, so its WAL holds nothing that could be used
        to check in."""
        repo.get_member(self.db, member_id)
        self._require_active_membership(member_id)
        ttl = self.settings.qr_ttl_seconds
        token = secrets.token_urlsafe(24)
        h = token_hash(token)
        pointer = f"qr:member:{member_id}"

        def rotate(r) -> list:
            previous = r.get(pointer)
            return ([("DEL", f"qr:{previous}")] if previous else []) + [
                ("SET", f"qr:{h}", member_id, "EX", ttl, "NX"),
                ("SET", pointer, h, "EX", ttl)]
        self.kv.transact(rotate, watch=[pointer])
        return {"token": token, "qr_payload": f"ironcore://checkin/{token}", "expires_in": ttl,
                "expires_at": self.now() + timedelta(seconds=ttl)}

    def scan(self, token: str) -> dict:
        h = token_hash(token)
        raw = self.kv.getdel(f"qr:{h}")      # atomic read-and-delete: only one scan can succeed
        if raw is None:
            raise TokenRejected("QR code is invalid, expired or already used")
        member_id = int(raw)
        pointer = f"qr:member:{member_id}"
        self.kv.transact(lambda r: [("DEL", pointer)] if r.get(pointer) == h else [], watch=[pointer])

        repo.get_member(self.db, member_id)
        self._require_active_membership(member_id)   # it could have been frozen since the token was issued
        return self.admit(member_id, method="qr", token_hash=h)

    def admit(self, member_id: int, *, method: str, token_hash: Optional[str] = None,
              device_id: Optional[int] = None) -> dict:
        """Record a check-in that has already been authorised (QR or
        biometric): SQLite row, presence and occupancy in the KV store, then
        member.checked_in on the broker (handlers, live stream, audit)."""
        member = repo.get_member(self.db, member_id)
        now = self.now()
        check_in = repo.record_check_in(self.db, member_id=member_id, at=now, method=method,
                                        token_hash=token_hash, device_id=device_id)

        presence = f"presence:{member_id}"

        def arrive(r) -> list:
            if r.get(presence) is not None:          # already on the floor: count once
                return [("GET", OCCUPANCY_KEY)]
            return [("SET", presence, check_in["id"], "EX", self.settings.presence_ttl_seconds),
                    ("INCR", OCCUPANCY_KEY)]
        occupancy = int(self.kv.transact(arrive, watch=[presence])[-1] or 0)

        self.publish("member.checked_in", {"member_id": member_id, "member_name": member["full_name"],
                                           "check_in_id": check_in["id"], "at": check_in["checked_in_at"],
                                           "occupancy": occupancy, "method": method, "device_id": device_id},
                     key=f"member:{member_id}")
        self.audit("member.checked_in", member_id, check_in_id=check_in["id"], method=method,
                   **({"device_id": device_id} if device_id is not None else {}))
        return {"check_in_id": check_in["id"], "member_id": member_id, "member_name": member["full_name"],
                "checked_in_at": check_in["checked_in_at"], "occupancy": occupancy, "method": method}

    def checkout(self, member_id: int) -> dict:
        member = repo.get_member(self.db, member_id)
        row = repo.check_out(self.db, member_id=member_id, at=self.now())
        presence = f"presence:{member_id}"

        def leave(r) -> list:
            if r.get(presence) is None:              # not counted (or already auto-checked-out)
                return [("GET", OCCUPANCY_KEY)]
            if int(r.get(OCCUPANCY_KEY) or 0) <= 0:  # never go below zero
                return [("DEL", presence), ("SET", OCCUPANCY_KEY, 0), ("GET", OCCUPANCY_KEY)]
            return [("DEL", presence), ("DECR", OCCUPANCY_KEY)]
        occupancy = int(self.kv.transact(leave, watch=[presence, OCCUPANCY_KEY])[-1] or 0)
        if row is not None:
            self.publish("member.checked_out", {"member_id": member_id, "member_name": member["full_name"],
                                                "check_in_id": row["id"], "at": row["checked_out_at"],
                                                "occupancy": occupancy}, key=f"member:{member_id}")
            self.audit("member.checked_out", member_id, check_in_id=row["id"])
        return {"member_id": member_id, "check_in_id": row and row["id"],
                "checked_out_at": row and row["checked_out_at"], "occupancy": occupancy}

    def live_occupancy(self) -> dict:
        n = int(self.kv.get(OCCUPANCY_KEY) or 0)
        cap = self.settings.floor_capacity
        return {"occupancy": n, "capacity": cap,
                "utilization_pct": round(100 * n / cap, 1) if cap else 0.0, "as_of": self.now()}

    def reconcile_occupancy(self) -> int:
        """Reset the live counter from SQLite: members with an open check-in
        newer than the auto check-out window. This corrects drift from people
        who leave without checking out (their presence key expires, but the
        counter cannot see that)."""
        since = self.now() - timedelta(seconds=self.settings.presence_ttl_seconds)
        n = repo.count_open_check_ins(self.db, since=since)
        previous = self.kv.get(OCCUPANCY_KEY)
        self.kv.set(OCCUPANCY_KEY, n)
        if previous is None or int(previous) != n:
            self.publish("floor.occupancy", {"occupancy": n, "reason": "reconcile"})
        return n

    # ---- rate limiting -------------------------------------------------- #
    def rate_limit(self, client: str) -> tuple[bool, int, int]:
        """Fixed window: returns (allowed, remaining, seconds until reset)."""
        key = f"rl:{client}"
        # SET NX opens the window with its TTL only if there is none; no reads,
        # so no WATCH is needed: MULTI/EXEC alone makes the three one step.
        _, hits, ttl = self.kv.transact(lambda r: [
            ("SET", key, 0, "EX", self.settings.rate_window_seconds, "NX"), ("INCR", key), ("TTL", key)])
        reset = max(ttl, 0)
        limit = self.settings.rate_limit
        return hits <= limit, max(0, limit - hits), reset

    # ---- analytics ------------------------------------------------------ #
    def churn(self, member_id: int) -> dict:
        member = repo.get_member(self.db, member_id)
        now = self.now()
        ms = repo.current_membership(self.db, member_id)
        visits = repo.check_in_times(self.db, member_id, since=now - timedelta(days=CHURN_LOOKBACK_DAYS))
        score = score_churn(
            visits, now.date(),
            membership_end=repo.parse_date(ms["end_date"]) if ms else None,
            frozen=bool(ms and ms["status"] == "frozen"),
            joined_on=repo.parse_date(member["joined_on"]),
        )
        return {"member_id": member_id, **score.to_dict()}

    def heatmap(self, days: int) -> dict:
        today = self.now().date()
        start = today - timedelta(days=days - 1)
        lo = datetime.combine(start, datetime.min.time())
        hi = datetime.combine(today + timedelta(days=1), datetime.min.time())
        return occupancy_heatmap(repo.visits_between(self.db, lo, hi), start, today).to_dict()

    # ---- workouts ------------------------------------------------------- #
    def log_workout(self, **fields) -> dict:
        performed_at = fields.pop("performed_at", None) or self.now()
        w = repo.log_workout(self.db, performed_at=performed_at, **fields)
        self.search.index_workout(w["id"])
        if w["is_pr"] and w["previous_best_1rm_kg"] is not None:
            self.audit("workout.pr", w["member_id"], workout_id=w["id"], exercise=w["exercise"],
                       est_1rm_kg=w["est_1rm_kg"], previous_best_1rm_kg=w["previous_best_1rm_kg"])
        return w

    def workout_history(self, member_id: int) -> dict:
        repo.get_member(self.db, member_id)
        return {"workouts": repo.list_workouts(self.db, member_id),
                "personal_bests": repo.personal_bests(self.db, member_id)}

    # ---- read models for the frontend ------------------------------------ #
    def member_overview(self, member_id: int) -> dict:
        member = repo.get_member(self.db, member_id)
        return {"member": member, "membership": repo.latest_membership(self.db, member_id),
                "invoices": repo.list_invoices(self.db, member_id)}

    def churn_table(self, limit: int) -> list[dict]:
        """Churn for every member with a current membership, riskiest first."""
        rows = self.db.query("SELECT m.id, m.full_name FROM members m JOIN memberships ms "
                             "ON ms.member_id = m.id AND ms.status IN ('active', 'frozen')")
        table = []
        for r in rows:
            c = self.churn(r["id"])
            table.append({"member_id": r["id"], "full_name": r["full_name"], "score": c["score"],
                          "level": c["level"], "reasons": c["reasons"], "components": c["components"],
                          "days_since_last_visit": c["features"]["days_since_last_visit"],
                          "days_remaining": c["features"]["days_remaining"]})
        table.sort(key=lambda t: (-t["score"], t["full_name"]))
        return table[:limit]

    def kv_status(self) -> dict:
        prefixes: dict[str, int] = {}
        for k in self.kv.keys():
            prefix = k.split(":", 1)[0]
            prefixes[prefix] = prefixes.get(prefix, 0) + 1
        info = self.kv.info()
        stats = {k: info.get(k, 0) for k in ("replayed", "expired_lazy", "expired_active", "compactions")}
        return {"keys": info["keys"], "by_prefix": dict(sorted(prefixes.items())),
                "wal_bytes": info.get("wal_bytes", 0), "stats": stats,
                "mode": "remote" if isinstance(self.kv, KVClient) else "embedded",
                "url": self.kv.url if isinstance(self.kv, KVClient) else None}

    def dead_letters(self, limit: int) -> list[dict]:
        out = []
        for topic in self.broker.topics():
            if not topic.endswith(".dlq"):
                continue
            log_ = self.broker.topic(topic)
            for m in log_.read(max(0, log_.end_offset - limit), limit):
                out.append({"topic": topic, "offset": m.offset, "timestamp_ms": m.timestamp_ms,
                            "key": m.key, "value": m.value, "headers": m.headers})
        out.sort(key=lambda d: -d["timestamp_ms"])
        return out[:limit]

    def script_gateway(self, invoice_id: int, *, transient_failures: int, decline: bool) -> dict:
        """Development only: decide how the simulated gateway answers the next
        charge attempts for this invoice."""
        if not isinstance(self.gateway, SimulatedGateway):
            raise NotFoundError("gateway scripting is only available with the simulated gateway")
        repo.get_invoice(self.db, invoice_id)
        outcomes: list[Exception] = [TimeoutError("gateway timeout")] * transient_failures
        if decline:
            outcomes.append(PaymentDeclined("card reported stolen"))
        self.gateway.script(f"invoice-{invoice_id}", outcomes)
        return {"invoice_id": invoice_id, "scripted": [type(e).__name__ for e in outcomes]}

    # ---- scheduled jobs ------------------------------------------------- #
    def run_daily_jobs(self) -> dict:
        """Safe to run any number of times. KV "notice" markers stop repeat
        publishing, and the handlers' dedupe keys stop repeat notifications."""
        now = self.now()
        today = now.date()
        result: dict = repo.refresh_membership_statuses(self.db, today)
        self.search.index_members()              # statuses may have changed (expired, unfrozen)

        expiring = 0
        for ms in repo.memberships_expiring(self.db, today=today, within_days=self.settings.expiry_notice_days):
            marker = f"notice:expiring:{ms['id']}:{ms['end_date']}"
            if not self.kv.set(marker, 1, ex=(self.settings.expiry_notice_days + 1) * 86400, nx=True):
                continue
            days_left = (repo.parse_date(ms["end_date"]) - today).days
            self.publish("membership.expiring", {
                "membership_id": ms["id"], "member_id": ms["member_id"], "member_name": ms["full_name"],
                "plan": ms["plan_name"], "end_date": ms["end_date"], "days_left": days_left,
            }, key=f"member:{ms['member_id']}")
            expiring += 1

        inactive = 0
        for m in repo.inactive_members(self.db, today=today, days=self.settings.inactivity_days):
            marker = f"notice:inactive:{m['id']}:{m['last_seen']}"
            if not self.kv.set(marker, 1, ex=30 * 86400, nx=True):
                continue
            self.publish("member.inactive_5d", {"member_id": m["id"], "member_name": m["full_name"],
                                                "last_seen": m["last_seen"]}, key=f"member:{m['id']}")
            inactive += 1

        result.update(expiring_published=expiring, inactive_published=inactive,
                      occupancy=self.reconcile_occupancy())
        return result

    def _scheduler_loop(self) -> None:
        last_daily = 0.0
        while not self._stop.wait(60):
            try:
                self.reconcile_occupancy()
                if self.now().timestamp() - last_daily >= self.settings.scheduler_interval_seconds:
                    self.run_daily_jobs()
                    last_daily = self.now().timestamp()
            except Exception:
                log.exception("scheduled job failed")

    # ---- ops ------------------------------------------------------------ #
    def broker_status(self) -> dict:
        subs = []
        for s in self.broker._subs:
            subs.append({"group": s.group, "topic": s.topic, "committed": self.broker.committed(s.group, s.topic),
                         "lag": self.broker.lag(s.group, s.topic), **s.stats,
                         "last_error": repr(s.last_error) if s.last_error else None})
        topics = {t: self.broker.topic(t).end_offset for t in self.broker.topics()}
        return {"subscriptions": subs, "topics": topics}

    def close(self) -> None:
        self._stop.set()
        if self._scheduler is not None:
            self._scheduler.join(timeout=5)
        self.hardware.close()
        self.live.close()                   # before the broker: it reads the broker's logs
        self.broker.close()
        self.kv.close()
        self.db.close()
