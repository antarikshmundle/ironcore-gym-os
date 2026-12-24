"""Tests for engine.kv_server: commands, TTL, concurrency, WAL recovery, RESP server."""
from __future__ import annotations

import io
import os
import socket
import threading
import time

import pytest

from engine.kv_server import (
    FSYNC_ALWAYS,
    FSYNC_NO,
    KVClient,
    KVError,
    KVServer,
    KVStore,
    NotIntegerError,
    ProtocolError,
    WALCorruptionError,
    read_command,
)


class FakeClock:
    """A wall clock that tests move forward by hand."""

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
def wal_path(tmp_path) -> str:
    return str(tmp_path / "kv.wal")


@pytest.fixture
def open_store(wal_path, clock):
    """Factory for stores on the same WAL. Closes every store it made."""
    made: list[KVStore] = []

    def _open(**kw) -> KVStore:
        kw.setdefault("clock", clock)
        kw.setdefault("background", False)
        kw.setdefault("fsync", FSYNC_ALWAYS)
        s = KVStore(wal_path, **kw)
        made.append(s)
        return s

    yield _open
    for s in made:
        s.close()


@pytest.fixture
def store(open_store) -> KVStore:
    return open_store()


# --------------------------------------------------------------------------- #
# SET / GET / DEL / INCR
# --------------------------------------------------------------------------- #
class TestBasicCommands:
    def test_set_get_roundtrip_and_overwrite(self, store):
        assert store.get("member:1") is None
        assert store.set("member:1", "Asha") is True
        assert store.get("member:1") == "Asha"
        store.set("member:1", "Asha K")
        assert store.get("member:1") == "Asha K"

    def test_numbers_are_stored_as_strings(self, store):
        store.set("weight", 82)
        store.set("bmi", 23.5)
        assert store.get("weight") == "82"
        assert store.get("bmi") == "23.5"

    def test_rejects_bad_types(self, store):
        with pytest.raises(TypeError):
            store.set(123, "x")
        with pytest.raises(TypeError):
            store.set("k", True)
        with pytest.raises(TypeError):
            store.set("k", {"a": 1})

    def test_nx_and_xx(self, store):
        assert store.set("lock", "a", nx=True) is True
        assert store.set("lock", "b", nx=True) is False
        assert store.get("lock") == "a"
        assert store.set("missing", "x", xx=True) is False
        assert store.get("missing") is None
        assert store.set("lock", "c", xx=True) is True
        assert store.get("lock") == "c"
        with pytest.raises(KVError):
            store.set("k", "v", nx=True, xx=True)

    def test_delete_counts_only_existing_keys_once(self, store):
        store.set("a", 1)
        store.set("b", 2)
        assert store.delete("a", "b", "nope", "a") == 2
        assert store.get("a") is None and store.get("b") is None
        assert store.delete("a") == 0

    def test_exists_counts_each_argument(self, store):
        store.set("a", 1)
        assert store.exists("a", "a", "b") == 2

    def test_getdel_is_single_use(self, store):
        store.set("qr:tok", "member:7")
        assert store.getdel("qr:tok") == "member:7"
        assert store.getdel("qr:tok") is None

    def test_incr_family(self, store):
        assert store.incr("visits") == 1
        assert store.incr("visits") == 2
        assert store.incrby("visits", 10) == 12
        assert store.decr("visits") == 11
        assert store.decrby("visits", 20) == -9
        assert store.get("visits") == "-9"

    def test_incr_on_non_integer_fails_and_leaves_value(self, store):
        for bad in ("abc", "1.5", " 3", "1_000", ""):
            store.set("k", bad)
            with pytest.raises(NotIntegerError):
                store.incr("k")
            assert store.get("k") == bad

    def test_incr_overflow(self, store):
        store.set("big", str(2 ** 63 - 1))
        with pytest.raises(KVError, match="overflow"):
            store.incr("big")
        assert store.get("big") == str(2 ** 63 - 1)

    def test_keys_dbsize_flushall(self, store):
        for k in ("member:1", "member:2", "plan:gold"):
            store.set(k, "x")
        assert store.keys("member:*") == ["member:1", "member:2"]
        assert store.keys() == ["member:1", "member:2", "plan:gold"]
        assert store.dbsize() == 3
        store.flushall()
        assert store.dbsize() == 0 and store.keys() == []

    def test_memory_only_store(self, clock):
        with KVStore(clock=clock, background=False) as s:
            s.set("k", "v", ex=5)
            assert s.get("k") == "v"
            assert s.compact() == (0, 0)


