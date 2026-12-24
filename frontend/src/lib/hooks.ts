"use client";

import { useCallback, useEffect, useRef, useState } from "react";

import { ApiError } from "./api";

export interface Resource<T> {
  data: T | null;
  error: string | null;
  loading: boolean;
  refresh: () => Promise<void>;
  /** Replace the data locally (e.g. from a live event) without a request. */
  mutate: (update: T | null | ((prev: T | null) => T | null)) => void;
}

/**
 * Load data and, if `intervalMs` is set, keep polling it. Polling pauses
 * while the tab is hidden, requests never overlap, and when `key` changes
 * the old result is dropped (so a fast-changing filter cannot show stale
 * data).
 */
export function usePoll<T>(fetcher: () => Promise<T>, intervalMs: number | null, key: unknown = null): Resource<T> {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const fetcherRef = useRef(fetcher);
  fetcherRef.current = fetcher;
  const inFlight = useRef(false);
  const generation = useRef(0);

  const refresh = useCallback(async () => {
    if (inFlight.current) return;
    inFlight.current = true;
    const gen = generation.current;
    try {
      const result = await fetcherRef.current();
      if (gen === generation.current) {
        setData(result);
        setError(null);
      }
    } catch (err) {
      if (gen === generation.current) setError(err instanceof ApiError ? err.detail : String(err));
    } finally {
      inFlight.current = false;
      if (gen === generation.current) setLoading(false);
    }
  }, []);

  // A new key means different data: drop the old result and load again.
  useEffect(() => {
    generation.current += 1;
    inFlight.current = false;
    setLoading(true);
    setData(null);
    void refresh();
  }, [refresh, key]);

  // The interval can change without a reload (e.g. polling only while the
  // live stream is down), so it has its own effect.
  useEffect(() => {
    if (!intervalMs) return;
    const id = window.setInterval(() => {
      if (document.visibilityState === "visible") void refresh();
    }, intervalMs);
    return () => window.clearInterval(id);
  }, [intervalMs, refresh]);

  return { data, error, loading, refresh, mutate: setData };
}

/** Run an async action and track its busy/error state for a button or form. */
export function useAction<A extends unknown[], R>(fn: (...args: A) => Promise<R>) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const run = useCallback(
    async (...args: A): Promise<R | undefined> => {
      setBusy(true);
      setError(null);
      try {
        return await fn(...args);
      } catch (err) {
        setError(err instanceof ApiError ? err.detail : String(err));
        return undefined;
      } finally {
        setBusy(false);
      }
    },
    [fn],
  );
  return { run, busy, error, setError };
}

/** Re-render every `ms` milliseconds and return the current time (for countdowns). */
export function useNow(ms = 250): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const id = window.setInterval(() => setNow(Date.now()), ms);
    return () => window.clearInterval(id);
  }, [ms]);
  return now;
}

export function useDebounced<T>(value: T, ms = 250): T {
  const [v, setV] = useState(value);
  useEffect(() => {
    const id = window.setTimeout(() => setV(value), ms);
    return () => window.clearTimeout(id);
  }, [value, ms]);
  return v;
}
