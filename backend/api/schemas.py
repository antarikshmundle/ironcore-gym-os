"""Request and response models (Pydantic v2). These are the API contract
that the Phase 4 frontend generates its types from."""
from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

EMAIL_PATTERN = r"^[^@\s]+@[^@\s]+\.[^@\s]+$"


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


# ---- members ---------------------------------------------------------------
class MemberIn(_In):
    full_name: str = Field(min_length=1, max_length=120)
    email: str = Field(pattern=EMAIL_PATTERN, max_length=254)
    phone: Optional[str] = Field(default=None, max_length=32)
    joined_on: Optional[date] = None


class MemberOut(BaseModel):
    id: int
    full_name: str
    email: str
    phone: Optional[str]
    joined_on: date
    status: str
    created_at: datetime


# ---- plans & memberships ---------------------------------------------------
class PlanIn(_In):
    name: str = Field(min_length=1, max_length=60)
    price_cents: int = Field(ge=0)
    duration_days: int = Field(gt=0, le=3660)
    max_freeze_days: int = Field(default=0, ge=0, le=365)


class PlanOut(BaseModel):
    id: int
    name: str
    price_cents: int
    duration_days: int
    max_freeze_days: int
    active: bool


class MembershipIn(_In):
    member_id: int
    plan_id: int
    start_date: Optional[date] = None


class MembershipOut(BaseModel):
    id: int
    member_id: int
    plan_id: int
    start_date: date
    end_date: date
    status: str
    frozen_until: Optional[date]
    freeze_days_used: int


class InvoiceOut(BaseModel):
    id: int
    member_id: int
    membership_id: Optional[int]
    amount_cents: int
    currency: str
    status: str
    due_date: date
    paid_at: Optional[datetime]
    attempts: int
    failure_reason: Optional[str]


class MembershipCreated(BaseModel):
    membership: MembershipOut
    invoice: InvoiceOut


class FreezeIn(_In):
    days: int = Field(gt=0, le=365)


class PaymentFailedIn(_In):
    reason: str = Field(min_length=1, max_length=200)


# ---- check-in --------------------------------------------------------------
class QRRequest(_In):
    member_id: int


class QRToken(BaseModel):
    token: str
    qr_payload: str
    expires_in: int
    expires_at: datetime


class ScanIn(_In):
    token: str = Field(min_length=16, max_length=128)


class ScanResult(BaseModel):
    check_in_id: int
    member_id: int
    member_name: str
    checked_in_at: datetime
    occupancy: int
    method: str = "qr"


class DeviceIn(_In):
    name: str = Field(min_length=1, max_length=80)
    branch: str = Field(default="Main", min_length=1, max_length=80)
    kind: Literal["biometric", "qr_kiosk", "turnstile"]


class DeviceOut(BaseModel):
    id: int
    name: str
    branch: str
    kind: str
    status: Literal["active", "disabled"]
    online: bool
    last_heartbeat_at: Optional[datetime]
    offline_in_seconds: Optional[int]
    scans_total: int
    scans_denied: int
    last_scan_at: Optional[datetime]
    created_at: datetime


class DeviceRegistered(BaseModel):
    device: DeviceOut
    secret: str = Field(description="Shown once. Only its SHA-256 is stored.")


class DeviceStatusIn(_In):
    status: Literal["active", "disabled"]


class DeviceAuthIn(_In):
    device_id: int
    secret: str = Field(min_length=1, max_length=128)


class HeartbeatOut(BaseModel):
    device_id: int
    online: bool
    status: str
    ttl_seconds: int
    server_time: datetime


class BiometricScanIn(DeviceAuthIn):
    device_user_pin: Optional[str] = Field(default=None, pattern=r"^[0-9]{1,9}$")
    template_hash: Optional[str] = Field(default=None, pattern=r"^[0-9a-fA-F]{64}$",
                                         description="SHA-256 of the reader's template, hex. Never an image.")

    @model_validator(mode="after")
    def _one_identifier(self) -> "BiometricScanIn":
        if self.device_user_pin is None and self.template_hash is None:
            raise ValueError("send device_user_pin or template_hash")
        return self


class GateDecisionOut(BaseModel):
    allow: bool
    gate_open_ms: int
    reason: str
    member_id: Optional[int] = None
    member_name: Optional[str] = None
    check_in_id: Optional[int] = None
    occupancy: Optional[int] = None
    deduplicated: bool = False


class EnrollmentIn(_In):
    member_id: int
    finger_label: str = Field(min_length=1, max_length=40)
    template_hash: str = Field(pattern=r"^[0-9a-fA-F]{64}$",
                               description="SHA-256 of the reader's template, hex. Never an image.")
    device_user_pin: Optional[str] = Field(default=None, pattern=r"^[0-9]{1,9}$",
                                           description="Omit to get the next free PIN.")


