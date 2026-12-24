"""
Event handlers. Each one is idempotent: the broker delivers at least once, so
any handler can see the same event twice.

Two tools make that safe:

1. `idempotent(...)` wraps a handler in one SQLite transaction together with
   `claim_event(consumer, event_id)`. On a second delivery the claim already
   exists and the handler is skipped. If the handler raises, the claim rolls
   back with everything else, so the retry runs it again.

2. Business dedupe keys (`notifications.dedupe_key`, `audit_log.event_id`)
   cover the same fact being *published* twice under different event ids.

Billing calls an outside service, so it cannot sit inside a database
transaction. It relies on the invoice status ("already paid?") and on the
gateway's idempotency key instead.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Callable

from api.services import PaymentDeclined
from db import database as repo
from engine.event_broker import Message, PermanentError

if TYPE_CHECKING:
    from api.services import GymServices

log = logging.getLogger("ironcore.handlers")

VISIT_MILESTONES = {1: "first visit", 10: "10 visits", 25: "25 visits", 50: "50 visits", 100: "100 visits"}


def event_id_of(msg: Message) -> str:
    return msg.headers.get("event_id") or f"{msg.topic}:{msg.offset}"


def idempotent(svc: "GymServices", consumer: str,
               fn: Callable[[Message], None]) -> Callable[[Message], None]:
    def handler(msg: Message) -> None:
        with svc.db.transaction():
            if not repo.claim_event(svc.db, consumer=consumer, event_id=event_id_of(msg), now=svc.now()):
                log.info("%s: skipping duplicate event %s", consumer, event_id_of(msg))
                return
            fn(msg)
    handler.__name__ = f"{consumer}:{getattr(fn, '__name__', 'handler')}"
    return handler


def register_handlers(svc: "GymServices") -> None:
    db, broker = svc.db, svc.broker

    # ---- notifications: membership.expiring -----------------------------
    def on_expiring(msg: Message) -> None:
        v = msg.value
        repo.add_notification(
            db, member_id=v["member_id"], kind="membership_expiring",
            dedupe_key=f"expiring:{v['membership_id']}:{v['end_date']}",
            payload={"title": "Your membership is ending soon",
                     "body": f"Hi {v['member_name']}, your {v['plan']} plan ends on {v['end_date']} "
                             f"({v['days_left']} day{'s' if v['days_left'] != 1 else ''} left). Renew to keep your streak!",
                     "membership_id": v["membership_id"]},
            now=svc.now())

    # ---- engagement: member.checked_in, member.inactive_5d ---------------
    def on_checked_in(msg: Message) -> None:
        v = msg.value
        n = repo.visit_number(db, member_id=v["member_id"], check_in_id=v["check_in_id"])
        if n in VISIT_MILESTONES:
            repo.add_notification(
                db, member_id=v["member_id"], kind="milestone",
                dedupe_key=f"milestone:{v['member_id']}:{n}",
                payload={"title": f"Milestone: {VISIT_MILESTONES[n]}!", "visits": n},
                now=svc.now())

    def on_inactive(msg: Message) -> None:
        v = msg.value
        churn = svc.churn(v["member_id"])
        repo.add_notification(
            db, member_id=v["member_id"], kind="inactivity_nudge",
            dedupe_key=f"inactive:{v['member_id']}:{v['last_seen']}",
            payload={"title": "We miss you!",
                     "body": f"Hi {v['member_name']}, it's been a while since {v['last_seen']}. "
                             "Your next session is the best one.",
                     "churn_score": churn["score"], "churn_level": churn["level"]},
            now=svc.now())

    # ---- billing: payment.failed (retries + DLQ) ---------------------------
    def on_payment_failed(msg: Message) -> None:
        invoice_id = msg.value["invoice_id"]
        inv = repo.get_invoice(db, invoice_id)
        if inv["status"] in ("paid", "void"):
            return                                    # already settled: redelivery or a duplicate event
        try:
            charge_id = svc.gateway.charge(idempotency_key=f"invoice-{invoice_id}",
                                           amount_cents=inv["amount_cents"])
        except Exception as exc:
            repo.record_payment_attempt(db, invoice_id, success=False, now=svc.now(), reason=str(exc) or repr(exc))
            if isinstance(exc, PaymentDeclined):
                raise PermanentError(f"declined: {exc}") from exc
            raise                                     # transient: the broker retries with backoff
        repo.record_payment_attempt(db, invoice_id, success=True, now=svc.now())
        svc.audit("payment.recovered", inv["member_id"], invoice_id=invoice_id,
                  charge_id=charge_id, attempt=msg.attempt)

    # ---- auditor: audit.log ----------------------------------------------
    def on_audit(msg: Message) -> None:
        v = msg.value
        repo.add_audit(db, event_id=event_id_of(msg), action=v["action"], member_id=v.get("member_id"),
                       details=v.get("details", {}), now=svc.now())

    broker.subscribe("notifications", "membership.expiring", idempotent(svc, "notifications", on_expiring))
    broker.subscribe("engagement", "member.checked_in", idempotent(svc, "engagement.checkin", on_checked_in))
    broker.subscribe("engagement", "member.inactive_5d", idempotent(svc, "engagement.inactive", on_inactive))
    broker.subscribe("billing", "payment.failed", on_payment_failed, retry=svc.settings.billing_retry)
    broker.subscribe("auditor", "audit.log", idempotent(svc, "auditor", on_audit))
