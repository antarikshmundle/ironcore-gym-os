"use client";

import { CheckCircle2, Copy, Fingerprint, KeyRound, Plus, Trash2, Unplug, Wifi, WifiOff, XCircle } from "lucide-react";
import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";

import { api, apiUrl, del, post } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { cx, timeAgo } from "@/lib/format";
import { usePoll } from "@/lib/hooks";
import { useRefreshOn } from "@/lib/live";
import type { DeviceRegistered, Enrollment, GateDecision, GateReason, Heartbeat, MemberListItem } from "@/lib/types";

import { useOccupancy } from "./Live";
import { MemberPicker } from "./MemberPicker";
import { Badge, Button, Card, Empty, ErrorNote, Field, Input, Select } from "./ui";

/**
 * A fingerprint terminal, simulated in the browser. It speaks the device
 * protocol, not the staff API:
 *
 *   POST /devices/heartbeat   every 10 s while this tab is open
 *   POST /checkin/biometric   on each tap: device id + secret, and the
 *                             finger's PIN or template hash
 *
 * Device calls carry no session cookie (credentials: "omit"), like real
 * hardware. Their 401 means "bad device secret", not "logged out", so they
 * bypass api(), which would treat a 401 as an expired session.
 *
 * Enrolling uses the staff API. A real reader keeps the minutiae template
 * and reports a SHA-256 identifier; here a "capture" is 32 random bytes,
 * kept in this browser so the same finger can be tapped later.
 */

const CONFIG_KEY = "ironcore.bio-terminal";
const TEMPLATES_KEY = "ironcore.bio-templates"; // enrollment id -> template hash (simulated sensor memory)
const HEARTBEAT_MS = 10_000;
const FINGERS = ["Right Thumb", "Right Index", "Right Middle", "Left Thumb", "Left Index", "Left Middle"];

interface TerminalConfig {
  device_id: number;
  secret: string;
  name: string;
}

type DeviceReply<T> = { ok: true; data: T } | { ok: false; status: number; detail: string };

