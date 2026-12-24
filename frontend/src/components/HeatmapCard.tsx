"use client";

import { Flame } from "lucide-react";
import { useState } from "react";

import { api } from "@/lib/api";
import { cx, hourLabel } from "@/lib/format";
import { usePoll } from "@/lib/hooks";
import type { Heatmap } from "@/lib/types";

import { Card, Empty, ErrorNote, Segmented, Spinner } from "./ui";

const HOURS_SHOWN = Array.from({ length: 19 }, (_, i) => i + 5); // 05:00 - 23:00; the gym is closed overnight

export function HeatmapCard() {
  const [days, setDays] = useState(28);
  const { data, error, loading } = usePoll(() => api<Heatmap>(`/analytics/heatmap?days=${days}`), 60_000, days);
  const [hover, setHover] = useState<{ d: number; h: number } | null>(null);

  const max = data ? Math.max(0.0001, ...data.matrix.flat()) : 1;
  const value = hover && data ? data.matrix[hover.d][hover.h] : null;

  return (
    <Card
      eyebrow="analytics.occupancy_heatmap"
      title="Peak hours"
      action={
        <Segmented
          value={days}
          onChange={setDays}
          options={[
            { value: 7, label: "7D" },
            { value: 28, label: "28D" },
            { value: 90, label: "90D" },
          ]}
        />
      }
    >
      <ErrorNote message={error} />
      {loading && !data ? (
        <Spinner label="Crunching check-ins…" />
      ) : !data || !data.peak ? (
        <Empty icon={<Flame className="size-6" />} title="No check-ins in this window yet" />
      ) : (
        <>
          <div className="overflow-x-auto">
            <div
              className="grid min-w-[560px] gap-[3px]"
              style={{ gridTemplateColumns: `2.25rem repeat(${HOURS_SHOWN.length}, minmax(0, 1fr))` }}
              onMouseLeave={() => setHover(null)}
            >
              <span />
              {HOURS_SHOWN.map((h) => (
                <span key={h} className="pb-1 text-center font-mono text-[10px] text-zinc-600">
                  {h % 3 === 0 ? hourLabel(h) : ""}
                </span>
              ))}
              {data.days.map((day, d) => (
                <div key={day} className="contents">
                  <span className="flex items-center text-[11px] font-semibold uppercase tracking-wider text-zinc-500">{day}</span>
                  {HOURS_SHOWN.map((h) => {
                    const v = data.matrix[d][h];
                    const intensity = v / max;
                    const isPeak = data.peak?.day === day && data.peak.hour === h;
                    return (
                      <span
                        key={h}
                        onMouseEnter={() => setHover({ d, h })}
                        title={`${day} ${hourLabel(h)}: ${v.toFixed(1)} avg on floor`}
                        className={cx(
                          "aspect-square min-h-4 rounded-[3px] transition-transform hover:scale-110",
                          isPeak && "ring-2 ring-white ring-offset-1 ring-offset-panel",
                        )}
                        style={{
                          backgroundColor:
                            v === 0 ? "#18181b" : `color-mix(in srgb, var(--color-accent) ${Math.round(12 + intensity * 88)}%, #18181b)`,
                        }}
                      />
                    );
                  })}
                </div>
              ))}
            </div>
          </div>
          <div className="mt-4 flex flex-wrap items-center justify-between gap-3 text-xs">
            <p className="text-zinc-400">
              {hover && value !== null ? (
                <>
                  <span className="font-semibold text-white">
                    {data.days[hover.d]} {hourLabel(hover.h)}
                  </span>{" "}
                  · {value.toFixed(1)} people on average
                </>
              ) : (
                <>
                  Peak: <span className="font-semibold text-accent">{data.peak.day} {hourLabel(data.peak.hour)}</span> ·{" "}
                  {data.peak.avg_occupancy} on the floor on average
                </>
              )}
            </p>
            <div className="flex items-center gap-1.5 text-zinc-600">
              quiet
              {[0.1, 0.3, 0.55, 0.8, 1].map((i) => (
                <span key={i} className="size-3 rounded-[2px]" style={{ backgroundColor: `color-mix(in srgb, var(--color-accent) ${Math.round(12 + i * 88)}%, #18181b)` }} />
              ))}
              packed
            </div>
          </div>
        </>
      )}
    </Card>
  );
}
