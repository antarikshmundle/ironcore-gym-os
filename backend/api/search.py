"""
Search over the gym's data, on top of engine.search_engine.

What is indexed (document id -> fields)
    member:<id>   title: full name       keywords: email, status, membership status, plan
    workout:<id>  title: exercise        keywords: member name, kind, "pr"     body: notes
    audit:<id>    title: action          keywords: member name                 body: details

Who sees what (applied inside the engine, before ranking)
    staff    everything
    member   their own profile and their own workouts; never audit entries

Keeping it fresh
    rebuild() reads everything from SQLite at startup. After that, writes are
    indexed as they happen: members and workouts by the service methods that
    create or change them, audit rows by a broker delivery listener that fires
    once the auditor has committed the row (so the index never shows an audit
    entry whose transaction rolled back).
"""
from __future__ import annotations

import json
import logging
import time
from typing import TYPE_CHECKING, Iterable, Optional

from engine.event_broker import DeliveryEvent, Step
from engine.search_engine import Document, SearchEngine

if TYPE_CHECKING:
    from api.auth import Principal
    from api.services import GymServices

log = logging.getLogger("ironcore.search")

FIELD_WEIGHTS = {"title": 3.0, "keywords": 2.0, "body": 1.0}

_MEMBER_SQL = (
    "SELECT m.*, ms.status AS membership_status, p.name AS plan_name FROM members m "
    "LEFT JOIN memberships ms ON ms.member_id = m.id AND ms.status IN ('active', 'frozen') "
    "LEFT JOIN plans p ON p.id = ms.plan_id")
_WORKOUT_SQL = "SELECT w.*, m.full_name FROM workouts w JOIN members m ON m.id = w.member_id"
_AUDIT_SQL = "SELECT a.*, m.full_name FROM audit_log a LEFT JOIN members m ON m.id = a.member_id"


def _num(x) -> str:
    return f"{x:g}" if isinstance(x, (int, float)) else str(x)


def member_doc(r: dict) -> Document:
    plan = r.get("plan_name")
    state = r.get("membership_status") or "no membership"
    return Document(f"member:{r['id']}", {
        "title": r["full_name"],
        "keywords": " ".join(filter(None, [r["email"], r["status"], r.get("membership_status"), plan])),
        "body": r.get("phone") or "",
    }, {"kind": "member", "member_id": r["id"], "title": r["full_name"],
        "subtitle": f"{r['email']} · {plan or 'no plan'} · {state}", "url": f"/members?id={r['id']}"})


def workout_doc(r: dict) -> Document:
    if r["kind"] == "lift":
        title = r["exercise"]
        summary = f"{r['exercise']} {_num(r['weight_kg'])} kg × {r['reps']}"
    else:
        title = "bodyweight"
        summary = f"Body weight {_num(r['body_weight_kg'])} kg"
    pr = bool(r["is_pr"])
    return Document(f"workout:{r['id']}", {
        "title": title,
        "keywords": " ".join(filter(None, [r["full_name"], r["kind"], "pr personal record" if pr else ""])),
        "body": r.get("notes") or "",
    }, {"kind": "workout", "member_id": r["member_id"], "title": summary + (" · PR" if pr else ""),
        "subtitle": f"{r['full_name']} · {r['performed_at'][:10]}" + (f" · {r['notes']}" if r.get("notes") else ""),
        "url": f"/workouts?member={r['member_id']}"})


def audit_doc(r: dict) -> Document:
    details = r["details"] if isinstance(r["details"], dict) else json.loads(r["details"] or "{}")
    flat = " ".join(f"{k} {v if not isinstance(v, (dict, list)) else json.dumps(v)}" for k, v in details.items())
    who = r.get("full_name")
    return Document(f"audit:{r['id']}", {
        "title": r["action"].replace(".", " ").replace("_", " "),
        "keywords": who or "",
        "body": flat,
    }, {"kind": "audit", "member_id": r.get("member_id"), "title": r["action"],
        "subtitle": " · ".join(filter(None, [who, r["created_at"][:16].replace("T", " "), flat[:80]])),
        "url": "/system"})


class SearchIndex:
    def __init__(self, svc: "GymServices") -> None:
        self.svc = svc
        self.engine = SearchEngine(field_weights=FIELD_WEIGHTS)
        svc.broker.add_listener(self._on_delivery)

    # ---- building ------------------------------------------------------- #
    def _all_docs(self) -> Iterable[Document]:
        db = self.svc.db
        for r in db.query(_MEMBER_SQL):
            yield member_doc(r)
        for r in db.query(_WORKOUT_SQL):
            yield workout_doc(r)
        for r in db.query(_AUDIT_SQL):
            yield audit_doc(r)

    def rebuild(self) -> int:
        t0 = time.perf_counter()
        n = self.engine.rebuild(self._all_docs())
        log.info("search index rebuilt: %d documents in %.1f ms", n, (time.perf_counter() - t0) * 1000)
        return n

    # ---- incremental ---------------------------------------------------- #
    def index_member(self, member_id: int) -> None:
        r = self.svc.db.query_one(_MEMBER_SQL + " WHERE m.id = ?", (member_id,))
        if r is None:
            self.engine.remove(f"member:{member_id}")
        else:
            self.engine.add(member_doc(r))

    def index_members(self) -> None:
        for r in self.svc.db.query(_MEMBER_SQL):
            self.engine.add(member_doc(r))

    def index_workout(self, workout_id: int) -> None:
        r = self.svc.db.query_one(_WORKOUT_SQL + " WHERE w.id = ?", (workout_id,))
        if r is None:
            self.engine.remove(f"workout:{workout_id}")
        else:
            self.engine.add(workout_doc(r))

    def _on_delivery(self, ev: DeliveryEvent) -> None:
        if ev.group != "auditor" or ev.kind is not Step.DELIVERED:
            return
        event_id = ev.headers.get("event_id") or f"{ev.topic}:{ev.offset}"
        r = self.svc.db.query_one(_AUDIT_SQL + " WHERE a.event_id = ?", (event_id,))
        if r is not None:
            self.engine.add(audit_doc(r))

    # ---- querying ------------------------------------------------------- #
    def search(self, principal: "Principal", query: str, limit: int = 10) -> dict:
        t0 = time.perf_counter()
        allowed = self.visibility(principal)
        hits = self.engine.search(query, limit=limit, filter=allowed)
        # Members cannot open the staff pages; send them to their own views.
        own_url = {"member": "/", "workout": "/workouts"}
        return {
            "query": query,
            "took_ms": round((time.perf_counter() - t0) * 1000, 2),
            "results": [{"id": h.id, "kind": h.meta["kind"], "title": h.meta["title"],
                         "subtitle": h.meta["subtitle"],
                         "url": h.meta["url"] if principal.is_staff else own_url[h.meta["kind"]],
                         "score": h.score,
                         "matched": h.matched, "terms": list(h.terms)} for h in hits],
        }

    @staticmethod
    def visibility(principal: "Principal"):
        if principal.is_staff:
            return None
        own: Optional[int] = principal.member_id
        return lambda meta: meta["kind"] in ("member", "workout") and meta["member_id"] == own
