"""
IronCore relational storage: plain `sqlite3`, no ORM.

* WAL journal mode (readers do not block the writer), foreign keys on,
  a busy timeout so short write conflicts wait instead of failing.
* One connection per thread. FastAPI runs sync endpoints in a thread pool,
  and broker workers have threads of their own.
* Writes go through `db.transaction()`, which uses BEGIN IMMEDIATE: it takes
  the write lock at the start, so two transactions cannot both read and then
  deadlock when they try to write.
* Schema changes are numbered migrations tracked in PRAGMA user_version.
* Every query is parameterized (`?` placeholders); no SQL is built from user
  input.

Times are stored as ISO-8601 text in the gym's local time
("2026-12-23T18:30:00"). Dates are "YYYY-MM-DD". That format sorts the same as
text and as time, so range queries are plain string comparisons.
"""
from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import threading
from datetime import date, datetime, timedelta
from typing import Any, Iterator, Optional

Row = dict[str, Any]


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #
class DatabaseError(Exception):
    """Base class for storage errors the API turns into HTTP responses."""


class NotFoundError(DatabaseError):
    pass


class ConflictError(DatabaseError):
    pass


class RuleViolation(DatabaseError):
    """A business rule refused the change (e.g. no freeze days left)."""


# --------------------------------------------------------------------------- #
# Schema
# --------------------------------------------------------------------------- #
MIGRATIONS: list[str] = [
    # 1: core schema
    """
    CREATE TABLE members (
        id          INTEGER PRIMARY KEY,
        full_name   TEXT NOT NULL CHECK (length(trim(full_name)) > 0),
        email       TEXT NOT NULL UNIQUE COLLATE NOCASE,
        phone       TEXT,
        joined_on   TEXT NOT NULL,
        status      TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'inactive')),
        created_at  TEXT NOT NULL
    );

    CREATE TABLE plans (
        id              INTEGER PRIMARY KEY,
        name            TEXT NOT NULL UNIQUE COLLATE NOCASE,
        price_cents     INTEGER NOT NULL CHECK (price_cents >= 0),
        duration_days   INTEGER NOT NULL CHECK (duration_days > 0),
        max_freeze_days INTEGER NOT NULL DEFAULT 0 CHECK (max_freeze_days >= 0),
        active          INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1))
    );

    CREATE TABLE memberships (
        id               INTEGER PRIMARY KEY,
        member_id        INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
        plan_id          INTEGER NOT NULL REFERENCES plans(id),
        start_date       TEXT NOT NULL,
        end_date         TEXT NOT NULL CHECK (end_date >= start_date),
        status           TEXT NOT NULL CHECK (status IN ('active', 'frozen', 'expired', 'cancelled')),
        frozen_until     TEXT,
        freeze_days_used INTEGER NOT NULL DEFAULT 0 CHECK (freeze_days_used >= 0),
        created_at       TEXT NOT NULL,
        CHECK ((status = 'frozen') = (frozen_until IS NOT NULL))
    );
    -- At most one current (active or frozen) membership per member.
    CREATE UNIQUE INDEX ux_memberships_current ON memberships(member_id)
        WHERE status IN ('active', 'frozen');
    CREATE INDEX ix_memberships_end ON memberships(status, end_date);

    CREATE TABLE invoices (
        id             INTEGER PRIMARY KEY,
        member_id      INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
        membership_id  INTEGER REFERENCES memberships(id) ON DELETE SET NULL,
        amount_cents   INTEGER NOT NULL CHECK (amount_cents >= 0),
        currency       TEXT NOT NULL DEFAULT 'INR',
        status         TEXT NOT NULL CHECK (status IN ('pending', 'paid', 'failed', 'void')),
        due_date       TEXT NOT NULL,
        paid_at        TEXT,
        attempts       INTEGER NOT NULL DEFAULT 0,
        failure_reason TEXT,
        created_at     TEXT NOT NULL
    );
    CREATE INDEX ix_invoices_member ON invoices(member_id, status);

    CREATE TABLE check_ins (
        id             INTEGER PRIMARY KEY,
        member_id      INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
        checked_in_at  TEXT NOT NULL,
        checked_out_at TEXT CHECK (checked_out_at IS NULL OR checked_out_at >= checked_in_at),
        method         TEXT NOT NULL CHECK (method IN ('qr', 'manual')),
        token_hash     TEXT UNIQUE          -- a QR token can create only one check-in
    );
    CREATE INDEX ix_check_ins_member ON check_ins(member_id, checked_in_at);
    CREATE INDEX ix_check_ins_time ON check_ins(checked_in_at);

    CREATE TABLE workouts (
        id             INTEGER PRIMARY KEY,
        member_id      INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
        performed_at   TEXT NOT NULL,
        kind           TEXT NOT NULL CHECK (kind IN ('lift', 'bodyweight')),
        exercise       TEXT,
        weight_kg      REAL,
        reps           INTEGER,
        body_weight_kg REAL,
        est_1rm_kg     REAL,
        is_pr          INTEGER NOT NULL DEFAULT 0 CHECK (is_pr IN (0, 1)),
        notes          TEXT,
        CHECK (
            (kind = 'lift' AND exercise IS NOT NULL AND weight_kg > 0 AND reps > 0)
            OR (kind = 'bodyweight' AND body_weight_kg > 0)
        )
    );
    CREATE INDEX ix_workouts_member ON workouts(member_id, kind, exercise, performed_at);

    -- Idempotency for event handlers: (consumer, event_id) is recorded in the
    -- same transaction as the handler's changes, so a redelivered event is
    -- detected and skipped.
    CREATE TABLE processed_events (
        consumer     TEXT NOT NULL,
        event_id     TEXT NOT NULL,
        processed_at TEXT NOT NULL,
        PRIMARY KEY (consumer, event_id)
    ) WITHOUT ROWID;

    -- Outbox of notifications to send. dedupe_key stops the same business
    -- fact (e.g. "membership 7 ends on 2027-01-01") producing two messages,
    -- even if it was published twice.
    CREATE TABLE notifications (
        id          INTEGER PRIMARY KEY,
        member_id   INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
        kind        TEXT NOT NULL,
        dedupe_key  TEXT NOT NULL UNIQUE,
        payload     TEXT NOT NULL,
        created_at  TEXT NOT NULL
    );

    CREATE TABLE audit_log (
        id          INTEGER PRIMARY KEY,
        event_id    TEXT NOT NULL UNIQUE,
        action      TEXT NOT NULL,
        member_id   INTEGER,
        details     TEXT NOT NULL,
        created_at  TEXT NOT NULL
    );
    CREATE INDEX ix_audit_member ON audit_log(member_id, created_at);
    """,
    # 2: login accounts. A member account is tied to exactly one member row;
    # staff accounts (owner, trainer) are not tied to any.
    """
    CREATE TABLE users (
        id            INTEGER PRIMARY KEY,
        username      TEXT NOT NULL UNIQUE COLLATE NOCASE CHECK (length(username) BETWEEN 3 AND 40),
        password_hash TEXT NOT NULL,
        role          TEXT NOT NULL CHECK (role IN ('owner', 'trainer', 'member')),
        member_id     INTEGER UNIQUE REFERENCES members(id) ON DELETE CASCADE,
        active        INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
        created_at    TEXT NOT NULL,
        last_login_at TEXT,
        CHECK ((role = 'member') = (member_id IS NOT NULL))
    );
    """,
    # 3: hardware. Devices authenticate with a secret (only its SHA-256 is
    # kept). Enrollments hold template *identifiers*, digested again before
    # storage (engine/biometric.py): never a fingerprint image or template.
    # check_ins is rebuilt (SQLite cannot change a CHECK constraint) to allow
    # method 'biometric' and to record which device admitted the member.
    """
    CREATE TABLE devices (
        id                INTEGER PRIMARY KEY,
        name              TEXT NOT NULL CHECK (length(name) BETWEEN 1 AND 80),
        branch            TEXT NOT NULL DEFAULT 'Main' CHECK (length(branch) BETWEEN 1 AND 80),
        kind              TEXT NOT NULL CHECK (kind IN ('biometric', 'qr_kiosk', 'turnstile')),
        secret_hash       TEXT NOT NULL,
        last_heartbeat_at TEXT,
        status            TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'disabled')),
        scans_total       INTEGER NOT NULL DEFAULT 0,
        scans_denied      INTEGER NOT NULL DEFAULT 0,
        last_scan_at      TEXT,
        created_at        TEXT NOT NULL
    );

    CREATE TABLE biometric_enrollments (
        id              INTEGER PRIMARY KEY,
        member_id       INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
        device_user_pin TEXT NOT NULL UNIQUE CHECK (device_user_pin GLOB '[0-9]*'
                                                    AND length(device_user_pin) BETWEEN 1 AND 9),
        template_hash   TEXT NOT NULL UNIQUE CHECK (length(template_hash) = 64),
        finger_label    TEXT NOT NULL CHECK (length(finger_label) BETWEEN 1 AND 40),
        created_at      TEXT NOT NULL,
        UNIQUE (member_id, finger_label)
    );

    CREATE TABLE check_ins_v3 (
        id             INTEGER PRIMARY KEY,
        member_id      INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
        checked_in_at  TEXT NOT NULL,
        checked_out_at TEXT CHECK (checked_out_at IS NULL OR checked_out_at >= checked_in_at),
        method         TEXT NOT NULL CHECK (method IN ('qr', 'manual', 'biometric')),
        token_hash     TEXT UNIQUE,         -- a QR token can create only one check-in
        device_id      INTEGER REFERENCES devices(id) ON DELETE SET NULL
    );
    INSERT INTO check_ins_v3 (id, member_id, checked_in_at, checked_out_at, method, token_hash)
        SELECT id, member_id, checked_in_at, checked_out_at, method, token_hash FROM check_ins;
    DROP TABLE check_ins;
    ALTER TABLE check_ins_v3 RENAME TO check_ins;
    CREATE INDEX ix_check_ins_member ON check_ins(member_id, checked_in_at);
    CREATE INDEX ix_check_ins_time ON check_ins(checked_in_at);
    """,
]


