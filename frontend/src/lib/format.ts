import type { RiskLevel } from "./types";

export const inr = (cents: number) =>
  new Intl.NumberFormat("en-IN", { style: "currency", currency: "INR", maximumFractionDigits: 0 }).format(cents / 100);

export const kg = (v: number | null | undefined, digits = 1) => (v == null ? "-" : `${v.toFixed(digits).replace(/\.0$/, "")} kg`);

export function shortDate(iso: string | null | undefined): string {
  if (!iso) return "-";
  const d = new Date(iso.length === 10 ? `${iso}T00:00:00` : iso);
  return d.toLocaleDateString("en-IN", { day: "numeric", month: "short" });
}

export function dateTime(iso: string | null | undefined): string {
  if (!iso) return "-";
  return new Date(iso).toLocaleString("en-IN", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
}

export function timeAgo(iso: string | number): string {
  const t = typeof iso === "number" ? iso : new Date(iso).getTime();
  const s = Math.round((Date.now() - t) / 1000);
  if (s < 5) return "just now";
  if (s < 60) return `${s}s ago`;
  if (s < 3600) return `${Math.floor(s / 60)}m ago`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ago`;
  return `${Math.floor(s / 86400)}d ago`;
}

export function daysUntil(isoDate: string): number {
  const end = new Date(`${isoDate}T00:00:00`).getTime();
  const today = new Date();
  today.setHours(0, 0, 0, 0);
  return Math.round((end - today.getTime()) / 86_400_000);
}

export const hourLabel = (h: number) => (h === 0 ? "12a" : h < 12 ? `${h}a` : h === 12 ? "12p" : `${h - 12}p`);

/** Epley estimate, the same formula the backend uses (it decides PRs; this is only a preview). */
export const epley = (weight: number, reps: number) => (reps === 1 ? weight : weight * (1 + reps / 30));

export const riskColor: Record<RiskLevel, string> = {
  low: "text-accent",
  medium: "text-amber-400",
  high: "text-red-500",
};

export const riskBg: Record<RiskLevel, string> = {
  low: "bg-accent",
  medium: "bg-amber-400",
  high: "bg-red-500",
};

export function cx(...classes: (string | false | null | undefined)[]): string {
  return classes.filter(Boolean).join(" ");
}