# --------------------------------------------------------------------------- #
# TTL
# --------------------------------------------------------------------------- #
class TestTTL:
    def test_lazy_expiry_on_access(self, store, clock):
        store.set("qr:abc", "member:1", ex=30)
        clock.advance(29.9)
        assert store.get("qr:abc") == "member:1"
        clock.advance(0.1)
        assert store.dbsize() == 1          # still stored: nothing has touched it yet
        assert store.get("qr:abc") is None  # touching it removes it
        assert store.dbsize() == 0
        assert store.stats["expired_lazy"] == 1

    def test_px_is_millisecond_precise(self, store, clock):
        store.set("k", "v", px=1500)
        clock.advance(1.499)
        assert store.exists("k") == 1
        clock.advance(0.001)
        assert store.exists("k") == 0

    def test_ttl_and_pttl_values(self, store, clock):
        assert store.ttl("missing") == -2 and store.pttl("missing") == -2
        store.set("forever", "v")
        assert store.ttl("forever") == -1 and store.pttl("forever") == -1
        store.set("k", "v", ex=10)
        assert store.pttl("k") == 10_000
        clock.advance(2.6)
        assert store.pttl("k") == 7_400
        assert store.ttl("k") == 7  # 7.4 s rounds to 7

    def test_invalid_expire_times(self, store):
        for kw in ({"ex": 0}, {"ex": -5}, {"px": 0}):
            with pytest.raises(KVError):
                store.set("k", "v", **kw)
        with pytest.raises(KVError):
            store.set("k", "v", ex=1, px=1000)

    def test_plain_set_clears_ttl_keepttl_keeps_it(self, store):
        store.set("k", "v1", ex=100)
        store.set("k", "v2", keepttl=True)
        assert store.ttl("k") == 100
        store.set("k", "v3")
        assert store.ttl("k") == -1

    def test_incr_preserves_ttl(self, store, clock):
        store.set("rl:ip", 0, ex=60)
        clock.advance(10)
        store.incr("rl:ip")
        assert store.ttl("rl:ip") == 50

    def test_expire_and_persist(self, store, clock):
        assert store.expire("missing", 10) is False
        store.set("k", "v")
        assert store.persist("k") is False          # it has no TTL to remove
        assert store.expire("k", 10) is True
        assert store.ttl("k") == 10
        assert store.persist("k") is True
        clock.advance(100)
        assert store.get("k") == "v"

    def test_non_positive_expire_deletes(self, store):
        store.set("k", "v")
        assert store.expire("k", 0) is True
        assert store.exists("k") == 0

    def test_expired_key_counts_as_missing_for_nx_and_incr(self, store, clock):
        store.set("k", "5", ex=1)
        clock.advance(2)
        assert store.set("k", "new", nx=True) is True
        store.set("c", "41", ex=1)
        clock.advance(2)
        assert store.incr("c") == 1

    def test_keys_hides_expired(self, store, clock):
        store.set("a", 1, ex=1)
        store.set("b", 1)
        clock.advance(5)
        assert store.keys() == ["b"]


class TestActiveExpiry:
    def test_cycle_removes_untouched_keys(self, store, clock):
        for i in range(50):
            store.set(f"qr:{i}", "m", ex=30)
        store.set("keep", "v", ex=300)
        store.set("forever", "v")
        clock.advance(31)
        assert store.active_expire_cycle() == 50
        assert store.dbsize() == 2
        assert store.stats["expired_active"] == 50

    def test_stale_heap_entries_are_ignored(self, store, clock):
        store.set("k", "v", ex=10)
        store.set("k", "v", ex=100)          # the old deadline in the heap is now stale
        store.set("p", "v", ex=10)
        store.persist("p")                    # stale as well
        clock.advance(20)
        assert store.active_expire_cycle() == 0
        assert store.get("k") == "v" and store.get("p") == "v"

    def test_budget_limits_work_per_cycle(self, store, clock):
        for i in range(25):
            store.set(f"k{i}", "v", ex=1)
        clock.advance(2)
        assert store.active_expire_cycle(budget=10) == 10
        assert store.active_expire_cycle(budget=10) == 10
        assert store.active_expire_cycle(budget=10) == 5
        assert store.dbsize() == 0

    def test_background_thread_expires_in_real_time(self, tmp_path):
        with KVStore(str(tmp_path / "rt.wal"), hz=50) as s:
            for i in range(20):
                s.set(f"k{i}", "v", px=50)
            deadline = time.monotonic() + 3
            while s.dbsize() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert s.dbsize() == 0
            assert s.stats["expired_active"] == 20


