#!/usr/bin/env python3
"""
IronCore Broker: a Kafka-style append-only log and message broker (stdlib only).

Parts, bottom to top:

    TopicLog      one append-only file per topic. Each record has a CRC32 and
                  a sequential offset (0, 1, 2, ...). An in-memory index maps
                  offset -> byte position, so any offset is one seek away.
    OffsetStore   committed offsets per (consumer group, topic). Stored in the
                  Phase 1 KVStore, so they get its WAL, crash recovery and
                  compaction. (Kafka does the same with its internal
                  __consumer_offsets topic.) The same store keeps the retry
                  state of a message being retried (attempts, absolute due
                  time), so a restart resumes its backoff instead of
                  resetting it.
    Consumer     manual poll() / ack(): for scripts and batch jobs.
    Subscription  a handler run by a worker thread, with retries, exponential
                  backoff and a dead-letter queue (DLQ).
    EventBroker   ties these together: publish, subscribe, start/stop workers,
                  run_until_idle() for tests, close().

Delivery guarantees
-------------------
At-least-once. A message counts as consumed only once its offset is
committed (acked). If the process dies after a handler ran but before the
ack, the message is delivered again on restart, so handlers must be
idempotent (e.g. "charge invoice INV-101" checks whether INV-101 is already
paid).

Each (group, topic) pair is handled by exactly one consumer, one message at a
time, in offset order (like a single Kafka partition). A failing message
blocks the ones behind it while it waits to retry ("head-of-line"). That
keeps ordering simple and strict. The alternative, separate retry topics,
gives up ordering in exchange for throughput.

On-disk record format (same as the Phase 1 WAL):
    <crc32 as 8 hex digits> {"o":offset,"ts":epoch_ms,"k":key,"v":value,"h":headers}\\n
"""
from __future__ import annotations

import argparse
import collections
import dataclasses
import enum
import json
import logging
import os
import random
import re
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from .kv_server import FSYNC_ALWAYS, FSYNC_EVERYSEC, FSYNC_POLICIES, KVStore, decode_frame, encode_frame

log = logging.getLogger("ironcore.broker")

_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}")
DLQ_SUFFIX = ".dlq"


# --------------------------------------------------------------------------- #
# Errors and data types
# --------------------------------------------------------------------------- #
class BrokerError(Exception):
    """Misuse of the broker, or a broker that is closed."""


class LogCorruptionError(BrokerError):
    """A topic log is damaged somewhere other than its last record."""


class PermanentError(Exception):
    """Raise this from a handler when retrying cannot help (e.g. the card was
    reported stolen). The message goes to the DLQ at once."""


def _check_name(kind: str, name: str) -> str:
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
        raise BrokerError(f"invalid {kind} name {name!r}: use letters, digits, '.', '_', '-'")
    return name


@dataclass(frozen=True)
class Message:
    topic: str
    offset: int
    timestamp_ms: int
    key: Optional[str]
    value: Any
    headers: dict = field(default_factory=dict)
    attempt: int = 1  # set on delivery: 1 = first try, 2 = first retry, ...


Handler = Callable[[Message], None]


@dataclass(frozen=True)
class RetryPolicy:
    """Exponential backoff: wait base_delay * factor**(n-1) seconds after the
    n-th failure, capped at max_delay. A message is tried 1 + max_retries
    times in total.

    `jitter` (0..1) subtracts a random part of each delay, so that many
    consumers failing together do not all retry at the same moment.
    """
    max_retries: int = 3
    base_delay: float = 1.0
    factor: float = 2.0
    max_delay: float = 60.0
    jitter: float = 0.0

    def __post_init__(self) -> None:
        if self.max_retries < 0 or self.base_delay < 0 or self.factor < 1 or self.max_delay < 0:
            raise ValueError("invalid retry policy")
        if not 0.0 <= self.jitter <= 1.0:
            raise ValueError("jitter must be between 0 and 1")

    def delay(self, failures: int, rng: random.Random | None = None) -> float:
        d = min(self.max_delay, self.base_delay * self.factor ** (failures - 1))
        if self.jitter:
            d -= d * self.jitter * (rng or random).random()
        return d


class Step(enum.Enum):
    IDLE = "idle"                        # nothing to consume
    WAITING = "waiting"                  # a retry is scheduled for later
    DELIVERED = "delivered"              # handler succeeded, offset committed
    RETRY_SCHEDULED = "retry_scheduled"  # handler failed, will retry after a delay
    DEAD_LETTERED = "dead_lettered"      # gave up, message moved to the DLQ


