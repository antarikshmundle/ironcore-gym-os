#!/usr/bin/env python3
"""
IronCore KV: a Redis-style key-value engine built from scratch (stdlib only).

Layers, bottom to top:

    WriteAheadLog   append-only, CRC32-checked JSON-lines file: append, replay,
                    torn-tail repair and compaction (log rewrite)
    KVStore         thread-safe in-memory dict + TTLs
                      - lazy expiry: a key is checked when it is touched
                      - active expiry: a background "cron" thread pops a
                        min-heap of deadlines, so untouched keys still die
    RESP server     the Redis wire protocol over TCP (redis-cli can talk to it),
                    including MULTI/EXEC/DISCARD and WATCH optimistic locking
    KVClient        a small blocking RESP client (the pooled, thread-safe client
                    the API uses lives in engine/kv_client.py)
    CLI             python -m engine.kv_server  serve | cli | demo

How durability works
--------------------
Every change becomes a *record*. The record is written to the WAL first and
then applied to memory, both under one lock, so the log order is the same as
the order changes were applied. Records describe the resulting *state*, not
the command:

    INCR counter          ->  {"op":"set","k":"counter","v":"8","x":null}
    EXPIRE k 30           ->  {"op":"pexpireat","k":"k","t":1766480000000}

so replaying the log gives the same result whenever it runs, and a TTL keeps
counting down while the process is stopped.

On-disk line format:   <crc32 as 8 hex digits> <compact JSON>\\n
"""
from __future__ import annotations

import argparse
import fnmatch
import heapq
import json
import logging
import os
import re
import secrets
import shlex
import shutil
import socket
import sys
import tempfile
import threading
import time
import zlib
from typing import Callable, Iterable, Optional, Sequence

log = logging.getLogger("ironcore.kv")

FSYNC_ALWAYS = "always"      # fsync after every record: safest, slowest
FSYNC_EVERYSEC = "everysec"  # fsync once per second: at most ~1 s lost on power loss
FSYNC_NO = "no"              # leave it to the OS: fastest
FSYNC_POLICIES = (FSYNC_ALWAYS, FSYNC_EVERYSEC, FSYNC_NO)

INT64_MIN, INT64_MAX = -(2 ** 63), 2 ** 63 - 1
_INT_RE = re.compile(r"-?\d+")


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #
class KVError(Exception):
    """A command failed. The message is sent to RESP clients as `-ERR <msg>`."""


class NotIntegerError(KVError):
    def __init__(self) -> None:
        super().__init__("value is not an integer or out of range")


class WALCorruptionError(KVError):
    """The WAL is damaged somewhere other than its last record."""


class ProtocolError(KVError):
    """A client sent bytes that are not valid RESP."""


