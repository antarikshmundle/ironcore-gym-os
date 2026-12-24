"use client";

import { Camera, CameraOff, CheckCircle2, Repeat, ScanLine, XCircle } from "lucide-react";
import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";

import { ApiError, post } from "@/lib/api";
import { cx, timeAgo } from "@/lib/format";
import type { ScanResult } from "@/lib/types";

import { useOccupancy } from "./Live";

import { Button, Card, Input, LiveDot } from "./ui";

type Outcome =
  | { ok: true; at: number; token: string; result: ScanResult }
  | { ok: false; at: number; token: string; status: number; detail: string };

// The browser's built-in QR reader (Chromium, Safari 17+). No library needed;
// browsers without it fall back to typing or pasting the token.
interface DetectedBarcode { rawValue: string }
interface BarcodeDetectorLike { detect(source: HTMLVideoElement): Promise<DetectedBarcode[]> }
declare global {
  interface Window {
    BarcodeDetector?: new (opts: { formats: string[] }) => BarcodeDetectorLike;
  }
}

const PREFIX = "ironcore://checkin/";
const parseToken = (raw: string) => raw.trim().replace(PREFIX, "");

function explain(status: number, detail: string): string {
  if (status === 410) return "Invalid, expired or already used. Replays are blocked by GETDEL.";
  if (status === 422) return detail;
  if (status === 0) return detail;
  return `${status}: ${detail}`;
}