@dataclass(frozen=True)
class StepResult:
    kind: Step
    offset: Optional[int] = None
    wait: float = 0.0                    # seconds until the next retry (WAITING / RETRY_SCHEDULED)


@dataclass(frozen=True)
class DeliveryEvent:
    """What a delivery listener (EventBroker.add_listener) is told after a
    handler ran: which message, and how it ended."""
    group: str
    topic: str
    offset: int
    kind: Step                           # DELIVERED, RETRY_SCHEDULED or DEAD_LETTERED
    attempt: int                         # 1 = first try
    key: Optional[str]
    value: Any
    headers: dict
    error: Optional[str] = None          # repr of the handler's exception, if it failed
    retry_in: Optional[float] = None     # seconds, for RETRY_SCHEDULED


DeliveryListener = Callable[[DeliveryEvent], None]


@dataclass(frozen=True)
class DrainResult:
    steps: int                           # messages handled: delivered, failed or dead-lettered
    next_retry_in: Optional[float]       # None = nothing pending; otherwise advance the clock this much


# --------------------------------------------------------------------------- #
# Topic log
# --------------------------------------------------------------------------- #
def _write_all(fd_file, data: bytes) -> None:
    """An unbuffered write can be partial; keep writing until all bytes are out."""
    view = memoryview(data)
    while view:
        n = fd_file.write(view)
        view = view[n:]


class TopicLog:
    """One topic: an append-only file plus an offset -> byte-position index."""

    def __init__(self, name: str, path: str, *, fsync: str, clock: Callable[[], float]) -> None:
        self.name = name
        self.path = path
        self.fsync_policy = fsync
        self._clock = clock
        self._lock = threading.Lock()                 # appends, the index, close
        self._appended = threading.Condition(self._lock)
        self._read_lock = threading.Lock()            # the shared read handle
        self._positions: list[int] = []               # offset -> byte position
        self._size = 0
        self._unsynced = False
        self._closed = False
        self.truncated_bytes = 0
        self._recover()
        # Unbuffered: a failed write leaves nothing in a buffer that could be
        # flushed later behind our back.
        self._wfh = open(path, "ab", buffering=0)
        self._rfh = open(path, "rb")

    # ---- recovery ------------------------------------------------------- #
    def _recover(self) -> None:
        """Rebuild the index from the file. A damaged final record (crash
        mid-write) is cut off. Damage before it, or a gap in the offsets,
        raises LogCorruptionError."""
        if not os.path.exists(self.path):
            return
        size = os.path.getsize(self.path)
        cut_at: Optional[int] = None
        with open(self.path, "rb") as f:
            pos = 0
            while pos < size:
                line = f.readline()
                end = pos + len(line)
                try:
                    record = decode_frame(line)
                except ValueError as exc:
                    if end >= size:
                        cut_at = pos
                        log.warning("topic %s: dropping torn final record (%d bytes): %s",
                                    self.name, size - pos, exc)
                        break
                    raise LogCorruptionError(
                        f"{self.path}: record at byte {pos} is corrupt ({exc})") from exc
                expected = len(self._positions)
                if record.get("o") != expected:
                    raise LogCorruptionError(
                        f"{self.path}: offset gap at byte {pos}: expected {expected}, found {record.get('o')}")
                self._positions.append(pos)
                pos = end
        if cut_at is not None:  # truncate only after the read handle is closed (Windows)
            self.truncated_bytes = size - cut_at
            with open(self.path, "r+b") as f:
                f.truncate(cut_at)
                f.flush()
                os.fsync(f.fileno())
            pos = cut_at
        self._size = pos

    # ---- writing -------------------------------------------------------- #
    def append(self, value: Any, *, key: Optional[str] = None,
               headers: Optional[dict] = None) -> Message:
        if key is not None and not isinstance(key, str):
            raise TypeError("key must be str or None")
        headers = dict(headers or {})
        with self._lock:
            if self._closed:
                raise BrokerError(f"topic {self.name!r} is closed")
            offset = len(self._positions)
            ts = int(self._clock() * 1000)
            # Encode first: a value that is not JSON-serialisable raises
            # TypeError here, before an offset is used or a byte is written.
            line = encode_frame({"o": offset, "ts": ts, "k": key, "v": value, "h": headers})
            try:
                _write_all(self._wfh, line)
                if self.fsync_policy == FSYNC_ALWAYS:
                    os.fsync(self._wfh.fileno())
                else:
                    self._unsynced = True
            except OSError:
                # e.g. disk full. Remove any partial record now; if it were
                # left in place, later appends would turn it into mid-log
                # corruption.
                try:
                    os.ftruncate(self._wfh.fileno(), self._size)
                except OSError:
                    log.exception("topic %s: could not roll back a partial write", self.name)
                raise
            self._positions.append(self._size)
            self._size += len(line)
            self._appended.notify_all()
        return Message(self.name, offset, ts, key, value, headers)

    def sync(self) -> None:
        with self._lock:
            if not self._closed and self._unsynced:
                os.fsync(self._wfh.fileno())
                self._unsynced = False

    # ---- reading -------------------------------------------------------- #
    @property
    def end_offset(self) -> int:
        """The offset the next published message will get (= message count)."""
        with self._lock:
            return len(self._positions)

    def read(self, offset: int, max_messages: int = 100) -> list[Message]:
        if offset < 0:
            raise BrokerError("offset must be >= 0")
        with self._lock:
            if self._closed:
                raise BrokerError(f"topic {self.name!r} is closed")
            end = len(self._positions)
            if offset >= end or max_messages <= 0:
                return []
            stop = min(end, offset + max_messages)
            start_pos = self._positions[offset]
            end_pos = self._positions[stop] if stop < end else self._size
        with self._read_lock:
            self._rfh.seek(start_pos)
            data = self._rfh.read(end_pos - start_pos)
        messages = []
        for line in data.splitlines(keepends=True):
            try:
                r = decode_frame(line)  # the checksum is checked on every read
            except ValueError as exc:
                raise LogCorruptionError(f"{self.path}: corrupt record while reading: {exc}") from exc
            messages.append(Message(self.name, r["o"], r["ts"], r["k"], r["v"], r["h"]))
        return messages

    def wait_for(self, offset: int, timeout: float) -> bool:
        """Block until a message at `offset` exists, the timeout runs out, or
        the log is woken by wake() or close()."""
        with self._appended:
            return self._appended.wait_for(
                lambda: len(self._positions) > offset or self._closed, timeout)

    def wake(self) -> None:
        with self._appended:
            self._appended.notify_all()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._appended.notify_all()
            with self._read_lock:
                os.fsync(self._wfh.fileno())
                self._wfh.close()
                self._rfh.close()