# --------------------------------------------------------------------------- #
# Record framing, shared by every on-disk log (KV WAL, broker topics)
# --------------------------------------------------------------------------- #
def encode_frame(record: dict) -> bytes:
    """One record as one line:  <crc32 as 8 hex digits> <compact JSON>\\n"""
    payload = json.dumps(record, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return b"%08x %s\n" % (zlib.crc32(payload), payload)


def decode_frame(line: bytes) -> dict:
    """Parse and verify one line. Raises ValueError if it is damaged."""
    if not line.endswith(b"\n"):
        raise ValueError("torn write (no trailing newline)")
    crc_hex, sep, payload = line[:-1].partition(b" ")
    if not sep or len(crc_hex) != 8:
        raise ValueError("malformed record header")
    if int(crc_hex, 16) != zlib.crc32(payload):
        raise ValueError("checksum mismatch")
    record = json.loads(payload)
    if not isinstance(record, dict):
        raise ValueError("record is not a JSON object")
    return record


# --------------------------------------------------------------------------- #
# Write-ahead log
# --------------------------------------------------------------------------- #
class WriteAheadLog:
    """An append-only record log stored as CRC-protected JSON lines."""

    def __init__(self, path: str | os.PathLike, fsync: str = FSYNC_EVERYSEC) -> None:
        if fsync not in FSYNC_POLICIES:
            raise ValueError(f"fsync must be one of {FSYNC_POLICIES}, got {fsync!r}")
        self.path = os.fspath(path)
        self.fsync_policy = fsync
        self.truncated_bytes = 0          # set by replay() when it cuts a torn tail
        self._lock = threading.Lock()     # protects the file handle
        self._fh = None
        self._unsynced = False

    # ---- encoding ------------------------------------------------------- #
    @staticmethod
    def encode(record: dict) -> bytes:
        return encode_frame(record)

    @staticmethod
    def decode(line: bytes) -> dict:
        """Parse one line. Raises ValueError if the line is damaged."""
        record = decode_frame(line)
        if "op" not in record:
            raise ValueError("record has no 'op'")
        return record

    # ---- recovery ------------------------------------------------------- #
    def replay(self) -> list[dict]:
        """Return every valid record in the file, oldest first.

        If the process crashed while writing, the last record can be partial
        or fail its checksum. That record was never acknowledged to a client,
        so it is cut off the file and recovery continues. Damage before the
        last record means real corruption, and replay raises
        WALCorruptionError instead of silently losing data.
        """
        self.truncated_bytes = 0
        if not os.path.exists(self.path):
            return []
        with open(self.path, "rb") as f:
            data = f.read()

        records: list[dict] = []
        offset, lineno = 0, 0
        while offset < len(data):
            nl = data.find(b"\n", offset)
            end = len(data) if nl == -1 else nl + 1
            lineno += 1
            try:
                records.append(self.decode(data[offset:end]))
            except ValueError as exc:  # also covers JSONDecodeError and UnicodeDecodeError
                if end == len(data):
                    self.truncated_bytes = len(data) - offset
                    log.warning("WAL %s: dropping torn final record (%d bytes): %s",
                                self.path, self.truncated_bytes, exc)
                    with open(self.path, "r+b") as f:
                        f.truncate(offset)
                        f.flush()
                        os.fsync(f.fileno())
                    break
                raise WALCorruptionError(
                    f"{self.path}: record {lineno} at byte {offset} is corrupt ({exc})"
                ) from exc
            offset = end
        return records

    # ---- writing -------------------------------------------------------- #
    def open(self) -> None:
        parent = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(parent, exist_ok=True)
        self._fh = open(self.path, "ab")

    def append(self, record: dict) -> None:
        line = self.encode(record)  # encode before taking the lock; bad values fail early
        with self._lock:
            if self._fh is None:
                raise KVError("WAL is closed")
            self._fh.write(line)
            self._fh.flush()  # into the OS page cache: survives a process crash
            if self.fsync_policy == FSYNC_ALWAYS:
                os.fsync(self._fh.fileno())  # onto the disk: survives a power loss
            else:
                self._unsynced = True

    def sync(self) -> None:
        with self._lock:
            if self._fh is not None and self._unsynced:
                os.fsync(self._fh.fileno())
                self._unsynced = False

    def rewrite(self, records: Iterable[dict]) -> None:
        """Replace the log with `records`. The swap is atomic: write a temp
        file, fsync it, then os.replace it over the old log. If the process
        crashes at any point, either the old log or the new one is on disk."""
        tmp = self.path + ".rewrite"
        with open(tmp, "wb") as f:
            for record in records:
                f.write(self.encode(record))
            f.flush()
            os.fsync(f.fileno())
        with self._lock:
            if self._fh is not None:
                self._fh.close()   # Windows cannot replace a file that is open
            os.replace(tmp, self.path)
            self._fsync_dir()
            self._fh = open(self.path, "ab")
            self._unsynced = False

    def size(self) -> int:
        try:
            return os.path.getsize(self.path)
        except FileNotFoundError:
            return 0

    def close(self) -> None:
        with self._lock:
            if self._fh is not None:
                self._fh.flush()
                os.fsync(self._fh.fileno())
                self._fh.close()
                self._fh = None

    def _fsync_dir(self) -> None:
        """Make the rename itself durable. POSIX only: Windows cannot open a
        directory to fsync it."""
        if os.name == "nt":
            return
        fd = os.open(os.path.dirname(os.path.abspath(self.path)), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


# --------------------------------------------------------------------------- #
# The store
# --------------------------------------------------------------------------- #
def _check_key(key) -> str:
    if not isinstance(key, str):
        raise TypeError(f"keys must be str, got {type(key).__name__}")
    return key


def _to_value(value) -> str:
    """Values are strings, as in Redis. Numbers are stored as their text."""
    if isinstance(value, str):
        return value
    if isinstance(value, bytes):
        return value.decode("utf-8")
    if isinstance(value, bool):
        raise TypeError("bool values are ambiguous; store '1'/'0' explicitly")
    if isinstance(value, (int, float)):
        return repr(value) if isinstance(value, float) else str(value)
    raise TypeError(f"values must be str/bytes/int/float, got {type(value).__name__}")


def _parse_int(text: str) -> int:
    if not _INT_RE.fullmatch(text):
        raise NotIntegerError()
    n = int(text)
    if not INT64_MIN <= n <= INT64_MAX:
        raise NotIntegerError()
    return n


def _require_int(name: str, value) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be int, got {type(value).__name__}")
    return value


class KVStore:
    """A thread-safe in-memory string store with TTLs and optional WAL durability.

    Parameters
    ----------
    wal_path:   WAL file to replay at startup and append to. None = memory only.
    fsync:      "always" | "everysec" | "no"  (see FSYNC_* above)
    clock:      returns wall-clock seconds; tests swap in a fake clock.
                Deadlines are absolute wall-clock ms so they survive restarts.
    background: start the cron thread (active expiry, everysec fsync,
                automatic compaction).
    hz:         cron ticks per second.
    """

    def __init__(
        self,
        wal_path: str | os.PathLike | None = None,
        *,
        fsync: str = FSYNC_EVERYSEC,
        clock: Callable[[], float] = time.time,
        background: bool = True,
        hz: int = 10,
        expire_budget: int = 1000,
        compact_min_bytes: int = 4 * 1024 * 1024,
        compact_growth: float = 2.0,
    ) -> None:
        self._clock = clock
        self._lock = threading.RLock()
        self._data: dict[str, str] = {}
        self._expires: dict[str, int] = {}          # key -> deadline (epoch ms)
        self._heap: list[tuple[int, str]] = []      # (deadline, key); may hold stale entries
        self._closed = False
        self.expire_budget = expire_budget
        self.compact_min_bytes = compact_min_bytes
        self.compact_growth = compact_growth
        self.stats = {"replayed": 0, "expired_lazy": 0, "expired_active": 0, "compactions": 0}
        self._started = time.monotonic()

        # WATCH bookkeeping (optimistic locking for remote clients, see watch()).
        self._watchers: dict[str, set[int]] = {}    # key -> ids of sessions watching it
        self._watching: dict[int, set[str]] = {}    # session id -> keys it watches
        self._dirty: set[int] = set()               # sessions whose watched keys changed
        self._next_watch_id = 0

        self._wal: Optional[WriteAheadLog] = None
        if wal_path is not None:
            self._wal = WriteAheadLog(wal_path, fsync)
            self._recover()
            self._wal.open()
            self._wal_base_size = self._wal.size()

        self._stop = threading.Event()
        self._cron: Optional[threading.Thread] = None
        self._last_sync = time.monotonic()
        if background:
            self._hz = max(1, hz)
            self._cron = threading.Thread(target=self._cron_loop, name="kv-cron", daemon=True)
            self._cron.start()

    # ================================================================= #
    # Internals. Callers must hold self._lock.
    # ================================================================= #
    def _now_ms(self) -> int:
        return int(self._clock() * 1000)

    def _recover(self) -> None:
        records = self._wal.replay()
        for record in records:
            self._apply(record)
        self.stats["replayed"] = len(records)
        # Keys whose deadline passed while the process was down are dropped
        # now. No delete record is needed: their absolute deadline is in the
        # log, so the next replay drops them too.
        now = self._now_ms()
        for key in [k for k, at in self._expires.items() if at <= now]:
            self._remove(key)

    def _apply(self, r: dict) -> None:
        """Apply one record to memory. Used for live writes and for replay."""
        op = r["op"]
        if self._watchers:
            self._touch(r)
        if op == "set":
            key = r["k"]
            self._data[key] = r["v"]
            if r.get("x") is None:
                self._expires.pop(key, None)
            else:
                self._set_deadline(key, r["x"])
        elif op == "del":
            for key in r["k"]:
                self._remove(key)
        elif op == "pexpireat":
            if r["k"] in self._data:
                self._set_deadline(r["k"], r["t"])
        elif op == "persist":
            self._expires.pop(r["k"], None)
        elif op == "flushall":
            self._data.clear()
            self._expires.clear()
            self._heap.clear()
        else:
            raise WALCorruptionError(f"unknown WAL op {op!r}")

    def _touch(self, r: dict) -> None:
        """Mark every session watching a key this record changes as dirty.
        Every write goes through _apply, so expiry and FLUSHALL count too."""
        op = r["op"]
        if op == "flushall":
            self._dirty.update(self._watching)
            return
        if op not in ("set", "del", "pexpireat", "persist"):
            return  # _apply reports unknown ops
        for key in (r["k"] if op == "del" else [r["k"]]):
            self._dirty.update(self._watchers.get(key, ()))

    def _commit(self, record: dict) -> None:
        """Write to the log first, then to memory. If the disk write fails,
        memory is unchanged and still matches the log."""
        if self._closed:
            raise KVError("store is closed")
        if self._wal is not None:
            self._wal.append(record)
        self._apply(record)

    def _set_deadline(self, key: str, at_ms: int) -> None:
        self._expires[key] = at_ms
        heapq.heappush(self._heap, (at_ms, key))

    def _expired(self, key: str, now: int) -> bool:
        at = self._expires.get(key)
        return at is not None and at <= now

    def _remove(self, key: str) -> bool:
        self._expires.pop(key, None)  # any heap entry for it goes stale and is skipped later
        return self._data.pop(key, None) is not None

    def _live(self, key: str) -> Optional[str]:
        """Lazy expiry: an expired key is deleted when it is touched."""
        at = self._expires.get(key)
        if at is not None and at <= self._now_ms():
            self._commit({"op": "del", "k": [key]})
            self.stats["expired_lazy"] += 1
            return None
        return self._data.get(key)

    @staticmethod
    def _ttl_ms(ex, px) -> Optional[int]:
        if ex is not None and px is not None:
            raise KVError("syntax error: EX and PX are mutually exclusive")
        if ex is None and px is None:
            return None
        ms = _require_int("ex", ex) * 1000 if ex is not None else _require_int("px", px)
        if ms <= 0:
            raise KVError("invalid expire time in 'set' command")
        return ms

    # ================================================================= #
    # Public commands
    # ================================================================= #
    def atomic(self) -> threading.RLock:
        """Hold the lock across several commands to make them one atomic step:

            with store.atomic():
                n = store.incr(key)
                if n == 1:
                    store.expire(key, 60)

        In-process only: a lock cannot be held across a network. Code that
        must also run against a remote server uses transact() instead.
        """
        return self._lock

    def execute(self, *args):
        """Run one command given as RESP-style arguments: execute("INCR", "k").
        Raises KVError on an error reply."""
        reply = dispatch(self, [str(a) for a in args])
        if isinstance(reply, Exception):
            raise reply
        return reply

    def transact(self, build: Callable[["KVStore"], Iterable[Sequence]],
                 watch: Iterable[str] = ()) -> list:
        """Read, decide, then write as one atomic step.

        `build(reader)` may read through `reader` (get, exists, ttl...) and
        returns the commands to run, e.g. [("SET", k, v, "EX", 30), ("INCR", n)].
        Nothing else runs between the reads and the writes, so the decision
        is never based on stale data. Returns the commands' replies.

        This is the same contract as engine.kv_client.KVClient.transact, which
        gets the guarantee over the network with WATCH/MULTI/EXEC. Embedded,
        the lock already gives it, so `watch` is accepted and ignored."""
        with self._lock:
            commands = [[str(a) for a in c] for c in build(self)]
            replies = [dispatch(self, c) for c in commands]
        for reply in replies:
            if isinstance(reply, Exception):
                raise reply
        return replies

    # ---- WATCH / MULTI / EXEC support for the TCP server ----------------- #
    def new_watch_session(self) -> int:
        with self._lock:
            self._next_watch_id += 1
            return self._next_watch_id

    def watch(self, session: int, *keys: str) -> None:
        """Optimistic locking: if any of these keys is written before the
        session's EXEC, exec_watched() refuses to run its transaction."""
        with self._lock:
            for key in keys:
                self._watchers.setdefault(_check_key(key), set()).add(session)
                self._watching.setdefault(session, set()).add(key)

    def unwatch(self, session: int) -> None:
        with self._lock:
            for key in self._watching.pop(session, ()):
                ids = self._watchers.get(key)
                if ids is not None:
                    ids.discard(session)
                    if not ids:
                        del self._watchers[key]
            self._dirty.discard(session)

    def exec_watched(self, session: int, commands: list[list[str]]) -> Optional[list]:
        """EXEC: run queued commands back to back under the lock, unless a
        watched key changed since WATCH; then run nothing and return None.
        Either way the session's watches are cleared, as in Redis."""
        with self._lock:
            aborted = session in self._dirty
            self.unwatch(session)
            if aborted:
                return None
            return [dispatch(self, c) for c in commands]

    def info(self) -> dict:
        """Server statistics, as returned by the INFO command."""
        with self._lock:
            return {
                "keys": len(self._data),
                "expires": len(self._expires),
                "wal_bytes": self._wal.size() if self._wal else 0,
                "fsync": self._wal.fsync_policy if self._wal else "none",
                "uptime_seconds": int(time.monotonic() - self._started),
                "watched_keys": len(self._watchers),
                **self.stats,
            }

    def get(self, key: str) -> Optional[str]:
        with self._lock:
            return self._live(_check_key(key))

    def set(self, key: str, value, *, ex: int | None = None, px: int | None = None,
            nx: bool = False, xx: bool = False, keepttl: bool = False) -> bool:
        """SET with EX/PX (TTL), NX (only if missing), XX (only if present) and
        KEEPTTL. Returns False when NX or XX blocks the write."""
        _check_key(key)
        if nx and xx:
            raise KVError("syntax error: NX and XX are mutually exclusive")
        ttl = self._ttl_ms(ex, px)
        if keepttl and ttl is not None:
            raise KVError("syntax error: KEEPTTL cannot be combined with EX/PX")
        value = _to_value(value)
        with self._lock:
            exists = self._live(key) is not None
            if (nx and exists) or (xx and not exists):
                return False
            if ttl is not None:
                deadline = self._now_ms() + ttl
            elif keepttl:
                deadline = self._expires.get(key)
            else:
                deadline = None  # a plain SET clears any TTL, as in Redis
            self._commit({"op": "set", "k": key, "v": value, "x": deadline})
            return True

    def getdel(self, key: str) -> Optional[str]:
        """Read and delete in one atomic step. This is what makes a QR token
        single-use."""
        with self._lock:
            value = self._live(_check_key(key))
            if value is not None:
                self._commit({"op": "del", "k": [key]})
            return value

    def delete(self, *keys: str) -> int:
        with self._lock:
            live = [k for k in dict.fromkeys(map(_check_key, keys)) if self._live(k) is not None]
            if live:
                self._commit({"op": "del", "k": live})
            return len(live)

    def exists(self, *keys: str) -> int:
        with self._lock:
            return sum(1 for k in keys if self._live(_check_key(k)) is not None)

    def incrby(self, key: str, amount: int) -> int:
        _check_key(key)
        _require_int("amount", amount)
        with self._lock:
            current = self._live(key)
            n = (_parse_int(current) if current is not None else 0) + amount
            if not INT64_MIN <= n <= INT64_MAX:
                raise KVError("increment or decrement would overflow")
            # Logged as the resulting value, so replay is idempotent. The TTL is kept.
            self._commit({"op": "set", "k": key, "v": str(n), "x": self._expires.get(key)})
            return n

    def incr(self, key: str) -> int:
        return self.incrby(key, 1)

    def decr(self, key: str) -> int:
        return self.incrby(key, -1)

    def decrby(self, key: str, amount: int) -> int:
        return self.incrby(key, -_require_int("amount", amount))

    def pexpire(self, key: str, ms: int) -> bool:
        _check_key(key)
        _require_int("ms", ms)
        with self._lock:
            if self._live(key) is None:
                return False
            if ms <= 0:
                self._commit({"op": "del", "k": [key]})
            else:
                self._commit({"op": "pexpireat", "k": key, "t": self._now_ms() + ms})
            return True

    def expire(self, key: str, seconds: int) -> bool:
        return self.pexpire(key, _require_int("seconds", seconds) * 1000)

    def pttl(self, key: str) -> int:
        """Milliseconds left; -2 if the key is missing, -1 if it has no TTL."""
        with self._lock:
            if self._live(_check_key(key)) is None:
                return -2
            at = self._expires.get(key)
            return -1 if at is None else max(0, at - self._now_ms())

    def ttl(self, key: str) -> int:
        ms = self.pttl(key)
        return ms if ms < 0 else (ms + 500) // 1000  # rounded, like Redis

    def persist(self, key: str) -> bool:
        with self._lock:
            if self._live(_check_key(key)) is None or key not in self._expires:
                return False
            self._commit({"op": "persist", "k": key})
            return True

    def keys(self, pattern: str = "*") -> list[str]:
        """Glob match (* ? [abc] [!a]). Scans every key, so keep it for admin
        use and off hot paths."""
        with self._lock:
            now = self._now_ms()
            return sorted(
                k for k in self._data
                if not self._expired(k, now) and fnmatch.fnmatchcase(k, pattern)
            )

    def dbsize(self) -> int:
        """Number of stored keys. As in Redis, this can include keys that have
        expired but have not been removed yet."""
        with self._lock:
            return len(self._data)

    def flushall(self) -> None:
        with self._lock:
            self._commit({"op": "flushall"})

    # ================================================================= #
    # Background work
    # ================================================================= #
    def active_expire_cycle(self, budget: int | None = None) -> int:
        """Remove up to `budget` expired keys that nobody has touched.

        Redis samples random keys that have a TTL. This uses a min-heap of
        deadlines instead: the next key to expire is always heap[0], so each
        removal is O(log n). When a TTL changes or a key is deleted, the old
        heap entry is left in place ("stale") and skipped when it is popped,
        which saves an O(n) search on every update. The heap is rebuilt when
        stale entries outnumber live ones. `budget` limits how long one cycle
        holds the lock.
        """
        budget = self.expire_budget if budget is None else budget
        with self._lock:
            if self._closed:
                return 0
            now = self._now_ms()
            doomed: dict[str, None] = {}
            while self._heap and self._heap[0][0] <= now and len(doomed) < budget:
                at, key = heapq.heappop(self._heap)
                if self._expires.get(key) == at:      # otherwise the entry is stale
                    doomed[key] = None
            if doomed:
                self._commit({"op": "del", "k": list(doomed)})
                self.stats["expired_active"] += len(doomed)
            if len(self._heap) > 2 * len(self._expires) + 1024:
                self._heap = [(at, k) for k, at in self._expires.items()]
                heapq.heapify(self._heap)
            return len(doomed)

    def compact(self) -> tuple[int, int]:
        """Rewrite the WAL as one `set` record per live key. Returns the file
        size before and after, in bytes. The lock is held throughout so no
        write can land between the snapshot and the file swap."""
        if self._wal is None:
            return (0, 0)
        with self._lock:
            before = self._wal.size()
            now = self._now_ms()
            snapshot = [
                {"op": "set", "k": k, "v": v, "x": self._expires.get(k)}
                for k, v in self._data.items()
                if not self._expired(k, now)
            ]
            self._wal.rewrite(snapshot)
            # Expired keys were left out of the new log, so drop them from memory too.
            for key in [k for k in self._data if self._expired(k, now)]:
                self._remove(key)
            self._heap = [(at, k) for k, at in self._expires.items()]
            heapq.heapify(self._heap)
            after = self._wal.size()
            self._wal_base_size = after
            self.stats["compactions"] += 1
            return before, after

    def _cron_tick(self) -> None:
        """One round of background work (similar to Redis's serverCron)."""
        self.active_expire_cycle()
        if self._wal is None or self._closed:
            return
        if self._wal.fsync_policy == FSYNC_EVERYSEC and time.monotonic() - self._last_sync >= 1.0:
            self._wal.sync()
            self._last_sync = time.monotonic()
        size = self._wal.size()
        if size >= self.compact_min_bytes and size >= self._wal_base_size * self.compact_growth:
            before, after = self.compact()
            log.info("auto-compacted WAL %d -> %d bytes", before, after)

    def _cron_loop(self) -> None:
        interval = 1.0 / self._hz
        while not self._stop.wait(interval):
            try:
                self._cron_tick()
            except Exception:  # keep the thread alive; it is the only one doing this work
                log.exception("kv cron tick failed")

    # ================================================================= #
    # Lifecycle
    # ================================================================= #
    def close(self) -> None:
        self._stop.set()
        if self._cron is not None and self._cron is not threading.current_thread():
            self._cron.join(timeout=5)
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if self._wal is not None:
                self._wal.close()

    def __enter__(self) -> "KVStore":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


# --------------------------------------------------------------------------- #
# RESP protocol (RESP2)
# --------------------------------------------------------------------------- #
CRLF = b"\r\n"
MAX_LINE = 64 * 1024
MAX_BULK = 64 * 1024 * 1024
MAX_ARGS = 1024 * 1024


class SimpleString(str):
    """Sent as `+OK`, not as a bulk string."""


OK = SimpleString("OK")
PONG = SimpleString("PONG")
QUEUED = SimpleString("QUEUED")


class _NullArray:
    """`*-1`: what EXEC sends when a WATCHed key changed (transaction not run)."""


NULL_ARRAY = _NullArray()


def resp_encode(value) -> bytes:
    if value is None:
        return b"$-1\r\n"
    if value is NULL_ARRAY:
        return b"*-1\r\n"
    if isinstance(value, SimpleString):
        return b"+" + value.encode() + CRLF
    if isinstance(value, Exception):
        msg = str(value).replace("\r", " ").replace("\n", " ")
        return b"-ERR " + msg.encode() + CRLF
    if isinstance(value, bool):
        value = int(value)
    if isinstance(value, int):
        return b":%d\r\n" % value
    if isinstance(value, str):
        raw = value.encode("utf-8")
        return b"$%d\r\n%s\r\n" % (len(raw), raw)
    if isinstance(value, (list, tuple)):
        return b"*%d\r\n" % len(value) + b"".join(resp_encode(v) for v in value)
    raise TypeError(f"cannot RESP-encode {type(value).__name__}")


def resp_encode_command(args: Iterable) -> bytes:
    """A request is always an array of bulk strings."""
    parts = [str(a).encode("utf-8") for a in args]
    return b"*%d\r\n" % len(parts) + b"".join(b"$%d\r\n%s\r\n" % (len(p), p) for p in parts)


def _parse_len(raw: bytes, limit: int) -> int:
    try:
        n = int(raw.strip())
    except ValueError:
        raise ProtocolError(f"invalid length {raw.strip()[:20]!r}") from None
    if n > limit:
        raise ProtocolError("length exceeds limit")
    return n


def read_command(rfile) -> Optional[list[str]]:
    """Read one command from a buffered binary stream.

    Accepts both forms Redis accepts:
      * RESP arrays:  *2\\r\\n$3\\r\\nGET\\r\\n$1\\r\\nk\\r\\n   (what clients send)
      * inline text:  GET k\\r\\n                         (typed in telnet/nc)
    Returns None on a clean end of stream.
    """
    line = rfile.readline(MAX_LINE)
    if not line:
        return None
    if not line.endswith(b"\n"):
        if len(line) >= MAX_LINE:
            raise ProtocolError("line too long")
        return None  # the client closed the connection mid-line
    if line[:1] == b"*":
        count = _parse_len(line[1:], MAX_ARGS)
        args: list[str] = []
        for _ in range(max(count, 0)):
            header = rfile.readline(MAX_LINE)
            if header[:1] != b"$":
                raise ProtocolError(f"expected '$', got {header[:1]!r}")
            size = _parse_len(header[1:], MAX_BULK)
            if size < 0:
                raise ProtocolError("null bulk string in request")
            body = rfile.read(size + 2)
            if len(body) != size + 2 or body[-2:] != CRLF:
                raise ProtocolError("bulk string length mismatch")
            try:
                args.append(body[:-2].decode("utf-8"))
            except UnicodeDecodeError:
                raise ProtocolError("arguments must be valid UTF-8") from None
        return args
    try:
        return shlex.split(line.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ProtocolError(f"bad inline command: {exc}") from None


# ---- command table -------------------------------------------------------- #
# Arity follows Redis: a positive number is the exact argument count including
# the command name; a negative number is the minimum count.
COMMANDS: dict[str, tuple[Callable[[KVStore, list[str]], object], int]] = {}


def command(name: str, arity: int):
    def register(fn):
        COMMANDS[name] = (fn, arity)
        return fn
    return register


def _int_arg(text: str) -> int:
    return _parse_int(text)


@command("PING", -1)
def _cmd_ping(store, a):
    if len(a) > 2:
        raise KVError("wrong number of arguments for 'ping' command")
    return a[1] if len(a) == 2 else PONG


@command("ECHO", 2)
def _cmd_echo(store, a):
    return a[1]


@command("SET", -3)
def _cmd_set(store, a):
    opts: dict = {}
    i = 3
    while i < len(a):
        opt = a[i].upper()
        if opt in ("NX", "XX", "KEEPTTL") and opt.lower() not in opts:
            opts[opt.lower()] = True
            i += 1
        elif opt in ("EX", "PX") and i + 1 < len(a) and opt.lower() not in opts:
            opts[opt.lower()] = _int_arg(a[i + 1])
            i += 2
        else:
            raise KVError("syntax error")
    return OK if store.set(a[1], a[2], **opts) else None


@command("GET", 2)
def _cmd_get(store, a):
    return store.get(a[1])


@command("GETDEL", 2)
def _cmd_getdel(store, a):
    return store.getdel(a[1])


@command("DEL", -2)
def _cmd_del(store, a):
    return store.delete(*a[1:])


@command("EXISTS", -2)
def _cmd_exists(store, a):
    return store.exists(*a[1:])


@command("INCR", 2)
def _cmd_incr(store, a):
    return store.incr(a[1])


@command("DECR", 2)
def _cmd_decr(store, a):
    return store.decr(a[1])


@command("INCRBY", 3)
def _cmd_incrby(store, a):
    return store.incrby(a[1], _int_arg(a[2]))


@command("DECRBY", 3)
def _cmd_decrby(store, a):
    return store.decrby(a[1], _int_arg(a[2]))


@command("EXPIRE", 3)
def _cmd_expire(store, a):
    return store.expire(a[1], _int_arg(a[2]))


@command("PEXPIRE", 3)
def _cmd_pexpire(store, a):
    return store.pexpire(a[1], _int_arg(a[2]))


@command("TTL", 2)
def _cmd_ttl(store, a):
    return store.ttl(a[1])


@command("PTTL", 2)
def _cmd_pttl(store, a):
    return store.pttl(a[1])


@command("PERSIST", 2)
def _cmd_persist(store, a):
    return store.persist(a[1])


@command("KEYS", 2)
def _cmd_keys(store, a):
    return store.keys(a[1])


@command("DBSIZE", 1)
def _cmd_dbsize(store, a):
    return store.dbsize()


@command("FLUSHALL", 1)
def _cmd_flushall(store, a):
    store.flushall()
    return OK


@command("COMPACT", 1)
def _cmd_compact(store, a):
    before, after = store.compact()
    return SimpleString(f"WAL compacted {before} -> {after} bytes")


@command("INFO", -1)
def _cmd_info(store, a):
    lines = ["# IronCore KV"] + [f"{k}:{v}" for k, v in store.info().items()]
    return "\r\n".join(lines) + "\r\n"


@command("COMMAND", -1)
def _cmd_command(store, a):
    return []  # redis-cli sends COMMAND DOCS when it starts; an empty reply is enough


def check_arity(args: list[str]) -> Optional[KVError]:
    """The error a command would fail with before running, or None."""
    entry = COMMANDS.get(args[0].upper())
    if entry is None:
        return KVError(f"unknown command '{args[0]}'")
    arity = entry[1]
    if (arity > 0 and len(args) != arity) or (arity < 0 and len(args) < -arity):
        return KVError(f"wrong number of arguments for '{args[0].lower()}' command")
    return None


def dispatch(store: KVStore, args: list[str]):
    """Run one command. Errors are returned (not raised) as RESP error replies."""
    error = check_arity(args)
    if error is not None:
        return error
    try:
        return COMMANDS[args[0].upper()][0](store, args)
    except KVError as exc:
        return exc
    except (TypeError, ValueError) as exc:
        return KVError(str(exc))


# --------------------------------------------------------------------------- #
# Transactions: per-connection MULTI/EXEC/DISCARD and WATCH/UNWATCH state
# --------------------------------------------------------------------------- #
class _Session:
    """Transaction state of one client connection.

    The Redis model:
        WATCH k ...   remember these keys; if anyone writes one of them before
                      EXEC, EXEC runs nothing and replies with a null array
        MULTI         start queueing; each later command replies +QUEUED
        EXEC          run the queue back to back (no other client's command
                      can run in between) and reply with an array of replies
        DISCARD       drop the queue
    A command that cannot be queued (unknown, wrong arity) poisons the
    transaction: EXEC then fails with EXECABORT and runs nothing. Errors that
    happen while running (e.g. INCR on a non-integer) do not stop the other
    commands, and nothing is rolled back, exactly as in Redis.
    """

    def __init__(self, store: KVStore) -> None:
        self.store = store
        self.queue: Optional[list[list[str]]] = None   # None: not inside MULTI
        self.poisoned = False
        self._watch_id: Optional[int] = None

    @property
    def watch_id(self) -> int:
        if self._watch_id is None:
            self._watch_id = self.store.new_watch_session()
        return self._watch_id

    def handle(self, args: list[str]):
        name = args[0].upper()
        if name == "MULTI":
            if self.queue is not None:
                return KVError("MULTI calls can not be nested")
            self.queue, self.poisoned = [], False
            return OK
        if name == "EXEC":
            if self.queue is None:
                return KVError("EXEC without MULTI")
            queue, poisoned = self.queue, self.poisoned
            self.queue, self.poisoned = None, False
            if poisoned:
                self._unwatch()
                return KVError("EXECABORT Transaction discarded because of previous errors.")
            replies = self.store.exec_watched(self.watch_id, queue)
            return NULL_ARRAY if replies is None else replies
        if name == "DISCARD":
            if self.queue is None:
                return KVError("DISCARD without MULTI")
            self.queue, self.poisoned = None, False
            self._unwatch()
            return OK
        if name == "WATCH":
            if self.queue is not None:
                return KVError("WATCH inside MULTI is not allowed")
            if len(args) < 2:
                return KVError("wrong number of arguments for 'watch' command")
            self.store.watch(self.watch_id, *args[1:])
            return OK
        if name == "UNWATCH":
            self._unwatch()
            return OK
        if self.queue is not None:
            error = check_arity(args)
            if error is not None:
                self.poisoned = True
                return error
            self.queue.append(args)
            return QUEUED
        return dispatch(self.store, args)

    def _unwatch(self) -> None:
        if self._watch_id is not None:
            self.store.unwatch(self._watch_id)

    def close(self) -> None:
        """The connection is gone: drop its watches so they do not leak."""
        self._unwatch()


# --------------------------------------------------------------------------- #
# TCP server: one thread per connection
# --------------------------------------------------------------------------- #
class KVServer:
    def __init__(self, store: KVStore, host: str = "127.0.0.1", port: int = 6380) -> None:
        self.store = store
        self.host, self.port = host, port
        self.address: tuple[str, int] | None = None
        self._sock: socket.socket | None = None
        self._stop = threading.Event()
        self._accept_thread: threading.Thread | None = None
        self._clients: set[socket.socket] = set()
        self._clients_lock = threading.Lock()

    def start(self) -> tuple[str, int]:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if os.name != "nt":  # on Windows SO_REUSEADDR lets another process take the port
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((self.host, self.port))
        sock.listen(128)
        sock.settimeout(0.2)  # wake up regularly to check the stop flag
        self._sock = sock
        self.address = sock.getsockname()[:2]
        self._accept_thread = threading.Thread(target=self._accept_loop, name="kv-accept", daemon=True)
        self._accept_thread.start()
        return self.address

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, addr = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            conn.settimeout(None)
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            with self._clients_lock:
                self._clients.add(conn)
            threading.Thread(target=self._serve_client, args=(conn, addr),
                             name=f"kv-client-{addr[1]}", daemon=True).start()

    def _serve_client(self, conn: socket.socket, addr) -> None:
        rfile = conn.makefile("rb")
        session = _Session(self.store)
        try:
            while not self._stop.is_set():
                try:
                    args = read_command(rfile)
                except ProtocolError as exc:
                    conn.sendall(resp_encode(KVError(f"Protocol error: {exc}")))
                    break
                if args is None:
                    break
                if not args:
                    continue
                if args[0].upper() == "QUIT":
                    conn.sendall(resp_encode(OK))
                    break
                conn.sendall(resp_encode(session.handle(args)))
        except OSError:
            pass  # the client went away
        finally:
            session.close()
            with self._clients_lock:
                self._clients.discard(conn)
            rfile.close()
            conn.close()

    def stop(self) -> None:
        self._stop.set()
        if self._sock is not None:
            self._sock.close()
        with self._clients_lock:
            for c in list(self._clients):
                try:
                    c.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        if self._accept_thread is not None:
            self._accept_thread.join(timeout=5)

    def __enter__(self) -> "KVServer":
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.stop()


# --------------------------------------------------------------------------- #
# Client
# --------------------------------------------------------------------------- #
class KVClient:
    """A minimal blocking RESP client.  KVClient().execute("SET", "k", "v")."""

    def __init__(self, host: str = "127.0.0.1", port: int = 6380, timeout: float = 5.0) -> None:
        self._sock = socket.create_connection((host, port), timeout=timeout)
        self._rfile = self._sock.makefile("rb")

    def execute(self, *args):
        self._sock.sendall(resp_encode_command(args))
        return self._read_reply()

    def _read_reply(self, nested: bool = False):
        line = self._rfile.readline()
        if not line:
            raise ConnectionError("server closed the connection")
        kind, body = line[:1], line[1:-2]
        if kind == b"+":
            return SimpleString(body.decode())
        if kind == b"-":
            if nested:  # an error inside an EXEC reply: keep reading the array
                return KVError(body.decode())
            raise KVError(body.decode())
        if kind == b":":
            return int(body)
        if kind == b"$":
            n = int(body)
            if n < 0:
                return None
            return self._rfile.read(n + 2)[:-2].decode("utf-8")
        if kind == b"*":
            n = int(body)
            return None if n < 0 else [self._read_reply(nested=True) for _ in range(n)]
        raise ProtocolError(f"unexpected reply type {kind!r}")

    def close(self) -> None:
        self._rfile.close()
        self._sock.close()

    def __enter__(self) -> "KVClient":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


# --------------------------------------------------------------------------- #
# CLI: serve | cli | demo
# --------------------------------------------------------------------------- #
def _format_reply(reply, indent: str = "") -> str:
    if reply is None:
        return "(nil)"
    if isinstance(reply, SimpleString):
        return str(reply)
    if isinstance(reply, int):
        return f"(integer) {reply}"
    if isinstance(reply, str):
        return json.dumps(reply, ensure_ascii=False)
    if isinstance(reply, list):
        if not reply:
            return "(empty array)"
        return "\n".join(f"{indent}{i}) {_format_reply(r, indent + '   ')}"
                         for i, r in enumerate(reply, 1))
    return repr(reply)


def _run_serve(args) -> None:
    store = KVStore(args.wal, fsync=args.fsync)
    server = KVServer(store, args.host, args.port)
    host, port = server.start()
    print(f"IronCore KV listening on {host}:{port}  wal={os.path.abspath(args.wal)}  "
          f"fsync={args.fsync}  replayed={store.stats['replayed']} records, {store.dbsize()} keys")
    print("Try:  redis-cli -p", port, "  or  python -m engine.kv_server cli -p", port)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        print("\nshutting down...")
    finally:
        server.stop()
        store.close()


def _run_cli(args) -> None:
    with KVClient(args.host, args.port) as client:
        prompt = f"{args.host}:{args.port}> "
        while True:
            try:
                line = input(prompt)
            except (EOFError, KeyboardInterrupt):
                print()
                return
            try:
                parts = shlex.split(line)
            except ValueError as exc:
                print(f"(error) {exc}")
                continue
            if not parts:
                continue
            if parts[0].lower() in ("quit", "exit"):
                return
            try:
                print(_format_reply(client.execute(*parts)))
            except KVError as exc:
                print(f"(error) {exc}")


def _run_demo(_args) -> None:
    def h(title: str) -> None:
        print(f"\n=== {title} " + "=" * max(0, 60 - len(title)))

    workdir = tempfile.mkdtemp(prefix="ironcore-kv-")
    wal_path = os.path.join(workdir, "demo.wal")
    try:
        store = KVStore(wal_path, fsync=FSYNC_ALWAYS)

        h("1. Rotating single-use QR check-in token")
        token = secrets.token_urlsafe(12)
        store.set(f"qr:{token}", "member:1042", ex=30, nx=True)
        print(f"kiosk shows token {token}  (TTL {store.ttl(f'qr:{token}')}s)")
        who = store.getdel(f"qr:{token}")
        print(f"scan #1 -> {who}: ADMITTED")
        print(f"scan #2 (screenshot) -> {store.getdel(f'qr:{token}')}: REJECTED")

        h("2. Live floor occupancy")
        for _ in range(7):
            store.incr("floor:occupancy")
        for _ in range(2):
            store.decr("floor:occupancy")
        print(f"7 check-ins, 2 check-outs -> on the floor: {store.get('floor:occupancy')}")

        h("3. API rate limiting (5 requests / 60 s fixed window)")

        def allow(client_ip: str, limit: int = 5, window: int = 60) -> bool:
            key = f"rl:{client_ip}"
            # Create the window with its TTL only if missing, then count: one atomic step.
            _, hits = store.transact(lambda r: [("SET", key, 0, "EX", window, "NX"), ("INCR", key)])
            return hits <= limit

        print("10.0.0.7 requests:", " ".join("ok" if allow("10.0.0.7") else "429" for _ in range(7)))

        h("4. Restart and recover from the WAL")
        store.set("member:1042:streak", 12, ex=3600)
        store.close()
        with open(wal_path, "rb") as f:
            lines = f.read().splitlines()
        print(f"WAL holds {len(lines)} records, e.g. {lines[-1].decode()}")
        store = KVStore(wal_path)
        print(f"after restart: occupancy={store.get('floor:occupancy')}  "
              f"streak={store.get('member:1042:streak')} (TTL {store.ttl('member:1042:streak')}s)  "
              f"rate-limit hits={store.get('rl:10.0.0.7')}  replayed={store.stats['replayed']}")

        h("5. Compaction")
        before, after = store.compact()
        print(f"WAL rewritten {before} -> {after} bytes ({store.dbsize()} live keys)")
        store.close()
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="kv_server", description="IronCore KV engine")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("serve", help="run the RESP TCP server")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("-p", "--port", type=int, default=6380)
    p.add_argument("--wal", default=os.path.join("data", "kv.wal"))
    p.add_argument("--fsync", choices=FSYNC_POLICIES, default=FSYNC_EVERYSEC)
    p.set_defaults(fn=_run_serve)

    p = sub.add_parser("cli", help="interactive client for a running server")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("-p", "--port", type=int, default=6380)
    p.set_defaults(fn=_run_cli)

    p = sub.add_parser("demo", help="walk through the gym use cases")
    p.set_defaults(fn=_run_demo)

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
