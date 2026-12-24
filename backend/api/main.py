"""
IronCore HTTP API: a thin FastAPI layer over GymServices.

Run:   cd backend && .venv/Scripts/python -m uvicorn api.main:app --reload --timeout-graceful-shutdown 3
       (the timeout lets Ctrl+C close open /events/stream connections)
Docs:  http://127.0.0.1:8000/docs   (click "Authorize" and paste a token from POST /auth/login)

Routes parse input, check access, call one service method and shape the
output. Business rules live in api/services.py and db/database.py.

Sessions
    POST /auth/login sets the session as an HttpOnly, SameSite=Lax cookie, so
    page JavaScript never sees it (an XSS bug cannot steal it). The token is
    also returned in the body, for API clients and Swagger's "Authorize";
    an `Authorization: Bearer` header is accepted and takes precedence.

    CSRF: SameSite=Lax keeps the cookie off cross-site POSTs, but not off
    requests from other ports of the same host (they are "same-site"). So a
    state-changing request authenticated by the cookie must also carry the
    header `X-IronCore-CSRF: 1`. A custom header cannot be sent cross-origin
    without a CORS preflight, which only our own frontend passes.

Access levels (see api/auth.py):
    public  /health, /auth/login
    device  /devices/heartbeat, /checkin/biometric: a device id + secret, no session
    any     signed-in user (live occupancy, plan list, own profile)
    self    a member's own data, or any member's data for staff
    staff   owner or trainer
    owner   owner only (login accounts)
"""
from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import Depends, FastAPI, Header, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from api import schemas as s
from api.auth import AuthError, Forbidden, Principal, TooManyAttempts
from api.live import sse_frame
from api.services import GymServices, Settings, TokenRejected
from engine.biometric import DeviceAuthError
from db import database as repo
from db.database import ConflictError, NotFoundError, RuleViolation

RATE_LIMIT_EXEMPT = {"/health", "/docs", "/openapi.json", "/redoc"}
SESSION_COOKIE = "ironcore_session"
CSRF_HEADER = "X-IronCore-CSRF"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
bearer = HTTPBearer(auto_error=False)