# --------------------------------------------------------------------------- #
# Consumer-group offsets
# --------------------------------------------------------------------------- #
class OffsetStore:
    """Committed offset = the next offset the group should read (as in Kafka).
    Commits only move forward, so a late or duplicate ack is harmless."""

    def __init__(self, path: str, fsync: str) -> None:
        self._kv = KVStore(path, fsync=fsync, background=True, hz=2)

    @staticmethod
    def _key(group: str, topic: str) -> str:
        return f"offset:{group}:{topic}"   # names cannot contain ':' (see _NAME_RE)

    def get(self, group: str, topic: str) -> int:
        value = self._kv.get(self._key(group, topic))
        return int(value) if value is not None else 0

    def commit(self, group: str, topic: str, next_offset: int) -> bool:
        with self._kv.atomic():
            if next_offset <= self.get(group, topic):
                return False
            self._kv.set(self._key(group, topic), next_offset)
            return True

    # ---- retry state ---------------------------------------------------- #
    # A message that is being retried has a record next to its group's offset:
    #     retry:<group>:<topic> -> {"offset", "failures", "first_failed_ms", "due"}
    # so a restart continues the backoff (attempt 3 stays attempt 3, and the
    # remaining wait is kept) instead of starting the message over at attempt 1.
    @staticmethod
    def _retry_key(group: str, topic: str) -> str:
        return f"retry:{group}:{topic}"

    def load_retry(self, group: str, topic: str) -> Optional[dict]:
        raw = self._kv.get(self._retry_key(group, topic))
        if raw is None:
            return None
        try:
            state = json.loads(raw)
            return {"offset": int(state["offset"]), "failures": int(state["failures"]),
                    "first_failed_ms": state.get("first_failed_ms"), "due": float(state["due"])}
        except (ValueError, KeyError, TypeError):
            log.warning("ignoring unreadable retry state for %s/%s: %r", group, topic, raw)
            return None

    def save_retry(self, group: str, topic: str, *, offset: int, failures: int,
                   first_failed_ms: Optional[int], due: float) -> None:
        self._kv.set(self._retry_key(group, topic), json.dumps(
            {"offset": offset, "failures": failures, "first_failed_ms": first_failed_ms, "due": due},
            separators=(",", ":")))

    def clear_retry(self, group: str, topic: str) -> None:
        self._kv.delete(self._retry_key(group, topic))

    def all(self) -> dict[tuple[str, str], int]:
        out = {}
        for key in self._kv.keys("offset:*"):
            _, group, topic = key.split(":", 2)
            out[(group, topic)] = int(self._kv.get(key))
        return out

    def close(self) -> None:
        self._kv.close()


