"""
IronCore KV client: a thread-safe, pooled RESP2 client for kv_server.py
(stdlib only: socket, select, threading).

    kv = KVClient.from_url("kv://127.0.0.1:6380")
    kv.set("qr:abc", "42", ex=30, nx=True)
    kv.getdel("qr:abc")                                  # -> "42"
    kv.transact(lambda r: [("SET", "rl:ip", 0, "EX", 60, "NX"), ("INCR", "rl:ip")])

It offers the same methods as the embedded engine.kv_server.KVStore, so the
API can use either one without knowing which it has.

Connection pool
---------------
A socket can carry one request/reply exchange at a time, so each thread
borrows a connection for the length of one command (or one transaction) and
returns it. The pool opens connections lazily, up to `max_connections`; when
all are busy, callers wait up to `timeout` seconds. A connection that fails
mid-exchange is closed, never returned: its byte stream may be out of step.
Before an idle connection is reused, select() checks that it has nothing
to read. An idle connection with pending bytes means the server closed it
(or sent garbage), so it is replaced with a fresh one before any command is
sent. That covers the usual failure (the server restarted while we were idle)
without the hazard of blindly re-sending a command that may already have run:
commands are never retried automatically.

Transactions over the network
-----------------------------
In-process, KVStore.transact() holds a lock while it reads and writes. A lock
cannot be held across a network, so transact() here uses optimistic locking,
the Redis way:

    WATCH  keys        the server notes the keys on our connection
    GET ...            build() reads what it needs to decide
    MULTI              queue...
      SET / INCR ...     ...the writes build() returned
    EXEC               run the queue as one step, unless a watched key was
                       written by someone else since WATCH: then nothing
                       runs, EXEC replies with a null array, and we retry

MULTI, the queued commands and EXEC go out in a single send (pipelining), so
a transaction costs two or three round trips however many writes it holds.
"""
from __future__ import annotations

import random
import select
import socket
import threading
import time
from contextlib import contextmanager
from typing import Callable, Iterable, Iterator, Optional, Sequence
from urllib.parse import urlsplit

from .kv_server import KVError, ProtocolError, SimpleString, _to_value, resp_encode_command

DEFAULT_PORT = 6380
MAX_REPLY_LINE = 64 * 1024
MAX_TRANSACT_ATTEMPTS = 50


class KVConnectionError(KVError):
    """The server could not be reached, or the connection broke mid-reply."""


class PoolExhausted(KVError):
    """Every pooled connection stayed busy for longer than the timeout."""


class WatchConflict(KVError):
    """transact() lost the optimistic-locking race too many times in a row."""


# --------------------------------------------------------------------------- #
# One connection
# --------------------------------------------------------------------------- #
class Connection:
    def __init__(self, host: str, port: int, timeout: float) -> None:
        try:
            self.sock = socket.create_connection((host, port), timeout=timeout)
        except OSError as exc:
            raise KVConnectionError(f"cannot connect to KV server at {host}:{port}: {exc}") from exc
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.rfile = self.sock.makefile("rb")
        self.broken = False

    # ---- wire ----------------------------------------------------------- #
    def send(self, commands: Sequence[Sequence]) -> None:
        payload = b"".join(resp_encode_command(c) for c in commands)
        try:
            self.sock.sendall(payload)
        except OSError as exc:
            self.broken = True
            raise KVConnectionError(f"send failed: {exc}") from exc

    def read_reply(self, nested: bool = False):
        """One RESP2 reply. A top-level error reply is raised as KVError; an
        error inside an array (EXEC results) is returned as a KVError value."""
        try:
            line = self.rfile.readline(MAX_REPLY_LINE)
        except OSError as exc:              # includes socket.timeout
            self.broken = True
            raise KVConnectionError(f"read failed: {exc}") from exc
        if not line.endswith(b"\r\n"):
            self.broken = True
            raise KVConnectionError("server closed the connection" if not line else "truncated reply")
        kind, body = line[:1], line[1:-2]
        try:
            if kind == b"+":
                return SimpleString(body.decode("utf-8"))
            if kind == b"-":
                text = body.decode("utf-8")
                error = KVError(text[4:] if text.startswith("ERR ") else text)
                if nested:
                    return error
                raise error
            if kind == b":":
                return int(body)
            if kind == b"$":
                n = int(body)
                if n < 0:
                    return None
                data = self.rfile.read(n + 2)
                if len(data) != n + 2 or data[-2:] != b"\r\n":
                    raise ProtocolError("bulk string length mismatch")
                return data[:-2].decode("utf-8")
            if kind == b"*":
                n = int(body)
                return None if n < 0 else [self.read_reply(nested=True) for _ in range(n)]
            raise ProtocolError(f"unexpected reply type {kind!r}")
        except (ValueError, ProtocolError, OSError) as exc:
            self.broken = True
            if isinstance(exc, ProtocolError):
                raise
            raise ProtocolError(f"malformed reply: {exc}") from exc

    def call(self, *args):
        self.send([args])
        return self.read_reply()

    def pipeline(self, commands: Sequence[Sequence]) -> list:
        """Send all commands at once, then read every reply. Error replies are
        returned as KVError values, so one failure does not desync the rest."""
        self.send(commands)
        return [self.read_reply(nested=True) for _ in commands]

    # ---- health ---------------------------------------------------------- #
    def looks_healthy(self) -> bool:
        """An idle connection must have nothing to read. If select() says it
        is readable, the server has closed it (EOF) or sent bytes we never
        asked for; either way it cannot be trusted."""
        if self.broken:
            return False
        try:
            readable, _, _ = select.select([self.sock], [], [], 0)
        except (OSError, ValueError):
            return False
        return not readable

    def close(self) -> None:
        self.broken = True
        try:
            self.rfile.close()
        finally:
            try:
                self.sock.close()
            except OSError:
                pass