def iso(dt: datetime) -> str:
    return dt.replace(microsecond=0).isoformat()


def parse_dt(text: Optional[str]) -> Optional[datetime]:
    return None if text is None else datetime.fromisoformat(text)


def parse_date(text: Optional[str]) -> Optional[date]:
    return None if text is None else date.fromisoformat(text)


# --------------------------------------------------------------------------- #
# Connection management
# --------------------------------------------------------------------------- #
class Database:
    def __init__(self, path: str | os.PathLike) -> None:
        self.path = os.fspath(path)
        parent = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(parent, exist_ok=True)
        self._local = threading.local()
        self._all: list[sqlite3.Connection] = []
        self._all_lock = threading.Lock()
        self._closed = False
        self.migrate()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, isolation_level=None,   # autocommit; transactions are explicit
                               check_same_thread=False, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA synchronous=NORMAL")   # with WAL: durable at each checkpoint, safe from corruption
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    @property
    def conn(self) -> sqlite3.Connection:
        if self._closed:
            raise DatabaseError("database is closed")
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = self._connect()
            self._local.conn = conn
            with self._all_lock:
                self._all.append(conn)
        return conn

    @contextlib.contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """BEGIN IMMEDIATE ... COMMIT, or ROLLBACK if an exception escapes.
        Nested use joins the outer transaction."""
        conn = self.conn
        if conn.in_transaction:
            yield conn
            return
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")

    def query(self, sql: str, params: tuple | dict = ()) -> list[Row]:
        return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def query_one(self, sql: str, params: tuple | dict = ()) -> Optional[Row]:
        row = self.conn.execute(sql, params).fetchone()
        return None if row is None else dict(row)

    def migrate(self) -> int:
        conn = self._connect()   # a private connection: executescript commits as it goes
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            for i, script in enumerate(MIGRATIONS[version:], start=version + 1):
                conn.executescript(f"BEGIN IMMEDIATE;\n{script}\nPRAGMA user_version = {i};\nCOMMIT;")
            return len(MIGRATIONS)
        finally:
            conn.close()

    def close(self) -> None:
        self._closed = True
        with self._all_lock:
            for c in self._all:
                c.close()
            self._all.clear()


