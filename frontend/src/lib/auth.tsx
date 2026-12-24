"use client";

import { useRouter } from "next/navigation";
import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from "react";

import { api, forgetLegacyToken, post, setUnauthorizedHandler } from "./api";
import type { Me, TokenResponse } from "./types";

interface AuthState {
  user: Me | null;
  /** True until the session cookie has been checked against /auth/me. */
  loading: boolean;
  isStaff: boolean;
  login: (username: string, password: string) => Promise<Me>;
  logout: () => Promise<void>;
}

const AuthContext = createContext<AuthState | null>(null);

export function AuthProvider({ children }: { children: ReactNode }) {
  const router = useRouter();
  const [user, setUser] = useState<Me | null>(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    setUnauthorizedHandler(() => {
      setUser(null);
      router.replace("/login");
    });
    forgetLegacyToken();
    // The cookie is HttpOnly, so we cannot look at it: ask the API who we are.
    api<Me>("/auth/me")
      .then(setUser)
      .catch(() => setUser(null))
      .finally(() => setLoading(false));
    return () => setUnauthorizedHandler(null);
  }, [router]);

  const login = useCallback(async (username: string, password: string) => {
    // The response sets the session cookie; the token in the body is for API
    // clients and is deliberately not kept anywhere script-readable.
    const res = await post<TokenResponse>("/auth/login", { username, password });
    setUser(res.user);
    return res.user;
  }, []);

  const logout = useCallback(async () => {
    try {
      await post("/auth/logout"); // revokes the session in the KV store and clears the cookie
    } finally {
      setUser(null);
      router.replace("/login");
    }
  }, [router]);

  const value = useMemo<AuthState>(
    () => ({ user, loading, isStaff: user?.role === "owner" || user?.role === "trainer", login, logout }),
    [user, loading, login, logout],
  );
  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth(): AuthState {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error("useAuth must be used inside <AuthProvider>");
  return ctx;
}