async function deviceCall<T>(path: string, body: unknown): Promise<DeviceReply<T>> {
  try {
    const res = await fetch(`${apiUrl()}${path}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
      credentials: "omit", // a device has no user session
      cache: "no-store",
    });
    const data = await res.json().catch(() => null);
    if (res.ok) return { ok: true, data: data as T };
    const detail = typeof data?.detail === "string" ? data.detail : res.statusText || `HTTP ${res.status}`;
    return { ok: false, status: res.status, detail };
  } catch {
    return { ok: false, status: 0, detail: `Cannot reach the API at ${apiUrl()}` };
  }
}

function readJson<T>(key: string, fallback: T): T {
  try {
    const raw = window.localStorage.getItem(key);
    return raw ? (JSON.parse(raw) as T) : fallback;
  } catch {
    return fallback;
  }
}

const randomTemplateHash = () =>
  Array.from(crypto.getRandomValues(new Uint8Array(32)), (b) => b.toString(16).padStart(2, "0")).join("");

const REASONS: Record<GateReason, string> = {
  granted: "Gate open",
  duplicate_tap: "Double tap ignored: already admitted",
  device_disabled: "This terminal is disabled",
  device_not_biometric: "This device is not a fingerprint reader",
  unknown_fingerprint: "Fingerprint not recognised",
  no_membership: "No membership",
  membership_frozen: "Membership frozen",
  membership_expired: "Membership expired",
  membership_not_started: "Membership has not started yet",
};

type Finger = { kind: "enrolled"; enrollment: Enrollment } | { kind: "unknown" };
type Tap = { at: number; finger: string; decision: GateDecision } | { at: number; finger: string; error: string };

export function BiometricTerminal() {
  const [config, setConfig] = useState<TerminalConfig | null>(null);
  const [loaded, setLoaded] = useState(false);

  useEffect(() => {
    setConfig(readJson<TerminalConfig | null>(CONFIG_KEY, null));
    setLoaded(true);
  }, []);

  const save = (c: TerminalConfig | null) => {
    if (c) window.localStorage.setItem(CONFIG_KEY, JSON.stringify(c));
    else window.localStorage.removeItem(CONFIG_KEY);
    setConfig(c);
  };

  if (!loaded) return null;
  if (!config) return <TerminalSetup onReady={save} />;
  return <Terminal config={config} onForget={() => save(null)} />;
}

// --------------------------------------------------------------------------- #
// Setup: register this browser as a terminal (owner) or paste credentials
// --------------------------------------------------------------------------- #
function TerminalSetup({ onReady }: { onReady: (c: TerminalConfig) => void }) {
  const { user } = useAuth();
  const isOwner = user?.role === "owner";
  const [name, setName] = useState("Front Desk Simulator");
  const [deviceId, setDeviceId] = useState("");
  const [secret, setSecret] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const register = async (e: FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const r = await post<DeviceRegistered>("/devices/register", { name, branch: "Main", kind: "biometric" });
      onReady({ device_id: r.device.id, secret: r.secret, name: r.device.name });
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
    }
  };

  const connect = async (e: FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError(null);
    const id = Number(deviceId);
    const r = await deviceCall<Heartbeat>("/devices/heartbeat", { device_id: id, secret: secret.trim() });
    setBusy(false);
    if (r.ok) onReady({ device_id: id, secret: secret.trim(), name: `Device #${id}` });
    else setError(r.status === 401 ? "Unknown device or wrong secret." : r.detail);
  };

  return (
    <Card eyebrow="POST /devices/register · owner only" title="Set up a fingerprint terminal">
      <p className="max-w-xl text-sm text-zinc-400">
        This tab acts as the reader. It needs a device identity: a registered device id and the secret shown once at
        registration (the server keeps only its SHA-256).
      </p>
      <ErrorNote message={error} />
      <div className="mt-5 grid gap-6 lg:grid-cols-2">
        <form onSubmit={register} className="rounded-xl border border-line bg-raised/40 p-5">
          <p className="mb-3 flex items-center gap-2 text-sm font-semibold text-white">
            <Plus className="size-4 text-accent" /> Register this browser
          </p>
          <Field label="Terminal name">
            <Input value={name} onChange={(e) => setName(e.target.value)} maxLength={80} disabled={!isOwner} />
          </Field>
          <Button type="submit" className="mt-4 w-full" loading={busy} disabled={!isOwner || !name.trim()}>
            <Fingerprint className="size-4" /> Register terminal
          </Button>
          {!isOwner && <p className="mt-2 text-xs text-amber-400/80">Only the owner can register devices. Ask them for a device id and secret.</p>}
        </form>
        <form onSubmit={connect} className="rounded-xl border border-line bg-raised/40 p-5">
          <p className="mb-3 flex items-center gap-2 text-sm font-semibold text-white">
            <KeyRound className="size-4 text-accent" /> Use an existing device
          </p>
          <div className="grid grid-cols-[100px_1fr] gap-3">
            <Field label="Device id">
              <Input value={deviceId} onChange={(e) => setDeviceId(e.target.value.replace(/\D/g, ""))} inputMode="numeric" />
            </Field>
            <Field label="Secret">
              <Input value={secret} onChange={(e) => setSecret(e.target.value)} placeholder="dvs_…" className="font-mono" />
            </Field>
          </div>
          <Button type="submit" variant="outline" className="mt-4 w-full" loading={busy} disabled={!deviceId || !secret.trim()}>
            Connect
          </Button>
        </form>
      </div>
    </Card>
  );
}

// --------------------------------------------------------------------------- #
// The terminal
// --------------------------------------------------------------------------- #
function Terminal({ config, onForget }: { config: TerminalConfig; onForget: () => void }) {
  const [link, setLink] = useState<{ online: boolean; error: string | null; at: number | null }>({ online: false, error: null, at: null });
  const [showSecret, setShowSecret] = useState(false);

  // Heartbeats while this tab is open. Close the tab and the device turns
  // offline on the server by itself once the KV key's TTL runs out.
  useEffect(() => {
    let stopped = false;
    const beat = async () => {
      const r = await deviceCall<Heartbeat>("/devices/heartbeat", { device_id: config.device_id, secret: config.secret });
      if (stopped) return;
      setLink(r.ok ? { online: true, error: null, at: Date.now() } : { online: false, error: r.status === 401 ? "Device credentials rejected (401). Forget this terminal and set it up again." : r.detail, at: null });
    };
    void beat();
    const id = window.setInterval(beat, HEARTBEAT_MS);
    return () => {
      stopped = true;
      window.clearInterval(id);
    };
  }, [config.device_id, config.secret]);

  const enrollments = usePoll(() => api<Enrollment[]>("/biometric/enrollments"), null);
  useRefreshOn(["audit"], enrollments.refresh, { filter: (e) => String((e.data as { action?: string }).action).startsWith("biometric.") });

  return (
    <div className="grid gap-5 xl:grid-cols-[1fr_400px]">
      <Card
        eyebrow={`POST /checkin/biometric · device #${config.device_id}`}
        title={config.name}
        action={
          <div className="flex items-center gap-2">
            {link.online ? (
              <Badge tone="accent">
                <Wifi className="size-3" /> online
              </Badge>
            ) : (
              <Badge tone="red">
                <WifiOff className="size-3" /> offline
              </Badge>
            )}
            <Button variant="ghost" size="sm" onClick={() => setShowSecret((s) => !s)} title="Device credentials">
              <KeyRound className="size-3.5" />
            </Button>
            <Button variant="ghost" size="sm" onClick={onForget} title="Forget this terminal (the device stays registered)">
              <Unplug className="size-3.5" />
            </Button>
          </div>
        }
      >
        <ErrorNote message={link.error} />
        {showSecret && <Credentials config={config} />}
        <Reader config={config} enrollments={enrollments.data ?? []} />
        <p className="mt-3 text-xs text-zinc-600">
          Heartbeat every {HEARTBEAT_MS / 1000} s{link.at ? ` · last ${timeAgo(link.at)}` : ""}. Close this tab and /system shows the terminal going offline when its TTL runs out.
        </p>
      </Card>

      <Enroll enrollments={enrollments.data ?? []} error={enrollments.error} onChange={enrollments.refresh} />
    </div>
  );
}

function Credentials({ config }: { config: TerminalConfig }) {
  return (
    <div className="mb-4 flex flex-wrap items-center gap-2 rounded-lg border border-line bg-raised/60 px-3 py-2 font-mono text-xs text-zinc-400">
      <span>device_id={config.device_id}</span>
      <span className="truncate">secret={config.secret}</span>
      <Button variant="ghost" size="sm" className="ml-auto" onClick={() => void navigator.clipboard?.writeText(config.secret)}>
        <Copy className="size-3.5" /> Copy
      </Button>
    </div>
  );
}

function Reader({ config, enrollments }: { config: TerminalConfig; enrollments: Enrollment[] }) {
  const [finger, setFinger] = useState<Finger | null>(null);
  const [scanning, setScanning] = useState(false);
  const [taps, setTaps] = useState<Tap[]>([]);
  const occupancy = useOccupancy();
  const latest = taps[0];

  // Keep the selection valid as enrollments come and go.
  useEffect(() => {
    if (finger?.kind === "enrolled" && !enrollments.some((e) => e.id === finger.enrollment.id)) setFinger(null);
    if (!finger && enrollments.length) setFinger({ kind: "enrolled", enrollment: enrollments[0] });
  }, [enrollments, finger]);

  const tap = useCallback(async () => {
    if (!finger || scanning) return;
    setScanning(true);
    const templates = readJson<Record<string, string>>(TEMPLATES_KEY, {});
    let label: string;
    let ident: { device_user_pin?: string; template_hash?: string };
    if (finger.kind === "unknown") {
      label = "Unknown finger";
      ident = { template_hash: randomTemplateHash() };
    } else {
      const e = finger.enrollment;
      label = `${e.member_name} · ${e.finger_label}`;
      // A template captured in this browser goes as its hash; otherwise the
      // reader reports the matched user's PIN, as access controllers do.
      const t = templates[String(e.id)];
      ident = t ? { template_hash: t } : { device_user_pin: e.device_user_pin };
    }
    const started = Date.now();
    const r = await deviceCall<GateDecision>("/checkin/biometric", { device_id: config.device_id, secret: config.secret, ...ident });
    await new Promise((res) => window.setTimeout(res, Math.max(0, 550 - (Date.now() - started)))); // let the sweep animation play
    setTaps((h) => [(r.ok ? { at: Date.now(), finger: label, decision: r.data } : { at: Date.now(), finger: label, error: `${r.status}: ${r.detail}` }), ...h].slice(0, 8));
    setScanning(false);
  }, [finger, scanning, config.device_id, config.secret]);

  return (
    <>
      <div className="grid gap-5 md:grid-cols-[220px_1fr]">
        {/* The sensor */}
        <div className="flex flex-col items-center">
          <button
            type="button"
            onClick={() => void tap()}
            disabled={!finger || scanning}
            className={cx(
              "group relative grid size-48 place-items-center rounded-full border-4 bg-[#1f2f22]/60 transition-all",
              "focus-visible:outline-none focus-visible:ring-4 focus-visible:ring-accent/40 disabled:cursor-not-allowed",
              scanning ? "border-accent shadow-[0_0_40px_-4px] shadow-accent/60" : "border-accent/50 hover:border-accent hover:shadow-[0_0_30px_-6px] hover:shadow-accent/50",
            )}
            aria-label="Tap to scan fingerprint"
          >
            <Fingerprint className={cx("size-24 transition-colors", scanning ? "text-accent" : "text-accent/70 group-hover:text-accent")} strokeWidth={1.25} />
            {scanning && (
              <span className="pointer-events-none absolute inset-3 overflow-hidden rounded-full">
                <span className="absolute inset-x-0 h-1/3 animate-scan-sweep bg-gradient-to-b from-transparent via-accent/35 to-transparent" />
              </span>
            )}
          </button>
          <p className="mt-3 text-[11px] font-semibold uppercase tracking-[0.16em] text-zinc-500">{scanning ? "Reading…" : "Tap to scan"}</p>
        </div>

        {/* The finger on the pad */}
        <div>
          <p className="mb-2 text-[11px] font-semibold uppercase tracking-[0.14em] text-zinc-500">Finger on the sensor</p>
          <div className="flex max-h-[176px] flex-wrap gap-1.5 overflow-y-auto">
            {enrollments.map((e) => {
              const active = finger?.kind === "enrolled" && finger.enrollment.id === e.id;
              return (
                <button
                  key={e.id}
                  type="button"
                  onClick={() => setFinger({ kind: "enrolled", enrollment: e })}
                  className={cx(
                    "rounded-lg border px-2.5 py-1.5 text-left text-xs transition-colors",
                    active ? "border-accent bg-accent/10 text-white" : "border-line bg-raised/50 text-zinc-300 hover:border-zinc-600",
                  )}
                >
                  <span className="font-semibold">{e.member_name}</span>
                  <span className="text-zinc-500"> · {e.finger_label} · PIN {e.device_user_pin}</span>
                </button>
              );
            })}
            <button
              type="button"
              onClick={() => setFinger({ kind: "unknown" })}
              className={cx(
                "rounded-lg border border-dashed px-2.5 py-1.5 text-xs transition-colors",
                finger?.kind === "unknown" ? "border-red-500 bg-red-500/10 text-red-200" : "border-zinc-700 text-zinc-400 hover:border-zinc-500",
              )}
            >
              Unknown finger
            </button>
          </div>
          {!enrollments.length && <p className="mt-2 text-xs text-zinc-500">No fingers enrolled yet: enroll one on the right.</p>}
        </div>
      </div>

      {/* The result, readable from across the desk */}
      <div className="mt-5 grid gap-4 md:grid-cols-[1fr_160px]" aria-live="polite">
        {!latest ? (
          <div className="grid h-40 place-items-center rounded-xl border border-dashed border-line text-sm text-zinc-600">Waiting for a finger…</div>
        ) : "error" in latest ? (
          <div key={latest.at} className="animate-pop rounded-xl border border-red-500/50 bg-red-500/10 p-6">
            <p className="font-display text-4xl tracking-wide text-red-500">Device error</p>
            <p className="mt-1 text-sm text-red-200/90">{latest.error}</p>
          </div>
        ) : (
          <Decision key={latest.at} tap={latest} />
        )}
        <div className="rounded-xl border border-line bg-raised/40 p-4 text-center">
          <p className="text-[10px] font-semibold uppercase tracking-[0.14em] text-zinc-500">On the floor</p>
          <p key={occupancy.data?.occupancy} className="tabular mt-2 animate-pop font-display text-6xl leading-none text-white">
            {occupancy.data?.occupancy ?? "–"}
          </p>
          <p className="mt-1 text-[10px] text-zinc-600">live via SSE</p>
        </div>
      </div>

      {taps.length > 1 && (
        <ul className="mt-4 space-y-1.5">
          {taps.slice(1).map((t) => {
            const ok = !("error" in t) && t.decision.allow;
            return (
              <li key={t.at} className="flex items-center gap-3 rounded-lg bg-raised/50 px-3 py-2 text-xs">
                {ok ? <CheckCircle2 className="size-4 text-accent" /> : <XCircle className="size-4 text-red-500" />}
                <span className={cx("font-medium", ok ? "text-zinc-200" : "text-red-300")}>{t.finger}</span>
                <span className="truncate font-mono text-zinc-600">{"error" in t ? t.error : t.decision.reason}</span>
                <span className="ml-auto shrink-0 text-zinc-600">{timeAgo(t.at)}</span>
              </li>
            );
          })}
        </ul>
      )}
    </>
  );
}

/** ACCESS GRANTED with the gate's open time draining, or DENIED with the reason. */
function Decision({ tap }: { tap: { at: number; finger: string; decision: GateDecision } }) {
  const d = tap.decision;
  const [open, setOpen] = useState(d.allow && d.gate_open_ms > 0);
  const bar = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!d.allow || d.gate_open_ms <= 0) return;
    // Two frames so the transition starts from full width.
    const raf = requestAnimationFrame(() => requestAnimationFrame(() => bar.current && (bar.current.style.width = "0%")));
    const t = window.setTimeout(() => setOpen(false), d.gate_open_ms);
    return () => {
      cancelAnimationFrame(raf);
      window.clearTimeout(t);
    };
  }, [d.allow, d.gate_open_ms]);

  if (!d.allow) {
    return (
      <div className="animate-pop rounded-xl border border-red-500/50 bg-red-500/10 p-6">
        <div className="flex items-center gap-4">
          <XCircle className="size-14 shrink-0 text-red-500" strokeWidth={2.5} />
          <div className="min-w-0">
            <p className="font-display text-5xl leading-none tracking-wide text-red-500">Denied</p>
            <p className="mt-1 text-sm text-red-200/90">
              {REASONS[d.reason] ?? d.reason}
              {d.member_name ? ` · ${d.member_name}` : ""}
            </p>
          </div>
        </div>
      </div>
    );
  }

  const seconds = Math.round(d.gate_open_ms / 1000);
  return (
    <div className={cx("animate-pop rounded-xl border p-6", d.deduplicated ? "border-sky-500/40 bg-sky-500/10" : "border-accent/40 bg-accent/10")}>
      <div className="flex items-center gap-4">
        <CheckCircle2 className={cx("size-14 shrink-0", d.deduplicated ? "text-sky-400" : "text-accent")} strokeWidth={2.5} />
        <div className="min-w-0">
          <p className={cx("font-display text-5xl leading-none tracking-wide", d.deduplicated ? "text-sky-400" : "text-accent")}>
            Access granted
          </p>
          <p className="mt-1 truncate text-xl font-semibold text-white">{d.member_name}</p>
          <p className="mt-0.5 text-xs text-zinc-400">
            {d.deduplicated ? REASONS.duplicate_tap : `Gate open ${seconds}s · check-in #${d.check_in_id}`}
          </p>
        </div>
      </div>
      {d.gate_open_ms > 0 && (
        <div className="mt-4">
          <div className="h-1.5 overflow-hidden rounded-full bg-zinc-800">
            <div
              ref={bar}
              className={cx("h-full rounded-full", d.deduplicated ? "bg-sky-400" : "bg-accent")}
              style={{ width: "100%", transition: `width ${d.gate_open_ms}ms linear` }}
            />
          </div>
          <p className="mt-1.5 text-[10px] font-semibold uppercase tracking-[0.14em] text-zinc-500">{open ? "Gate open" : "Gate closed"}</p>
        </div>
      )}
    </div>
  );
}

