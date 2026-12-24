"use client";

/**
 * One live connection per tab: GET /events/stream (Server-Sent Events).
 *
 * The stream is read with fetch() (credentials: "include", so the HttpOnly
 * session cookie goes along) and parsed by lib/sse.ts, rather than with
 * EventSource, so we control the Last-Event-ID header, reconnect timing and
 * the dead-connection watchdog. Everything EventSource does is done here too:
 *   - reconnect with backoff (the server's retry: hint, doubled per failure,
 *     with jitter, capped at 30 s)
 *   - resume: the last event id goes back as Last-Event-ID, and the server
 *     replays what was missed. If it cannot (API restarted, too long away),
 *     its hello says resync=true and `syncGeneration` bumps, which tells
 *     every useRefreshOn() consumer to refetch over REST.
 * Plus a watchdog: the server sends a comment every heartbeat, so a silent
 * connection for 3 heartbeats is dead (sleeping laptop, dropped Wi-Fi) and
 * is replaced.
 *
 * State that every page wants (occupancy, ops stats, a recent-activity feed)
 * is kept here, so navigating between pages shows it at once.
 */

import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";

import { apiUrl, CSRF_HEADERS, expireSession } from "./api";
import { SSEParser } from "./sse";
import type { DeadLetter, LiveBilling, LiveHello, LivePresence, LiveStats, Occupancy } from "./types";

export type LiveStatus = "connecting" | "live" | "offline";

export interface LiveEvent<T = unknown> {
  id: string;
  type: string;
  data: T;
  receivedAt: number;
}

export type FeedEvent =
  | LiveEvent<LivePresence> & { type: "checkin" | "checkout" }
  | LiveEvent<LiveBilling> & { type: "billing" }
  | LiveEvent<DeadLetter> & { type: "dlq" };

type Listener = (e: LiveEvent) => void;

interface LiveContext {
  status: LiveStatus;
  /** Bumps when REST data may have missed events and must be refetched. */
  syncGeneration: number;
  occupancy: Occupancy | null;
  stats: LiveStats | null;
  feed: FeedEvent[];
  subscribe: (type: string, fn: Listener) => () => void;
}

const Ctx = createContext<LiveContext | null>(null);
const FEED_TYPES = new Set(["checkin", "checkout", "billing", "dlq"]);
const FEED_SIZE = 40;
const MAX_BACKOFF_MS = 30_000;

const sleep = (ms: number, signal: AbortSignal) =>
  new Promise<void>((resolve) => {
    const id = window.setTimeout(resolve, ms);
    signal.addEventListener("abort", () => {
      window.clearTimeout(id);
      resolve();
    });
  });

