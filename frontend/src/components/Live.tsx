"use client";

import { AlertOctagon, CreditCard, Fingerprint, LogIn, LogOut, Radio, Skull, X } from "lucide-react";
import { useEffect, useState } from "react";

import { api } from "@/lib/api";
import { cx, timeAgo } from "@/lib/format";
import { usePoll } from "@/lib/hooks";
import { useLive, useLiveEvent, type FeedEvent, type LiveEvent, type LiveStatus } from "@/lib/live";
import type { DeadLetter, Occupancy } from "@/lib/types";

import { Card, Empty } from "./ui";

const STATUS: Record<LiveStatus, { label: string; dot: string; text: string }> = {
  live: { label: "live", dot: "bg-accent animate-pulse-dot", text: "text-zinc-500" },
  connecting: { label: "connecting", dot: "bg-amber-400", text: "text-amber-400/80" },
  offline: { label: "offline · polling", dot: "bg-red-500", text: "text-red-400/80" },
};

/** Live-stream state: green when events are flowing, otherwise what we fall back to. */
export function LiveIndicator({ className }: { className?: string }) {
  const { status } = useLive();
  const s = STATUS[status];
  return (
    <span className={cx("inline-flex items-center gap-1.5 text-xs", s.text, className)} title="GET /events/stream (Server-Sent Events)">
      <span className={cx("inline-block size-2 rounded-full", s.dot)} />
      {s.label}
    </span>
  );
}

/**
 * Live head count: pushed over the stream (hello + occupancy events). While
 * the stream is down it falls back to polling the REST endpoint.
 */
export function useOccupancy(): { data: Occupancy | null; error: string | null } {
  const live = useLive();
  const isLive = live.status === "live";
  const rest = usePoll(() => api<Occupancy>("/analytics/occupancy/live"), isLive ? null : 5000);
  if (isLive && live.occupancy) return { data: live.occupancy, error: null };
  return { data: rest.data ?? live.occupancy, error: rest.error };
}

function describe(e: FeedEvent): { icon: typeof LogIn; tone: string; title: string; sub: string } {
  switch (e.type) {
    case "checkin":
      return e.data.method === "biometric"
        ? { icon: Fingerprint, tone: "text-accent", title: `${e.data.member_name} checked in`, sub: `fingerprint · device #${e.data.device_id} · check-in #${e.data.check_in_id}` }
        : { icon: LogIn, tone: "text-accent", title: `${e.data.member_name} checked in`, sub: `${e.data.method === "qr" ? "QR pass · " : ""}check-in #${e.data.check_in_id}` };
    case "checkout":
      return { icon: LogOut, tone: "text-zinc-400", title: `${e.data.member_name} checked out`, sub: `check-in #${e.data.check_in_id}` };
    case "billing": {
      const b = e.data;
      if (b.state === "settled") return { icon: CreditCard, tone: "text-accent", title: `INV-${b.invoice_id} recovered`, sub: `charged on attempt ${b.attempt}` };
      if (b.state === "retrying")
        return { icon: CreditCard, tone: "text-amber-400", title: `INV-${b.invoice_id} attempt ${b.attempt} failed`, sub: `retry in ${b.retry_in?.toFixed(1)} s · ${b.error ?? ""}` };
      return { icon: AlertOctagon, tone: "text-red-400", title: `INV-${b.invoice_id} gave up`, sub: `after ${b.attempt} attempt(s) → DLQ` };
    }
    case "dlq":
      return {
        icon: Skull,
        tone: "text-red-400",
        title: `${e.data.topic}#${e.data.offset}`,
        sub: `${String(e.data.headers["dlq.error_type"])}: ${String(e.data.headers["dlq.reason"])}`,
      };
  }
}

/** What just happened on the floor and in billing, newest first. */
export function LiveFeed() {
  const { feed } = useLive();
  // Re-render every few seconds so "x s ago" stays true.
  const [, tick] = useState(0);
  useEffect(() => {
    const id = window.setInterval(() => tick((n) => n + 1), 5000);
    return () => window.clearInterval(id);
  }, []);

  return (
    <Card eyebrow="GET /events/stream" title="Live activity" action={<LiveIndicator />} padded={false}>
      {feed.length ? (
        <ul className="max-h-[300px] overflow-y-auto">
          {feed.map((e) => {
            const d = describe(e);
            const Icon = d.icon;
            return (
              <li key={`${e.id}:${e.type}:${e.receivedAt}`} className="flex animate-pop items-start gap-3 border-b border-line/50 px-5 py-2.5 last:border-0">
                <Icon className={cx("mt-0.5 size-4 shrink-0", d.tone)} />
                <div className="min-w-0 flex-1">
                  <p className="truncate text-sm text-zinc-100">{d.title}</p>
                  <p className="truncate text-xs text-zinc-500">{d.sub}</p>
                </div>
                <span className="shrink-0 text-xs text-zinc-600">{timeAgo(e.receivedAt)}</span>
              </li>
            );
          })}
        </ul>
      ) : (
        <Empty icon={<Radio className="size-6" />} title="Waiting for activity" hint="Check-ins, check-outs and billing retries appear here as they happen." />
      )}
    </Card>
  );
}

/** Pops up when a message is dead-lettered, wherever staff are in the app. */
export function DlqToasts() {
  const [toasts, setToasts] = useState<LiveEvent<DeadLetter>[]>([]);
  useLiveEvent<DeadLetter>("dlq", (e) => {
    setToasts((t) => [...t, e].slice(-3));
    window.setTimeout(() => setToasts((t) => t.filter((x) => x !== e)), 8000);
  });
  if (!toasts.length) return null;
  return (
    <div className="pointer-events-none fixed bottom-4 right-4 z-50 flex w-[min(380px,calc(100vw-2rem))] flex-col gap-2" role="status" aria-live="polite">
      {toasts.map((t) => (
        <div key={t.id} className="pointer-events-auto animate-pop rounded-xl border border-red-500/40 bg-[#1a0d0d]/95 p-4 shadow-2xl backdrop-blur">
          <div className="flex items-start gap-3">
            <Skull className="mt-0.5 size-4 shrink-0 text-red-400" />
            <div className="min-w-0 flex-1">
              <p className="text-sm font-semibold text-red-300">Dead-lettered: {t.data.topic}</p>
              <p className="mt-0.5 truncate text-xs text-zinc-400">
                {String(t.data.headers["dlq.error_type"])}: {String(t.data.headers["dlq.reason"])}
              </p>
              <p className="mt-1 text-xs text-zinc-600">after {String(t.data.headers["dlq.attempts"])} attempt(s) · see System → DLQ</p>
            </div>
            <button aria-label="Dismiss" onClick={() => setToasts((x) => x.filter((y) => y !== t))} className="text-zinc-500 hover:text-white">
              <X className="size-4" />
            </button>
          </div>
        </div>
      ))}
    </div>
  );
}