# --------------------------------------------------------------------------- #
# Pool
# --------------------------------------------------------------------------- #
class ConnectionPool:
    def __init__(self, host: str, port: int, *, max_connections: int = 16, timeout: float = 5.0) -> None:
        if max_connections < 1:
            raise ValueError("max_connections must be >= 1")
        self.host, self.port = host, port
        self.max_connections = max_connections
        self.timeout = timeout
        self._idle: list[Connection] = []        # LIFO: the warmest connection first
        self._open = 0                           # idle + borrowed
        self._cond = threading.Condition()
        self._closed = False
        self.stats = {"created": 0, "reused": 0, "discarded": 0, "waits": 0}

    def acquire(self) -> Connection:
        deadline = time.monotonic() + self.timeout
        with self._cond:
            while True:
                if self._closed:
                    raise KVError("client is closed")
                while self._idle:
                    conn = self._idle.pop()
                    if conn.looks_healthy():
                        self.stats["reused"] += 1
                        return conn
                    self._drop_locked(conn)
                if self._open < self.max_connections:
                    self._open += 1          # reserve the slot, connect outside the lock
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise PoolExhausted(f"no free KV connection after {self.timeout:.1f} s "
                                        f"({self.max_connections} in use)")
                self.stats["waits"] += 1
                self._cond.wait(remaining)
        try:
            conn = Connection(self.host, self.port, self.timeout)
        except BaseException:
            with self._cond:
                self._open -= 1
                self._cond.notify()
            raise
        with self._cond:
            self.stats["created"] += 1
        return conn

    def release(self, conn: Connection) -> None:
        with self._cond:
            if conn.broken or self._closed:
                self._drop_locked(conn)
            else:
                self._idle.append(conn)
            self._cond.notify()

    def _drop_locked(self, conn: Connection) -> None:
        conn.close()
        self._open -= 1
        self.stats["discarded"] += 1

    @contextmanager
    def connection(self) -> Iterator[Connection]:
        conn = self.acquire()
        try:
            yield conn
        except KVError as exc:
            # A plain error reply leaves the stream in step; anything at the
            # transport or protocol level does not.
            if isinstance(exc, (KVConnectionError, ProtocolError)):
                conn.broken = True
            raise
        except BaseException:
            conn.broken = True        # we may have stopped mid-exchange
            raise
        finally:
            self.release(conn)

    def close(self) -> None:
        with self._cond:
            self._closed = True
            for conn in self._idle:
                conn.close()
                self._open -= 1
            self._idle.clear()
            self._cond.notify_all()

    @property
    def in_use(self) -> int:
        with self._cond:
            return self._open - len(self._idle)


# --------------------------------------------------------------------------- #
# Client
# --------------------------------------------------------------------------- #
class _TxReader:
    """What transact()'s build callback reads through: the connection that
    holds the WATCH, so the reads are covered by it."""

    def __init__(self, conn: Connection) -> None:
        self._conn = conn

    def get(self, key: str) -> Optional[str]:
        return self._conn.call("GET", key)

    def exists(self, *keys: str) -> int:
        return self._conn.call("EXISTS", *keys)

    def ttl(self, key: str) -> int:
        return self._conn.call("TTL", key)

    def pttl(self, key: str) -> int:
        return self._conn.call("PTTL", key)


def parse_url(url: str) -> tuple[str, int]:
    """kv://host:port, redis://host:port, tcp://host:port or host:port."""
    if "://" not in url:
        url = "kv://" + url
    parts = urlsplit(url)
    if parts.scheme not in ("kv", "redis", "tcp"):
        raise ValueError(f"unsupported KV URL scheme {parts.scheme!r} (use kv://host:port)")
    if not parts.hostname:
        raise ValueError(f"KV URL {url!r} has no host")
    return parts.hostname, parts.port or DEFAULT_PORT


