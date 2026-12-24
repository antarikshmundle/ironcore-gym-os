"use client";

import { Users } from "lucide-react";

import { cx, timeAgo } from "@/lib/format";

import { LiveIndicator, useOccupancy } from "./Live";
import { Card, ErrorNote } from "./ui";

/** Live head count from the KV store's floor:occupancy counter, pushed over the event stream. */
export function OccupancyCard({ compact = false }: { compact?: boolean }) {
  const { data, error } = useOccupancy();
  const pct = data ? Math.min(100, data.utilization_pct) : 0;
  const tone = pct >= 85 ? "bg-red-500" : pct >= 60 ? "bg-amber-400" : "bg-accent";
  const label = pct >= 85 ? "Packed" : pct >= 60 ? "Busy" : pct >= 25 ? "Steady" : "Quiet";

  return (
    <Card
      eyebrow="KV · floor:occupancy"
      title="On the floor"
      action={<LiveIndicator />}
    >
      <ErrorNote message={error} />
      <div className="flex items-end justify-between gap-4">
        <p className={cx("tabular font-display leading-[0.8] text-white", compact ? "text-7xl" : "text-[7.5rem]")}>
          {data?.occupancy ?? "–"}
        </p>
        <div className="pb-2 text-right">
          <p className="font-display text-2xl tracking-wide text-zinc-300">{data ? label : ""}</p>
          <p className="tabular text-xs text-zinc-500">of {data?.capacity ?? "–"} capacity</p>
        </div>
      </div>
      {/* Capacity bar made of segments, like a gauge */}
      <div className="mt-5 flex gap-[3px]" aria-label={`${pct}% of capacity`}>
        {Array.from({ length: 20 }, (_, i) => (
          <span key={i} className={cx("h-2 flex-1 rounded-[1px] transition-colors", (i + 1) * 5 <= pct + 2.5 ? tone : "bg-zinc-800")} />
        ))}
      </div>
      <div className="mt-2 flex justify-between text-xs text-zinc-500">
        <span className="tabular">{data ? `${data.utilization_pct}% utilised` : "\u00a0"}</span>
        <span>{data ? `updated ${timeAgo(data.as_of)}` : ""}</span>
      </div>
      {!compact && (
        <p className="mt-4 flex items-center gap-1.5 border-t border-line pt-3 text-xs text-zinc-500">
          <Users className="size-3.5" /> A scan adds a presence key (SETNX + TTL) and INCRs the counter; check-out DECRs it.
        </p>
      )}
    </Card>
  );
}