def _one(db: Database, sql: str, params: tuple, what: str) -> Row:
    row = db.query_one(sql, params)
    if row is None:
        raise NotFoundError(f"{what} not found")
    return row


# --------------------------------------------------------------------------- #
# Members
# --------------------------------------------------------------------------- #
def create_member(db: Database, *, full_name: str, email: str, phone: Optional[str],
                  joined_on: date, now: datetime) -> Row:
    try:
        with db.transaction() as c:
            cur = c.execute(
                "INSERT INTO members (full_name, email, phone, joined_on, created_at) VALUES (?, ?, ?, ?, ?)",
                (full_name.strip(), email.strip(), phone, joined_on.isoformat(), iso(now)))
    except sqlite3.IntegrityError as exc:
        if "UNIQUE" in str(exc):
            raise ConflictError(f"a member with email {email!r} already exists") from None
        raise
    return get_member(db, cur.lastrowid)


def get_member(db: Database, member_id: int) -> Row:
    return _one(db, "SELECT * FROM members WHERE id = ?", (member_id,), f"member {member_id}")


def list_members(db: Database, *, q: Optional[str] = None, status: Optional[str] = None,
                 limit: int = 50, offset: int = 0) -> list[Row]:
    where, params = [], []
    if q:
        where.append("(full_name LIKE ? ESCAPE '\\' OR email LIKE ? ESCAPE '\\')")
        like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        params += [like, like]
    if status:
        where.append("status = ?")
        params.append(status)
    sql = ("SELECT m.*, ms.id AS membership_id, ms.status AS membership_status, ms.end_date AS membership_end, "
           "p.name AS plan_name FROM members m "
           "LEFT JOIN memberships ms ON ms.member_id = m.id AND ms.status IN ('active', 'frozen') "
           "LEFT JOIN plans p ON p.id = ms.plan_id")
    if where:
        sql += " WHERE " + " AND ".join(w.replace("full_name", "m.full_name").replace("email", "m.email")
                                        .replace("status =", "m.status =") for w in where)
    sql += " ORDER BY m.id LIMIT ? OFFSET ?"
    return db.query(sql, (*params, limit, offset))