# --------------------------------------------------------------------------- #
# Concurrency
# --------------------------------------------------------------------------- #
def _run_threads(n: int, target) -> None:
    errors: list[BaseException] = []
    start = threading.Barrier(n)

    def wrapped(i):
        try:
            start.wait()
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


class TestConcurrency:
    def test_concurrent_incr_is_atomic_and_durable(self, open_store):
        s = open_store(fsync=FSYNC_NO)
        threads, per_thread = 16, 500
        _run_threads(threads, lambda i: [s.incr("floor:occupancy") for _ in range(per_thread)])
        assert s.get("floor:occupancy") == str(threads * per_thread)
        s.close()
        assert open_store().get("floor:occupancy") == str(threads * per_thread)

    def test_concurrent_mixed_readers_and_writers(self, open_store):
        s = open_store(fsync=FSYNC_NO)

        def worker(i):
            for j in range(300):
                s.set(f"member:{i}:{j}", j, ex=3600)
                assert s.get(f"member:{i}:{j}") == str(j)
                s.exists(f"member:{(i + 1) % 8}:{j}")
                if j % 3 == 0:
                    s.delete(f"member:{i}:{j}")
            s.keys(f"member:{i}:*")

        _run_threads(8, worker)
        expected = 8 * (300 - 100)
        assert s.dbsize() == expected
        s.close()
        assert open_store().dbsize() == expected

    def test_atomic_block_enforces_rate_limit_exactly(self, store):
        limit, allowed = 100, []
        lock = threading.Lock()

        def hit(_):
            for _ in range(50):
                with store.atomic():
                    n = store.incr("rl:10.0.0.7")
                    if n == 1:
                        store.expire("rl:10.0.0.7", 60)
                if n <= limit:
                    with lock:
                        allowed.append(n)

        _run_threads(20, hit)
        assert sorted(allowed) == list(range(1, limit + 1))
        assert store.ttl("rl:10.0.0.7") == 60

    def test_active_expiry_runs_safely_alongside_writers(self, tmp_path):
        with KVStore(str(tmp_path / "c.wal"), hz=100, fsync=FSYNC_NO) as s:
            _run_threads(8, lambda i: [s.set(f"t{i}:{j}", j, px=5) for j in range(300)])
            time.sleep(0.3)
            assert s.keys() == []