# --------------------------------------------------------------------------- #
# Consumers
# --------------------------------------------------------------------------- #
class Consumer:
    """Manual consumer: poll() for messages, then ack() what you finished.

    ack(offset) is cumulative, as in Kafka: it commits every offset up to and
    including `offset`. Anything polled but not acked is delivered again after
    a restart.
    """

    def __init__(self, broker: "EventBroker", group: str, topic: str) -> None:
        self.group, self.topic = group, topic
        self._broker = broker
        self._log = broker.topic(topic)
        self.position = broker.committed(group, topic)
        self._closed = False

    def poll(self, max_messages: int = 100, timeout: float = 0.0) -> list[Message]:
        if self._closed:
            raise BrokerError("consumer is closed")
        batch = self._log.read(self.position, max_messages)
        if not batch and timeout > 0 and self._log.wait_for(self.position, timeout):
            batch = self._log.read(self.position, max_messages)
        if batch:
            self.position = batch[-1].offset + 1
        return batch

    def ack(self, offset: int) -> None:
        if not 0 <= offset < self.position:
            raise BrokerError(f"cannot ack offset {offset}: it has not been delivered (position {self.position})")
        self._broker._offsets.commit(self.group, self.topic, offset + 1)

    def seek(self, offset: int) -> None:
        if not 0 <= offset <= self._log.end_offset:
            raise BrokerError(f"offset {offset} is out of range")
        self.position = offset

    @property
    def committed(self) -> int:
        return self._broker.committed(self.group, self.topic)

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._broker._release(self.group, self.topic)

    def __enter__(self) -> "Consumer":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


