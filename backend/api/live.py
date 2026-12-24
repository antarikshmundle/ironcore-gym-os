"""
Live events for the frontend over Server-Sent Events (GET /events/stream).

Where the events come from
--------------------------
    topic tail      a follower reads new messages from the broker's topic logs
                    (member.checked_in, member.checked_out, floor.occupancy,
                    device.status and every *.dlq topic), exactly like a consumer, but it never
                    commits offsets: it starts at the end of each log and only
                    watches. Handlers are untouched by it.
    delivery hook   EventBroker.add_listener tells us how each handler run
                    ended. Billing retries ("attempt 2 failed, next try in
                    60 s"), settlements and dead-letters only exist there, not
                    in any topic.
    stats           broker lag and KV figures, sampled every couple of seconds
                    while a staff member is watching, sent only when changed.

Event types (SSE `event:` field) and who may see them
-----------------------------------------------------
    hello        once per connection: boot id, resync flag, occupancy now
    occupancy    {occupancy, capacity, utilization_pct, as_of}     everyone
    checkin      {member_id, member_name, check_in_id, at,         staff + that member
                  method: qr | biometric | manual, device_id}
    checkout     {member_id, member_name, check_in_id, at}         staff + that member
    billing      {invoice_id, member_id, state, attempt, ...}      staff + that member
                 state: retrying | settled | dead_lettered
    dlq          a dead-lettered message, as in GET /admin/dlq     staff
    audit        {action, member_id}: an audit row was written     staff
    device       {device_id, name, branch, kind, online, ...}      staff
                 a device came online or missed its heartbeats
    stats        {broker, kv}: GET /admin/broker + GET /admin/kv   staff (latest only)

Resuming after a reconnect
--------------------------
Every event has an id "<boot>-<seq>". Browsers (and our fetch-based client)
send the last one back as Last-Event-ID. If it belongs to this process run
and is still in the ring buffer, the missed events are replayed and nothing
is lost. Otherwise (the API restarted, or the client was away too long) the
hello event says resync=true and the client refetches its state over REST.
"""
from __future__ import annotations

import asyncio
import collections
import json
import logging
import secrets
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Optional, Union

from engine.event_broker import DLQ_SUFFIX, DeliveryEvent, Step

if TYPE_CHECKING:
    from api.auth import Principal
    from api.services import GymServices

log = logging.getLogger("ironcore.live")

# Who may see an event: everyone signed in, staff only, or staff plus one member.
Audience = Union[str, tuple[str, int]]
ALL, STAFF = "all", "staff"

FOLLOWED_TOPICS = ("member.checked_in", "member.checked_out", "floor.occupancy", "device.status")


def member_audience(member_id: Optional[int]) -> Audience:
    return STAFF if member_id is None else ("member", int(member_id))


def can_see(p: "Principal", audience: Audience) -> bool:
    if audience == ALL or p.is_staff:
        return True
    if audience == STAFF:
        return False
    return p.member_id == audience[1]


@dataclass(frozen=True)
class LiveEvent:
    seq: int
    id: Optional[str]              # None for latest-only events (stats): they cannot be replayed
    type: str
    data: dict
    audience: Audience

    def encode(self) -> str:
        return sse_frame(self.type, self.data, event_id=self.id)


def sse_frame(event: str, data: Any, *, event_id: Optional[str] = None) -> str:
    """One SSE message. JSON never contains a raw newline, so one data: line
    is enough."""
    head = f"id: {event_id}\n" if event_id else ""
    body = json.dumps(data, default=str, separators=(",", ":"))
    return f"{head}event: {event}\ndata: {body}\n\n"


