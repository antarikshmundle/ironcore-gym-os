"use client";

import { ArrowUpRight, Bell, CalendarClock, QrCode, Trophy } from "lucide-react";
import Link from "next/link";

import { ChurnSummary, ChurnTable, useChurn } from "@/components/ChurnTable";
import { HeatmapCard } from "@/components/HeatmapCard";
import { LiveFeed } from "@/components/Live";
import { OccupancyCard } from "@/components/OccupancyCard";
import { Badge, Button, Card, Empty, ErrorNote, PageHeader, Spinner, Stat, statusTone } from "@/components/ui";
import { api } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { daysUntil, kg, shortDate, timeAgo } from "@/lib/format";
import { usePoll } from "@/lib/hooks";
import { useFallbackInterval, useRefreshOn } from "@/lib/live";
import type { MemberOverview, Notification, WorkoutHistory } from "@/lib/types";

export default function HomePage() {
  const { isStaff } = useAuth();
  return isStaff ? <StaffDashboard /> : <MemberHome />;
}

function StaffDashboard() {
  const churn = useChurn();
  const today = new Date().toLocaleDateString("en-IN", { weekday: "long", day: "numeric", month: "long" });
  return (
    <>
      <PageHeader
        eyebrow={today}
        title="Floor control"
        subtitle="Live occupancy, peak hours and who might be about to leave."
        actions={
          <Link href="/checkin">
            <Button>
              <QrCode className="size-4" /> Open kiosk
            </Button>
          </Link>
        }
      />
      <div className="grid gap-5 xl:grid-cols-[minmax(320px,380px)_1fr]">
        <div className="space-y-5">
          <OccupancyCard />
          <LiveFeed />
          <ChurnSummary rows={churn.data} />
        </div>
        <HeatmapCard />
      </div>
      <div className="mt-5">
        <ChurnTable rows={churn.data} error={churn.error} loading={churn.loading} />
      </div>
    </>
  );
}

function MemberHome() {
  const { user } = useAuth();
  const id = user!.member_id!;
  const overview = usePoll(() => api<MemberOverview>(`/members/${id}/overview`), useFallbackInterval(30_000));
  const workouts = usePoll(() => api<WorkoutHistory>(`/members/${id}/workouts`), null);
  // Notifications are written by event handlers a moment after the fact, so keep a slow poll.
  const notes = usePoll(() => api<Notification[]>(`/members/${id}/notifications`), 30_000);
  useRefreshOn(["billing"], overview.refresh);          // the stream only sends us our own invoices
  useRefreshOn(["checkin", "checkout"], notes.refresh, { ms: 1500 });
  const ms = overview.data?.membership;
  const left = ms ? daysUntil(ms.end_date) : null;

  return (
    <>
      <PageHeader
        eyebrow="Welcome back"
        title={user!.member_name ?? user!.username}
        actions={
          <Link href="/checkin">
            <Button size="lg">
              <QrCode className="size-5" /> Show my pass
            </Button>
          </Link>
        }
      />
      <div className="grid gap-5 lg:grid-cols-3">
        <Card eyebrow="Membership" title={ms?.plan_name ?? "No plan"} action={ms && <Badge tone={statusTone(ms.status)}>{ms.status}</Badge>}>
          <ErrorNote message={overview.error} />
          {overview.loading && !overview.data ? (
            <Spinner />
          ) : ms ? (
            <div className="grid grid-cols-2 gap-5">
              <Stat label="Days left" value={left! < 0 ? 0 : left} tone={left! <= 7 ? "text-amber-400" : "text-white"} sub={`ends ${shortDate(ms.end_date)}`} />
              <Stat label="Freeze days" value={`${ms.max_freeze_days - ms.freeze_days_used}`} sub={`of ${ms.max_freeze_days} left`} />
              {ms.status === "frozen" && (
                <p className="col-span-2 flex items-center gap-2 text-sm text-sky-300">
                  <CalendarClock className="size-4" /> Paused until {shortDate(ms.frozen_until)}
                </p>
              )}
            </div>
          ) : (
            <Empty title="No membership yet" hint="Ask the front desk to set up a plan." />
          )}
        </Card>

        <OccupancyCard compact />

        <Card eyebrow="Personal bests" title="Strength" action={<Link href="/workouts" className="text-xs font-semibold text-accent hover:underline">Log lift</Link>}>
          {workouts.data?.personal_bests.length ? (
            <ul className="space-y-3">
              {workouts.data.personal_bests.slice(0, 4).map((pb) => (
                <li key={pb.exercise} className="flex items-baseline justify-between gap-3">
                  <span className="text-sm capitalize text-zinc-300">{pb.exercise}</span>
                  <span className="tabular font-display text-2xl tracking-wide text-white">
                    {kg(pb.est_1rm_kg)} <span className="font-sans text-[10px] font-semibold text-zinc-500">e1RM</span>
                  </span>
                </li>
              ))}
            </ul>
          ) : (
            <Empty icon={<Trophy className="size-6" />} title="No lifts logged yet" />
          )}
        </Card>
      </div>

      <Card className="mt-5" eyebrow="Inbox" title="Notifications" padded={false}>
        {notes.data?.length ? (
          <ul>
            {[...notes.data].reverse().slice(0, 8).map((n) => (
              <li key={n.id} className="flex gap-4 border-b border-line/60 px-5 py-4 last:border-0">
                <Bell className="mt-0.5 size-4 shrink-0 text-accent" />
                <div className="min-w-0 flex-1">
                  <p className="text-sm font-semibold text-white">{n.payload.title ?? n.kind}</p>
                  {n.payload.body && <p className="mt-0.5 text-sm text-zinc-400">{n.payload.body}</p>}
                </div>
                <span className="shrink-0 text-xs text-zinc-600">{timeAgo(n.created_at)}</span>
              </li>
            ))}
          </ul>
        ) : (
          <Empty icon={<Bell className="size-6" />} title="Nothing yet" hint="Milestones, renewal reminders and nudges show up here." />
        )}
      </Card>
      <p className="mt-6 flex items-center gap-1 text-xs text-zinc-600">
        Notifications are written by idempotent event_broker consumers <ArrowUpRight className="size-3" />
      </p>
    </>
  );
}