# --------------------------------------------------------------------------- #
# Plans
# --------------------------------------------------------------------------- #
def create_plan(db: Database, *, name: str, price_cents: int, duration_days: int,
                max_freeze_days: int = 0) -> Row:
    try:
        with db.transaction() as c:
            cur = c.execute(
                "INSERT INTO plans (name, price_cents, duration_days, max_freeze_days) VALUES (?, ?, ?, ?)",
                (name.strip(), price_cents, duration_days, max_freeze_days))
    except sqlite3.IntegrityError as exc:
        if "UNIQUE" in str(exc):
            raise ConflictError(f"a plan named {name!r} already exists") from None
        raise
    return get_plan(db, cur.lastrowid)


def get_plan(db: Database, plan_id: int) -> Row:
    return _one(db, "SELECT * FROM plans WHERE id = ?", (plan_id,), f"plan {plan_id}")


def list_plans(db: Database, *, active_only: bool = True) -> list[Row]:
    sql = "SELECT * FROM plans" + (" WHERE active = 1" if active_only else "") + " ORDER BY price_cents"
    return db.query(sql)


# --------------------------------------------------------------------------- #
# Memberships and invoices
# --------------------------------------------------------------------------- #
def create_membership(db: Database, *, member_id: int, plan_id: int, start_date: date,
                      now: datetime) -> tuple[Row, Row]:
    """Create the membership and its first invoice in one transaction."""
    with db.transaction() as c:
        get_member(db, member_id)
        plan = get_plan(db, plan_id)
        if not plan["active"]:
            raise RuleViolation(f"plan {plan_id} is not on sale")
        end = start_date + timedelta(days=plan["duration_days"])
        try:
            cur = c.execute(
                "INSERT INTO memberships (member_id, plan_id, start_date, end_date, status, created_at) "
                "VALUES (?, ?, ?, ?, 'active', ?)",
                (member_id, plan_id, start_date.isoformat(), end.isoformat(), iso(now)))
        except sqlite3.IntegrityError as exc:
            if "UNIQUE" in str(exc):
                raise ConflictError(f"member {member_id} already has a current membership") from None
            raise
        membership_id = cur.lastrowid
        inv = c.execute(
            "INSERT INTO invoices (member_id, membership_id, amount_cents, status, due_date, created_at) "
            "VALUES (?, ?, ?, 'pending', ?, ?)",
            (member_id, membership_id, plan["price_cents"], start_date.isoformat(), iso(now)))
        return get_membership(db, membership_id), get_invoice(db, inv.lastrowid)


def get_membership(db: Database, membership_id: int) -> Row:
    return _one(db, "SELECT * FROM memberships WHERE id = ?", (membership_id,), f"membership {membership_id}")


def current_membership(db: Database, member_id: int) -> Optional[Row]:
    return db.query_one(
        "SELECT * FROM memberships WHERE member_id = ? AND status IN ('active', 'frozen')", (member_id,))


def latest_membership(db: Database, member_id: int) -> Optional[Row]:
    """The current membership, or the most recent past one if none is current."""
    return db.query_one(
        "SELECT ms.*, p.name AS plan_name, p.max_freeze_days FROM memberships ms JOIN plans p ON p.id = ms.plan_id "
        "WHERE ms.member_id = ? ORDER BY (ms.status IN ('active', 'frozen')) DESC, ms.end_date DESC LIMIT 1",
        (member_id,))


def list_invoices(db: Database, member_id: int) -> list[Row]:
    return db.query("SELECT * FROM invoices WHERE member_id = ? ORDER BY id DESC", (member_id,))


def freeze_membership(db: Database, membership_id: int, *, days: int, today: date) -> Row:
    """Pause a membership for `days` days. The end date moves out by the same
    amount, and the days count against the plan's freeze allowance."""
    if days <= 0:
        raise RuleViolation("freeze days must be positive")
    with db.transaction() as c:
        m = get_membership(db, membership_id)
        if m["status"] != "active":
            raise RuleViolation(f"only an active membership can be frozen (status is {m['status']})")
        plan = get_plan(db, m["plan_id"])
        left = plan["max_freeze_days"] - m["freeze_days_used"]
        if days > left:
            raise RuleViolation(f"plan allows {left} more freeze day(s), requested {days}")
        new_end = parse_date(m["end_date"]) + timedelta(days=days)
        c.execute(
            "UPDATE memberships SET status = 'frozen', frozen_until = ?, end_date = ?, "
            "freeze_days_used = freeze_days_used + ? WHERE id = ?",
            ((today + timedelta(days=days)).isoformat(), new_end.isoformat(), days, membership_id))
    return get_membership(db, membership_id)


