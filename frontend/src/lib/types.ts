/** Mirrors backend/api/schemas.py. */

export type Role = "owner" | "trainer" | "member";
export type RiskLevel = "low" | "medium" | "high";

export interface Me {
  user_id: number;
  username: string;
  role: Role;
  member_id: number | null;
  member_name: string | null;
  session_expires_in: number | null;
}

export interface TokenResponse {
  access_token: string;
  token_type: "bearer";
  expires_in: number;
  expires_at: string;
  user: Me;
}

export interface Member {
  id: number;
  full_name: string;
  email: string;
  phone: string | null;
  joined_on: string;
  status: string;
  created_at: string;
}

export interface MemberListItem extends Member {
  membership_id: number | null;
  membership_status: string | null;
  membership_end: string | null;
  plan_name: string | null;
}

export interface Plan {
  id: number;
  name: string;
  price_cents: number;
  duration_days: number;
  max_freeze_days: number;
  active: boolean;
}

export interface Membership {
  id: number;
  member_id: number;
  plan_id: number;
  start_date: string;
  end_date: string;
  status: "active" | "frozen" | "expired" | "cancelled";
  frozen_until: string | null;
  freeze_days_used: number;
}

export interface LatestMembership extends Membership {
  plan_name: string;
  max_freeze_days: number;
}

export interface Invoice {
  id: number;
  member_id: number;
  membership_id: number | null;
  amount_cents: number;
  currency: string;
  status: "pending" | "paid" | "failed" | "void";
  due_date: string;
  paid_at: string | null;
  attempts: number;
  failure_reason: string | null;
}

export interface MemberOverview {
  member: Member;
  membership: LatestMembership | null;
  invoices: Invoice[];
}

export interface QRToken {
  token: string;
  qr_payload: string;
  expires_in: number;
  expires_at: string;
}

export interface ScanResult {
  check_in_id: number;
  member_id: number;
  member_name: string;
  checked_in_at: string;
  occupancy: number;
  method?: CheckInMethod;
}

export interface Occupancy {
  occupancy: number;
  capacity: number;
  utilization_pct: number;
  as_of: string;
}

export interface Heatmap {
  start: string;
  end: string;
  days: string[];
  hours: number[];
  matrix: number[][];
  days_observed: number[];
  peak: { day: string; hour: number; avg_occupancy: number } | null;
  busiest: { day: string; hour: number; avg_occupancy: number }[];
}

export interface ChurnRow {
  member_id: number;
  full_name: string;
  score: number;
  level: RiskLevel;
  reasons: string[];
  components: Record<string, number>;
  days_since_last_visit: number | null;
  days_remaining: number | null;
}

export interface Workout {
  id: number;
  member_id: number;
  performed_at: string;
  kind: "lift" | "bodyweight";
  exercise: string | null;
  weight_kg: number | null;
  reps: number | null;
  body_weight_kg: number | null;
  est_1rm_kg: number | null;
  is_pr: boolean;
  previous_best_1rm_kg?: number | null;
  notes: string | null;
}

export interface PersonalBest {
  exercise: string;
  weight_kg: number;
  reps: number;
  est_1rm_kg: number;
  performed_at: string;
}

export interface WorkoutHistory {
  workouts: Workout[];
  personal_bests: PersonalBest[];
}

export interface Notification {
  id: number;
  member_id: number;
  kind: string;
  dedupe_key: string;
  payload: { title?: string; body?: string; [k: string]: unknown };
  created_at: string;
}

export interface Subscription {
  group: string;
  topic: string;
  committed: number;
  lag: number;
  delivered: number;
  failures: number;
  retries: number;
  dead_lettered: number;
  last_error: string | null;
}

export interface BrokerStatus {
  subscriptions: Subscription[];
  topics: Record<string, number>;
}

export interface KvStatus {
  keys: number;
  by_prefix: Record<string, number>;
  wal_bytes: number;
  stats: Record<string, number>;
  /** embedded: KVStore inside the API process; remote: a kv_server daemon (IRONCORE_KV_URL) */
  mode: "embedded" | "remote";
  url: string | null;
}

/** Payloads of the /events/stream event types (see backend/api/live.py). */
export interface LiveHello {
  boot: string;
  resync: boolean;
  role: Role;
  member_id: number | null;
  occupancy: Occupancy;
  heartbeat_seconds: number;
}

export interface LivePresence {
  member_id: number;
  member_name: string;
  check_in_id: number;
  at: string;
  method?: CheckInMethod | null;
  device_id?: number | null;
}

// ---- hardware (Phase 6) ----------------------------------------------------
export type CheckInMethod = "qr" | "manual" | "biometric";
export type DeviceKind = "biometric" | "qr_kiosk" | "turnstile";

export interface Device {
  id: number;
  name: string;
  branch: string;
  kind: DeviceKind;
  status: "active" | "disabled";
  online: boolean;
  last_heartbeat_at: string | null;
  offline_in_seconds: number | null;
  scans_total: number;
  scans_denied: number;
  last_scan_at: string | null;
  created_at: string;
}

export interface DeviceRegistered {
  device: Device;
  secret: string;
}

export interface Heartbeat {
  device_id: number;
  online: boolean;
  status: string;
  ttl_seconds: number;
  server_time: string;
}

export type GateReason =
  | "granted"
  | "duplicate_tap"
  | "device_disabled"
  | "device_not_biometric"
  | "unknown_fingerprint"
  | "no_membership"
  | "membership_frozen"
  | "membership_expired"
  | "membership_not_started";

export interface GateDecision {
  allow: boolean;
  gate_open_ms: number;
  reason: GateReason;
  member_id: number | null;
  member_name: string | null;
  check_in_id: number | null;
  occupancy: number | null;
  deduplicated: boolean;
}

export interface Enrollment {
  id: number;
  member_id: number;
  member_name: string;
  device_user_pin: string;
  finger_label: string;
  created_at: string;
}

/** SSE `device` event: a device came online or missed its heartbeats. */
export interface LiveDevice {
  device_id: number;
  name: string;
  branch: string;
  kind: DeviceKind;
  online: boolean;
  last_heartbeat_at: string | null;
  at: string;
}

export interface LiveBilling {
  invoice_id: number;
  member_id: number;
  state: "retrying" | "settled" | "dead_lettered";
  attempt: number;
  retry_in: number | null;
  error: string | null;
  at: string;
}

export interface LiveStats {
  broker: BrokerStatus;
  kv: KvStatus;
}

export interface AuditEntry {
  id: number;
  event_id: string;
  action: string;
  member_id: number | null;
  details: Record<string, unknown>;
  created_at: string;
}

export interface DeadLetter {
  topic: string;
  offset: number;
  timestamp_ms: number;
  key: string | null;
  value: Record<string, unknown>;
  headers: Record<string, unknown>;
}

/** GET /search (backend/api/search.py over engine/search_engine.py). */
export interface SearchResult {
  id: string;
  kind: "member" | "workout" | "audit";
  title: string;
  subtitle: string;
  url: string;
  score: number;
  matched: number;
  terms: string[];
}

export interface SearchResponse {
  query: string;
  took_ms: number;
  results: SearchResult[];
}