class Subscriber:
    """One open stream. The hub pushes from worker threads; the stream's
    coroutine pulls on the event loop. The deque is the hand-over point and
    loop.call_soon_threadsafe wakes the coroutine."""

    def __init__(self, principal: "Principal", loop: asyncio.AbstractEventLoop, max_pending: int) -> None:
        self.principal = principal
        self.loop = loop
        self.max_pending = max_pending
        self.pending: collections.deque[LiveEvent] = collections.deque()
        self.wakeup = asyncio.Event()
        self.overflowed = False     # too slow to keep up: told to reconnect (and resync)
        self.closed = False

    def push(self, event: LiveEvent) -> None:
        if self.closed or self.overflowed:
            return
        if len(self.pending) >= self.max_pending:
            self.overflowed = True
        else:
            self.pending.append(event)
        self._wake()

    def close(self) -> None:
        self.closed = True
        self._wake()

    def _wake(self) -> None:
        try:
            self.loop.call_soon_threadsafe(self.wakeup.set)
        except RuntimeError:        # the loop is gone: nobody is listening any more
            self.closed = True

    async def get(self, timeout: float) -> list[LiveEvent]:
        """Wait up to `timeout` seconds; return what arrived (maybe nothing)."""
        if not self.pending and not self.closed and not self.overflowed:
            try:
                await asyncio.wait_for(self.wakeup.wait(), timeout)
            except asyncio.TimeoutError:
                pass
        self.wakeup.clear()          # clear first: a push after this sets it again
        out = []
        while self.pending:
            out.append(self.pending.popleft())
        return out