class EnrollmentOut(BaseModel):
    id: int
    member_id: int
    member_name: str
    device_user_pin: str
    finger_label: str
    created_at: datetime


class CheckoutIn(_In):
    member_id: int


class CheckoutResult(BaseModel):
    member_id: int
    check_in_id: Optional[int]
    checked_out_at: Optional[datetime]
    occupancy: int


# ---- workouts --------------------------------------------------------------
class WorkoutIn(_In):
    member_id: int
    kind: Literal["lift", "bodyweight"]
    exercise: Optional[str] = Field(default=None, max_length=60)
    weight_kg: Optional[float] = Field(default=None, gt=0, le=1000)
    reps: Optional[int] = Field(default=None, gt=0, le=1000)
    body_weight_kg: Optional[float] = Field(default=None, gt=0, le=500)
    performed_at: Optional[datetime] = None
    notes: Optional[str] = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def _fields_match_kind(self) -> "WorkoutIn":
        if self.kind == "lift":
            if not self.exercise or self.weight_kg is None or self.reps is None:
                raise ValueError("a lift needs exercise, weight_kg and reps")
        elif self.body_weight_kg is None:
            raise ValueError("a bodyweight entry needs body_weight_kg")
        return self


class WorkoutOut(BaseModel):
    id: int
    member_id: int
    performed_at: datetime
    kind: str
    exercise: Optional[str]
    weight_kg: Optional[float]
    reps: Optional[int]
    body_weight_kg: Optional[float]
    est_1rm_kg: Optional[float]
    is_pr: bool
    previous_best_1rm_kg: Optional[float] = None   # only set in the response to a new log
    notes: Optional[str]


# ---- analytics -------------------------------------------------------------
class ChurnOut(BaseModel):
    member_id: int
    score: int
    level: Literal["low", "medium", "high"]
    components: dict[str, float]
    reasons: list[str]
    features: dict[str, Any]


class OccupancyOut(BaseModel):
    occupancy: int
    capacity: int
    utilization_pct: float
    as_of: datetime


class HeatmapOut(BaseModel):
    start: date
    end: date
    days: list[str]
    hours: list[int]
    matrix: list[list[float]]
    days_observed: list[int]
    peak: Optional[dict[str, Any]]
    busiest: list[dict[str, Any]]


class MemberListItem(MemberOut):
    membership_id: Optional[int] = None
    membership_status: Optional[str] = None
    membership_end: Optional[date] = None
    plan_name: Optional[str] = None


class LatestMembership(MembershipOut):
    plan_name: str
    max_freeze_days: int


class MemberOverview(BaseModel):
    member: MemberOut
    membership: Optional[LatestMembership]
    invoices: list[InvoiceOut]


class ChurnRow(BaseModel):
    member_id: int
    full_name: str
    score: int
    level: Literal["low", "medium", "high"]
    reasons: list[str]
    components: dict[str, float]
    days_since_last_visit: Optional[int]
    days_remaining: Optional[int]


class PersonalBest(BaseModel):
    exercise: str
    weight_kg: float
    reps: int
    est_1rm_kg: float
    performed_at: datetime


class WorkoutHistory(BaseModel):
    workouts: list[WorkoutOut]
    personal_bests: list[PersonalBest]


class GatewayScriptIn(_In):
    transient_failures: int = Field(default=0, ge=0, le=20)
    decline: bool = False


# ---- auth ------------------------------------------------------------------
class LoginIn(_In):
    username: str = Field(min_length=1, max_length=40)
    password: str = Field(min_length=1, max_length=200)


class TokenOut(BaseModel):
    access_token: str
    token_type: Literal["bearer"]
    expires_in: int
    expires_at: datetime
    user: "MeOut"


class MeOut(BaseModel):
    user_id: int
    username: str
    role: Literal["owner", "trainer", "member"]
    member_id: Optional[int]
    member_name: Optional[str] = None
    session_expires_in: Optional[int] = None


class UserIn(_In):
    username: str = Field(min_length=3, max_length=40, pattern=r"^[A-Za-z0-9._-]+$")
    password: str = Field(min_length=8, max_length=200)
    role: Literal["owner", "trainer", "member"]
    member_id: Optional[int] = None


class UserOut(BaseModel):
    id: int
    username: str
    role: str
    member_id: Optional[int]
    active: bool
    created_at: datetime


class SearchResult(BaseModel):
    id: str
    kind: str                     # member | workout | audit
    title: str
    subtitle: str
    url: str                      # frontend route to open
    score: float
    matched: int                  # distinct query terms matched
    terms: list[str]              # index terms that matched, for highlighting


class SearchOut(BaseModel):
    query: str
    took_ms: float
    results: list[SearchResult]


TokenOut.model_rebuild()