export function LiveProvider({ children }: { children: ReactNode }) {
  const [status, setStatus] = useState<LiveStatus>("connecting");
  const [syncGeneration, setSyncGeneration] = useState(0);
  const [occupancy, setOccupancy] = useState<Occupancy | null>(null);
  const [stats, setStats] = useState<LiveStats | null>(null);
  const [feed, setFeed] = useState<FeedEvent[]>([]);
  const listeners = useRef(new Map<string, Set<Listener>>());

  const subscribe = useCallback((type: string, fn: Listener) => {
    const map = listeners.current;
    if (!map.has(type)) map.set(type, new Set());
    map.get(type)!.add(fn);
    return () => void map.get(type)?.delete(fn);
  }, []);

  useEffect(() => {
    const stop = new AbortController();
    let lastEventId = "";
    let serverRetry = 3000;

    const emit = (e: LiveEvent) => {
      for (const fn of listeners.current.get(e.type) ?? []) fn(e);
      for (const fn of listeners.current.get("*") ?? []) fn(e);
    };

    const handle = (type: string, data: unknown, id: string) => {
      const event: LiveEvent = { id, type, data, receivedAt: Date.now() };
      switch (type) {
        case "hello": {
          const hello = data as LiveHello;
          setOccupancy(hello.occupancy);
          setStatus("live");
          // First connect: REST loaded before the stream existed, so catch up once.
          if (hello.resync || !lastEventId) setSyncGeneration((g) => g + 1);
          break;
        }
        case "occupancy":
          setOccupancy(data as Occupancy);
          break;
        case "stats":
          setStats(data as LiveStats);
          break;
        case "session_expired":
          expireSession();
          stop.abort();
          return;
      }
      if (FEED_TYPES.has(type)) setFeed((f) => [event as FeedEvent, ...f].slice(0, FEED_SIZE));
      emit(event);
    };

    async function connectOnce(): Promise<"retry" | "stop"> {
      const attempt = new AbortController();
      const abortAttempt = () => attempt.abort();
      stop.signal.addEventListener("abort", abortAttempt);
      let watchdog = 0;
      let heartbeatMs = 15_000;
      const arm = () => {
        window.clearTimeout(watchdog);
        watchdog = window.setTimeout(() => attempt.abort(), heartbeatMs * 3);
      };
      try {
        const headers: Record<string, string> = { ...CSRF_HEADERS, Accept: "text/event-stream" };
        if (lastEventId) headers["Last-Event-ID"] = lastEventId;
        const res = await fetch(`${apiUrl()}/events/stream`, {
          headers,
          signal: attempt.signal,
          cache: "no-store",
          credentials: "include",
        });
        if (res.status === 401) {
          expireSession();
          return "stop";
        }
        if (!res.ok || !res.body) return "retry";

        const parser = new SSEParser((m) => {
          lastEventId = m.lastEventId || lastEventId;
          let data: unknown = null;
          try {
            data = JSON.parse(m.data);
          } catch {
            return; // not ours
          }
          if (m.event === "hello") heartbeatMs = Math.max(1000, (data as LiveHello).heartbeat_seconds * 1000);
          handle(m.event, data, m.lastEventId);
          arm();
        }, arm);

        arm();
        const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
        for (;;) {
          const { value, done } = await reader.read();
          if (done) break;
          parser.push(value);
          arm();
        }
        if (parser.retry) serverRetry = parser.retry;
        return "retry";
      } catch {
        return "retry"; // network error, or the watchdog / unmount aborted us
      } finally {
        window.clearTimeout(watchdog);
        stop.signal.removeEventListener("abort", abortAttempt);
      }
    }

    void (async () => {
      let failures = 0;
      while (!stop.signal.aborted) {
        setStatus((s) => (s === "live" ? "connecting" : s));
        const startedAt = Date.now();
        const outcome = await connectOnce();
        if (outcome === "stop" || stop.signal.aborted) break;
        // A stream that stayed up a while was healthy: start the backoff over.
        failures = Date.now() - startedAt > 10_000 ? 0 : failures + 1;
        setStatus(failures >= 2 ? "offline" : "connecting");
        const backoff = Math.min(MAX_BACKOFF_MS, serverRetry * 2 ** Math.max(0, failures - 1));
        await sleep(failures === 0 ? 250 : backoff * (0.5 + Math.random() / 2), stop.signal);
      }
    })();

    return () => stop.abort();
  }, []);

  const value = useMemo<LiveContext>(
    () => ({ status, syncGeneration, occupancy, stats, feed, subscribe }),
    [status, syncGeneration, occupancy, stats, feed, subscribe],
  );
  return <Ctx.Provider value={value}>{children}</Ctx.Provider>;
}

export function useLive(): LiveContext {
  const ctx = useContext(Ctx);
  if (!ctx) throw new Error("useLive must be used inside <LiveProvider>");
  return ctx;
}

/** Call `fn` for every event of `type` ("*" for all). */
export function useLiveEvent<T = unknown>(type: string, fn: (e: LiveEvent<T>) => void): void {
  const { subscribe } = useLive();
  const fnRef = useRef(fn);
  fnRef.current = fn;
  useEffect(() => subscribe(type, (e) => fnRef.current(e as LiveEvent<T>)), [subscribe, type]);
}

/**
 * Refetch REST data when matching events arrive (throttled: a burst of
 * events causes one leading and at most one trailing refetch per `ms`), and
 * whenever the stream says a resync is needed.
 */
export function useRefreshOn(
  types: string[],
  refresh: () => unknown,
  { filter, ms = 400 }: { filter?: (e: LiveEvent) => boolean; ms?: number } = {},
): void {
  const { subscribe, syncGeneration } = useLive();
  const refreshRef = useRef(refresh);
  refreshRef.current = refresh;
  const filterRef = useRef(filter);
  filterRef.current = filter;
  const key = types.join(",");

  useEffect(() => {
    let last = 0;
    let timer = 0;
    const fire = () => {
      last = Date.now();
      timer = 0;
      void refreshRef.current();
    };
    const onEvent = (e: LiveEvent) => {
      if (filterRef.current && !filterRef.current(e)) return;
      const wait = last + ms - Date.now();
      if (wait <= 0) fire();
      else if (!timer) timer = window.setTimeout(fire, wait);
    };
    const offs = key.split(",").filter(Boolean).map((t) => subscribe(t, onEvent));
    return () => {
      offs.forEach((off) => off());
      window.clearTimeout(timer);
    };
  }, [subscribe, key, ms]);

  const first = useRef(true);
  useEffect(() => {
    if (first.current) {
      first.current = false; // the consumer's own initial load covers generation 0
      return;
    }
    void refreshRef.current();
  }, [syncGeneration]);
}

/** Polling interval to use as a fallback: none while the stream is live. */
export function useFallbackInterval(ms: number): number | null {
  return useLive().status === "live" ? null : ms;
}
