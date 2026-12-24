"""Search: the BM25 engine (pure, stdlib) and its use in the API (indexing,
incremental updates, RBAC, GET /search)."""
from __future__ import annotations

import math
import threading
from datetime import datetime, timedelta

import pytest

from engine.search_engine import Document, SearchEngine, normalize, stem, tokenize

# The engine tests need only the standard library; the integration tests at
# the bottom need FastAPI and are skipped without it (stdlib-only check).
try:
    from fastapi.testclient import TestClient

    from api.auth import Principal
    from api.main import create_app
    from api.services import GymServices, Settings, SimulatedGateway
    from db import database as repo
    from engine.event_broker import RetryPolicy
    from engine.kv_server import FSYNC_NO
    HAVE_API = True
except ImportError:
    HAVE_API = False
needs_api = pytest.mark.skipif(not HAVE_API, reason="FastAPI not installed (stdlib-only run)")


def eng(**kw) -> SearchEngine:
    return SearchEngine(**kw)


def ids(hits) -> list[str]:
    return [h.id for h in hits]


# --------------------------------------------------------------------------- #
# Tokenizer
# --------------------------------------------------------------------------- #
def test_normalize_and_tokenize():
    assert normalize("Zoë ÅLUND") == "zoe alund"
    assert tokenize("Asha.K@IronCore.test") == ["asha", "k", "ironcore", "test"]
    assert tokenize("The squats of the week") == ["squat", "week"]            # stop words dropped
    assert tokenize("snake_case-and/slashes 100kg") == ["snake", "case", "slash", "100kg"]
    assert tokenize("") == [] and tokenize("  !!! ") == []


@pytest.mark.parametrize("word,expected", [
    ("squats", "squat"), ("presses", "press"), ("benches", "bench"), ("boxes", "box"),
    ("injuries", "injury"), ("press", "press"), ("status", "status"), ("analysis", "analysis"),
    ("abs", "abs"), ("gas", "gas"), ("2024s", "2024"), ("2024", "2024"),
])
def test_conservative_stemmer(word, expected):
    assert stem(word) == expected


# --------------------------------------------------------------------------- #
# BM25
# --------------------------------------------------------------------------- #
def test_bm25_matches_the_formula():
    e = eng(k1=1.2, b=0.75)
    e.add(Document("a", {"t": "squat squat bench"}))
    e.add(Document("b", {"t": "deadlift"}))
    e.add(Document("c", {"t": "bench row row row"}))
    (hit,) = e.search("squat", prefix=False)
    n, df, tf, dl, avgdl = 3, 1, 2, 3, (3 + 1 + 4) / 3
    idf = math.log(1 + (n - df + 0.5) / (df + 0.5))
    expected = idf * tf * 2.2 / (tf + 1.2 * (1 - 0.75 + 0.75 * dl / avgdl))
    assert hit.id == "a" and hit.score == pytest.approx(expected, abs=1e-4)


def test_rare_terms_outweigh_common_ones():
    e = eng()
    for i in range(10):
        e.add(Document(f"common{i}", {"t": "squat session"}))
    e.add(Document("rare", {"t": "squat snatch"}))
    assert e.idf("snatch") > e.idf("squat")
    assert ids(e.search("snatch squat", prefix=False))[0] == "rare"


def test_term_frequency_saturates():
    """More mentions help less and less: the score can never exceed idf·(k1+1),
    however often the term repeats."""
    e = eng(k1=1.2, b=0.75)
    e.add(Document("once", {"t": "deadlift " + "pad " * 999}))
    e.add(Document("spam", {"t": "deadlift " * 1000}))
    e.add(Document("other", {"t": "row"}))
    s = {h.id: h.score for h in e.search("deadlift", prefix=False)}
    ceiling = e.idf("deadlift") * 2.2
    assert s["once"] < s["spam"] < ceiling
    assert s["spam"] > 0.99 * ceiling          # 1000 repeats: essentially at the ceiling, not 1000x


