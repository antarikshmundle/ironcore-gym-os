/**
 * A small typed fetch wrapper for the IronCore API.
 *
 * Sessions live in an HttpOnly cookie set by POST /auth/login: this code
 * never sees the token, so an XSS bug cannot steal it. Every request sends
 * `credentials: "include"` (so the cookie goes along cross-origin) and the
 * `X-IronCore-CSRF` header the API requires on cookie-authenticated writes.
 * Any 401 calls the handler the AuthProvider registers (back to /login).
 */

const LEGACY_TOKEN_KEY = "ironcore.token"; // Phase 4 kept the token in localStorage

/**
 * The API's base URL. Set NEXT_PUBLIC_API_URL to override; by default it is
 * the page's own host on port 8000. Same host matters: a SameSite=Lax cookie
 * is only sent between same-site origins, and "localhost" vs "127.0.0.1"
 * count as different sites (ports do not).
 */
export function apiUrl(): string {
  const configured = process.env.NEXT_PUBLIC_API_URL;
  if (configured) return configured.replace(/\/$/, "");
  if (typeof window === "undefined") return "http://localhost:8000";
  return `${window.location.protocol}//${window.location.hostname}:8000`;
}

export const CSRF_HEADERS = { "X-IronCore-CSRF": "1" } as const;

export class ApiError extends Error {
  constructor(
    readonly status: number,
    readonly detail: string,
  ) {
    super(detail);
    this.name = "ApiError";
  }
}

let onUnauthorized: (() => void) | null = null;

export function setUnauthorizedHandler(handler: (() => void) | null): void {
  onUnauthorized = handler;
}

/** The session is gone (expired or revoked): back to /login. */
export function expireSession(): void {
  onUnauthorized?.();
}

/** Remove a token left in localStorage by the Phase 4 frontend. */
export function forgetLegacyToken(): void {
  if (typeof window !== "undefined") window.localStorage.removeItem(LEGACY_TOKEN_KEY);
}

function describe(detail: unknown, fallback: string): string {
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    // FastAPI validation errors: [{loc: [...], msg: "..."}]
    return detail
      .map((d: { loc?: unknown[]; msg?: string }) => {
        const field = d.loc?.filter((p) => p !== "body").join(".");
        return field ? `${field}: ${d.msg}` : d.msg;
      })
      .join("; ");
  }
  return fallback;
}

export async function api<T>(
  path: string,
  opts: { method?: "GET" | "POST" | "DELETE"; body?: unknown; signal?: AbortSignal } = {},
): Promise<T> {
  const headers: Record<string, string> = { ...CSRF_HEADERS };
  if (opts.body !== undefined) headers["Content-Type"] = "application/json";

  let res: Response;
  try {
    res = await fetch(`${apiUrl()}${path}`, {
      method: opts.method ?? (opts.body !== undefined ? "POST" : "GET"),
      headers,
      body: opts.body !== undefined ? JSON.stringify(opts.body) : undefined,
      signal: opts.signal,
      cache: "no-store",
      credentials: "include", // send the HttpOnly session cookie
    });
  } catch (err) {
    if ((err as Error).name === "AbortError") throw err;
    throw new ApiError(0, `Cannot reach the API at ${apiUrl()}. Is the backend running?`);
  }

  if (res.status === 204) return undefined as T;
  const data = await res.json().catch(() => null);
  if (!res.ok) {
    if (res.status === 401 && path !== "/auth/login") expireSession();
    if (res.status === 429 && !data) {
      throw new ApiError(429, `Rate limited, retry in ${res.headers.get("Retry-After") ?? "?"} s`);
    }
    throw new ApiError(res.status, describe(data?.detail, res.statusText || `HTTP ${res.status}`));
  }
  return data as T;
}

export const post = <T>(path: string, body: unknown = {}) => api<T>(path, { method: "POST", body });
export const del = <T = void>(path: string) => api<T>(path, { method: "DELETE" });
