"""
IronCore auth, standard library only: hashlib.scrypt, hmac, secrets, base64.

Passwords
---------
    scrypt$<n>$<r>$<p>$<salt b64>$<hash b64>

scrypt is a memory-hard key-derivation function: each guess costs about
16 MiB of RAM and tens of milliseconds, which makes GPU brute force
expensive. Every password gets its own random 16-byte salt. The cost
parameters are stored in the hash, so they can be raised later without
breaking existing hashes. Comparisons use hmac.compare_digest (constant
time).

Sessions
--------
    token  = <session id> "." <HMAC-SHA256(secret_key, session id)>
    KV key = session:<sha256(session id)>  ->  user id     (TTL = session lifetime)

* The HMAC lets the server reject a forged or garbled token without a store
  lookup, and changing the secret key invalidates every token at once.
* The session itself lives in the Phase 1 KVStore with a TTL, so logout is a
  DEL and takes effect immediately; expiry is automatic.
* The KV store keeps only a hash of the session id, so a copy of the WAL
  contains nothing a client could use.
* Each request reloads the user row, so deactivating an account or changing
  a role applies at once, even to sessions already issued.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

from db import database as repo
from db.database import Database
from engine.kv_server import KVStore

log = logging.getLogger("ironcore.auth")

STAFF_ROLES = frozenset({"owner", "trainer"})
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2 ** 14, 8, 1
MAX_FAILED_LOGINS = 10          # per username, per lockout window
LOCKOUT_SECONDS = 15 * 60


class AuthError(Exception):
    """401: missing, invalid, expired or revoked credentials."""


class Forbidden(Exception):
    """403: authenticated, but this role or account may not do this."""


class TooManyAttempts(Exception):
    """429: too many failed logins for this username."""


# --------------------------------------------------------------------------- #
# Password hashing
# --------------------------------------------------------------------------- #
def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def hash_password(password: str, *, n: int = SCRYPT_N, r: int = SCRYPT_R, p: int = SCRYPT_P) -> str:
    if not password:
        raise ValueError("password must not be empty")
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=32,
                            maxmem=256 * 1024 * 1024)
    return f"scrypt${n}${r}${p}${_b64(salt)}${_b64(digest)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt, digest = stored.split("$")
        if scheme != "scrypt":
            return False
        expected = _unb64(digest)
        actual = hashlib.scrypt(password.encode("utf-8"), salt=_unb64(salt), n=int(n), r=int(r), p=int(p),
                                dklen=len(expected), maxmem=256 * 1024 * 1024)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


# A real hash to check against when the username does not exist, so a failed
# login takes the same time whether or not the account exists.
_DUMMY_HASH: Optional[str] = None


def _dummy_hash() -> str:
    global _DUMMY_HASH
    if _DUMMY_HASH is None:
        _DUMMY_HASH = hash_password(secrets.token_urlsafe(16))
    return _DUMMY_HASH


# --------------------------------------------------------------------------- #
# Principal and access rules
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Principal:
    user_id: int
    username: str
    role: str
    member_id: Optional[int]

    @property
    def is_staff(self) -> bool:
        return self.role in STAFF_ROLES

    def require_roles(self, *roles: str) -> "Principal":
        if self.role not in roles:
            raise Forbidden(f"requires role {' or '.join(roles)}")
        return self

    def require_member_access(self, member_id: int) -> "Principal":
        """Staff can reach any member; a member can reach only their own record."""
        if not self.is_staff and self.member_id != member_id:
            raise Forbidden("members can only access their own data")
        return self


# --------------------------------------------------------------------------- #
# Sessions
# --------------------------------------------------------------------------- #
def load_or_create_secret(path: str) -> bytes:
    """The signing key lives next to the data, so tokens stay valid across
    restarts. Set IRONCORE_SECRET_KEY in production instead of using this file."""
    if os.path.exists(path):
        with open(path, "rb") as f:
            return f.read()
    key = secrets.token_bytes(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(key)
    return key


class AuthService:
    def __init__(self, db: Database, kv: KVStore, *, secret_key: bytes, session_ttl_seconds: int,
                 clock, password_cost: int = SCRYPT_N) -> None:
        if len(secret_key) < 16:
            raise ValueError("secret key must be at least 16 bytes")
        self.db, self.kv = db, kv
        self._key = secret_key
        self.session_ttl = session_ttl_seconds
        self.now = clock
        self.password_cost = password_cost

    # ---- tokens ------------------------------------------------------------
    def _sign(self, sid: str) -> str:
        return _b64(hmac.new(self._key, sid.encode("ascii"), hashlib.sha256).digest())

    @staticmethod
    def _session_key(sid: str) -> str:
        return "session:" + hashlib.sha256(sid.encode("ascii")).hexdigest()

    def _split(self, token: str) -> str:
        sid, sep, sig = token.partition(".")
        if not sep or not sid or not hmac.compare_digest(self._sign(sid), sig):
            raise AuthError("invalid token")
        return sid

    def issue_session(self, user: dict) -> dict:
        sid = secrets.token_urlsafe(32)
        self.kv.set(self._session_key(sid), str(user["id"]), ex=self.session_ttl)
        repo.touch_login(self.db, user["id"], self.now())
        return {"access_token": f"{sid}.{self._sign(sid)}", "token_type": "bearer",
                "expires_in": self.session_ttl,
                "expires_at": self.now() + timedelta(seconds=self.session_ttl)}

    def authenticate(self, token: str) -> Principal:
        sid = self._split(token)
        raw = self.kv.get(self._session_key(sid))
        if raw is None:
            raise AuthError("session expired or revoked")
        user = self.db.query_one("SELECT * FROM users WHERE id = ?", (int(raw),))
        if user is None or not user["active"]:
            self.kv.delete(self._session_key(sid))
            raise AuthError("account is disabled")
        return Principal(user["id"], user["username"], user["role"], user["member_id"])

    def session_expires_in(self, token: str) -> int:
        return max(0, self.kv.ttl(self._session_key(self._split(token))))

    def revoke(self, token: str) -> bool:
        try:
            sid = self._split(token)
        except AuthError:
            return False
        return self.kv.delete(self._session_key(sid)) == 1

    # ---- login ---------------------------------------------------------------
    def login(self, username: str, password: str) -> tuple[dict, dict]:
        fail_key = f"auth:fail:{username.strip().lower()}"
        failures = int(self.kv.get(fail_key) or 0)
        if failures >= MAX_FAILED_LOGINS:
            raise TooManyAttempts(f"too many failed logins; try again in {max(self.kv.ttl(fail_key), 1)} s")

        user = repo.find_user(self.db, username)
        ok = verify_password(password, user["password_hash"] if user else _dummy_hash())
        if not ok or user is None or not user["active"]:
            # The first failure opens the lockout window; MULTI/EXEC keeps the
            # counter and its TTL together even against a remote KV server.
            self.kv.transact(lambda r: [("SET", fail_key, 0, "EX", LOCKOUT_SECONDS, "NX"),
                                        ("INCR", fail_key)])
            raise AuthError("invalid username or password")   # the same message whatever failed
        self.kv.delete(fail_key)
        return user, self.issue_session(user)

    def create_user(self, *, username: str, password: str, role: str, member_id: Optional[int]) -> dict:
        if len(password) < 8:
            raise ValueError("password must be at least 8 characters")
        user = repo.create_user(self.db, username=username, role=role, member_id=member_id, now=self.now(),
                                password_hash=hash_password(password, n=self.password_cost))
        return {k: user[k] for k in ("id", "username", "role", "member_id", "active", "created_at")}