def refresh_membership_statuses(db: Database, today: date) -> dict[str, int]:
    """Unfreeze memberships whose freeze has ended, and expire memberships
    whose end date has passed. Safe to run any number of times."""
    t = today.isoformat()
    with db.transaction() as c:
        unfrozen = c.execute(
            "UPDATE memberships SET status = 'active', frozen_until = NULL "
            "WHERE status = 'frozen' AND frozen_until <= ?", (t,)).rowcount
        expired = c.execute(
            "UPDATE memberships SET status = 'expired' WHERE status = 'active' AND end_date < ?", (t,)).rowcount
    return {"unfrozen": unfrozen, "expired": expired}


def memberships_expiring(db: Database, *, today: date, within_days: int) -> list[Row]:
    return db.query(
        "SELECT ms.*, m.full_name, m.email, p.name AS plan_name FROM memberships ms "
        "JOIN members m ON m.id = ms.member_id JOIN plans p ON p.id = ms.plan_id "
        "WHERE ms.status = 'active' AND ms.end_date BETWEEN ? AND ? ORDER BY ms.end_date",
        (today.isoformat(), (today + timedelta(days=within_days)).isoformat()))


def get_invoice(db: Database, invoice_id: int) -> Row:
    return _one(db, "SELECT * FROM invoices WHERE id = ?", (invoice_id,), f"invoice {invoice_id}")


def mark_invoice_failed(db: Database, invoice_id: int, *, reason: str) -> Row:
    with db.transaction() as c:
        inv = get_invoice(db, invoice_id)
        if inv["status"] in ("paid", "void"):
            raise RuleViolation(f"invoice {invoice_id} is already {inv['status']}")
        c.execute("UPDATE invoices SET status = 'failed', attempts = attempts + 1, failure_reason = ? "
                  "WHERE id = ?", (reason, invoice_id))
    return get_invoice(db, invoice_id)


def record_payment_attempt(db: Database, invoice_id: int, *, success: bool, now: datetime,
                           reason: Optional[str] = None) -> Row:
    with db.transaction() as c:
        if success:
            c.execute("UPDATE invoices SET status = 'paid', paid_at = ?, attempts = attempts + 1, "
                      "failure_reason = NULL WHERE id = ? AND status != 'paid'", (iso(now), invoice_id))
        else:
            c.execute("UPDATE invoices SET attempts = attempts + 1, failure_reason = ? "
                      "WHERE id = ? AND status != 'paid'", (reason, invoice_id))
    return get_invoice(db, invoice_id)


# --------------------------------------------------------------------------- #
# Check-ins
# --------------------------------------------------------------------------- #
def record_check_in(db: Database, *, member_id: int, at: datetime, method: str,
                    token_hash: Optional[str] = None, checked_out_at: Optional[datetime] = None,
                    device_id: Optional[int] = None) -> Row:
    try:
        with db.transaction() as c:
            cur = c.execute(
                "INSERT INTO check_ins (member_id, checked_in_at, method, token_hash, checked_out_at, device_id) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (member_id, iso(at), method, token_hash, None if checked_out_at is None else iso(checked_out_at),
                 device_id))
    except sqlite3.IntegrityError as exc:
        if "token_hash" in str(exc):
            raise ConflictError("this QR token was already used") from None
        if "FOREIGN KEY" in str(exc):
            raise NotFoundError(f"member {member_id} not found") from None
        raise
    return db.query_one("SELECT * FROM check_ins WHERE id = ?", (cur.lastrowid,))


def check_out(db: Database, *, member_id: int, at: datetime) -> Optional[Row]:
    """Close the member's latest open check-in. Returns None if there is none."""
    with db.transaction() as c:
        row = c.execute(
            "SELECT id FROM check_ins WHERE member_id = ? AND checked_out_at IS NULL "
            "ORDER BY checked_in_at DESC LIMIT 1", (member_id,)).fetchone()
        if row is None:
            return None
        c.execute("UPDATE check_ins SET checked_out_at = ? WHERE id = ?", (iso(at), row["id"]))
    return db.query_one("SELECT * FROM check_ins WHERE id = ?", (row["id"],))


def check_in_times(db: Database, member_id: int, *, since: datetime) -> list[datetime]:
    rows = db.query("SELECT checked_in_at FROM check_ins WHERE member_id = ? AND checked_in_at >= ? "
                    "ORDER BY checked_in_at", (member_id, iso(since)))
    return [parse_dt(r["checked_in_at"]) for r in rows]