class Subscription:
    """Runs a handler over a topic for one consumer group. It handles one
    message at a time, with retries, backoff and the DLQ. step() advances it
    by one unit of work; a worker thread or run_until_idle() calls it."""

    def __init__(self, broker: "EventBroker", group: str, topic: str, handler: Handler,
                 retry: RetryPolicy, dlq_topic: str) -> None:
        self.group, self.topic, self.dlq_topic = group, topic, dlq_topic
        self.handler = handler
        self.retry = retry
        self._broker = broker
        self._log = broker.topic(topic)
        self._lock = threading.Lock()
        self.position = broker.committed(group, topic)
        self._buffer: collections.deque[Message] = collections.deque()
        self._current: Optional[Message] = None
        self._failures = 0
        self._due = 0.0
        self._first_failed_ms: Optional[int] = None
        self.last_error: Optional[BaseException] = None
        self.stats = {"delivered": 0, "failures": 0, "retries": 0, "dead_lettered": 0}
        # Backoff state saved by an earlier run, applied when that message comes up.
        self._saved_retry = broker._offsets.load_retry(group, topic)
        if self._saved_retry is not None and self._saved_retry["offset"] < self.position:
            # Left behind by a crash between committing the offset and clearing it.
            broker._offsets.clear_retry(group, topic)
            self._saved_retry = None

    def step(self) -> StepResult:
        with self._lock:
            result, msg, exc = self._step_locked()
        if msg is not None:
            # Outside the lock: a listener must never be able to stall delivery.
            self._broker._notify(DeliveryEvent(
                self.group, self.topic, msg.offset, result.kind, msg.attempt, msg.key, msg.value,
                msg.headers, error=None if exc is None else repr(exc),
                retry_in=result.wait if result.kind is Step.RETRY_SCHEDULED else None))
        return result

    def _step_locked(self) -> tuple[StepResult, Optional[Message], Optional[Exception]]:
        now = self._broker._clock()
        if self._current is None:
            if not self._buffer:
                self._buffer.extend(self._log.read(self.position, 100))
            if not self._buffer:
                return StepResult(Step.IDLE), None, None
            self._current = self._buffer.popleft()
            saved, self._saved_retry = self._saved_retry, None
            if saved is not None and saved["offset"] == self._current.offset:
                self._failures = saved["failures"]
                self._first_failed_ms = saved["first_failed_ms"]
                self._due = saved["due"]
                log.info("%s/%s offset %d: resuming after %d failed attempt(s)",
                         self.group, self.topic, self._current.offset, self._failures)
        if now < self._due:
            return StepResult(Step.WAITING, self._current.offset, self._due - now), None, None

        msg = dataclasses.replace(self._current, attempt=self._failures + 1)
        try:
            self.handler(msg)
        except Exception as exc:  # the handler's failure is data for the retry logic
            return self._on_failure(msg, exc, now), msg, exc
        self._finish(msg.offset)
        self.stats["delivered"] += 1
        return StepResult(Step.DELIVERED, msg.offset), msg, None

    def _on_failure(self, msg: Message, exc: Exception, now: float) -> StepResult:
        self._failures += 1
        self.stats["failures"] += 1
        self.last_error = exc
        if self._first_failed_ms is None:
            self._first_failed_ms = int(now * 1000)
        if isinstance(exc, PermanentError) or self._failures > self.retry.max_retries:
            self._broker._dead_letter(self, msg, exc, self._failures, self._first_failed_ms)
            self._finish(msg.offset)
            self.stats["dead_lettered"] += 1
            return StepResult(Step.DEAD_LETTERED, msg.offset)
        delay = self.retry.delay(self._failures, self._broker._rng)
        self._due = now + delay
        # Persist before waiting, so a restart neither forgets the attempts
        # nor skips the backoff. (A crash between the handler failing and
        # this write loses one count: the message is retried one extra time,
        # which at-least-once delivery allows.)
        self._broker._offsets.save_retry(self.group, self.topic, offset=msg.offset, failures=self._failures,
                                         first_failed_ms=self._first_failed_ms, due=self._due)
        self.stats["retries"] += 1
        log.info("%s/%s offset %d failed (attempt %d): %r; retrying in %.2fs",
                 self.group, self.topic, msg.offset, msg.attempt, exc, delay)
        return StepResult(Step.RETRY_SCHEDULED, msg.offset, delay)

    def _finish(self, offset: int) -> None:
        self._broker._offsets.commit(self.group, self.topic, offset + 1)  # the ack
        if self._failures:
            self._broker._offsets.clear_retry(self.group, self.topic)
        self.position = offset + 1
        self._current = None
        self._failures = 0
        self._due = 0.0
        self._first_failed_ms = None