class KVClient:
    """Thread-safe RESP2 client with the KVStore method set."""

    def __init__(self, host: str = "127.0.0.1", port: int = DEFAULT_PORT, *,
                 max_connections: int = 16, timeout: float = 5.0) -> None:
        self.host, self.port = host, port
        self.pool = ConnectionPool(host, port, max_connections=max_connections, timeout=timeout)

    @classmethod
    def from_url(cls, url: str, **kwargs) -> "KVClient":
        host, port = parse_url(url)
        return cls(host, port, **kwargs)

    @property
    def url(self) -> str:
        return f"kv://{self.host}:{self.port}"

    # ---- raw access ----------------------------------------------------- #
    def execute(self, *args):
        with self.pool.connection() as conn:
            return conn.call(*args)

    def pipeline(self, commands: Sequence[Sequence]) -> list:
        """Several commands in one round trip (not atomic: other clients'
        commands may run in between). Error replies come back as values."""
        if not commands:
            return []
        with self.pool.connection() as conn:
            return conn.pipeline(commands)

    def transact(self, build: Callable[[_TxReader], Iterable[Sequence]],
                 watch: Iterable[str] = (), *, max_attempts: int = MAX_TRANSACT_ATTEMPTS) -> list:
        """Read-decide-write as one atomic step; see the module docstring.

        `build(reader)` reads through `reader` and returns the commands to run.
        It may run several times (once per attempt), so it must not have side
        effects of its own. Reads of keys not listed in `watch` are not
        protected. Returns the replies of the commands; raises the first error
        reply, as KVStore.transact does."""
        watch = list(watch)
        for attempt in range(max_attempts):
            if attempt:
                # Lost the race: back off a little, with jitter, so contenders
                # spread out instead of colliding again in lockstep (livelock).
                time.sleep(random.uniform(0, min(0.0005 * 2 ** attempt, 0.05)))
            with self.pool.connection() as conn:
                if watch:
                    conn.call("WATCH", *watch)
                try:
                    commands = [tuple(c) for c in build(_TxReader(conn))]
                except BaseException:
                    if watch and not conn.broken:
                        conn.call("UNWATCH")
                    raise
                if not commands:
                    if watch:
                        conn.call("UNWATCH")
                    return []
                replies = conn.pipeline([("MULTI",), *commands, ("EXEC",)])
            queued, result = replies[1:-1], replies[-1]
            for reply in queued:
                if isinstance(reply, KVError):      # could not be queued: EXEC aborted
                    raise reply
            if isinstance(result, KVError):
                raise result
            if result is None:                      # a watched key changed: try again
                continue
            for reply in result:
                if isinstance(reply, KVError):
                    raise reply
            return result
        raise WatchConflict(f"transaction gave up after {max_attempts} WATCH conflicts")

    # ---- the KVStore method set ----------------------------------------- #
    def ping(self) -> bool:
        return self.execute("PING") == "PONG"

    def get(self, key: str) -> Optional[str]:
        return self.execute("GET", key)

    def set(self, key: str, value, *, ex: int | None = None, px: int | None = None,
            nx: bool = False, xx: bool = False, keepttl: bool = False) -> bool:
        args: list = ["SET", key, _to_value(value)]
        if ex is not None:
            args += ["EX", ex]
        if px is not None:
            args += ["PX", px]
        if nx:
            args.append("NX")
        if xx:
            args.append("XX")
        if keepttl:
            args.append("KEEPTTL")
        return self.execute(*args) is not None

    def getdel(self, key: str) -> Optional[str]:
        return self.execute("GETDEL", key)

    def delete(self, *keys: str) -> int:
        return self.execute("DEL", *keys)

    def exists(self, *keys: str) -> int:
        return self.execute("EXISTS", *keys)

    def incrby(self, key: str, amount: int) -> int:
        return self.execute("INCRBY", key, amount)

    def incr(self, key: str) -> int:
        return self.execute("INCR", key)

    def decr(self, key: str) -> int:
        return self.execute("DECR", key)

    def decrby(self, key: str, amount: int) -> int:
        return self.execute("DECRBY", key, amount)

    def expire(self, key: str, seconds: int) -> bool:
        return self.execute("EXPIRE", key, seconds) == 1

    def pexpire(self, key: str, ms: int) -> bool:
        return self.execute("PEXPIRE", key, ms) == 1

    def ttl(self, key: str) -> int:
        return self.execute("TTL", key)

    def pttl(self, key: str) -> int:
        return self.execute("PTTL", key)

    def persist(self, key: str) -> bool:
        return self.execute("PERSIST", key) == 1

    def keys(self, pattern: str = "*") -> list[str]:
        return sorted(self.execute("KEYS", pattern))

    def dbsize(self) -> int:
        return self.execute("DBSIZE")

    def flushall(self) -> None:
        self.execute("FLUSHALL")

    def compact(self) -> str:
        return str(self.execute("COMPACT"))

    def info(self) -> dict:
        """INFO parsed into a dict; numeric fields become ints."""
        out: dict = {}
        for line in self.execute("INFO").splitlines():
            if not line or line.startswith("#") or ":" not in line:
                continue
            k, v = line.split(":", 1)
            out[k] = int(v) if v.lstrip("-").isdigit() else v
        return out

    # ---- lifecycle ------------------------------------------------------ #
    def close(self) -> None:
        self.pool.close()

    def __enter__(self) -> "KVClient":
        return self

    def __exit__(self, *exc) -> None:
        self.close()
