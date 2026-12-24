"use client";

import { Copy, DoorOpen, Fingerprint, Plus, QrCode, Server, X } from "lucide-react";
import { useEffect, useState, type FormEvent } from "react";

import { api, post } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { cx, timeAgo } from "@/lib/format";
import { usePoll } from "@/lib/hooks";
import { useFallbackInterval, useLiveEvent, useRefreshOn, type LiveEvent } from "@/lib/live";
import type { Device, DeviceKind, DeviceRegistered, LiveDevice } from "@/lib/types";

import { Badge, Button, Card, Empty, ErrorNote, Input, Select } from "./ui";

const KIND: Record<DeviceKind, { icon: typeof Fingerprint; label: string }> = {
  biometric: { icon: Fingerprint, label: "Fingerprint" },
  turnstile: { icon: DoorOpen, label: "Turnstile" },
  qr_kiosk: { icon: QrCode, label: "QR kiosk" },
};

/**
 * Connected hardware on /system. Online means the device's heartbeat key
 * (device:hb:<id>) still exists in the KV store; its TTL expiring is what
 * marks a silent device offline. Transitions arrive as `device` SSE events,
 * scan counts refresh on check-ins and on audit rows (denials).
 */
export function DevicesPanel() {
  const { user } = useAuth();
  const devices = usePoll(() => api<Device[]>("/devices"), useFallbackInterval(5000));
  useRefreshOn(["device", "checkin"], devices.refresh);
  useRefreshOn(["audit"], devices.refresh, {
    filter: (e) => String((e.data as { action?: string }).action).match(/^(biometric|device)\./) !== null,
  });

  // Flash a row when its device changes state.
  const [flash, setFlash] = useState<{ id: number; online: boolean; at: number } | null>(null);
  useLiveEvent<LiveDevice>("device", (e: LiveEvent<LiveDevice>) => setFlash({ id: e.data.device_id, online: e.data.online, at: e.receivedAt }));

  // Keep "x s ago" honest.
  const [, tick] = useState(0);
  useEffect(() => {
    const id = window.setInterval(() => tick((n) => n + 1), 5000);
    return () => window.clearInterval(id);
  }, []);

  const list = devices.data ?? [];
  const online = list.filter((d) => d.online).length;

  return (
    <Card
      className="mt-5"
      eyebrow="engine/biometric.py · device:hb:* TTL keys"
      title="Connected hardware & biometric devices"
      action={
        <div className="flex items-center gap-3">
          <span className="text-xs text-zinc-500">
            <span className="tabular font-semibold text-white">{online}</span> / {list.length} online
          </span>
          <Server className="size-5 text-zinc-600" />
        </div>
      }
      padded={false}
    >
      <ErrorNote message={devices.error} />
      {user?.role === "owner" && <RegisterDevice onDone={devices.refresh} />}
      {list.length ? (
        <div className="overflow-x-auto">
          <table className="w-full min-w-[720px] text-sm">
            <thead>
              <tr className="border-b border-line text-left text-[11px] uppercase tracking-[0.12em] text-zinc-500">
                <th className="px-5 py-2.5 font-semibold">Device</th>
                <th className="px-3 py-2.5 font-semibold">Branch</th>
                <th className="px-3 py-2.5 font-semibold">Status</th>
                <th className="px-3 py-2.5 font-semibold">Last heartbeat</th>
                <th className="px-3 py-2.5 text-right font-semibold">Scans</th>
                <th className="px-3 py-2.5 text-right font-semibold">Denied</th>
                <th className="px-5 py-2.5 font-semibold">Last scan</th>
              </tr>
            </thead>
            <tbody>
              {list.map((d) => {
                const k = KIND[d.kind];
                const flashing = flash?.id === d.id && Date.now() - flash.at < 2500;
                return (
                  <tr
                    key={d.id}
                    className={cx(
                      "border-b border-line/50 transition-colors last:border-0",
                      flashing && (flash.online ? "bg-accent/10" : "bg-red-500/10"),
                    )}
                  >
                    <td className="px-5 py-3">
                      <div className="flex items-center gap-3">
                        <k.icon className={cx("size-4 shrink-0", d.online ? "text-accent" : "text-zinc-600")} />
                        <div className="min-w-0">
                          <p className="truncate font-semibold text-white">{d.name}</p>
                          <p className="text-xs text-zinc-500">
                            {k.label} · #{d.id}
                          </p>
                        </div>
                      </div>
                    </td>
                    <td className="px-3 py-3 text-zinc-400">{d.branch}</td>
                    <td className="px-3 py-3">
                      <span className="inline-flex items-center gap-2">
                        <span
                          className={cx(
                            "inline-block size-2.5 rounded-full",
                            d.online ? "animate-pulse-dot bg-accent shadow-[0_0_8px] shadow-accent/70" : "bg-red-500/80",
                          )}
                        />
                        <span className={cx("text-xs font-semibold uppercase tracking-wider", d.online ? "text-accent" : "text-red-400")}>
                          {d.online ? "online" : "offline"}
                        </span>
                        {d.status === "disabled" && <Badge tone="amber">disabled</Badge>}
                      </span>
                    </td>
                    <td className="px-3 py-3 text-xs text-zinc-400">
                      {d.last_heartbeat_at ? timeAgo(d.last_heartbeat_at) : <span className="text-zinc-600">never</span>}
                      {d.online && d.offline_in_seconds != null && <span className="text-zinc-600"> · TTL {d.offline_in_seconds}s</span>}
                    </td>
                    <td className="tabular px-3 py-3 text-right text-zinc-200">{d.scans_total}</td>
                    <td className={cx("tabular px-3 py-3 text-right", d.scans_denied ? "text-red-400" : "text-zinc-500")}>{d.scans_denied}</td>
                    <td className="px-5 py-3 text-xs text-zinc-500">{d.last_scan_at ? timeAgo(d.last_scan_at) : "–"}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      ) : (
        <Empty icon={<Fingerprint className="size-6" />} title="No devices registered" hint="Register one here, or from Check-in → Biometric terminal." />
      )}
    </Card>
  );
}

function RegisterDevice({ onDone }: { onDone: () => unknown }) {
  const [name, setName] = useState("");
  const [kind, setKind] = useState<DeviceKind>("biometric");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [created, setCreated] = useState<DeviceRegistered | null>(null);

  const submit = async (e: FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      setCreated(await post<DeviceRegistered>("/devices/register", { name: name.trim(), branch: "Main", kind }));
      setName("");
      await onDone();
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="border-b border-line px-5 py-3">
      <form onSubmit={submit} className="flex flex-wrap items-center gap-2">
        <Input value={name} onChange={(e) => setName(e.target.value)} placeholder="New device name" maxLength={80} className="h-8 max-w-xs text-xs" />
        <Select value={kind} onChange={(e) => setKind(e.target.value as DeviceKind)} className="h-8 w-auto text-xs">
          <option value="biometric">Fingerprint reader</option>
          <option value="turnstile">Turnstile</option>
          <option value="qr_kiosk">QR kiosk</option>
        </Select>
        <Button type="submit" size="sm" variant="outline" loading={busy} disabled={!name.trim()}>
          <Plus className="size-3.5" /> Register
        </Button>
        <span className="text-xs text-zinc-600">owner only · the secret is shown once</span>
      </form>
      <ErrorNote message={error} />
      {created && (
        <div className="mt-2 flex animate-pop flex-wrap items-center gap-2 rounded-lg border border-accent/30 bg-accent/5 px-3 py-2 font-mono text-xs">
          <span className="font-sans font-semibold text-accent">{created.device.name}</span>
          <span className="text-zinc-400">device_id={created.device.id}</span>
          <span className="truncate text-zinc-300">secret={created.secret}</span>
          <Button variant="ghost" size="sm" onClick={() => void navigator.clipboard?.writeText(created.secret)}>
            <Copy className="size-3.5" /> Copy
          </Button>
          <button type="button" onClick={() => setCreated(null)} className="ml-auto text-zinc-500 hover:text-white" title="Dismiss (the secret cannot be shown again)">
            <X className="size-4" />
          </button>
        </div>
      )}
    </div>
  );
}