def test_longer_documents_are_normalised_down():
    e = eng()
    e.add(Document("short", {"t": "deadlift"}))
    e.add(Document("long", {"t": "deadlift " + "warmup " * 30}))
    assert ids(e.search("deadlift", prefix=False)) == ["short", "long"]
    assert ids(eng(b=0.0).search("x")) == []                                # b=0 is allowed (no normalisation)


def test_field_weights():
    e = eng(field_weights={"title": 3.0, "body": 1.0})
    e.add(Document("in-title", {"title": "Asha", "body": "notes"}))
    e.add(Document("in-body", {"title": "Bob", "body": "trained with asha"}))
    assert ids(e.search("asha", prefix=False)) == ["in-title", "in-body"]


def test_multi_term_queries_prefer_documents_matching_more_terms():
    e = eng()
    e.add(Document("asha-squat", {"t": "Asha Kulkarni back squat"}))
    e.add(Document("squatter", {"t": "squat squat squat front squat"}))
    e.add(Document("asha", {"t": "Asha Kulkarni"}))
    hits = e.search("asha squat", prefix=False)
    assert ids(hits)[0] == "asha-squat" and hits[0].matched == 2
    assert {h.matched for h in hits[1:]} == {1}
    assert set(hits[0].terms) == {"asha", "squat"}


def test_prefix_search_as_you_type():
    e = eng()
    e.add(Document("dl", {"t": "Deadlift"}))
    e.add(Document("dd", {"t": "Dead bug"}))
    assert set(ids(e.search("dead"))) == {"dl", "dd"}
    assert ids(e.search("dead"))[0] == "dd"                                  # exact beats prefix
    assert ids(e.search("deadl")) == ["dl"]
    assert ids(e.search("dead ")) == ["dd"]                                  # trailing space: word finished
    assert e.search("deadl", prefix=False) == []
    assert e.search("d") == []                                               # 1 letter: no expansion


def test_accent_and_case_insensitive():
    e = eng()
    e.add(Document("z", {"t": "Zoë Ålund"}))
    assert ids(e.search("ZOE alund")) == ["z"] and ids(e.search("zoë")) == ["z"]


def test_incremental_add_update_delete():
    e = eng()
    e.add(Document("m1", {"t": "Asha active gold"}))
    e.add(Document("m2", {"t": "Ravi active silver"}))
    assert ids(e.search("gold")) == ["m1"]
    e.add(Document("m1", {"t": "Asha frozen silver"}))                      # update = replace
    assert e.search("gold") == [] and ids(e.search("frozen")) == ["m1"]
    assert set(ids(e.search("silver"))) == {"m1", "m2"}
    assert len(e) == 2
    assert e.remove("m1") and not e.remove("m1")
    assert ids(e.search("asha")) == [] and "m1" not in e
    assert e.stats()["terms"] == len({"ravi", "active", "silver"})         # postings cleaned up


def test_rebuild_replaces_everything():
    e = eng()
    e.add(Document("old", {"t": "legacy"}))
    assert e.rebuild([Document("new", {"t": "fresh"})]) == 1
    assert e.search("legacy") == [] and ids(e.search("fresh")) == ["new"]
    e.clear()
    assert len(e) == 0 and e.stats()["terms"] == 0


@pytest.mark.parametrize("query", ["", "   ", "!!!", "the of and", "zzzz", "a"])
def test_edge_case_queries(query):
    e = eng()
    e.add(Document("x", {"t": "Asha squat"}))
    assert e.search(query) == []


def test_empty_index_limit_and_huge_query():
    e = eng()
    assert e.search("anything") == []
    for i in range(30):
        e.add(Document(f"d{i}", {"t": f"squat set{i}"}))
    assert len(e.search("squat", limit=5)) == 5
    assert e.search("squat", limit=0) == []
    assert len(e.search("squat " * 500)) == 10                               # capped, not slow