def create_app(settings: Optional[Settings] = None) -> FastAPI:
    settings = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        services = GymServices(settings)
        app.state.services = services
        try:
            yield
        finally:
            services.close()

    app = FastAPI(title="IronCore Gym API", version="0.4.0", lifespan=lifespan)

    # ---- errors -----------------------------------------------------------
    def _error(status: int, exc: Exception, headers: Optional[dict] = None) -> JSONResponse:
        return JSONResponse(status_code=status, content={"detail": str(exc)}, headers=headers)

    app.add_exception_handler(NotFoundError, lambda req, exc: _error(404, exc))
    app.add_exception_handler(ConflictError, lambda req, exc: _error(409, exc))
    app.add_exception_handler(RuleViolation, lambda req, exc: _error(422, exc))
    app.add_exception_handler(TokenRejected, lambda req, exc: _error(410, exc))
    app.add_exception_handler(AuthError, lambda req, exc: _error(401, exc, {"WWW-Authenticate": "Bearer"}))
    app.add_exception_handler(Forbidden, lambda req, exc: _error(403, exc))
    app.add_exception_handler(TooManyAttempts, lambda req, exc: _error(429, exc))
    app.add_exception_handler(DeviceAuthError, lambda req, exc: _error(401, exc))
    app.add_exception_handler(ValueError, lambda req, exc: _error(422, exc))

    # ---- rate limiting (fixed window in the KV store) --------------------------
    @app.middleware("http")
    async def rate_limit(request: Request, call_next):
        if request.url.path in RATE_LIMIT_EXEMPT or request.method == "OPTIONS":
            return await call_next(request)
        svc: GymServices = request.app.state.services
        client = request.client.host if request.client else "unknown"
        # A thread, not the event loop: with IRONCORE_KV_URL this is a network round trip.
        allowed, remaining, reset = await run_in_threadpool(svc.rate_limit, client)
        headers = {"X-RateLimit-Limit": str(svc.settings.rate_limit),
                   "X-RateLimit-Remaining": str(remaining), "X-RateLimit-Reset": str(reset)}
        if not allowed:
            return JSONResponse(status_code=429, content={"detail": "rate limit exceeded"},
                                headers={**headers, "Retry-After": str(reset)})
        response = await call_next(request)
        response.headers.update(headers)
        return response

    # CORS is added last so it is the outermost layer and its headers also
    # reach 429 responses; otherwise the browser would report a CORS error
    # instead of the real status.
    app.add_middleware(CORSMiddleware, allow_origins=list(settings.cors_origins),
                       allow_credentials=True,          # the session cookie; origins are an explicit list
                       allow_methods=["*"], allow_headers=["*"],
                       expose_headers=["Retry-After", "X-RateLimit-Remaining"])
    # (The rate limit applies to opening /events/stream, not to its messages.)

    # ---- dependencies ------------------------------------------------------
    def services(request: Request) -> GymServices:
        return request.app.state.services

    def session_token(request: Request,
                      creds: Optional[HTTPAuthorizationCredentials] = Depends(bearer)) -> Optional[str]:
        """The session token: a Bearer header wins, else the cookie. Cookie
        sessions need the CSRF header on anything that changes state."""
        if creds is not None and creds.scheme.lower() == "bearer":
            return creds.credentials
        token = request.cookies.get(SESSION_COOKIE)
        if token and request.method not in SAFE_METHODS and request.headers.get(CSRF_HEADER) != "1":
            raise Forbidden(f"missing {CSRF_HEADER} header (required with cookie sessions)")
        return token or None

    def principal(request: Request, token: Optional[str] = Depends(session_token)) -> Principal:
        if not token:
            raise AuthError("not authenticated")
        return services(request).auth.authenticate(token)

    def set_session_cookie(response: Response, token: str, max_age: int) -> None:
        response.set_cookie(SESSION_COOKIE, token, max_age=max_age, path="/", httponly=True,
                            samesite="lax", secure=settings.cookie_secure)

    def staff(p: Principal = Depends(principal)) -> Principal:
        return p.require_roles("owner", "trainer")

    def owner(p: Principal = Depends(principal)) -> Principal:
        return p.require_roles("owner")

    Svc = Depends(services)
    Any_ = Depends(principal)
    Staff = Depends(staff)
    Owner = Depends(owner)

    # ---- health & auth ------------------------------------------------------
    @app.get("/health", tags=["ops"])
    def health(svc: GymServices = Svc) -> dict:
        return {"status": "ok", "time": svc.now().isoformat(timespec="seconds"),
                "demo_mode": svc.settings.demo_mode}

    def me_payload(svc: GymServices, p: Principal, token: Optional[str] = None) -> dict:
        name = repo.get_member(svc.db, p.member_id)["full_name"] if p.member_id else None
        return {"user_id": p.user_id, "username": p.username, "role": p.role, "member_id": p.member_id,
                "member_name": name,
                "session_expires_in": svc.auth.session_expires_in(token) if token else None}

    @app.post("/auth/login", response_model=s.TokenOut, tags=["auth"])
    def login(body: s.LoginIn, response: Response, svc: GymServices = Svc):
        user, session = svc.auth.login(body.username, body.password)
        set_session_cookie(response, session["access_token"], session["expires_in"])
        p = Principal(user["id"], user["username"], user["role"], user["member_id"])
        return {**session, "user": me_payload(svc, p)}

    @app.post("/auth/logout", status_code=204, tags=["auth"])
    def logout(request: Request, response: Response,
               creds: Optional[HTTPAuthorizationCredentials] = Depends(bearer), svc: GymServices = Svc):
        # No CSRF check here: logging someone out is harmless, and this must
        # work even when the session has already expired.
        token = creds.credentials if creds is not None else request.cookies.get(SESSION_COOKIE)
        if token:
            svc.auth.revoke(token)
        response.delete_cookie(SESSION_COOKIE, path="/", httponly=True, samesite="lax",
                               secure=settings.cookie_secure)

    @app.get("/auth/me", response_model=s.MeOut, tags=["auth"])
    def me(token: Optional[str] = Depends(session_token), p: Principal = Any_, svc: GymServices = Svc):
        return me_payload(svc, p, token)

    @app.post("/auth/users", response_model=s.UserOut, status_code=201, tags=["auth"])
    def create_user(body: s.UserIn, _: Principal = Owner, svc: GymServices = Svc):
        return svc.auth.create_user(**body.model_dump())

    @app.get("/auth/users", response_model=list[s.UserOut], tags=["auth"])
    def list_users(_: Principal = Owner, svc: GymServices = Svc):
        return repo.list_users(svc.db)

    # ---- members --------------------------------------------------------
    @app.post("/members", response_model=s.MemberOut, status_code=201, tags=["members"])
    def create_member(body: s.MemberIn, _: Principal = Staff, svc: GymServices = Svc):
        return svc.create_member(**body.model_dump())

    @app.get("/members", response_model=list[s.MemberListItem], tags=["members"])
    def list_members(q: Optional[str] = Query(None, max_length=100),
                     status: Optional[str] = Query(None, pattern="^(active|inactive)$"),
                     limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                     _: Principal = Staff, svc: GymServices = Svc):
        return repo.list_members(svc.db, q=q, status=status, limit=limit, offset=offset)

    @app.get("/members/{member_id}", response_model=s.MemberOut, tags=["members"])
    def get_member(member_id: int, p: Principal = Any_, svc: GymServices = Svc):
        p.require_member_access(member_id)
        return repo.get_member(svc.db, member_id)

    @app.get("/members/{member_id}/overview", response_model=s.MemberOverview, tags=["members"])
    def member_overview(member_id: int, p: Principal = Any_, svc: GymServices = Svc):
        p.require_member_access(member_id)
        return svc.member_overview(member_id)

    @app.get("/members/{member_id}/churn", response_model=s.ChurnOut, tags=["analytics"])
    def member_churn(member_id: int, _: Principal = Staff, svc: GymServices = Svc):
        return svc.churn(member_id)

    @app.get("/members/{member_id}/notifications", tags=["members"])
    def member_notifications(member_id: int, p: Principal = Any_, svc: GymServices = Svc) -> list[dict]:
        p.require_member_access(member_id)
        repo.get_member(svc.db, member_id)
        return repo.list_notifications(svc.db, member_id=member_id)

    @app.get("/members/{member_id}/workouts", response_model=s.WorkoutHistory, tags=["workouts"])
    def member_workouts(member_id: int, p: Principal = Any_, svc: GymServices = Svc):
        p.require_member_access(member_id)
        return svc.workout_history(member_id)

    # ---- plans & memberships ---------------------------------------------
    @app.post("/plans", response_model=s.PlanOut, status_code=201, tags=["billing"])
    def create_plan(body: s.PlanIn, _: Principal = Staff, svc: GymServices = Svc):
        return svc.create_plan(**body.model_dump())

    @app.get("/plans", response_model=list[s.PlanOut], tags=["billing"])
    def list_plans(_: Principal = Any_, svc: GymServices = Svc):
        return repo.list_plans(svc.db)

    @app.post("/memberships", response_model=s.MembershipCreated, status_code=201, tags=["billing"])
    def create_membership(body: s.MembershipIn, _: Principal = Staff, svc: GymServices = Svc):
        ms, inv = svc.create_membership(**body.model_dump())
        return {"membership": ms, "invoice": inv}

    @app.get("/memberships/{membership_id}", response_model=s.MembershipOut, tags=["billing"])
    def get_membership(membership_id: int, p: Principal = Any_, svc: GymServices = Svc):
        ms = repo.get_membership(svc.db, membership_id)
        p.require_member_access(ms["member_id"])
        return ms

    @app.post("/memberships/{membership_id}/freeze", response_model=s.MembershipOut, tags=["billing"])
    def freeze_membership(membership_id: int, body: s.FreezeIn, _: Principal = Staff, svc: GymServices = Svc):
        return svc.freeze_membership(membership_id, days=body.days)

    @app.get("/invoices/{invoice_id}", response_model=s.InvoiceOut, tags=["billing"])
    def get_invoice(invoice_id: int, p: Principal = Any_, svc: GymServices = Svc):
        inv = repo.get_invoice(svc.db, invoice_id)
        p.require_member_access(inv["member_id"])
        return inv

    @app.post("/invoices/{invoice_id}/payment-failed", response_model=s.InvoiceOut, status_code=202,
              tags=["billing"])
    def payment_failed(invoice_id: int, body: s.PaymentFailedIn, _: Principal = Staff, svc: GymServices = Svc):
        """The payment gateway's failure webhook. A real gateway would sign
        its webhook; here staff can call it to simulate one. The billing
        worker then retries with exponential backoff, and sends the invoice
        to the DLQ if it keeps failing."""
        return svc.report_payment_failure(invoice_id, reason=body.reason)

    if settings.demo_mode:   # IRONCORE_DEMO_MODE=1; otherwise the route does not exist (404)
        @app.post("/dev/gateway/{invoice_id}", tags=["dev"])
        def script_gateway(invoice_id: int, body: s.GatewayScriptIn, _: Principal = Staff,
                           svc: GymServices = Svc) -> dict:
            """Demo mode only: choose how the simulated gateway answers the
            next charges for an invoice, to watch retries and the DLQ live."""
            return svc.script_gateway(invoice_id, **body.model_dump())

    # ---- check-in ---------------------------------------------------------
    @app.post("/checkin/qr", response_model=s.QRToken, status_code=201, tags=["check-in"])
    def issue_qr(body: s.QRRequest, p: Principal = Any_, svc: GymServices = Svc):
        p.require_member_access(body.member_id)
        return svc.issue_qr(body.member_id)

    @app.post("/checkin/scan", response_model=s.ScanResult, tags=["check-in"])
    def scan(body: s.ScanIn, _: Principal = Staff, svc: GymServices = Svc):
        """Front desk or kiosk only: the kiosk device signs in with a staff account."""
        return svc.scan(body.token)

    @app.post("/checkin/checkout", response_model=s.CheckoutResult, tags=["check-in"])
    def checkout(body: s.CheckoutIn, p: Principal = Any_, svc: GymServices = Svc):
        p.require_member_access(body.member_id)
        return svc.checkout(body.member_id)

    # ---- hardware: devices and biometric check-in ---------------------------
    @app.post("/devices/register", response_model=s.DeviceRegistered, status_code=201, tags=["hardware"])
    def register_device(body: s.DeviceIn, _: Principal = Owner, svc: GymServices = Svc):
        """Register a terminal. The response holds the device secret: it is
        shown only once (store it on the device)."""
        return svc.hardware.register(**body.model_dump())

    @app.get("/devices", response_model=list[s.DeviceOut], tags=["hardware"])
    def list_devices(_: Principal = Staff, svc: GymServices = Svc):
        return svc.hardware.devices()

    @app.post("/devices/{device_id}/status", response_model=s.DeviceOut, tags=["hardware"])
    def set_device_status(device_id: int, body: s.DeviceStatusIn, _: Principal = Owner, svc: GymServices = Svc):
        return svc.hardware.set_status(device_id, body.status)

    @app.post("/devices/heartbeat", response_model=s.HeartbeatOut, tags=["hardware"])
    def device_heartbeat(body: s.DeviceAuthIn, svc: GymServices = Svc):
        """Devices call this every few seconds. A device that misses
        heartbeats for the TTL turns offline on its own (KV key expiry)."""
        return svc.hardware.heartbeat(body.device_id, body.secret)

    @app.post("/checkin/biometric", response_model=s.GateDecisionOut, tags=["hardware", "check-in"])
    def biometric_checkin(body: s.BiometricScanIn, svc: GymServices = Svc):
        """A fingerprint terminal reports a scan; the answer tells it whether
        to open the gate. Denials are a normal answer (200, allow=false);
        only bad device credentials are 401."""
        return svc.hardware.scan(body.device_id, body.secret, device_user_pin=body.device_user_pin,
                                 template_hash=body.template_hash)

    @app.post("/biometric/enrollments", response_model=s.EnrollmentOut, status_code=201, tags=["hardware"])
    def enroll_finger(body: s.EnrollmentIn, _: Principal = Staff, svc: GymServices = Svc):
        return svc.hardware.enroll(**body.model_dump())

    @app.get("/biometric/enrollments", response_model=list[s.EnrollmentOut], tags=["hardware"])
    def list_enrollments(member_id: Optional[int] = None, _: Principal = Staff, svc: GymServices = Svc):
        return repo.list_enrollments(svc.db, member_id=member_id)

    @app.delete("/biometric/enrollments/{enrollment_id}", status_code=204, tags=["hardware"])
    def delete_enrollment(enrollment_id: int, _: Principal = Staff, svc: GymServices = Svc):
        svc.hardware.unenroll(enrollment_id)

    # ---- analytics ----------------------------------------------------------
    @app.get("/analytics/occupancy/live", response_model=s.OccupancyOut, tags=["analytics"])
    def live_occupancy(_: Principal = Any_, svc: GymServices = Svc):
        return svc.live_occupancy()

    @app.get("/analytics/heatmap", response_model=s.HeatmapOut, tags=["analytics"])
    def heatmap(days: int = Query(28, ge=1, le=365), _: Principal = Staff, svc: GymServices = Svc):
        return svc.heatmap(days)

    @app.get("/analytics/churn", response_model=list[s.ChurnRow], tags=["analytics"])
    def churn_table(limit: int = Query(50, ge=1, le=500), _: Principal = Staff, svc: GymServices = Svc):
        return svc.churn_table(limit)

    # ---- workouts ---------------------------------------------------------
    @app.post("/workouts", response_model=s.WorkoutOut, status_code=201, tags=["workouts"])
    def log_workout(body: s.WorkoutIn, p: Principal = Any_, svc: GymServices = Svc):
        p.require_member_access(body.member_id)
        return svc.log_workout(**body.model_dump())

    # ---- search -----------------------------------------------------------
    @app.get("/search", response_model=s.SearchOut, tags=["search"])
    def search(q: str = Query(..., max_length=200), limit: int = Query(10, ge=1, le=50),
               p: Principal = Any_, svc: GymServices = Svc):
        """Full-text search (BM25) over members, workouts and the audit log.
        Staff see everything; members only their own profile and workouts.
        The last word also matches as a prefix, for search-as-you-type."""
        return svc.search.search(p, q, limit)

    # ---- live events (Server-Sent Events) -----------------------------------
    @app.get("/events/stream", tags=["live"], response_class=StreamingResponse,
             responses={200: {"content": {"text/event-stream": {}}}})
    async def event_stream(p: Principal = Any_, token: Optional[str] = Depends(session_token),
                           last_event_id: Optional[str] = Header(None, max_length=64),
                           svc: GymServices = Svc):
        """Live check-ins, occupancy, billing retries, DLQ alerts and ops
        stats, filtered by role. See api/live.py for event types. Send the
        last received id as Last-Event-ID to resume without gaps."""
        hub = svc.live
        heartbeat = svc.settings.live_heartbeat_seconds
        lifetime = svc.settings.live_max_stream_seconds
        sub, resync = hub.subscribe(p, asyncio.get_running_loop(), last_event_id)
        try:
            # Read after subscribing: any change from here on also arrives as an event.
            occupancy = await run_in_threadpool(svc.live_occupancy)
        except BaseException:
            hub.unsubscribe(sub)
            raise

        async def stream():
            try:
                yield "retry: 3000\n\n"            # browser reconnect delay, ms
                yield sse_frame("hello", {"boot": hub.boot, "resync": resync, "role": p.role,
                                          "member_id": p.member_id, "occupancy": occupancy,
                                          "heartbeat_seconds": heartbeat})
                opened = last_check = time.monotonic()
                while True:
                    events = await sub.get(timeout=max(0.0, last_check + heartbeat - time.monotonic()))
                    if events:
                        yield "".join(ev.encode() for ev in events)
                    if sub.overflowed:
                        yield sse_frame("reconnect", {"reason": "client too slow; resync"})
                        return
                    if sub.closed:
                        yield sse_frame("reconnect", {"reason": "server shutting down"})
                        return
                    now = time.monotonic()
                    if now - last_check >= heartbeat:
                        last_check = now
                        yield f": keep-alive {int(time.time())}\n\n"   # a comment: clients ignore it
                        try:                              # logged out or expired meanwhile?
                            await run_in_threadpool(svc.auth.authenticate, token)
                        except AuthError:
                            yield sse_frame("session_expired", {})
                            return
                    if now - opened >= lifetime:
                        yield sse_frame("reconnect", {"reason": "max stream age"})
                        return
            finally:
                hub.unsubscribe(sub)

        return StreamingResponse(stream(), media_type="text/event-stream", headers={
            "Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"})

    # ---- ops --------------------------------------------------------------
    @app.post("/admin/jobs/daily", tags=["ops"])
    def run_daily_jobs(_: Principal = Staff, svc: GymServices = Svc) -> dict:
        return svc.run_daily_jobs()

    @app.get("/admin/broker", tags=["ops"])
    def broker_status(_: Principal = Staff, svc: GymServices = Svc) -> dict:
        return svc.broker_status()

    @app.get("/admin/kv", tags=["ops"])
    def kv_status(_: Principal = Staff, svc: GymServices = Svc) -> dict:
        return svc.kv_status()

    @app.get("/admin/dlq", tags=["ops"])
    def dead_letters(limit: int = Query(50, ge=1, le=500), _: Principal = Staff, svc: GymServices = Svc) -> list[dict]:
        return svc.dead_letters(limit)

    @app.get("/admin/audit", tags=["ops"])
    def audit(member_id: Optional[int] = None, limit: int = Query(100, ge=1, le=1000),
              _: Principal = Staff, svc: GymServices = Svc) -> list[dict]:
        return repo.list_audit(svc.db, member_id=member_id, limit=limit)

    return app


app = create_app()