export function Kiosk({ prefill, onScanned }: {
  /** Fills the input from the side panel ("send to kiosk"); nonce makes repeat sends work. */
  prefill?: { token: string; nonce: number } | null;
  onScanned?: (result: ScanResult) => void;
}) {
  const [input, setInput] = useState("");
  const [history, setHistory] = useState<Outcome[]>([]);
  const [busy, setBusy] = useState(false);
  const [camera, setCamera] = useState(false);
  const [cameraError, setCameraError] = useState<string | null>(null);
  const occupancy = useOccupancy();
  const [liveCount, setLiveCount] = useState<number | null>(null);
  const videoRef = useRef<HTMLVideoElement>(null);
  const lastRaw = useRef<{ value: string; at: number } | null>(null);
  const onScannedRef = useRef(onScanned);
  onScannedRef.current = onScanned;

  useEffect(() => {
    if (occupancy.data) setLiveCount(occupancy.data.occupancy);
  }, [occupancy.data]);

  useEffect(() => {
    if (prefill) setInput(prefill.token);
  }, [prefill]);

  const scan = useCallback(async (raw: string) => {
    const token = parseToken(raw);
    if (!token) return;
    setBusy(true);
    try {
      const result = await post<ScanResult>("/checkin/scan", { token });
      setLiveCount(result.occupancy);
      setHistory((h) => [{ ok: true as const, at: Date.now(), token, result }, ...h].slice(0, 8));
      onScannedRef.current?.(result);
    } catch (err) {
      const e = err instanceof ApiError ? err : new ApiError(0, String(err));
      setHistory((h) => [{ ok: false as const, at: Date.now(), token, status: e.status, detail: e.detail }, ...h].slice(0, 8));
    } finally {
      setBusy(false);
      setInput("");
    }
  }, []);

  // Camera loop: look for a QR code a few times a second. The same code is
  // ignored for 3 s, so holding a phone up does not create a run of rejects.
  useEffect(() => {
    if (!camera) return;
    let stream: MediaStream | null = null;
    let timer = 0;
    let stopped = false;
    (async () => {
      if (!window.BarcodeDetector) {
        setCameraError("This browser has no built-in QR reader; paste the token instead.");
        setCamera(false);
        return;
      }
      try {
        stream = await navigator.mediaDevices.getUserMedia({ video: { facingMode: "environment" } });
        if (stopped || !videoRef.current) return;
        videoRef.current.srcObject = stream;
        await videoRef.current.play();
        const detector = new window.BarcodeDetector({ formats: ["qr_code"] });
        const tick = async () => {
          if (stopped || !videoRef.current) return;
          try {
            const codes = await detector.detect(videoRef.current);
            const value = codes[0]?.rawValue;
            const now = Date.now();
            if (value && !(lastRaw.current?.value === value && now - lastRaw.current.at < 3000)) {
              lastRaw.current = { value, at: now };
              await scan(value);
            }
          } catch {
            /* frame not ready yet */
          }
          timer = window.setTimeout(tick, 250);
        };
        void tick();
      } catch (err) {
        setCameraError(`Camera unavailable: ${(err as Error).message}`);
        setCamera(false);
      }
    })();
    return () => {
      stopped = true;
      window.clearTimeout(timer);
      stream?.getTracks().forEach((t) => t.stop());
    };
  }, [camera, scan]);

  const latest = history[0];

  return (
    <Card
      eyebrow="POST /checkin/scan · GETDEL"
      title="Front desk kiosk"
      action={
        <div className="text-right">
          <p className="flex items-center justify-end gap-1.5 text-[10px] font-semibold uppercase tracking-[0.14em] text-zinc-500">
            <LiveDot /> on floor
          </p>
          <p className="tabular font-display text-3xl leading-none text-white">{liveCount ?? "–"}</p>
        </div>
      }
    >
      <form
        onSubmit={(e: FormEvent) => {
          e.preventDefault();
          void scan(input);
        }}
        className="flex gap-2"
      >
        <Input
          value={input}
          onChange={(e) => setInput(e.target.value)}
          placeholder="Scan or paste a token / ironcore:// link"
          className="h-12 font-mono text-base"
          autoFocus
        />
        <Button type="submit" size="lg" loading={busy} disabled={!input.trim()}>
          <ScanLine className="size-5" /> Scan
        </Button>
      </form>

      <div className="mt-3 flex items-center gap-3">
        <Button variant="outline" size="sm" onClick={() => { setCameraError(null); setCamera((c) => !c); }}>
          {camera ? <CameraOff className="size-3.5" /> : <Camera className="size-3.5" />} {camera ? "Stop camera" : "Use camera"}
        </Button>
        {latest?.ok && (
          <Button variant="danger" size="sm" onClick={() => void scan(latest.token)} disabled={busy} title="Scan the code that was just accepted again, as a screenshot would">
            <Repeat className="size-3.5" /> Replay last code
          </Button>
        )}
        {cameraError && <span className="text-xs text-amber-400">{cameraError}</span>}
      </div>
      {camera && (
        <div className="relative mt-3 overflow-hidden rounded-xl border border-line bg-black">
          <video ref={videoRef} muted playsInline className="aspect-video w-full object-cover" />
          <div className="pointer-events-none absolute inset-[18%] rounded-xl border-2 border-accent/70" />
        </div>
      )}

      {/* Latest result: hard to miss from across the desk */}
      <div className="mt-5" aria-live="polite">
        {!latest ? (
          <div className="grid h-44 place-items-center rounded-xl border border-dashed border-line text-sm text-zinc-600">
            Waiting for a scan…
          </div>
        ) : latest.ok ? (
          <div key={latest.at} className="animate-pop rounded-xl border border-accent/40 bg-accent/10 p-6">
            <div className="flex items-center gap-4">
              <CheckCircle2 className="size-14 shrink-0 text-accent" strokeWidth={2.5} />
              <div className="min-w-0">
                <p className="font-display text-5xl leading-none tracking-wide text-accent">Admitted</p>
                <p className="mt-1 truncate text-xl font-semibold text-white">{latest.result.member_name}</p>
              </div>
              <div className="ml-auto text-right">
                <p className="text-[10px] font-semibold uppercase tracking-[0.14em] text-zinc-400">Occupancy</p>
                <p className="tabular font-display text-5xl leading-none text-white">{latest.result.occupancy}</p>
              </div>
            </div>
          </div>
        ) : (
          <div key={latest.at} className="animate-pop rounded-xl border border-red-500/50 bg-red-500/10 p-6">
            <div className="flex items-center gap-4">
              <XCircle className="size-14 shrink-0 text-red-500" strokeWidth={2.5} />
              <div className="min-w-0">
                <p className="font-display text-5xl leading-none tracking-wide text-red-500">
                  Rejected <span className="text-3xl text-red-400/70">{latest.status || ""}</span>
                </p>
                <p className="mt-1 text-sm text-red-200/90">{explain(latest.status, latest.detail)}</p>
              </div>
            </div>
          </div>
        )}
      </div>

      {history.length > 1 && (
        <ul className="mt-4 space-y-1.5">
          {history.slice(1).map((h) => (
            <li key={h.at} className="flex items-center gap-3 rounded-lg bg-raised/50 px-3 py-2 text-xs">
              {h.ok ? <CheckCircle2 className="size-4 text-accent" /> : <XCircle className="size-4 text-red-500" />}
              <span className={cx("font-medium", h.ok ? "text-zinc-200" : "text-red-300")}>
                {h.ok ? h.result.member_name : `Rejected (${h.status})`}
              </span>
              <span className="truncate font-mono text-zinc-600">{h.token.slice(0, 10)}…</span>
              <span className="ml-auto shrink-0 text-zinc-600">{timeAgo(h.at)}</span>
            </li>
          ))}
        </ul>
      )}
    </Card>
  );
}