# --------------------------------------------------------------------------- #
# WAL persistence and recovery
# --------------------------------------------------------------------------- #
class TestRecovery:
    def test_restart_restores_exact_state(self, open_store):
        s = open_store()
        s.set("member:1", "Asha")
        s.set("member:2", "Ravi")
        s.set("plan:gold", "4999")
        s.incrby("checkins", 42)
        s.delete("member:2")
        s.set("tmp", "x", ex=100)
        s.persist("tmp")
        s.set("qr:tok", "member:1", ex=30)
        s.close()

        r = open_store()
        assert r.stats["replayed"] == 8
        assert r.get("member:1") == "Asha"
        assert r.get("member:2") is None
        assert r.get("checkins") == "42"
        assert r.ttl("tmp") == -1
        assert r.ttl("qr:tok") == 30
        assert r.keys() == ["checkins", "member:1", "plan:gold", "qr:tok", "tmp"]

    def test_ttl_keeps_counting_while_down(self, open_store, clock):
        s = open_store()
        s.set("session", "v", ex=100)
        s.close()
        clock.advance(40)                      # 40 s of downtime
        r = open_store()
        assert r.ttl("session") == 60
        r.close()
        clock.advance(61)
        assert open_store().get("session") is None

    def test_keys_expired_during_downtime_are_not_loaded(self, open_store, clock):
        s = open_store()
        s.set("qr:old", "m", ex=5)
        s.set("keep", "v")
        s.close()
        clock.advance(10)
        r = open_store()
        assert r.dbsize() == 1 and r.keys() == ["keep"]

    def test_flushall_replays(self, open_store):
        s = open_store()
        s.set("a", 1)
        s.flushall()
        s.set("b", 2)
        s.close()
        assert open_store().keys() == ["b"]

    def test_recovers_after_crash_without_close(self, wal_path, clock):
        crashed = KVStore(wal_path, clock=clock, background=False, fsync=FSYNC_ALWAYS)
        crashed.set("member:9", "Zoya")
        crashed.incr("floor:occupancy")
        # The process "dies" here: no close(), no final fsync.
        try:
            with KVStore(wal_path, clock=clock, background=False) as r:
                assert r.get("member:9") == "Zoya"
                assert r.get("floor:occupancy") == "1"
        finally:
            crashed._wal._fh.close()  # release the dead process's handle (needed on Windows)

    def test_torn_final_record_is_truncated(self, open_store, wal_path):
        s = open_store()
        s.set("a", "1")
        s.set("b", "2")
        s.close()
        good_size = os.path.getsize(wal_path)
        with open(wal_path, "ab") as f:
            f.write(b'1234abcd {"op":"set","k":"c","v"')   # power cut mid-write

        r = open_store()
        assert r.keys() == ["a", "b"]
        assert r._wal.truncated_bytes > 0
        assert os.path.getsize(wal_path) == good_size
        r.set("c", "3")                                    # the log can be written again
        r.close()
        assert open_store().keys() == ["a", "b", "c"]

    def test_bad_checksum_on_final_record_is_truncated(self, open_store, wal_path):
        s = open_store()
        s.set("a", "1")
        s.set("b", "2")
        s.close()
        data = bytearray(open(wal_path, "rb").read())
        data[-3] ^= 0xFF                                   # damage the last record
        open(wal_path, "wb").write(bytes(data))
        assert open_store().keys() == ["a"]

    def test_corruption_before_the_tail_raises(self, open_store, wal_path):
        s = open_store()
        s.set("a", "1")
        s.set("b", "2")
        s.close()
        data = bytearray(open(wal_path, "rb").read())
        data[12] ^= 0xFF                                   # damage the first record
        open(wal_path, "wb").write(bytes(data))
        with pytest.raises(WALCorruptionError, match="record 1"):
            KVStore(wal_path, background=False)

    def test_unicode_values_survive(self, open_store):
        s = open_store()
        s.set("member:名前", "Zoë 💪 \"quoted\"\nnewline")
        s.close()
        assert open_store().get("member:名前") == "Zoë 💪 \"quoted\"\nnewline"

    def test_compaction_shrinks_log_and_preserves_state(self, open_store, wal_path, clock):
        s = open_store()
        for _ in range(500):
            s.incr("checkins")
        s.set("qr:dead", "m", ex=5)
        s.set("session", "v", ex=100)
        s.set("gone", "v")
        s.delete("gone")
        clock.advance(10)

        before, after = s.compact()
        assert after < before
        assert len(open(wal_path, "rb").read().splitlines()) == 2   # checkins + session
        s.set("after", "compaction")
        s.close()

        r = open_store()
        assert r.keys() == ["after", "checkins", "session"]
        assert r.get("checkins") == "500"
        assert r.ttl("session") == 90
        assert not os.path.exists(wal_path + ".rewrite")

    def test_auto_compaction_from_cron(self, open_store, wal_path):
        s = open_store(compact_min_bytes=2_000, compact_growth=2.0)
        for _ in range(200):
            s.incr("n")
        assert os.path.getsize(wal_path) > 2_000
        s._cron_tick()
        assert s.stats["compactions"] == 1
        assert len(open(wal_path, "rb").read().splitlines()) == 1

    def test_writes_after_close_raise(self, store):
        store.close()
        with pytest.raises(KVError, match="closed"):
            store.set("k", "v")
        store.close()  # closing twice is fine