// --------------------------------------------------------------------------- #
// Enrollment (staff API)
// --------------------------------------------------------------------------- #
function Enroll({ enrollments, error, onChange }: { enrollments: Enrollment[]; error: string | null; onChange: () => unknown }) {
  const [member, setMember] = useState<MemberListItem | null>(null);
  const [label, setLabel] = useState(FINGERS[0]);
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<string | null>(null);

  const enroll = async (e: FormEvent) => {
    e.preventDefault();
    if (!member) return;
    setBusy(true);
    setFailure(null);
    const template_hash = randomTemplateHash(); // the sensor's capture, as its SHA-256 identifier
    try {
      const row = await post<Enrollment>("/biometric/enrollments", { member_id: member.id, finger_label: label, template_hash });
      const templates = readJson<Record<string, string>>(TEMPLATES_KEY, {});
      window.localStorage.setItem(TEMPLATES_KEY, JSON.stringify({ ...templates, [row.id]: template_hash }));
      await onChange();
    } catch (err) {
      setFailure((err as Error).message);
    } finally {
      setBusy(false);
    }
  };

  const remove = async (id: number) => {
    try {
      await del(`/biometric/enrollments/${id}`);
      await onChange();
    } catch (err) {
      setFailure((err as Error).message);
    }
  };

  return (
    <Card eyebrow="POST /biometric/enrollments" title="Enroll a finger">
      <form onSubmit={enroll} className="space-y-3">
        <MemberPicker value={member} onChange={setMember} placeholder="Pick a member…" />
        <Field label="Finger">
          <Select value={label} onChange={(e) => setLabel(e.target.value)}>
            {FINGERS.map((f) => (
              <option key={f}>{f}</option>
            ))}
          </Select>
        </Field>
        <Button type="submit" className="w-full" loading={busy} disabled={!member}>
          <Fingerprint className="size-4" /> Capture &amp; enroll
        </Button>
        <p className="text-xs text-zinc-600">Stored as a SHA-256 template identifier, digested again server-side. No fingerprint image ever leaves the reader.</p>
      </form>
      <ErrorNote message={failure ?? error} />
      <div className="mt-5 border-t border-line pt-4">
        <p className="mb-2 text-[11px] font-semibold uppercase tracking-[0.14em] text-zinc-500">Enrolled ({enrollments.length})</p>
        {enrollments.length ? (
          <ul className="max-h-[260px] space-y-1 overflow-y-auto">
            {enrollments.map((e) => (
              <li key={e.id} className="group flex items-center gap-2 rounded-lg px-2 py-1.5 text-xs hover:bg-raised/60">
                <Fingerprint className="size-3.5 shrink-0 text-accent/70" />
                <span className="truncate font-medium text-zinc-200">{e.member_name}</span>
                <span className="truncate text-zinc-500">{e.finger_label}</span>
                <span className="ml-auto shrink-0 font-mono text-zinc-600">PIN {e.device_user_pin}</span>
                <button type="button" onClick={() => void remove(e.id)} className="shrink-0 text-zinc-600 opacity-0 transition-opacity hover:text-red-400 group-hover:opacity-100" title="Remove enrollment">
                  <Trash2 className="size-3.5" />
                </button>
              </li>
            ))}
          </ul>
        ) : (
          <Empty title="No fingers enrolled" />
        )}
      </div>
    </Card>
  );
}