# --------------------------------------------------------------------------- #
# Broker
# --------------------------------------------------------------------------- #
class EventBroker:
    """Layout on disk:
        <data_dir>/topics/<topic>.log
        <data_dir>/offsets.wal          (a KVStore WAL)
    """

    def __init__(self, data_dir: str | os.PathLike, *, fsync: str = FSYNC_EVERYSEC,
                 clock: Callable[[], float] = time.time, poll_interval: float = 0.05,
                 rng: Optional[random.Random] = None) -> None:
        if fsync not in FSYNC_POLICIES:
            raise ValueError(f"fsync must be one of {FSYNC_POLICIES}")
        self.data_dir = os.fspath(data_dir)
        self._topics_dir = os.path.join(self.data_dir, "topics")
        os.makedirs(self._topics_dir, exist_ok=True)
        self.fsync_policy = fsync
        self._clock = clock
        self._poll_interval = poll_interval
        self._rng = rng or random.Random()
        self._lock = threading.RLock()
        self._topics: dict[str, TopicLog] = {}
        self._claims: set[tuple[str, str]] = set()
        self._subs: list[Subscription] = []
        self._listeners: list[DeliveryListener] = []
        self._threads: dict[int, threading.Thread] = {}
        self._stop = threading.Event()
        self._closing = threading.Event()
        self._running = False
        self._closed = False

        self._offsets = OffsetStore(os.path.join(self.data_dir, "offsets.wal"), fsync)
        for fn in sorted(os.listdir(self._topics_dir)):  # open existing topics now
            if fn.endswith(".log"):
                self.topic(fn[:-4])

        self._flusher: Optional[threading.Thread] = None
        if fsync == FSYNC_EVERYSEC:
            self._flusher = threading.Thread(target=self._flush_loop, name="broker-fsync", daemon=True)
            self._flusher.start()

    # ---- topics & producing -------------------------------------------- #
    def topic(self, name: str) -> TopicLog:
        """Return the topic's log, creating the topic on first use."""
        _check_name("topic", name)
        with self._lock:
            self._check_open()
            t = self._topics.get(name)
            if t is None:
                t = TopicLog(name, os.path.join(self._topics_dir, name + ".log"),
                             fsync=self.fsync_policy, clock=self._clock)
                self._topics[name] = t
            return t

    def topics(self) -> list[str]:
        with self._lock:
            return sorted(self._topics)

    def publish(self, topic: str, value: Any, *, key: Optional[str] = None,
                headers: Optional[dict] = None) -> Message:
        return self.topic(topic).append(value, key=key, headers=headers)

    # ---- offsets -------------------------------------------------------- #
    def committed(self, group: str, topic: str) -> int:
        return self._offsets.get(_check_name("group", group), _check_name("topic", topic))

    def lag(self, group: str, topic: str) -> int:
        return self.topic(topic).end_offset - self.committed(group, topic)

    def committed_offsets(self) -> dict[tuple[str, str], int]:
        return self._offsets.all()

    def _claim(self, group: str, topic: str) -> None:
        _check_name("group", group)
        _check_name("topic", topic)
        with self._lock:
            self._check_open()
            if (group, topic) in self._claims:
                raise BrokerError(f"group {group!r} already has an active consumer on {topic!r}")
            self._claims.add((group, topic))

    def _release(self, group: str, topic: str) -> None:
        with self._lock:
            self._claims.discard((group, topic))

    # ---- consuming ------------------------------------------------------ #
    def consumer(self, group: str, topic: str) -> Consumer:
        self._claim(group, topic)
        try:
            return Consumer(self, group, topic)
        except BaseException:
            self._release(group, topic)
            raise

    def subscribe(self, group: str, topic: str, handler: Handler, *,
                  retry: RetryPolicy = RetryPolicy(), dlq_topic: Optional[str] = None) -> Subscription:
        self._claim(group, topic)
        try:
            sub = Subscription(self, group, topic, handler, retry, dlq_topic or topic + DLQ_SUFFIX)
        except BaseException:
            self._release(group, topic)
            raise
        with self._lock:
            self._subs.append(sub)
            if self._running:
                self._spawn(sub)
        return sub

    def add_listener(self, fn: DeliveryListener) -> None:
        """Call `fn` after every handler outcome (delivered, retry scheduled,
        dead-lettered), on the thread that ran the handler. Listeners are for
        observing (live dashboards, metrics); an exception in one is logged
        and ignored, and it cannot affect delivery or offsets."""
        with self._lock:
            self._listeners.append(fn)

    def remove_listener(self, fn: DeliveryListener) -> None:
        with self._lock:
            if fn in self._listeners:
                self._listeners.remove(fn)

    def _notify(self, event: DeliveryEvent) -> None:
        with self._lock:
            listeners = list(self._listeners)
        for fn in listeners:
            try:
                fn(event)
            except Exception:
                log.exception("delivery listener %r failed", fn)

    def _dead_letter(self, sub: Subscription, msg: Message, exc: Exception,
                     attempts: int, first_failed_ms: Optional[int]) -> Message:
        headers = dict(msg.headers)
        headers.update({
            "dlq.source_topic": msg.topic,
            "dlq.source_offset": msg.offset,
            "dlq.group": sub.group,
            "dlq.attempts": attempts,
            "dlq.error_type": type(exc).__name__,
            "dlq.reason": str(exc) or repr(exc),
            "dlq.permanent": isinstance(exc, PermanentError),
            "dlq.original_timestamp_ms": msg.timestamp_ms,
            "dlq.first_failed_ms": first_failed_ms,
            "dlq.failed_at_ms": int(self._clock() * 1000),
        })
        log.warning("%s/%s offset %d -> %s after %d attempt(s): %r",
                    sub.group, msg.topic, msg.offset, sub.dlq_topic, attempts, exc)
        # Write to the DLQ first, then ack the original. A crash between the
        # two can put the message in the DLQ twice, but never loses it.
        return self.publish(sub.dlq_topic, msg.value, key=msg.key, headers=headers)

    # ---- running handlers ----------------------------------------------- #
    def start(self) -> None:
        """Start one worker thread per subscription."""
        with self._lock:
            self._check_open()
            if self._running:
                return
            self._stop.clear()
            self._running = True
            for sub in self._subs:
                self._spawn(sub)

    def _spawn(self, sub: Subscription) -> None:
        t = threading.Thread(target=self._worker_loop, args=(sub,),
                             name=f"broker-{sub.group}-{sub.topic}", daemon=True)
        self._threads[id(sub)] = t
        t.start()

    def _worker_loop(self, sub: Subscription) -> None:
        while not self._stop.is_set():
            try:
                result = sub.step()
            except Exception:  # broker failure (disk, corruption): log it, back off, keep going
                log.exception("worker %s/%s failed", sub.group, sub.topic)
                self._stop.wait(self._poll_interval)
                continue
            if result.kind is Step.IDLE:
                sub._log.wait_for(sub.position, self._poll_interval)
            elif result.kind in (Step.WAITING, Step.RETRY_SCHEDULED):
                self._stop.wait(min(result.wait, self._poll_interval))

    def stop(self, timeout: float = 5.0) -> None:
        """Stop the workers. A handler that is running finishes first; nothing
        is interrupted mid-message."""
        with self._lock:
            if not self._running:
                return
            self._stop.set()
            topics = list(self._topics.values())
            threads = list(self._threads.values())
            self._threads.clear()
            self._running = False
        for t in topics:
            t.wake()
        for th in threads:
            th.join(timeout)

    def run_until_idle(self, max_steps: int = 1_000_000) -> DrainResult:
        """Run every subscription on the calling thread until no work is due
        right now. Deterministic: tests and the demo use it with a fake clock
        instead of worker threads and real sleeping."""
        with self._lock:
            if self._running:
                raise BrokerError("workers are running; call stop() first")
            subs = list(self._subs)
        steps = 0
        while steps < max_steps:
            progressed = False
            waits: list[float] = []
            for sub in subs:
                r = sub.step()
                if r.kind is Step.IDLE:
                    continue
                if r.kind is Step.WAITING:
                    waits.append(r.wait)
                    continue
                steps += 1
                progressed = True
            if not progressed:
                return DrainResult(steps, min(waits) if waits else None)
        raise BrokerError(f"run_until_idle exceeded {max_steps} steps")

    # ---- lifecycle ------------------------------------------------------ #
    def _flush_loop(self) -> None:
        while not self._closing.wait(1.0):
            with self._lock:
                topics = list(self._topics.values())
            for t in topics:
                try:
                    t.sync()
                except Exception:
                    log.exception("fsync of topic %s failed", t.name)

    def _check_open(self) -> None:
        if self._closed:
            raise BrokerError("broker is closed")

    def close(self) -> None:
        self.stop()
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._closing.set()
            topics = list(self._topics.values())
        if self._flusher is not None:
            self._flusher.join(timeout=5)
        for t in topics:
            t.close()
        self._offsets.close()

    def __enter__(self) -> "EventBroker":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