def test_filter_runs_before_ranking():
    e = eng()
    e.add(Document("secret", {"t": "squat squat squat"}, {"owner": 1}))
    for i in range(3):
        e.add(Document(f"mine{i}", {"t": "squat"}, {"owner": 2}))
    hits = e.search("squat", limit=3, filter=lambda m: m["owner"] == 2)
    assert len(hits) == 3 and all(h.meta["owner"] == 2 for h in hits)


def test_concurrent_writes_and_reads():
    e = eng()
    errors = []

    def writer(k):
        try:
            for i in range(200):
                e.add(Document(f"w{k}-{i % 20}", {"t": f"squat writer{k} rep{i}"}))
        except Exception as exc:
            errors.append(exc)

    def reader():
        try:
            for _ in range(200):
                e.search("squat writer")
        except Exception as exc:
            errors.append(exc)

    ts = [threading.Thread(target=writer, args=(k,)) for k in range(4)] + [threading.Thread(target=reader) for _ in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert not errors and len(e) == 80
    assert sum(len(p) for p in e._postings.values()) == e.stats()["postings"]
    assert e.stats()["postings"] == sum(len(d.terms) for d in e._docs.values())


# --------------------------------------------------------------------------- #
# Integration: what the gym indexes, kept fresh, and who may see it
# --------------------------------------------------------------------------- #
START = datetime(2026, 12, 23, 9, 0, 0)


class Clock:
    def __init__(self) -> None:
        self.t = START

    def __call__(self) -> datetime:
        return self.t


@pytest.fixture
def svc(tmp_path):
    s = GymServices(Settings(data_dir=str(tmp_path / "data"), run_workers=False, run_scheduler=False,
                             fsync=FSYNC_NO, clock=Clock(), gateway=SimulatedGateway(), password_cost=2 ** 8,
                             billing_retry=RetryPolicy(max_retries=1, base_delay=1)))
    yield s
    s.close()


def drain(svc) -> None:
    svc.broker.run_until_idle()


def member(svc, name: str) -> int:
    m = svc.create_member(full_name=name, email=f"{name.split()[0].lower()}@ironcore.test", phone=None, joined_on=None)
    plans = repo.list_plans(svc.db)
    plan = plans[0] if plans else svc.create_plan(name="Gold", price_cents=1000, duration_days=30, max_freeze_days=14)
    svc.create_membership(member_id=m["id"], plan_id=plan["id"], start_date=None)
    return m["id"]


if HAVE_API:
    OWNER = Principal(1, "boss", "owner", None)
    TRAINER = Principal(2, "coach", "trainer", None)


@needs_api
def test_members_workouts_and_audit_are_indexed_incrementally(svc):
    asha = member(svc, "Asha Kulkarni")
    svc.log_workout(member_id=asha, kind="lift", exercise="Back Squat", weight_kg=100, reps=5,
                    body_weight_kg=None, notes="knee felt tight", performed_at=None)
    drain(svc)                                          # the auditor writes audit rows

    kinds = {r["kind"] for r in svc.search.search(OWNER, "asha")["results"]}
    assert kinds == {"member", "workout", "audit"}
    hit = svc.search.search(OWNER, "knee")["results"][0]
    assert hit["kind"] == "workout" and hit["url"] == f"/workouts?member={asha}"
    assert svc.search.search(OWNER, "membership created")["results"][0]["kind"] == "audit"
    assert svc.search.search(OWNER, "gold active")["results"][0]["id"] == f"member:{asha}"


@needs_api
def test_member_document_follows_membership_changes(svc):
    asha = member(svc, "Asha Kulkarni")
    ms = repo.current_membership(svc.db, asha)
    assert svc.search.search(OWNER, "frozen")["results"] == []
    svc.freeze_membership(ms["id"], days=7)
    assert svc.search.search(OWNER, "frozen")["results"][0]["id"] == f"member:{asha}"


@needs_api
def test_rebuild_matches_incremental_state(svc):
    asha = member(svc, "Asha Kulkarni")
    svc.log_workout(member_id=asha, kind="lift", exercise="Deadlift", weight_kg=140, reps=3,
                    body_weight_kg=None, notes=None, performed_at=None)
    drain(svc)
    before = svc.search.engine.stats()
    assert svc.search.rebuild() == before["documents"]
    assert svc.search.engine.stats() == before


@needs_api
def test_rbac_member_sees_only_own_profile_and_workouts(svc):
    asha, ravi = member(svc, "Asha Kulkarni"), member(svc, "Ravi Shah")
    for who in (asha, ravi):
        svc.log_workout(member_id=who, kind="lift", exercise="Bench Press", weight_kg=60, reps=8,
                        body_weight_kg=None, notes="shared note word", performed_at=None)
    drain(svc)
    as_asha = Principal(10, "asha", "member", asha)

    results = svc.search.search(as_asha, "bench")["results"]
    assert results and all(r["id"].startswith("workout:") for r in results)
    assert {r["url"] for r in results} == {"/workouts"}                     # members get their own pages
    assert len(results) == 1                                                # Ravi's bench is hidden
    assert svc.search.search(as_asha, "ravi")["results"] == []
    own = svc.search.search(as_asha, "asha")["results"]
    assert {r["id"] for r in own} == {f"member:{asha}"} | {f"workout:{w['id']}" for w in repo.list_workouts(svc.db, asha)}
    assert svc.search.search(as_asha, "membership created")["results"] == []   # no audit for members
    for staff in (OWNER, TRAINER):
        assert len(svc.search.search(staff, "bench")["results"]) == 2


@needs_api
def test_search_endpoint(tmp_path):
    settings = Settings(data_dir=str(tmp_path / "d"), run_workers=False, run_scheduler=False, fsync=FSYNC_NO,
                        clock=Clock(), password_cost=2 ** 8, rate_limit=100_000)
    app = create_app(settings)
    with TestClient(app) as client:
        svc: GymServices = app.state.services
        asha, ravi = member(svc, "Asha Kulkarni"), member(svc, "Ravi Shah")
        svc.auth.create_user(username="boss", password="password-123", role="owner", member_id=None)
        svc.auth.create_user(username="asha", password="password-123", role="member", member_id=asha)
        owner = svc.auth.issue_session(repo.find_user(svc.db, "boss"))["access_token"]
        mine = svc.auth.issue_session(repo.find_user(svc.db, "asha"))["access_token"]

        assert client.get("/search", params={"q": "asha"}).status_code == 401
        r = client.get("/search", params={"q": "ravi", "limit": 5}, headers={"Authorization": f"Bearer {owner}"})
        assert r.status_code == 200
        body = r.json()
        assert body["results"][0]["id"] == f"member:{ravi}" and body["took_ms"] >= 0
        assert body["results"][0]["url"] == f"/members?id={ravi}"
        r = client.get("/search", params={"q": "ravi"}, headers={"Authorization": f"Bearer {mine}"})
        assert r.json()["results"] == []
        assert client.get("/search", params={"q": "x", "limit": 0},
                          headers={"Authorization": f"Bearer {owner}"}).status_code == 422
        assert client.get("/search", params={"q": "x" * 201},
                          headers={"Authorization": f"Bearer {owner}"}).status_code == 422
        assert client.get("/search", params={"q": ""}, headers={"Authorization": f"Bearer {owner}"}).json()["results"] == []


@needs_api
def test_demo_data_is_searchable_after_startup(tmp_path):
    settings = Settings(data_dir=str(tmp_path / "d"), run_workers=False, run_scheduler=False, fsync=FSYNC_NO,
                        password_cost=2 ** 8, seed_demo=True)
    s = GymServices(settings)
    try:
        st = s.search.engine.stats()
        assert st["documents"] > 22                                       # 22 members plus workouts
        any_name = repo.list_members(s.db, limit=1)[0]["full_name"].split()[0]
        assert s.search.search(OWNER, any_name)["results"]
    finally:
        s.close()