# --------------------------------------------------------------------------- #
# RESP protocol and TCP server
# --------------------------------------------------------------------------- #
class TestRespParser:
    def test_parses_arrays_and_inline(self):
        stream = io.BytesIO(b"*3\r\n$3\r\nSET\r\n$1\r\nk\r\n$5\r\nhello\r\n"
                            b'SET name "Asha K"\r\n')
        assert read_command(stream) == ["SET", "k", "hello"]
        assert read_command(stream) == ["SET", "name", "Asha K"]
        assert read_command(stream) is None

    def test_binary_safe_lengths(self):
        payload = "a\r\nb"
        stream = io.BytesIO(b"*2\r\n$4\r\nECHO\r\n$4\r\n" + payload.encode() + b"\r\n")
        assert read_command(stream) == ["ECHO", payload]

    @pytest.mark.parametrize("raw", [
        b"*1\r\n:3\r\n",                    # not a bulk string
        b"*1\r\n$10\r\nshort\r\n",          # length mismatch
        b"*x\r\n",                          # bad count
    ])
    def test_malformed_input_raises(self, raw):
        with pytest.raises(ProtocolError):
            read_command(io.BytesIO(raw))


@pytest.fixture
def server(clock, tmp_path):
    store = KVStore(str(tmp_path / "srv.wal"), clock=clock, background=False)
    srv = KVServer(store, "127.0.0.1", 0)
    srv.start()
    yield srv
    srv.stop()
    store.close()


class TestServer:
    def test_command_roundtrip(self, server, clock):
        with KVClient(*server.address) as c:
            assert c.execute("PING") == "PONG"
            assert c.execute("SET", "qr:t1", "member:5", "EX", "30", "NX") == "OK"
            assert c.execute("SET", "qr:t1", "other", "NX") is None
            assert c.execute("TTL", "qr:t1") == 30
            assert c.execute("GETDEL", "qr:t1") == "member:5"
            assert c.execute("GET", "qr:t1") is None
            assert c.execute("INCR", "occ") == 1
            assert c.execute("INCRBY", "occ", "4") == 5
            assert c.execute("DECR", "occ") == 4
            assert c.execute("EXISTS", "occ", "nope") == 1
            assert c.execute("KEYS", "*") == ["occ"]
            assert c.execute("DEL", "occ") == 1
            assert c.execute("DBSIZE") == 0
            c.execute("SET", "s", "v", "PX", "500")
            clock.advance(1)
            assert c.execute("GET", "s") is None

    def test_errors_keep_connection_open(self, server):
        with KVClient(*server.address) as c:
            c.execute("SET", "name", "Asha")
            with pytest.raises(KVError, match="not an integer"):
                c.execute("INCR", "name")
            with pytest.raises(KVError, match="unknown command"):
                c.execute("HGETALL", "x")
            with pytest.raises(KVError, match="wrong number of arguments"):
                c.execute("GET")
            with pytest.raises(KVError, match="syntax error"):
                c.execute("SET", "k", "v", "EX")
            assert c.execute("GET", "name") == "Asha"

    def test_pipelining_and_inline_commands(self, server):
        with socket.create_connection(server.address, timeout=5) as sock:
            sock.sendall(b"SET a 1\r\nINCR a\r\n*2\r\n$3\r\nGET\r\n$1\r\na\r\nQUIT\r\n")
            data = b""
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                data += chunk
        assert data == b"+OK\r\n:2\r\n$1\r\n2\r\n+OK\r\n"

    def test_many_concurrent_clients(self, server):
        def client(_):
            with KVClient(*server.address) as c:
                for _ in range(100):
                    c.execute("INCR", "floor:occupancy")

        _run_threads(10, client)
        with KVClient(*server.address) as c:
            assert c.execute("GET", "floor:occupancy") == "1000"

    def test_protocol_error_closes_connection(self, server):
        with socket.create_connection(server.address, timeout=5) as sock:
            sock.sendall(b"*1\r\n:oops\r\n")
            reply = sock.recv(4096)
            assert reply.startswith(b"-ERR Protocol error")
            assert sock.recv(4096) == b""