def visits_between(db: Database, start: datetime, end: datetime) -> list[tuple[datetime, Optional[datetime]]]:
    rows = db.query("SELECT checked_in_at, checked_out_at FROM check_ins "
                    "WHERE checked_in_at >= ? AND checked_in_at < ? ORDER BY checked_in_at",
                    (iso(start), iso(end)))
    return [(parse_dt(r["checked_in_at"]), parse_dt(r["checked_out_at"])) for r in rows]


def visit_number(db: Database, *, member_id: int, check_in_id: int) -> int:
    """How many visits the member had up to and including this check-in. The
    answer does not change later, so a redelivered event gets the same number."""
    row = db.query_one("SELECT COUNT(*) AS n FROM check_ins WHERE member_id = ? AND id <= ?",
                       (member_id, check_in_id))
    return row["n"]


def inactive_members(db: Database, *, today: date, days: int) -> list[Row]:
    """Members with an active membership and no visit in the last `days` days.
    For members who never visited, the join date counts as their last visit."""
    cutoff = (today - timedelta(days=days - 1)).isoformat()
    return db.query(
        "SELECT m.id, m.full_name, m.email, "
        "       COALESCE(substr(MAX(c.checked_in_at), 1, 10), m.joined_on) AS last_seen "
        "FROM members m "
        "JOIN memberships ms ON ms.member_id = m.id AND ms.status = 'active' "
        "LEFT JOIN check_ins c ON c.member_id = m.id "
        "GROUP BY m.id HAVING last_seen < ? ORDER BY last_seen", (cutoff,))


def count_open_check_ins(db: Database, *, since: datetime) -> int:
    row = db.query_one("SELECT COUNT(DISTINCT member_id) AS n FROM check_ins "
                       "WHERE checked_out_at IS NULL AND checked_in_at >= ?", (iso(since),))
    return row["n"]


# --------------------------------------------------------------------------- #
# Devices and biometric enrollments
# --------------------------------------------------------------------------- #
DEVICE_COLUMNS = ("id, name, branch, kind, last_heartbeat_at, status, scans_total, scans_denied, "
                  "last_scan_at, created_at")


def create_device(db: Database, *, name: str, branch: str, kind: str, secret_hash: str, now: datetime) -> Row:
    with db.transaction() as c:
        cur = c.execute("INSERT INTO devices (name, branch, kind, secret_hash, created_at) VALUES (?, ?, ?, ?, ?)",
                        (name, branch, kind, secret_hash, iso(now)))
    return get_device(db, cur.lastrowid)


def get_device(db: Database, device_id: int) -> Row:
    """The device without its secret hash."""
    return _one(db, f"SELECT {DEVICE_COLUMNS} FROM devices WHERE id = ?", (device_id,), f"device {device_id}")


def device_credentials(db: Database, device_id: int) -> Optional[Row]:
    """The device including its secret hash, for authentication only."""
    return db.query_one("SELECT id, name, kind, status, secret_hash FROM devices WHERE id = ?", (device_id,))


def list_devices(db: Database) -> list[Row]:
    return db.query(f"SELECT {DEVICE_COLUMNS} FROM devices ORDER BY branch, name, id")


def device_ids(db: Database) -> list[int]:
    return [r["id"] for r in db.query("SELECT id FROM devices")]


def set_device_status(db: Database, device_id: int, status: str) -> Row:
    with db.transaction() as c:
        if c.execute("UPDATE devices SET status = ? WHERE id = ?", (status, device_id)).rowcount == 0:
            raise NotFoundError(f"device {device_id} not found")
    return get_device(db, device_id)


def touch_device_heartbeat(db: Database, device_id: int, at: datetime) -> None:
    with db.transaction() as c:
        c.execute("UPDATE devices SET last_heartbeat_at = ? WHERE id = ?", (iso(at), device_id))


def record_device_scan(db: Database, device_id: int, *, allowed: bool, at: datetime) -> None:
    with db.transaction() as c:
        c.execute("UPDATE devices SET scans_total = scans_total + 1, scans_denied = scans_denied + ?, "
                  "last_scan_at = ? WHERE id = ?", (0 if allowed else 1, iso(at), device_id))


ENROLLMENT_COLUMNS = ("e.id, e.member_id, m.full_name AS member_name, e.device_user_pin, e.finger_label, "
                      "e.created_at")


