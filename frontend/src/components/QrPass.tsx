"use client";

import { Check, Copy, RefreshCw, ShieldCheck } from "lucide-react";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { ApiError, post } from "@/lib/api";
import { cx } from "@/lib/format";
import { useNow } from "@/lib/hooks";
import { encodeQr, qrSvgPath } from "@/lib/qr";
import type { QRToken } from "@/lib/types";

import { Button, ErrorNote } from "./ui";

/**
 * A rotating, single-use check-in pass.
 *
 * Each token lives in the KV store as qr:<sha256(token)> with a short TTL.
 * Asking for a new token cancels the previous one on the server, and the
 * kiosk consumes a token with GETDEL, so a screenshot is useless once it
 * rotates or is scanned. The QR image comes from our own encoder (lib/qr.ts).
 */
export function QrPass({ memberId, rotateSignal = 0, onToken }: {
  memberId: number;
  /** Changing this forces a new token (e.g. right after the kiosk consumed one). */
  rotateSignal?: number;
  onToken?: (token: string) => void;
}) {
  const [token, setToken] = useState<QRToken | null>(null);
  const [expiresAt, setExpiresAt] = useState(0);
  const [ttl, setTtl] = useState(30);
  const [auto, setAuto] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);
  const onTokenRef = useRef(onToken);
  onTokenRef.current = onToken;
  const now = useNow(200);

  const issue = useCallback(async () => {
    setBusy(true);
    setError(null);
    try {
      const t = await post<QRToken>("/checkin/qr", { member_id: memberId });
      setToken(t);
      setTtl(t.expires_in);
      setExpiresAt(Date.now() + t.expires_in * 1000); // relative to our clock: immune to clock skew
      onTokenRef.current?.(t.token);
    } catch (err) {
      setToken(null);
      setError(err instanceof ApiError ? err.detail : String(err));
    } finally {
      setBusy(false);
    }
  }, [memberId]);

  useEffect(() => {
    void issue();
  }, [issue, rotateSignal]);

  const remainingMs = Math.max(0, expiresAt - now);
  const expired = token !== null && remainingMs === 0;
  useEffect(() => {
    if (expired && auto && !busy) void issue();
  }, [expired, auto, busy, issue]);

  const qr = useMemo(() => (token ? encodeQr(token.qr_payload, { ecc: "M" }) : null), [token]);
  const frac = token ? remainingMs / (ttl * 1000) : 0;
  const barTone = frac > 0.5 ? "bg-accent" : frac > 0.2 ? "bg-amber-400" : "bg-red-500";

  return (
    <div className="flex flex-col items-center">
      <div className="relative w-full max-w-[300px]">
        <div className={cx("aspect-square rounded-2xl bg-white p-3 shadow-[0_0_80px_-20px] shadow-accent/40 transition-opacity", (busy || expired) && "opacity-40")}>
          {qr ? (
            <svg viewBox={`0 0 ${qr.size + 8} ${qr.size + 8}`} className="size-full" shapeRendering="crispEdges" role="img" aria-label="Check-in QR code">
              <rect width="100%" height="100%" fill="#fff" />
              <path d={qrSvgPath(qr)} fill="#09090a" />
            </svg>
          ) : (
            <div className="grid size-full place-items-center text-sm text-zinc-400">{busy ? "Issuing…" : "No pass"}</div>
          )}
        </div>
        {expired && !busy && (
          <div className="absolute inset-0 grid place-items-center">
            <Button onClick={() => void issue()}>
              <RefreshCw className="size-4" /> Expired: new code
            </Button>
          </div>
        )}
      </div>

      <div className="mt-5 w-full max-w-[300px]">
        <div className="flex items-end justify-between">
          <p className="text-[11px] font-semibold uppercase tracking-[0.14em] text-zinc-500">Rotates in</p>
          <p className="tabular font-display text-4xl leading-none text-white">{token ? (remainingMs / 1000).toFixed(1) : "–"}s</p>
        </div>
        <div className="mt-2 h-1.5 overflow-hidden rounded-full bg-zinc-800">
          <div className={cx("h-full rounded-full transition-[width] duration-200 ease-linear", barTone)} style={{ width: `${frac * 100}%` }} />
        </div>
        {qr && (
          <p className="mt-2 font-mono text-[10px] text-zinc-600">
            QR v{qr.version}-{qr.ecc} · mask {qr.mask} · {qr.size}×{qr.size} · encoded in-browser
          </p>
        )}
      </div>

      <ErrorNote message={error} />

      <div className="mt-4 flex flex-wrap justify-center gap-2">
        <Button variant="outline" size="sm" onClick={() => void issue()} loading={busy}>
          <RefreshCw className="size-3.5" /> Refresh now
        </Button>
        <Button
          variant="outline"
          size="sm"
          disabled={!token}
          onClick={() => {
            if (!token) return;
            void navigator.clipboard.writeText(token.token);
            setCopied(true);
            window.setTimeout(() => setCopied(false), 1500);
          }}
        >
          {copied ? <Check className="size-3.5 text-accent" /> : <Copy className="size-3.5" />} {copied ? "Copied" : "Copy token"}
        </Button>
        <label className="flex cursor-pointer items-center gap-2 rounded-lg px-2 text-xs text-zinc-400">
          <input type="checkbox" checked={auto} onChange={(e) => setAuto(e.target.checked)} className="accent-[var(--color-accent)]" />
          Auto-rotate
        </label>
      </div>
      <p className="mt-4 flex max-w-xs items-start gap-2 text-center text-xs text-zinc-600">
        <ShieldCheck className="mt-0.5 size-3.5 shrink-0" />
        Single-use: the kiosk burns the code with GETDEL, and a new code cancels the old one.
      </p>
    </div>
  );
}