class LiveHub:
    def __init__(self, svc: "GymServices", *, buffer_size: int = 1000, max_pending: int = 2000,
                 poll_interval: float = 0.1, stats_interval: float = 2.0) -> None:
        self.svc = svc
        self.boot = secrets.token_hex(4)
        self.max_pending = max_pending
        self.poll_interval = poll_interval
        self.stats_interval = stats_interval
        self._lock = threading.Lock()
        self._seq = 0
        self._ring: collections.deque[LiveEvent] = collections.deque(maxlen=buffer_size)
        self._subs: set[Subscriber] = set()
        self._cursors: dict[str, int] = {}
        self._latest_stats: Optional[dict] = None
        self._last_stats_at = 0.0
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.stats = {"published": 0, "subscribers_total": 0, "dropped_slow": 0}

        broker = svc.broker
        # Start every followed log at its end: the stream is "from now on".
        for topic in FOLLOWED_TOPICS:
            self._cursors[topic] = broker.topic(topic).end_offset
        for sub in list(broker._subs):
            self._cursors[sub.dlq_topic] = broker.topic(sub.dlq_topic).end_offset
        broker.add_listener(self._on_delivery)

    # ---- lifecycle ------------------------------------------------------ #
    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="live-hub", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(self.poll_interval):
            try:
                self.pump()
            except Exception:
                log.exception("live hub pump failed")

    def close(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
        self.svc.broker.remove_listener(self._on_delivery)
        with self._lock:
            subs = list(self._subs)
            self._subs.clear()
        for s in subs:
            s.close()

    # ---- publishing ----------------------------------------------------- #
    def publish(self, type_: str, data: dict, audience: Audience = STAFF, *, buffered: bool = True) -> LiveEvent:
        """Send an event to every subscriber allowed to see it. Thread-safe.
        Fan-out happens under the lock so every subscriber sees events in id
        order (pushing is only a deque append and a wake-up)."""
        with self._lock:
            if buffered:
                self._seq += 1
                event = LiveEvent(self._seq, f"{self.boot}-{self._seq}", type_, data, audience)
                self._ring.append(event)
            else:
                event = LiveEvent(self._seq, None, type_, data, audience)
            for s in self._subs:
                if can_see(s.principal, audience):
                    s.push(event)
            self.stats["published"] += 1
        return event

    def subscribe(self, principal: "Principal", loop: asyncio.AbstractEventLoop,
                  last_event_id: Optional[str] = None) -> tuple[Subscriber, bool]:
        """Register a stream. Returns (subscriber, resync). Missed events are
        queued first, under the same lock as live fan-out, so there is no gap
        and no duplicate between replay and live events."""
        sub = Subscriber(principal, loop, self.max_pending)
        with self._lock:
            resync = False
            if last_event_id:
                boot, _, seq_text = last_event_id.partition("-")
                oldest = self._ring[0].seq if self._ring else self._seq + 1
                if boot != self.boot or not seq_text.isdigit():
                    resync = True                      # another process run: ids mean nothing here
                else:
                    last = int(seq_text)
                    if last > self._seq or last < oldest - 1:
                        resync = True                  # from the future, or fell out of the buffer
                    else:
                        for ev in self._ring:
                            if ev.seq > last and can_see(principal, ev.audience):
                                sub.push(ev)
            if principal.is_staff and self._latest_stats is not None:
                sub.push(LiveEvent(self._seq, None, "stats", self._latest_stats, STAFF))
            self._subs.add(sub)
            self.stats["subscribers_total"] += 1
        return sub, resync

    def unsubscribe(self, sub: Subscriber) -> None:
        with self._lock:
            self._subs.discard(sub)
            if sub.overflowed:
                self.stats["dropped_slow"] += 1
        sub.closed = True

    @property
    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subs)

    # ---- sources -------------------------------------------------------- #
    def pump(self) -> int:
        """One pass: tail the followed logs, then refresh stats if due.
        Called by the hub thread; tests call it directly. Returns the number
        of events published."""
        published = 0
        broker = self.svc.broker
        for topic in broker.topics():
            if topic not in self._cursors:
                if not topic.endswith(DLQ_SUFFIX):
                    continue
                self._cursors[topic] = 0          # a DLQ born after we started: all of it is new
            while True:
                batch = broker.topic(topic).read(self._cursors[topic], 200)
                if not batch:
                    break
                for msg in batch:
                    published += self._from_topic(topic, msg)
                self._cursors[topic] = batch[-1].offset + 1
        if self._staff_watching() and time.monotonic() - self._last_stats_at >= self.stats_interval:
            published += self.refresh_stats()
        return published

    def refresh_stats(self, *, force: bool = False) -> int:
        self._last_stats_at = time.monotonic()
        snapshot = {"broker": self.svc.broker_status(), "kv": self.svc.kv_status()}
        with self._lock:
            if not force and snapshot == self._latest_stats:
                return 0
            self._latest_stats = snapshot
        self.publish("stats", snapshot, STAFF, buffered=False)
        return 1

    def _staff_watching(self) -> bool:
        with self._lock:
            return any(s.principal.is_staff for s in self._subs)

    def _from_topic(self, topic: str, msg) -> int:
        v = msg.value if isinstance(msg.value, dict) else {}
        if topic in ("member.checked_in", "member.checked_out"):
            kind = "checkin" if topic == "member.checked_in" else "checkout"
            self.publish(kind, {"member_id": v.get("member_id"), "member_name": v.get("member_name"),
                                "check_in_id": v.get("check_in_id"), "at": v.get("at"),
                                "method": v.get("method"), "device_id": v.get("device_id")},
                         member_audience(v.get("member_id")))
            if "occupancy" in v:
                self._occupancy(v["occupancy"])
                return 2
            return 1
        if topic == "floor.occupancy":
            self._occupancy(v.get("occupancy", 0))
            return 1
        if topic == "device.status":
            self.publish("device", v, STAFF)
            return 1
        if topic.endswith(DLQ_SUFFIX):
            self.publish("dlq", {"topic": topic, "offset": msg.offset, "timestamp_ms": msg.timestamp_ms,
                                 "key": msg.key, "value": msg.value, "headers": msg.headers}, STAFF)
            return 1
        return 0

    def _occupancy(self, n: int) -> None:
        cap = self.svc.settings.floor_capacity
        self.publish("occupancy", {"occupancy": n, "capacity": cap,
                                   "utilization_pct": round(100 * n / cap, 1) if cap else 0.0,
                                   "as_of": self.svc.now()}, ALL)

    def _on_delivery(self, ev: DeliveryEvent) -> None:
        """Runs on broker worker threads right after a handler finished."""
        v = ev.value if isinstance(ev.value, dict) else {}
        if ev.group == "billing":
            state = {Step.DELIVERED: "settled", Step.RETRY_SCHEDULED: "retrying",
                     Step.DEAD_LETTERED: "dead_lettered"}[ev.kind]
            self.publish("billing", {"invoice_id": v.get("invoice_id"), "member_id": v.get("member_id"),
                                     "state": state, "attempt": ev.attempt, "retry_in": ev.retry_in,
                                     "error": ev.error, "at": self.svc.now()},
                         member_audience(v.get("member_id")))
        elif ev.group == "auditor" and ev.kind is Step.DELIVERED:
            self.publish("audit", {"action": v.get("action"), "member_id": v.get("member_id")}, STAFF)