def create_enrollment(db: Database, *, member_id: int, finger_label: str, template_digest: str,
                      device_user_pin: Optional[str], now: datetime) -> Row:
    """Enroll one finger. Without a PIN the next free one is assigned
    (from 1001, the way access controllers number their users)."""
    try:
        with db.transaction() as c:
            if c.execute("SELECT 1 FROM members WHERE id = ?", (member_id,)).fetchone() is None:
                raise NotFoundError(f"member {member_id} not found")
            if device_user_pin is None:
                top = c.execute("SELECT MAX(CAST(device_user_pin AS INTEGER)) FROM biometric_enrollments"
                                ).fetchone()[0]
                device_user_pin = str(max(1000, top or 0) + 1)
            cur = c.execute(
                "INSERT INTO biometric_enrollments (member_id, device_user_pin, template_hash, finger_label, "
                "created_at) VALUES (?, ?, ?, ?, ?)",
                (member_id, device_user_pin, template_digest, finger_label, iso(now)))
    except sqlite3.IntegrityError as exc:
        text = str(exc)
        if "device_user_pin" in text:
            raise ConflictError(f"device user PIN {device_user_pin} is already enrolled") from None
        if "template_hash" in text:
            raise ConflictError("this fingerprint is already enrolled") from None
        if "finger_label" in text:
            raise ConflictError(f"member {member_id} already has a '{finger_label}' enrollment") from None
        raise
    return get_enrollment(db, cur.lastrowid)


def get_enrollment(db: Database, enrollment_id: int) -> Row:
    return _one(db, f"SELECT {ENROLLMENT_COLUMNS} FROM biometric_enrollments e JOIN members m ON m.id = e.member_id "
                    "WHERE e.id = ?", (enrollment_id,), f"enrollment {enrollment_id}")


def list_enrollments(db: Database, *, member_id: Optional[int] = None) -> list[Row]:
    sql = f"SELECT {ENROLLMENT_COLUMNS} FROM biometric_enrollments e JOIN members m ON m.id = e.member_id"
    if member_id is not None:
        return db.query(sql + " WHERE e.member_id = ? ORDER BY e.id", (member_id,))
    return db.query(sql + " ORDER BY e.id")


def find_enrollment(db: Database, *, pin: Optional[str] = None, digest: Optional[str] = None) -> Optional[Row]:
    """Lookup for the gate: includes the stored template digest."""
    where, arg = ("e.device_user_pin = ?", pin) if pin is not None else ("e.template_hash = ?", digest)
    return db.query_one(f"SELECT {ENROLLMENT_COLUMNS}, e.template_hash FROM biometric_enrollments e "
                        f"JOIN members m ON m.id = e.member_id WHERE {where}", (arg,))


def delete_enrollment(db: Database, enrollment_id: int) -> Row:
    row = get_enrollment(db, enrollment_id)
    with db.transaction() as c:
        c.execute("DELETE FROM biometric_enrollments WHERE id = ?", (enrollment_id,))
    return row


# --------------------------------------------------------------------------- #
# Workouts
# --------------------------------------------------------------------------- #
def estimate_1rm(weight_kg: float, reps: int) -> float:
    """Epley formula: 1RM = w * (1 + reps / 30). For a single rep it is the weight itself."""
    return weight_kg if reps == 1 else weight_kg * (1 + reps / 30)


def log_workout(db: Database, *, member_id: int, performed_at: datetime, kind: str,
                exercise: Optional[str] = None, weight_kg: Optional[float] = None,
                reps: Optional[int] = None, body_weight_kg: Optional[float] = None,
                notes: Optional[str] = None) -> Row:
    """Log a lift or a body-weight entry. A lift is a PR when its estimated
    1RM beats the member's best for that exercise so far. That lets 100 kg x 5
    count as a PR over 110 kg x 1."""
    with db.transaction() as c:
        get_member(db, member_id)
        est = previous = None
        is_pr = False
        if kind == "lift":
            exercise = (exercise or "").strip().lower()
            est = round(estimate_1rm(weight_kg, reps), 2)
            prev = c.execute("SELECT MAX(est_1rm_kg) FROM workouts WHERE member_id = ? AND kind = 'lift' "
                             "AND exercise = ?", (member_id, exercise)).fetchone()[0]
            previous = prev
            is_pr = prev is None or est > prev
        try:
            cur = c.execute(
                "INSERT INTO workouts (member_id, performed_at, kind, exercise, weight_kg, reps, "
                "body_weight_kg, est_1rm_kg, is_pr, notes) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (member_id, iso(performed_at), kind, exercise, weight_kg, reps, body_weight_kg,
                 est, int(is_pr), notes))
        except sqlite3.IntegrityError as exc:
            raise RuleViolation(f"invalid workout: {exc}") from None
        row = db.query_one("SELECT * FROM workouts WHERE id = ?", (cur.lastrowid,))
    row["is_pr"] = bool(row["is_pr"])
    row["previous_best_1rm_kg"] = previous
    return row


# --------------------------------------------------------------------------- #
# Idempotency, notifications, audit
# --------------------------------------------------------------------------- #
def claim_event(db: Database, *, consumer: str, event_id: str, now: datetime) -> bool:
    """Record that `consumer` handled `event_id`. Returns False if it already
    had. Call this inside the handler's transaction, so the record and the
    handler's changes commit or roll back together."""
    cur = db.conn.execute(
        "INSERT OR IGNORE INTO processed_events (consumer, event_id, processed_at) VALUES (?, ?, ?)",
        (consumer, event_id, iso(now)))
    return cur.rowcount == 1


