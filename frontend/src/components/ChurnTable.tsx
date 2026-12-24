"use client";

import { ShieldCheck } from "lucide-react";
import Link from "next/link";
import { useState } from "react";

import { api } from "@/lib/api";
import { cx, riskBg, riskColor } from "@/lib/format";
import { usePoll } from "@/lib/hooks";
import type { ChurnRow, RiskLevel } from "@/lib/types";

import { Badge, Card, Empty, ErrorNote, Segmented, Spinner } from "./ui";

type Filter = "all" | RiskLevel;

export function ChurnSummary({ rows }: { rows: ChurnRow[] | null }) {
  const count = (l: RiskLevel) => rows?.filter((r) => r.level === l).length ?? 0;
  return (
    <div className="grid grid-cols-3 gap-px overflow-hidden rounded-xl border border-line bg-line">
      {(["high", "medium", "low"] as RiskLevel[]).map((l) => (
        <div key={l} className="bg-panel p-5">
          <p className="text-[11px] font-semibold uppercase tracking-[0.14em] text-zinc-500">{l} risk</p>
          <p className={cx("tabular mt-1 font-display text-5xl leading-none", riskColor[l])}>{rows ? count(l) : "–"}</p>
        </div>
      ))}
    </div>
  );
}

export function useChurn() {
  return usePoll(() => api<ChurnRow[]>("/analytics/churn?limit=200"), 60_000);
}

export function ChurnTable({ rows, error, loading }: { rows: ChurnRow[] | null; error: string | null; loading: boolean }) {
  const [filter, setFilter] = useState<Filter>("all");
  const shown = (rows ?? []).filter((r) => filter === "all" || r.level === filter);

  return (
    <Card
      padded={false}
      eyebrow="analytics.score_churn"
      title="Churn risk"
      action={
        <Segmented
          value={filter}
          onChange={setFilter}
          options={[
            { value: "all", label: "All" },
            { value: "high", label: "High" },
            { value: "medium", label: "Med" },
            { value: "low", label: "Low" },
          ]}
        />
      }
    >
      <div className="px-5 pt-3">
        <ErrorNote message={error} />
      </div>
      {loading && !rows ? (
        <div className="p-5">
          <Spinner label="Scoring members…" />
        </div>
      ) : shown.length === 0 ? (
        <Empty icon={<ShieldCheck className="size-6" />} title="No members at this risk level" />
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full min-w-[720px] text-sm">
            <thead>
              <tr className="border-b border-line text-left text-[11px] uppercase tracking-[0.12em] text-zinc-500">
                <th className="px-5 py-2.5 font-semibold">Member</th>
                <th className="px-3 py-2.5 font-semibold">Score</th>
                <th className="px-3 py-2.5 font-semibold">Why</th>
                <th className="px-3 py-2.5 text-right font-semibold">Last visit</th>
                <th className="px-5 py-2.5 text-right font-semibold">Plan ends</th>
              </tr>
            </thead>
            <tbody>
              {shown.map((r) => (
                <tr key={r.member_id} className="border-b border-line/60 transition-colors last:border-0 hover:bg-raised/50">
                  <td className="px-5 py-3">
                    <Link href={`/members?id=${r.member_id}`} className="font-medium text-white hover:text-accent">
                      {r.full_name}
                    </Link>
                  </td>
                  <td className="px-3 py-3">
                    <div className="flex items-center gap-3">
                      <span className={cx("tabular w-8 font-display text-3xl leading-none", riskColor[r.level])}>{r.score}</span>
                      <div className="w-20">
                        <div className="h-1.5 rounded-full bg-zinc-800">
                          <div className={cx("h-1.5 rounded-full", riskBg[r.level])} style={{ width: `${r.score}%` }} />
                        </div>
                        <Badge tone={r.level === "high" ? "red" : r.level === "medium" ? "amber" : "accent"} className="mt-1.5">
                          {r.level}
                        </Badge>
                      </div>
                    </div>
                  </td>
                  <td className="max-w-md px-3 py-3">
                    {r.reasons.length === 0 ? (
                      <span className="text-xs text-zinc-600">Attending normally</span>
                    ) : (
                      <ul className="space-y-0.5 text-xs text-zinc-400">
                        {r.reasons.slice(0, 2).map((reason) => (
                          <li key={reason} className="before:mr-1.5 before:text-zinc-600 before:content-['›']">
                            {reason}
                          </li>
                        ))}
                      </ul>
                    )}
                  </td>
                  <td className="tabular px-3 py-3 text-right text-zinc-400">
                    {r.days_since_last_visit == null ? "never" : r.days_since_last_visit === 0 ? "today" : `${r.days_since_last_visit}d ago`}
                  </td>
                  <td
                    className={cx(
                      "tabular px-5 py-3 text-right",
                      r.days_remaining != null && r.days_remaining <= 7 ? "text-amber-400" : "text-zinc-400",
                    )}
                  >
                    {r.days_remaining == null ? "–" : `${r.days_remaining}d`}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </Card>
  );
}