# --------------------------------------------------------------------------- #
# Demo: python -m engine.event_broker demo
# --------------------------------------------------------------------------- #
class SimClock:
    """A simulated clock, so the demo can show minutes of backoff instantly."""

    def __init__(self, start: float = 1_766_000_000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


def _drain(broker: EventBroker, clock: SimClock) -> None:
    """Run handlers, jumping the clock to each scheduled retry."""
    while True:
        result = broker.run_until_idle()
        if result.next_retry_in is None:
            return
        clock.advance(result.next_retry_in)


def _run_demo(_args) -> None:
    def h(title: str) -> None:
        print(f"\n=== {title} " + "=" * max(0, 64 - len(title)))

    clock = SimClock()
    t0 = clock()

    def say(text: str) -> None:
        print(f"  [t+{clock() - t0:5.1f}s] {text}")

    audit_trail: list[dict] = []

    def wire(broker: EventBroker) -> None:
        """Register the gym's handlers (done again after each restart)."""

        def audit(action: str, **details) -> None:
            broker.publish("audit.log", {"action": action, **details}, key=details.get("member"))

        def on_expiring(m: Message) -> None:
            v = m.value
            say(f"notifications  email {v['member']}: your {v['plan']} plan ends in {v['days_left']} day{'s' if v['days_left'] != 1 else ''}")
            audit("expiry_alert_sent", member=v["member"])

        def on_payment_failed(m: Message) -> None:
            inv = m.value["invoice"]
            if inv == "INV-101" and m.attempt < 3:
                say(f"billing        {inv} attempt {m.attempt}: gateway timeout")
                raise TimeoutError("gateway timeout")
            if inv == "INV-102":
                say(f"billing        {inv} attempt {m.attempt}: bank unreachable")
                raise ConnectionError("issuing bank unreachable")
            if inv == "INV-103":
                say(f"billing        {inv} attempt {m.attempt}: card reported stolen (permanent)")
                raise PermanentError("card reported stolen")
            say(f"billing        {inv} attempt {m.attempt}: charged Rs {m.value['amount']}")
            audit("payment_recovered", member=m.value["member"], invoice=inv)

        def on_inactive(m: Message) -> None:
            say(f"engagement     push to {m.value['member']}: \"We miss you! Your streak is waiting.\"")
            audit("inactivity_nudge_sent", member=m.value["member"])

        broker.subscribe("notifications", "membership.expiring", on_expiring)
        broker.subscribe("billing", "payment.failed", on_payment_failed,
                         retry=RetryPolicy(max_retries=3, base_delay=2.0, factor=2.0))
        broker.subscribe("engagement", "member.inactive_5d", on_inactive)
        broker.subscribe("auditor", "audit.log", lambda m: audit_trail.append(m.value))

    workdir = tempfile.mkdtemp(prefix="ironcore-broker-")
    try:
        broker = EventBroker(workdir, clock=clock, fsync=FSYNC_ALWAYS)
        wire(broker)

        h("1. Producers publish gym events")
        for member, plan, days in [("member:1042", "Gold", 7), ("member:2077", "Silver", 3)]:
            broker.publish("membership.expiring", {"member": member, "plan": plan, "days_left": days}, key=member)
        for inv, member, amt in [("INV-101", "member:1042", 4999), ("INV-102", "member:3001", 2999),
                                 ("INV-103", "member:4100", 1999)]:
            broker.publish("payment.failed", {"invoice": inv, "member": member, "amount": amt}, key=member)
        broker.publish("member.inactive_5d", {"member": "member:2077", "last_visit": "2026-12-18"})
        for name in broker.topics():
            print(f"  {name:<22} {broker.topic(name).end_offset} message(s)")

        h("2. Workers consume (billing: 3 retries, backoff 2s -> 4s -> 8s)")
        _drain(broker, clock)

        h("3. Dead-letter queue: payment.failed.dlq")
        for m in broker.topic("payment.failed.dlq").read(0):
            hd = m.headers
            print(f"  dlq#{m.offset} {m.value['invoice']}  source offset {hd['dlq.source_offset']}  "
                  f"attempts {hd['dlq.attempts']}  {hd['dlq.error_type']}: {hd['dlq.reason']}  "
                  f"permanent={hd['dlq.permanent']}")
        print(f"  audit trail: {len(audit_trail)} entries, latest {audit_trail[-1]}")

        h("4. Crash with an un-acked message, then restart")
        reports = broker.consumer("reports", "member.inactive_5d")
        polled = reports.poll()
        print(f"  reports consumer polled offset {polled[0].offset} but crashed before ack()")
        broker.close()  # handlers are code, not data: they are registered again after restart

        broker = EventBroker(workdir, clock=clock, fsync=FSYNC_ALWAYS)
        print("  committed offsets after restart:")
        for (group, topic), off in sorted(broker.committed_offsets().items()):
            print(f"    {group:<14} {topic:<22} next={off}  lag={broker.lag(group, topic)}")
        wire(broker)
        broker.publish("membership.expiring", {"member": "member:5150", "plan": "Platinum", "days_left": 1},
                       key="member:5150")
        print("  draining: only the new event should run, nothing already acked:")
        _drain(broker, clock)
        with broker.consumer("reports", "member.inactive_5d") as again:
            m = again.poll()[0]
            print(f"  reports consumer gets offset {m.offset} again (at-least-once) and acks it")
            again.ack(m.offset)
        broker.close()
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="event_broker", description="IronCore event broker")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("demo", help="walk through the gym event flows")
    p.set_defaults(fn=_run_demo)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.ERROR, format="%(name)s %(levelname)s %(message)s")
    args.fn(args)


if __name__ == "__main__":
    main()