def add_notification(db: Database, *, member_id: int, kind: str, dedupe_key: str,
                     payload: dict, now: datetime) -> bool:
    cur = db.conn.execute(
        "INSERT OR IGNORE INTO notifications (member_id, kind, dedupe_key, payload, created_at) "
        "VALUES (?, ?, ?, ?, ?)", (member_id, kind, dedupe_key, json.dumps(payload), iso(now)))
    return cur.rowcount == 1


def list_notifications(db: Database, *, member_id: Optional[int] = None) -> list[Row]:
    sql = "SELECT * FROM notifications" + (" WHERE member_id = ?" if member_id is not None else "") + " ORDER BY id"
    rows = db.query(sql, (member_id,) if member_id is not None else ())
    for r in rows:
        r["payload"] = json.loads(r["payload"])
    return rows


def add_audit(db: Database, *, event_id: str, action: str, member_id: Optional[int],
              details: dict, now: datetime) -> bool:
    cur = db.conn.execute(
        "INSERT OR IGNORE INTO audit_log (event_id, action, member_id, details, created_at) "
        "VALUES (?, ?, ?, ?, ?)", (event_id, action, member_id, json.dumps(details), iso(now)))
    return cur.rowcount == 1


def list_audit(db: Database, *, member_id: Optional[int] = None, limit: int = 100) -> list[Row]:
    if member_id is None:
        rows = db.query("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,))
    else:
        rows = db.query("SELECT * FROM audit_log WHERE member_id = ? ORDER BY id DESC LIMIT ?", (member_id, limit))
    for r in rows:
        r["details"] = json.loads(r["details"])
    return rows


def list_workouts(db: Database, member_id: int, *, limit: int = 100) -> list[Row]:
    rows = db.query("SELECT * FROM workouts WHERE member_id = ? ORDER BY performed_at DESC, id DESC LIMIT ?",
                    (member_id, limit))
    for r in rows:
        r["is_pr"] = bool(r["is_pr"])
    return rows


def personal_bests(db: Database, member_id: int) -> list[Row]:
    """The best estimated 1RM per exercise, and the set that achieved it."""
    return db.query(
        "SELECT w.exercise, w.weight_kg, w.reps, w.est_1rm_kg, w.performed_at FROM workouts w "
        "WHERE w.member_id = ? AND w.kind = 'lift' AND w.est_1rm_kg = ("
        "  SELECT MAX(est_1rm_kg) FROM workouts x WHERE x.member_id = w.member_id AND x.kind = 'lift' "
        "  AND x.exercise = w.exercise) "
        "GROUP BY w.exercise ORDER BY w.est_1rm_kg DESC", (member_id,))


# --------------------------------------------------------------------------- #
# Users (login accounts)
# --------------------------------------------------------------------------- #
USER_ROLES = ("owner", "trainer", "member")


def create_user(db: Database, *, username: str, password_hash: str, role: str,
                member_id: Optional[int], now: datetime) -> Row:
    if role not in USER_ROLES:
        raise RuleViolation(f"unknown role {role!r}")
    if (role == "member") != (member_id is not None):
        raise RuleViolation("a member account needs member_id; staff accounts must not have one")
    try:
        with db.transaction() as c:
            if member_id is not None:
                get_member(db, member_id)
            cur = c.execute(
                "INSERT INTO users (username, password_hash, role, member_id, created_at) VALUES (?, ?, ?, ?, ?)",
                (username.strip(), password_hash, role, member_id, iso(now)))
    except sqlite3.IntegrityError as exc:
        if "users.username" in str(exc):
            raise ConflictError(f"username {username!r} is taken") from None
        if "users.member_id" in str(exc):
            raise ConflictError(f"member {member_id} already has a login") from None
        raise RuleViolation(f"invalid user: {exc}") from None
    return get_user(db, cur.lastrowid)


def get_user(db: Database, user_id: int) -> Row:
    return _one(db, "SELECT * FROM users WHERE id = ?", (user_id,), f"user {user_id}")


def find_user(db: Database, username: str) -> Optional[Row]:
    return db.query_one("SELECT * FROM users WHERE username = ?", (username.strip(),))


def list_users(db: Database) -> list[Row]:
    return db.query("SELECT id, username, role, member_id, active, created_at, last_login_at FROM users ORDER BY id")


def count_users(db: Database) -> int:
    return db.query_one("SELECT COUNT(*) AS n FROM users")["n"]


def touch_login(db: Database, user_id: int, now: datetime) -> None:
    db.conn.execute("UPDATE users SET last_login_at = ? WHERE id = ?", (iso(now), user_id))
