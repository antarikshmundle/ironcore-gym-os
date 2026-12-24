"""Tests for engine.event_broker: topic logs, consumer groups, retries, DLQ, concurrency."""
from __future__ import annotations

import os
import threading
import time

import pytest

from engine.event_broker import (
    BrokerError,
    DrainResult,
    EventBroker,
    LogCorruptionError,
    Message,
    PermanentError,
    RetryPolicy,
    Step,
)
from engine.kv_server import FSYNC_ALWAYS, FSYNC_NO, encode_frame


class FakeClock:
    def __init__(self, start: float = 1_766_000_000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def data_dir(tmp_path) -> str:
    return str(tmp_path / "broker")


@pytest.fixture
def open_broker(data_dir, clock):
    """Factory for brokers on the same data dir. Closes every broker it made."""
    made: list[EventBroker] = []

    def _open(**kw) -> EventBroker:
        kw.setdefault("clock", clock)
        kw.setdefault("fsync", FSYNC_ALWAYS)
        b = EventBroker(data_dir, **kw)
        made.append(b)
        return b

    yield _open
    for b in made:
        b.close()


@pytest.fixture
def broker(open_broker) -> EventBroker:
    return open_broker()


def topic_file(data_dir: str, topic: str) -> str:
    return os.path.join(data_dir, "topics", topic + ".log")


def _run_threads(n: int, target) -> None:
    errors: list[BaseException] = []
    barrier = threading.Barrier(n)

    def wrapped(i):
        try:
            barrier.wait()
            target(i)
        except BaseException as exc:  # noqa: BLE001 - re-raised below on the main thread
            errors.append(exc)

    threads = [threading.Thread(target=wrapped, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    if errors:
        raise errors[0]


def wait_until(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


# --------------------------------------------------------------------------- #
# Publishing and reading
# --------------------------------------------------------------------------- #
class TestPublish:
    def test_offsets_are_sequential_and_messages_round_trip(self, broker, clock):
        m0 = broker.publish("payment.failed", {"invoice": "INV-1", "amount": 4999},
                            key="member:1", headers={"source": "gateway"})
        clock.advance(1)
        m1 = broker.publish("payment.failed", {"invoice": "INV-2"})
        assert (m0.offset, m1.offset) == (0, 1)
        assert m1.timestamp_ms - m0.timestamp_ms == 1000

        got = broker.topic("payment.failed").read(0)
        assert [m.offset for m in got] == [0, 1]
        assert got[0].value == {"invoice": "INV-1", "amount": 4999}
        assert got[0].key == "member:1"
        assert got[0].headers == {"source": "gateway"}
        assert got[1].key is None and got[1].headers == {}

    def test_offsets_are_per_topic(self, broker):
        broker.publish("a", 1)
        broker.publish("a", 2)
        assert broker.publish("b", 3).offset == 0
        assert broker.topic("a").end_offset == 2

    def test_read_window(self, broker):
        for i in range(10):
            broker.publish("t", i)
        t = broker.topic("t")
        assert [m.value for m in t.read(3, max_messages=4)] == [3, 4, 5, 6]
        assert t.read(10) == []
        with pytest.raises(BrokerError):
            t.read(-1)

    @pytest.mark.parametrize("bad", ["", "has space", "a:b", "../etc", ".hidden", "x" * 201])
    def test_invalid_topic_names(self, broker, bad):
        with pytest.raises(BrokerError):
            broker.publish(bad, 1)

    def test_unserialisable_value_uses_no_offset(self, broker):
        broker.publish("t", "ok")
        with pytest.raises(TypeError):
            broker.publish("t", {"when": object()})
        assert broker.publish("t", "next").offset == 1

    def test_unicode_and_nested_values(self, broker):
        value = {"member": "Zoë 💪", "sets": [[100, 5], [110, 3]], "note": "line1\nline2"}
        broker.publish("workout.pr", value)
        assert broker.topic("workout.pr").read(0)[0].value == value

    def test_publish_after_close_raises(self, broker):
        broker.close()
        with pytest.raises(BrokerError):
            broker.publish("t", 1)
        broker.close()  # closing twice is fine


# --------------------------------------------------------------------------- #
# Manual consumers, groups, offsets
# --------------------------------------------------------------------------- #
class TestConsumerGroups:
    def test_poll_and_cumulative_ack(self, broker):
        for i in range(5):
            broker.publish("t", i)
        c = broker.consumer("g", "t")
        batch = c.poll(max_messages=3)
        assert [m.value for m in batch] == [0, 1, 2]
        assert c.committed == 0
        c.ack(2)                                   # commits 0, 1 and 2
        assert c.committed == 3
        assert broker.lag("g", "t") == 2
        c.ack(1)                                   # an older ack never moves the offset back
        assert c.committed == 3
        assert [m.value for m in c.poll()] == [3, 4]
        assert c.poll() == []

    def test_cannot_ack_undelivered_offset(self, broker):
        broker.publish("t", 1)
        c = broker.consumer("g", "t")
        with pytest.raises(BrokerError):
            c.ack(0)
        c.poll()
        c.ack(0)

    def test_groups_are_isolated(self, broker):
        for i in range(4):
            broker.publish("membership.expiring", i)
        email = broker.consumer("email", "membership.expiring")
        sms = broker.consumer("sms", "membership.expiring")
        for m in email.poll():
            email.ack(m.offset)
        assert broker.committed("email", "membership.expiring") == 4
        assert broker.committed("sms", "membership.expiring") == 0
        assert [m.value for m in sms.poll(max_messages=2)] == [0, 1]

    def test_one_active_consumer_per_group_and_topic(self, broker):
        c = broker.consumer("g", "t")
        with pytest.raises(BrokerError, match="already has an active consumer"):
            broker.consumer("g", "t")
        with pytest.raises(BrokerError):
            broker.subscribe("g", "t", lambda m: None)
        broker.consumer("other", "t").close()      # a different group is fine
        c.close()
        broker.consumer("g", "t").close()          # free again after close()

    def test_seek_replays(self, broker):
        for i in range(3):
            broker.publish("t", i)
        c = broker.consumer("g", "t")
        c.poll()
        c.seek(1)
        assert [m.value for m in c.poll()] == [1, 2]
        with pytest.raises(BrokerError):
            c.seek(99)

    def test_poll_with_timeout_wakes_on_publish(self, broker):
        c = broker.consumer("g", "t")
        threading.Timer(0.05, lambda: broker.publish("t", "late")).start()
        start = time.monotonic()
        batch = c.poll(timeout=5)
        assert [m.value for m in batch] == ["late"]
        assert time.monotonic() - start < 4


# --------------------------------------------------------------------------- #
# Restart and recovery
# --------------------------------------------------------------------------- #
class TestRecovery:
    def test_messages_and_offsets_survive_restart(self, open_broker):
        b = open_broker()
        for i in range(5):
            b.publish("t", i)
        c = b.consumer("g", "t")
        c.poll(max_messages=3)
        c.ack(2)
        b.close()

        r = open_broker()
        assert r.topics() == ["t"]                 # existing topics are found at startup
        assert r.topic("t").end_offset == 5
        assert r.committed("g", "t") == 3
        assert r.publish("t", 5).offset == 5       # offsets carry on from where they were
        assert [m.value for m in r.consumer("g", "t").poll()] == [3, 4, 5]

    def test_unacked_messages_are_redelivered(self, open_broker):
        b = open_broker()
        b.publish("t", "a")
        b.publish("t", "b")
        c = b.consumer("g", "t")
        first, second = c.poll()
        c.ack(first.offset)
        b.close()                                  # "crash" before acking the second message
        assert [m.value for m in open_broker().consumer("g", "t").poll()] == ["b"]

    def test_subscription_resumes_from_committed_offset(self, open_broker):
        seen: list[int] = []
        b = open_broker()
        for i in range(3):
            b.publish("t", i)
        b.subscribe("g", "t", lambda m: seen.append(m.value))
        b.run_until_idle()
        b.close()

        r = open_broker()
        r.publish("t", 3)
        r.subscribe("g", "t", lambda m: seen.append(m.value))
        r.run_until_idle()
        assert seen == [0, 1, 2, 3]                # nothing handled twice

    def test_torn_tail_is_truncated(self, open_broker, data_dir):
        b = open_broker()
        b.publish("t", "a")
        b.publish("t", "b")
        b.close()
        path = topic_file(data_dir, "t")
        good = os.path.getsize(path)
        with open(path, "ab") as f:
            f.write(b'0badc0de {"o":2,"ts":1,"k":null,"v":"c')   # power cut mid-write

        r = open_broker()
        t = r.topic("t")
        assert t.truncated_bytes > 0
        assert os.path.getsize(path) == good
        assert [m.value for m in t.read(0)] == ["a", "b"]
        assert r.publish("t", "c").offset == 2

    def test_bad_checksum_on_final_record_is_truncated(self, open_broker, data_dir):
        b = open_broker()
        b.publish("t", "a")
        b.publish("t", "b")
        b.close()
        path = topic_file(data_dir, "t")
        data = bytearray(open(path, "rb").read())
        data[-3] ^= 0xFF
        open(path, "wb").write(bytes(data))
        assert [m.value for m in open_broker().topic("t").read(0)] == ["a"]

    def test_corruption_before_tail_raises(self, open_broker, data_dir):
        b = open_broker()
        b.publish("t", "a")
        b.publish("t", "b")
        b.close()
        path = topic_file(data_dir, "t")
        data = bytearray(open(path, "rb").read())
        data[12] ^= 0xFF                             # damage the first record
        open(path, "wb").write(bytes(data))
        with pytest.raises(LogCorruptionError, match="byte 0"):
            open_broker()

    def test_offset_gap_raises(self, open_broker, data_dir):
        b = open_broker()
        b.publish("t", "a")
        b.close()
        with open(topic_file(data_dir, "t"), "ab") as f:  # a valid checksum, but the wrong offset
            f.write(encode_frame({"o": 5, "ts": 0, "k": None, "v": "x", "h": {}}))
        with pytest.raises(LogCorruptionError, match="offset gap"):
            open_broker()


# --------------------------------------------------------------------------- #
# Retries, backoff, DLQ (fake clock: no sleeping)
# --------------------------------------------------------------------------- #
class Flaky:
    """A handler that fails its first `failures` calls and records when it ran."""

    def __init__(self, clock: FakeClock, failures: int, exc: Exception | None = None) -> None:
        self.clock, self.failures = clock, failures
        self.exc = exc or TimeoutError("gateway timeout")
        self.calls: list[tuple[float, int, int]] = []   # (time, offset, attempt)

    def __call__(self, m: Message) -> None:
        self.calls.append((self.clock(), m.offset, m.attempt))
        if len(self.calls) <= self.failures:
            raise self.exc


class TestRetriesAndDLQ:
    def test_backoff_delays(self):
        p = RetryPolicy(max_retries=10, base_delay=1.0, factor=2.0, max_delay=10.0)
        assert [p.delay(n) for n in range(1, 7)] == [1, 2, 4, 8, 10, 10]
        import random
        j = RetryPolicy(base_delay=4.0, jitter=0.5)
        delays = [j.delay(1, random.Random(i)) for i in range(50)]
        assert all(2.0 <= d <= 4.0 for d in delays) and len(set(delays)) > 1
        with pytest.raises(ValueError):
            RetryPolicy(jitter=2)

    def test_retry_with_exponential_backoff_then_success(self, broker, clock):
        t0 = clock()
        handler = Flaky(clock, failures=2)
        sub = broker.subscribe("billing", "payment.failed", handler,
                               retry=RetryPolicy(max_retries=3, base_delay=1.0, factor=2.0))
        broker.publish("payment.failed", {"invoice": "INV-101"})

        assert sub.step().kind is Step.RETRY_SCHEDULED          # attempt 1 fails at t=0
        r = sub.step()
        assert r.kind is Step.WAITING and r.wait == pytest.approx(1.0)
        clock.advance(0.999)
        assert sub.step().kind is Step.WAITING                  # not due yet: the handler is not called
        clock.advance(0.001)
        assert sub.step().kind is Step.RETRY_SCHEDULED          # attempt 2 fails at t=1
        assert broker.run_until_idle().next_retry_in == pytest.approx(2.0)
        clock.advance(2.0)
        assert sub.step().kind is Step.DELIVERED                # attempt 3 succeeds at t=3

        assert [(round(t - t0, 3), a) for t, _, a in handler.calls] == [(0, 1), (1, 2), (3, 3)]
        assert broker.committed("billing", "payment.failed") == 1
        assert sub.stats == {"delivered": 1, "failures": 2, "retries": 2, "dead_lettered": 0}
        assert broker.topic("payment.failed.dlq").end_offset == 0

    def test_exhausted_retries_go_to_dlq_with_metadata(self, broker, clock):
        t0_ms = int(clock() * 1000)
        handler = Flaky(clock, failures=99, exc=ConnectionError("bank unreachable"))
        broker.subscribe("billing", "payment.failed", handler,
                         retry=RetryPolicy(max_retries=2, base_delay=5.0, factor=3.0))
        original = broker.publish("payment.failed", {"invoice": "INV-102"}, key="member:9",
                                  headers={"trace": "abc"})
        broker.publish("payment.failed", {"invoice": "INV-200"})

        total = 0.0
        while (r := broker.run_until_idle()).next_retry_in is not None:
            total += r.next_retry_in
            clock.advance(r.next_retry_in)
        assert total == pytest.approx(2 * (5 + 15))             # each message waits 5 s, then 15 s

        attempts_on_first = [a for _, off, a in handler.calls if off == 0]
        assert attempts_on_first == [1, 2, 3]                   # 1 try + 2 retries

        dlq = broker.topic("payment.failed.dlq").read(0)
        assert len(dlq) == 2                                     # INV-200 also fails 3 times
        dead = dlq[0]
        assert dead.value == {"invoice": "INV-102"} and dead.key == "member:9"
        h = dead.headers
        assert h["trace"] == "abc"                               # the original headers are kept
        assert h["dlq.source_topic"] == "payment.failed"
        assert h["dlq.source_offset"] == original.offset
        assert h["dlq.group"] == "billing"
        assert h["dlq.attempts"] == 3
        assert h["dlq.error_type"] == "ConnectionError"
        assert h["dlq.reason"] == "bank unreachable"
        assert h["dlq.permanent"] is False
        assert h["dlq.original_timestamp_ms"] == original.timestamp_ms
        assert h["dlq.first_failed_ms"] == t0_ms
        assert h["dlq.failed_at_ms"] == t0_ms + 20_000
        assert broker.committed("billing", "payment.failed") == 2  # both are acked, so neither blocks

    def test_permanent_error_skips_retries(self, broker, clock):
        handler = Flaky(clock, failures=1, exc=PermanentError("card reported stolen"))
        broker.subscribe("billing", "payment.failed", handler, retry=RetryPolicy(max_retries=5))
        broker.publish("payment.failed", {"invoice": "INV-103"})
        broker.publish("payment.failed", {"invoice": "INV-104"})
        result = broker.run_until_idle()
        assert result.next_retry_in is None and result.steps == 2
        (dead,) = broker.topic("payment.failed.dlq").read(0)
        assert dead.headers["dlq.attempts"] == 1 and dead.headers["dlq.permanent"] is True
        assert [off for _, off, _ in handler.calls] == [0, 1]

    def test_failing_message_blocks_the_ones_behind_it(self, broker, clock):
        order: list[str] = []

        def handler(m: Message) -> None:
            order.append(f"{m.value}#{m.attempt}")
            if m.value == "first" and m.attempt == 1:
                raise RuntimeError("transient")

        broker.subscribe("g", "t", handler, retry=RetryPolicy(base_delay=10))
        broker.publish("t", "first")
        broker.publish("t", "second")
        assert broker.run_until_idle().next_retry_in == pytest.approx(10)
        assert order == ["first#1"]                              # "second" waits its turn
        clock.advance(10)
        broker.run_until_idle()
        assert order == ["first#1", "first#2", "second#1"]

    def test_custom_dlq_topic_and_dlq_can_be_consumed(self, broker, clock):
        broker.subscribe("g", "t", Flaky(clock, 99), retry=RetryPolicy(max_retries=0), dlq_topic="ops.alerts")
        triaged: list[Message] = []
        broker.subscribe("ops", "ops.alerts", triaged.append)
        broker.publish("t", "boom")
        broker.run_until_idle()
        assert len(triaged) == 1 and triaged[0].headers["dlq.source_topic"] == "t"

    def test_retry_state_survives_restart(self, open_broker, clock):
        """Attempts and the remaining backoff are persisted: a restart continues
        the schedule instead of starting the message over at attempt 1."""
        b = open_broker()
        handler = Flaky(clock, failures=2)
        b.subscribe("g", "t", handler, retry=RetryPolicy(max_retries=5, base_delay=60, max_delay=600))
        b.publish("t", "x")
        b.run_until_idle()                                      # attempt 1 fails; next due in 60 s
        clock.advance(60)
        assert b.run_until_idle().next_retry_in == 120          # attempt 2 fails; next due in 120 s
        clock.advance(30)
        b.close()                                               # 90 s of backoff left

        r = open_broker()
        r.subscribe("g", "t", handler, retry=RetryPolicy(max_retries=5, base_delay=60, max_delay=600))
        assert r.run_until_idle() == DrainResult(0, 90)         # still waiting: no early redelivery
        clock.advance(90)
        assert r.run_until_idle().steps == 1                    # attempt 3 succeeds
        assert [a for _, _, a in handler.calls] == [1, 2, 3]
        assert r.committed("g", "t") == 1
        assert r._offsets.load_retry("g", "t") is None          # cleared once the message is done

    def test_retry_budget_counts_attempts_from_before_restart(self, open_broker, clock):
        b = open_broker()
        policy = RetryPolicy(max_retries=2, base_delay=10)
        b.subscribe("g", "t", Flaky(clock, failures=99), retry=policy)
        b.publish("t", {"invoice_id": 7})
        b.run_until_idle()
        clock.advance(10)
        b.run_until_idle()                                      # 2 failures so far
        b.close()

        r = open_broker()
        handler = Flaky(clock, failures=99)
        r.subscribe("g", "t", handler, retry=policy)
        clock.advance(20)
        r.run_until_idle()                                      # 3rd failure: budget (1 + 2) spent
        assert [a for _, _, a in handler.calls] == [3]
        dead = r.topic("t.dlq").read(0)
        assert len(dead) == 1 and dead[0].headers["dlq.attempts"] == 3
        assert dead[0].headers["dlq.first_failed_ms"] == int((clock() - 30) * 1000)
        assert r._offsets.load_retry("g", "t") is None

    def test_stale_retry_state_is_ignored(self, open_broker, clock):
        """A crash between committing the offset and clearing the retry record
        leaves a record for a message that is already done; it must not leak
        onto the next message."""
        b = open_broker()
        b.subscribe("g", "t", lambda m: None)
        b.publish("t", "done")
        b.run_until_idle()
        b._offsets.save_retry("g", "t", offset=0, failures=3, first_failed_ms=1, due=clock() + 999)
        b.publish("t", "next")
        b.close()

        r = open_broker()
        seen: list[int] = []
        r.subscribe("g", "t", lambda m: seen.append(m.attempt))
        assert r.run_until_idle().steps == 1 and seen == [1]
        assert r._offsets.load_retry("g", "t") is None

    def test_retry_state_is_per_group(self, open_broker, clock):
        b = open_broker()
        b.subscribe("slow", "t", Flaky(clock, failures=1), retry=RetryPolicy(base_delay=60))
        b.subscribe("fast", "t", lambda m: None)
        b.publish("t", "x")
        b.run_until_idle()
        assert b._offsets.load_retry("slow", "t")["failures"] == 1
        assert b._offsets.load_retry("fast", "t") is None


# --------------------------------------------------------------------------- #
# Worker threads and concurrency (real clock)
# --------------------------------------------------------------------------- #
class TestWorkers:
    def test_background_workers_deliver_and_stop_cleanly(self, open_broker):
        b = open_broker(clock=time.time, fsync=FSYNC_NO, poll_interval=0.01)
        got: list[int] = []
        b.subscribe("g", "t", lambda m: got.append(m.value))
        b.start()
        for i in range(200):
            b.publish("t", i)
        assert wait_until(lambda: len(got) == 200)
        assert got == list(range(200))                           # in offset order
        assert wait_until(lambda: b.committed("g", "t") == 200)
        threads = [t for t in threading.enumerate() if t.name.startswith("broker-g-")]
        b.stop()
        assert threads and all(not t.is_alive() for t in threads)
        b.publish("t", 200)
        assert b.run_until_idle().steps == 1                     # once stopped, it can be run by hand

    def test_subscribe_while_running_and_restart_workers(self, open_broker):
        b = open_broker(clock=time.time, fsync=FSYNC_NO, poll_interval=0.01)
        b.start()
        got: list[str] = []
        b.subscribe("g", "t", lambda m: got.append(m.value))
        b.publish("t", "a")
        assert wait_until(lambda: got == ["a"])
        b.stop()
        b.publish("t", "b")                                      # published while workers are stopped
        b.start()
        assert wait_until(lambda: got == ["a", "b"])
        with pytest.raises(BrokerError, match="workers are running"):
            b.run_until_idle()

    def test_background_retries_reach_dlq(self, open_broker):
        b = open_broker(clock=time.time, fsync=FSYNC_NO, poll_interval=0.005)

        def always_fails(m):
            raise RuntimeError("down")

        b.subscribe("billing", "payment.failed", always_fails,
                    retry=RetryPolicy(max_retries=3, base_delay=0.01, factor=2.0))
        b.start()
        b.publish("payment.failed", {"invoice": "INV-9"})
        assert wait_until(lambda: b.topic("payment.failed.dlq").end_offset == 1)
        assert b.topic("payment.failed.dlq").read(0)[0].headers["dlq.attempts"] == 4

    def test_concurrent_producers_stress(self, open_broker):
        b = open_broker(fsync=FSYNC_NO)
        producers, per_producer = 8, 500

        _run_threads(producers, lambda p: [
            b.publish("audit.log", {"p": p, "seq": i}, key=f"producer:{p}") for i in range(per_producer)
        ])

        total = producers * per_producer
        msgs = b.topic("audit.log").read(0, max_messages=total + 1)
        assert [m.offset for m in msgs] == list(range(total))   # no gaps and no duplicates
        for p in range(producers):                               # each producer's order is kept
            assert [m.value["seq"] for m in msgs if m.value["p"] == p] == list(range(per_producer))
        b.close()

        r = open_broker(fsync=FSYNC_NO)
        assert r.topic("audit.log").end_offset == total

    def test_concurrent_producers_with_live_consumers(self, open_broker):
        b = open_broker(clock=time.time, fsync=FSYNC_NO, poll_interval=0.005)
        seen: dict[str, list[int]] = {"a": [], "b": []}
        b.subscribe("a", "checkins", lambda m: seen["a"].append(m.offset))
        b.subscribe("b", "checkins", lambda m: seen["b"].append(m.offset))
        b.start()
        _run_threads(6, lambda p: [b.publish("checkins", {"member": p, "n": i}) for i in range(200)])
        assert wait_until(lambda: len(seen["a"]) == 1200 and len(seen["b"]) == 1200, timeout=10)
        assert seen["a"] == list(range(1200)) == seen["b"]      # each group sees every message once, in order
        b.stop()
        assert b.lag("a", "checkins") == 0 and b.lag("b", "checkins") == 0
