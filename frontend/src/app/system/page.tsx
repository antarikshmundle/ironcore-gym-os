"use client";

import { Activity, Database, Inbox, Play, Radio, ScrollText, Skull } from "lucide-react";
import { useState } from "react";

import { StaffOnly } from "@/components/AppShell";
import { DevicesPanel } from "@/components/DevicesPanel";
import { LiveIndicator } from "@/components/Live";
import { Badge, Button, Card, Empty, ErrorNote, LiveDot, PageHeader, Stat } from "@/components/ui";
import { api, post } from "@/lib/api";
import { cx, timeAgo } from "@/lib/format";
import { useAction, usePoll } from "@/lib/hooks";
import { useFallbackInterval, useLive, useRefreshOn } from "@/lib/live";
import type { AuditEntry, BrokerStatus, DeadLetter, KvStatus } from "@/lib/types";

const bytes = (n: number) => (n < 1024 ? `${n} B` : n < 1024 ** 2 ? `${(n / 1024).toFixed(1)} KB` : `${(n / 1024 ** 2).toFixed(2)} MB`);

export default function SystemPage() {
  return (
    <StaffOnly>
      <System />
    </StaffOnly>
  );
}

function System() {
  // Broker and KV figures are pushed as "stats" events while the stream is
  // live (sent only when they change); audit and DLQ lists are refetched when
  // their events arrive. Polling is only the fallback for a broken stream.
  const live = useLive();
  const brokerRest = usePoll(() => api<BrokerStatus>("/admin/broker"), useFallbackInterval(2000));
  const kvRest = usePoll(() => api<KvStatus>("/admin/kv"), useFallbackInterval(2000));
  const broker = { data: live.stats?.broker ?? brokerRest.data, error: live.stats ? null : brokerRest.error };
  const kv = { data: live.stats?.kv ?? kvRest.data, error: live.stats ? null : kvRest.error };
  const audit = usePoll(() => api<AuditEntry[]>("/admin/audit?limit=40"), useFallbackInterval(3000));
  const dlq = usePoll(() => api<DeadLetter[]>("/admin/dlq?limit=20"), useFallbackInterval(5000));
  useRefreshOn(["audit"], audit.refresh);
  useRefreshOn(["dlq"], dlq.refresh);
  const daily = useAction(() => post<Record<string, number>>("/admin/jobs/daily"));
  const [jobResult, setJobResult] = useState<{ at: number; result: Record<string, number> } | null>(null);
  const runDaily = async () => {
    const result = await daily.run();
    if (result) setJobResult({ at: Date.now(), result });
  };

  const topics = Object.entries(broker.data?.topics ?? {}).sort((a, b) => b[1] - a[1]);
  const totalLag = broker.data?.subscriptions.reduce((s, x) => s + x.lag, 0) ?? 0;
  const maxLag = Math.max(1, ...(broker.data?.subscriptions.map((s) => s.lag) ?? [1]));

  return (
    <>
      <PageHeader
        eyebrow="build-your-own-x"
        title="System internals"
        subtitle="The engines behind IronCore, live: our Redis-style KV store, Kafka-style event broker, and the audit trail they produce."
        actions={
          <div className="flex items-center gap-4">
            <LiveIndicator />
            <Button onClick={() => void runDaily()} loading={daily.busy}>
              <Play className="size-4" /> Run daily jobs
            </Button>
          </div>
        }
      />

      <ErrorNote message={daily.error} />
      {jobResult && (
        <div key={jobResult.at} className="mb-5 flex animate-pop flex-wrap items-center gap-2 rounded-xl border border-accent/30 bg-accent/5 px-4 py-3 text-sm">
          <span className="font-semibold text-accent">Daily jobs ran</span>
          {Object.entries(jobResult.result).map(([k, v]) => (
            <Badge key={k}>
              {k.replaceAll("_", " ")} <span className="text-white">{v}</span>
            </Badge>
          ))}
          <span className="ml-auto text-xs text-zinc-500">idempotent: run it again and nothing is sent twice</span>
        </div>
      )}

      <div className="grid gap-5 md:grid-cols-3">
        <Card
          eyebrow={kv.data?.mode === "remote" ? `kv_client.py → ${kv.data.url}` : "engine/kv_server.py · embedded"}
          title="KV store"
          action={<Database className="size-5 text-zinc-600" />}
        >
          <ErrorNote message={kv.error} />
          <div className="grid grid-cols-2 gap-4">
            <Stat label="Keys" value={kv.data?.keys ?? "–"} />
            <Stat label="WAL" value={kv.data ? bytes(kv.data.wal_bytes) : "–"} />
            <Stat label="Expired (lazy)" value={kv.data?.stats.expired_lazy ?? "–"} tone="text-zinc-300" />
            <Stat label="Expired (active)" value={kv.data?.stats.expired_active ?? "–"} tone="text-zinc-300" />
          </div>
          <div className="mt-4 flex flex-wrap gap-1.5">
            {Object.entries(kv.data?.by_prefix ?? {}).map(([prefix, n]) => (
              <Badge key={prefix}>
                {prefix}:* <span className="text-white">{n}</span>
              </Badge>
            ))}
          </div>
        </Card>

        <Card eyebrow="engine/event_broker.py" title="Topics" action={<Radio className="size-5 text-zinc-600" />}>
          <ul className="space-y-2">
            {topics.map(([name, end]) => (
              <li key={name} className="flex items-center justify-between gap-2 text-sm">
                <span className={cx("truncate font-mono text-xs", name.endsWith(".dlq") ? "text-red-400" : "text-zinc-300")}>{name}</span>
                <span className="tabular shrink-0 text-xs text-zinc-500">{end} msgs</span>
              </li>
            ))}
          </ul>
        </Card>

        <Card eyebrow="consumer groups" title="Total lag" action={<Activity className="size-5 text-zinc-600" />}>
          <p className={cx("tabular font-display text-8xl leading-none", totalLag === 0 ? "text-accent" : "text-amber-400")}>{broker.data ? totalLag : "–"}</p>
          <p className="mt-2 flex items-center gap-2 text-xs text-zinc-500">
            <LiveDot /> {totalLag === 0 ? "every consumer is caught up" : "messages waiting to be handled"}
          </p>
        </Card>
      </div>

      <DevicesPanel />

      <Card className="mt-5" eyebrow="committed offsets in the KV store" title="Consumer groups" padded={false}>
        <ErrorNote message={broker.error} />
        <div className="overflow-x-auto">
          <table className="w-full min-w-[760px] text-sm">
            <thead>
              <tr className="border-b border-line text-left text-[11px] uppercase tracking-[0.12em] text-zinc-500">
                <th className="px-5 py-2.5 font-semibold">Group → topic</th>
                <th className="px-3 py-2.5 text-right font-semibold">Committed</th>
                <th className="px-3 py-2.5 font-semibold">Lag</th>
                <th className="px-3 py-2.5 text-right font-semibold">Delivered</th>
                <th className="px-3 py-2.5 text-right font-semibold">Retries</th>
                <th className="px-3 py-2.5 text-right font-semibold">DLQ</th>
                <th className="px-5 py-2.5 font-semibold">Last error</th>
              </tr>
            </thead>
            <tbody>
              {broker.data?.subscriptions.map((s) => (
                <tr key={`${s.group}/${s.topic}`} className="border-b border-line/50 last:border-0">
                  <td className="px-5 py-3">
                    <span className="font-semibold text-white">{s.group}</span>
                    <span className="text-zinc-600"> → </span>
                    <span className="font-mono text-xs text-zinc-400">{s.topic}</span>
                  </td>
                  <td className="tabular px-3 py-3 text-right text-zinc-300">{s.committed}</td>
                  <td className="px-3 py-3">
                    <div className="flex items-center gap-2">
                      <div className="h-1.5 w-24 rounded-full bg-zinc-800">
                        <div className={cx("h-1.5 rounded-full", s.lag ? "bg-amber-400" : "bg-accent")} style={{ width: `${s.lag ? Math.max(6, (s.lag / maxLag) * 100) : 100}%`, opacity: s.lag ? 1 : 0.25 }} />
                      </div>
                      <span className={cx("tabular text-xs", s.lag ? "text-amber-400" : "text-zinc-500")}>{s.lag}</span>
                    </div>
                  </td>
                  <td className="tabular px-3 py-3 text-right text-zinc-300">{s.delivered}</td>
                  <td className={cx("tabular px-3 py-3 text-right", s.retries ? "text-amber-400" : "text-zinc-500")}>{s.retries}</td>
                  <td className={cx("tabular px-3 py-3 text-right", s.dead_lettered ? "text-red-400" : "text-zinc-500")}>{s.dead_lettered}</td>
                  <td className="max-w-[260px] truncate px-5 py-3 font-mono text-xs text-zinc-500" title={s.last_error ?? ""}>
                    {s.last_error ?? "–"}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </Card>

      <div className="mt-5 grid gap-5 xl:grid-cols-2">
        <Card eyebrow="topics/*.dlq" title="Dead-letter queue" action={<Skull className="size-5 text-zinc-600" />} padded={false}>
          {dlq.data?.length ? (
            <ul className="max-h-[420px] overflow-y-auto">
              {dlq.data.map((d) => (
                <li key={`${d.topic}:${d.offset}`} className="border-b border-line/50 px-5 py-3 last:border-0">
                  <div className="flex items-center justify-between gap-2">
                    <span className="font-mono text-xs text-red-400">
                      {d.topic}#{d.offset}
                    </span>
                    <span className="text-xs text-zinc-600">{timeAgo(d.timestamp_ms)}</span>
                  </div>
                  <p className="mt-1 text-sm text-zinc-200">
                    {String(d.headers["dlq.error_type"])}: {String(d.headers["dlq.reason"])}
                  </p>
                  <p className="mt-0.5 text-xs text-zinc-500">
                    from {String(d.headers["dlq.source_topic"])}@{String(d.headers["dlq.source_offset"])} · group {String(d.headers["dlq.group"])} ·{" "}
                    {String(d.headers["dlq.attempts"])} attempt(s){d.headers["dlq.permanent"] ? " · permanent" : ""}
                  </p>
                  <pre className="mt-2 overflow-x-auto rounded bg-raised/60 px-2 py-1 font-mono text-[11px] text-zinc-400">{JSON.stringify(d.value)}</pre>
                </li>
              ))}
            </ul>
          ) : (
            <Empty icon={<Inbox className="size-6" />} title="DLQ is empty" hint="Try Members → Simulate failure → Bank down." />
          )}
        </Card>

        <Card eyebrow="auditor consumer → SQLite audit_log" title="Audit trail" action={<ScrollText className="size-5 text-zinc-600" />} padded={false}>
          <ErrorNote message={audit.error} />
          {audit.data?.length ? (
            <ul className="max-h-[420px] overflow-y-auto font-mono text-xs">
              {audit.data.map((a) => (
                <li key={a.id} className="flex gap-3 border-b border-line/40 px-5 py-2 last:border-0">
                  <span className="w-16 shrink-0 text-zinc-600">{timeAgo(a.created_at)}</span>
                  <span className="shrink-0 text-accent">{a.action}</span>
                  <span className="truncate text-zinc-500">
                    {a.member_id ? `member:${a.member_id} ` : ""}
                    {Object.entries(a.details)
                      .map(([k, v]) => `${k}=${typeof v === "object" ? JSON.stringify(v) : String(v)}`)
                      .join(" ")}
                  </span>
                </li>
              ))}
            </ul>
          ) : (
            <Empty title="No audit events yet" />
          )}
        </Card>
      </div>
    </>
  );
}
