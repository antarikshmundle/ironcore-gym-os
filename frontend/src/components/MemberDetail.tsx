"use client";

import { AlertOctagon, CalendarPlus, CheckCircle2, CircleDashed, KeyRound, Snowflake, Zap } from "lucide-react";
import Link from "next/link";
import { useEffect, useRef, useState } from "react";

import { api, ApiError, post } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { cx, daysUntil, inr, riskColor, shortDate, timeAgo } from "@/lib/format";
import { useAction, usePoll } from "@/lib/hooks";
import { useFallbackInterval, useLive, useLiveEvent, useRefreshOn } from "@/lib/live";
import type { BrokerStatus, DeadLetter, Invoice, LiveBilling, MemberOverview, Plan } from "@/lib/types";

import { Badge, Button, Card, ErrorNote, Field, Input, Select, Spinner, Stat, statusTone } from "./ui";

interface Churn {
  score: number;
  level: "low" | "medium" | "high";
  reasons: string[];
}

export function MemberDetail({ memberId, onChanged }: { memberId: number; onChanged: () => void }) {
  const [watching, setWatching] = useState<number | null>(null); // the invoice id being simulated
  // Billing outcomes for this member arrive as live events; poll only if the stream is down.
  const overview = usePoll(() => api<MemberOverview>(`/members/${memberId}/overview`), useFallbackInterval(watching ? 1000 : 20_000), memberId);
  const churn = usePoll(() => api<Churn>(`/members/${memberId}/churn`), 60_000);
  useRefreshOn(["billing"], overview.refresh, { filter: (e) => (e.data as LiveBilling).member_id === memberId, ms: 150 });
  const refreshAll = () => {
    void overview.refresh();
    void churn.refresh();
    onChanged();
  };

  if (overview.loading && !overview.data) return <Spinner label="Loading member…" />;
  if (!overview.data) return <ErrorNote message={overview.error ?? "Member not found"} />;
  const { member, membership, invoices } = overview.data;
  const current = membership && (membership.status === "active" || membership.status === "frozen") ? membership : null;

  return (
    <div className="space-y-5">
      <Card>
        <div className="flex flex-wrap items-start justify-between gap-4">
          <div>
            <p className="text-[11px] font-semibold uppercase tracking-[0.14em] text-zinc-500">Member #{member.id}</p>
            <h2 className="font-display text-5xl leading-none tracking-wide text-white">{member.full_name}</h2>
            <p className="mt-1 text-sm text-zinc-500">
              {member.email} · joined {shortDate(member.joined_on)}
            </p>
            <Link href={`/workouts?member=${member.id}`} className="mt-2 inline-block text-xs font-semibold text-accent hover:underline">
              Workouts & PRs →
            </Link>
          </div>
          {churn.data && (
            <div className="text-right">
              <p className="text-[11px] font-semibold uppercase tracking-[0.14em] text-zinc-500">Churn risk</p>
              <p className={cx("tabular font-display text-6xl leading-none", riskColor[churn.data.level])}>{churn.data.score}</p>
              <p className="mt-1 max-w-[16rem] text-xs text-zinc-500">{churn.data.reasons[0] ?? "Attending normally"}</p>
            </div>
          )}
        </div>
      </Card>

      <div className="grid gap-5 xl:grid-cols-2">
        <MembershipCard overview={overview.data} current={current} onChanged={refreshAll} />
        <LoginCard memberId={member.id} />
      </div>

      <Card title="Invoices" eyebrow="billing" padded={false}>
        {invoices.length === 0 ? (
          <p className="p-5 text-sm text-zinc-500">No invoices yet.</p>
        ) : (
          <table className="w-full text-sm">
            <thead>
              <tr className="border-b border-line text-left text-[11px] uppercase tracking-[0.12em] text-zinc-500">
                <th className="px-5 py-2.5 font-semibold">#</th>
                <th className="px-3 py-2.5 font-semibold">Amount</th>
                <th className="px-3 py-2.5 font-semibold">Status</th>
                <th className="px-3 py-2.5 font-semibold">Attempts</th>
                <th className="px-5 py-2.5 text-right font-semibold" />
              </tr>
            </thead>
            <tbody>
              {invoices.map((inv) => (
                <tr key={inv.id} className="border-b border-line/50 last:border-0">
                  <td className="px-5 py-3 font-mono text-xs text-zinc-500">INV-{inv.id}</td>
                  <td className="tabular px-3 py-3 text-white">{inr(inv.amount_cents)}</td>
                  <td className="px-3 py-3">
                    <Badge tone={statusTone(inv.status)}>{inv.status}</Badge>
                    {inv.failure_reason && <p className="mt-1 text-xs text-zinc-500">{inv.failure_reason}</p>}
                  </td>
                  <td className="tabular px-3 py-3 text-zinc-400">{inv.attempts}</td>
                  <td className="px-5 py-3 text-right">
                    {inv.status !== "paid" && inv.status !== "void" && watching !== inv.id && (
                      <Button variant="danger" size="sm" onClick={() => setWatching(inv.id)}>
                        <Zap className="size-3.5" /> Simulate failure
                      </Button>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </Card>

      {watching && (
        <BillingSimulator
          invoice={invoices.find((i) => i.id === watching) ?? null}
          onClose={() => {
            setWatching(null);
            refreshAll();
          }}
        />
      )}
    </div>
  );
}

function MembershipCard({ overview, current, onChanged }: {
  overview: MemberOverview;
  current: MemberOverview["membership"];
  onChanged: () => void;
}) {
  const ms = overview.membership;
  const plans = usePoll(() => api<Plan[]>("/plans"), null);
  const [planId, setPlanId] = useState("");
  const [days, setDays] = useState("7");
  const assign = useAction(async () => {
    await post("/memberships", { member_id: overview.member.id, plan_id: Number(planId || plans.data?.[0]?.id) });
    onChanged();
  });
  const freeze = useAction(async () => {
    await post(`/memberships/${current!.id}/freeze`, { days: Number(days) });
    onChanged();
  });

  return (
    <Card title={ms ? ms.plan_name : "No membership"} eyebrow="Membership" action={ms && <Badge tone={statusTone(ms.status)}>{ms.status}</Badge>}>
      {ms && (
        <div className="mb-5 grid grid-cols-3 gap-4">
          <Stat label="Ends" value={shortDate(ms.end_date)} sub={current ? `${Math.max(0, daysUntil(ms.end_date))} days left` : undefined} />
          <Stat label="Started" value={shortDate(ms.start_date)} />
          <Stat label="Freeze" value={`${ms.freeze_days_used}/${ms.max_freeze_days}`} sub="days used" />
        </div>
      )}
      {current?.status === "frozen" && (
        <p className="mb-4 flex items-center gap-2 text-sm text-sky-300">
          <Snowflake className="size-4" /> Frozen until {shortDate(current.frozen_until)}; the end date moved out to match.
        </p>
      )}
      {current?.status === "active" && (
        <form
          className="flex items-end gap-2"
          onSubmit={(e) => {
            e.preventDefault();
            void freeze.run();
          }}
        >
          <Field label="Freeze for (days)" className="flex-1">
            <Input type="number" min={1} max={365} value={days} onChange={(e) => setDays(e.target.value)} />
          </Field>
          <Button type="submit" variant="outline" loading={freeze.busy}>
            <Snowflake className="size-4" /> Freeze
          </Button>
        </form>
      )}
      {!current && (
        <form
          className="flex items-end gap-2"
          onSubmit={(e) => {
            e.preventDefault();
            void assign.run();
          }}
        >
          <Field label="Assign plan" className="flex-1">
            <Select value={planId || String(plans.data?.[0]?.id ?? "")} onChange={(e) => setPlanId(e.target.value)}>
              {plans.data?.map((p) => (
                <option key={p.id} value={p.id}>
                  {p.name} · {inr(p.price_cents)}
                </option>
              ))}
            </Select>
          </Field>
          <Button type="submit" loading={assign.busy} disabled={!plans.data?.length}>
            <CalendarPlus className="size-4" /> Enrol
          </Button>
        </form>
      )}
      <div className="mt-3 space-y-2">
        <ErrorNote message={freeze.error} />
        <ErrorNote message={assign.error} />
      </div>
    </Card>
  );
}

function LoginCard({ memberId }: { memberId: number }) {
  const { user } = useAuth();
  const isOwner = user?.role === "owner";
  const users = usePoll(() => (isOwner ? api<{ username: string; member_id: number | null }[]>("/auth/users") : Promise.resolve([])), null);
  const [form, setForm] = useState({ username: "", password: "" });
  const create = useAction(async () => {
    await post("/auth/users", { ...form, role: "member", member_id: memberId });
    await users.refresh();
  });
  const existing = users.data?.find((u) => u.member_id === memberId);

  return (
    <Card title="App login" eyebrow="auth · scrypt + KV sessions">
      {!isOwner ? (
        <p className="text-sm text-zinc-500">Only the owner can create member logins.</p>
      ) : existing ? (
        <p className="flex items-center gap-2 text-sm text-zinc-300">
          <KeyRound className="size-4 text-accent" /> Signs in as <span className="font-mono text-white">{existing.username}</span>
        </p>
      ) : (
        <form
          className="space-y-2"
          onSubmit={(e) => {
            e.preventDefault();
            void create.run();
          }}
        >
          <div className="grid grid-cols-2 gap-2">
            <Input placeholder="username" value={form.username} onChange={(e) => setForm({ ...form, username: e.target.value })} required />
            <Input placeholder="password (8+)" type="password" minLength={8} value={form.password} onChange={(e) => setForm({ ...form, password: e.target.value })} required />
          </div>
          <ErrorNote message={create.error} />
          <Button type="submit" variant="outline" size="sm" loading={create.busy}>
            <KeyRound className="size-3.5" /> Create login
          </Button>
        </form>
      )}
    </Card>
  );
}

// ---------------------------------------------------------------------------
// Live payment-failure simulator
// ---------------------------------------------------------------------------
const SCENARIOS = [
  { id: "recover", label: "Recovers on retry", hint: "Gateway times out twice, then the charge succeeds.", body: { transient_failures: 2, decline: false } },
  { id: "exhaust", label: "Bank down → DLQ", hint: "Every retry fails; after 1 + 4 attempts it lands in the DLQ.", body: { transient_failures: 10, decline: false } },
  { id: "decline", label: "Card stolen → DLQ", hint: "A permanent decline skips retries and goes straight to the DLQ.", body: { transient_failures: 0, decline: true } },
] as const;

interface TimelineEntry {
  at: number;
  text: string;
  tone: "red" | "accent" | "zinc" | "amber";
}

function BillingSimulator({ invoice, onClose }: { invoice: Invoice | null; onClose: () => void }) {
  const [scenario, setScenario] = useState<(typeof SCENARIOS)[number]["id"]>("recover");
  const [started, setStarted] = useState(false);
  const [timeline, setTimeline] = useState<TimelineEntry[]>([]);
  const prev = useRef<Invoice | null>(null);
  const push = (text: string, tone: TimelineEntry["tone"]) => setTimeline((t) => [...t, { at: Date.now(), text, tone }]);

  const live = useLive();
  const isLive = live.status === "live";
  const brokerRest = usePoll(() => api<BrokerStatus>("/admin/broker"), started && !isLive ? 1000 : null, started);
  const dlq = usePoll(() => api<DeadLetter[]>("/admin/dlq?limit=50"), started && !isLive ? 1500 : null, started);
  const billing = (live.stats?.broker ?? brokerRest.data)?.subscriptions.find((s) => s.group === "billing");
  const [deadLettered, setDeadLettered] = useState(false);
  // Set before the webhook is sent: the first attempt's event can beat the HTTP response.
  const tracking = useRef<number | null>(null);
  const polledDead = dlq.data?.find((d) => d.topic === "payment.failed.dlq" && d.value.invoice_id === invoice?.id && d.timestamp_ms > (timeline[0]?.at ?? 0) - 5000);
  const dead = deadLettered || !!polledDead;

  // Live: each handler outcome for this invoice, straight from the broker.
  useLiveEvent<LiveBilling>("billing", ({ data: b }) => {
    if (tracking.current === null || b.invoice_id !== tracking.current) return;
    const err = b.error?.replace(/^\w+\('?|'?\)$/g, "") || "failed";
    if (b.state === "retrying") push(`Attempt ${b.attempt}: ${err} → backing off ${b.retry_in?.toFixed(1)} s`, "amber");
    else if (b.state === "settled") push(`Attempt ${b.attempt}: charge succeeded → invoice PAID, offset committed`, "accent");
    else {
      setDeadLettered(true);
      push(`Attempt ${b.attempt}: ${err} → gave up, moved to payment.failed.dlq`, "red");
    }
  });

  const run = useAction(async () => {
    if (!invoice) return;
    const sc = SCENARIOS.find((s) => s.id === scenario)!;
    try {
      await post(`/dev/gateway/${invoice.id}`, sc.body);
    } catch (err) {
      // The scripted gateway only exists when the API runs with IRONCORE_DEMO_MODE=1.
      if (err instanceof ApiError && err.status === 404)
        throw new ApiError(404, "The payment simulator needs demo mode: restart the API with IRONCORE_DEMO_MODE=1.");
      throw err;
    }
    setTimeline([]);
    setDeadLettered(false);
    prev.current = invoice;
    push(`Webhook: payment failed for INV-${invoice.id} → event published to payment.failed`, "red");
    tracking.current = invoice.id;
    try {
      await post(`/invoices/${invoice.id}/payment-failed`, { reason: "card authorisation failed" });
    } catch (err) {
      tracking.current = null;
      throw err;
    }
    setStarted(true);
  });

  // Fallback without the stream: turn changes in the polled invoice row into timeline entries
  useEffect(() => {
    if (isLive || !started || !invoice || !prev.current) return;
    const before = prev.current;
    if (invoice.attempts > before.attempts) {
      if (invoice.status === "paid") push(`Attempt ${invoice.attempts}: charge succeeded`, "accent");
      else push(`Attempt ${invoice.attempts}: ${invoice.failure_reason ?? "failed"}`, "amber");
    }
    if (invoice.status !== before.status && invoice.status === "paid") push("Invoice PAID, offset committed, audit event published", "accent");
    prev.current = invoice;
  }, [invoice, started, isLive]);

  useEffect(() => {
    if (polledDead && !isLive)
      push(`Gave up after ${String(polledDead.headers["dlq.attempts"])} attempt(s): moved to payment.failed.dlq (${String(polledDead.headers["dlq.error_type"])})`, "red");
  }, [polledDead?.offset]);

  const finished = invoice?.status === "paid" || dead;

  return (
    <Card
      eyebrow="event_broker · billing consumer · retries + DLQ"
      title={`Payment failure · INV-${invoice?.id ?? "?"}`}
      action={
        <Button variant="ghost" size="sm" onClick={onClose}>
          Close
        </Button>
      }
    >
      {!started ? (
        <>
          <div className="grid gap-2 sm:grid-cols-3">
            {SCENARIOS.map((s) => (
              <button
                key={s.id}
                onClick={() => setScenario(s.id)}
                className={cx(
                  "rounded-lg border p-3 text-left transition-colors",
                  scenario === s.id ? "border-accent bg-accent/5" : "border-line hover:border-zinc-600",
                )}
              >
                <p className="text-sm font-semibold text-white">{s.label}</p>
                <p className="mt-1 text-xs text-zinc-500">{s.hint}</p>
              </button>
            ))}
          </div>
          <ErrorNote message={run.error} />
          <Button className="mt-4" variant="danger" onClick={() => void run.run()} loading={run.busy}>
            <Zap className="size-4" /> Fire payment-failed webhook
          </Button>
          <p className="mt-3 text-xs text-zinc-600">
            Retries wait 1×, 2×, 4×, 8× the base delay (IRONCORE_BILLING_RETRY_BASE; the README sets 3 s for demos).
          </p>
        </>
      ) : (
        <>
          <div className="mb-4 grid grid-cols-4 gap-3">
            <Stat label="Status" value={invoice?.status ?? "–"} tone={invoice?.status === "paid" ? "text-accent" : "text-red-400"} />
            <Stat label="Attempts" value={invoice?.attempts ?? "–"} />
            <Stat label="Retries (all)" value={billing?.retries ?? "–"} sub="billing group" />
            <Stat label="DLQ (all)" value={billing?.dead_lettered ?? "–"} />
          </div>
          <ol className="relative space-y-3 border-l border-line pl-5">
            {timeline.map((e) => (
              <li key={e.at + e.text} className="animate-pop">
                <span
                  className={cx(
                    "absolute -left-[5px] mt-1.5 size-2.5 rounded-full",
                    e.tone === "accent" ? "bg-accent" : e.tone === "red" ? "bg-red-500" : e.tone === "amber" ? "bg-amber-400" : "bg-zinc-500",
                  )}
                />
                <p className="text-sm text-zinc-200">{e.text}</p>
                <p className="text-xs text-zinc-600">{timeAgo(e.at)}</p>
              </li>
            ))}
            {!finished && (
              <li className="flex items-center gap-2 text-sm text-zinc-500">
                <CircleDashed className="size-4 animate-spin" /> Billing worker backing off before the next attempt…
              </li>
            )}
          </ol>
          {finished && (
            <p className={cx("mt-4 flex items-center gap-2 text-sm font-semibold", invoice?.status === "paid" ? "text-accent" : "text-red-400")}>
              {invoice?.status === "paid" ? <CheckCircle2 className="size-4" /> : <AlertOctagon className="size-4" />}
              {invoice?.status === "paid" ? "Recovered: the gateway charged exactly once (idempotency key)." : "Dead-lettered: see System → DLQ."}
            </p>
          )}
        </>
      )}
    </Card>
  );
}
