"""Tests for engine.kv_client (pooled RESP2 client) and the server-side
transaction support it relies on (MULTI/EXEC/DISCARD, WATCH/UNWATCH, INFO)."""
from __future__ import annotations

import socket
import threading
import time

import pytest

from engine.kv_client import (Connection, KVClient, KVConnectionError, PoolExhausted, WatchConflict,
                              parse_url)
from engine.kv_server import FSYNC_NO, KVError, KVServer, KVStore


class FakeClock:
    def __init__(self, t: float = 1_800_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def store(tmp_path, clock):
    s = KVStore(str(tmp_path / "kv.wal"), fsync=FSYNC_NO, clock=clock, background=False)
    yield s
    s.close()


@pytest.fixture
def server(store):
    srv = KVServer(store, "127.0.0.1", 0)
    srv.start()
    yield srv
    srv.stop()


@pytest.fixture
def client(server):
    host, port = server.address
    c = KVClient(host, port, max_connections=8, timeout=2.0)
    yield c
    c.close()


def raw(server) -> Connection:
    host, port = server.address
    return Connection(host, port, 2.0)


# --------------------------------------------------------------------------- #
# The KVStore method set over the wire
# --------------------------------------------------------------------------- #
def test_basic_commands_match_kvstore_semantics(client, clock):
    assert client.ping()
    assert client.get("missing") is None
    assert client.set("k", "v") is True
    assert client.get("k") == "v"
    assert client.set("k", "other", nx=True) is False          # NX blocks: False, like KVStore
    assert client.set("nope", "x", xx=True) is False
    assert client.set("n", 41) is True and client.incr("n") == 42
    assert client.incrby("n", 8) == 50 and client.decr("n") == 49 and client.decrby("n", 9) == 40
    assert client.exists("k", "n", "missing") == 2
    assert client.getdel("k") == "v" and client.get("k") is None

    client.set("t", "1", ex=30)
    assert client.ttl("t") == 30 and client.pttl("t") == 30_000
    clock.t += 10
    assert client.ttl("t") == 20
    assert client.persist("t") is True and client.ttl("t") == -1
    assert client.expire("t", 5) is True and client.expire("missing", 5) is False
    clock.t += 6
    assert client.get("t") is None and client.ttl("t") == -2       # lazy expiry, server-side clock

    assert client.keys("*") == ["n"] and client.dbsize() == 1
    assert client.delete("n", "missing") == 1
    client.set("a", 1)
    client.flushall()
    assert client.dbsize() == 0


def test_unicode_and_binary_safe_values(client):
    value = "Ünïcødé 💪 with spaces\r\nand CRLF"
    client.set("u", value)
    assert client.get("u") == value


def test_error_replies_raise_and_leave_connection_usable(client):
    client.set("s", "not-a-number")
    with pytest.raises(KVError, match="not an integer"):
        client.incr("s")
    with pytest.raises(KVError, match="unknown command"):
        client.execute("NOPE")
    assert client.get("s") == "not-a-number"
    assert client.pool.stats["discarded"] == 0      # an error reply is not a broken connection


def test_bool_values_are_rejected_client_side(client):
    with pytest.raises(TypeError):
        client.set("b", True)


def test_info_is_parsed(client):
    client.set("a", 1, ex=60)
    client.set("b", 2)
    info = client.info()
    assert info["keys"] == 2 and info["expires"] == 1
    assert isinstance(info["wal_bytes"], int) and info["wal_bytes"] > 0
    assert info["fsync"] == "no"


def test_pipeline_keeps_order_and_returns_errors_as_values(client):
    client.set("x", "str")
    replies = client.pipeline([("SET", "p", 1), ("INCR", "p"), ("INCR", "x"), ("GET", "p")])
    assert replies[0] == "OK" and replies[1] == 2 and isinstance(replies[2], KVError) and replies[3] == "2"


def test_parse_url():
    assert parse_url("kv://10.0.0.5:7000") == ("10.0.0.5", 7000)
    assert parse_url("redis://localhost") == ("localhost", 6380)
    assert parse_url("127.0.0.1:6390") == ("127.0.0.1", 6390)
    with pytest.raises(ValueError):
        parse_url("http://x:1")


# --------------------------------------------------------------------------- #
# MULTI / EXEC / DISCARD / WATCH on the server
# --------------------------------------------------------------------------- #
def test_multi_exec_queues_then_runs_in_order(server):
    c = raw(server)
    assert c.call("MULTI") == "OK"
    assert c.call("SET", "a", "1") == "QUEUED"
    assert c.call("INCR", "a") == "QUEUED"
    assert c.call("GET", "a") == "QUEUED"
    assert c.call("EXEC") == ["OK", 2, "2"]
    c.close()


def test_runtime_error_inside_exec_does_not_stop_the_rest(server):
    c = raw(server)
    c.call("SET", "s", "text")
    replies = c.pipeline([("MULTI",), ("INCR", "s"), ("SET", "after", "ok"), ("EXEC",)])
    exec_reply = replies[-1]
    assert isinstance(exec_reply[0], KVError) and exec_reply[1] == "OK"     # no rollback, like Redis
    assert c.call("GET", "after") == "ok"
    c.close()


def test_queueing_error_aborts_whole_transaction(server):
    c = raw(server)
    c.call("MULTI")
    c.call("SET", "a", "1")
    with pytest.raises(KVError, match="unknown command"):
        c.call("BOGUS", "x")
    with pytest.raises(KVError, match="EXECABORT"):
        c.call("EXEC")
    assert c.call("GET", "a") is None              # nothing ran
    c.close()


def test_discard_and_misuse_errors(server):
    c = raw(server)
    with pytest.raises(KVError, match="EXEC without MULTI"):
        c.call("EXEC")
    with pytest.raises(KVError, match="DISCARD without MULTI"):
        c.call("DISCARD")
    c.call("MULTI")
    with pytest.raises(KVError, match="nested"):
        c.call("MULTI")
    with pytest.raises(KVError, match="WATCH inside MULTI"):
        c.call("WATCH", "k")
    c.call("SET", "k", "v")
    assert c.call("DISCARD") == "OK"
    assert c.call("GET", "k") is None
    c.close()


def test_watch_aborts_exec_when_another_client_writes(server):
    a, b = raw(server), raw(server)
    a.call("SET", "balance", "100")
    assert a.call("WATCH", "balance") == "OK"
    b.call("SET", "balance", "50")                 # someone else gets in between
    assert a.pipeline([("MULTI",), ("SET", "balance", "90"), ("EXEC",)])[-1] is None
    assert a.call("GET", "balance") == "50"        # our write never happened
    # The failed EXEC cleared the watch, so the next transaction runs.
    assert a.pipeline([("MULTI",), ("SET", "balance", "90"), ("EXEC",)])[-1] == ["OK"]
    a.close(), b.close()


def test_watch_without_interference_executes(server):
    a = raw(server)
    a.call("WATCH", "k")
    assert a.pipeline([("MULTI",), ("SET", "k", "1"), ("EXEC",)])[-1] == ["OK"]
    a.close()


def test_unwatch_and_expiry_and_flushall(server, store, clock):
    a, b = raw(server), raw(server)
    a.call("WATCH", "k")
    a.call("UNWATCH")
    b.call("SET", "k", "1")
    assert a.pipeline([("MULTI",), ("GET", "k"), ("EXEC",)])[-1] == ["1"]

    # A watched key that expires (and is removed) counts as modified.
    a.call("SET", "t", "x", "EX", "5")
    a.call("WATCH", "t")
    clock.t += 6
    b.call("GET", "t")                             # lazy expiry deletes it
    assert a.pipeline([("MULTI",), ("SET", "t", "y"), ("EXEC",)])[-1] is None

    a.call("WATCH", "anything")
    b.call("FLUSHALL")
    assert a.pipeline([("MULTI",), ("SET", "z", "1"), ("EXEC",)])[-1] is None
    a.close(), b.close()


def test_disconnect_releases_watches(server, store):
    a = raw(server)
    a.call("WATCH", "k1", "k2")
    assert store.info()["watched_keys"] == 2
    a.close()
    deadline = time.monotonic() + 2
    while store.info()["watched_keys"] and time.monotonic() < deadline:
        time.sleep(0.01)
    assert store.info()["watched_keys"] == 0


def test_null_array_reaches_plain_cli_client(server):
    from engine.kv_server import KVClient as CliClient
    host, port = server.address
    with CliClient(host, port) as a, CliClient(host, port) as b:
        a.execute("WATCH", "w")
        b.execute("SET", "w", "1")
        a.execute("MULTI")
        assert a.execute("SET", "w", "2") == "QUEUED"
        assert a.execute("EXEC") is None


# --------------------------------------------------------------------------- #
# transact(): the same contract embedded and remote
# --------------------------------------------------------------------------- #
@pytest.fixture(params=["embedded", "remote"])
def kv(request, store, server):
    if request.param == "embedded":
        yield store
    else:
        host, port = server.address
        with KVClient(host, port, max_connections=16) as c:
            yield c


def test_transact_returns_replies_and_raises_first_error(kv):
    assert kv.transact(lambda r: [("SET", "rl", 0, "EX", 60, "NX"), ("INCR", "rl"), ("TTL", "rl")]) == ["OK", 1, 60]
    assert kv.transact(lambda r: [("SET", "rl", 0, "EX", 60, "NX"), ("INCR", "rl"), ("TTL", "rl")]) == [None, 2, 60]
    kv.set("s", "text")
    with pytest.raises(KVError, match="not an integer"):
        kv.transact(lambda r: [("INCR", "s")])
    assert kv.transact(lambda r: []) == []


def test_transact_read_modify_write_is_race_free(kv):
    """GET-then-SET increments from many threads: without atomicity, updates
    are lost. With transact (lock embedded, WATCH remote) none are."""
    kv.set("counter", 0)
    threads, per_thread = 8, 40
    errors: list[BaseException] = []

    def bump(r):
        return [("SET", "counter", int(r.get("counter")) + 1)]

    def worker():
        try:
            for _ in range(per_thread):
                kv.transact(bump, watch=["counter"])
        except BaseException as exc:          # pragma: no cover - reported below
            errors.append(exc)

    ts = [threading.Thread(target=worker) for _ in range(threads)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert not errors
    assert kv.get("counter") == str(threads * per_thread)


def test_transact_retries_after_conflict(server, store):
    host, port = server.address
    other = raw(server)
    calls = {"n": 0}

    def build(r):
        calls["n"] += 1
        value = int(r.get("k") or 0)
        if calls["n"] == 1:
            other.call("SET", "k", "100")        # interfere between our read and EXEC
        return [("SET", "k", value + 1)]

    with KVClient(host, port) as c:
        assert c.transact(build, watch=["k"]) == ["OK"]
    assert calls["n"] == 2 and store.get("k") == "101"
    other.close()


def test_transact_gives_up_after_max_attempts(server):
    host, port = server.address
    other = raw(server)

    def build(r):
        other.call("INCR", "hot")                # always interfere
        return [("SET", "hot", 0)]

    with KVClient(host, port) as c:
        with pytest.raises(WatchConflict):
            c.transact(build, watch=["hot"], max_attempts=3)
    other.close()


def test_transact_build_exception_leaves_no_watch(server, store):
    host, port = server.address
    with KVClient(host, port, max_connections=1) as c:
        with pytest.raises(ZeroDivisionError):
            c.transact(lambda r: [("SET", "x", 1 // 0)], watch=["x"])
        assert store.info()["watched_keys"] == 0
        assert c.set("x", 1)                      # the pool still works


# --------------------------------------------------------------------------- #
# Pool behaviour
# --------------------------------------------------------------------------- #
def test_pool_never_exceeds_max_connections(server):
    host, port = server.address
    with KVClient(host, port, max_connections=3, timeout=5) as c:
        barrier = threading.Barrier(12)

        def worker(i):
            barrier.wait()
            for j in range(50):
                c.incr("hits")

        ts = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        assert c.get("hits") == str(12 * 50)
        assert c.pool.stats["created"] <= 3
        assert c.pool.in_use == 0


def test_pool_exhausted_raises_after_timeout(server):
    host, port = server.address
    with KVClient(host, port, max_connections=1, timeout=0.2) as c:
        held = c.pool.acquire()
        t0 = time.monotonic()
        with pytest.raises(PoolExhausted):
            c.get("x")
        assert time.monotonic() - t0 >= 0.19
        c.pool.release(held)
        assert c.get("x") is None


def test_connection_refused_is_a_clear_error():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]          # a port with nothing listening
    with KVClient("127.0.0.1", port, timeout=0.5) as c:
        with pytest.raises(KVConnectionError, match="cannot connect"):
            c.get("x")
        assert c.pool.in_use == 0          # the reserved slot was given back


def test_stale_idle_connection_is_replaced_after_server_restart(tmp_path, clock):
    store = KVStore(str(tmp_path / "r.wal"), fsync=FSYNC_NO, clock=clock, background=False)
    srv = KVServer(store, "127.0.0.1", 0)
    host, port = srv.start()
    c = KVClient(host, port, max_connections=2)
    try:
        c.set("survives", "yes")
        srv.stop()                         # closes the pooled connection server-side
        time.sleep(0.05)
        srv2 = KVServer(store, host, port)
        srv2.start()
        try:
            assert c.get("survives") == "yes"           # no error: the dead socket was detected
            assert c.pool.stats["discarded"] >= 1
        finally:
            srv2.stop()
    finally:
        c.close()
        store.close()


def test_server_dying_mid_session_raises_and_discards(tmp_path, clock):
    store = KVStore(None, clock=clock, background=False)
    srv = KVServer(store, "127.0.0.1", 0)
    host, port = srv.start()
    c = KVClient(host, port, max_connections=1, timeout=1)
    try:
        conn = c.pool.acquire()
        srv.stop()
        time.sleep(0.05)
        with pytest.raises(KVConnectionError):
            conn.call("GET", "x")
        c.pool.release(conn)
        assert c.pool.in_use == 0 and c.pool.stats["discarded"] == 1
    finally:
        c.close()
        store.close()


def test_closed_client_refuses_commands(client):
    client.close()
    with pytest.raises(KVError, match="closed"):
        client.get("x")
